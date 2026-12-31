"""Inspect the shared allowance or install a confirmed grant on the policy host."""
import argparse
import fcntl
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from credit_ledger import Grant, Ledger, Rolling, window
from credits import read_policy

PROVIDERS = ("openai", "anthropic")


def set_grant(root, provider, cents, expiry):
    if provider not in PROVIDERS:
        raise ValueError("unknown provider")
    if cents == 0 and expiry is None:
        limit = 0
    elif expiry == "rolling-31d":
        limit = Rolling(rolling_31d_cents=cents).model_dump()
    else:
        if cents is None or cents <= 0 or not expiry:
            raise ValueError("provide a positive grant in cents and an expiry, or 0 to disable")
        grant = Grant(remaining_cents=cents, expires_at=datetime.fromisoformat(expiry))
        if not window(grant, datetime.now(timezone.utc))[1]:
            raise ValueError("grant must be positive and valid for more than two minutes")
        limit = grant.model_dump(mode="json")

    # Serialize operator changes so updating one provider never undoes another.
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        read_policy(root)
        path = root / "policy.json"
        policy = json.loads(path.read_bytes())
        policy[provider + "_cents"] = limit
        with TemporaryDirectory(dir=root) as tmp:
            staged = Path(tmp) / path.name
            staged.touch(mode=0o600)
            staged.write_text(json.dumps(policy) + "\n")
            read_policy(staged.parent)
            staged.replace(path)
    finally:
        os.close(directory)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=PROVIDERS + ("show",))
    parser.add_argument("cents", nargs="?", type=int, help="total allocation in US cents, 0 disables")
    parser.add_argument("expiry", nargs="?", help="ISO 8601 expiry with timezone or rolling-31d")
    args = parser.parse_args()
    root = Path.home() / ".config/yakgrid-credits"
    try:
        path = root / "usage.sqlite"
        if not path.is_file():
            raise RuntimeError("missing YakGrid usage ledger")
        ledger = Ledger(path)
        if args.provider == "show":
            if args.cents is not None:
                parser.error("show takes no other arguments")
        else:
            set_grant(root, args.provider, args.cents, args.expiry)
        _, limits = read_policy(root)
        print(json.dumps(ledger.status(limits), indent=2))
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
