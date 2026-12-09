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
STOCK_DETAIL_KEY = "revenue_stock_detail"
TOP_LINES = 15
GAP_MONTHS = 3
HISTORY_MONTHS = 12
PAGE_CAP = 30  # 6 000 items in stock; the org holds ~800
TODAY_TTL = timedelta(hours=6)
ITEMS_TTL = timedelta(days=1)
DAYS_PER_PASS = 3
LOOP_INTERVAL_S = 3600
FIRST_PASS_DELAY_S = 120


def _lines(
    quantities: dict[str, float],
    items: dict[str, ScopeItem],
    decisions: dict[str, RevenueDecision],
    rates: dict[str, float | None],
) -> tuple[list[dict], list[dict]]:
    """The in-scope items in stock as (valued lines, lines without a known cost), both at today's prices."""
    valued, no_cost = [], []
    for item_id, qty in quantities.items():
        item = items.get(item_id)
        if qty <= 0 or not classify_revenue_item(item, decisions.get(item_id)).included:
            continue
        if item is None or item.unit_cost is None:
            no_cost.append({"name": item.name if item else item_id, "units": qty})
            continue
        valued.append(
            {
                "name": item.name,
                "brand": item.brand or "",
                "nature": item.nature or "",
                "units": qty,
                "cost": qty * item.unit_cost,
                "sale": qty * (rates.get(item_id) or 0),
            }
        )
    return valued, no_cost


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
    valued, no_cost = _lines(quantities, items, decisions, rates)
    return {
        "cost": round(sum(v["cost"] for v in valued)),
        "sale": round(sum(v["sale"] for v in valued)),
        "noCost": len(no_cost),
    }


def _grouped(valued: list[dict], key: str) -> list[dict]:
    groups: dict[str, dict] = {}
    for v in valued:
        g = groups.setdefault(v[key], {"name": v[key], "items": 0, "units": 0.0, "cost": 0.0, "sale": 0.0})
        g["items"] += 1
        for k in ("units", "cost", "sale"):
            g[k] += v[k]
    rows = sorted(groups.values(), key=lambda g: -g["cost"])
    return [{**g, "units": round(g["units"]), "cost": round(g["cost"]), "sale": round(g["sale"])} for g in rows]


def stock_detail(
    quantities: dict[str, float],
    items: dict[str, ScopeItem],
    decisions: dict[str, RevenueDecision],
    rates: dict[str, float | None],
) -> dict:
    """What the stock is made of: by brand, by nature, its largest lines at cost and the items without a cost."""
    valued, no_cost = _lines(quantities, items, decisions, rates)
    top = sorted(valued, key=lambda v: -v["cost"])[:TOP_LINES]
    return {
        "byBrand": _grouped(valued, "brand"),
        "byNature": _grouped(valued, "nature"),
        "top": [
            {"name": v["name"], "units": round(v["units"]), "cost": round(v["cost"]), "sale": round(v["sale"])}
            for v in top
        ],
        "noCost": [{"name": n["name"], "units": round(n["units"])} for n in no_cost],
    }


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


async def read_stock_detail(conn: AsyncConnection) -> dict | None:
    """{day, byBrand, byNature, top, noCost} of the last read of today's stock; None before the first one."""
    raw = (await conn.execute(select(Settings.value).where(Settings.key == STOCK_DETAIL_KEY))).scalar_one_or_none()
    return json.loads(raw) if raw else None


async def _put(db, key: str, value: dict) -> None:
    row = (await db.execute(select(Settings).where(Settings.key == key))).scalar_one_or_none()
    if row is None:
        db.add(Settings(key=key, value=json.dumps(value)))
    else:
        row.value = json.dumps(value)


async def refresh(now: datetime | None = None) -> int:
    """Reads the days `days_to_read` asks for and stores their value; returns how many were read."""
    now = now or datetime.now(timezone.utc)
    today = org_today(now)
    async with sync._lane, database.async_session() as db:
        async with store.snapshot() as conn:
            days = days_to_read(await _read_history(conn), today, now)
            # The detail only exists for today's last read: an upgrade or a new day asks for one.
            if today not in days and ((await read_stock_detail(conn)) or {}).get("day") != today:
                days = [today, *days][:DAYS_PER_PASS]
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
            quantities = await _quantities(db, day)
            row = (await db.execute(select(Settings).where(Settings.key == STOCK_HISTORY_KEY))).scalar_one_or_none()
            history = json.loads(row.value) if row and row.value else {}
            history[day] = {**stock_value(quantities, items, decisions, rates), "readAt": now.isoformat()}
            await _put(db, STOCK_HISTORY_KEY, history)
            if day == today:
                await _put(db, STOCK_DETAIL_KEY, {"day": day, **stock_detail(quantities, items, decisions, rates)})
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
