# SafeRoad AI – Backend API

FastAPI backend for **SafeRoad AI – Intelligent Accident Detection and Emergency Alert System**.
Modular monolith: Python 3.12+, FastAPI, Pydantic v2, **MongoDB (PyMongo async)**, Argon2id, JWT.

## Implemented modules
- **Module 0 – Authentication & Authorization**: see [docs/modules/auth.md](docs/modules/auth.md).

## Layout
```
app/
├── api/            versioned routing (v1) and health probes
├── common/         enums, base schemas (camelCase API), validators, types
├── core/           config, security, errors, middleware, rate limit, pagination, logging
├── db/             MongoDB client lifecycle (mongo.py) and index bootstrap (indexes.py)
├── infrastructure/ adapters: redis, cache, http client, storage, email
├── modules/
│   ├── auth/       login, refresh rotation, logout, guards, access policy
│   ├── users/      user documents, profile endpoints, admin provisioning
│   ├── responders/ admin review of responder applications
│   └── audit/      audit_logs collection + reusable AuditService
└── repositories/   generic MongoDB BaseRepository and document-model base
scripts/            create_admin.py, test.sh
tests/              unit (no DB), api / integration / security (real MongoDB)
```

## Quickstart
Prerequisites: Python 3.12+, and a MongoDB server (local install, Docker, or an Atlas cluster).

```bash
python3 -m venv .venv && source .venv/bin/activate
make install                      # pip install -e ".[dev]"
cp .env.example .env              # set MONGODB_URI, SECRET_KEY, JWT_SECRET_KEY
make create-admin                 # provision the first administrator (prompts)
make dev                          # http://localhost:8000, docs at /docs
```

Indexes are created automatically at startup. `GET /api/v1/health/readiness` reports MongoDB status.

### Running tests
```bash
make test-unit                                   # no database needed
MONGODB_TEST_URI=mongodb://localhost:27017 make test   # full suite; each test uses a throwaway DB
make check                                       # ruff + mypy (strict) + pytest
```
Never point `MONGODB_TEST_URI` at a production cluster. Tests create and drop
`saferoad_test_*` databases.

### Docker Compose
`make docker-up` starts the API, MongoDB 8 and Redis (requires a `.env`).

## Developer commands
| Command | Description |
| :--- | :--- |
| `make install` | Install dependencies and dev tools |
| `make dev` | Development server with auto-reload |
| `make create-admin` | Provision the initial administrator |
| `make test` / `make test-unit` | Test suites |
| `make lint` / `make format` / `make typecheck` | Ruff and mypy |
| `make check` | Lint, type-check and test |
| `make docker-up` / `make docker-down` | Compose stack |

---

## Standardized API Error Contract

All errors return a consistent, machine-readable envelope:

```json
{
  "error": {
    "code": "RESOURCE_NOT_FOUND",
    "message": "User with identifier '123' was not found.",
    "details": null,
    "requestId": "req_84a1e9e057f94bb8a113bc62729a9972"
  }
}
```

Validation failures include field-level error breakdowns in `details` without exposing internal Python traces.

---

## Security Architecture

1. **Password Hashing**: State-of-the-art Argon2id hashing with OWASP parameters.
2. **Access Tokens**: Short-lived JWTs (15 min) with allowlisted algorithms, issuer/audience validation, and unique `jti` tracking.
3. **Refresh Tokens**: Cryptographically random 32-byte tokens, delivered only as an HttpOnly cookie and stored as SHA-256 hashes (TTL-expired by MongoDB).
4. **Breach Detection**: If a revoked refresh token is replayed, the system terminates the **entire token family**, preventing stolen credential persistence.
5. **Defense Headers**: Automatic `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`, and HSTS in production.
6. **Mass Assignment Prevention**: Strict Pydantic schema separation ensures public registration endpoints cannot set administrative roles or flags.
7. **Production Gates**: Application configuration fails fast on startup if default insecure secret keys are detected in production environments.

---

## Documentation
- [Module 0 – Authentication & Authorization](docs/modules/auth.md)
- [Database (MongoDB)](docs/database.md)
- [Architecture](docs/architecture.md), [API conventions](docs/api-conventions.md), [Security](docs/security.md), [Testing](docs/testing.md)
- [Architecture Decision Records](docs/decisions/) (ADR 0006: MongoDB)

> Some general docs (deployment, operations, feature-development) still describe the original
> SQLAlchemy template in places; [ADR 0006](docs/decisions/0006-mongodb-pymongo-async.md) and
> [database.md](docs/database.md) take precedence.

## License
MIT – see LICENSE.
# resqbackend
