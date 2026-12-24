"""
Operator commands for API keys.

There is no HTTP endpoint that issues keys.  Keys are created, listed and
revoked by someone with access to the server and its database settings:

    cd backend
    python -m app.manage create-key --name "ci"
    python -m app.manage list-keys
    python -m app.manage revoke-key 3

The raw key is printed once by ``create-key``.  Only its SHA-256 hash is
stored, so it cannot be shown again.
"""

import argparse
import sys
from typing import List, Optional

from app.core.auth import create_api_key, list_api_keys, revoke_api_key
from app.core.database import SessionLocal

TIERS = ("free", "pro", "enterprise")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.manage", description="Manage BlockScope API keys."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create-key", help="Create an API key and print it once.")
    create.add_argument("--name", required=True, help="Label for the key, e.g. who uses it.")
    create.add_argument("--tier", choices=TIERS, default="free", help="Rate limit tier.")
    create.add_argument(
        "--expires-in-days", type=int, default=None, help="Days until the key expires."
    )
    create.add_argument(
        "--allowed-ip",
        action="append",
        default=None,
        metavar="IP",
        help="Client address allowed to use the key. Repeat for several. Default: any.",
    )
    create.add_argument("--owner-email", default=None, help="Contact for the key holder.")
    create.add_argument("--description", default=None, help="Free-text note.")

    listing = commands.add_parser("list-keys", help="List keys (never prints the key itself).")
    listing.add_argument("--include-revoked", action="store_true")

    revoke = commands.add_parser("revoke-key", help="Revoke a key by its numeric ID.")
    revoke.add_argument("key_id", type=int)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """Run a key management command.  Returns the process exit code."""
    args = _build_parser().parse_args(argv)

    if args.command == "create-key" and args.expires_in_days is not None:
        if args.expires_in_days <= 0:
            print("error: --expires-in-days must be a positive number", file=sys.stderr)
            return 2

    db = SessionLocal()
    try:
        if args.command == "create-key":
            raw_key, api_key = create_api_key(
                db,
                name=args.name,
                description=args.description,
                owner_email=args.owner_email,
                tier=args.tier,
                expires_in_days=args.expires_in_days,
                allowed_ips=args.allowed_ip,
            )
            print(f"id:      {api_key.id}")
            print(f"name:    {api_key.name}")
            print(f"tier:    {api_key.tier}")
            print(f"expires: {api_key.expires_at.isoformat() if api_key.expires_at else 'never'}")
            print(f"key:     {raw_key}")
            print("Store the key now. It is not saved and cannot be shown again.")
            return 0

        if args.command == "list-keys":
            keys = list_api_keys(db, include_revoked=args.include_revoked)
            if not keys:
                print("No API keys.")
                return 0
            for key in keys:
                state = "revoked" if key.is_revoked else "active"
                expires = key.expires_at.isoformat() if key.expires_at else "never"
                print(
                    f"{key.id}\t{key.key_prefix}...\t{key.tier}\t{state}\t"
                    f"expires={expires}\trequests={key.total_requests}\t{key.name}"
                )
            return 0

        if args.command == "revoke-key":
            if revoke_api_key(db, args.key_id):
                print(f"Revoked key {args.key_id}.")
                return 0
            print(f"error: no API key with id {args.key_id}", file=sys.stderr)
            return 1

        return 2  # pragma: no cover - argparse rejects unknown commands
    finally:
        db.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
