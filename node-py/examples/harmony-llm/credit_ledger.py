"""Reservations shared by every caller of the credit policy, in USD 0.0000001."""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

LUNA = "gpt-6-luna"
HAIKU = "claude-haiku-5-5"
CENT = 100_000
Cents = Annotated[int, Field(ge=0, le=1_000_000_000)]


class Grant(BaseModel):
    """An operator-confirmed allocation, valid until the provider's actual expiry."""
    model_config = ConfigDict(extra="forbid", strict=True)
    remaining_cents: Cents
    expires_at: AwareDatetime


class Rolling(BaseModel):
    """When the billing anniversary is unknown, cover any 31 consecutive days."""
    model_config = ConfigDict(extra="forbid", strict=True)
    rolling_31d_cents: Cents = Field(gt=0)


Limit = Cents | Grant | Rolling
HOUR = "rolling:"


def oldest_hour(period):
    # Retain the entire cutoff hour. At most 31 * 24 + 1 buckets per provider.
    hour = datetime.fromisoformat(period[len(HOUR):])
    return HOUR + (hour - timedelta(days=31)).isoformat(timespec="hours")


def refusal_window(period):
    # No known renewal for rolling budgets. Reconsider a billing refusal the next UTC day.
    return period.split("T")[0] if period.startswith(HOUR) else period


def window(limit, now):
    if isinstance(limit, Rolling):
        return now.astimezone(timezone.utc).strftime(HOUR + "%Y-%m-%dT%H"), limit.rolling_31d_cents
    if isinstance(limit, Grant):
        expiry = limit.expires_at.astimezone(timezone.utc)
        # Stop before expiry so an in-flight attempt cannot spend the next grant.
        available = limit.remaining_cents if (expiry - now).total_seconds() > 120 else 0
        return expiry.isoformat(), available
    return now.strftime("%Y-%m"), limit


def price(model, prompt, output):
    """Standard tier, including reasoning. Round up cached input and half-units."""
    if any(type(n) is not int or n < 0 for n in (prompt, output)):
        raise ValueError("invalid token counts")
    if model == LUNA and prompt > 272_000:
        return 2 * prompt + (15 * output + 1) // 2
    if model == HAIKU and prompt > 100_000:
        return 5 * prompt + 25 * output
    return prompt + 5 * output


class Ledger:
    """Only the current window per model is kept. Failed or lost calls stay reserved."""
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS spend (month TEXT, model TEXT, "
                       "amount INTEGER NOT NULL, PRIMARY KEY(month, model))")
            db.execute("CREATE TABLE IF NOT EXISTS exhausted (model TEXT PRIMARY KEY, period TEXT)")

    def reserve(self, period, model, amount, cents):
        if cents == 0:
            return False
        with closing(sqlite3.connect(self.path)) as db, db:
            if period.startswith(HOUR):
                # A single dated or monthly budget can already have charges when we
                # switch to rolling. Carry its full balance into the first hour.
                db.execute("UPDATE exhausted SET period=? WHERE model=? AND period IN "
                           "(SELECT month FROM spend WHERE model=? AND month NOT LIKE 'rolling:%')",
                           (refusal_window(period), model, model))
                db.execute("UPDATE spend SET month=? WHERE model=? AND month NOT LIKE 'rolling:%'",
                           (period, model))
                db.execute("DELETE FROM spend WHERE model=? AND month<?", (model, oldest_hour(period)))
            else:
                db.execute("DELETE FROM spend WHERE model=? AND month<>?", (model, period))
            db.execute("INSERT OR IGNORE INTO spend VALUES (?, ?, 0)", (period, model))
            if db.execute("SELECT 1 FROM exhausted WHERE model=? AND period=?",
                          (model, refusal_window(period))).fetchone():
                return False
            return db.execute("UPDATE spend SET amount=amount+? WHERE month=? AND model=? AND "
                              "(SELECT sum(amount) FROM spend WHERE model=?)+?<=?",
                              (amount, period, model, model, amount, cents * CENT)).rowcount == 1

    def settle(self, period, model, reserved, usage, *, exhausted=False):
        cost = price(model, usage["prompt_tokens"], usage["completion_tokens"])
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute("UPDATE spend SET amount=amount+? WHERE month=? AND model=?",
                                 (cost - reserved, period, model))
            if changed.rowcount and exhausted:
                db.execute("INSERT OR REPLACE INTO exhausted VALUES (?, ?)", (model, refusal_window(period)))

    def status(self, limits):
        now = datetime.now(timezone.utc)
        with closing(sqlite3.connect(self.path)) as db:
            rows = {(model, period): value for model, period, value in
                    db.execute("SELECT model,month,amount FROM spend")}
            blocked = dict(db.execute("SELECT model,period FROM exhausted"))
        result = {}
        for model, limit in limits.items():
            period, cents = window(limit, now)
            exhausted = blocked.get(model) == refusal_window(period)
            if isinstance(limit, Rolling):
                cutoff = oldest_hour(period)
                active = {p: a for (m, p), a in rows.items() if m == model and
                          (not p.startswith(HOUR) or p >= cutoff)}
                amount = sum(active.values())
                exhausted = exhausted or blocked.get(model) in active
                kind = "rolling_31d"
            else:
                amount = rows.get((model, period), 0)
                kind = "grant" if isinstance(limit, Grant) else "utc_month" if limit else "disabled"
            state = {"period": period, "spent_or_reserved_usd": amount / (100 * CENT),
                     "exhausted": exhausted, "budget_type": kind, "budget_usd": cents / 100}
            state["estimated_remaining_usd"] = (0 if state["exhausted"] else
                                                max(0, cents * CENT - amount) / (100 * CENT))
            result[model] = state
        return result
