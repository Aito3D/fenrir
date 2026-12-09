"""Stock value over time, read from Zoho's inventory valuation report, and the filament the books destocked against
the print log's.

Zoho answers the quantities in stock as of any past day, so the history needs no page visit: a loop started with
the app reads today's stock a few times a day and fills the month ends of the last 12 months once.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from backend.app.core import database
from backend.app.models.revenue import RevenueItem
from backend.app.models.settings import Settings
from backend.app.services.revenue import cash, store, sync
from backend.app.services.revenue.config import REVENUE_FILAMENT_ACCOUNT_ID
from backend.app.services.revenue.dates import add_days, org_today
from backend.app.services.revenue.scope import RevenueDecision, ScopeItem, classify_revenue_item
from backend.app.services.zoho import ZohoNotConfiguredError, ZohoUpstreamError, zoho_service

logger = logging.getLogger(__name__)

STOCK_HISTORY_KEY = "revenue_stock_history"
GAP_MONTHS = 3
HISTORY_MONTHS = 12
PAGE_CAP = 30  # 6 000 items in stock; the org holds ~800
TODAY_TTL = timedelta(hours=6)
ITEMS_TTL = timedelta(days=1)
DAYS_PER_PASS = 3
LOOP_INTERVAL_S = 3600
FIRST_PASS_DELAY_S = 120


def stock_value(
    quantities: dict[str, float],
    items: dict[str, ScopeItem],
    decisions: dict[str, RevenueDecision],
    rates: dict[str, float | None],
) -> dict:
    """Value of the in-scope stock at cost and at the sale price, both at today's prices (before tax).

    Zoho's own asset value is its purchase cost; the shop's cost price is the dealer price, so quantities are
    valued here like a sale's cost is. An item in stock without a known cost is left out of both sides, so the gap
    between them stays a margin, and counted in `noCost`.
    """
    cost = sale = 0.0
    no_cost = 0
    for item_id, qty in quantities.items():
        item = items.get(item_id)
        if qty <= 0 or not classify_revenue_item(item, decisions.get(item_id)).included:
            continue
        if item is None or item.unit_cost is None:
            no_cost += 1
            continue
        cost += qty * item.unit_cost
        sale += qty * (rates.get(item_id) or 0)
    return {"cost": round(cost), "sale": round(sale), "noCost": no_cost}


def days_to_read(history: dict[str, dict], today: str, now: datetime) -> list[str]:
    """Today when its last read is old, then the missing month ends of the last 12 months, newest first."""
    days = []
    read_at = (history.get(today) or {}).get("readAt")
    if not read_at or now - datetime.fromisoformat(read_at) > TODAY_TTL:
        days.append(today)
    month_ends = [add_days(f"{m}-01", -1) for m in cash.last_months(today, HISTORY_MONTHS)]
    days += [d for d in reversed(month_ends) if d not in history]
    return days[:DAYS_PER_PASS]


async def _quantities(db, day: str) -> dict[str, float]:
    """Item id → quantity in stock as of `day`. The report comes largest first, so the first empty item ends it."""
    out: dict[str, float] = {}
    for page in range(1, PAGE_CAP + 1):
        rows, more = await sync._paced(zoho_service.inventory_valuation_page, db, day, page)
        for r in rows:
            qty = r.get("quantity_available") or 0
            if qty <= 0:
                return out
            out[str(r.get("item_id"))] = float(qty)
        if not more:
            return out
    raise ZohoUpstreamError(f"Zoho stock report for {day} has more than {PAGE_CAP} pages")


async def _read_history(conn: AsyncConnection) -> dict[str, dict]:
    raw = (await conn.execute(select(Settings.value).where(Settings.key == STOCK_HISTORY_KEY))).scalar_one_or_none()
    return json.loads(raw) if raw else {}


async def read_stock_history(conn: AsyncConnection) -> list[dict]:
    """[{day, cost, sale, noCost}], oldest first: month ends, then every day since the loop runs."""
    return [
        {"day": day, **{k: v for k, v in snap.items() if k != "readAt"}}
        for day, snap in sorted((await _read_history(conn)).items())
    ]


async def refresh(now: datetime | None = None) -> int:
    """Reads the days `days_to_read` asks for and stores their value; returns how many were read."""
    now = now or datetime.now(timezone.utc)
    today = org_today(now)
    async with sync._lane, database.async_session() as db:
        async with store.snapshot() as conn:
            days = days_to_read(await _read_history(conn), today, now)
            synced_at = await store.items_synced_at(conn)
        if not days:
            return 0
        async with store.snapshot() as conn:
            rates = {r.item_id: r.rate for r in await conn.execute(select(RevenueItem.item_id, RevenueItem.rate))}
        # Scope, cost and sale price come from the item table, which otherwise only moves while /revenue is read.
        # A table swept before it kept the sale price has none: every stock would be worth 0 at sale.
        if not synced_at or now - datetime.fromisoformat(synced_at) > ITEMS_TTL or not any(rates.values()):
            await sync.refresh_revenue_items(db, now)
        async with store.snapshot() as conn:
            items = await store.read_scope_items(conn)
            decisions = {d.item_id: d for d in await store.read_decisions(conn)}
            rates = {r.item_id: r.rate for r in await conn.execute(select(RevenueItem.item_id, RevenueItem.rate))}
        for day in days:
            snap = stock_value(await _quantities(db, day), items, decisions, rates)
            row = (await db.execute(select(Settings).where(Settings.key == STOCK_HISTORY_KEY))).scalar_one_or_none()
            history = json.loads(row.value) if row and row.value else {}
            history[day] = {**snap, "readAt": now.isoformat()}
            if row is None:
                db.add(Settings(key=STOCK_HISTORY_KEY, value=json.dumps(history)))
            else:
                row.value = json.dumps(history)
            await db.commit()
    return len(days)


_task: asyncio.Task | None = None


async def _loop() -> None:
    await asyncio.sleep(FIRST_PASS_DELAY_S)
    while True:
        try:
            # A back-fill keeps going pass after pass; once caught up, one look an hour.
            while await refresh() >= DAYS_PER_PASS:
                pass
        except asyncio.CancelledError:
            raise
        except (ZohoNotConfiguredError, sync._BudgetLow):
            pass  # no Zoho account, or its daily budget is low: the next hour tries again
        except Exception as exc:
            logger.warning("Revenue stock refresh failed: %s", sync._public_error(exc))
        await asyncio.sleep(LOOP_INTERVAL_S)


def start() -> None:
    global _task
    if _task is None:
        _task = asyncio.create_task(_loop())


def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        _task = None


def filament_gap(month_buckets: list[dict], books_months: dict, today: str, costs_since: str | None) -> dict | None:
    """The last closed months both sides know: what Zoho booked on the filament account against the grams printed.

    `books_months` is the fixed-accounts cache's `months` ({month: {account id: amount}}). The result itself only
    counts the printed side; a positive gap is filament that left the stock without a print to show for it.
    """
    rows = [
        {
            "month": b["key"],
            "books": round(books_months[b["key"]].get(REVENUE_FILAMENT_ACCOUNT_ID, 0)),
            "printed": round((b.get("costParts") or {}).get("filament", 0)),
        }
        for b in month_buckets
        if b["key"] < today[:7] and costs_since and b["key"] >= costs_since[:7] and b["key"] in books_months
    ][-GAP_MONTHS:]
    if not rows:
        return None
    return {"months": rows, "books": sum(r["books"] for r in rows), "printed": sum(r["printed"] for r in rows)}
