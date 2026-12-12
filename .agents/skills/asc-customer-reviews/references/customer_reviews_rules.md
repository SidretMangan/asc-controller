# App Store Connect Customer Reviews Rules & Reference (`asc-customer-reviews`)

This reference documents the official App Store Connect API endpoints, character limits, response lifecycle, overwrite safeguards, and CSV schemas used by the `asc-customer-reviews` skill.

---

## 1. Official Apple App Store Connect API Endpoints

| Operation | Endpoint | Notes |
| :--- | :--- | :--- |
| List App Customer Reviews | `GET /v1/apps/{id}/customerReviews?include=response&limit=200&sort=-createdDate` | Paginated via `links.next`. Supports optional `filter[rating]` (`1`–`5`), `filter[territory]` (ISO-3 storefront codes such as `USA`, `TUR`), and `sort` (`-createdDate`, `createdDate`, `-rating`, `rating`). |
| Read Single Review + Response | `GET /v1/customerReviews/{id}?include=response` | Used as the fail-closed live pre-mutation safety gate before any `POST` or `DELETE`. |
| Create or Replace Response | `POST /v1/customerReviewResponses` | Creates a new developer response or replaces an existing one (strictly gated by `--overwrite` in `respond_reviews.py`). |
| Delete Existing Response | `DELETE /v1/customerReviewResponses/{id}` | Removes an existing developer response (`204 No Content`). Invoked via `--delete-existing --apply`. |

### `POST /v1/customerReviewResponses` Payload Format

```json
{
  "data": {
    "type": "customerReviewResponses",
    "attributes": {
      "responseBody": "Thank you for your feedback! We fixed this issue in the latest update."
    },
    "relationships": {
      "review": {
        "data": {
          "type": "customerReviews",
          "id": "<review_id>"
        }
      }
    }
  }
}
```

---

## 2. Apple Constraints, Publication Delay & Best Practices

- **Character Limit (`responseBody`)**: Required, non-empty after stripping whitespace, maximum **5,970 characters**. Drafts exceeding `5,970` characters or left blank cause `respond_reviews.py` to abort before any mutation (`POST=0, DELETE=0`).
- **Response States & Publication Delay**:
  - Newly submitted responses enter `PENDING_PUBLISH` and transition to `PUBLISHED` after Apple processes them (which can take minutes to hours).
  - Reviewers are automatically notified by Apple when a developer publishes or updates a response.
- **Overwrite Protection & Idempotency (Fail-Closed)**:
  - `respond_reviews.py` checks `GET /v1/customerReviews/{review_id}?include=response` before mutating.
  - If the live check fails (non-200 HTTP or network error), the review is skipped as `SKIPPED_SAFETY_GUARD` (`POST=0, DELETE=0`).
  - If a response already exists (`PUBLISHED` or `PENDING_PUBLISH`) and `--overwrite` is **not** passed, the review is skipped as `SKIPPED_EXISTING_RESPONSE` (`POST=0`).
  - Pass `--overwrite` only when intentionally replacing an existing response.
- **Response Best Practices**:
  - Reply in the reviewer's language/territory where possible.
  - Acknowledge the specific bug or feedback instead of posting identical generic copy-paste replies.
  - Never include personal data, email addresses, receipts, or private account details in public App Store responses.

---

## 3. CSV Schemas

### `data/customer_reviews/reviews_report.csv` (Output of `fetch_reviews.py`)

```text
review_id,created_date,rating,territory,reviewer_nickname,title,body,has_response,response_id,response_state,response_last_modified,response_body
```

### `data/customer_reviews/responses_draft.csv` (Input to `respond_reviews.py`)

```text
review_id,response_body
```

- When using `--delete-existing`, `response_body` may be left empty (`review_id` is still required).

### `data/customer_reviews/responses_log.csv` (Append-Only `fsync` Log)

```text
timestamp_utc,review_id,action,existing_response_id,response_id,http_status,result,detail
```

- `RESPONDED`: Response created or replaced (`HTTP 200`/`201`). Skipped idempotently on future runs unless `--overwrite` is passed.
- `DELETED` / `ALREADY_DELETED_404`: Existing response removed in `--delete-existing` mode.
- `SKIPPED_EXISTING_RESPONSE`: Review already has a response and `--overwrite` was not specified.
- `SKIPPED_NO_EXISTING_RESPONSE`: `--delete-existing` target has no existing response.
- `SKIPPED_SAFETY_GUARD`: Live pre-mutation `GET` failed; aborted fail-closed.
- `CONFLICT_409` / `FAILED`: Apple rejected the request; exact error detail recorded cleanly.
