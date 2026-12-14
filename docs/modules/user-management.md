# Module – Admin User Management

Administrator endpoints under `/api/v1/admin/users` (ADMIN role, admin-portal token). Code:
`app/modules/users/admin_router.py` and `admin_service.py`. Every change is written to
`audit_logs` with the acting admin, the target user and the request IP/user agent.

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/users` | Paginated list. Filters: `role` (`ADMIN`, `USER`, `EMERGENCY_RESPONDER`), `status` (`ACTIVE`, `INACTIVE`, `SUSPENDED`), `approvalStatus`, `search` (name, email or phone, case-insensitive), `sort` (`newest`, `oldest`, `name`, `last_login`), `page`, `pageSize` |
| GET | `/admin/users/stats` | `{total, admins, users, responders, active, inactive, blocked, pendingResponders, newLast7Days}` |
| GET | `/admin/users/{id}` | Profile, block history and `activity` (`videosUploaded`, `detectionChecks`, `completedChecks`, `failedChecks`, `accidentsDetected`, `lastCheckAt`) |
| PATCH | `/admin/users/{id}` | Edit `fullName`, `email` (409 if already used), `phone`, `isEmailVerified`. Responder accounts only: `organizationName`, `designation`, `address` (400 otherwise). Unknown fields such as `role` → 422 |
| PATCH | `/admin/users/{id}/block` | Body `{reason}`. Sets `SUSPENDED` and revokes all refresh tokens |
| PATCH | `/admin/users/{id}/unblock` | Sets `ACTIVE` again. 409 if the account is already active |
| PATCH | `/admin/users/{id}/password` | Body `{newPassword}` (same strength rules as sign-up). Revokes all sessions |

## Blocking

- Takes effect immediately. Every request reloads the account, so the user's current access token
  is refused at once (`403 ACCOUNT_NOT_ACTIVE`). Sign-in is refused, and their refresh sessions are
  revoked.
- `blockedAt`, `blockedBy` and `blockReason` stay on the account after unblocking as history,
  alongside `unblockedAt` and `unblockedBy`.
- An admin cannot block their own account (403). Because the acting admin is always active, the
  system can never be left without an active administrator. Blocking an already blocked user → 409.
- The user's videos and detection results are kept. Admins still see them in
  `/admin/videos?userIds=…` and `/admin/detections?userId=…`.

## Not available through the API (by design)

- **Changing roles.** Admins are created only with `scripts/create_admin.py`. Responders go through
  `/admin/responders/{id}/approve|reject`.
- **Deleting accounts.** Use block instead: it keeps the user's uploads and accident records, which
  other reports depend on.
