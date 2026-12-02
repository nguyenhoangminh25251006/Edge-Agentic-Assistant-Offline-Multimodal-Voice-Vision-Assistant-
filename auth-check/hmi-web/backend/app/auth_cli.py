"""Admin CLI for provisioning HMI operator accounts (no sign-up UI).

Run from ``hmi-web/backend``::

    python -m app.auth_cli add-user --username alice --name "Alice"
    python -m app.auth_cli list-users
    python -m app.auth_cli reset-password --username alice
    python -m app.auth_cli disable-user --username alice
    python -m app.auth_cli enable-user --username alice

Passwords are read with :func:`getpass` and are never echoed or logged.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

from .auth import MIN_PASSWORD_LENGTH
from .auth_store import AuthStore
from .config import Settings


def _read_password(*, confirm: bool = True) -> str:
    password = getpass.getpass("Password: ")
    if confirm and password != getpass.getpass("Confirm password: "):
        raise SystemExit("Passwords do not match")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SystemExit(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    return password


async def _run(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    store = AuthStore(settings.auth_db_path, iterations=settings.password_iterations)
    await store.connect()
    try:
        if args.command == "add-user":
            password = _read_password()
            try:
                user = await store.create_user(args.username, args.name or args.username, password)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            print(f"created user {user.username!r} ({user.display_name})")
            return 0

        if args.command == "list-users":
            users = await store.list_users()
            if not users:
                print("no users")
                return 0
            for user in users:
                state = "disabled" if user.disabled else "active"
                last = user.last_login_at if user.last_login_at is not None else "-"
                print(f"{user.username:24s} {user.display_name:24s} {state:8s} last_login={last}")
            return 0

        if args.command == "reset-password":
            password = _read_password()
            if not await store.set_password(args.username, password):
                print(f"error: user {args.username!r} not found", file=sys.stderr)
                return 1
            print(f"password updated for {args.username!r}; all sessions revoked")
            return 0

        if args.command in {"disable-user", "enable-user"}:
            disabled = args.command == "disable-user"
            if not await store.set_disabled(args.username, disabled):
                print(f"error: user {args.username!r} not found", file=sys.stderr)
                return 1
            print(f"{args.username!r} {'disabled' if disabled else 'enabled'}")
            return 0
    finally:
        await store.close()
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.auth_cli",
        description="Provision HMI operator accounts in the HMI auth database.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add-user", help="create an operator account")
    add.add_argument("--username", required=True)
    add.add_argument("--name", help="display name (defaults to username)")

    sub.add_parser("list-users", help="list operator accounts")

    reset = sub.add_parser("reset-password", help="set a new password and revoke sessions")
    reset.add_argument("--username", required=True)

    disable = sub.add_parser("disable-user", help="disable an account and revoke sessions")
    disable.add_argument("--username", required=True)

    enable = sub.add_parser("enable-user", help="re-enable a disabled account")
    enable.add_argument("--username", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
