# ADR 0006: MongoDB with the PyMongo Async API

## Status
Accepted (2026-12-11). Supersedes [ADR 0002](0002-sqlalchemy2-async-sessions.md).

## Context
The project requirements specify MongoDB Atlas (database `saferoad_db`) accessed with PyMongo
Async. The starter template shipped with SQLAlchemy 2 + Alembic + PostgreSQL. Later modules need
geospatial queries (nearest hospital/responder) and flexible detection metadata, both of which
MongoDB handles natively (`2dsphere` indexes, embedded documents).

## Decision
1. Persistence uses PyMongo's native async API (`AsyncMongoClient`, PyMongo >= 4.13). Motor is
   not used (deprecated in favour of this API).
2. One process-wide client (`app/db/mongo.py`) with `tz_aware=True`, UTC. The request dependency
   `get_db` returns the database and is overridden in tests.
3. Each module declares `IndexModel`s next to its repository; `app/db/indexes.py` creates them
   idempotently at startup and in tests. There are no schema migrations; index changes that alter
   options are done deliberately by an operator.
4. Repositories (`app/repositories/base.py`) own all collection access and return Pydantic
   document models (`MongoDocumentModel`, `_id` <-> `id`). Services never call PyMongo directly.
5. Consistency relies on single-document atomic operations (e.g. compare-and-set state
   transitions with `find_one_and_update`). Multi-document transactions are introduced only where
   a module genuinely needs them (Atlas supports them; a local standalone server does not).
6. Identifiers are ObjectIds, exposed to clients as strings.

## Consequences
- Positive: matches the required stack; no migration tooling; schema evolves per module.
- Positive: uniqueness and TTL (refresh-token expiry) are enforced by the database.
- Negative: no foreign keys; referential integrity is maintained by services.
- Negative: tests require a real MongoDB server (`MONGODB_TEST_URI`); there is no in-memory mode.
