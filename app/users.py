"""People who may sign in to this instance, and the shell commands that manage them.

Each instance has its own ``app_users`` table, so a person exists only where
they were added: B's user cannot open A unless A's owner adds them there too.
The env login (DASHBOARD_USERNAME/DASHBOARD_PASSWORD) keeps working as the
owner account.

    docker compose exec bot python -m app.users add NAME [--display "Name"]
    docker compose exec bot python -m app.users passwd NAME
    docker compose exec bot python -m app.users disable NAME
    docker compose exec bot python -m app.users list

Passwords are read with getpass (never argv, so never in shell history) and
stored as scrypt hashes.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import secrets
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any, Optional

_N, _R, _P = 2 ** 14, 8, 1
MIN_PASSWORD = 10


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${h.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, want = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r),
                             p=int(p), dklen=len(bytes.fromhex(want)))
        return hmac.compare_digest(got, bytes.fromhex(want))
    except Exception:
        return False


# A hash to verify against when the username is unknown, so a miss costs the
# same time as a wrong password and usernames can't be probed by timing.
_DUMMY = hash_password(secrets.token_hex(8))


def any_users(db: Any) -> bool:
    from app.storage import AppUser
    try:
        return db.query(AppUser.id).filter(AppUser.disabled == False).first() is not None  # noqa: E712
    except Exception:
        return False


def login_required(db: Any, settings: Any) -> bool:
    """False only in dev mode: no env password AND no person added."""
    return bool(settings.DASHBOARD_PASSWORD) or any_users(db)


def authenticate(db: Any, settings: Any, username: str, password: str) -> Optional[str]:
    """The username to stamp on the session, or None. '' = the env owner."""
    from app.storage import AppUser
    u = db.query(AppUser).filter(AppUser.username == username.strip().lower()).first()
    if u is not None:
        ok = verify_password(password, u.pw_hash)
        return u.username if ok and not u.disabled else None
    verify_password(password, _DUMMY)
    if settings.DASHBOARD_PASSWORD and hmac.compare_digest(
            username.encode(), settings.DASHBOARD_USERNAME.encode()) and hmac.compare_digest(
            password.encode(), settings.DASHBOARD_PASSWORD.encode()):
        return ""
    if not login_required(db, settings):
        return ""                                     # dev mode
    return None


# ── sign-in throttle: 5 failures per client per 10 minutes ───────────────────
_FAILS: dict[str, deque] = defaultdict(deque)
_FAIL_LOCK = threading.Lock()
FAIL_LIMIT, FAIL_WINDOW = 5, 600.0


def throttled(client: str, now: Optional[float] = None) -> bool:
    now = time.monotonic() if now is None else now
    with _FAIL_LOCK:
        q = _FAILS[client]
        while q and now - q[0] > FAIL_WINDOW:
            q.popleft()
        return len(q) >= FAIL_LIMIT


def note_failure(client: str, now: Optional[float] = None) -> None:
    with _FAIL_LOCK:
        _FAILS[client].append(time.monotonic() if now is None else now)


def clear_failures(client: str) -> None:
    with _FAIL_LOCK:
        _FAILS.pop(client, None)


# ── shell ────────────────────────────────────────────────────────────────────

def _ask_password() -> str:
    while True:
        a = getpass.getpass("New password: ")
        if len(a) < MIN_PASSWORD:
            print(f"At least {MIN_PASSWORD} characters.", file=sys.stderr)
            continue
        if a != getpass.getpass("Again: "):
            print("They don't match.", file=sys.stderr)
            continue
        return a


def main(argv: Optional[list[str]] = None, *, session_factory: Any = None,
         ask: Any = _ask_password) -> int:
    from app.storage import AppUser
    ap = argparse.ArgumentParser(prog="python -m app.users")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add"); a.add_argument("username"); a.add_argument("--display", default="")
    sub.add_parser("passwd").add_argument("username")
    sub.add_parser("disable").add_argument("username")
    sub.add_parser("enable").add_argument("username")
    sub.add_parser("list")
    args = ap.parse_args(argv)
    if session_factory is None:
        from sqlalchemy.orm import sessionmaker
        from app.storage import init_db
        session_factory = sessionmaker(bind=init_db())
    with session_factory() as db:
        if args.cmd == "list":
            for u in db.query(AppUser).order_by(AppUser.username):
                print(f"{u.username:20} {u.display_name:20} {'DISABLED' if u.disabled else 'active'}")
            return 0
        name = args.username.strip().lower()
        if not name.replace("_", "").replace("-", "").replace(".", "").isalnum() or len(name) > 64:
            print("Username: letters, digits, . _ - only.", file=sys.stderr)
            return 2
        u = db.query(AppUser).filter(AppUser.username == name).first()
        if args.cmd == "add":
            if u is not None:
                print(f"{name} already exists.", file=sys.stderr)
                return 1
            db.add(AppUser(username=name, display_name=args.display or name,
                           pw_hash=hash_password(ask()), created_at=datetime.now(timezone.utc),
                           disabled=False))
        elif u is None:
            print(f"No user {name}.", file=sys.stderr)
            return 1
        elif args.cmd == "passwd":
            u.pw_hash = hash_password(ask())
        else:
            u.disabled = args.cmd == "disable"
        if args.cmd in ("passwd", "disable"):
            from app.storage import WebSession
            db.query(WebSession).filter(WebSession.username == name).delete()   # sign them out
        db.commit()
        print(f"{args.cmd}: {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
