"""Keep an invoiced order's invoice in step with its lines: units added to a fully invoiced order go on its latest
invoice, even a sent or paid one (the user's choice "for now", despite French rules: an issued invoice should take a
complementary invoice instead; swap this module for that flow when it comes)."""

import logging
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.order_board_event import OrderBoardEvent
from backend.app.services import order_board_sync as sync
from backend.app.services.order_board_actions._common import (
    OrderActionRefused,
    _best_effort_refresh,
    _log,
    _num,
    _reread,
    _stored_order,
    _write,
    confirm_stored_copy,
    writing,
)
from backend.app.services.order_board_payment import _r
from backend.app.services.zoho import ZohoRateLimited, zoho_service

logger = logging.getLogger(__name__)

AMENDED, AMEND_FAILED = "invoice.amended", "invoice.amend_failed"
# Books refuses to change a sent invoice without one (probed live 2026-12-18); a draft needs none.
_REASON = "Ajout d'articles à la commande"
# The input fields of an invoice line kept on the rewrite; computed ones (totals, tax amounts) are left out.
_KEPT = (
    "line_item_id",
    "salesorder_item_id",
    "item_id",
    "name",
    "description",
    "rate",
    "quantity",
    "unit",
    "tax_id",
    "discount",
    "account_id",
    "location_id",
    "item_custom_fields",
    "tags",
    "project_id",
)


def _invoices(order: dict) -> list[dict]:
    return [i for i in order.get("invoices") or [] if i.get("status") != "void"]


def _owed(raw: dict) -> float:
    """Units of an order line still to bill: a cancelled unit is never billed."""
    return _num(raw.get("quantity")) - _num(raw.get("quantity_cancelled")) - _num(raw.get("quantity_invoiced"))


def fully_invoiced(order: dict) -> bool:
    """Every line (services too) invoiced in full, on at least one live invoice."""
    return bool(_invoices(order)) and all(_r(_owed(raw)) <= 0 for raw in order.get("line_items") or [])


def latest_invoice_id(order: dict) -> str | None:
    live = _invoices(order)
    if not live:
        return None
    return max(live, key=lambda i: (i.get("date") or "", i.get("invoice_number") or "")).get("invoice_id")


def _number(order: dict, invoice_id: str | None) -> str:
    return next((i.get("invoice_number") or "" for i in _invoices(order) if i.get("invoice_id") == invoice_id), "")


async def amend_invoice(
    db: AsyncSession, salesorder_id: str, number: str, *, by: str | None
) -> Literal["updated", "failed"]:
    """Put the stored order's uninvoiced units on its latest invoice: a raised quantity on the invoice line of the same
    order line, else a new line tied to it (``salesorder_item_id``, so Books counts it invoiced and no handover bills
    it again). The order must have been re-read since its last write. Never raises: the order is already saved."""
    order = await _stored_order(db, salesorder_id)
    invoice_id = latest_invoice_id(order)
    invoice_number = _number(order, invoice_id)
    owed = {
        raw.get("line_item_id"): raw
        for raw in order.get("line_items") or []
        if raw.get("line_item_id") and _r(_owed(raw)) > 0
    }
    if not owed:
        await _log(db, salesorder_id, AMENDED, by, invoice_number=invoice_number, lines=0)
        return "updated"
    try:
        if invoice_id is None:
            raise LookupError("no invoice")
        invoice = await zoho_service.get_invoice_raw(db, invoice_id)
        lines = []
        for line in invoice.get("line_items") or []:
            kept = {k: line[k] for k in _KEPT if line.get(k) not in (None, "")}
            raw = owed.pop(line.get("salesorder_item_id"), None)
            if raw is not None:
                kept["quantity"] = _r(_num(line.get("quantity")) + _owed(raw))
            lines.append(kept)
        for line_id, raw in owed.items():
            lines.append(
                {
                    "salesorder_item_id": line_id,
                    **{
                        k: raw[k]
                        for k in ("item_id", "name", "description", "rate", "unit", "tax_id", "discount")
                        if raw.get(k) not in (None, "")
                    },
                    "quantity": _r(_owed(raw)),
                }
            )
        body: dict = {"customer_id": invoice.get("customer_id") or order.get("customer_id"), "line_items": lines}
        if invoice.get("status") != "draft":
            body["reason"] = _REASON
        saved = await _write(salesorder_id, number, "invoice_amend", zoho_service.update_invoice(db, invoice_id, body))
    except Exception as e:
        if isinstance(e, ZohoRateLimited):
            sync.open_rate_limit_window(e)
        logger.warning(
            "Order board: amending invoice %s of order %s failed (%s)", invoice_number, number, type(e).__name__
        )
        await _log(db, salesorder_id, AMEND_FAILED, by, invoice_number=invoice_number, reason=type(e).__name__)
        return "failed"
    await _log(
        db,
        salesorder_id,
        AMENDED,
        by,
        invoice_number=invoice_number,
        total_from=invoice.get("total"),
        total_to=saved.get("total"),
        lines=len(lines),
    )
    return "updated"


async def invoice_stale(db: AsyncSession, salesorder_id: str) -> bool:
    """The order's last invoice amend failed and none has succeeded since."""
    kind = (
        await db.execute(
            select(OrderBoardEvent.kind)
            .where(OrderBoardEvent.salesorder_id == salesorder_id, OrderBoardEvent.kind.in_((AMENDED, AMEND_FAILED)))
            .order_by(OrderBoardEvent.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return kind == AMEND_FAILED


async def retry_invoice_amend(
    db: AsyncSession, salesorder_id: str, *, by: str | None = None
) -> Literal["updated", "failed"]:
    """Retry the failed amend: the order re-read from Books, then its uninvoiced units put on its latest invoice.
    Refused ``nothing_to_amend`` unless the last amend failed."""
    if not await invoice_stale(db, salesorder_id):
        raise OrderActionRefused("nothing_to_amend")
    with writing(salesorder_id):
        doc = await confirm_stored_copy(db, salesorder_id)
        number = doc.header.get("salesorder_number") or ""
        await _reread(db, salesorder_id)
        result = await amend_invoice(db, salesorder_id, number, by=by)
        if result == "updated":
            await _best_effort_refresh(db, salesorder_id, number)
        return result
