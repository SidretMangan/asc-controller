# App Store Connect Offers & Retention Reference (`asc-offers-and-retention`)

This reference documents official App Store Connect API endpoints, required roles, Win-Back Offer immutability and eligibility rules, declarative plan schemas, and API 4.6+ Retention Messaging auditing.

---

## 1. Required API Key Roles

- **Read-Only Audit (`audit_offers_and_retention.py`)**: `Admin`, `App Manager`, or `Marketing` (depending on sub-resource availability).
- **Mutating Offers (`manage_winback_offers.py --apply`)**: `Admin` or `App Manager` (and `Marketing` where permitted by Apple for offer promotions).

---

## 2. Official App Store Connect API Endpoints

### Subscription Discovery & Localizations

| Operation | Endpoint |
| :--- | :--- |
| List Subscription Groups | `GET /v1/apps/{id}/subscriptionGroups?limit=200` |
| List Subscriptions in Group | `GET /v1/subscriptionGroups/{id}/subscriptions?limit=200` |
| List Subscription Localizations | `GET /v1/subscriptions/{id}/subscriptionLocalizations?limit=200` |

### Introductory Offers

| Operation | Endpoint |
| :--- | :--- |
| List Introductory Offers | `GET /v1/subscriptions/{id}/introductoryOffers?limit=200` |

### Win-Back Offers

| Operation | Endpoint | Notes |
| :--- | :--- | :--- |
| List Win-Back Offers | `GET /v1/subscriptions/{id}/winBackOffers?limit=200` | Returns active, scheduled, and expired Win-Back Offers. |
| List Territory Price Points | `GET /v1/subscriptions/{id}/pricePoints?filter[territory]={TERR}&limit=200` | Used to resolve exact Apple `subscriptionPricePoint` IDs for `winBackOfferPrices`. |
| Create Win-Back Offer | `POST /v1/winBackOffers` | Includes inline `winBackOfferPrices` for target territories. |
| Update Win-Back Offer | `PATCH /v1/winBackOffers/{id}` | Updates mutable fields only (`priority`, `startDate`, `endDate`, `promotionIntent`, eligibility windows). |

> **Apple Immutability Rule (Win-Back Offers):** Once created, a Win-Back Offer's **territories**, **offer mode**, and **duration** CANNOT be modified via `PATCH`. `manage_winback_offers.py` strictly rejects any `"update"` plan entry that attempts to change `territories`, `offer_mode`, or `duration`.

### Offer Codes

| Operation | Endpoint | Notes |
| :--- | :--- | :--- |
| List Offer Codes | `GET /v1/subscriptions/{id}/offerCodes?limit=200` | Audited read-only by `audit_offers_and_retention.py`. |
| Create Offer Code | `POST /v1/subscriptionOfferCodes` | Creates a subscription offer code campaign. |
| Generate One-Time Codes | `POST /v1/subscriptionOfferCodeOneTimeUseCodes` | Generates batches of one-time redemption codes. |

### Retention Messaging (API 4.6+)

| Operation | Endpoint | Notes |
| :--- | :--- | :--- |
| Audit Retention Messages | `GET /v1/apps/{id}/retentionMessages?limit=200` | Read-only audit of cancellation-flow retention messages and linked offers. Older API keys/accounts may return HTTP `403` or `404`; `audit_offers_and_retention.py` degrades gracefully (`UNAVAILABLE_HTTP_403` / `UNAVAILABLE_HTTP_404`) without failing the rest of the audit. |

---

## 3. Win-Back Offer Plan Schema (`winback_plan.json` or `.csv`)

### Valid Enum Values

- `action`: `create` | `update`
- `offer_mode`: `FREE_TRIAL` | `PAY_AS_YOU_GO` | `PAY_UP_FRONT`
- `duration`: `THREE_DAYS` | `ONE_WEEK` | `TWO_WEEKS` | `ONE_MONTH` | `TWO_MONTHS` | `THREE_MONTHS` | `SIX_MONTHS` | `ONE_YEAR`
- `priority`: `HIGH` | `NORMAL`
- `promotion_intent`: `NOT_PROMOTED` | `USE_AUTO_GENERATED_ASSETS`

### Declarative JSON Plan Example (`data/offers_and_retention/winback_plan.json`)

```json
{
  "offers": [
    {
      "action": "create",
      "reference_name": "winback_annual_q1",
      "subscription_id": "1234567890",
      "offer_reference_id": "winback_annual_q1_2026",
      "offer_mode": "PAY_UP_FRONT",
      "duration": "ONE_YEAR",
      "period_count": 1,
      "priority": "HIGH",
      "promotion_intent": "USE_AUTO_GENERATED_ASSETS",
      "start_date": "2026-04-01",
      "end_date": "2026-06-30",
      "paid_sub_duration_months": 3,
      "time_since_last_subscribed_min_months": 1,
      "time_since_last_subscribed_max_months": 12,
      "wait_between_offers_months": 6,
      "territories": [
        {"territory": "USA", "price": "19.99"}
      ]
    },
    {
      "action": "update",
      "reference_name": "winback_annual_extend",
      "offer_id": "winback-offer-id-001",
      "priority": "NORMAL",
      "end_date": "2026-09-30"
    }
  ]
}
```

### CSV Plan Format (Alternative)

Columns: `action,reference_name,subscription_id,offer_id,offer_reference_id,offer_mode,duration,period_count,priority,promotion_intent,start_date,end_date,paid_sub_duration_months,time_since_last_subscribed_min_months,time_since_last_subscribed_max_months,wait_between_offers_months,territories`

For `territories` in CSV, use semicolon-separated `ISO3:PRICE` pairs (e.g., `USA:19.99;TUR:499.99`).

---

## 4. Offline Eligibility Validation & Idempotent Log

- **Offline Validation Gate** (`validate_winback_entry()`):
  - Rejects invalid enums, malformed dates (`YYYY-MM-DD`), `start_date >= end_date`, `paid_sub_duration_months < 1`, `min_months > max_months`, `wait_between_offers_months < 1`, missing territories on `create`, and immutable field edits (`territories`, `offer_mode`, `duration`) on `update`.
  - Any validation error aborts with exit code `1` before making ANY HTTP request.
- **Idempotent Log (`data/offers_and_retention/winback_log.csv`)**:
  - Schema: `timestamp_utc,action,reference_name,subscription_id,offer_id,http_status,result,detail`
  - Operations already logged as `CREATED` or `UPDATED` for `(action, reference_name)` are skipped as `SKIPPED_IDEMPOTENT` on resumed runs.
