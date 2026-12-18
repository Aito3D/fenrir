"""Picklist, parcel, invoice and cancel routes of the Order Board."""

from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes.aito import (
    _check_zoho_email_rate_limit,
)
from backend.app.api.routes.order_board._common import (
    _by,
    _guarded_email,
    _logged,
    _pdf,
    _run,
    _with_default_email,
    router,
)
from backend.app.api.routes.order_board.payment import _order_payment_lock, left_before_edit, link_after_edit
from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.order_board_doc import OrderBoardDoc
from backend.app.models.user import User
from backend.app.services import (
    order_board_actions,
    order_board_sync,
)
from backend.app.services.zoho import ZohoAmbiguous, ZohoUnreachable, zoho_service


@asynccontextmanager
async def _no_payment_starting(salesorder_id: str):
    """The order's payment lock, held through a cancel or a line edit: a link or a charge being set up would keep the
    old total, or take money for a void order. Refused as the open payment these actions already refuse."""
    try:
        async with _order_payment_lock(salesorder_id, wait=False):
            yield
    except HTTPException as e:
        if e.status_code == 409 and isinstance(e.detail, dict) and e.detail.get("code") == "terminal_in_progress":
            raise HTTPException(status_code=400, detail="payment_open") from None
        raise


class ParcelLine(BaseModel):
    line_id: str = Field(min_length=1, max_length=64)
    quantity: float = Field(gt=0, allow_inf_nan=False)


def _no_duplicate_line_ids(lines: list) -> list:
    if len({line.line_id for line in lines}) != len(lines):
        raise ValueError("a line may appear only once")
    return lines


class ParcelBody(BaseModel):
    lines: list[ParcelLine] = Field(min_length=1, max_length=200)

    _no_duplicates = field_validator("lines")(_no_duplicate_line_ids)


class PicklistBody(ParcelBody):
    force: list[str] = Field(default_factory=list, max_length=200)  # line ids that may ignore the stock figure


class PackBody(ParcelBody):
    picklist_id: str = Field(min_length=1, max_length=64)


class EditLine(BaseModel):
    line_id: str | None = Field(default=None, min_length=1, max_length=64)
    item_id: str | None = Field(default=None, min_length=1, max_length=64)
    quantity: float = Field(gt=0, allow_inf_nan=False)
    # Left out: the line keeps its price / its discount. An empty discount clears it.
    rate: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    discount: str | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def _one_target(self) -> "EditLine":
        if (self.line_id is None) == (self.item_id is None):
            raise ValueError("a line names exactly one of line_id or item_id")
        return self


class LinesBody(BaseModel):
    version: str = Field(max_length=64)
    lines: list[EditLine] = Field(min_length=1, max_length=200)

    @field_validator("lines")
    @classmethod
    def _no_duplicates(cls, lines: list[EditLine]) -> list[EditLine]:
        keys = [line.line_id or line.item_id for line in lines]
        if len(set(keys)) != len(keys):
            raise ValueError("a line may appear only once")
        return lines


class CounterLine(BaseModel):
    item_id: str = Field(min_length=1, max_length=64)
    quantity: float = Field(gt=0, allow_inf_nan=False)
    discount: str | None = Field(default=None, max_length=20)


class CounterOrderBody(BaseModel):
    customer_id: str = Field(min_length=1, max_length=64)
    client_ref: UUID
    lines: list[CounterLine] = Field(min_length=1, max_length=200)


class ParcelQty(BaseModel):
    line_id: str = Field(min_length=1, max_length=64)
    quantity: float = Field(ge=0, allow_inf_nan=False)


class ParcelEditBody(BaseModel):
    version: str = Field(max_length=64)
    was: list[ParcelLine] = Field(min_length=1, max_length=200)
    lines: list[ParcelQty] = Field(max_length=200)  # empty: the parcel is emptied

    _no_duplicates = field_validator("was", "lines")(_no_duplicate_line_ids)


class HandoverBody(BaseModel):
    mode: Literal["pickup", "delivery"]
    apply_credit: bool


class InvoiceBody(BaseModel):
    apply_credit: bool
    scope: Literal["shipped", "packed", "whole"] = "shipped"
    credit_cap: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class InvoiceEmailBody(BaseModel):
    to: str = Field(min_length=3, max_length=320)


@router.get("/orders/{salesorder_id}/picklist")
async def get_picklist_preview(
    salesorder_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_READ),
) -> dict:
    """What a new picklist of this order may hold (asks Books; writes nothing)."""
    return await _run(order_board_actions.picklist_preview(db, salesorder_id))


@router.post("/orders/{salesorder_id}/picklists")
async def create_picklist(
    salesorder_id: str,
    body: PicklistBody,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    picklist = await _run(
        order_board_actions.create_picklist(
            db,
            salesorder_id,
            {line.line_id: line.quantity for line in body.lines},
            force=frozenset(body.force),
            by=_by(user),
        )
    )
    _logged(user, salesorder_id, "create_picklist")
    return {"board": await order_board_sync.read_board(db), "picklist": picklist}


@router.delete("/orders/{salesorder_id}/picklists/{picklist_id}")
async def cancel_picklist(
    salesorder_id: str,
    picklist_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    """Cancel a preparation: delete the open picklist in Books so the order can be edited again."""
    await _run(order_board_actions.cancel_picklist(db, salesorder_id, picklist_id, by=_by(user)))
    _logged(user, salesorder_id, "cancel_picklist")
    return {"board": await order_board_sync.read_board(db)}


@router.get("/orders/{salesorder_id}/picklists/{picklist_id}")
async def get_picklist_content(
    salesorder_id: str,
    picklist_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_READ),
) -> dict:
    """What a parcel made from this picklist may hold (asks Books; writes nothing)."""
    return await _run(order_board_actions.picklist_content(db, salesorder_id, picklist_id))


@router.post("/orders/{salesorder_id}/packages")
async def create_parcel(
    salesorder_id: str,
    body: PackBody,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    number = await _run(
        order_board_actions.create_parcel(
            db, salesorder_id, body.picklist_id, {line.line_id: line.quantity for line in body.lines}, by=_by(user)
        )
    )
    _logged(user, salesorder_id, "create_parcel")
    return {"board": await order_board_sync.read_board(db), "package_number": number}


@router.get("/items")
async def search_items(
    q: str = Query(min_length=2, max_length=80),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_READ),
) -> dict:
    """Books items matching a search, for adding a line to an order."""
    return {"items": await _run(order_board_actions.search_items(db, q))}


@router.put("/orders/{salesorder_id}/lines")
async def edit_order_lines(
    salesorder_id: str,
    body: LinesBody,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    async with _no_payment_starting(salesorder_id):  # held through the link's new amount too
        left_before = await left_before_edit(db, salesorder_id)
        row = await _run(
            order_board_actions.edit_lines(
                db,
                salesorder_id,
                body.version,
                [line.model_dump(exclude_none=True) for line in body.lines],
                by=_by(user),
            )
        )
        # "updated", "cancelled" (it could not take the new amount) or "failed" (it still asks the old one).
        link = await link_after_edit(db, salesorder_id, left_before, user, stale=bool(row.pop("_stale", False)))
    _logged(user, salesorder_id, "edit_lines")
    # "updated", "skipped" (the quote is not one the board can write) or "failed"; None for an order without a quote.
    quote = row.pop("_quote", None)
    # "updated" or "failed" when the order was fully invoiced (its invoice takes the added units); None otherwise.
    invoice = row.pop("_invoice", None)
    return {
        "board": await order_board_sync.read_board(db),
        "row": row or None,
        "quote": quote,
        "link": link,
        "invoice": invoice,
    }


@router.post("/orders", status_code=201)
async def create_counter_order(
    body: CounterOrderBody,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    """A walk-in order: created and confirmed in Books, then on the board at once."""
    salesorder_id = await _run(
        order_board_actions.create_counter_order(
            db,
            body.customer_id,
            [line.model_dump(exclude_none=True) for line in body.lines],
            str(body.client_ref),
            by=_by(user),
        )
    )
    _logged(user, salesorder_id, "create_order")
    return {
        "board": await order_board_sync.read_board(db),
        "row": await order_board_sync.find_board_row(db, salesorder_id),
        "salesorder_id": salesorder_id,
    }


@router.get("/orders/{salesorder_id}/packages/{package_id}")
async def get_package_content(
    salesorder_id: str,
    package_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_READ),
) -> dict:
    """What a packed parcel holds and may be changed to (asks Books; writes nothing)."""
    return await _run(order_board_actions.package_content(db, salesorder_id, package_id))


@router.put("/orders/{salesorder_id}/packages/{package_id}")
async def edit_parcel(
    salesorder_id: str,
    package_id: str,
    body: ParcelEditBody,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    row = await _run(
        order_board_actions.edit_parcel(
            db,
            salesorder_id,
            package_id,
            body.version,
            {line.line_id: line.quantity for line in body.was},
            {line.line_id: line.quantity for line in body.lines},
            by=_by(user),
        )
    )
    _logged(user, salesorder_id, "edit_parcel")
    return {"board": await order_board_sync.read_board(db), "row": row or None}


@router.get("/orders/{salesorder_id}/packages/{package_id}/handover")
async def get_handover_preview(
    salesorder_id: str,
    package_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_READ),
) -> dict:
    return await _run(order_board_actions.handover_preview(db, salesorder_id, package_id))


@router.post("/orders/{salesorder_id}/packages/{package_id}/handover")
async def hand_over_parcel(
    salesorder_id: str,
    package_id: str,
    body: HandoverBody,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    outcome = await _run(
        order_board_actions.hand_over(
            db, salesorder_id, package_id, mode=body.mode, apply_credit=body.apply_credit, by=_by(user)
        )
    )
    _logged(user, salesorder_id, "hand_over")
    return {"board": await order_board_sync.read_board(db), "outcome": outcome}


@router.get("/orders/{salesorder_id}/invoice")
async def get_invoice_preview(
    salesorder_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_READ),
) -> dict:
    return await _run(order_board_actions.invoice_preview(db, salesorder_id))


@router.post("/orders/{salesorder_id}/invoice")
async def invoice_order(
    salesorder_id: str,
    body: InvoiceBody,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    outcome = await _run(
        order_board_actions.invoice_shipped(
            db,
            salesorder_id,
            apply_credit=body.apply_credit,
            scope=body.scope,
            credit_cap=body.credit_cap,
            by=_by(user),
        )
    )
    _logged(user, salesorder_id, "invoice")
    return {"board": await order_board_sync.read_board(db), "outcome": outcome}


@router.post("/orders/{salesorder_id}/invoice/amend")
async def retry_invoice_amend(
    salesorder_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    """Put the units a failed amend left out on the order's latest invoice ("updated" or "failed")."""
    invoice = await _run(order_board_actions.retry_invoice_amend(db, salesorder_id, by=_by(user)))
    _logged(user, salesorder_id, "invoice_amend")
    return {
        "board": await order_board_sync.read_board(db),
        "row": await order_board_sync.find_board_row(db, salesorder_id),
        "invoice": invoice,
    }


@router.post("/orders/{salesorder_id}/cancel")
async def cancel_order(
    salesorder_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    async with _no_payment_starting(salesorder_id):
        await _run(order_board_actions.cancel_order(db, salesorder_id, by=_by(user)))
    _logged(user, salesorder_id, "cancel")
    return {"board": await order_board_sync.read_board(db)}


@router.get("/invoices/{invoice_id}/pdf")
async def get_invoice_pdf(
    invoice_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_READ),
) -> Response:
    """An invoice PDF, only for an invoice that a stored order lists (no open proxy to every Books invoice)."""
    await _listed_invoice(db, invoice_id)
    pdf = await _run(zoho_service.get_invoice_pdf(db, invoice_id))
    return _pdf(pdf, "facture.pdf")


async def _listed_invoice(db: AsyncSession, invoice_id: str) -> tuple[str, dict, dict]:
    """The stored order that lists this invoice (its id and detail) and the invoice entry itself, or a 404."""
    # Scan of the salesorder docs that have a detail: a few hundred rows, no JSON index worth building.
    docs = await db.execute(
        select(OrderBoardDoc.zoho_id, OrderBoardDoc.detail).where(
            OrderBoardDoc.kind == "salesorder", OrderBoardDoc.detail.is_not(None)
        )
    )
    for salesorder_id, detail in docs:
        for invoice in (detail or {}).get("invoices") or []:
            if invoice.get("invoice_id") == invoice_id:
                return salesorder_id, detail or {}, invoice
    raise HTTPException(status_code=404, detail="Invoice not found.")


async def _invoice_email(db: AsyncSession, invoice_id: str) -> tuple[str, dict, dict]:
    """The order that lists the invoice, and what Books would email for it right now.

    The address to preselect is the order's own contact when Books offers it, else Books' first.
    """
    salesorder_id, order, invoice = await _listed_invoice(db, invoice_id)
    content = await _run(zoho_service.get_invoice_email_content(db, invoice_id))
    content = {
        **_with_default_email(content, order),
        "invoice_id": invoice_id,
        "invoice_number": invoice.get("invoice_number") or invoice_id,
    }
    return salesorder_id, order, content


@router.get("/invoices/{invoice_id}/email")
async def get_invoice_email(
    invoice_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_READ),
) -> dict:
    """What Books would send if this invoice were emailed now: subject, body and the addresses Books offers."""
    return (await _invoice_email(db, invoice_id))[2]


@router.post("/invoices/{invoice_id}/email")
async def send_invoice_email(
    invoice_id: str,
    body: InvoiceEmailBody,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.ORDERS_UPDATE),
) -> dict:
    """Email the invoice through Books to one of the addresses Books offers for it; answers with the fresh board."""
    _check_zoho_email_rate_limit(request, user)
    salesorder_id, order, content = await _invoice_email(db, invoice_id)
    to = body.to.strip()
    # Re-read, never taken from the request: otherwise any holder of orders:update could mail anyone from the
    # shop's Books account, on the shop's own template.
    # Same one-minute guard as the Aito card: a second tap must not mail the client the same invoice twice.
    await _guarded_email(
        "order-invoice",
        invoice_id,
        to,
        content,
        "That address is not a recipient of this invoice",
        lambda: order_board_actions.email_invoice(
            db,
            salesorder_id,
            order.get("salesorder_number") or salesorder_id,
            invoice_id,
            to,
            by=_by(user),
            invoice_number=content["invoice_number"],
        ),
        db=db,
        salesorder_id=salesorder_id,
        keep_armed=(ZohoUnreachable, ZohoAmbiguous),  # a gateway page does not say Books did not send it
    )
    _logged(user, salesorder_id, "invoice_email")
    return {"board": await order_board_sync.read_board(db)}
