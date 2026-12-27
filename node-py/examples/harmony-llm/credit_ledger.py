"""Reservations shared by every caller of the credit policy, in USD 0.0000001."""
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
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


Limit = Cents | Grant


def window(limit, now):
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
            db.execute("DELETE FROM spend WHERE model=? AND month<>?", (model, period))
            db.execute("INSERT OR IGNORE INTO spend VALUES (?, ?, 0)", (period, model))
            if db.execute("SELECT 1 FROM exhausted WHERE model=? AND period=?", (model, period)).fetchone():
                return False
            return db.execute("UPDATE spend SET amount=amount+? WHERE month=? AND model=? "
                              "AND amount+?<=?", (amount, period, model, amount, cents * CENT)).rowcount == 1

    def settle(self, period, model, reserved, usage, *, exhausted=False):
        cost = price(model, usage["prompt_tokens"], usage["completion_tokens"])
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute("UPDATE spend SET amount=amount+? WHERE month=? AND model=?",
                                 (cost - reserved, period, model))
            if changed.rowcount and exhausted:
                db.execute("INSERT OR REPLACE INTO exhausted VALUES (?, ?)", (model, period))

    def status(self, limits):
        now = datetime.now(timezone.utc)
        with closing(sqlite3.connect(self.path)) as db:
            rows = {(model, period): value for model, period, value in
                    db.execute("SELECT model,month,amount FROM spend")}
            blocked = dict(db.execute("SELECT model,period FROM exhausted"))
        result = {}
        for model, limit in limits.items():
            period, cents = window(limit, now)
            amount = rows.get((model, period), 0)
            state = {"period": period, "spent_or_reserved_usd": amount / (100 * CENT),
                     "exhausted": blocked.get(model) == period}
            state["budget_type"] = ("grant" if isinstance(limit, Grant) else
                                    "utc_month" if limit else "disabled")
            state["estimated_remaining_usd"] = (0 if state["exhausted"] else
                                                max(0, cents * CENT - amount) / (100 * CENT))
            result[model] = state
        return result
