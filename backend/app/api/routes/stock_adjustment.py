"""Stock adjustment: search 3D products in the local catalogue copy, and send a list of movements to Zoho."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StrictInt, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.user import User
from backend.app.services import order_board_sync as sync, stock_adjustment as stock
from backend.app.services.order_board_actions.line_edit import SEARCH_LIMIT, item_hit
from backend.app.services.revenue.scope import ITEM_ID_RE
from backend.app.services.zoho import ZohoNotConfiguredError, ZohoUpstreamError

router = APIRouter(prefix="/stock-adjustment", tags=["stock-adjustment"])

_COPY_MAX_AGE_S = 600
_REASONS = {r.reason_id: r for r in stock.REASONS}
_MESSAGES = {
    "busy": "Another list is being sent.",
    "unknown_item": "A product is no longer available in Zoho.",
    "serial_tracked": "A product is tracked by serial number: adjust it in Zoho.",
    "stock_changed": "The stock changed in Zoho since the recap.",
    "below_zero": "A movement takes more than the stock.",
    "not_applied": "Zoho did not record the adjustment.",
    "unclear": "Zoho may have recorded the adjustment: check it there before sending again.",
}


class SendLine(BaseModel):
    item_id: str = Field(pattern="^" + ITEM_ID_RE.pattern.replace(r"\Z", "$"))
    mode: Literal["delta", "count"]
    value: StrictInt = Field(ge=-1_000_000, le=1_000_000)
    expected_stock: float = Field(allow_inf_nan=False)

    @model_validator(mode="after")
    def _moves_something(self) -> "SendLine":
        if self.mode == "delta" and self.value == 0:
            raise ValueError("a movement cannot be 0")
        if self.mode == "count" and self.value < 0:
            raise ValueError("a count cannot be negative")
        return self


class SendBody(BaseModel):
    reason_id: str
    lines: list[SendLine] = Field(min_length=1, max_length=stock.MAX_LINES)

    @model_validator(mode="after")
    def _one_line_per_item(self) -> "SendBody":
        if len({ln.item_id for ln in self.lines}) != len(self.lines):
            raise ValueError("an item is listed twice")
        return self


def _reason(reason_id: str) -> stock.Reason:
    if reason_id not in _REASONS:
        raise HTTPException(status_code=422, detail="Unknown reason.")
    return _REASONS[reason_id]


def _failure(status: int, code: str, message: str, items: list[dict] | None = None) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, "items": items or []})


@contextmanager
def _failures() -> Iterator[None]:
    try:
        yield
    except stock.StockRefused as e:
        raise _failure(409, e.code, _MESSAGES[e.code], e.items) from None
    except sync.ZohoBusy:
        raise _failure(503, "zoho_busy", "Zoho is busy, try again shortly.") from None
    except ZohoNotConfiguredError:
        raise _failure(503, "not_configured", "Zoho Books is not connected.") from None
    except ZohoUpstreamError as e:
        raise _failure(502, "refused", str(e)[:300]) from None  # Books' own reason, for the operator


@router.get("")
async def get_stock_adjustment(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.STOCK_ADJUST_READ),
):
    """The reasons and the age of the stock copy. A copy over 10 minutes old is refreshed behind the answer."""
    sync.request_catalog_refresh(_COPY_MAX_AGE_S)
    return {
        "loaded_at": await sync.catalog_loaded_at(db),
        "reasons": [{"id": r.reason_id, "label": r.label} for r in stock.REASONS],
    }


@router.get("/items")
async def search_stock_items(
    q: Annotated[str, Query(min_length=2, max_length=100)],
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.STOCK_ADJUST_READ),
):
    """3D products matching ``q`` in the local copy; never asks Books."""
    decisions = await stock.read_decisions(db)
    found = await sync.search_catalog(
        db, q, SEARCH_LIMIT, keep=lambda item: stock.in_scope(item, decisions.get(str(item["item_id"])))
    )
    return {"items": [item_hit(i) for i in found or []]}


@router.get("/items/live")
async def get_live_stock_items(
    ids: Annotated[str, Query(max_length=6500)],
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.STOCK_ADJUST_READ),
):
    """The stock of these products as Books has it now; one it no longer offers is left out."""
    wanted = list(dict.fromkeys(ids.split(",")))
    if len(wanted) > stock.MAX_LINES or not all(ITEM_ID_RE.fullmatch(i) for i in wanted):
        raise HTTPException(status_code=422, detail="1 to 100 item ids, separated by commas.")
    with _failures(), sync._busy_on_rate_limit("stock-adjustment"):
        found = await stock.live_items(db, wanted)
    decisions = await stock.read_decisions(db)
    return {"items": [item_hit(i) for i in found if stock.in_scope(i, decisions.get(str(i["item_id"])))]}


@router.get("/today")
async def get_todays_stock_adjustment(
    reason_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.STOCK_ADJUST_READ),
):
    """The document the next list with this reason would be added to, when there is one."""
    reason = _reason(reason_id)
    with _failures(), sync._busy_on_rate_limit("stock-adjustment"):
        doc = await stock.todays_adjustment(db, reason)
    if doc is None:
        return {"adjustment": None}
    items = {ln["item_id"] for ln in doc.get("line_items") or []}
    return {"adjustment": {"id": doc["inventory_adjustment_id"], "items": len(items)}}


@router.post("/send")
async def send_stock_adjustment(
    body: SendBody,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.STOCK_ADJUST_WRITE),
):
    reason = _reason(body.reason_id)
    lines = [stock.Line(ln.item_id, ln.mode, ln.value, ln.expected_stock) for ln in body.lines]
    with _failures():
        return await stock.send(db, reason, lines, by=user.username if user else None)
