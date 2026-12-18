"""An edit on an invoiced order amends its invoice in Books; a failed amend is retried and holds the handover."""

import pytest

from backend.app.services import order_board_actions as actions
from backend.app.services.order_board_actions.invoice_amend import fully_invoiced, latest_invoice_id
from backend.app.services.zoho import ZohoUpstreamError, zoho_service
from backend.tests.unit.test_order_board_actions import (  # noqa: F401
    VERSION,
    _board,
    _edit_order,
    events_of,
    lines_edit,
    parcels,
)
from backend.tests.unit.test_order_board_sync import file_sessions, no_back_off_left_over, order, zoho  # noqa: F401

INVOICES = [
    {"invoice_id": "inv1", "invoice_number": "INV-1", "date": "2026-12-01", "status": "paid", "total": 1500},
    {"invoice_id": "inv2", "invoice_number": "INV-2", "date": "2026-12-10", "status": "sent", "total": 500},
    {"invoice_id": "inv3", "invoice_number": "INV-3", "date": "2026-12-12", "status": "void", "total": 500},
]


def _invoiced_order():
    """so1 with every line invoiced: l1 (A, 2), l2 (C, 1), service s1 (1)."""
    doc = _edit_order()
    for line in doc["line_items"]:
        line["quantity_invoiced"] = line["quantity"]
    doc["invoices"] = [dict(i) for i in INVOICES]
    return doc


@pytest.fixture
def books_invoice(lines_edit, monkeypatch):
    """INV-2 on the fake: its lines mirror the order's, each tied to its order line."""
    lines_edit.invoice = {
        "invoice_id": "inv2",
        "invoice_number": "INV-2",
        "status": "sent",
        "customer_id": "c1",
        "total": 500,
        "line_items": [
            {"line_item_id": "il1", "salesorder_item_id": "l1", "item_id": "A", "rate": 1000, "quantity": 2},
            {"line_item_id": "il2", "salesorder_item_id": "l2", "item_id": "C", "rate": 1000, "quantity": 1},
            {"line_item_id": "is1", "salesorder_item_id": "s1", "name": "Labour", "rate": 500, "quantity": 1},
        ],
    }
    lines_edit.invoice_bodies = []
    lines_edit.invoice_error = None

    async def get_invoice_raw(db, invoice_id):
        assert invoice_id == "inv2"
        return lines_edit.invoice

    async def update_invoice(db, invoice_id, body):
        if lines_edit.invoice_error:
            raise lines_edit.invoice_error
        lines_edit.invoice_bodies.append((invoice_id, body))
        # Books counts the invoiced units on the order lines at once.
        doc = lines_edit.orders["so1"]
        for line in body["line_items"]:
            raw = next(r for r in doc["line_items"] if r["line_item_id"] == line["salesorder_item_id"])
            raw["quantity_invoiced"] = line["quantity"]
        return {"invoice_id": invoice_id, "total": 3400}

    monkeypatch.setattr(zoho_service, "get_invoice_raw", get_invoice_raw)
    monkeypatch.setattr(zoho_service, "update_invoice", update_invoice)
    return lines_edit


def test_fully_invoiced_counts_service_lines():
    doc = _invoiced_order()
    assert fully_invoiced(doc)
    doc["line_items"][2]["quantity_invoiced"] = 0
    assert not fully_invoiced(doc)
    doc = _invoiced_order()
    doc["invoices"] = [INVOICES[2]]  # only a void one
    assert not fully_invoiced(doc)


def test_latest_invoice_id_picks_latest_non_void():
    assert latest_invoice_id({"invoices": INVOICES}) == "inv2"
    assert latest_invoice_id({"invoices": [INVOICES[2]]}) is None


@pytest.mark.asyncio
async def test_edit_on_fully_invoiced_order_amends_latest_invoice(db_session, books_invoice):
    await _board(db_session, books_invoice, _invoiced_order())
    row = await actions.edit_lines(
        db_session,
        "so1",
        VERSION,
        [{"line_id": "l1", "quantity": 2}, {"line_id": "l2", "quantity": 1}, {"item_id": "B", "quantity": 2}],
    )
    assert row["_invoice"] == "updated"
    [(invoice_id, body)] = books_invoice.invoice_bodies
    assert invoice_id == "inv2"
    assert [line.get("line_item_id") for line in body["line_items"]] == ["il1", "il2", "is1", None]
    added = body["line_items"][3]
    assert (added["salesorder_item_id"], added["item_id"], added["quantity"], added["rate"]) == ("new-B", "B", 2, 2900)
    assert body["reason"]  # Books refuses to change a sent invoice without one
    kinds = [e.kind for e in await events_of(db_session, "so1")]
    assert "invoice.amended" in kinds


@pytest.mark.asyncio
async def test_raised_line_raises_invoice_line(db_session, books_invoice):
    await _board(db_session, books_invoice, _invoiced_order())
    await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    [(_, body)] = books_invoice.invoice_bodies
    assert [(line.get("line_item_id"), line["quantity"]) for line in body["line_items"]] == [
        ("il1", 3),
        ("il2", 1),
        ("is1", 1),
    ]


@pytest.mark.asyncio
async def test_draft_invoice_is_amended_without_a_reason(db_session, books_invoice):
    books_invoice.invoice["status"] = "draft"
    await _board(db_session, books_invoice, _invoiced_order())
    await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    [(_, body)] = books_invoice.invoice_bodies
    assert "reason" not in body


@pytest.mark.asyncio
async def test_edit_on_partly_invoiced_order_leaves_invoice(db_session, books_invoice):
    doc = _invoiced_order()
    doc["line_items"][1]["quantity_invoiced"] = 0
    await _board(db_session, books_invoice, doc)
    row = await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    assert books_invoice.invoice_bodies == [] and row.get("_invoice") is None


@pytest.mark.asyncio
async def test_amend_failure_keeps_order_saved(db_session, books_invoice):
    books_invoice.invoice_error = ZohoUpstreamError("boom")
    await _board(db_session, books_invoice, _invoiced_order())
    row = await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    assert "update_salesorder" in books_invoice.writes
    assert row["_invoice"] == "failed"
    failed = [e for e in await events_of(db_session, "so1") if e.kind == "invoice.amend_failed"]
    assert failed and failed[0].detail["invoice_number"] == "INV-2"


@pytest.mark.asyncio
async def test_amend_skipped_when_refresh_fails(db_session, books_invoice, monkeypatch):
    await _board(db_session, books_invoice, _invoiced_order())

    async def no_refresh(db, salesorder_id, number):
        return False

    monkeypatch.setattr(actions.line_edit, "_best_effort_refresh", no_refresh)
    row = await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    assert books_invoice.invoice_bodies == [] and row["_invoice"] == "failed"
    failed = [e for e in await events_of(db_session, "so1") if e.kind == "invoice.amend_failed"]
    assert failed[0].detail["reason"] == "stale"


# --- retry and handover -------------------------------------------------------------------------------------------

from backend.app.services.order_board_actions import OrderActionRefused  # noqa: E402
from backend.app.services.order_board_actions.invoice_amend import invoice_stale  # noqa: E402
from backend.tests.unit.test_order_board_actions import _names, _ready, books  # noqa: E402, F401


async def _failed_edit(db, books_invoice):
    books_invoice.invoice_error = ZohoUpstreamError("boom")
    await _board(db, books_invoice, _invoiced_order())
    await actions.edit_lines(db, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}])
    books_invoice.invoice_error = None


@pytest.mark.asyncio
async def test_invoice_stale_follows_latest_event(db_session, books_invoice):
    assert not await invoice_stale(db_session, "so1")
    await _failed_edit(db_session, books_invoice)
    assert await invoice_stale(db_session, "so1")


@pytest.mark.asyncio
async def test_retry_amends_and_clears_stale(db_session, books_invoice):
    await _failed_edit(db_session, books_invoice)
    result = await actions.retry_invoice_amend(db_session, "so1")
    assert result == "updated"
    [(_, body)] = books_invoice.invoice_bodies
    assert next(line for line in body["line_items"] if line["salesorder_item_id"] == "l1")["quantity"] == 3
    assert not await invoice_stale(db_session, "so1")


@pytest.mark.asyncio
async def test_retry_with_nothing_uninvoiced_clears_stale_without_books_call(db_session, books_invoice):
    await _failed_edit(db_session, books_invoice)
    books_invoice.orders["so1"]["line_items"][0]["quantity_invoiced"] = 3  # billed meanwhile, in Books
    assert await actions.retry_invoice_amend(db_session, "so1") == "updated"
    assert books_invoice.invoice_bodies == []
    assert not await invoice_stale(db_session, "so1")


@pytest.mark.asyncio
async def test_retry_refused_when_not_stale(db_session, books_invoice):
    await _board(db_session, books_invoice, _invoiced_order())
    with pytest.raises(OrderActionRefused) as e:
        await actions.retry_invoice_amend(db_session, "so1")
    assert str(e.value) == "nothing_to_amend"


async def _stale(db):
    from backend.app.services.order_board_events import record

    await record(db, "so1", "invoice.amend_failed", actor_class="user", actor_name=None, detail={"reason": "x"})
    await db.commit()


@pytest.mark.asyncio
async def test_handover_refused_while_invoice_stale(db_session, books):
    await _ready(db_session, books)
    await _stale(db_session)
    with pytest.raises(OrderActionRefused) as e:
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert str(e.value) == "invoice_stale"
    assert "create_shipment" not in _names(books)


@pytest.mark.asyncio
async def test_handover_preview_reports_invoice_stale(db_session, books):
    await _ready(db_session, books)
    assert (await actions.handover_preview(db_session, "so1", "pk1"))["invoice_stale"] is False
    await _stale(db_session)
    assert (await actions.handover_preview(db_session, "so1", "pk1"))["invoice_stale"] is True


@pytest.mark.asyncio
async def test_handover_after_amend_creates_no_invoice(db_session, books):
    await _ready(db_session, books, invoiced=3)  # the amend billed every unit, the parcel's included
    await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert "create_invoice" not in _names(books)


# --- final review fixes -------------------------------------------------------------------------------------------


def test_fully_invoiced_ignores_cancelled_units():
    doc = _invoiced_order()
    line = doc["line_items"][0]
    line.update(quantity=5, quantity_cancelled=1, quantity_invoiced=4)
    assert fully_invoiced(doc)


@pytest.mark.asyncio
async def test_cancelled_units_are_never_put_on_the_invoice(db_session, books_invoice):
    doc = _invoiced_order()
    doc["line_items"][0].update(quantity=3, quantity_cancelled=1, quantity_invoiced=2)
    await _board(db_session, books_invoice, doc)
    await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 2}]
    )
    [(_, body)] = books_invoice.invoice_bodies
    assert [(line["salesorder_item_id"], line["quantity"]) for line in body["line_items"]] == [
        ("l1", 2),
        ("l2", 2),
        ("s1", 1),
    ]


@pytest.mark.asyncio
async def test_amend_keeps_each_invoice_line_account_and_location(db_session, books_invoice):
    books_invoice.invoice["line_items"][0] |= {
        "account_id": "70610000",
        "location_id": "loc1",
        "tags": [{"tag_id": "t"}],
    }
    await _board(db_session, books_invoice, _invoiced_order())
    await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    [(_, body)] = books_invoice.invoice_bodies
    first = body["line_items"][0]
    assert (first["account_id"], first["location_id"], first["tags"]) == ("70610000", "loc1", [{"tag_id": "t"}])
