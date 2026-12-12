# Subscription Pricing CSV Format & App Store Connect Rules

This reference documents the exact input CSV schema, price-point snapping rules, scheduling constraints, `preserveCurrentPrice` direction logic, and conflict handling enforced by the `asc-subscription-pricing` skill.

## 1. Input CSV Schema

Place the source pricing file at `data/pricing/prices.csv`. After normalization, the clean file is written to `data/pricing/prices_normalized.csv` (UTF-8 without BOM, LF `\n` line endings).

### Required Columns

```csv
country_code,currency,monthly,three_month,annual
AFG,USD,2.99,7.99,19.99
TUR,TRY,169.99,419.99,999.99
VNM,VND,79000,199000,499000
XKS,EUR,2.99,7.99,19.99
```

| Column | Type / Format | App Store Connect Mapping | Validation Rules |
| :--- | :--- | :--- | :--- |
| `country_code` | ISO-2 or ISO-3 territory code | `territory.id` (Apple ISO-3) | Converted to uppercase ISO-3 via `pycountry`; duplicates rejected |
| `currency` | 3-letter ISO-4217 currency code | Verified against Apple territory currency | Must match `[A-Z]{3}`; mismatches flagged as `WARNING:CURRENCY_MISMATCH` |
| `monthly` | Positive decimal string | `ONE_MONTH` subscription | Currency symbols stripped; must be `> 0` |
| `three_month` | Positive decimal string | `THREE_MONTHS` subscription | Currency symbols stripped; must be `> 0` |
| `annual` | Positive decimal string | `ONE_YEAR` subscription | Currency symbols stripped; must be `> 0` |

### Territory Normalization & Kosovo (`XKS`)

- Standard ISO-2 codes (e.g., `TR`, `VN`, `BR`) are normalized to Apple's ISO-3 territory identifiers (`TUR`, `VNM`, `BRA`) using `pycountry`.
- **Apple Special Territory Code (`XKS`)**: Kosovo is not in ISO 3166-1 `pycountry` tables, so App Store Connect uses the custom territory identifier `XKS`. `normalize_csv.py` maps both `XK` and `XKS` to `XKS` and preserves it without raising an unknown-territory error.
- **Number Cleaning**: `normalize_csv.py` handles UTF-8 BOMs, strips currency symbols (e.g., `$`, `€`, `₺`), and normalizes European (`1.234,56`), US/UK (`1,234.56`), comma-decimal (`169,99`), and integer formats into fixed-point decimal strings.

## 2. Apple Price-Point Snapping (`0.00%` Target)

App Store Connect only accepts discrete `subscriptionPricePoints` per `(subscription_id, territory)`.

1. **Fetching & Caching**: `update_asc_prices.py` fetches all price points via `GET /v1/subscriptions/{id}/pricePoints` (batched by `filter[territory]`, following `links.next` for full pagination) and stores them in `data/pricing/price_points_cache.json`. Use `--refresh-cache` only when Apple updates price tiers or when a new subscription is added.
2. **Snapping Algorithm**:
   - **Exact match first (`0.00%` target)**: If an Apple price point has `Decimal(customerPrice) == Decimal(csv_target)`, it is selected immediately (`diff_pct = 0.00%`).
   - **Nearest fallback**: Otherwise, the price point minimizing `abs(pp_price - csv_target)` is selected, breaking exact ties in favor of the lower `customerPrice`.
3. **Dry-Run Status & Apply Guards**:
   - `OK`: Valid snapped price within `<= 3%` of target and different from current price.
   - `UNCHANGED`: Current live price already equals `matched_apple_price`; automatically skipped during `--apply` (`SKIPPED_UNCHANGED`).
   - `WARNING:DIFF>3%`: Snapped price deviates by more than `3%` from CSV target. Review manually in `data/pricing/dry_run_report.csv`; pass `--skip-large-diff` in `--apply` to skip automatically.
   - `WARNING:CURRENCY_MISMATCH`: CSV currency disagrees with Apple's storefront currency; always skipped during `--apply` (`SKIPPED_CURRENCY_MISMATCH`).
   - `WARNING:NO_PRICE_POINTS`: No Apple price points returned for `(subscription, territory)`; always skipped during `--apply` (`SKIPPED_NO_PRICE_POINTS`).
   - `CONFLICT`: Territory already has a future scheduled price change; always skipped during `--apply` (`SKIPPED_CONFLICT`).

## 3. `startDate` (+2 Days Timezone Safety Rule)

- Configure `START_DATE=YYYY-MM-DD` in the workspace root `.env`.
- **Mandatory +2 Days Rule**: Always set `START_DATE` to at least **current UTC date + 2 days**.
- **Why**: App Store Connect evaluates `startDate` against local storefront dates across all 175 territories (spanning up to UTC+14). A `startDate` set to today or `today + 1` in UTC can already be "today" or "in the past" in Pacific/Asia storefronts, causing Apple to reject live subscription price changes with HTTP `409` or `422`.

## 4. Row-Level `preserveCurrentPrice` Direction Logic

Implemented in `resolve_price_direction_and_preserve(current_price, matched_apple_price, config_preserve)`:

| Price Direction | Condition | `PRESERVE_CURRENT_PRICE` in `.env` | Sent `preserveCurrentPrice` | Behavior |
| :--- | :--- | :--- | :--- | :--- |
| `INCREASE` | `matched > current` | `true` | `true` | Existing subscribers keep their legacy lower price; new subscribers pay the new price on `startDate`. |
| `INCREASE` | `matched > current` | `false` | `false` | Existing subscribers transition to the higher price (triggers Apple price-increase notice/consent rules). |
| `DECREASE` | `matched < current` | `true` or `false` | `false` | **Always `false`.** Existing subscribers automatically receive the lower price; Apple does not allow preserving a higher price on a decrease. |
| `UNCHANGED` | `matched == current` | `true` or `false` | `false` (skipped) | No API mutation sent (`SKIPPED_UNCHANGED`). |
| `UNKNOWN` | `current` or `matched` is `None` | `true` or `false` | `false` | Guarded if price points are missing. |

## 5. `409 Conflict` & Scheduled Price Change Handling

### Why `409 Conflict` Occurs
Apple returns HTTP `409 Conflict` on `POST /v1/subscriptionPrices` when:
- A territory already has an active future-scheduled price change for that subscription.
- Two scheduled changes overlap or conflict on `startDate`.
- The subscription state or territory configuration disallows scheduling the requested price point.

### Pre-Flight Prevention (Stage 2)
During Stage 2 (`--dry-run` / `--backup`), `backup_current_prices()` fetches all live records from `/v1/subscriptions/{id}/prices` across all 175 territories and identifies any record where `startDate > today_utc` (or `startDate == today_utc` alongside a base `startDate: null` record). Those territories are marked `has_scheduled_conflict=true` (`CONFLICT`) in `dry_run_report.csv` and are automatically skipped (`SKIPPED_CONFLICT`) in `--apply` mode.

### Runtime `409` Handling & Idempotent Resume (Stage 4)
If App Store Connect still returns HTTP `409` during `--apply`:
1. The updater **never** deletes existing scheduled prices automatically and **never** blindly retries a `409`.
2. It extracts Apple's error code and detail via `extract_apple_error()`, writes `http_status=409`, `result=FAILED`, and the error message into `data/pricing/apply_log.csv` (immediately flushed and `fsync`ed), and continues processing remaining rows.
3. After resolving the conflicting schedule manually in App Store Connect, re-run `--apply`. Every `(territory, period)` previously recorded as `SUCCESS` in `data/pricing/apply_log.csv` is skipped automatically (`SKIPPED_IDEMPOTENT`), making retries safe and resumable.
