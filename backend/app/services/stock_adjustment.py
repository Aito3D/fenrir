"""Stock adjustments written to Zoho Books from a list of 3D products: one quantity adjustment per day and reason.

The first list of the day creates the document, the next ones with the same reason edit it, whoever made it.
"""

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass
from typing import Literal

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.services import order_board_sync as sync
from backend.app.services.order_board_sync._common import ITEM_BATCH
from backend.app.services.revenue import store
from backend.app.services.revenue.dates import org_today
from backend.app.services.revenue.scope import RevenueDecision, ScopeItem, classify_revenue_item
from backend.app.services.zoho import ZohoAmbiguous, ZohoUnreachable, ZohoUpstreamError, zoho_service

logger = logging.getLogger(__name__)

LOCATION_ID = "66407000000220117"  # SARL O'SEA
MAX_LINES = 100
REREAD_PAUSE_S = 3.0  # Books may apply a write a moment after its answer was lost
_send_lock = asyncio.Lock()


@dataclass(frozen=True)
class Reason:
    """A Books adjustment reason and the account of its latest use there. Books silently replaces a wrong id."""

    label: str
    reason_id: str
    account_id: str


REASONS = (
    Reason("Mise en Production", "66407000008724542", "66407000000072209"),
    Reason("Réévaluation du stock", "66407000000030131", "66407000000000509"),
    Reason("Erreur de comptage STOCK", "66407000001701278", "66407000000043003"),
    Reason("Immobilisation (Actif fixe)", "66407000008724098", "66407000003055313"),
    Reason("Utilisation EPV", "66407000008835654", "66407000000072157"),
)

# What an existing line is sent back with; the rest of a Books line is computed there.
_LINE_FIELDS = (
    "line_item_id",
    "item_id",
    "quantity_adjusted",
    "adjustment_account_id",
    "location_id",
    "description",
    "tags",
    "project_id",
    "item_custom_fields",
    "serial_numbers",
)


@dataclass(frozen=True)
class Line:
    """``value`` is a movement (``delta``) or a counted quantity (``count``); ``expected_stock`` is the stock the
    operator confirmed against."""

    item_id: str
    mode: Literal["delta", "count"]
    value: int
    expected_stock: float


def in_scope(item: dict, decision: RevenueDecision | None) -> bool:
    """A 3D product by the /revenue rule, whose stock Books tracks. ``item`` is a Books item or its catalogue copy."""
    if (
        item.get("stock_on_hand") is None
        or item.get("track_inventory") is False
        or (item.get("product_type") or "").endswith("service")
    ):
        return False
    scope = ScopeItem(
        item_id=str(item.get("item_id") or ""),
        name=item.get("name") or "",
        brand=item.get("brand"),
        nature=item.get("cf_nature_du_produit"),
    )
    return classify_revenue_item(scope, decision).included


def delta_of(line: Line, live: float) -> float:
    return line.value if line.mode == "delta" else round(line.value - live, 6)


def merge_lines(existing: list[dict], deltas: dict[str, float], reason: Reason) -> list[dict]:
    """The document's lines with ``deltas`` added: an item already there at our location is summed, a line brought to
    0 is left out (which removes it), the others go back as they were."""
    left = dict(deltas)
    lines = []
    for old in existing:
        line = {k: old[k] for k in _LINE_FIELDS if old.get(k) not in (None, "", [])}
        if old.get("location_id") == LOCATION_ID and old["item_id"] in left:
            line["quantity_adjusted"] = round(old["quantity_adjusted"] + left.pop(old["item_id"]), 6)
            if line["quantity_adjusted"] == 0:
                continue
        lines.append(line)
    return lines + [
        {
            "item_id": item_id,
            "quantity_adjusted": delta,
            "adjustment_account_id": reason.account_id,
            "location_id": LOCATION_ID,
        }
        for item_id, delta in left.items()
    ]


def pick_todays(rows: list[dict], reason: Reason, today: str) -> str | None:
    """Id of today's latest adjustment with this reason. List rows name the reason but not its id."""
    matching = [
        r
        for r in rows
        if r.get("date") == today
        and r.get("reason") == reason.label
        and r.get("adjustment_type") == "quantity"
        and r.get("location_id") == LOCATION_ID
    ]
    if not matching:
        return None
    return str(max(matching, key=lambda r: r.get("created_time") or "")["inventory_adjustment_id"])


class StockRefused(Exception):
    """The list was not sent, or its outcome is unknown (``unclear``). ``items`` are the lines concerned."""

    def __init__(self, code: str, items: list[dict] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.items = items or []


async def read_decisions(db: AsyncSession) -> dict[str, RevenueDecision]:
    return {d.item_id: d for d in await store.read_decisions(await db.connection())}


async def live_items(db: AsyncSession, ids: list[str]) -> list[dict]:
    """These items as Books has them now; one deleted or made inactive there is left out."""
    found: list[dict] = []
    for start in range(0, len(ids), ITEM_BATCH):
        found += await zoho_service.list_items_by_ids(db, ids[start : start + ITEM_BATCH])
    return [i for i in found if (i.get("status") or "active") == "active"]


async def _find_todays(db: AsyncSession, reason: Reason, today: str) -> tuple[dict | None, set[str]]:
    """Today's document with this reason, and the ids of every listed adjustment."""
    rows = await zoho_service.list_inventory_adjustments(db)
    found = pick_todays(rows, reason, today)
    doc = await zoho_service.get_inventory_adjustment(db, found) if found else None
    if doc is not None and str(doc.get("reason_id")) != reason.reason_id:
        doc = None  # another reason with the same label
    return doc, {str(r["inventory_adjustment_id"]) for r in rows}


async def todays_adjustment(db: AsyncSession, reason: Reason) -> dict | None:
    return (await _find_todays(db, reason, org_today()))[0]


def _totals(lines: list[dict]) -> dict[str, float]:
    totals: Counter[str] = Counter()
    for line in lines:
        totals[line["item_id"]] += line["quantity_adjusted"]
    return {item_id: round(quantity, 6) for item_id, quantity in totals.items()}


async def _checked_lines(db: AsyncSession, lines: list[Line]) -> dict[str, float]:
    """The movement of each line against live stock, zeros left out; refuses the whole list on the first problem."""
    live = {str(i["item_id"]): i for i in await live_items(db, [ln.item_id for ln in lines])}
    decisions = await read_decisions(db)

    def refuse(code: str, bad: list[Line]) -> None:
        if bad:
            items = [{"id": b.item_id, "stock": live.get(b.item_id, {}).get("stock_on_hand")} for b in bad]
            raise StockRefused(code, items)

    refuse(
        "unknown_item",
        [ln for ln in lines if ln.item_id not in live or not in_scope(live[ln.item_id], decisions.get(ln.item_id))],
    )
    refuse("serial_tracked", [ln for ln in lines if live[ln.item_id].get("track_serial_number")])
    stock = {ln.item_id: float(live[ln.item_id]["stock_on_hand"]) for ln in lines}
    refuse("stock_changed", [ln for ln in lines if abs(stock[ln.item_id] - ln.expected_stock) > 1e-6])
    deltas = {ln.item_id: delta_of(ln, stock[ln.item_id]) for ln in lines}
    refuse("below_zero", [ln for ln in lines if deltas[ln.item_id] < 0 and stock[ln.item_id] + deltas[ln.item_id] < 0])
    return {item_id: delta for item_id, delta in deltas.items() if delta != 0}


async def _landed(
    db: AsyncSession, reason: Reason, today: str, edited: dict | None, known: set[str], expected: dict[str, float]
) -> dict:
    """After a write whose answer was lost: the document if Books applied it. Only reads, never writes again."""
    try:
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(REREAD_PAUSE_S)
            if edited is not None:
                doc = await zoho_service.get_inventory_adjustment(db, edited["inventory_adjustment_id"])
                now = _totals(doc.get("line_items") or [])
                if now == expected:
                    return doc
                if now != _totals(edited["line_items"]):
                    raise StockRefused("unclear")
                continue
            rows = await zoho_service.list_inventory_adjustments(db)
            for row in rows:
                adjustment_id = str(row["inventory_adjustment_id"])
                if adjustment_id in known or pick_todays([row], reason, today) is None:
                    continue
                doc = await zoho_service.get_inventory_adjustment(db, adjustment_id)
                if _totals(doc.get("line_items") or []) == expected:
                    return doc
    except ZohoUpstreamError as e:
        raise StockRefused("unclear") from e
    raise StockRefused("unclear")  # Books may still apply a write it was slow to answer


async def send(db: AsyncSession, reason: Reason, lines: list[Line], *, by: str | None) -> dict:
    """Write the list to Books: into today's document with this reason, or a new one. All or nothing."""
    if _send_lock.locked():
        raise StockRefused("busy")
    async with _send_lock:
        with sync._busy_on_rate_limit("stock-adjustment"):
            return await _send(db, reason, lines, by)


async def _send(db: AsyncSession, reason: Reason, lines: list[Line], by: str | None) -> dict:
    deltas = await _checked_lines(db, lines)
    skipped = len(lines) - len(deltas)
    if not deltas:
        return {"adjustment_id": None, "created": False, "sent": 0, "skipped": skipped}

    today = org_today()
    edited, known = await _find_todays(db, reason, today)
    merged = merge_lines(edited.get("line_items") or [], deltas, reason) if edited else []
    if not merged or len(merged) > MAX_LINES:
        # Nothing to edit, or the edit would empty the document or overfill it: the list gets its own.
        edited, merged = None, merge_lines([], deltas, reason)
    body = {
        "date": today,
        "reason": reason.label,
        "reason_id": reason.reason_id,
        "adjustment_type": "quantity",
        "adjustment_account_id": reason.account_id,
        "location_id": LOCATION_ID,
        "line_items": merged,
        **{k: edited[k] for k in ("description", "reference_number", "custom_fields") if edited and edited.get(k)},
    }
    expected = _totals(merged)
    try:
        if edited is not None:
            doc = await zoho_service.update_inventory_adjustment(db, edited["inventory_adjustment_id"], body)
        else:
            doc = await zoho_service.create_inventory_adjustment(db, body)
    except (ZohoUnreachable, ZohoAmbiguous) as e:
        if isinstance(e.__cause__, (httpx.ConnectError, httpx.ConnectTimeout)):
            raise StockRefused("not_applied") from e  # it never left
        logger.warning("Stock adjustment: no clear answer from Zoho, reading it back (user=%s)", by or "-")
        doc = await _landed(db, reason, today, edited, known, expected)
    if doc.get("line_items") and _totals(doc["line_items"]) != expected:
        logger.error("Stock adjustment %s does not hold the lines sent", doc.get("inventory_adjustment_id"))
        raise StockRefused("unclear")

    adjustment_id = str(doc.get("inventory_adjustment_id") or (edited or {}).get("inventory_adjustment_id") or "")
    logger.info(
        "Stock adjustment: user=%s adjustment=%s reason=%s lines=%d created=%s",
        by or "-",
        adjustment_id,
        reason.label,
        len(deltas),
        edited is None,
    )
    try:
        await sync.shift_stock(db, deltas)
    except Exception:  # the adjustment is in Books: a stale local copy must not read as a failed send
        await db.rollback()
        logger.warning("Stock adjustment: the local stock copy was not updated", exc_info=True)
    return {"adjustment_id": adjustment_id, "created": edited is None, "sent": len(deltas), "skipped": skipped}
