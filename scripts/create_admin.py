"""Create the initial SafeRoad AI administrator account.

Credentials are never hard-coded. Values are taken from command-line flags, then from the
environment (INITIAL_ADMIN_EMAIL, INITIAL_ADMIN_FULL_NAME, INITIAL_ADMIN_PHONE,
INITIAL_ADMIN_PASSWORD), and finally from an interactive prompt. The password is never accepted
as a command-line flag (it would leak into shell history and process listings).

Usage:
    python scripts/create_admin.py --email admin@example.org --full-name "Jane Admin" \
        --phone +15551234567
    # Password is read from INITIAL_ADMIN_PASSWORD or prompted for twice.

Exit codes: 0 created, 1 refused (validation or duplicate), 2 database unreachable.
"""

import argparse
import asyncio
import getpass
import os
import sys

# Ensure the project root is importable when run as `python scripts/create_admin.py`.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.exceptions import ApplicationError
from app.core.logging import configure_logging
from app.db.indexes import ensure_indexes
from app.db.mongo import check_database_health, close_client, get_database
from app.modules.users.provisioning import provision_admin


def _value(flag: str | None, env_name: str, prompt: str) -> str:
    value = flag or os.environ.get(env_name)
    if value:
        return value
    if not sys.stdin.isatty():
        raise SystemExit(f"Missing {env_name} (no interactive terminal to prompt).")
    return input(prompt).strip()


def _password() -> str:
    from_env = os.environ.get("INITIAL_ADMIN_PASSWORD")
    if from_env:
        return from_env
    if not sys.stdin.isatty():
        raise SystemExit("Missing INITIAL_ADMIN_PASSWORD (no interactive terminal to prompt).")
    first = getpass.getpass("Admin password: ")
    if first != getpass.getpass("Confirm password: "):
        raise SystemExit("Passwords do not match.")
    return first


async def _run(args: argparse.Namespace) -> int:
    configure_logging(log_level="WARNING")
    db = get_database()
    try:
        if not await check_database_health(db):
            print("ERROR: MongoDB is unreachable. Check MONGODB_URI.", file=sys.stderr)
            return 2
        await ensure_indexes(db)
        admin = await provision_admin(
            db,
            email=_value(args.email, "INITIAL_ADMIN_EMAIL", "Admin email: "),
            full_name=_value(args.full_name, "INITIAL_ADMIN_FULL_NAME", "Full name: "),
            phone=_value(args.phone, "INITIAL_ADMIN_PHONE", "Phone: "),
            password=_password(),
            allow_additional=args.allow_additional,
        )
        print(f"Administrator created: {admin.email} (id {admin.id_str})")
        return 0
    except ApplicationError as err:
        print(f"REFUSED: {err.message}", file=sys.stderr)
        return 1
    finally:
        await close_client()


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision a SafeRoad AI administrator.")
    parser.add_argument("--email")
    parser.add_argument("--full-name")
    parser.add_argument("--phone")
    parser.add_argument(
        "--allow-additional",
        action="store_true",
        help="Allow creating an administrator when one already exists.",
    )
    raise SystemExit(asyncio.run(_run(parser.parse_args())))


if __name__ == "__main__":
    main()
