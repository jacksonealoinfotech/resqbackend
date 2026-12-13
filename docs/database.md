# Database (MongoDB)

SafeRoad AI stores its data in MongoDB (`MONGODB_DB_NAME`, default `saferoad_db`) through the
PyMongo async API. See [ADR 0006](decisions/0006-mongodb-pymongo-async.md).

## Conventions
- **Identifiers:** `_id` is an `ObjectId`; the API exposes it as a string `id`. References between
  documents store `ObjectId`s (e.g. `approved_by`).
- **Timestamps:** stored as UTC BSON dates (`created_at`, `updated_at`, ...). The client is
  timezone-aware, so Python always receives aware UTC datetimes.
- **Field names:** snake_case in MongoDB; camelCase in API JSON.
- **Indexes:** declared beside each repository and created idempotently at startup
  (`app/db/indexes.py`). Add a module's indexes to `_collection_index_specs`.
- **Atomic state changes:** use conditional `find_one_and_update` (compare-and-set) so concurrent
  requests cannot both apply a transition.
- **Pagination:** offset pagination via `PaginationParams` and `BaseRepository.find_page`.
- **User input in queries:** never pass raw strings as regular expressions (`re.escape`), never
  build query operators from request bodies.

## Collections (Module 0)

### `users`
| Field | Type | Notes |
|---|---|---|
| `_id` | ObjectId | |
| `full_name`, `phone` | string | phone stored normalized (`+919876543210`) |
| `email` | string | normalized lower-case, **unique** |
| `password_hash` | string | Argon2id; never returned by the API |
| `role` | `ADMIN` \| `USER` \| `EMERGENCY_RESPONDER` | set by the server only |
| `account_status` | `ACTIVE` \| `INACTIVE` \| `SUSPENDED` | only ACTIVE may sign in |
| `approval_status` | `NOT_REQUIRED` \| `PENDING` \| `APPROVED` \| `REJECTED` | responders start PENDING |
| `organization_name`, `designation`, `address` | string? | responder application |
| `is_email_verified` | bool | verification flow not implemented yet |
| `approved_at`/`approved_by`, `rejected_at`/`rejected_by`, `rejection_reason`, `review_note` | | review metadata |
| `last_login_at`, `password_changed_at`, `created_at`, `updated_at` | date | UTC |

Indexes: `uq_users_email` (unique), `ix_users_phone`, `ix_users_role`, `ix_users_account_status`,
`ix_users_approval_status`, `ix_users_role_approval_created` (review queue).

### `refresh_tokens`
SHA-256 hash of each refresh token, `user_id`, `family_id`, `is_revoked`, `expires_at`,
`revoked_at`. Indexes: unique `token_hash`, `family_id`, `user_id`, and a **TTL index** on
`expires_at` so expired tokens are deleted automatically.

### `audit_logs`
Append-only: `actor_user_id`, `actor_role`, `action`, `target_type`, `target_id`, `metadata`,
`ip_address`, `user_agent`, `created_at`. Indexes on `created_at`, actor, target and action.
No retention policy yet (planned for Module 10). Secrets are never written (metadata keys
containing password/token/secret/hash/cookie are dropped).

### `videos`
Video bytes are stored in configured object storage (Cloudinary by default); MongoDB stores the owner,
original filename, content type, byte size, storage key, stable URL, and upload timestamps. Indexes
support owner libraries and newest-first admin listing.
