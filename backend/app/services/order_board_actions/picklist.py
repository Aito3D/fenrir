"""A new picklist in Books for an order on the board."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.services import order_board_sync as sync
from backend.app.services.order_board import picked_waiting
from backend.app.services.order_board_actions._common import (
    OrderActionRefused,
    _best_effort_refresh,
    _forget_prep_stamp,
    _lines,
    _log,
    _num,
    _open_picklists,
    _picklist,
    _reread,
    _row,
    _stored_order,
    _wanted,
    _within,
    _write,
    confirm_stored_copy,
    writing,
)
from backend.app.services.order_board_payment import _r
from backend.app.services.revenue.dates import org_today
from backend.app.services.zoho import ZohoAmbiguous, ZohoUnreachable, ZohoUpstreamError, zoho_service


async def _pickable(
    db: AsyncSession, salesorder_id: str, row: dict, order: dict, force: frozenset[str] = frozenset()
) -> tuple[dict, dict[str, float]]:
    """Books' own picklist draft for the order and, per line, what a new picklist may hold: what Books still
    offers (units already on a picklist are not), never above what the shelf covers once the units picked and
    not boxed yet are set aside. A forced line ignores the shelf (Books' stock figure can be wrong)."""
    with sync._busy_on_rate_limit(salesorder_id):
        prefill = await zoho_service.picklist_prefill(db, salesorder_id) or {}
    shelf = {line["id"]: line["packable"] for line in row["lines"]}
    held = picked_waiting(order)
    books: dict[str, float] = {}
    for line in prefill.get("line_items") or []:
        if line.get("salesorder_id") == salesorder_id and line.get("so_line_item_id"):
            line_id = line["so_line_item_id"]
            books[line_id] = books.get(line_id, 0.0) + _num(line.get("quantity_to_be_picked"))
    offered = {
        line_id: _r(units if line_id in force else min(units, shelf.get(line_id, 0.0) - held.get(line_id, 0.0)))
        for line_id, units in books.items()
    }
    return prefill, {line_id: units for line_id, units in offered.items() if units > 0}


async def picklist_preview(db: AsyncSession, salesorder_id: str) -> dict:
    """What a new picklist of this order may hold. Reads only."""
    order = await _stored_order(db, salesorder_id)
    row = await _row(db, salesorder_id)
    if _open_picklists(order):
        raise OrderActionRefused("picklist_open")
    if sync.zoho_busy():
        raise sync.ZohoBusy(salesorder_id)
    return {"lines": _lines((await _pickable(db, salesorder_id, row, order))[1])}


async def create_picklist(
    db: AsyncSession,
    salesorder_id: str,
    quantities: dict[str, float],
    *,
    force: frozenset[str] = frozenset(),
    by: str | None = None,
) -> dict:
    """Create a picklist in Books for the given line quantities; returns its ``id`` and ``number``."""
    with writing(salesorder_id):
        doc = await confirm_stored_copy(db, salesorder_id)
        row = await _row(db, salesorder_id)
        number = row.get("number") or ""
        wanted = _wanted(quantities)
        # One at a time: what an open picklist holds is not on the stored order, so the shelf could not be shared.
        if _open_picklists(doc.detail or {}):
            raise OrderActionRefused("picklist_open")
        prefill, offered = await _pickable(db, salesorder_id, row, doc.detail or {}, force)
        _within(wanted, offered, {line["id"] for line in row["lines"]})
        body = {
            "date": org_today(),
            "location_id": prefill.get("location_id"),
            "parent_entity": "salesorder",
            "group_by": "none",
            "line_items": [
                {
                    "salesorder_id": salesorder_id,
                    "so_line_item_id": line_id,
                    "quantity_to_be_picked": q,
                    "quantity_picked": 0,
                }
                for line_id, q in wanted.items()
            ],
        }
        try:
            picklist = await _write(salesorder_id, number, "picklist", zoho_service.create_picklist(db, body))
        except ZohoUpstreamError:
            await _best_effort_refresh(db, salesorder_id, number)  # a timeout can mean Books did create it
            raise
        forced: dict[str, Any] = {"forced": sorted(force & wanted.keys())} if force & wanted.keys() else {}
        await _log(
            db,
            salesorder_id,
            "picklist.created",
            by,
            picklist=picklist.get("picklist_number") or "",
            units=_r(sum(wanted.values())),
            **forced,
        )
        await _best_effort_refresh(db, salesorder_id, number)
    return {"id": picklist.get("picklist_id") or "", "number": picklist.get("picklist_number") or ""}


async def cancel_picklist(db: AsyncSession, salesorder_id: str, picklist_id: str, *, by: str | None = None) -> None:
    """Delete an open picklist of this order in Books and drop the "sheet printed" stamp, so the order can be edited
    and prepared again. Refused once a parcel holds some of its units (``picklist_packed``: edit or delete the parcel
    first) and for a picklist that also holds another order's lines (``picklist_shared``)."""
    with writing(salesorder_id):
        doc = await confirm_stored_copy(db, salesorder_id)
        number = doc.header.get("salesorder_number") or ""
        order = await _reread(db, salesorder_id)  # Books may have boxed or completed it since the stored copy
        # A completed one too: a parcel that failed after its picklist was completed leaves picked units no other
        # action can free. Units in a box are still refused below.
        if not any(p.get("picklist_id") == picklist_id for p in order.get("picklists") or []):
            raise OrderActionRefused("unknown_picklist")
        picklist = await _picklist(db, order, picklist_id)
        rows = picklist.get("line_items") or []
        if any(r.get("salesorder_id") != salesorder_id for r in rows):
            raise OrderActionRefused("picklist_shared")
        if any(_num(r.get("quantity_packed")) > 0 for r in rows):
            raise OrderActionRefused("picklist_packed")
        try:
            await _write(salesorder_id, number, "delete_picklist", zoho_service.delete_picklist(db, picklist_id))
        except ZohoUpstreamError as e:
            refreshed = await _best_effort_refresh(db, salesorder_id, number)  # a timeout can mean Books did delete it
            if not (
                refreshed
                and isinstance(e, ZohoUnreachable | ZohoAmbiguous)
                and not any(
                    p.get("picklist_id") == picklist_id
                    for p in (await _stored_order(db, salesorder_id)).get("picklists") or []
                )
            ):
                raise
            await _forget_prep_stamp(db, salesorder_id, number)
            await _log(db, salesorder_id, "picklist.cancelled", by, picklist=picklist.get("picklist_number") or "")
            return
        await _forget_prep_stamp(db, salesorder_id, number)
        await _log(db, salesorder_id, "picklist.cancelled", by, picklist=picklist.get("picklist_number") or "")
        await _best_effort_refresh(db, salesorder_id, number)
