"""Payment routes of the Order Board."""

import asyncio
import contextlib
import math
from contextlib import asynccontextmanager
from datetime import date
from typing import Literal

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes.aito_payments import _check_counter_payment_rate_limit, _heimdall_refusal, _refuse
from backend.app.api.routes.order_board._common import _by, _logged, logger, router
from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.aito_payment_link import AitoPaymentLink
from backend.app.models.user import User
from backend.app.schemas.aito import AitoPaymentLinkView, AitoTerminalPaymentView
from backend.app.services import (
    order_board_sync,
)
from backend.app.services.aito_events import utc_now_naive
from backend.app.services.aito_manual_payments import (
    AmountAboveBalance,
    DuplicateManualPayment,
    ManualPaymentOutcomeUnknown,
    ManualPaymentPartial,
    ManualPaymentUnrecorded,
    record_order_manual_payment,
)
from backend.app.services.aito_payment_documents import DocumentMismatch, resolve_order_document
from backend.app.services.aito_payment_links import (
    OPEN_STATUSES,
    InvoiceLinkExists,
    cancel_order_link,
    create_order_invoice_link,
    current_link,
    link_view,
    retarget_order_link,
)
from backend.app.services.aito_terminal_payments import (
    BLOCKING_STATUSES,
    TerminalInProgress,
    current_terminal_payment,
    refresh_terminal_payment,
    start_order_terminal_payment,
    terminal_view,
    unbooked_terminal_total,
)
from backend.app.services.heimdall import HeimdallNotConfigured, HeimdallRateLimited, HeimdallUpstreamError
from backend.app.services.order_board import order_row
from backend.app.services.order_board_actions._common import _log
from backend.app.services.order_board_payment import order_facts
from backend.app.services.revenue.dates import org_today
from backend.app.services.zoho import ZohoNotConfiguredError, ZohoUpstreamError

_payment_locks: dict[str, list] = {}  # salesorder_id -> [lock, callers holding or waiting]; dropped by the last one


@asynccontextmanager
async def _order_payment_lock(salesorder_id: str, *, wait: bool):
    """One lock per order for the manual payment and the terminal start, so the checks and the write of one
    cannot interleave with the other. `wait=False` refuses 409 `terminal_in_progress` instead of queueing."""
    entry = _payment_locks.setdefault(salesorder_id, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        if not wait and entry[0].locked():
            raise _refuse(409, "terminal_in_progress", "A payment is already in progress for this order")
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            _payment_locks.pop(salesorder_id, None)


class OrderPaymentBody(BaseModel):
    amount: int = Field(ge=1, le=999_999_999_999)


class OrderTerminalBody(OrderPaymentBody):
    # A pending payment link refuses the terminal (409 link_open) unless this asks to cancel it first.
    cancel_link: bool = False


class OrderManualPaymentBody(OrderPaymentBody):
    mode: Literal["card", "cheque", "cash"]
    reference: str | None = Field(default=None, max_length=64)


class OrderPaymentLinkView(AitoPaymentLinkView):
    document_number: str | None


class OrderPaymentTarget(BaseModel):
    kind: Literal["invoice", "retainer", "quote", "salesorder"] | None
    document_id: str | None
    number: str | None
    max_amount: int | None
    left: float
    link: OrderPaymentLinkView | None


def _balance(doc: dict) -> float:
    try:
        return float(doc.get("balance") or 0)
    except (TypeError, ValueError):
        return 0.0


def _payable(docs: list[dict] | None) -> dict | None:
    """The newest document with something left to pay; void and draft ones cannot take a payment."""
    open_docs = [d for d in docs or [] if d.get("status") not in ("void", "draft") and _balance(d) > 0]
    return max(open_docs, key=lambda d: str(d.get("date") or ""), default=None)


async def _order_for_payment(db: AsyncSession, salesorder_id: str) -> tuple[dict, dict]:
    """The board row (for a finished order, its row from the stored detail) and the stored sales order."""
    row = await order_board_sync.find_board_row(db, salesorder_id)
    doc = await order_board_sync.find_stored(db, salesorder_id)
    if row is None and doc is not None and doc.detail and await order_board_sync._finished_docs(db, salesorder_id):
        row = order_row(doc.detail, {}, date.fromisoformat(org_today()))
    if row is None or doc is None or not doc.detail:
        raise HTTPException(status_code=404, detail="Order not found.")
    return row, doc.detail


def _target(
    detail: dict, left: int | None
) -> tuple[Literal["invoice", "retainer", "quote", "salesorder"], dict] | None:
    """Design §3: the newest invoice with a balance; else, for an order made from a quote, its open retainer; else
    that quote itself, as in Aito: Heimdall books the payment as a new retainer invoice on it. An order without a
    quote is paid on the sales order itself, booked the same way (the retainer's reference is the order number).
    A quote or a sales order has no balance of its own: it takes at most what the order has left to pay."""
    invoice = _payable(detail.get("invoices"))
    if invoice is not None:
        return "invoice", {**invoice, "id": invoice.get("invoice_id"), "number": invoice.get("invoice_number")}
    # With or without a quote: a deposit invoice raised by a payment that then failed is paid before a second is raised.
    retainer = _payable(detail.get("_retainers"))
    if retainer is not None:
        return "retainer", retainer
    estimate_id = str(detail.get("estimate_id") or "")
    if estimate_id:
        if left:
            number = order_facts(detail)["quote_number"] or estimate_id
            return "quote", {"id": estimate_id, "number": number, "balance": left}
    elif left and detail.get("salesorder_id") and detail.get("salesorder_number"):
        return "salesorder", {"id": detail["salesorder_id"], "number": detail["salesorder_number"], "balance": left}
    return None


def _link_out(link: AitoPaymentLink | None) -> OrderPaymentLinkView | None:
    view = link_view(link)
    if view is None or link is None:
        return None
    return OrderPaymentLinkView(**view.model_dump(), document_number=link.document_number)


def _order_left(row: dict) -> int | None:
    """What is left to pay on the order, rounded like the dialogs' prefill; None for an order without a payment.
    The customer's account credit (``advance``) is not taken off: the customer may pay and keep it."""
    payment = row.get("payment")
    if not payment:
        return None
    gross = _balance({"balance": payment.get("left")}) + _balance({"balance": payment.get("advance")})
    return max(0, math.floor(gross + 0.5))


async def _payment_document(db: AsyncSession, salesorder_id: str, amount: int):
    """The document a charge goes on, and the money guard: never more than its balance, nor than the order has left
    to pay (an invoice raised without drawing the quote's deposit has a balance above what the order still owes)."""
    row, detail = await _order_for_payment(db, salesorder_id)
    left = _order_left(row)
    # A card payment Books has not recorded yet is not in the stored order: without this the full amount could be
    # taken a second time until the next re-read.
    if left is not None:
        left = max(0, left - await unbooked_terminal_total(db, ("order", salesorder_id)))
    if left is not None and amount > left:
        raise _refuse(422, "amount_above_left", f"Amount exceeds what is left to pay on the order ({left})")
    target = _target(detail, left)
    if target is None:
        raise _refuse(409, "no_document", "This order has no invoice or quote left to pay")
    kind, doc = target
    try:
        document = await resolve_order_document(db, detail, kind, str(doc.get("id") or ""))
    except DocumentMismatch as e:
        raise _refuse(422, "document_mismatch", str(e)) from e
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        raise _refuse(502, "upstream", str(e)) from e
    if document.balance is not None and amount > document.balance:
        raise _refuse(422, "amount_above_balance", f"Amount exceeds the balance of {document.balance}")
    return document


@router.get("/orders/{salesorder_id}/payment-target", response_model=OrderPaymentTarget)
async def get_payment_target(
    salesorder_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> OrderPaymentTarget:
    """What the payment buttons would charge (from the stored order, no Zoho call), and the order's current link."""
    row, detail = await _order_for_payment(db, salesorder_id)
    target = _target(detail, _order_left(row))
    link = _link_out(await current_link(db, ("order", salesorder_id), kind=None))
    left = float((row.get("payment") or {}).get("left") or 0)
    if target is None:
        return OrderPaymentTarget(kind=None, document_id=None, number=None, max_amount=None, left=left, link=link)
    kind, doc = target
    return OrderPaymentTarget(
        kind=kind,
        document_id=str(doc.get("id") or ""),
        number=str(doc.get("number") or doc.get("id") or ""),
        max_amount=int(round(_balance(doc))),
        left=left,
        link=link,
    )


@router.post("/orders/{salesorder_id}/payment-link", response_model=OrderPaymentLinkView)
async def create_order_payment_link(
    salesorder_id: str,
    body: OrderPaymentBody,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> OrderPaymentLinkView:
    """An online payment link on the order's document. One link slot per order: a stranded reservation is
    replayed as it was (its document and amount, not this request's), so the answer says what it holds."""
    _check_counter_payment_rate_limit(request, user)
    async with _order_payment_lock(salesorder_id, wait=False):  # held through the reservation and the mint
        document = await _payment_document(db, salesorder_id, body.amount)
        existing = await current_link(db, ("order", salesorder_id), kind=None)
        if _open_link(existing):
            raise _refuse(409, "link_exists", "A payment link is already open for this order")
        # A terminal charge still waiting could settle on top of this link.
        terminal_row = await current_terminal_payment(db, ("order", salesorder_id))
        if terminal_row is not None and terminal_row.status in BLOCKING_STATUSES:
            raise _refuse(409, "terminal_in_progress", "A terminal payment is already in progress for this order")
        try:
            link = await create_order_invoice_link(
                db, salesorder_id, document=document, amount=body.amount, actor_name=_by(user), now=utc_now_naive()
            )
        except InvoiceLinkExists as e:
            raise _refuse(409, "link_exists", str(e)) from e
        except HeimdallNotConfigured as e:
            raise _refuse(502, "not_configured", str(e)) from e
        except HeimdallUpstreamError as e:
            raise _heimdall_refusal(e, invalid_code="invalid") from e
    _logged(user, salesorder_id, "payment_link")
    view = _link_out(link)
    assert view is not None  # a row always has a view
    return view


def _open_link(link: AitoPaymentLink | None) -> bool:
    return link is not None and link.heimdall_id is not None and link.status in OPEN_STATUSES


async def left_before_edit(db: AsyncSession, salesorder_id: str) -> int | None:
    """What the order has left to pay before a line edit, for `link_after_edit`; None when it cannot be read."""
    try:
        return _order_left((await _order_for_payment(db, salesorder_id))[0])
    except HTTPException:
        return None


async def link_after_edit(
    db: AsyncSession, salesorder_id: str, left_before: int | None, user: User | None, *, stale: bool = False
) -> str | None:
    """After a line edit, the order's open link follows the new total, so the customer is never asked the old one.
    A link made for everything left to pay takes the new left; a partial one keeps its amount, lowered to the new
    left when above it. "updated"; "cancelled" when it could not be given the amount (Heimdall refused, nothing
    left to pay, the order now pays on another document, or the order could not be re-read: `stale`) and was
    cancelled instead; "failed" when it could be neither: it still asks the old amount. None when nothing changed
    (no open link, same amount, or the link turned out paid). Never raises: Books has already saved the edit."""
    link = await current_link(db, ("order", salesorder_id), kind=None)
    if link is None or not _open_link(link) or link.status != "pending":
        return None
    amount = 0
    if not stale:
        try:
            row, detail = await _order_for_payment(db, salesorder_id)
        except HTTPException:
            row, detail = {}, {}  # the edit took it off the board: nothing left to ask
        left = _order_left(row) or 0
        target = _target(detail, left)
        if target is not None and str(target[1].get("number") or target[1].get("id") or "") == link.document_number:
            cap = min(left, math.floor(_balance(target[1]) + 0.5))
            amount = cap if link.amount == left_before else min(link.amount, cap)
        if amount == link.amount:
            return None
    now = utc_now_naive()
    outcome = "stale"
    try:
        if amount > 0:
            try:
                outcome = await retarget_order_link(db, link, amount=amount, actor_name=_by(user), now=now)
            except (HeimdallUpstreamError, HeimdallNotConfigured) as e:  # then it must not stay out: cancel it
                logger.warning("order %s: payment link refused its new amount (%s)", salesorder_id, type(e).__name__)
        if outcome == "updated":
            return "updated"
        if outcome == "closed":
            return None  # paid or dead meanwhile: nothing out there asks the old amount
        await db.refresh(link)
        paid = await cancel_order_link(db, link, actor_class="user", actor_name=_by(user), reason="edited", now=now)
        return None if paid else "cancelled"
    except Exception as e:  # Heimdall down, refusing, or not configured: the operator is told the link is wrong
        logger.warning("order %s: payment link not updated after the edit (%s)", salesorder_id, type(e).__name__)
        with contextlib.suppress(Exception):
            await db.rollback()
        return "failed"


def _refuse_authorised(link: AitoPaymentLink | None) -> None:
    """409 `link_paid` for a link whose card was accepted and is being settled: it cannot be cancelled or paid around."""
    if link is not None and link.status == "processing":
        raise _refuse(409, "link_paid", "The payment link has just been paid")


async def _cancel_link(db: AsyncSession, link: AitoPaymentLink, user: User | None) -> None:
    """The operator's cancel of the order's open link; 409 `link_paid` when it turned out paid instead."""
    _refuse_authorised(link)
    try:
        paid = await cancel_order_link(
            db, link, actor_class="user", actor_name=_by(user), reason="operator", now=utc_now_naive()
        )
    except HeimdallNotConfigured as e:
        raise _refuse(502, "not_configured", str(e)) from e
    except HeimdallUpstreamError as e:
        raise _heimdall_refusal(e) from e
    if paid:
        raise _refuse(409, "link_paid", "The payment link has just been paid")


@router.post("/orders/{salesorder_id}/payment-link/cancel", response_model=OrderPaymentLinkView)
async def cancel_order_payment_link(
    salesorder_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> OrderPaymentLinkView:
    """Cancel the order's open payment link (Aito's invoice-link cancel, with the order's history line)."""
    _check_counter_payment_rate_limit(request, user)
    link = await current_link(db, ("order", salesorder_id), kind=None)
    if link is None:
        raise HTTPException(status_code=404, detail="Payment link not found")
    if not _open_link(link):  # dead, or an unminted reservation with nothing at Heimdall to cancel
        raise _refuse(409, "not_cancellable", "This payment link is not open and cannot be cancelled")
    await _cancel_link(db, link, user)
    _logged(user, salesorder_id, "payment_link_cancel")
    await db.refresh(link)
    view = _link_out(link)
    assert view is not None  # a row always has a view
    return view


@router.post("/orders/{salesorder_id}/terminal-payment", response_model=AitoTerminalPaymentView, status_code=201)
async def start_order_terminal_payment_route(
    salesorder_id: str,
    body: OrderTerminalBody,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
):
    """Fire the counter terminal on the order's document. 201 with the row (`processing`); poll the GET below.
    A pending payment link answers 409 `link_open` (the client could pay twice) unless `cancel_link` cancels it first."""
    _check_counter_payment_rate_limit(request, user)
    async with _order_payment_lock(salesorder_id, wait=False):  # held through the reservation commit
        document = await _payment_document(db, salesorder_id, body.amount)
        link = await current_link(db, ("order", salesorder_id), kind=None)
        if _open_link(link):
            _refuse_authorised(link)
            if not body.cancel_link:
                raise _refuse(409, "link_open", "A payment link is open for this order")
            assert link is not None
            await _cancel_link(db, link, user)
        try:
            row = await start_order_terminal_payment(
                db, salesorder_id, document=document, amount=body.amount, actor_name=_by(user), now=utc_now_naive()
            )
        except TerminalInProgress as e:
            raise _refuse(409, "terminal_in_progress", str(e)) from e
        except HeimdallNotConfigured as e:
            raise _refuse(502, "not_configured", str(e)) from e
        except HeimdallUpstreamError as e:
            raise _heimdall_refusal(e) from e
    view = terminal_view(row)
    try:  # the terminal is already asking for the card: a lost history line must not read as a failed start
        await _log(db, salesorder_id, "terminal.started", _by(user), amount=row.amount, document=row.document_number)
    except Exception:
        logger.exception("Order board: recording terminal.started failed for %s", salesorder_id)
    _logged(user, salesorder_id, "terminal_payment")
    return view


@router.get("/orders/{salesorder_id}/terminal-payment", response_model=AitoTerminalPaymentView | None)
async def get_order_terminal_payment(
    salesorder_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
):
    """The order's newest terminal charge, refreshed from Heimdall while it is open (throttled); null if none."""
    row = await current_terminal_payment(db, ("order", salesorder_id))
    if row is None:
        return None
    try:
        row = await refresh_terminal_payment(db, row, now=utc_now_naive())
    except HeimdallRateLimited as e:
        raise _refuse(429, "rate_limited", str(e)) from e
    return terminal_view(row)


@router.post("/orders/{salesorder_id}/manual-payment")
async def record_order_manual_payment_route(
    salesorder_id: str,
    body: OrderManualPaymentBody,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    """A payment taken by hand (card on another device, cheque, cash), written into Books on the document the
    terminal would charge. A pending payment link answers 409 `link_open`: the client could pay twice."""
    _check_counter_payment_rate_limit(request, user)
    if body.mode == "cheque" and not (body.reference or "").strip():
        raise _refuse(422, "reference_required", "A cheque needs its number as reference")
    async with _order_payment_lock(salesorder_id, wait=True):  # held through the Books write
        document = await _payment_document(db, salesorder_id, body.amount)
        link = await current_link(db, ("order", salesorder_id), kind=None)
        if _open_link(link):
            _refuse_authorised(link)
            raise _refuse(409, "link_open", "A payment link is open for this order: cancel it first")
        # A terminal charge still waiting could settle on top of this payment.
        terminal_row = await current_terminal_payment(db, ("order", salesorder_id))
        if terminal_row is not None and terminal_row.status in BLOCKING_STATUSES:
            raise _refuse(409, "terminal_in_progress", "A terminal payment is already in progress for this order")
        try:
            await record_order_manual_payment(
                db,
                salesorder_id,
                document=document,
                mode=body.mode,
                amount=body.amount,
                reference=body.reference,
                today=date.fromisoformat(org_today()),
            )
        except DuplicateManualPayment as e:
            raise _refuse(409, "duplicate", str(e)) from e
        except AmountAboveBalance as e:
            raise _refuse(422, "amount_above_balance", str(e)) from e
        except ManualPaymentPartial as e:
            raise _refuse(
                502,
                "manual_partial",
                f"Retainer {e.retainer_number} was raised in Zoho Books but its payment could not be recorded: "
                f"{e.cause}. Record the payment on it in Books.",
            ) from e
        except ManualPaymentOutcomeUnknown as e:
            raise _refuse(502, "manual_outcome_unknown", f"{e}. Check Zoho Books before retrying.") from e
        except ManualPaymentUnrecorded as e:
            raise _refuse(502, "manual_unrecorded", str(e)) from e
        except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
            await db.rollback()
            raise _refuse(502, "upstream", str(e)) from e
    _logged(user, salesorder_id, "manual_payment")
    return {"board": await order_board_sync.read_board(db)}
