# Module 0 – Authentication & Authorization

## Roles and account rules
| Role | How it is created | Approval | Access to role features |
|---|---|---|---|
| `ADMIN` | `scripts/create_admin.py` only (never through the API) | `NOT_REQUIRED` | when `ACTIVE` |
| `USER` | `POST /auth/register` (role forced server-side) | `NOT_REQUIRED` | when `ACTIVE` |
| `EMERGENCY_RESPONDER` | `POST /auth/responder/register` | starts `PENDING` | only when `ACTIVE` **and** `APPROVED` |

`INACTIVE` / `SUSPENDED` accounts cannot sign in, and tokens issued earlier stop working
immediately because every request reloads the account from MongoDB.

Pending and rejected responders **can** sign in. Their session only reaches `/auth/me`,
`/users/me`, change-password and logout, so the frontend can show the application status.
Every protected feature answers `403 APPROVAL_PENDING` / `APPROVAL_REJECTED`.

All decisions come from one function: `app/modules/auth/policies.py::evaluate_access`.

## Two web applications (portals)
| App | Folder | Dev port | Header `X-SafeRoad-Client` | Roles admitted |
|---|---|---|---|---|
| Admin console | `resQroad-admin` | 5173 | `admin` | `ADMIN` |
| User app | `resQroad-user` | 5174 | `user` | `USER`, `EMERGENCY_RESPONDER` |

The backend enforces the portal ↔ role mapping at login (`403 PORTAL_ACCESS_DENIED`) and again on
every refresh. Each portal has its own refresh cookie (`saferoad_refresh_admin`,
`saferoad_refresh_user`), so the two apps keep independent sessions even though they share one
API origin.

## Token strategy
- **Access token:** HS256 JWT, 15 min (`ACCESS_TOKEN_EXPIRE_MINUTES`). Claims: `sub` (user id),
  `roles`, `jti`, `iat`, `exp`, `iss`, `aud`. Returned in the response body. The frontend keeps
  it **in memory only**, never in localStorage. The role claim is informational: authorization
  always uses the database record.
- **Refresh token:** 32 random bytes, sent **only** as an `HttpOnly` cookie (`saferoad_refresh_<portal>`,
  `Path=/api/v1/auth`, `SameSite=Lax`, `Secure` in production). The server stores only its
  SHA-256 hash. Each refresh rotates it. Replaying a rotated token revokes the whole token
  family (theft detection). Logout revokes the family, and password change revokes all sessions.
- **CSRF:** `/auth/login`, `/auth/refresh` and `/auth/logout` require the `X-SafeRoad-Client`
  header (`admin` | `user`). Browsers cannot add a custom header cross-site without a CORS
  preflight, and CORS only allows the configured origins.
- **XSS trade-off:** an XSS payload could read the in-memory access token while the page is
  open (15-minute window) but can never read the refresh token.

## Endpoints (`/api/v1`)
| Method | Path | Guard | Notes |
|---|---|---|---|
| POST | `/auth/register` | public, 5/min/IP | 201, USER account, no tokens |
| POST | `/auth/responder/register` | public, 5/min/IP | 201, PENDING responder |
| POST | `/auth/login` | public + portal header, 10/min/IP | `{data:{user, tokens}}` + refresh cookie |
| POST | `/auth/refresh` | portal cookie + header | rotates cookie |
| POST | `/auth/logout` | portal cookie + header | revokes family, clears cookie |
| GET | `/auth/me` | active account | profile + `accessGranted` + `permissions` |
| POST | `/auth/change-password` | active account | revokes all sessions |
| GET/PATCH | `/users/me` | active account | profile (name, phone) |
| GET | `/admin/responders/pending` | ADMIN | paginated (`page`, `pageSize`, `search`) |
| GET | `/admin/responders` | ADMIN | `status` filter, `search` |
| GET | `/admin/responders/{id}` | ADMIN | 404 for unknown/non-responder ids |
| PATCH | `/admin/responders/{id}/approve` | ADMIN | body `{note?}`; 409 unless PENDING |
| PATCH | `/admin/responders/{id}/reject` | ADMIN | body `{reason}`; 409 unless PENDING |

Status codes: 401 missing/invalid/expired token or bad credentials; 403 role, approval, account
status, portal (`PORTAL_ACCESS_DENIED`) or missing client header; 409 duplicate email (`EMAIL_ALREADY_REGISTERED`) or decided application
(`INVALID_STATE_TRANSITION`); 422 validation, including **any unknown field** such as `role`.

## Reusable guards (`app/modules/auth/dependencies.py`)
`get_current_user` → `require_active_user` → `require_authorized_user` → `require_roles(...)`,
with `require_admin`, `require_user` and `require_approved_responder` shortcuts. Use these in
every future module. Never read role or user id from request bodies.

## Audit
`AuditService.record(...)` (`app/modules/audit/service.py`) writes to `audit_logs`. Recorded here:
registration, responder application, login success/failure/blocked, logout, refresh-token reuse,
password change, profile update, admin provisioning, responder approval and rejection.
`ACCOUNT_STATUS_CHANGED` is in the catalogue for Module 1 (no status-change endpoint exists yet).

## Initial administrator
```bash
cd resQroad-backend
source .venv/bin/activate
python scripts/create_admin.py --email admin@your-org.example --full-name "Your Name" --phone +15551234567
# prompts for the password twice (or set INITIAL_ADMIN_PASSWORD for non-interactive use)
```
It refuses a duplicate email, and refuses to create a second admin unless `--allow-additional`
is given. The password must meet the platform policy: 8–128 characters with upper case, lower
case, a digit and a special character.
