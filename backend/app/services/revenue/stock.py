"""Stock value per org day, read at each Zoho item sweep, and the filament the books destocked against the print log's."""

import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from backend.app.models.settings import Settings
from backend.app.services.revenue.config import REVENUE_FILAMENT_ACCOUNT_ID
from backend.app.services.revenue.scope import ScopeItem, classify_revenue_item, service_nature, unit_cost_of

STOCK_HISTORY_KEY = "revenue_stock_history"
GAP_MONTHS = 3


def _number(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _text(v) -> str | None:
    return (v or "").strip() or None


def stock_snapshot(items: list[dict]) -> dict:
    """Value of the in-scope stock from raw Zoho item rows, at cost and at the sale price (both before tax).

    An item in stock without a known cost is left out of both sides, so the gap between them stays a margin, and
    counted in `noCost`. shortcut: scope by item facts only, a manual include/exclude decision is not read here;
    read the decisions once someone decides on an item that is kept in stock.
    """
    cost = sale = 0.0
    no_cost = 0
    for it in items:
        qty = _number(it.get("stock_on_hand"))
        if qty <= 0:
            continue
        name = it.get("name") or ""
        nature = service_nature(name, it.get("account_id"), _text(it.get("cf_nature_du_produit")))
        scope_item = ScopeItem(item_id=str(it.get("item_id")), name=name, brand=_text(it.get("brand")), nature=nature)
        if not classify_revenue_item(scope_item, None).included:
            continue
        unit = unit_cost_of(it.get("purchase_rate"), it.get("cf_prix_dealer_usd_unformatted"))
        if unit is None:
            no_cost += 1
            continue
        cost += qty * unit
        sale += qty * _number(it.get("rate"))
    return {"cost": round(cost), "sale": round(sale), "noCost": no_cost}


async def read_stock_history(conn: AsyncConnection) -> list[dict]:
    """[{day, cost, sale, noCost}], oldest first; a day nobody opened the page has no row."""
    raw = (await conn.execute(select(Settings.value).where(Settings.key == STOCK_HISTORY_KEY))).scalar_one_or_none()
    return [{"day": day, **snap} for day, snap in sorted(json.loads(raw).items())] if raw else []


async def save_stock_day(db, day: str, snap: dict) -> None:
    """The day's last sweep wins."""
    row = (await db.execute(select(Settings).where(Settings.key == STOCK_HISTORY_KEY))).scalar_one_or_none()
    history = json.loads(row.value) if row and row.value else {}
    history[day] = snap
    if row is None:
        db.add(Settings(key=STOCK_HISTORY_KEY, value=json.dumps(history)))
    else:
        row.value = json.dumps(history)
    await db.commit()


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
