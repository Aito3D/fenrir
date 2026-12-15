"""Sending a list to Zoho: one document per day and reason, and never a movement sent twice or lost in silence."""

import asyncio
import copy
from datetime import datetime, timezone

import httpx
import pytest

from backend.app.models.order_board_doc import OrderBoardDoc
from backend.app.services import order_board_sync as sync, stock_adjustment as stock
from backend.app.services.stock_adjustment import LOCATION_ID, REASONS, Line, StockRefused
from backend.app.services.zoho import ZohoRateLimited, ZohoRequestRejected, ZohoUnreachable, zoho_service
from backend.tests.unit.test_order_board_sync import no_back_off_left_over  # noqa: F401

PRODUCTION = REASONS[0]


class FakeBooks:
    def __init__(self):
        self.items = {}
        self.docs = {}
        self.writes = []
        self.error = None  # raised by the next write
        self.error_after_applying = False
        self.reads_fail = False
        self.gate = None

    def item(self, item_id, stock, **over):
        self.items[item_id] = {
            "item_id": item_id,
            "name": f"eSUN {item_id}",
            "brand": "eSUN",
            "status": "active",
            "product_type": "goods",
            "track_inventory": True,
            "stock_on_hand": stock,
            **over,
        }

    def stock(self, item_id):
        return self.items[item_id]["stock_on_hand"]

    async def list_items_by_ids(self, db, ids):
        return [copy.deepcopy(self.items[i]) for i in ids if i in self.items]

    async def list_inventory_adjustments(self, db):
        if self.reads_fail and self.writes:
            raise ZohoUnreachable("down")
        return [{k: v for k, v in d.items() if k not in ("line_items", "reason_id")} for d in self.docs.values()]

    async def get_inventory_adjustment(self, db, adjustment_id):
        if self.reads_fail and self.writes:
            raise ZohoUnreachable("down")
        return copy.deepcopy(self.docs[adjustment_id])

    def _apply(self, adjustment_id, body):
        for ln in self.docs.get(adjustment_id, {}).get("line_items", []):
            self.items[ln["item_id"]]["stock_on_hand"] -= ln["quantity_adjusted"]
        lines = [{"line_item_id": f"{adjustment_id}-{n}", **ln} for n, ln in enumerate(body["line_items"])]
        for ln in lines:
            self.items[ln["item_id"]]["stock_on_hand"] += ln["quantity_adjusted"]
        created = self.docs.get(adjustment_id, {}).get("created_time", f"2026-12-15T10:00:{len(self.docs):02d}-1000")
        self.docs[adjustment_id] = {
            **copy.deepcopy(body),
            "inventory_adjustment_id": adjustment_id,
            "created_time": created,
            "line_items": lines,
        }
        return copy.deepcopy(self.docs[adjustment_id])

    async def _write(self, adjustment_id, body):
        self.writes.append((adjustment_id, copy.deepcopy(body)))
        if self.gate:
            await self.gate.wait()
        error, self.error = self.error, None
        if error and not self.error_after_applying:
            raise error
        doc = self._apply(adjustment_id, body)
        if error:
            raise error
        return doc

    async def create_inventory_adjustment(self, db, body):
        return await self._write(f"doc{len(self.docs) + 1}", body)

    async def update_inventory_adjustment(self, db, adjustment_id, body):
        return await self._write(adjustment_id, body)

    def quantities(self, adjustment_id="doc1"):
        return [(ln["item_id"], ln["quantity_adjusted"]) for ln in self.docs[adjustment_id]["line_items"]]


@pytest.fixture
def books(monkeypatch):
    fake = FakeBooks()
    fake.item("A", 10)
    fake.item("B", 5)
    for name in (
        "list_items_by_ids",
        "list_inventory_adjustments",
        "get_inventory_adjustment",
        "create_inventory_adjustment",
        "update_inventory_adjustment",
    ):
        monkeypatch.setattr(zoho_service, name, getattr(fake, name))
    monkeypatch.setattr(zoho_service, "calls_in_last_minute", lambda: 0)
    monkeypatch.setattr(stock, "org_today", lambda: "2026-12-15")
    monkeypatch.setattr(stock, "REREAD_PAUSE_S", 0)
    return fake


def take(item_id, quantity, stock_seen):
    return Line(item_id, "delta", quantity, stock_seen)


async def _refused(db, lines):
    with pytest.raises(StockRefused) as e:
        await stock.send(db, PRODUCTION, lines, by="paul")
    return e.value


@pytest.mark.asyncio
async def test_creates_when_there_is_none_today(db_session, books):
    out = await stock.send(db_session, PRODUCTION, [take("A", -2, 10), Line("B", "count", 4, 5)], by="paul")
    assert out == {"adjustment_id": "doc1", "created": True, "sent": 2, "skipped": 0}
    ((_, body),) = books.writes
    assert (body["date"], body["reason"], body["reason_id"], body["adjustment_type"], body["location_id"]) == (
        "2026-12-15",
        "Mise en Production",
        "66407000008724542",
        "quantity",
        LOCATION_ID,
    )
    assert body["line_items"] == [
        {
            "item_id": i,
            "quantity_adjusted": q,
            "adjustment_account_id": "66407000000072209",
            "location_id": LOCATION_ID,
        }
        for i, q in (("A", -2), ("B", -1))
    ]


@pytest.mark.asyncio
async def test_a_second_send_edits_the_same_document(db_session, books):
    await stock.send(db_session, PRODUCTION, [take("A", -1, 10)], by=None)
    out = await stock.send(db_session, PRODUCTION, [take("A", -1, 9), take("B", -1, 5)], by=None)
    assert out == {"adjustment_id": "doc1", "created": False, "sent": 2, "skipped": 0}
    assert books.quantities() == [("A", -2), ("B", -1)]
    assert (books.stock("A"), books.stock("B")) == (8, 4)


@pytest.mark.asyncio
async def test_another_reason_opens_its_own_document(db_session, books):
    await stock.send(db_session, PRODUCTION, [take("A", -1, 10)], by=None)
    out = await stock.send(db_session, REASONS[1], [take("A", -1, 9)], by=None)
    assert out["created"] is True and len(books.docs) == 2


@pytest.mark.asyncio
async def test_lines_and_header_made_by_hand_are_kept(db_session, books):
    await stock.send(db_session, PRODUCTION, [take("B", -1, 5)], by=None)
    by_hand = {"description": "note", "reference_number": "REF", "custom_fields": [{"customfield_id": "1"}]}
    books.docs["doc1"].update(by_hand)
    await stock.send(db_session, PRODUCTION, [take("A", -1, 10)], by=None)
    assert {k: books.docs["doc1"][k] for k in by_hand} == by_hand
    assert books.quantities() == [("B", -1), ("A", -1)]


def test_the_day_is_tahitis(monkeypatch):
    assert stock.org_today(datetime(2026, 12, 16, 5, tzinfo=timezone.utc)) == "2026-12-15"


@pytest.mark.asyncio
async def test_lines_that_cancel_out_leave_the_document_alone(db_session, books):
    await stock.send(db_session, PRODUCTION, [take("A", -2, 10)], by=None)
    out = await stock.send(db_session, PRODUCTION, [take("A", 2, 8)], by=None)
    assert out["created"] is True
    assert books.quantities("doc1") == [("A", -2)] and books.quantities("doc2") == [("A", 2)]
    assert books.stock("A") == 10


@pytest.mark.asyncio
async def test_over_100_lines_opens_a_new_document(db_session, books):
    ids = [f"I{n}" for n in range(101)]
    for i in ids:
        books.item(i, 5)
    await stock.send(db_session, PRODUCTION, [take(i, -1, 5) for i in ids[:100]], by=None)
    out = await stock.send(db_session, PRODUCTION, [take(ids[100], -1, 5)], by=None)
    assert out["created"] is True and len(books.quantities("doc1")) == 100


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lines", "code", "items"),
    [
        ([take("A", -1, 12), take("B", -1, 5)], "stock_changed", ["A"]),
        ([take("A", -11, 10)], "below_zero", ["A"]),
        ([take("gone", -1, 5), take("A", -1, 10)], "unknown_item", ["gone"]),
        ([take("off", -1, 5)], "unknown_item", ["off"]),
        ([take("boat", -1, 5)], "unknown_item", ["boat"]),
        ([take("sn", -1, 5)], "serial_tracked", ["sn"]),
    ],
)
async def test_a_bad_line_sends_nothing_and_is_named(db_session, books, lines, code, items):
    books.item("off", 5, status="inactive")
    books.item("boat", 5, brand="Hobie")
    books.item("sn", 5, track_serial_number=True)
    refused = await _refused(db_session, lines)
    assert (refused.code, [i["id"] for i in refused.items]) == (code, items)
    assert books.writes == []


@pytest.mark.asyncio
async def test_a_count_equal_to_the_stock_is_skipped(db_session, books):
    out = await stock.send(db_session, PRODUCTION, [Line("A", "count", 10, 10)], by=None)
    assert out == {"adjustment_id": None, "created": False, "sent": 0, "skipped": 1}
    assert books.writes == []


@pytest.mark.asyncio
async def test_two_sends_at_once_write_once(db_session, books):
    books.gate = asyncio.Event()
    first = asyncio.create_task(stock.send(db_session, PRODUCTION, [take("A", -1, 10)], by=None))
    while not books.writes:
        await asyncio.sleep(0)
    assert (await _refused(db_session, [take("A", -1, 10)])).code == "busy"
    books.gate.set()
    await first
    assert len(books.writes) == 1 and books.stock("A") == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
async def test_a_timeout_after_books_applied_it_is_a_success(db_session, books, edit):
    if edit:
        await stock.send(db_session, PRODUCTION, [take("B", -1, 5)], by=None)
    books.writes.clear()
    books.error, books.error_after_applying = ZohoUnreachable("timeout"), True
    out = await stock.send(db_session, PRODUCTION, [take("A", -1, 10)], by=None)
    assert (out["adjustment_id"], out["created"], out["sent"]) == ("doc1", not edit, 1)
    assert len(books.writes) == 1 and books.stock("A") == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
async def test_a_timeout_without_visible_effect_is_unclear_and_not_retried(db_session, books, edit):
    if edit:
        await stock.send(db_session, PRODUCTION, [take("B", -1, 5)], by=None)
    books.writes.clear()
    books.error = ZohoUnreachable("timeout")
    assert (await _refused(db_session, [take("A", -1, 10)])).code == "unclear"  # Books may still apply it
    assert len(books.writes) == 1 and books.stock("A") == 10


@pytest.mark.asyncio
async def test_a_write_that_never_left_is_not_applied(db_session, books):
    books.error = ZohoUnreachable("connect")
    books.error.__cause__ = httpx.ConnectTimeout("connect")
    assert (await _refused(db_session, [take("A", -1, 10)])).code == "not_applied"


@pytest.mark.asyncio
async def test_a_timeout_that_cannot_be_checked_is_unclear(db_session, books):
    books.error, books.reads_fail = ZohoUnreachable("timeout"), True
    assert (await _refused(db_session, [take("A", -1, 10)])).code == "unclear"
    assert len(books.writes) == 1


@pytest.mark.asyncio
async def test_an_edit_books_refuses_creates_nothing(db_session, books):
    await stock.send(db_session, PRODUCTION, [take("B", -1, 5)], by=None)
    books.error = ZohoRequestRejected("locked")
    with pytest.raises(ZohoRequestRejected):
        await stock.send(db_session, PRODUCTION, [take("A", -1, 10)], by=None)
    assert list(books.docs) == ["doc1"]


@pytest.mark.asyncio
async def test_books_throttling_is_busy_zoho(db_session, books):
    books.error = ZohoRateLimited("slow down")
    with pytest.raises(sync.ZohoBusy):
        await stock.send(db_session, PRODUCTION, [take("A", -1, 10)], by=None)


@pytest.mark.asyncio
async def test_the_local_copy_moves_with_a_send(db_session, books):
    db_session.add(OrderBoardDoc(kind="catalog", zoho_id="A", header={"item_id": "A", "stock_on_hand": 10}))
    await db_session.commit()
    await stock.send(db_session, PRODUCTION, [take("A", -2, 10)], by=None)
    assert (await sync.catalog_items(db_session, ["A"]))["A"]["stock_on_hand"] == 8


@pytest.mark.asyncio
async def test_a_failing_local_update_does_not_hide_a_sent_adjustment(db_session, books, monkeypatch):
    async def boom(db, deltas):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(sync, "shift_stock", boom)
    out = await stock.send(db_session, PRODUCTION, [take("A", -2, 10)], by=None)
    assert out["sent"] == 1
