"""The Order Board's writes: print stamp and parcel creation. Zoho is a fake throughout."""

import asyncio
import copy
import time
from collections import Counter

import pytest
from sqlalchemy import false, select
from sqlalchemy.exc import OperationalError

from backend.app.models.order_board_doc import OrderBoardDoc
from backend.app.models.order_board_event import OrderBoardEvent
from backend.app.services import order_board_actions as actions, order_board_sync as sync
from backend.app.services.order_board_actions import line_edit, parcel_edit, stamps as stamp_module
from backend.app.services.order_board_sync import _common as sync_common
from backend.app.services.revenue.dates import org_today
from backend.app.services.zoho import (
    ZohoAmbiguous,
    ZohoNotFound,
    ZohoRateLimited,
    ZohoRequestRejected,
    ZohoUnreachable,
    ZohoUpstreamError,
    zoho_service,
)
from backend.tests.unit.test_order_board_sync import (  # noqa: F401
    _synced,
    file_sessions,
    no_back_off_left_over,
    order,
    zoho,
)


async def events_of(db, salesorder_id):
    """The writers' events only: the sync's own (order.received and the like) are covered in its tests."""
    return list(
        (
            await db.execute(
                select(OrderBoardEvent)
                .where(OrderBoardEvent.salesorder_id == salesorder_id, OrderBoardEvent.actor_class == "user")
                .order_by(OrderBoardEvent.id)
            )
        ).scalars()
    )


def _rate_limited():
    return ZohoRateLimited("429", retry_after=30)


def _assert_window_open():
    assert sync_common._rate_limited_until > time.monotonic() + 20


async def _doc(db, zoho_id):
    return (
        await db.execute(
            select(OrderBoardDoc).where(OrderBoardDoc.kind == "salesorder", OrderBoardDoc.zoho_id == zoho_id)
        )
    ).scalar_one()


@pytest.fixture
def parcels(zoho, monkeypatch):  # noqa: F811
    """Picklists and create_package on the fake: each call is recorded and shows on the stored order."""
    zoho.created = []
    zoho.create_gate = None
    zoho.create_entered = asyncio.Event()
    zoho.create_error = None
    zoho.picklists = {}
    zoho.writes = []
    zoho.bodies = {}
    zoho.prefill_error = None
    zoho.packages = {}
    zoho.steps = []  # (step, body) per write, for the parcel edit
    zoho.fail_step = None
    zoho.fail_with = ZohoUpstreamError

    def step(name, body):
        """Raise once on ``zoho.fail_step``, before Books changes anything; else record the write."""
        if zoho.fail_step == name:
            zoho.fail_step = None
            raise zoho.fail_with(f"{name} failed")
        zoho.steps.append((name, body))

    def bump(doc):
        """Books moves the order's last_modified_time on every write that touches it."""
        zoho.bumps = getattr(zoho, "bumps", 0) + 1
        doc["last_modified_time"] = f"2026-11-07T08:{zoho.bumps:02d}:00-1000"

    def order_of_picklist(picklist_id):
        return next(
            doc
            for doc in zoho.orders.values()
            if any(p["picklist_id"] == picklist_id for p in doc.get("picklists") or [])
        )

    def order_line(line_id):
        return next(
            line for doc in zoho.orders.values() for line in doc["line_items"] if line["line_item_id"] == line_id
        )

    def box(line_items, sign):
        """Count (sign 1) or uncount (-1) a package's units on the order lines and on the picklist rows."""
        for item in line_items:
            order_line(item["so_line_item_id"])["quantity_packed"] += sign * item["quantity"]
            for pl in zoho.picklists.values():
                for row in pl["line_items"]:
                    if row["line_item_id"] == item.get("picklist_item_id"):
                        row["quantity_packed"] += sign * item["quantity"]

    def listed(line_id):
        return sum(
            row["quantity_to_be_picked"]
            for pl in zoho.picklists.values()
            for row in pl["line_items"]
            if row["so_line_item_id"] == line_id
        )

    async def picklist_prefill(db, salesorder_id):
        if zoho.prefill_error:
            raise zoho.prefill_error
        lines = [
            {
                "salesorder_id": salesorder_id,
                "so_line_item_id": line["line_item_id"],
                "quantity_to_be_picked": line["quantity"] - listed(line["line_item_id"]),
                "quantity_picked": 0,
            }
            for line in zoho.orders[salesorder_id]["line_items"]
        ]
        return {"location_id": "loc1", "line_items": [line for line in lines if line["quantity_to_be_picked"] > 0]}

    def mirror(pl):
        for doc in zoho.orders.values():
            for entry in doc.get("picklists") or []:
                if entry["picklist_id"] == pl["picklist_id"]:
                    entry["status"] = pl["status"]

    async def create_picklist(db, body):
        step("create_picklist", body)
        zoho.writes.append("create_picklist")
        zoho.bodies["create_picklist"] = body
        pid = f"pl{len(zoho.picklists) + 1}"
        pl = {
            "picklist_id": pid,
            "picklist_number": f"PL-{len(zoho.picklists) + 1:05d}",
            "status": "yet_to_start",
            "date": body["date"],
            "location_id": body["location_id"],
            "line_items": [
                {**row, "line_item_id": f"{pid}-{row['so_line_item_id']}", "quantity_packed": 0}
                for row in body["line_items"]
            ],
        }
        zoho.picklists[pid] = pl
        doc = zoho.orders[body["line_items"][0]["salesorder_id"]]
        doc.setdefault("picklists", []).append(
            {"picklist_id": pid, "picklist_number": pl["picklist_number"], "status": pl["status"], "date": pl["date"]}
        )
        return copy.deepcopy(pl)

    async def get_picklist(db, picklist_id):
        if picklist_id not in zoho.picklists:
            raise ZohoNotFound("no such picklist")
        return copy.deepcopy(zoho.picklists[picklist_id])

    async def update_picklist(db, picklist_id, body):
        step("picklist", body)
        zoho.writes.append("update_picklist")
        zoho.bodies["update_picklist"] = zoho.bodies["picklist"] = body
        pl = zoho.picklists[picklist_id]
        bump(order_of_picklist(picklist_id))
        done = pl["status"] == "completed"
        if done:  # a completed picklist's units count as picked on the order
            for row in pl["line_items"]:
                order_line(row["so_line_item_id"])["quantity_picked"] -= row["quantity_picked"]
        sent = {row["line_item_id"]: row for row in body["line_items"] if row.get("line_item_id")}
        pl["line_items"] = [
            {**row, **sent[row["line_item_id"]]} for row in pl["line_items"] if row["line_item_id"] in sent
        ] + [
            {**row, "line_item_id": f"{picklist_id}-{row['so_line_item_id']}", "quantity_packed": 0}
            for row in body["line_items"]
            if not row.get("line_item_id")
        ]
        if done:
            for row in pl["line_items"]:
                order_line(row["so_line_item_id"])["quantity_picked"] += row["quantity_picked"]
        else:
            pl["status"] = "in_progress"
        mirror(pl)
        return copy.deepcopy(pl)

    async def complete_picklist(db, picklist_id):
        step("complete_picklist", picklist_id)
        zoho.writes.append("complete_picklist")
        pl = zoho.picklists[picklist_id]
        pl["status"] = "completed"
        mirror(pl)
        for row in pl["line_items"]:
            for doc in zoho.orders.values():
                for line in doc["line_items"]:
                    if line["line_item_id"] == row["so_line_item_id"]:
                        line["quantity_picked"] = line.get("quantity_picked", 0) + row["quantity_picked"]

    async def create_package(db, salesorder_id, *, date, line_items):
        zoho.create_entered.set()
        if zoho.create_gate:
            await zoho.create_gate.wait()
        if zoho.create_error:
            raise zoho.create_error
        step("create_package", line_items)
        zoho.writes.append("create_package")
        zoho.created.append((salesorder_id, date, line_items))
        doc = zoho.orders[salesorder_id]
        bump(doc)
        for item in line_items:
            for line in doc["line_items"]:
                if line["line_item_id"] == item["so_line_item_id"]:
                    line["quantity_packed"] += item["quantity"]
            for pl in zoho.picklists.values():
                for row in pl["line_items"]:
                    if row["line_item_id"] == item.get("picklist_item_id"):
                        row["quantity_packed"] += item["quantity"]
        doc["packages"] = [{"package_id": "pk1", "package_number": "PKG-00001", "status": "not_shipped"}]
        return {"package_id": "pk1", "package_number": "PKG-00001"}

    async def get_package(db, package_id):
        if package_id not in zoho.packages:
            raise ZohoNotFound("no such package")
        return copy.deepcopy(zoho.packages[package_id])

    async def update_package(db, package_id, salesorder_id, body):
        step("parcel", body)
        zoho.bodies["parcel"] = body
        bump(zoho.orders[salesorder_id])
        package = zoho.packages[package_id]
        box(package["line_items"], -1)
        package["line_items"] = copy.deepcopy(body["line_items"])
        box(package["line_items"], 1)
        return copy.deepcopy(package)

    async def delete_package(db, package_id):
        step("delete_package", package_id)
        box(zoho.packages.pop(package_id)["line_items"], -1)
        for doc in zoho.orders.values():
            if any(p["package_id"] == package_id for p in doc.get("packages") or []):
                bump(doc)
            doc["packages"] = [p for p in doc.get("packages") or [] if p["package_id"] != package_id]

    async def delete_picklist(db, picklist_id):
        step("delete_picklist", picklist_id)
        bump(order_of_picklist(picklist_id))
        pl = zoho.picklists.pop(picklist_id)
        if pl["status"] == "completed":
            for row in pl["line_items"]:
                order_line(row["so_line_item_id"])["quantity_picked"] -= row["quantity_picked"]
        for doc in zoho.orders.values():
            doc["picklists"] = [p for p in doc.get("picklists") or [] if p["picklist_id"] != picklist_id]

    for call in (
        picklist_prefill,
        create_picklist,
        get_picklist,
        update_picklist,
        complete_picklist,
        create_package,
        get_package,
        update_package,
        delete_package,
        delete_picklist,
    ):
        monkeypatch.setattr(zoho_service, call.__name__, call)
    return zoho


async def _board(db, zoho, *docs):
    await _synced(db, zoho, *docs)


async def _pick(db, salesorder_id, quantities) -> str:
    """A picklist made here, and the passes that confirm the stored copy afterwards (as when the operator
    comes back from the shelf)."""
    picklist = await actions.create_picklist(db, salesorder_id, quantities)
    await sync.run_pass(db)
    await sync.run_pass(db)
    return picklist["id"]


def _two_lines(n=1, qty=2):
    doc = order(n, qty=qty)
    doc["line_items"].append({**doc["line_items"][0], "line_item_id": "lb", "item_id": "B"})
    return doc


@pytest.mark.asyncio
async def test_stamp_is_on_the_row_and_survives_a_sync_pass(db_session, zoho):
    await _board(db_session, zoho, order(1))
    row = await actions.stamp_print(db_session, "so1", "paul", "PL-1")
    assert row["prep"]["by"] == "paul"
    printed = await events_of(db_session, "so1")
    assert [e.kind for e in printed] == ["prep.printed"] and printed[0].detail == {"picklist": "PL-1"}
    assert (printed[0].actor_class, printed[0].actor_name) == ("user", "paul")
    await sync.run_pass(db_session)
    await sync.run_pass(db_session)
    assert (await sync.read_board(db_session))["rows"][0]["prep"] == row["prep"]
    assert (await sync.read_board(db_session))["sync"]["pending"] == 0


@pytest.mark.asyncio
async def test_a_stamp_pings_the_open_pages(db_session, zoho, monkeypatch):
    await _board(db_session, zoho, order(1))
    sent = []

    async def broadcast(message, **_):
        sent.append(message)

    monkeypatch.setattr(sync.ws_manager, "broadcast", broadcast)
    await actions.stamp_print(db_session, "so1", "paul")
    await actions.stamp_contact(db_session, "so1", "paul")
    await actions.stamp_contact(db_session, "so1", "paul")  # the first stamp is kept: nothing changed
    assert [e.kind for e in await events_of(db_session, "so1")] == [
        "prep.printed",
        "sms.sent",
        "sms.sent",
    ]  # one per send
    # A stamp never moves the finished list.
    assert sent == [{"type": "order_board_updated", "finished": False, "quotes": False}] * 2


@pytest.mark.asyncio
async def test_stamp_on_an_order_off_the_board_is_refused(db_session, zoho):
    await _board(db_session, zoho, order(1))
    with pytest.raises(actions.OrderNotOnBoard):
        await actions.stamp_print(db_session, "nope", "paul")


# --- Picklist ----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preview_offers_what_books_offers_within_what_the_shelf_covers(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=3))
    assert await actions.picklist_preview(db_session, "so1") == {"lines": [{"line_id": "l1", "quantity": 3}]}
    parcels.stock["A"] = 2
    await sync.run_pass(db_session)
    assert await actions.picklist_preview(db_session, "so1") == {"lines": [{"line_id": "l1", "quantity": 2}]}
    assert parcels.writes == []


@pytest.mark.asyncio
async def test_preview_sets_aside_the_units_picked_and_not_boxed(db_session, parcels):
    doc = order(1, qty=5)
    doc["line_items"][0]["quantity_picked"] = 2  # an older, completed picklist that was never boxed
    parcels.stock["A"] = 4
    await _board(db_session, parcels, doc)
    assert await actions.picklist_preview(db_session, "so1") == {"lines": [{"line_id": "l1", "quantity": 2}]}
    assert (await sync.read_board(db_session))["rows"][0]["picked"] == 2


@pytest.mark.asyncio
async def test_create_picklist_sends_the_chosen_units_and_shows_on_the_row(db_session, parcels):
    await _board(db_session, parcels, _two_lines(qty=3))
    parcels.stock["B"] = 3
    await sync.run_pass(db_session)
    picklist = await actions.create_picklist(db_session, "so1", {"l1": 2, "lb": 0})
    assert picklist == {"id": "pl1", "number": "PL-00001"}
    assert parcels.bodies["create_picklist"] == {
        "date": org_today(),
        "location_id": "loc1",
        "parent_entity": "salesorder",
        "group_by": "none",
        "line_items": [
            {"salesorder_id": "so1", "so_line_item_id": "l1", "quantity_to_be_picked": 2, "quantity_picked": 0}
        ],
    }
    row = (await sync.read_board(db_session))["rows"][0]
    assert row["picklists"] == [{"id": "pl1", "number": "PL-00001", "status": "yet_to_start", "date": org_today()}]
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["picklist.created"]
    assert events[0].detail == {"picklist": "PL-00001", "units": 2}


@pytest.mark.asyncio
async def test_cancel_picklist_deletes_it_drops_the_print_stamp_and_frees_the_order(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=2))
    picklist = await actions.create_picklist(db_session, "so1", {"l1": 2})
    await actions.stamp_print(db_session, "so1", "paul", picklist["number"])
    assert (await sync.read_board(db_session))["rows"][0]["prep"]

    await actions.cancel_picklist(db_session, "so1", picklist["id"], by="paul")

    assert ("delete_picklist", picklist["id"]) in parcels.steps
    row = (await sync.read_board(db_session))["rows"][0]
    assert row["picklists"] == [] and row["prep"] is None
    events = await events_of(db_session, "so1")
    assert events[-1].kind == "picklist.cancelled" and events[-1].detail == {"picklist": "PL-00001"}
    # Nothing left to cancel: a second click is refused without a write.
    with pytest.raises(actions.OrderActionRefused, match="unknown_picklist"):
        await actions.cancel_picklist(db_session, "so1", picklist["id"])


@pytest.mark.asyncio
async def test_cancel_picklist_frees_a_completed_one_with_nothing_boxed(db_session, parcels):
    # A parcel that failed after its picklist was completed: picked units, no box, nothing else can free them.
    await _board(db_session, parcels, order(1, qty=2))
    picklist = await actions.create_picklist(db_session, "so1", {"l1": 2})
    for held in parcels.orders["so1"]["picklists"]:
        held["status"] = "completed"
    await actions.cancel_picklist(db_session, "so1", picklist["id"])
    assert ("delete_picklist", picklist["id"]) in parcels.steps


@pytest.mark.asyncio
async def test_cancel_picklist_is_refused_once_a_parcel_holds_its_units(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=2))
    picklist = await actions.create_picklist(db_session, "so1", {"l1": 2})
    parcels.picklists[picklist["id"]]["line_items"][0]["quantity_packed"] = 1  # boxed in Books from the open picklist
    writes = len(parcels.steps)
    with pytest.raises(actions.OrderActionRefused, match="picklist_packed"):
        await actions.cancel_picklist(db_session, "so1", picklist["id"])
    assert len(parcels.steps) == writes


@pytest.mark.asyncio
async def test_cancel_picklist_is_refused_when_it_also_holds_another_orders_lines(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=2))
    picklist = await actions.create_picklist(db_session, "so1", {"l1": 2})
    parcels.picklists[picklist["id"]]["line_items"][0]["salesorder_id"] = "so2"
    writes = len(parcels.steps)
    with pytest.raises(actions.OrderActionRefused, match="picklist_shared"):
        await actions.cancel_picklist(db_session, "so1", picklist["id"])
    assert len(parcels.steps) == writes
    assert not any(step[0] == "delete_picklist" for step in parcels.steps)


@pytest.mark.asyncio
async def test_a_cancel_picklist_timeout_refreshes_once_and_keeps_stamp_and_log(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1, qty=2))
    picklist = await actions.create_picklist(db_session, "so1", {"l1": 2})
    await actions.stamp_print(db_session, "so1", "paul", picklist["number"])

    async def timeout(db, picklist_id):
        raise ZohoUpstreamError("timeout")

    monkeypatch.setattr(zoho_service, "delete_picklist", timeout)
    reads = parcels.calls["detail"]
    with pytest.raises(ZohoUpstreamError, match="timeout"):
        await actions.cancel_picklist(db_session, "so1", picklist["id"], by="paul")
    # stored-copy check and re-read before the write, then the best-effort refresh
    assert parcels.calls["detail"] == reads + 3
    assert (await sync.read_board(db_session))["rows"][0]["prep"]
    assert "picklist.cancelled" not in [e.kind for e in await events_of(db_session, "so1")]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ZohoUnreachable("timeout"), ZohoAmbiguous("late")])
async def test_a_cancel_picklist_timeout_after_books_deleted_it_counts_as_done(db_session, parcels, monkeypatch, error):
    await _board(db_session, parcels, order(1, qty=2))
    picklist = await actions.create_picklist(db_session, "so1", {"l1": 2})
    await actions.stamp_print(db_session, "so1", "paul", picklist["number"])
    real_delete = zoho_service.delete_picklist

    async def applied_then_late(db, picklist_id):
        await real_delete(db, picklist_id)
        raise error

    monkeypatch.setattr(zoho_service, "delete_picklist", applied_then_late)
    await actions.cancel_picklist(db_session, "so1", picklist["id"], by="paul")
    assert not (await sync.read_board(db_session))["rows"][0]["prep"]
    assert "picklist.cancelled" in [e.kind for e in await events_of(db_session, "so1")]


@pytest.mark.asyncio
async def test_a_failed_stamp_delete_after_a_books_picklist_delete_is_not_an_error(
    db_session, parcels, monkeypatch, caplog
):
    await _board(db_session, parcels, order(1, qty=2))
    picklist = await actions.create_picklist(db_session, "so1", {"l1": 2})
    await actions.stamp_print(db_session, "so1", "paul", picklist["number"])
    real_execute = db_session.execute

    async def execute(stmt, *a, **kw):
        if str(stmt).startswith("DELETE"):
            raise OperationalError("DELETE", {}, Exception("database is locked"))
        return await real_execute(stmt, *a, **kw)

    monkeypatch.setattr(db_session, "execute", execute)
    with caplog.at_level("WARNING"):
        await actions.cancel_picklist(db_session, "so1", picklist["id"], by="paul")
    assert "OperationalError" in caplog.text
    assert "picklist.cancelled" in [e.kind for e in await events_of(db_session, "so1")]


@pytest.mark.asyncio
async def test_a_forced_line_ignores_the_shelf(db_session, parcels):
    parcels.stock["A"] = 0
    await _board(db_session, parcels, order(1, qty=2))
    picklist = await actions.create_picklist(db_session, "so1", {"l1": 2}, force=frozenset({"l1"}))
    assert picklist["id"]
    assert parcels.bodies["create_picklist"]["line_items"][0]["quantity_to_be_picked"] == 2
    events = await events_of(db_session, "so1")
    assert events[0].detail == {"picklist": "PL-00001", "units": 2, "forced": ["l1"]}


@pytest.mark.asyncio
async def test_without_force_a_stockless_line_is_still_refused(db_session, parcels):
    parcels.stock["A"] = 0
    await _board(db_session, parcels, order(1, qty=2))
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_picklist(db_session, "so1", {"l1": 2})
    assert e.value.args[0] == "too_many"
    assert parcels.writes == []


@pytest.mark.asyncio
async def test_force_never_exceeds_what_books_offers(db_session, parcels):
    parcels.stock["A"] = 0
    await _board(db_session, parcels, order(1, qty=2))
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_picklist(db_session, "so1", {"l1": 3}, force=frozenset({"l1"}))
    assert e.value.args[0] == "too_many"
    assert parcels.writes == []


@pytest.mark.asyncio
async def test_a_forced_line_does_not_free_an_unforced_stockless_one(db_session, parcels):
    parcels.stock["A"] = 0
    parcels.stock["B"] = 0
    await _board(db_session, parcels, _two_lines(qty=2))
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_picklist(db_session, "so1", {"l1": 2, "lb": 1}, force=frozenset({"l1"}))
    assert e.value.args[0] == "too_many"
    assert parcels.writes == []
    await actions.create_picklist(db_session, "so1", {"l1": 2}, force=frozenset({"l1"}))
    assert [line["so_line_item_id"] for line in parcels.bodies["create_picklist"]["line_items"]] == ["l1"]
    assert (await events_of(db_session, "so1"))[0].detail == {"picklist": "PL-00001", "units": 2, "forced": ["l1"]}


@pytest.mark.asyncio
async def test_forcing_one_line_logs_only_the_forced_line_of_two(db_session, parcels):
    parcels.stock["A"] = 0
    parcels.stock["B"] = 3
    await _board(db_session, parcels, _two_lines(qty=2))
    await actions.create_picklist(db_session, "so1", {"l1": 2, "lb": 2}, force=frozenset({"l1"}))
    assert (await events_of(db_session, "so1"))[0].detail == {"picklist": "PL-00001", "units": 4, "forced": ["l1"]}


@pytest.mark.asyncio
async def test_a_forced_id_not_on_the_order_changes_nothing_and_is_not_logged(db_session, parcels):
    parcels.stock["A"] = 0
    await _board(db_session, parcels, order(1, qty=2))
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_picklist(db_session, "so1", {"l1": 2}, force=frozenset({"ghost"}))
    assert e.value.args[0] == "too_many"
    assert parcels.writes == []
    parcels.stock["A"] = 2
    await sync.run_pass(db_session)
    await actions.create_picklist(db_session, "so1", {"l1": 2}, force=frozenset({"ghost"}))
    assert (await events_of(db_session, "so1"))[0].detail == {"picklist": "PL-00001", "units": 2}


@pytest.mark.asyncio
async def test_a_forced_line_also_picked_and_not_boxed_ignores_the_set_aside_units(db_session, parcels):
    doc = order(1, qty=5)
    doc["line_items"][0]["quantity_picked"] = 2
    parcels.stock["A"] = 4
    await _board(db_session, parcels, doc)
    assert await actions.picklist_preview(db_session, "so1") == {"lines": [{"line_id": "l1", "quantity": 2}]}
    with pytest.raises(actions.OrderActionRefused):
        await actions.create_picklist(db_session, "so1", {"l1": 5})
    await actions.create_picklist(db_session, "so1", {"l1": 5}, force=frozenset({"l1"}))
    assert parcels.bodies["create_picklist"]["line_items"][0]["quantity_to_be_picked"] == 5


@pytest.mark.asyncio
async def test_a_forced_fractional_quantity_is_rounded_in_the_event(db_session, parcels):
    parcels.stock["A"] = 0
    await _board(db_session, parcels, order(1, qty=0.3))
    await actions.create_picklist(db_session, "so1", {"l1": 0.1 + 0.2}, force=frozenset({"l1"}))
    assert (await events_of(db_session, "so1"))[0].detail == {"picklist": "PL-00001", "units": 0.3, "forced": ["l1"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "code"),
    [
        ({}, "nothing_to_pack"),
        ({"l1": 0}, "nothing_to_pack"),
        ({"nope": 1}, "unknown_line"),
        ({"l1": 3}, "too_many"),
        ({"l1": -1}, "bad_quantity"),
        ({"l1": float("nan")}, "bad_quantity"),
    ],
)
async def test_create_picklist_refuses_without_writing(db_session, parcels, asked, code):
    await _board(db_session, parcels, order(1, qty=2))
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_picklist(db_session, "so1", asked)
    assert e.value.args[0] == code
    assert parcels.writes == []


@pytest.mark.asyncio
async def test_one_open_picklist_at_a_time(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=3))
    await _pick(db_session, "so1", {"l1": 1})
    for call in (actions.picklist_preview(db_session, "so1"), actions.create_picklist(db_session, "so1", {"l1": 1})):
        with pytest.raises(actions.OrderActionRefused) as e:
            await call
        assert e.value.args[0] == "picklist_open"
    assert parcels.writes == ["create_picklist"]


@pytest.mark.asyncio
async def test_a_rate_limited_prefill_is_busy_and_opens_the_window(db_session, parcels):
    await _board(db_session, parcels, order(1))
    parcels.prefill_error = _rate_limited()
    with pytest.raises(sync.ZohoBusy):
        await actions.create_picklist(db_session, "so1", {"l1": 1})
    _assert_window_open()
    assert parcels.writes == []


@pytest.mark.asyncio
async def test_a_picklist_timeout_triggers_one_refresh_and_reraises(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1))

    async def timeout(db, body):
        raise ZohoUpstreamError("timeout")

    monkeypatch.setattr(zoho_service, "create_picklist", timeout)
    reads = parcels.calls["detail"]
    with pytest.raises(ZohoUpstreamError, match="timeout"):
        await actions.create_picklist(db_session, "so1", {"l1": 1})
    assert parcels.calls["detail"] == reads + 1


@pytest.mark.asyncio
async def test_content_lists_what_is_left_to_box(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=3))
    pl = await _pick(db_session, "so1", {"l1": 2})
    content = await actions.picklist_content(db_session, "so1", pl)
    assert content == {
        "id": "pl1",
        "number": "PL-00001",
        "status": "yet_to_start",
        "lines": [{"line_id": "l1", "quantity": 2}],
    }
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.picklist_content(db_session, "so1", "nope")
    assert e.value.args[0] == "unknown_picklist"


@pytest.mark.asyncio
async def test_busy_zoho_gives_no_picklist_preview(db_session, parcels):
    await _board(db_session, parcels, order(1))
    parcels.meter = sync.OPERATOR_CALL_CEILING
    reads = parcels.calls["detail"]
    with pytest.raises(sync.ZohoBusy):
        await actions.picklist_preview(db_session, "so1")
    assert parcels.calls["detail"] == reads
    assert parcels.writes == []


@pytest.mark.asyncio
async def test_a_picklist_gone_from_books_is_unknown(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1))
    pl = await _pick(db_session, "so1", {"l1": 1})

    async def gone(db, picklist_id):
        raise ZohoNotFound("no such picklist")

    monkeypatch.setattr(zoho_service, "get_picklist", gone)
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.picklist_content(db_session, "so1", pl)
    assert e.value.args[0] == "unknown_picklist"
    assert sync_common._rate_limited_until == 0.0


@pytest.mark.asyncio
async def test_a_rate_limited_picklist_read_is_busy_and_opens_the_window(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1))
    pl = await _pick(db_session, "so1", {"l1": 1})

    async def limited(db, picklist_id):
        raise _rate_limited()

    monkeypatch.setattr(zoho_service, "get_picklist", limited)
    with pytest.raises(sync.ZohoBusy):
        await actions.picklist_content(db_session, "so1", pl)
    _assert_window_open()


# --- Parcel ------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parcel_completes_the_picklist_then_boxes_its_units(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=3))
    pl = await _pick(db_session, "so1", {"l1": 2})
    number = await actions.create_parcel(db_session, "so1", pl, {"l1": 2, "other": 0})
    assert number == "PKG-00001"
    assert parcels.writes == ["create_picklist", "update_picklist", "complete_picklist", "create_package"]
    assert parcels.bodies["update_picklist"] == {
        "date": org_today(),
        "location_id": "loc1",
        "line_items": [{"line_item_id": "pl1-l1", "quantity_to_be_picked": 2, "quantity_picked": 2}],
    }
    assert parcels.created == [
        ("so1", org_today(), [{"so_line_item_id": "l1", "quantity": 2, "picklist_item_id": "pl1-l1"}])
    ]
    row = (await sync.read_board(db_session))["rows"][0]
    assert (row["picklists"][0]["status"], row["picked"]) == ("completed", 0)
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["picklist.created", "package.created"]  # _pick made the picklist
    assert events[1].detail == {"package": "PKG-00001", "picklist": "PL-00001", "units": 2}
    # Boxed, nothing is left to pack; the reprinted sheet still lists what the picklist held.
    assert (await actions.picklist_content(db_session, "so1", pl))["lines"] == []
    assert (await actions.picklist_content(db_session, "so1", pl, whole=True))["lines"] == [
        {"line_id": "l1", "quantity": 2}
    ]
    assert events[1].actor_class == "user"
    # The last unit boxed: the order says so once, for the bell.
    await actions.create_parcel(db_session, "so1", await _pick(db_session, "so1", {"l1": 1}), {"l1": 1})
    assert [e.kind for e in await events_of(db_session, "so1")][-2:] == ["package.created", "order.packed"]


@pytest.mark.asyncio
async def test_failed_write_records_nothing(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1, qty=3))
    pl = await _pick(db_session, "so1", {"l1": 2})

    async def boom(db, salesorder_id, *, date, line_items):
        raise ZohoUpstreamError("timeout")

    monkeypatch.setattr(zoho_service, "create_package", boom)
    with pytest.raises(ZohoUpstreamError):
        await actions.create_parcel(db_session, "so1", pl, {"l1": 2})
    assert [e.kind for e in await events_of(db_session, "so1")] == ["picklist.created"]  # from _pick only


@pytest.mark.asyncio
async def test_boxing_less_than_picked_frees_the_rest_for_a_second_picklist(db_session, parcels):
    await _board(db_session, parcels, _two_lines(qty=3))
    parcels.stock["B"] = 3
    await sync.run_pass(db_session)
    pl = await _pick(db_session, "so1", {"l1": 3, "lb": 3})
    await actions.create_parcel(db_session, "so1", pl, {"l1": 2})  # one missing on the shelf, lb left for later
    assert parcels.bodies["update_picklist"]["line_items"] == [
        {"line_item_id": "pl1-l1", "quantity_to_be_picked": 2, "quantity_picked": 2}
    ]
    assert await actions.picklist_preview(db_session, "so1") == {
        "lines": [{"line_id": "l1", "quantity": 1}, {"line_id": "lb", "quantity": 3}]
    }
    second = await _pick(db_session, "so1", {"l1": 1, "lb": 3})
    await actions.create_parcel(db_session, "so1", second, {"l1": 1, "lb": 3})
    row = (await sync.read_board(db_session))["rows"][0]
    assert [line["packable"] for line in row["lines"]] == [0, 0]
    assert [p["status"] for p in row["picklists"]] == ["completed", "completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "code"),
    [
        ({}, "nothing_to_pack"),
        ({"l1": 0}, "nothing_to_pack"),
        ({"nope": 1}, "unknown_line"),
        ({"l1": 3}, "too_many"),
        ({"l1": -1}, "bad_quantity"),
        ({"l1": float("nan")}, "bad_quantity"),
        ({"l1": float("inf")}, "bad_quantity"),
    ],
)
async def test_create_parcel_refuses_without_calling_zoho(db_session, parcels, asked, code):
    await _board(db_session, parcels, order(1, qty=3))
    pl = await _pick(db_session, "so1", {"l1": 2})
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_parcel(db_session, "so1", pl, asked)
    assert e.value.args[0] == code
    assert parcels.writes == ["create_picklist"]


@pytest.mark.asyncio
async def test_a_picklist_of_another_order_or_shared_with_one_is_refused(db_session, parcels):
    await _board(db_session, parcels, order(1), order(2))
    other = await _pick(db_session, "so2", {"l2": 1})
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_parcel(db_session, "so1", other, {"l1": 1})
    assert e.value.args[0] == "unknown_picklist"
    mine = await _pick(db_session, "so1", {"l1": 1})
    parcels.picklists[mine]["line_items"].append({**parcels.picklists[other]["line_items"][0]})
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_parcel(db_session, "so1", mine, {"l1": 1})
    assert e.value.args[0] == "picklist_shared"
    assert parcels.writes == ["create_picklist", "create_picklist"]


@pytest.mark.asyncio
async def test_create_parcel_on_an_order_off_the_board_is_refused(db_session, parcels):
    with pytest.raises(actions.OrderNotOnBoard):
        await actions.create_parcel(db_session, "so1", "pl1", {"l1": 1})


@pytest.mark.asyncio
async def test_fractional_units_can_be_boxed_in_full(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=2.5))
    pl = await _pick(db_session, "so1", {"l1": 2.5})
    await actions.create_parcel(db_session, "so1", pl, {"l1": 2.5})
    assert parcels.created[0][2] == [{"so_line_item_id": "l1", "quantity": 2.5, "picklist_item_id": "pl1-l1"}]


@pytest.mark.asyncio
async def test_busy_zoho_is_not_called(db_session, parcels):
    await _board(db_session, parcels, order(1))
    pl = await _pick(db_session, "so1", {"l1": 1})
    parcels.meter = sync.OPERATOR_CALL_CEILING
    with pytest.raises(sync.ZohoBusy):
        await actions.create_parcel(db_session, "so1", pl, {"l1": 1})
    with pytest.raises(sync.ZohoBusy):
        await actions.picklist_content(db_session, "so1", pl)
    assert parcels.writes == ["create_picklist"]


@pytest.mark.asyncio
async def test_second_writer_on_the_same_order_is_refused(file_sessions, parcels):
    async with file_sessions() as one, file_sessions() as two:
        await _board(one, parcels, order(1), order(2))
        pl1, pl2 = await _pick(one, "so1", {"l1": 1}), await _pick(two, "so2", {"l2": 1})
        parcels.create_gate = asyncio.Event()
        first = asyncio.create_task(actions.create_parcel(one, "so1", pl1, {"l1": 1}))
        await parcels.create_entered.wait()
        with pytest.raises(actions.OrderBusy):
            await actions.create_parcel(two, "so1", pl1, {"l1": 1})
        with pytest.raises(actions.OrderBusy):
            await actions.create_picklist(two, "so1", {"l1": 1})
        other = asyncio.create_task(actions.create_parcel(two, "so2", pl2, {"l2": 1}))
        parcels.create_gate.set()
        assert await first == await other == "PKG-00001"
        assert [c[0] for c in parcels.created] == ["so1", "so2"]


@pytest.mark.asyncio
async def test_parcel_clears_the_stamp_and_the_row_shows_the_boxed_units(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=3))
    pl = await _pick(db_session, "so1", {"l1": 2})
    await actions.stamp_print(db_session, "so1", "paul")
    await actions.create_parcel(db_session, "so1", pl, {"l1": 2})
    row = (await sync.read_board(db_session))["rows"][0]
    line = row["lines"][0]
    assert row["prep"] is None
    assert (line["packed_waiting"], line["packable"]) == (2, 1)
    assert row["packages"][0]["number"] == "PKG-00001"


@pytest.mark.asyncio
async def test_a_retry_after_a_refused_parcel_repeats_no_picklist_write(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=3))
    pl = await _pick(db_session, "so1", {"l1": 2})
    await actions.stamp_print(db_session, "so1", "paul")
    parcels.create_error = ZohoRequestRejected("no")
    with pytest.raises(ZohoRequestRejected):
        await actions.create_parcel(db_session, "so1", pl, {"l1": 2})
    row = (await sync.read_board(db_session))["rows"][0]
    assert (row["prep"]["by"], row["lines"][0]["packed_waiting"], row["picked"]) == ("paul", 0, 2)
    assert row["picklists"][0]["status"] == "completed"
    parcels.create_error = None
    assert await actions.create_parcel(db_session, "so1", pl, {"l1": 2}) == "PKG-00001"
    assert parcels.writes == ["create_picklist", "update_picklist", "complete_picklist", "create_package"]


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [True, False])
async def test_a_parcel_books_created_behind_a_timeout_is_not_repeated(db_session, parcels, monkeypatch, linked):
    """Books made the package and the answer was lost. The retry is refused whether or not Books counted the
    package on the picklist row: the order's own picked-and-not-boxed units say there is nothing left."""
    await _board(db_session, parcels, order(1, qty=5))
    pl = await _pick(db_session, "so1", {"l1": 2})
    real = zoho_service.create_package

    async def lost_answer(db, salesorder_id, *, date, line_items):
        await real(
            db,
            salesorder_id,
            date=date,
            line_items=line_items if linked else [{**i, "picklist_item_id": ""} for i in line_items],
        )
        raise ZohoUpstreamError("timeout")

    monkeypatch.setattr(zoho_service, "create_package", lost_answer)
    with pytest.raises(ZohoUpstreamError, match="timeout"):
        await actions.create_parcel(db_session, "so1", pl, {"l1": 2})
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_parcel(db_session, "so1", pl, {"l1": 2})
    assert e.value.args[0] == "too_many"
    assert len(parcels.created) == 1
    assert parcels.writes.count("update_picklist") == parcels.writes.count("complete_picklist") == 1


@pytest.mark.asyncio
async def test_units_boxed_in_books_without_the_picklist_are_not_boxed_again(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=2))
    pl = await _pick(db_session, "so1", {"l1": 2})
    parcels.orders["so1"]["line_items"][0]["quantity_packed"] = 2  # a parcel made in Books, not from the picklist
    doc = await _doc(db_session, "so1")
    doc.pending = True
    await db_session.commit()
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_parcel(db_session, "so1", pl, {"l1": 2})
    assert e.value.args[0] == "too_many"
    assert parcels.writes == ["create_picklist"]


@pytest.mark.asyncio
async def test_a_retry_that_boxes_less_leaves_the_rest_on_the_completed_picklist(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=3))
    pl = await _pick(db_session, "so1", {"l1": 3})
    parcels.create_error = ZohoRequestRejected("no")
    with pytest.raises(ZohoRequestRejected):
        await actions.create_parcel(db_session, "so1", pl, {"l1": 3})
    parcels.create_error = None
    await actions.create_parcel(db_session, "so1", pl, {"l1": 2})
    assert (await actions.picklist_content(db_session, "so1", pl))["lines"] == [{"line_id": "l1", "quantity": 1}]
    assert (await sync.read_board(db_session))["rows"][0]["picked"] == 1
    assert await actions.create_parcel(db_session, "so1", pl, {"l1": 1}) == "PKG-00001"
    assert parcels.writes.count("update_picklist") == 1


@pytest.mark.asyncio
async def test_two_rows_for_one_line_are_left_to_books(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=5))
    pl = await _pick(db_session, "so1", {"l1": 3})
    rows = parcels.picklists[pl]["line_items"]
    rows.append({**rows[0], "line_item_id": "pl1-l1-bis", "quantity_to_be_picked": 2})
    for call in (
        actions.picklist_content(db_session, "so1", pl),
        actions.create_parcel(db_session, "so1", pl, {"l1": 1}),
    ):
        with pytest.raises(actions.OrderActionRefused) as e:
            await call
        assert e.value.args[0] == "picklist_shared"
    assert parcels.writes == ["create_picklist"]


@pytest.mark.asyncio
async def test_a_row_already_boxed_stays_on_the_picklist_when_it_is_cut_down(db_session, parcels):
    await _board(db_session, parcels, _two_lines(qty=3))
    parcels.stock["B"] = 3
    await sync.run_pass(db_session)
    pl = await _pick(db_session, "so1", {"l1": 3, "lb": 2})
    row_b = next(r for r in parcels.picklists[pl]["line_items"] if r["so_line_item_id"] == "lb")
    row_b["quantity_packed"] = 2  # boxed in Books from the open picklist
    await actions.create_parcel(db_session, "so1", pl, {"l1": 1})
    assert parcels.bodies["update_picklist"]["line_items"] == [
        {"line_item_id": "pl1-l1", "quantity_to_be_picked": 1, "quantity_picked": 1},
        {"line_item_id": "pl1-lb", "quantity_to_be_picked": 2, "quantity_picked": 2},
    ]
    assert parcels.created[0][2] == [{"so_line_item_id": "l1", "quantity": 1, "picklist_item_id": "pl1-l1"}]


@pytest.mark.asyncio
async def test_prefill_rows_for_one_line_are_summed(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1, qty=5))

    async def split(db, salesorder_id):
        row = {"salesorder_id": "so1", "so_line_item_id": "l1", "quantity_picked": 0}
        return {
            "location_id": "loc1",
            "line_items": [{**row, "quantity_to_be_picked": 3}, {**row, "quantity_to_be_picked": 1}],
        }

    monkeypatch.setattr(zoho_service, "picklist_prefill", split)
    assert await actions.picklist_preview(db_session, "so1") == {"lines": [{"line_id": "l1", "quantity": 4}]}


@pytest.mark.asyncio
async def test_an_update_that_already_completes_the_picklist_is_not_completed_twice(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1))
    pl = await _pick(db_session, "so1", {"l1": 1})
    real = zoho_service.update_picklist

    async def completing(db, picklist_id, body):
        await real(db, picklist_id, body)
        parcels.picklists[picklist_id]["status"] = "completed"
        return {"status": "completed"}

    monkeypatch.setattr(zoho_service, "update_picklist", completing)
    await actions.create_parcel(db_session, "so1", pl, {"l1": 1})
    assert parcels.writes == ["create_picklist", "update_picklist", "create_package"]


@pytest.mark.asyncio
async def test_refresh_failure_after_the_write_still_returns_the_number(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1, qty=3))
    pl = await _pick(db_session, "so1", {"l1": 1})

    async def boom(db, salesorder_id):
        raise ZohoUpstreamError("boom")

    monkeypatch.setattr(zoho_service, "get_salesorder", boom)
    assert await actions.create_parcel(db_session, "so1", pl, {"l1": 1}) == "PKG-00001"
    assert (await _doc(db_session, "so1")).pending is True
    assert (await db_session.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind == "prep"))).first() is None


def _failing_reads(monkeypatch):
    real = zoho_service.get_salesorder

    async def boom(db, salesorder_id):
        raise ZohoUpstreamError("boom")

    monkeypatch.setattr(zoho_service, "get_salesorder", boom)
    return real


@pytest.mark.asyncio
async def test_after_an_unconfirmed_write_the_next_parcel_refreshes_first_and_is_refused(
    db_session, parcels, monkeypatch
):
    await _board(db_session, parcels, order(1, qty=2))
    pl = await _pick(db_session, "so1", {"l1": 2})
    real = _failing_reads(monkeypatch)
    await actions.create_parcel(db_session, "so1", pl, {"l1": 2})  # written, re-read failed
    assert sync.needs_refresh("so1")
    monkeypatch.setattr(zoho_service, "get_salesorder", real)
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_parcel(db_session, "so1", pl, {"l1": 2})
    assert e.value.args[0] == "too_many"
    assert len(parcels.created) == 1
    assert not sync.needs_refresh("so1")


@pytest.mark.asyncio
async def test_if_the_entry_refresh_fails_too_nothing_is_written(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1, qty=2))
    pl = await _pick(db_session, "so1", {"l1": 2})
    _failing_reads(monkeypatch)
    await actions.create_parcel(db_session, "so1", pl, {"l1": 1})
    with pytest.raises(ZohoUpstreamError):
        await actions.create_parcel(db_session, "so1", pl, {"l1": 1})
    assert len(parcels.created) == 1


@pytest.mark.asyncio
async def test_a_create_timeout_triggers_one_refresh_and_reraises(db_session, parcels):
    await _board(db_session, parcels, order(1, qty=2))
    pl = await _pick(db_session, "so1", {"l1": 1})
    parcels.create_error = ZohoUpstreamError("timeout")
    reads = parcels.calls["detail"]
    with pytest.raises(ZohoUpstreamError, match="timeout"):
        await actions.create_parcel(db_session, "so1", pl, {"l1": 1})
    assert parcels.calls["detail"] == reads + 1


@pytest.mark.asyncio
async def test_a_create_timeout_whose_refresh_fails_leaves_the_order_unconfirmed(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1, qty=2))
    pl = await _pick(db_session, "so1", {"l1": 1})
    parcels.create_error = ZohoUpstreamError("timeout")
    _failing_reads(monkeypatch)
    with pytest.raises(ZohoUpstreamError, match="timeout"):
        await actions.create_parcel(db_session, "so1", pl, {"l1": 1})
    assert sync.needs_refresh("so1")


@pytest.mark.asyncio
async def test_a_rate_limited_write_opens_the_back_off_window(db_session, parcels):
    await _board(db_session, parcels, order(1))
    pl = await _pick(db_session, "so1", {"l1": 1})
    parcels.create_error = _rate_limited()
    with pytest.raises(ZohoRateLimited):
        await actions.create_parcel(db_session, "so1", pl, {"l1": 1})
    _assert_window_open()


@pytest.mark.asyncio
async def test_a_database_error_on_the_stamp_delete_still_returns_the_number(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1, qty=2))
    pl = await _pick(db_session, "so1", {"l1": 1})
    await actions.stamp_print(db_session, "so1", "paul")
    real_commit = db_session.commit
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("COMMIT", {}, Exception("database is locked"))
        await real_commit()

    monkeypatch.setattr(db_session, "commit", flaky)
    assert await actions.create_parcel(db_session, "so1", pl, {"l1": 1}) == "PKG-00001"
    assert (await _doc(db_session, "so1")).pending is True


@pytest.mark.asyncio
async def test_reprinting_an_order_with_a_prep_stamp_updates_the_one_row_and_logs_both(db_session, zoho):
    await _board(db_session, zoho, order(1))
    await actions.stamp_print(db_session, "so1", "first")
    row = await actions.stamp_print(db_session, "so1", "second")
    assert row["prep"]["by"] == "second"
    docs = (await db_session.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind == "prep"))).scalars().all()
    assert [d.header["by"] for d in docs] == ["second"]
    assert [e.actor_name for e in await events_of(db_session, "so1") if e.kind == "prep.printed"] == ["first", "second"]


@pytest.mark.asyncio
async def test_a_simultaneous_first_stamp_updates_the_winner_instead_of_failing(file_sessions, zoho, monkeypatch):
    async with file_sessions() as one, file_sessions() as two:
        await _board(one, zoho, order(1))
        real_query = stamp_module._prep_query
        calls = []

        def blind_first(salesorder_id):
            calls.append(1)
            return select(OrderBoardDoc).where(false()) if len(calls) == 1 else real_query(salesorder_id)

        await actions.stamp_print(two, "so1", "winner")  # the winner commits first, with the real query
        monkeypatch.setattr(stamp_module, "_prep_query", blind_first)  # now only `one` looks, and misses the row
        real_rollback = one.rollback
        rollbacks = []

        async def counting_rollback():
            rollbacks.append(1)
            await real_rollback()

        monkeypatch.setattr(one, "rollback", counting_rollback)
        row = await actions.stamp_print(one, "so1", "loser")
        assert rollbacks == [1]  # the IntegrityError recovery ran
        assert row["prep"]["by"] == "loser"
        stamps = (await one.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind == "prep"))).scalars().all()
        assert len(stamps) == 1


@pytest.mark.asyncio
async def test_a_print_stamp_losing_the_unique_key_race_keeps_one_row_with_the_latest_by_and_logs(file_sessions, zoho):
    async with file_sessions() as one, file_sessions() as two:
        await _board(one, zoho, order(1))
        real_commit = one.commit
        raced = []

        async def winner_lands_first():
            if not raced:
                raced.append(1)
                await actions.stamp_print(two, "so1", "winner")
            await real_commit()

        one.commit = winner_lands_first
        row = await actions.stamp_print(one, "so1", "loser", "PL-9")
        assert row["prep"]["by"] == "loser"
        docs = (await one.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind == "prep"))).scalars().all()
        assert [d.header["by"] for d in docs] == ["loser"]
        assert [e.actor_name for e in await events_of(one, "so1") if e.kind == "prep.printed"] == ["winner", "loser"]


@pytest.mark.asyncio
async def test_a_simultaneous_first_contact_stamp_keeps_the_winner_and_still_logs(file_sessions, zoho):
    async with file_sessions() as one, file_sessions() as two:
        await _board(one, zoho, order(1))
        real_commit = one.commit
        raced = []

        async def winner_lands_first():
            if not raced:
                raced.append(1)
                await actions.stamp_contact(two, "so1", "winner")
            await real_commit()

        one.commit = winner_lands_first
        await actions.stamp_contact(one, "so1", "loser")
        docs = (await one.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind == "contact"))).scalars().all()
        assert [d.header["by"] for d in docs] == ["winner"]
        assert [e.actor_name for e in await events_of(one, "so1") if e.kind == "sms.sent"] == ["winner", "loser"]


@pytest.mark.asyncio
async def test_a_pending_stored_copy_is_reread_before_a_parcel(db_session, parcels):
    """The pending flag survives a restart, where the in-memory unconfirmed mark does not."""
    await _board(db_session, parcels, order(1, qty=2))
    # A picklist made in Books meanwhile: the stored copy does not list it yet.
    await zoho_service.create_picklist(
        db_session,
        {
            "date": "2026-11-01",
            "location_id": "loc1",
            "line_items": [
                {"salesorder_id": "so1", "so_line_item_id": "l1", "quantity_to_be_picked": 2, "quantity_picked": 0}
            ],
        },
    )
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.create_parcel(db_session, "so1", "pl1", {"l1": 2})
    assert e.value.args[0] == "unknown_picklist"
    doc = await _doc(db_session, "so1")
    doc.pending = True
    await db_session.commit()
    assert await actions.create_parcel(db_session, "so1", "pl1", {"l1": 2}) == "PKG-00001"


@pytest.mark.asyncio
async def test_an_unstored_order_needing_a_refresh_is_not_on_the_board(db_session, parcels):
    await _board(db_session, parcels, order(1))
    sync.note_write("so9")
    with pytest.raises(actions.OrderNotOnBoard):
        await actions.create_parcel(db_session, "so9", "pl1", {"l9": 1})


# --- Hand-over and invoice ---------------------------------------------------------------------------------------

TODAY = org_today()


def _mirror_packages(zoho, salesorder_id):
    zoho.orders[salesorder_id]["packages"] = [
        {
            "package_id": p["package_id"],
            "package_number": p["package_number"],
            "status": p["status"],
            "shipment_id": p["shipment_id"],
            "quantity": sum(line["quantity"] for line in p["line_items"]),
        }
        for p in zoho.packages.values()
        if p["salesorder_id"] == salesorder_id
    ]


def handover_order(zoho, *, qty=3, box=2, status="not_shipped", invoiced=0, advance=0, method=None, service=False):
    """so1 with one line l1 (rate 500) of ``qty`` units; package pk1 holds ``box`` of them."""
    doc = order(1, qty=qty, packed=box)
    line = doc["line_items"][0]
    line["quantity_invoiced"] = doc["quantity_invoiced"] = invoiced
    if status != "not_shipped":
        line["quantity_shipped"] = doc["quantity_shipped"] = box
    if method is not None:
        doc["delivery_method"] = method
    if advance:
        doc["total"] = 1500.0
        doc["contact"] = {"unused_customer_credits": advance}
    if service:
        doc["line_items"].append(
            {
                "line_item_id": "l1s",
                "item_id": "",
                "product_type": "service",
                "name": "Design",
                "quantity": 1,
                "quantity_shipped": 0,
                "quantity_packed": 0,
                "quantity_cancelled": 0,
                "quantity_invoiced": 0,
            }
        )
    zoho.add(doc)
    zoho.packages["pk1"] = {
        "package_id": "pk1",
        "package_number": "PKG-00001",
        "salesorder_id": "so1",
        "status": status,
        "shipment_id": "" if status == "not_shipped" else "sh0",
        "line_items": [{"so_line_item_id": "l1", "quantity": box}],
    }
    _mirror_packages(zoho, "so1")
    return doc


@pytest.fixture
def books(zoho, monkeypatch):  # noqa: F811
    """A recording Books: every call lands in ``books.log`` as (name, args); writes change the stored orders the way
    Books does. ``books.errors[name]`` makes that call raise once, before it has any effect; ``books.late_errors[name]``
    once, after Books acted (a timeout on the way back). ``books.effects`` counts what Books did."""
    import copy

    zoho.log = []
    zoho.packages = {}
    zoho.errors = {}
    zoho.late_errors = {}
    zoho.effects = Counter()
    zoho.hide_shipment_id = False
    zoho.prefill_refused = False
    zoho.invoice_reply = None
    zoho.prefill_extra = {}
    zoho.line_discount = 0
    zoho.unused = []
    zoho.draft_counts = True
    zoho.ship_gate = None
    zoho.ship_entered = asyncio.Event()

    def rec(name, *args):
        zoho.log.append((name, args))
        if name in zoho.errors:
            raise zoho.errors.pop(name)

    def done(name):
        zoho.effects[name] += 1
        if name in zoho.late_errors:
            raise zoho.late_errors.pop(name)

    def count_invoiced(doc, payload):
        for item in payload["line_items"]:
            for line in doc["line_items"]:
                if line["line_item_id"] == item["salesorder_item_id"]:
                    line["quantity_invoiced"] += item["quantity"]

    async def get_salesorder(db, salesorder_id):
        rec("get_salesorder", salesorder_id)
        zoho.calls["detail"] += 1
        return copy.deepcopy(zoho.orders[salesorder_id])

    async def get_package(db, package_id):
        rec("get_package", package_id)
        if package_id not in zoho.packages:
            raise ZohoNotFound("no such package")
        package = copy.deepcopy(zoho.packages[package_id])
        if zoho.hide_shipment_id:
            package["shipment_id"] = ""
        return package

    async def create_shipment(db, salesorder_id, package_id, *, date, delivery_method):
        zoho.ship_entered.set()
        if zoho.ship_gate:
            await zoho.ship_gate.wait()
        rec("create_shipment", salesorder_id, package_id, date, delivery_method)
        package = zoho.packages[package_id]
        package.update(status="shipped", shipment_id="sh1")
        doc = zoho.orders[salesorder_id]
        for item in package["line_items"]:
            for line in doc["line_items"]:
                if line["line_item_id"] == item["so_line_item_id"]:
                    line["quantity_shipped"] += item["quantity"]
                    doc["quantity_shipped"] += item["quantity"]
        _mirror_packages(zoho, salesorder_id)
        done("create_shipment")
        return {"shipment_id": "sh1"}

    async def mark_shipment_delivered(db, shipment_id):
        rec("mark_shipment_delivered", shipment_id)
        package = next(p for p in zoho.packages.values() if p["shipment_id"] == shipment_id)
        package["status"] = "delivered"
        _mirror_packages(zoho, package["salesorder_id"])
        done("mark_shipment_delivered")

    async def invoice_prefill(db, salesorder_id):
        rec("invoice_prefill", salesorder_id)
        if zoho.prefill_refused:
            return None
        doc = zoho.orders[salesorder_id]
        lines = [
            {
                "line_item_id": "",
                "salesorder_item_id": line["line_item_id"],
                "item_id": line["item_id"],
                "name": line["name"],
                "description": "",
                "rate": 500.0,
                "quantity": line["quantity"] - line["quantity_invoiced"],
                "tax_id": "t1",
                "discount": zoho.line_discount,
                "item_total": 0,
            }
            for line in doc["line_items"]
            if line["quantity"] - line["quantity_invoiced"] > 0
        ]
        if not lines:
            return None
        return {
            "customer_id": doc["customer_id"],
            "is_inclusive_tax": True,
            "date": "2020-01-01",
            "discount": 0,
            "shipping_charge": 0,
            "adjustment": 0,
            "notes": "",
            "template_id": "tpl",
            "salesorder_id": salesorder_id,
            "line_items": lines,
            **zoho.prefill_extra,
        }

    async def create_invoice(db, payload):
        rec("create_invoice", payload)
        doc = next(d for d in zoho.orders.values() if d["customer_id"] == payload["customer_id"])
        if zoho.draft_counts:
            count_invoiced(doc, payload)
        total = sum(item["rate"] * item["quantity"] for item in payload["line_items"]) + float(
            payload.get("shipping_charge") or 0
        )
        number = f"INV-{len(doc['invoices']) + 1}"
        doc["invoices"].append(
            {"invoice_id": number.lower(), "invoice_number": number, "status": "draft", "_payload": payload}
        )
        done("create_invoice")
        if zoho.invoice_reply is not None:
            return zoho.invoice_reply
        return {"invoice_id": number.lower(), "invoice_number": number, "total": total, "balance": total}

    async def mark_invoice_sent(db, invoice_id):
        rec("mark_invoice_sent", invoice_id)
        for doc in zoho.orders.values():
            for invoice in doc["invoices"]:
                if invoice["invoice_id"] == invoice_id:
                    invoice["status"] = "sent"
                    if not zoho.draft_counts:  # this Books counts an invoice once it is sent
                        count_invoiced(doc, invoice["_payload"])
        done("mark_invoice_sent")

    async def list_customer_payments(db, customer_id):
        rec("list_customer_payments", customer_id)
        return copy.deepcopy(zoho.unused)

    async def apply_invoice_credits(db, invoice_id, invoice_payments):
        rec("apply_invoice_credits", invoice_id, invoice_payments)
        for applied in invoice_payments:
            for payment in zoho.unused:
                if payment["payment_id"] == applied["payment_id"]:
                    payment["unused_amount"] -= applied["amount_applied"]
        done("apply_invoice_credits")

    for fn in (
        get_salesorder,
        get_package,
        create_shipment,
        mark_shipment_delivered,
        invoice_prefill,
        create_invoice,
        mark_invoice_sent,
        list_customer_payments,
        apply_invoice_credits,
    ):
        monkeypatch.setattr(zoho_service, fn.__name__, fn)
    return zoho


async def _ready(db, books, **kw):
    handover_order(books, **kw)
    await sync.run_pass(db)
    await sync.run_pass(db)
    books.log.clear()


def _names(books):
    return [name for name, _ in books.log]


def _calls(books, name):
    return [args for n, args in books.log if n == name]


@pytest.mark.asyncio
async def test_pickup_runs_every_step_in_order(db_session, books):
    await _ready(db_session, books, advance=600)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 900}]
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert _names(books) == [
        "get_package",
        "create_shipment",
        "mark_shipment_delivered",
        "get_salesorder",
        "invoice_prefill",
        "create_invoice",
        "mark_invoice_sent",
        "list_customer_payments",
        "apply_invoice_credits",
        "get_salesorder",
        "list_customer_payments",  # the re-read: a customer with credit has their retainer money read with the order
    ]
    assert _calls(books, "create_shipment") == [("so1", "pk1", TODAY, "PICK UP")]
    assert _calls(books, "mark_shipment_delivered") == [("sh1",)]
    assert outcome == {
        "package_number": "PKG-00001",
        "shipment": "done",
        "delivered": "done",
        "invoice": "created",
        "invoice_number": "INV-1",
        "manual_reason": None,
        "credit_applied": 600.0,
        "failed_step": None,
        "error": None,
    }
    row = (await sync.read_board(db_session))["rows"][0]
    assert row["packages"][0]["status"] == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "sent"), [(None, "Aito3D"), ("", "Aito3D"), ("pick up", "Aito3D"), ("Chronopost", "Chronopost")]
)
async def test_delivery_is_not_marked_delivered_and_uses_the_orders_method_or_aito3d(db_session, books, method, sent):
    await _ready(db_session, books, method=method)
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="delivery", apply_credit=False)
    assert _calls(books, "create_shipment") == [("so1", "pk1", TODAY, sent)]
    assert "mark_shipment_delivered" not in _names(books)
    assert (outcome["shipment"], outcome["delivered"], outcome["invoice"]) == ("done", "skipped", "created")
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["handover.shipped", "invoice.created"]
    assert events[1].detail["invoice"] == "INV-1" and {"total", "credit_applied"} <= set(events[1].detail)


@pytest.mark.asyncio
async def test_a_parcel_already_shipped_gets_no_second_shipment(db_session, books):
    await _ready(db_session, books, status="shipped")
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert "create_shipment" not in _names(books)
    assert _calls(books, "mark_shipment_delivered") == [("sh0",)]
    assert (outcome["shipment"], outcome["delivered"], outcome["invoice"]) == ("skipped", "done", "created")


@pytest.mark.asyncio
async def test_a_parcel_already_delivered_only_gets_its_invoice(db_session, books):
    await _ready(db_session, books, status="delivered")
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert _names(books) == [
        "get_package",
        "get_salesorder",
        "invoice_prefill",
        "create_invoice",
        "mark_invoice_sent",
        "get_salesorder",
    ]
    assert (outcome["shipment"], outcome["delivered"], outcome["invoice"]) == ("skipped", "skipped", "created")


@pytest.mark.asyncio
async def test_nothing_left_to_invoice_creates_no_invoice(db_session, books):
    await _ready(db_session, books, invoiced=3)  # invoiced up front
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert "create_invoice" not in _names(books)
    assert (outcome["invoice"], outcome["invoice_number"], outcome["failed_step"]) == ("none", None, None)


@pytest.mark.asyncio
async def test_an_order_holding_a_draft_invoice_gets_no_second_one(db_session, books):
    """Should Books not count a draft in quantity_invoiced, the draft still blocks a duplicate."""
    await _ready(db_session, books)
    books.orders["so1"]["invoices"] = [{"invoice_id": "d1", "invoice_number": "INV-0", "status": "draft"}]
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert "create_invoice" not in _names(books)
    assert (outcome["invoice"], outcome["manual_reason"], outcome["invoice_number"], outcome["failed_step"]) == (
        "manual",
        "draft",
        "INV-0",
        None,
    )


@pytest.mark.asyncio
async def test_a_draft_with_nothing_left_to_invoice_is_just_nothing(db_session, books):
    await _ready(db_session, books, invoiced=3)
    books.orders["so1"]["invoices"] = [{"invoice_id": "d1", "invoice_number": "INV-0", "status": "draft"}]
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert (outcome["invoice"], outcome["manual_reason"], outcome["invoice_number"]) == ("none", None, None)


@pytest.mark.asyncio
async def test_preview_points_at_the_draft_that_blocks_the_invoice(db_session, books):
    doc = handover_order(books)
    doc["invoices"] = [{"invoice_id": "d1", "invoice_number": "INV-0", "status": "draft"}]
    await sync.run_pass(db_session)
    await sync.run_pass(db_session)
    preview = await actions.handover_preview(db_session, "so1", "pk1")
    assert (preview["to_invoice"], preview["manual"], preview["manual_reason"]) == (False, True, "draft")
    assert (preview["covered_by"], preview["invoice_total"]) == (["INV-0"], None)


@pytest.mark.asyncio
async def test_a_service_line_rides_on_the_invoice(db_session, books):
    await _ready(db_session, books, service=True)
    await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    (payload,) = _calls(books, "create_invoice")[0]
    assert {(line["salesorder_item_id"], line["quantity"]) for line in payload["line_items"]} == {("l1", 2), ("l1s", 1)}


@pytest.mark.asyncio
async def test_partial_invoice_of_an_order_with_a_shipping_charge_is_left_to_books(db_session, books):
    await _ready(db_session, books, qty=3, box=2)
    books.prefill_extra = {"shipping_charge": 200}
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert "create_invoice" not in _names(books)
    assert (outcome["invoice"], outcome["manual_reason"], outcome["failed_step"]) == ("manual", "order_money", None)


@pytest.mark.asyncio
async def test_an_unparseable_order_money_field_counts_as_set_and_leaves_a_partial_invoice_to_books(db_session, books):
    await _ready(db_session, books, qty=3, box=2)
    books.prefill_extra = {"adjustment": "abc"}
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert "create_invoice" not in _names(books)
    assert (outcome["invoice"], outcome["manual_reason"], outcome["failed_step"]) == ("manual", "order_money", None)


@pytest.mark.asyncio
async def test_whole_remaining_invoice_keeps_the_orders_shipping_charge(db_session, books):
    await _ready(db_session, books, qty=2, box=2)
    books.prefill_extra = {"shipping_charge": 200}
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    (payload,) = _calls(books, "create_invoice")[0]
    assert payload["shipping_charge"] == 200
    assert outcome["invoice"] == "created"


@pytest.mark.asyncio
async def test_invoice_lines_carry_the_order_line_link_and_todays_date(db_session, books):
    await _ready(db_session, books, qty=3, box=2)
    await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    (payload,) = _calls(books, "create_invoice")[0]
    assert payload == {
        "customer_id": "c1",
        "is_inclusive_tax": True,
        "discount": 0,
        "shipping_charge": 0,
        "adjustment": 0,
        "date": TODAY,
        "line_items": [
            {
                "salesorder_item_id": "l1",
                "item_id": "A",
                "name": "Thing",
                "rate": 500.0,
                "quantity": 2,
                "tax_id": "t1",
                "discount": 0,
            }
        ],
    }


@pytest.mark.asyncio
async def test_credit_is_capped_by_the_orders_advance_and_by_the_invoice(db_session, books):
    payments = [
        {"payment_id": "p2", "date": "2026-10-02", "unused_amount": 500},
        {"payment_id": "p0", "date": "2026-08-01", "unused_amount": 0},
        {"payment_id": "p1", "date": "2026-09-01", "unused_amount": 400},
        {"payment_id": "p3", "date": "2026-10-03", "unused_amount": 300},
    ]
    await _ready(db_session, books, advance=600)  # invoice 1000, advance 600
    books.unused = [dict(p) for p in payments]
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert _calls(books, "apply_invoice_credits") == [
        ("inv-1", [{"payment_id": "p1", "amount_applied": 400}, {"payment_id": "p2", "amount_applied": 200}])
    ]
    assert outcome["credit_applied"] == 600

    books.orders.clear()
    books.packages.clear()
    await _ready(db_session, books, advance=5000)  # advance capped at the order's 1500, invoice 1000
    books.unused = [dict(p) for p in payments]
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert _calls(books, "apply_invoice_credits")[-1] == (
        "inv-1",
        [
            {"payment_id": "p1", "amount_applied": 400},
            {"payment_id": "p2", "amount_applied": 500},
            {"payment_id": "p3", "amount_applied": 100},
        ],
    )
    assert outcome["credit_applied"] == 1000


@pytest.mark.asyncio
async def test_the_orders_own_retainer_is_drawn_before_older_payments(db_session, books):
    """A's retainer counts as A's payment on the board, so A's hand-over spends it, not B's older retainer."""
    ret = {"total": 600.0, "balance": 0.0, "status": "paid"}
    books.retainers = {"eA": [{**ret, "id": "rA", "number": "RET-A"}], "eB": [{**ret, "id": "rB", "number": "RET-B"}]}
    books.unused = [
        {"payment_id": "pB", "date": "2026-08-01", "retainerinvoice_id": "rB", "unused_amount": 600},
        {"payment_id": "p0", "date": "2026-07-01", "unused_amount": 300},
        {"payment_id": "pA", "date": "2026-10-01", "retainerinvoice_id": "rA", "unused_amount": 600},
    ]
    books.orders.clear()
    doc = handover_order(books, advance=1200)  # the customer's credit: the two retainers' money
    doc["estimate_id"] = "eA"
    other = order(2, age=30, estimate_id="eB")
    books.add({**other, "contact": doc["contact"]})
    await sync.run_pass(db_session)
    await sync.run_pass(db_session)
    payment = (await sync.find_board_row(db_session, "so1"))["payment"]
    assert (payment["retainer"], payment["advance"]) == (600, 0)
    books.log.clear()
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert _calls(books, "apply_invoice_credits") == [("inv-1", [{"payment_id": "pA", "amount_applied": 600}])]
    assert outcome["credit_applied"] == 600


@pytest.mark.asyncio
async def test_plain_advances_go_before_another_orders_retainer(db_session, books):
    """A's cap is above its own retainer: the rest comes from plain credit, never from B's (older) retainer."""
    ret = {"total": 0.0, "balance": 0.0, "status": "paid"}
    books.retainers = {"eA": [{**ret, "id": "rA", "number": "RET-A"}], "eB": [{**ret, "id": "rB", "number": "RET-B"}]}
    books.unused = [
        {"payment_id": "pB", "date": "2026-07-01", "retainerinvoice_id": "rB", "unused_amount": 300},
        {"payment_id": "p0", "date": "2026-09-01", "unused_amount": 200},
        {"payment_id": "pA", "date": "2026-10-01", "retainerinvoice_id": "rA", "unused_amount": 500},
    ]
    books.orders.clear()
    doc = handover_order(books, advance=1000)
    doc["estimate_id"] = "eA"
    books.add({**order(2, age=30, estimate_id="eB", qty=1), "total": 300.0, "contact": doc["contact"]})
    await sync.run_pass(db_session)
    await sync.run_pass(db_session)
    payment = (await sync.find_board_row(db_session, "so1"))["payment"]
    assert (payment["retainer"], payment["advance"]) == (500, 200)
    books.log.clear()
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert _calls(books, "apply_invoice_credits") == [
        ("inv-1", [{"payment_id": "pA", "amount_applied": 500}, {"payment_id": "p0", "amount_applied": 200}])
    ]
    assert outcome["credit_applied"] == 700


def _settling_credits(books, monkeypatch):
    """Books lowers the invoice balance as credit is applied to it (the shared fake only spends the payment)."""
    apply = zoho_service.apply_invoice_credits

    async def apply_and_settle(db, invoice_id, invoice_payments):
        await apply(db, invoice_id, invoice_payments)
        for invoice in books.orders["so1"]["invoices"]:
            if invoice["invoice_id"] == invoice_id:
                invoice["total"] = 1000.0  # the two boxed units at 500
                invoice["balance"] = 1000.0 - sum(p["amount_applied"] for p in invoice_payments)

    monkeypatch.setattr(zoho_service, "apply_invoice_credits", apply_and_settle)


async def _payments_received(db) -> list:
    return (await db.execute(select(OrderBoardEvent).where(OrderBoardEvent.kind == "payment.received"))).scalars().all()


async def _retainer_order(db, books):
    books.retainers = {"eA": [{"id": "rA", "number": "RET-A", "total": 500.0, "balance": 0.0, "status": "paid"}]}
    books.unused = [{"payment_id": "pA", "date": "2026-10-01", "retainerinvoice_id": "rA", "unused_amount": 500}]
    books.orders.clear()
    doc = handover_order(books, advance=500)
    doc["estimate_id"] = "eA"
    await sync.run_pass(db)
    await sync.run_pass(db)
    assert (await sync.find_board_row(db, "so1"))["payment"]["retainer"] == 500


@pytest.mark.asyncio
async def test_a_retainer_spent_at_hand_over_is_not_a_payment(db_session, books, monkeypatch):
    """The re-read after the hand-over reads the retainer fresh: its money moved to the invoice, nothing new came in."""
    await _retainer_order(db_session, books)
    _settling_credits(books, monkeypatch)
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert (outcome["credit_applied"], outcome["error"]) == (500, None)
    payment = (await sync.find_board_row(db_session, "so1"))["payment"]
    assert (payment["retainer"], payment["invoice_paid"]) == (0, 500)
    assert await _payments_received(db_session) == []


@pytest.mark.asyncio
async def test_a_failed_retainer_reread_after_a_hand_over_logs_no_payment(db_session, books, monkeypatch):
    """The re-read keeps the stale retainer; the refreshed row records nothing, and the next pass sees only a drop."""
    await _retainer_order(db_session, books)
    _settling_credits(books, monkeypatch)
    books.fail_retainers = ZohoUpstreamError("retainers boom")
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert outcome["credit_applied"] == 500
    payment = (await sync.find_board_row(db_session, "so1"))["payment"]
    assert (payment["retainer"], payment["invoice_paid"]) == (500, 500)  # stale until the next pass
    assert await _payments_received(db_session) == []
    books.fail_retainers = None
    await sync.run_pass(db_session)
    assert (await sync.find_board_row(db_session, "so1"))["payment"]["retainer"] == 0
    assert await _payments_received(db_session) == []


@pytest.mark.asyncio
async def test_plain_credit_applied_at_hand_over_is_not_a_payment(db_session, books, monkeypatch):
    await _ready(db_session, books, advance=600)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 600}]
    _settling_credits(books, monkeypatch)
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert outcome["credit_applied"] == 600
    assert (await sync.find_board_row(db_session, "so1"))["payment"]["invoice_paid"] == 600
    assert await _payments_received(db_session) == []
    await sync.run_pass(db_session)
    assert await _payments_received(db_session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("advance", "apply_credit"), [(600, False), (0, True)])
async def test_no_credit_call_when_unticked_or_no_advance(db_session, books, advance, apply_credit):
    await _ready(db_session, books, advance=advance)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 900}]
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=apply_credit)
    # No read for the credit step; the re-read after it reads the payments of a customer who has credit.
    assert "list_customer_payments" not in _names(books)[: _names(books).index("get_salesorder", 4)]
    assert "apply_invoice_credits" not in _names(books)
    assert (outcome["invoice"], outcome["credit_applied"], outcome["failed_step"]) == ("created", 0, None)


@pytest.mark.asyncio
async def test_no_unused_payment_is_not_a_failure(db_session, books):
    await _ready(db_session, books, advance=600)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 0}]
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert "apply_invoice_credits" not in _names(books)
    assert (outcome["invoice"], outcome["credit_applied"], outcome["failed_step"]) == ("created", 0, None)


@pytest.mark.asyncio
async def test_invoice_refused_reports_the_step_and_keeps_the_shipment(db_session, books):
    await _ready(db_session, books)
    books.errors["create_invoice"] = ZohoRequestRejected("Books says no")
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert outcome["shipment"] == outcome["delivered"] == "done"
    assert (outcome["invoice"], outcome["failed_step"], outcome["error"]) == ("failed", "invoice", "Books says no")
    assert _names(books)[-1] == "get_salesorder"  # the closing re-read ran
    row = (await sync.read_board(db_session))["rows"][0]
    assert row["packages"][0]["status"] == "delivered"


@pytest.mark.asyncio
async def test_retry_after_a_refused_invoice_creates_only_the_invoice(db_session, books):
    await _ready(db_session, books)
    books.errors["create_invoice"] = ZohoRequestRejected("Books says no")
    await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert (outcome["shipment"], outcome["delivered"], outcome["invoice"]) == ("skipped", "skipped", "created")
    assert len(_calls(books, "create_shipment")) == len(_calls(books, "mark_shipment_delivered")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing",
    ["mark_shipment_delivered", "invoice_prefill", "create_invoice", "mark_invoice_sent", "list_customer_payments"],
)
@pytest.mark.parametrize("qty", [3, 2])  # 2: the shipment takes the order off the board
@pytest.mark.parametrize("draft_counts", [True, False])
async def test_a_retry_after_any_failed_step_repeats_no_write(db_session, books, failing, qty, draft_counts):
    books.draft_counts = draft_counts
    await _ready(db_session, books, qty=qty, box=2, advance=600)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 900}]
    books.errors[failing] = ZohoUpstreamError("timeout")
    first = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert first["error"] == "timeout"
    await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    succeeded = Counter(_names(books))
    succeeded[failing] -= 1  # the call that raised had no effect
    for write in ("create_shipment", "mark_shipment_delivered", "create_invoice"):
        assert succeeded[write] == 1, write
    # A draft whose "sent" failed stays a draft: the operator sends it in Books, Fenrir never re-invoices it.
    assert succeeded["mark_invoice_sent"] == (0 if failing == "mark_invoice_sent" else 1)
    assert books.packages["pk1"]["status"] == "delivered"
    assert len(books.orders["so1"]["invoices"]) == 1


@pytest.mark.asyncio
async def test_mark_sent_failure_leaves_a_draft_and_applies_no_credit(db_session, books):
    await _ready(db_session, books, advance=600)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 900}]
    books.errors["mark_invoice_sent"] = ZohoRequestRejected("cannot send")
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert (outcome["invoice"], outcome["invoice_number"], outcome["failed_step"]) == ("draft", "INV-1", "sent")
    assert outcome["credit_applied"] == 0
    assert _names(books).count("list_customer_payments") == 1  # the re-read's, not the credit step's
    again = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert again["invoice"] == "none"
    assert len(_calls(books, "create_invoice")) == 1


@pytest.mark.asyncio
async def test_shipment_refused_raises_and_nothing_else_runs(db_session, books):
    await _ready(db_session, books)
    books.errors["create_shipment"] = ZohoRequestRejected("refused")
    with pytest.raises(ZohoRequestRejected):
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert _names(books) == ["get_package", "create_shipment", "get_salesorder"]  # one look in case it went through


@pytest.mark.asyncio
async def test_rate_limited_shipment_opens_the_back_off_window(db_session, books):
    await _ready(db_session, books)
    books.errors["create_shipment"] = _rate_limited()
    with pytest.raises(ZohoRateLimited):
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    _assert_window_open()


@pytest.mark.asyncio
async def test_busy_zoho_hands_nothing_over(db_session, books):
    await _ready(db_session, books)
    doc = await _doc(db_session, "so1")
    doc.pending = True  # would need an entry re-read: busy must stop it first
    await db_session.commit()
    books.meter = sync.OPERATOR_CALL_CEILING
    with pytest.raises(sync.ZohoBusy):
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    with pytest.raises(sync.ZohoBusy):
        await actions.invoice_shipped(db_session, "so1", apply_credit=False)
    assert books.log == []


@pytest.mark.asyncio
async def test_invoice_shipped_runs_the_invoice_part_alone(db_session, books):
    await _ready(db_session, books, status="shipped")  # shipped in Books by hand
    outcome = await actions.invoice_shipped(db_session, "so1", apply_credit=False)
    assert _names(books) == [
        "get_salesorder",
        "invoice_prefill",
        "create_invoice",
        "mark_invoice_sent",
        "get_salesorder",
    ]
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["invoice.created"] and events[0].detail["scope"] == "shipped"
    assert outcome == {
        "package_number": "",
        "shipment": "skipped",
        "delivered": "skipped",
        "invoice": "created",
        "invoice_number": "INV-1",
        "manual_reason": None,
        "credit_applied": 0.0,
        "failed_step": None,
        "error": None,
    }


@pytest.mark.asyncio
async def test_invoice_credit_is_capped_by_credit_cap(db_session, books, monkeypatch):
    await _ready(db_session, books, advance=600)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 600}]
    _settling_credits(books, monkeypatch)
    outcome = await actions.invoice_shipped(db_session, "so1", apply_credit=True, scope="whole", credit_cap=400)
    assert outcome["invoice"] == "created"
    assert outcome["credit_applied"] == 400
    assert outcome["failed_step"] is None


async def _capped_invoice(db, books, monkeypatch, *, advance, cap, unused=None):
    """invoice_shipped(whole, apply_credit) with a credit_cap; returns the outcome and how often the order was re-read."""
    await _ready(db, books, advance=advance)
    books.unused = [
        {"payment_id": "p1", "date": "2026-09-01", "unused_amount": unused if unused is not None else advance}
    ]
    _settling_credits(books, monkeypatch)
    refreshed = []
    refresh = sync.refresh_order

    async def counting(db_, salesorder_id):
        refreshed.append(salesorder_id)
        return await refresh(db_, salesorder_id)

    monkeypatch.setattr(sync, "refresh_order", counting)
    outcome = await actions.invoice_shipped(db, "so1", apply_credit=True, scope="whole", credit_cap=cap)
    return outcome, refreshed


@pytest.mark.asyncio
async def test_invoice_credit_cap_zero_applies_nothing_and_is_not_flagged(db_session, books, monkeypatch):
    # cap 0 is falsy: the credit_unconfirmed check is skipped, yet the pre-read refresh (cap is not None) still runs.
    outcome, refreshed = await _capped_invoice(db_session, books, monkeypatch, advance=600, cap=0)
    assert (outcome["invoice"], outcome["credit_applied"]) == ("created", 0)
    assert (outcome["failed_step"], outcome["error"]) == (None, None)
    assert "apply_invoice_credits" not in _names(books)
    assert len(refreshed) >= 2  # before the invoice, and after it


@pytest.mark.asyncio
async def test_invoice_credit_cap_above_the_advance_is_flagged_unconfirmed(db_session, books, monkeypatch):
    outcome, _ = await _capped_invoice(db_session, books, monkeypatch, advance=300, cap=600)
    assert outcome["credit_applied"] == 300
    assert (outcome["failed_step"], outcome["error"]) == ("credit", "credit_unconfirmed")


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [1500, 5000])  # the invoice's balance is 1500: its total, then far above it
async def test_invoice_credit_cap_at_or_above_the_total_applies_the_balance(db_session, books, monkeypatch, cap):
    outcome, _ = await _capped_invoice(db_session, books, monkeypatch, advance=2000, cap=cap, unused=2000)
    assert outcome["credit_applied"] == 1500
    assert outcome["failed_step"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("advance", "cap", "applied", "flagged"),
    [
        (12.34, 12.345, 12.34, False),  # 0.005 short of the cap: inside the 0.01 tolerance
        (12.33, 12.345, 12.33, True),  # 0.015 short: below 12.345 - 0.01, flagged
    ],
)
async def test_invoice_credit_cap_fractional_tolerance(db_session, books, monkeypatch, advance, cap, applied, flagged):
    outcome, _ = await _capped_invoice(db_session, books, monkeypatch, advance=advance, cap=cap)
    assert outcome["credit_applied"] == applied
    assert (outcome["failed_step"] == "credit") is flagged


@pytest.mark.asyncio
async def test_invoice_without_cap_is_unchanged(db_session, books, monkeypatch):
    await _ready(db_session, books, advance=600)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 600}]
    _settling_credits(books, monkeypatch)
    outcome = await actions.invoice_shipped(db_session, "so1", apply_credit=True, scope="whole")
    assert outcome["credit_applied"] == 600


@pytest.mark.asyncio
async def test_capped_invoice_rereads_the_order_before_reading_its_credit(db_session, books, monkeypatch):
    await _ready(db_session, books)  # the stored row shows nothing on account
    books.orders["so1"]["total"] = 1500.0
    books.orders["so1"]["contact"] = {"unused_customer_credits": 600}  # a payment taken seconds ago
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 600}]
    _settling_credits(books, monkeypatch)
    outcome = await actions.invoice_shipped(db_session, "so1", apply_credit=True, scope="whole", credit_cap=600)
    assert outcome["credit_applied"] == 600


@pytest.mark.asyncio
async def test_capped_invoice_flags_credit_when_the_reread_fails(db_session, books, monkeypatch):
    await _ready(db_session, books)
    books.orders["so1"]["total"] = 1500.0
    books.orders["so1"]["contact"] = {"unused_customer_credits": 600}
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 600}]

    async def boom(db, salesorder_id):
        raise ZohoUpstreamError("boom")

    monkeypatch.setattr(sync, "refresh_order", boom)
    outcome = await actions.invoice_shipped(db_session, "so1", apply_credit=True, scope="whole", credit_cap=600)
    assert (outcome["invoice"], outcome["credit_applied"]) == ("created", 0)
    assert (outcome["failed_step"], outcome["error"]) == ("credit", "credit_unconfirmed")


@pytest.mark.asyncio
async def test_capped_invoice_flags_credit_when_nothing_is_on_account(db_session, books):
    await _ready(db_session, books)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 600}]
    outcome = await actions.invoice_shipped(db_session, "so1", apply_credit=True, scope="whole", credit_cap=600)
    assert (outcome["invoice"], outcome["credit_applied"]) == ("created", 0)
    assert (outcome["failed_step"], outcome["error"]) == ("credit", "credit_unconfirmed")


@pytest.mark.asyncio
async def test_invoice_shipped_works_for_a_finished_order_with_no_board_row(db_session, books):
    await _ready(db_session, books, qty=2, box=2, status="delivered", service=True)
    assert (await sync.read_board(db_session))["rows"] == []
    outcome = await actions.invoice_shipped(db_session, "so1", apply_credit=True)
    (payload,) = _calls(books, "create_invoice")[0]
    assert {(line["salesorder_item_id"], line["quantity"]) for line in payload["line_items"]} == {("l1", 2), ("l1s", 1)}
    assert (outcome["invoice"], outcome["credit_applied"]) == ("created", 0)
    assert (outcome["failed_step"], outcome["error"]) == ("credit", "credit_off_board")
    with pytest.raises(actions.OrderNotOnBoard):
        await actions.invoice_shipped(db_session, "so9", apply_credit=False)


@pytest.mark.asyncio
async def test_hand_over_of_another_orders_package_is_refused(db_session, books):
    await _ready(db_session, books)
    books.packages["pk2"] = {**books.packages["pk1"], "package_id": "pk2", "salesorder_id": "so2"}
    for package in ("pk2", "nope"):
        with pytest.raises(actions.OrderActionRefused) as e:
            await actions.hand_over(db_session, "so1", package, mode="pickup", apply_credit=False)
        assert e.value.args[0] == "unknown_package"
    assert _names(books) == ["get_package", "get_package"]


@pytest.mark.asyncio
async def test_hand_over_of_an_order_off_the_board_is_refused(db_session, books):
    with pytest.raises(actions.OrderNotOnBoard):
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)


@pytest.mark.asyncio
async def test_preview_totals_the_kept_units_for_a_tax_inclusive_order(db_session, books):
    await _ready(db_session, books, qty=3, box=2, advance=600)
    preview = await actions.handover_preview(db_session, "so1", "pk1")
    assert preview == {
        "units": 2.0,
        "available": True,
        "to_invoice": True,
        "invoice_total": 1000.0,
        "manual": False,
        "manual_reason": None,
        "credit": 600.0,
        "covered_by": [],
        "invoice_stale": False,
    }
    assert _names(books) == ["get_package", "invoice_prefill"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "discount"), [({"is_inclusive_tax": False}, 0), ({}, "10%"), ({"shipping_charge": 200}, 0)]
)
async def test_preview_has_no_total_when_tax_is_exclusive_or_a_line_is_discounted(db_session, books, extra, discount):
    await _ready(db_session, books, qty=2, box=2, advance=600)
    books.prefill_extra, books.line_discount = extra, discount
    preview = await actions.handover_preview(db_session, "so1", "pk1")
    assert (preview["to_invoice"], preview["invoice_total"], preview["credit"]) == (True, None, 0)


@pytest.mark.asyncio
async def test_preview_says_manual_for_a_partial_invoice_with_order_money(db_session, books):
    await _ready(db_session, books, qty=3, box=2)
    books.prefill_extra = {"adjustment": -50}
    preview = await actions.handover_preview(db_session, "so1", "pk1")
    assert (preview["to_invoice"], preview["manual"], preview["invoice_total"]) == (True, True, None)
    assert preview["manual_reason"] == "order_money"


@pytest.mark.asyncio
async def test_preview_names_the_invoices_when_everything_is_invoiced(db_session, books):
    doc = handover_order(books, invoiced=3)
    doc["invoices"] = [
        {"invoice_id": "i1", "invoice_number": "INV-7", "status": "paid"},
        {"invoice_id": "i2", "invoice_number": "INV-6", "status": "void"},
    ]
    await sync.run_pass(db_session)
    await sync.run_pass(db_session)
    books.log.clear()
    preview = await actions.handover_preview(db_session, "so1", "pk1")
    assert (preview["to_invoice"], preview["covered_by"], preview["invoice_total"]) == (False, ["INV-7"], None)
    assert "invoice_prefill" not in _names(books)


@pytest.mark.asyncio
async def test_preview_survives_a_books_failure(db_session, books):
    await _ready(db_session, books)
    books.errors["get_package"] = ZohoUpstreamError("down")
    assert await actions.handover_preview(db_session, "so1", "pk1") == {
        "units": 2.0,
        "available": False,
        "to_invoice": False,
        "invoice_total": None,
        "manual": False,
        "manual_reason": None,
        "credit": 0.0,
        "covered_by": [],
        "invoice_stale": False,
    }


@pytest.mark.asyncio
async def test_preview_of_a_package_not_on_the_order_is_refused(db_session, books):
    await _ready(db_session, books)
    with pytest.raises(actions.OrderActionRefused) as e:
        await actions.handover_preview(db_session, "so1", "nope")
    assert e.value.args[0] == "unknown_package"


@pytest.mark.asyncio
async def test_concurrent_hand_over_is_refused(db_session, books):
    await _ready(db_session, books)
    books.ship_gate = asyncio.Event()
    first = asyncio.create_task(actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False))
    await books.ship_entered.wait()
    with pytest.raises(actions.OrderBusy):
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    with pytest.raises(actions.OrderBusy):
        await actions.invoice_shipped(db_session, "so1", apply_credit=False)
    books.ship_gate.set()
    assert (await first)["shipment"] == "done"
    assert len(_calls(books, "create_shipment")) == 1


PREFILL = {
    "customer_id": "c1",
    "is_inclusive_tax": False,
    "discount": "",
    "notes": "Merci",
    "template_id": "tpl",
    "line_items": [
        {"salesorder_item_id": "a", "item_id": "A", "rate": 10, "quantity": 2, "tax_id": "", "item_total": 20},
        {"salesorder_item_id": "b", "item_id": "B", "rate": 5, "quantity": 0},
        {"salesorder_item_id": "c", "item_id": "C", "rate": 7, "quantity": 1},
    ],
}


def test_invoice_payload_never_exceeds_the_prefill_nor_sends_an_empty_line():
    payload, reason = actions.invoice_payload(PREFILL, {"a": 5, "b": 3, "zz": 1}, "2026-11-06")
    assert reason is None
    assert payload == {
        "customer_id": "c1",
        "is_inclusive_tax": False,
        "notes": "Merci",
        "date": "2026-11-06",
        "line_items": [{"salesorder_item_id": "a", "item_id": "A", "rate": 10, "quantity": 2}],
    }


def test_invoice_payload_leaves_split_order_money_to_books_and_sends_no_empty_invoice():
    charged = {**PREFILL, "shipping_charge": "12.50"}
    assert actions.invoice_payload(charged, {"a": 1, "c": 1}, "2026-11-06") == (None, "order_money")  # a reduced
    whole, reason = actions.invoice_payload(charged, {"a": 2, "c": 1}, "2026-11-06")
    assert reason is None and whole is not None and whole["shipping_charge"] == "12.50"
    assert actions.invoice_payload({**PREFILL, "discount": "10%"}, {"a": 2}, "2026-11-06") == (None, "order_money")
    assert actions.invoice_payload({**PREFILL, "adjustment": 0}, {"a": 2}, "2026-11-06")[0] is not None
    assert actions.invoice_payload(PREFILL, {"zz": 1}, "2026-11-06") == (None, None)


@pytest.mark.parametrize(
    ("discount", "keep_a", "reason"),
    [
        (3, 1, "line_discount"),
        ("3.00", 1, "line_discount"),
        ("abc", 1, "line_discount"),  # unparseable counts as set, and it is not a percentage
        ("10%", 1, None),
        ("10.00%", 1, None),
        (3, 2, None),
        ("abc", 2, None),
    ],
)
def test_a_fixed_line_discount_is_never_split(discount, keep_a, reason):
    lines = [{**PREFILL["line_items"][0], "discount": discount}]
    payload, why = actions.invoice_payload({**PREFILL, "line_items": lines}, {"a": keep_a}, "2026-11-06")
    assert why == reason
    assert (payload is None) == (reason is not None)
    if payload is not None:
        assert payload["line_items"][0]["discount"] == discount


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing",
    ["create_shipment", "mark_shipment_delivered", "create_invoice", "mark_invoice_sent", "apply_invoice_credits"],
)
@pytest.mark.parametrize("qty", [3, 2])
@pytest.mark.parametrize("draft_counts", [True, False])
async def test_a_timeout_after_books_acted_is_never_repeated(db_session, books, failing, qty, draft_counts):
    books.draft_counts = draft_counts
    await _ready(db_session, books, qty=qty, box=2, advance=600)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 900}]
    books.late_errors[failing] = ZohoUpstreamError("timeout")
    for _ in range(3):
        try:
            await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
        except ZohoUpstreamError:
            assert failing == "create_shipment" and books.effects["create_shipment"] == 1
    assert books.effects["create_shipment"] == books.effects["mark_shipment_delivered"] == 1
    assert books.effects["create_invoice"] == 1
    assert books.effects["mark_invoice_sent"] <= 1
    assert books.effects["apply_invoice_credits"] <= 1
    assert books.packages["pk1"]["status"] == "delivered"


@pytest.mark.asyncio
async def test_a_credit_left_undone_off_the_board_is_reported(db_session, books):
    await _ready(db_session, books, qty=2, box=2, advance=600)
    books.errors["create_invoice"] = ZohoRequestRejected("Books says no")
    await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert (await sync.read_board(db_session))["rows"] == []
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert (outcome["invoice"], outcome["failed_step"], outcome["error"]) == ("created", "credit", "credit_off_board")
    assert "apply_invoice_credits" not in _names(books)


@pytest.mark.asyncio
async def test_the_shipment_id_falls_back_to_the_stored_order(db_session, books):
    await _ready(db_session, books, status="shipped")
    books.hide_shipment_id = True
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert _calls(books, "mark_shipment_delivered") == [("sh0",)]
    assert (outcome["delivered"], outcome["failed_step"]) == ("done", None)


@pytest.mark.asyncio
async def test_a_broken_database_cannot_raise_out_of_the_closing_refresh(db_session, books, monkeypatch):
    await _ready(db_session, books)

    async def boom(*args, **kwargs):
        raise OperationalError("x", {}, Exception("disk I/O error"))

    monkeypatch.setattr(sync, "refresh_order", boom)
    monkeypatch.setattr(db_session, "rollback", boom)
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert (outcome["shipment"], outcome["invoice"]) == ("done", "created")


def _goods_and_service(doc):
    """Add an untracked GOODS line (no stock item: the board calls it "service") and a real service line."""
    for line_id, kind in (("l1g", "goods"), ("l1s", "service")):
        doc["line_items"].append(
            {
                "line_item_id": line_id,
                "item_id": "",
                "product_type": kind,
                "name": kind,
                "quantity": 1,
                "quantity_shipped": 0,
                "quantity_packed": 0,
                "quantity_cancelled": 0,
                "quantity_invoiced": 0,
            }
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("on_board", [True, False])
async def test_only_a_real_service_line_rides_before_it_ships(db_session, books, on_board):
    if on_board:
        doc = handover_order(books, qty=3, box=2)
    else:  # the stocked line has shipped in full: no board row is left
        doc = handover_order(books, qty=2, box=2, status="delivered")
    _goods_and_service(doc)
    await sync.run_pass(db_session)
    await sync.run_pass(db_session)
    row = await sync.find_board_row(db_session, "so1")
    if on_board:
        assert row is not None and {line["id"]: line["state"] for line in row["lines"]}["l1g"] == "service"
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    else:
        assert row is None
        await actions.invoice_shipped(db_session, "so1", apply_credit=False)
    (payload,) = _calls(books, "create_invoice")[0]
    assert {(line["salesorder_item_id"], line["quantity"]) for line in payload["line_items"]} == {("l1", 2), ("l1s", 1)}


@pytest.mark.asyncio
async def test_a_refused_prefill_with_units_owed_is_a_failure_not_nothing(db_session, books):
    await _ready(db_session, books)
    books.prefill_refused = True
    preview = await actions.handover_preview(db_session, "so1", "pk1")
    assert (preview["available"], preview["covered_by"]) == (False, [])
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert (outcome["invoice"], outcome["failed_step"], outcome["error"]) == ("failed", "invoice", "prefill_refused")
    assert "create_invoice" not in _names(books)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["", None, "in_transit"])
async def test_an_unexpected_package_status_stops_before_any_write(db_session, books, status):
    await _ready(db_session, books)
    books.packages["pk1"]["status"] = status
    assert (await actions.handover_preview(db_session, "so1", "pk1"))["available"] is False
    with pytest.raises(ZohoUpstreamError, match="unexpected package status"):
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert books.effects == Counter()


@pytest.mark.asyncio
async def test_an_invoice_answer_without_an_id_is_reported_not_raised(db_session, books):
    await _ready(db_session, books)
    books.invoice_reply = {}
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert (outcome["invoice"], outcome["invoice_number"], outcome["failed_step"]) == ("draft", None, "sent")
    assert outcome["error"] == "Books returned no invoice id"


@pytest.mark.asyncio
async def test_a_malformed_prefill_leaves_the_preview_unavailable(db_session, books, monkeypatch):
    await _ready(db_session, books)

    async def odd(db, salesorder_id):
        return {"line_items": ["not a line"]}

    monkeypatch.setattr(zoho_service, "invoice_prefill", odd)
    assert (await actions.handover_preview(db_session, "so1", "pk1"))["available"] is False


@pytest.mark.asyncio
async def test_a_parcel_answer_without_a_number_still_succeeds(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1, qty=2))

    async def bare(db, salesorder_id, *, date, line_items):
        return {}

    pl = await _pick(db_session, "so1", {"l1": 1})
    monkeypatch.setattr(zoho_service, "create_package", bare)
    assert await actions.create_parcel(db_session, "so1", pl, {"l1": 1}) == ""


@pytest.mark.asyncio
async def test_a_rate_limited_entry_reread_is_busy_and_opens_the_window(db_session, books):
    await _ready(db_session, books)
    doc = await _doc(db_session, "so1")
    doc.pending = True
    await db_session.commit()
    books.errors["get_salesorder"] = _rate_limited()
    with pytest.raises(sync.ZohoBusy):
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    _assert_window_open()
    assert "get_package" not in _names(books)


# --- Cancel ------------------------------------------------------------------------------------------------------


@pytest.fixture
def voids(zoho, monkeypatch):  # noqa: F811
    """void_salesorder on the fake: Books marks the order void, or refuses with `zoho.void_error`."""
    zoho.voided = []
    zoho.void_error = None

    async def void_salesorder(db, salesorder_id):
        if zoho.void_error:
            raise zoho.void_error
        zoho.voided.append(salesorder_id)
        zoho.orders[salesorder_id]["status"] = "void"

    monkeypatch.setattr(zoho_service, "void_salesorder", void_salesorder)
    return zoho


@pytest.mark.asyncio
async def test_cancel_voids_in_books_and_takes_the_order_off_the_board(db_session, voids):
    await _board(db_session, voids, order(1), order(2))
    await actions.cancel_order(db_session, "so1")
    assert voids.voided == ["so1"]
    assert [e.kind for e in await events_of(db_session, "so1")] == ["order.cancelled"]
    assert [r["id"] for r in (await sync.read_board(db_session))["rows"]] == ["so2"]
    await sync.run_pass(db_session)
    assert [r["id"] for r in (await sync.read_board(db_session))["rows"]] == ["so2"]


@pytest.mark.asyncio
async def test_email_invoice_records_the_recipient(db_session, zoho, monkeypatch):
    await _board(db_session, zoho, order(1))

    async def email(db, invoice_id, *, to_mail_ids):
        return None

    monkeypatch.setattr(zoho_service, "email_invoice", email)
    await actions.email_invoice(db_session, "so1", "SO-1", "inv1", "a@b.c", by="paul", invoice_number="INV-7")
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["invoice.emailed"] and events[0].detail == {"invoice": "INV-7", "to": "a@b.c"}


@pytest.mark.asyncio
async def test_cancel_of_an_unknown_or_busy_order_writes_nothing(db_session, voids):
    await _board(db_session, voids, order(1))
    with pytest.raises(actions.OrderNotOnBoard):
        await actions.cancel_order(db_session, "nope")
    voids.meter = sync.OPERATOR_CALL_CEILING
    with pytest.raises(sync.ZohoBusy):
        await actions.cancel_order(db_session, "so1")
    assert voids.voided == []


@pytest.mark.asyncio
async def test_a_refused_void_reraises_and_keeps_the_order_on_the_board(db_session, voids):
    await _board(db_session, voids, order(1))
    voids.void_error = ZohoUpstreamError("has shipments")
    with pytest.raises(ZohoUpstreamError):
        await actions.cancel_order(db_session, "so1")
    assert [r["id"] for r in (await sync.read_board(db_session))["rows"]] == ["so1"]


@pytest.mark.asyncio
async def test_cancel_deletes_an_unshipped_parcel_and_its_picklist_before_the_void(db_session, parcels, voids):
    await _board(db_session, parcels, _packed(parcels))
    await actions.cancel_order(db_session, "so1")
    assert parcels.steps == [("delete_package", "p1"), ("delete_picklist", "pl1")]
    assert voids.voided == ["so1"]


@pytest.mark.asyncio
async def test_cancel_leaves_a_shipped_parcel_and_lets_books_refuse(db_session, parcels, voids):
    doc = _packed(parcels)
    doc["packages"][0]["status"] = "shipped"
    await _board(db_session, parcels, doc)
    voids.void_error = ZohoUpstreamError("has shipments")
    with pytest.raises(ZohoUpstreamError):
        await actions.cancel_order(db_session, "so1")
    assert parcels.steps == []


@pytest.mark.asyncio
@pytest.mark.parametrize("invoiced", ["invoice", "line"])
async def test_cancel_of_an_invoiced_order_is_refused_before_anything_is_deleted(db_session, parcels, voids, invoiced):
    doc = _packed(parcels)
    if invoiced == "invoice":
        doc["invoices"] = [{"invoice_id": "i1", "invoice_number": "INV-1", "status": "sent"}]
    else:
        doc["line_items"][0]["quantity_invoiced"] = 1
    await _board(db_session, parcels, doc)
    with pytest.raises(actions.OrderActionRefused, match="order_invoiced"):
        await actions.cancel_order(db_session, "so1")
    assert parcels.steps == [] and voids.voided == []
    assert await events_of(db_session, "so1") == []


def _open_link():
    from datetime import datetime

    from backend.app.models.aito_payment_link import AitoPaymentLink

    return AitoPaymentLink(
        project_id=0,
        salesorder_id="so1",
        idempotency_key="order:so1:1",
        heimdall_id="h-1",
        reference="SO-1",
        document_kind="salesorder",
        document_number="SO-1",
        amount=25000,
        expires_on="2026-12-11",
        url="https://pay.example/1",
        status="pending",
        created_at=datetime(2026, 11, 1, 8, 0, 0),
    )


@pytest.mark.asyncio
async def test_cancel_is_refused_for_an_order_holding_a_paid_deposit(db_session, voids, monkeypatch):
    await _board(db_session, voids, order(1))

    async def paid_row(db, salesorder_id):
        return {"id": salesorder_id, "payment": {"retainer": 5000.0, "invoice_paid": 0.0}}

    monkeypatch.setattr(sync, "find_board_row", paid_row)
    with pytest.raises(actions.OrderActionRefused, match="order_paid"):
        await actions.cancel_order(db_session, "so1")
    assert voids.voided == []


@pytest.mark.asyncio
async def test_cancel_is_refused_while_a_payment_link_is_open(db_session, parcels, voids):
    await _board(db_session, parcels, _packed(parcels))
    db_session.add(_open_link())
    await db_session.commit()
    with pytest.raises(actions.OrderActionRefused, match="payment_open"):
        await actions.cancel_order(db_session, "so1")
    assert parcels.steps == [] and voids.voided == []


@pytest.mark.asyncio
async def test_cancel_reads_books_first_and_refuses_an_invoice_made_there(db_session, parcels, voids):
    doc = _packed(parcels)
    await _board(db_session, parcels, doc)
    # Invoiced in Books since the last pass: the stored copy does not show it.
    parcels.orders["so1"] = {**doc, "invoices": [{"invoice_id": "i1", "invoice_number": "INV-1", "status": "sent"}]}
    with pytest.raises(actions.OrderActionRefused, match="order_invoiced"):
        await actions.cancel_order(db_session, "so1")
    assert parcels.steps == [] and voids.voided == []


@pytest.mark.asyncio
async def test_cancel_with_only_a_void_invoice_goes_ahead(db_session, parcels, voids):
    doc = _packed(parcels)
    doc["invoices"] = [{"invoice_id": "i1", "invoice_number": "INV-1", "status": "void"}]
    await _board(db_session, parcels, doc)
    await actions.cancel_order(db_session, "so1")
    assert voids.voided == ["so1"]


@pytest.mark.asyncio
async def test_a_cancel_that_fails_after_deleting_records_what_it_removed(db_session, parcels, voids):
    await _board(db_session, parcels, _packed(parcels))
    voids.void_error = ZohoUpstreamError("refused")
    with pytest.raises(ZohoUpstreamError):
        await actions.cancel_order(db_session, "so1", by="paul")
    assert parcels.steps == [("delete_package", "p1"), ("delete_picklist", "pl1")]
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["order.cancel_failed"]
    assert events[0].detail["picklists"] == ["PL-00001"] and len(events[0].detail["packages"]) == 1


@pytest.mark.asyncio
async def test_cancel_keeps_a_picklist_that_also_holds_another_order_and_still_voids(db_session, parcels, voids):
    doc = _packed(parcels)
    parcels.picklists["pl1"]["line_items"].append({**parcels.picklists["pl1"]["line_items"][0], "salesorder_id": "so2"})
    await _board(db_session, parcels, doc)
    await actions.cancel_order(db_session, "so1")
    assert parcels.steps == [("delete_package", "p1")]
    assert "pl1" in parcels.picklists
    assert voids.voided == ["so1"]


@pytest.mark.asyncio
async def test_a_cancel_failing_on_a_later_parcel_refreshes_logs_and_never_voids(
    db_session, parcels, voids, monkeypatch
):
    await _board(db_session, parcels, _packed(parcels, parcels_=(("p1", 1), ("p2", 1))))
    real = zoho_service.delete_package

    async def flaky(db, package_id):
        if package_id == "p2":
            raise ZohoUpstreamError("boom")
        await real(db, package_id)

    monkeypatch.setattr(zoho_service, "delete_package", flaky)
    with pytest.raises(ZohoUpstreamError, match="boom"):
        await actions.cancel_order(db_session, "so1", by="paul")
    assert parcels.steps == [("delete_package", "p1")]
    assert voids.voided == []
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["order.cancel_failed"]
    assert events[0].detail["packages"] == ["PKG-00001"] and events[0].detail["picklists"] == []
    assert [p["package_id"] for p in (await _doc(db_session, "so1")).detail["packages"]] == ["p2"]


@pytest.mark.asyncio
async def test_a_cancel_failing_at_the_picklist_delete_refreshes_logs_and_never_voids(db_session, parcels, voids):
    await _board(db_session, parcels, _packed(parcels))
    parcels.fail_step = "delete_picklist"
    with pytest.raises(ZohoUpstreamError):
        await actions.cancel_order(db_session, "so1")
    assert voids.voided == []
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["order.cancel_failed"]
    assert events[0].detail["packages"] == ["PKG-00001"] and events[0].detail["picklists"] == []
    assert (await _doc(db_session, "so1")).detail["packages"] == []


@pytest.mark.asyncio
async def test_cancel_with_a_shipped_and_an_unshipped_parcel_deletes_nothing(db_session, parcels, voids):
    doc = _packed(parcels, parcels_=(("p1", 1), ("p2", 1)))
    doc["packages"][0]["status"] = "shipped"
    await _board(db_session, parcels, doc)
    voids.void_error = ZohoUpstreamError("has shipments")
    with pytest.raises(ZohoUpstreamError):
        await actions.cancel_order(db_session, "so1")
    assert parcels.steps == [] and voids.voided == []
    assert await events_of(db_session, "so1") == []


@pytest.mark.asyncio
async def test_a_cancel_that_fails_before_deleting_records_nothing(db_session, voids):
    await _board(db_session, voids, order(1))
    voids.void_error = ZohoUpstreamError("refused")
    with pytest.raises(ZohoUpstreamError):
        await actions.cancel_order(db_session, "so1")
    assert await events_of(db_session, "so1") == []


# --- Edit the order's lines --------------------------------------------------------------------------------------

VERSION = "2026-11-01T08:00:00-1000"


@pytest.fixture
def lines_edit(parcels, monkeypatch):
    """Books' order update and item lookups on the fake. so1: l1 (item A, qty 2, rate 1000), l2 (item C, qty 1)
    and a service line s1."""
    parcels.items_by_id = {
        "B": {"item_id": "B", "name": "Bee", "sku": "B1", "rate": 2900, "product_type": "goods"},
        "SVC": {"item_id": "SVC", "name": "Labour", "rate": 100, "product_type": "service"},
    }
    parcels.item_search = []

    stock_read = zoho_service.list_items_by_ids  # the sync fake's stock read, for the ids it knows

    async def list_items_by_ids(db, ids):
        return [parcels.items_by_id[i] for i in ids if i in parcels.items_by_id] + await stock_read(
            db, [i for i in ids if i not in parcels.items_by_id]
        )

    async def list_items(db, search_text):
        return parcels.item_search

    async def update_salesorder(db, salesorder_id, body):
        if parcels.create_error:
            raise parcels.create_error
        parcels.writes.append("update_salesorder")
        parcels.bodies["lines"] = body
        doc = parcels.orders[salesorder_id]
        old = {line["line_item_id"]: line for line in doc["line_items"]}
        doc["line_items"] = [
            {
                **old.get(line.get("line_item_id"), {}),
                **line,
                "line_item_id": line.get("line_item_id") or f"new-{line['item_id']}",
            }
            for line in body["line_items"]
        ]
        doc["last_modified_time"] = "2026-11-07T09:00:00-1000"
        return {}

    for call in (list_items_by_ids, list_items, update_salesorder):
        monkeypatch.setattr(zoho_service, call.__name__, call)
    return parcels


def _edit_order(**line_kw):
    doc = order(1, qty=2)
    doc["line_items"][0].update(rate=1000, product_type="goods", **line_kw)
    doc["line_items"].append(
        {
            **doc["line_items"][0],
            "line_item_id": "l2",
            "item_id": "C",
            "quantity": 1,
            "quantity_packed": 0,
            "quantity_invoiced": 0,
            "quantity_shipped": 0,
        }
    )
    doc["line_items"].append(
        {"line_item_id": "s1", "name": "Labour", "quantity": 1, "rate": 500, "product_type": "service"}
    )
    return doc


@pytest.mark.asyncio
async def test_edit_sends_the_whole_order_and_the_row_shows_it(db_session, lines_edit):
    await _board(db_session, lines_edit, _edit_order())
    row = await actions.edit_lines(
        db_session,
        "so1",
        VERSION,
        [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}, {"item_id": "B", "quantity": 1}],
    )
    body = lines_edit.bodies["lines"]["line_items"]
    assert [line.get("line_item_id") for line in body] == ["l1", "l2", "s1", None]  # service kept, new line last
    assert body[0]["quantity"] == 3 and body[3] == {"item_id": "B", "quantity": 1, "rate": 2900.0}
    assert {line["id"]: line["quantity"] for line in row["lines"]}["l1"] == 3 and row["version"] != VERSION


@pytest.mark.asyncio
async def test_omitted_line_is_removed(db_session, lines_edit):
    await _board(db_session, lines_edit, _edit_order())
    row = await actions.edit_lines(db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 2}])
    assert "l2" not in [line.get("line_item_id") for line in lines_edit.bodies["lines"]["line_items"]]
    assert "l2" not in [line["id"] for line in row["lines"]]
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["order.edited"]
    assert {c["field"] for c in events[0].changes} >= {c["field"] for c in events[0].changes if c["to"] == 0}
    assert any(c["to"] == 0 for c in events[0].changes) and "total_from" in events[0].detail


@pytest.mark.asyncio
async def test_edit_sets_a_price_and_a_discount_and_mirrors_the_lines_on_the_quote(db_session, lines_edit, monkeypatch):
    doc = _edit_order()
    doc["estimate_id"] = "est1"
    await _board(db_session, lines_edit, doc)
    quote_lines = [
        {"line_item_id": f"q-{raw['line_item_id']}", "item_id": raw["item_id"], "rate": raw["rate"], "quantity": 9}
        for raw in doc["line_items"]
        if raw.get("item_id")
    ]
    estimate = {"is_inclusive_tax": True, "discount_type": "item_level", "line_items": quote_lines}
    sent = {}

    async def get_estimate(db, estimate_id):
        return estimate

    async def update_estimate_lines(db, estimate_id, lines, **kw):
        sent[estimate_id] = lines

    monkeypatch.setattr(zoho_service, "get_estimate", get_estimate)
    monkeypatch.setattr(zoho_service, "update_estimate_lines", update_estimate_lines)

    row = await actions.edit_lines(
        db_session,
        "so1",
        VERSION,
        [{"line_id": "l1", "quantity": 3, "rate": 1500.0, "discount": "10%"}, {"line_id": "l2", "quantity": 1}],
    )

    assert row["_quote"] == "updated"
    body = lines_edit.bodies["lines"]
    first = next(line for line in body["line_items"] if line.get("line_item_id") == "l1")
    assert (first["rate"], first["discount"], first["quantity"]) == (1500.0, "10%", 3)
    assert body["discount_type"] == "item_level"
    # The quote line of the same item follows; its own line id is kept.
    mirrored = next(line for line in sent["est1"] if line["line_item_id"] == "q-l1")
    assert (mirrored["rate"], mirrored["discount"], mirrored["quantity"]) == (1500.0, "10%", 3)
    detail = (await events_of(db_session, "so1"))[0].detail
    assert (
        detail["prices"][0]["to"] == 1500.0 and detail["discounts"][0]["to"] == "10%" and detail["quote"] == "updated"
    )


@pytest.mark.asyncio
async def test_edit_goes_through_while_a_payment_link_is_open(db_session, lines_edit):
    """The route gives the link the new amount afterwards (link_after_edit): the action no longer refuses."""
    await _board(db_session, lines_edit, _edit_order())
    db_session.add(_open_link())
    await db_session.commit()
    await actions.edit_lines(db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}])
    assert "lines" in lines_edit.bodies


@pytest.mark.asyncio
async def test_saving_the_same_lines_again_retries_a_failed_copy_onto_the_quote(db_session, lines_edit, monkeypatch):
    doc = _edit_order()
    doc["estimate_id"] = "est1"
    await _board(db_session, lines_edit, doc)
    quote_lines = [
        {"line_item_id": f"q-{raw['line_item_id']}", "item_id": raw["item_id"], "rate": raw["rate"], "quantity": 9}
        for raw in doc["line_items"]
        if raw.get("item_id")
    ]
    sent = {}
    fail = [True]

    async def get_estimate(db, estimate_id):
        return {"is_inclusive_tax": True, "discount_type": "item_level", "line_items": quote_lines}

    async def update_estimate_lines(db, estimate_id, lines, **kw):
        if fail[0]:
            raise ZohoUpstreamError("down")
        sent[estimate_id] = lines

    monkeypatch.setattr(zoho_service, "get_estimate", get_estimate)
    monkeypatch.setattr(zoho_service, "update_estimate_lines", update_estimate_lines)
    lines = [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    assert (await actions.edit_lines(db_session, "so1", VERSION, lines))["_quote"] == "failed"

    fail[0] = False
    version = (await sync.find_stored(db_session, "so1")).detail["last_modified_time"]
    assert (await actions.edit_lines(db_session, "so1", version, lines))["_quote"] == "updated"
    assert next(line for line in sent["est1"] if line["line_item_id"] == "q-l1")["quantity"] == 3


@pytest.mark.asyncio
async def test_a_quote_being_written_is_not_mirrored_and_the_copy_reads_failed(db_session, lines_edit, monkeypatch):
    doc = _edit_order()
    doc["estimate_id"] = "est1"
    await _board(db_session, lines_edit, doc)

    quote_calls = []

    async def quote_call(*args, **kw):
        quote_calls.append(args)
        return {}

    monkeypatch.setattr(zoho_service, "get_estimate", quote_call)
    monkeypatch.setattr(zoho_service, "update_estimate_lines", quote_call)
    with line_edit.writing("est1"):  # an edit or an accept of the quote is under way
        row = await actions.edit_lines(
            db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
        )
    assert row["_quote"] == "failed" and quote_calls == []  # the busy quote is neither read nor written
    assert "lines" in lines_edit.bodies  # the order itself is saved


@pytest.mark.asyncio
async def test_a_price_change_alone_is_a_change_and_an_invoiced_line_refuses_it(db_session, lines_edit):
    await _board(db_session, lines_edit, _edit_order(quantity_invoiced=1, quantity=5))
    same = [{"line_id": "l1", "quantity": 5}, {"line_id": "l2", "quantity": 2}]
    with pytest.raises(actions.OrderActionRefused, match="line_invoiced"):
        await actions.edit_lines(db_session, "so1", VERSION, [{**same[0], "rate": 1.0}, same[1]])
    with pytest.raises(actions.OrderActionRefused, match="bad_discount"):
        await actions.edit_lines(db_session, "so1", VERSION, [same[0], {**same[1], "discount": "150%"}])
    assert "lines" not in lines_edit.bodies
    row = await actions.edit_lines(db_session, "so1", VERSION, [same[0], {**same[1], "rate": 1.0}])
    assert "_quote" not in row  # no quote behind this order
    assert next(line for line in row["lines"] if line["id"] == "l2")["rate"] == 1.0


def _repricing_update(lines_edit, monkeypatch, *, break_reads=False):
    """Books reprices the order to 777 on the edit; optionally every read after the write fails."""
    write = zoho_service.update_salesorder

    async def update_salesorder(db, salesorder_id, body):
        out = await write(db, salesorder_id, body)
        lines_edit.orders[salesorder_id]["total"] = 777.0
        if break_reads:

            async def boom(db, salesorder_id):
                raise ZohoUpstreamError("boom")

            monkeypatch.setattr(zoho_service, "get_salesorder", boom)
        return out

    monkeypatch.setattr(zoho_service, "update_salesorder", update_salesorder)


@pytest.mark.asyncio
async def test_edit_event_records_the_new_total_from_the_refreshed_copy(db_session, lines_edit, monkeypatch):
    await _board(db_session, lines_edit, _edit_order())
    _repricing_update(lines_edit, monkeypatch)
    await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    detail = (await events_of(db_session, "so1"))[0].detail
    assert detail["total_to"] == 777.0 and detail["total_from"] != 777.0


@pytest.mark.asyncio
async def test_edit_event_total_to_is_none_when_the_reread_failed(db_session, lines_edit, monkeypatch):
    await _board(db_session, lines_edit, _edit_order())
    _repricing_update(lines_edit, monkeypatch, break_reads=True)
    await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    assert (await events_of(db_session, "so1"))[0].detail["total_to"] is None


@pytest.mark.asyncio
async def test_floor_uses_books_cumulative_figures(db_session, lines_edit):
    await _board(
        db_session, lines_edit, _edit_order(quantity_packed=3, quantity_invoiced=1, quantity_shipped=2, quantity=5)
    )
    keep = {"line_id": "l2", "quantity": 1}
    await actions.edit_lines(db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, keep])  # accepted
    with pytest.raises(actions.OrderActionRefused, match="below_floor"):
        await actions.edit_lines(
            db_session, "so1", "2026-11-07T09:00:00-1000", [{"line_id": "l1", "quantity": 2.9}, keep]
        )


@pytest.mark.asyncio
async def test_a_floored_line_cannot_be_omitted(db_session, lines_edit):
    await _board(db_session, lines_edit, _edit_order(quantity_packed=1))
    with pytest.raises(actions.OrderActionRefused, match="below_floor"):
        await actions.edit_lines(db_session, "so1", VERSION, [{"line_id": "l2", "quantity": 2}])
    assert "lines" not in lines_edit.bodies


@pytest.mark.asyncio
async def test_a_moved_order_is_refused_before_any_write(db_session, lines_edit):
    await _board(db_session, lines_edit, _edit_order())
    lines_edit.orders["so1"]["last_modified_time"] = "2026-11-07T10:00:00-1000"  # someone saved in Books
    with pytest.raises(actions.OrderActionRefused, match="version"):
        await actions.edit_lines(
            db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
        )
    assert "lines" not in lines_edit.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lines", "code"),
    [
        ([{"line_id": "s1", "quantity": 2}], "service_line"),
        ([{"line_id": "nope", "quantity": 1}], "unknown_line"),
        ([{"line_id": "l1", "quantity": 2}, {"item_id": "A", "quantity": 1}], "unknown_item"),
        ([{"line_id": "l1", "quantity": 2}, {"item_id": "SVC", "quantity": 1}], "unknown_item"),
        ([{"line_id": "l1", "quantity": 1.2345}], "bad_quantity"),
        ([{"line_id": "l1", "quantity": 2}, {"line_id": "l2", "quantity": 1}], "nothing_changed"),
    ],
)
async def test_edit_refuses_without_writing(db_session, lines_edit, lines, code):
    await _board(db_session, lines_edit, _edit_order())
    with pytest.raises(actions.OrderActionRefused, match=code):
        await actions.edit_lines(db_session, "so1", VERSION, lines)
    assert "lines" not in lines_edit.bodies


@pytest.mark.asyncio
async def test_edit_is_locked_while_a_picklist_is_open(db_session, lines_edit):
    await _board(db_session, lines_edit, _edit_order())
    lines_edit.stock["A"] = 5
    await sync.run_pass(db_session)
    await _pick(db_session, "so1", {"l1": 1})
    with pytest.raises(actions.OrderActionRefused, match="picklist_open"):
        await actions.edit_lines(
            db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
        )
    assert "lines" not in lines_edit.bodies


@pytest.mark.asyncio
async def test_an_edit_timeout_triggers_one_refresh_and_reraises(db_session, lines_edit, monkeypatch):
    await _board(db_session, lines_edit, _edit_order())
    lines_edit.create_error = ZohoUpstreamError("timeout")
    reads = lines_edit.calls["detail"]
    with pytest.raises(ZohoUpstreamError, match="timeout"):
        await actions.edit_lines(
            db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
        )
    assert lines_edit.calls["detail"] == reads + 2  # the forced re-read before, one after the failed write


def _with_shipped(doc):
    doc["line_items"].append(_extra_line("l3", "D", quantity_shipped=2, quantity_packed=2, quantity_invoiced=2))


def _with_untracked(doc):
    doc["line_items"].append(_extra_line("l3", "U"))


def _with_cancelled(doc):
    doc["line_items"].append(_extra_line("l3", "D", quantity_cancelled=2))


def _extra_line(line_id, item_id, **figures):
    return {
        "line_item_id": line_id,
        "item_id": item_id,
        "name": "Extra",
        "sku": "X1",
        "quantity": 2,
        "rate": 700,
        "product_type": "goods",
        "quantity_shipped": 0,
        "quantity_packed": 0,
        "quantity_cancelled": 0,
        "quantity_invoiced": 0,
        **figures,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "state", "code"),
    [
        (_with_shipped, "shipped", "unknown_line"),
        (_with_untracked, "service", "service_line"),
        (_with_cancelled, "cancelled", "unknown_line"),
    ],
)
async def test_a_line_that_is_not_live_rides_along_unchanged_and_is_not_editable(
    db_session, lines_edit, extra, state, code
):
    lines_edit.items_by_id["U"] = {
        "item_id": "U",
        "name": "Untracked",
        "product_type": "goods",
        "track_inventory": False,
    }
    doc = _edit_order()
    extra(doc)
    await _board(db_session, lines_edit, doc)
    assert {line["id"]: line["state"] for line in (await actions._row(db_session, "so1"))["lines"]}["l3"] == state
    with pytest.raises(actions.OrderActionRefused, match=code):
        await actions.edit_lines(db_session, "so1", VERSION, [{"line_id": "l3", "quantity": 3}])
    await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    body = lines_edit.bodies["lines"]["line_items"]
    assert [line["line_item_id"] for line in body] == ["l1", "l2", "s1", "l3"]
    assert body[3] == {
        "line_item_id": "l3",
        "item_id": doc["line_items"][3]["item_id"],
        "name": "Extra",
        "rate": 700,
        "quantity": 2,
    }  # only the fields an order update takes, as Books has them


@pytest.mark.asyncio
async def test_a_picklist_books_opened_since_the_stored_copy_locks_the_edit(db_session, lines_edit):
    await _board(db_session, lines_edit, _edit_order())
    lines_edit.orders["so1"]["picklists"] = [{"picklist_id": "pl9", "status": "in_progress"}]  # stored copy has none
    with pytest.raises(actions.OrderActionRefused, match="picklist_open"):
        await actions.edit_lines(
            db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
        )
    assert "lines" not in lines_edit.bodies


@pytest.mark.asyncio
async def test_search_items_drops_services_and_caps_at_eight(db_session, lines_edit):
    lines_edit.item_search = [
        {"item_id": "svc", "name": "Labour", "product_type": "service"},
        *(
            {
                "item_id": f"i{n}",
                "name": f"Item {n}",
                "sku": f"S{n}",
                "rate": 10,
                "stock_on_hand": 3,
                "product_type": "goods",
            }
            for n in range(10)
        ),
    ]
    found = await actions.search_items(db_session, "item")
    assert [i["id"] for i in found] == [f"i{n}" for n in range(8)]
    assert found[0] == {
        "id": "i0",
        "name": "Item 0",
        "sku": "S0",
        "upc": "",
        "ean": "",
        "part_number": "",
        "reference": "",
        "rate": 10.0,
        "stock_on_hand": 3.0,
        "available": None,
        "product_type": "goods",
        "filament": False,
    }


@pytest.mark.asyncio
async def test_a_several_word_search_asks_by_the_longest_word_and_keeps_items_holding_every_word(
    db_session, lines_edit, monkeypatch
):
    asked = []

    async def list_items(db, search_text):
        asked.append(search_text)
        return [
            {"item_id": "y", "name": "PETG HF Jaune", "sku": "PF1", "product_type": "goods"},
            {"item_id": "b", "name": "PETG HF Bleu", "sku": "PF2", "product_type": "goods"},
            {"item_id": "a", "name": "Bambu Lab A1", "sku": "A1", "product_type": "goods"},
        ]

    monkeypatch.setattr(zoho_service, "list_items", list_items)
    found = await actions.search_items(db_session, "PETG jaun")
    assert asked == ["petg"]
    assert [i["id"] for i in found] == ["y"]


@pytest.mark.asyncio
async def test_a_scanned_barcode_finds_the_item_by_upc_or_ean_first(db_session, lines_edit, monkeypatch):
    scanned = {"item_id": "x", "name": "Buse", "sku": "NZ", "ean": "3760123456789", "rate": 5, "product_type": "goods"}
    asked = []

    async def list_items_by_code(db, code):
        asked.append(code)
        return [scanned]

    monkeypatch.setattr(zoho_service, "list_items_by_code", list_items_by_code)
    lines_edit.item_search = [{"item_id": "y", "name": "Other", "product_type": "goods"}, scanned]
    found = await actions.search_items(db_session, "3760123456789")
    assert asked == ["3760123456789"]
    assert [i["id"] for i in found] == ["x", "y"]
    assert found[0]["ean"] == "3760123456789"


@pytest.mark.asyncio
async def test_a_text_search_does_not_ask_for_barcodes(db_session, lines_edit, monkeypatch):
    asked = []

    async def list_items_by_code(db, code):
        asked.append(code)
        return []

    monkeypatch.setattr(zoho_service, "list_items_by_code", list_items_by_code)
    for query in ("pla", "1234567", "123456789012345", "12345678a"):
        await actions.search_items(db_session, query)
    assert asked == []


@pytest.mark.asyncio
async def test_a_rate_limited_barcode_lookup_is_busy_and_opens_the_window(db_session, lines_edit, monkeypatch):
    async def list_items_by_code(db, code):
        raise _rate_limited()

    monkeypatch.setattr(zoho_service, "list_items_by_code", list_items_by_code)
    with pytest.raises(sync.ZohoBusy):
        await actions.search_items(db_session, "12345678")
    _assert_window_open()


# --- Edit a packed parcel ----------------------------------------------------------------------------------------


def _packed(zoho, *, qty=3, picked=2, parcels_=(("p1", 2),)):
    """so1: l1 (item A, qty ``qty``) picked on the completed picklist pl1 (row r1) and boxed in ``parcels_``
    (package id, units of l1 each); l2 (item C, qty 4, 4 on the shelf) not picked."""
    doc = order(1, qty=qty)
    boxed = sum(units for _, units in parcels_)
    doc["line_items"][0].update(quantity_picked=picked, quantity_packed=boxed)
    doc["line_items"].append({**doc["line_items"][0], "line_item_id": "l2", "item_id": "C", "quantity": 4})
    doc["line_items"][1].update(quantity_picked=0, quantity_packed=0)
    doc["picklists"] = [{"picklist_id": "pl1", "picklist_number": "PL-00001", "status": "completed"}]
    doc["packages"] = []
    zoho.stock["C"] = 4
    zoho.picklists["pl1"] = {
        "picklist_id": "pl1",
        "picklist_number": "PL-00001",
        "status": "completed",
        "date": "2026-11-06",
        "location_id": "loc1",
        "group_by": "none",
        "line_items": [
            {
                "line_item_id": "r1",
                "salesorder_id": "so1",
                "so_line_item_id": "l1",
                "quantity_to_be_picked": picked,
                "quantity_picked": picked,
                "quantity_packed": boxed,
            }
        ],
    }
    for n, (package_id, units) in enumerate(parcels_, 1):
        number = f"PKG-{n:05d}"
        doc["packages"].append({"package_id": package_id, "package_number": number, "status": "not_shipped"})
        zoho.packages[package_id] = {
            "package_id": package_id,
            "package_number": number,
            "salesorder_id": "so1",
            "date": "2026-11-06",
            "status": "not_shipped",
            "line_items": [{"so_line_item_id": "l1", "quantity": units, "picklist_item_id": "r1"}],
        }
    return doc


def _labels(zoho):
    return [name for name, _ in zoho.steps]


@pytest.mark.asyncio
async def test_content_lists_the_parcel_lines_with_their_ceiling_and_the_shelf_lines(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    assert await actions.package_content(db_session, "so1", "p1") == {
        "id": "p1",
        "number": "PKG-00001",
        "version": VERSION,
        "picklist_id": "pl1",
        "lines": [{"line_id": "l1", "quantity": 2, "max": 3}, {"line_id": "l2", "quantity": 0, "max": 4}],
        "pending": False,
    }
    with pytest.raises(actions.OrderActionRefused, match="unknown_package"):
        await actions.package_content(db_session, "so1", "nope")
    assert parcels.steps == []


@pytest.mark.asyncio
async def test_raising_a_line_writes_picklist_then_package(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    row = await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 3})
    assert _labels(parcels) == ["picklist", "parcel"]
    assert parcels.bodies["picklist"]["line_items"] == [
        {"line_item_id": "r1", "quantity_to_be_picked": 3, "quantity_picked": 3}
    ]
    assert parcels.bodies["parcel"] == {
        "date": "2026-11-06",
        "line_items": [{"so_line_item_id": "l1", "quantity": 3, "picklist_item_id": "r1"}],
    }
    assert row["lines"][0]["packed_waiting"] == 3
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["package.edited"]
    assert events[0].changes[0]["from"] == 2 and events[0].changes[0]["to"] == 3
    assert "package" in events[0].detail


@pytest.mark.asyncio
async def test_lowering_a_line_writes_package_then_picklist(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    row = await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    assert _labels(parcels) == ["parcel", "picklist"]
    assert parcels.bodies["picklist"]["line_items"] == [
        {"line_item_id": "r1", "quantity_to_be_picked": 1, "quantity_picked": 1}
    ]
    assert (row["lines"][0]["packed_waiting"], row["picked"]) == (1, 0)


@pytest.mark.asyncio
async def test_adding_a_shelf_line_takes_its_picklist_row_id_from_the_fresh_picklist(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 2, "l2": 1})
    assert _labels(parcels) == ["picklist", "parcel"]
    assert parcels.bodies["picklist"]["line_items"] == [
        {"line_item_id": "r1", "quantity_to_be_picked": 2, "quantity_picked": 2},
        {"salesorder_id": "so1", "so_line_item_id": "l2", "quantity_to_be_picked": 1, "quantity_picked": 1},
    ]
    assert parcels.bodies["parcel"]["line_items"] == [
        {"so_line_item_id": "l1", "quantity": 2, "picklist_item_id": "r1"},
        {"so_line_item_id": "l2", "quantity": 1, "picklist_item_id": "pl1-l2"},
    ]


@pytest.mark.asyncio
async def test_emptying_deletes_the_package_then_its_picklist(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    row = await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 0})
    assert parcels.steps == [("delete_package", "p1"), ("delete_picklist", "pl1")]
    assert (row["packages"], row["picklists"], row["lines"][0]["packed_waiting"]) == ([], [], 0)
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["package.edited"] and events[0].detail["deleted"] is True


@pytest.mark.asyncio
async def test_emptying_a_parcel_with_a_sibling_keeps_the_sibling_units_on_the_picklist(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels, qty=5, picked=5, parcels_=(("p1", 2), ("p2", 3))))
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert _labels(parcels) == ["delete_package", "picklist"]
    assert parcels.bodies["picklist"]["line_items"] == [
        {"line_item_id": "r1", "quantity_to_be_picked": 3, "quantity_picked": 3}
    ]


@pytest.mark.asyncio
async def test_sibling_parcel_units_stay_on_the_picklist_row(db_session, parcels):
    # pl1 row r1: picked 5, packed 5 = p1 (2) + p2 (3); lowering p1 to 1 → row quantity 4, p2 untouched
    await _board(db_session, parcels, _packed(parcels, qty=5, picked=5, parcels_=(("p1", 2), ("p2", 3))))
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    assert _labels(parcels) == ["parcel", "picklist"]
    assert parcels.bodies["picklist"]["line_items"] == [
        {"line_item_id": "r1", "quantity_to_be_picked": 4, "quantity_picked": 4}
    ]
    assert parcels.packages["p2"]["line_items"][0]["quantity"] == 3


@pytest.mark.asyncio
async def test_retry_after_a_package_timeout_skips_the_done_step(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    parcels.fail_step = "parcel"
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 3})
    assert _labels(parcels) == ["picklist"]
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 3  # picklist ≥ package in Books
    parcels.steps.clear()
    version = (await actions.package_content(db_session, "so1", "p1"))["version"]
    await actions.edit_parcel(db_session, "so1", "p1", version, {"l1": 2}, {"l1": 3})  # same request again
    assert _labels(parcels) == ["parcel"]  # the picklist is already at 3


@pytest.mark.asyncio
async def test_retry_after_a_picklist_down_failure_finishes_the_job(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    parcels.fail_step = "picklist"
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    assert _labels(parcels) == ["parcel"]
    parcels.steps.clear()
    with pytest.raises(actions.OrderActionRefused, match="version"):  # the package write moved the order on
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    version = (await actions.package_content(db_session, "so1", "p1"))["version"]
    await actions.edit_parcel(db_session, "so1", "p1", version, {"l1": 2}, {"l1": 1})  # the parcel already says 1
    assert _labels(parcels) == ["picklist"]
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 1


@pytest.mark.asyncio
async def test_reopened_after_a_picklist_down_failure_the_save_runs_only_that_step(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    parcels.fail_step = "picklist"
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    parcels.steps.clear()
    assert await _marker_rows(db_session) == ["p1"]  # the step C timeout leaves the marker
    content = await actions.package_content(db_session, "so1", "p1")  # what the operator sees on reopening
    assert content["version"] != VERSION and content["lines"][0]["quantity"] == 1
    assert content["pending"] is True  # the bar offers "Finish the update" with no change
    await actions.edit_parcel(db_session, "so1", "p1", content["version"], {"l1": 1}, {"l1": 1})
    assert parcels.steps == [
        (
            "picklist",
            {
                **parcels.bodies["picklist"],
                "line_items": [{"line_item_id": "r1", "quantity_to_be_picked": 1, "quantity_picked": 1}],
            },
        )
    ]
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 1
    assert await _marker_rows(db_session) == []
    content = await actions.package_content(db_session, "so1", "p1")
    assert content["pending"] is False
    with pytest.raises(actions.OrderActionRefused, match="nothing_changed"):  # now nothing is left to do
        await actions.edit_parcel(db_session, "so1", "p1", content["version"], {"l1": 1}, {"l1": 1})


async def _marker_rows(db):
    docs = (await db.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind == "parcel_edit"))).scalars().all()
    return [d.zoho_id for d in docs]


@pytest.mark.asyncio
async def test_a_picklist_boxed_in_part_on_purpose_is_not_pending_and_a_save_keeps_its_units(db_session, parcels):
    # pl1 picked 5 of l1, "Créer le colis" boxed 2 into p1: 3 units wait for a second parcel.
    await _board(db_session, parcels, _packed(parcels, qty=5, picked=5))
    content = await actions.package_content(db_session, "so1", "p1")
    assert content["pending"] is False
    with pytest.raises(actions.OrderActionRefused, match="nothing_changed"):
        await actions.edit_parcel(db_session, "so1", "p1", content["version"], {"l1": 2}, {"l1": 2})
    assert parcels.steps == []
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 5


@pytest.mark.asyncio
async def test_lowering_a_parcel_keeps_the_picks_waiting_for_another_parcel(db_session, parcels):
    # pl1 picked 5 of l1, p1 holds 2, nothing else boxed: 3 picks wait for a second parcel.
    await _board(db_session, parcels, _packed(parcels, qty=5, picked=5))
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    assert _labels(parcels) == ["parcel", "picklist"]
    assert parcels.bodies["picklist"]["line_items"] == [
        {"line_item_id": "r1", "quantity_to_be_picked": 4, "quantity_picked": 4}
    ]  # only the unit taken out of the parcel leaves the pick


@pytest.mark.asyncio
async def test_a_picklist_step_books_took_behind_a_timeout_is_not_taken_twice(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _packed(parcels, qty=5, picked=5))
    real = zoho_service.update_picklist

    async def applied_then_timed_out(db, picklist_id, body):
        await real(db, picklist_id, body)
        raise ZohoUpstreamError("timeout")

    monkeypatch.setattr(zoho_service, "update_picklist", applied_then_timed_out)
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 4
    monkeypatch.setattr(zoho_service, "update_picklist", real)
    parcels.steps.clear()
    content = await actions.package_content(db_session, "so1", "p1")
    assert content["pending"] is False  # Books already shows the step
    version = content["version"]
    await actions.edit_parcel(db_session, "so1", "p1", version, {"l1": 2}, {"l1": 1})  # the same request again
    assert parcels.steps == []
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 4
    assert await _marker_rows(db_session) == []


@pytest.mark.asyncio
async def test_an_edit_raising_one_line_and_lowering_another_does_not_raise_twice(db_session, parcels):
    doc = _packed(parcels)
    doc["line_items"][1].update(quantity_picked=1, quantity_packed=1)  # l2: one unit picked and boxed in p1
    parcels.picklists["pl1"]["line_items"].append(
        {
            "line_item_id": "r2",
            "salesorder_id": "so1",
            "so_line_item_id": "l2",
            "quantity_to_be_picked": 1,
            "quantity_picked": 1,
            "quantity_packed": 1,
        }
    )
    parcels.packages["p1"]["line_items"].append({"so_line_item_id": "l2", "quantity": 1, "picklist_item_id": "r2"})
    await _board(db_session, parcels, doc)
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2, "l2": 1}, {"l1": 3})
    assert _labels(parcels) == ["picklist", "parcel", "picklist"]
    assert parcels.steps[2][1]["line_items"] == [
        {"line_item_id": "r1", "quantity_to_be_picked": 3, "quantity_picked": 3}
    ]  # l1 stays at the 3 step A raised it to; l2 leaves the picklist
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 3
    assert await _marker_rows(db_session) == []


@pytest.mark.asyncio
async def test_a_line_taken_out_by_a_failed_edit_is_trimmed_when_the_edit_is_finished(db_session, parcels):
    doc = _packed(parcels)
    doc["line_items"][1].update(quantity_picked=1, quantity_packed=1)  # l2: one unit picked and boxed in p1
    parcels.picklists["pl1"]["line_items"].append(
        {
            "line_item_id": "r2",
            "salesorder_id": "so1",
            "so_line_item_id": "l2",
            "quantity_to_be_picked": 1,
            "quantity_picked": 1,
            "quantity_packed": 1,
        }
    )
    parcels.packages["p1"]["line_items"].append({"so_line_item_id": "l2", "quantity": 1, "picklist_item_id": "r2"})
    await _board(db_session, parcels, doc)
    parcels.fail_step = "picklist"
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2, "l2": 1}, {"l1": 2})
    parcels.steps.clear()
    content = await actions.package_content(db_session, "so1", "p1")  # reopened: l2 is no longer in the parcel
    assert content["pending"] is True
    await actions.edit_parcel(db_session, "so1", "p1", content["version"], {"l1": 2}, {"l1": 2})
    assert parcels.steps[0][1]["line_items"] == [
        {"line_item_id": "r1", "quantity_to_be_picked": 2, "quantity_picked": 2}
    ]  # r2 left out: Books drops it
    assert await _marker_rows(db_session) == []


@pytest.mark.asyncio
async def test_a_no_change_save_leaves_units_picked_for_another_parcel_on_other_rows(db_session, parcels):
    doc = _packed(parcels)
    doc["line_items"][1].update(quantity_picked=1)  # l2: one unit picked on pl1, waiting for its own parcel
    parcels.picklists["pl1"]["line_items"].append(
        {
            "line_item_id": "r2",
            "salesorder_id": "so1",
            "so_line_item_id": "l2",
            "quantity_to_be_picked": 1,
            "quantity_picked": 1,
            "quantity_packed": 0,
        }
    )
    await _board(db_session, parcels, doc)
    assert (await actions.package_content(db_session, "so1", "p1"))["pending"] is False
    with pytest.raises(actions.OrderActionRefused, match="nothing_changed"):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 2})
    assert parcels.steps == []


def _ship(zoho):
    zoho.packages["p1"]["status"] = "shipped"


def _open_second_picklist(zoho):
    zoho.orders["so1"]["picklists"].append({"picklist_id": "pl2", "status": "in_progress"})


def _share(zoho):
    zoho.picklists["pl1"]["line_items"][0]["salesorder_id"] = "so2"


def _change(zoho):
    zoho.packages["p1"]["line_items"][0]["quantity"] = 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "version", "lines", "code"),
    [
        (_ship, VERSION, {"l1": 3}, "package_shipped"),
        (_open_second_picklist, VERSION, {"l1": 3}, "picklist_open"),
        (_share, VERSION, {"l1": 3}, "picklist_shared"),
        (_change, VERSION, {"l1": 3}, "package_changed"),
        (None, "2026-10-01T08:00:00-1000", {"l1": 3}, "version"),
        (None, VERSION, {"l1": 4}, "too_many"),
        (None, VERSION, {"l1": 2, "nope": 1}, "unknown_line"),
        (None, VERSION, {"l1": 2}, "nothing_changed"),
        (None, VERSION, {"l1": -1}, "bad_quantity"),
    ],
)
async def test_edit_parcel_refuses_without_writing(db_session, parcels, setup, version, lines, code):
    doc = _packed(parcels)
    await _board(db_session, parcels, doc)
    if setup:
        setup(parcels)
    with pytest.raises(actions.OrderActionRefused, match=code):
        await actions.edit_parcel(db_session, "so1", "p1", version, {"l1": 2}, lines)
    assert parcels.steps == []


@pytest.mark.asyncio
async def test_an_edit_that_takes_the_order_off_the_board_returns_nothing(db_session, lines_edit, monkeypatch):
    await _board(db_session, lines_edit, _edit_order())
    reads = iter([await actions._row(db_session, "so1")])  # the floors read; the read after the write finds nothing

    async def vanishing(db, salesorder_id):
        try:
            return next(reads)
        except StopIteration:
            raise actions.OrderNotOnBoard(salesorder_id) from None

    monkeypatch.setattr(line_edit, "_row", vanishing)
    lines = [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    assert await actions.edit_lines(db_session, "so1", VERSION, lines) == {}
    assert lines_edit.writes.count("update_salesorder") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing", "kw", "step", "delivered", "invoice"),
    [
        ("mark_shipment_delivered", {}, "delivered", "skipped", "none"),
        ("get_salesorder", {}, "invoice", "done", "failed"),  # reads open the window in _finish itself
        ("invoice_prefill", {}, "invoice", "done", "failed"),
        ("create_invoice", {}, "invoice", "done", "failed"),
        ("mark_invoice_sent", {}, "sent", "done", "draft"),
        ("list_customer_payments", {"advance": 600}, "credit", "done", "created"),
        ("apply_invoice_credits", {"advance": 600}, "credit", "done", "created"),
    ],
)
async def test_a_429_after_the_shipment_opens_the_window_and_returns_the_outcome(
    db_session, books, failing, kw, step, delivered, invoice
):
    await _ready(db_session, books, **kw)
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": 900}]
    books.errors[failing] = _rate_limited()
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert (outcome["failed_step"], outcome["error"], outcome["shipment"]) == (step, "429", "done")
    assert (outcome["delivered"], outcome["invoice"], outcome["credit_applied"]) == (delivered, invoice, 0.0)
    _assert_window_open()
    sync_common._rate_limited_until = 0.0  # the retry is what the operator does once the window has passed
    await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=True)
    assert books.effects["create_shipment"] == 1
    assert books.effects["mark_shipment_delivered"] == 1
    assert books.effects["create_invoice"] == 1  # a 429 on create_invoice fired before Books acted
    assert len(books.orders["so1"]["invoices"]) == 1


@pytest.mark.asyncio
async def test_delivery_without_a_shipment_id_is_reported_as_the_delivered_step(db_session, books):
    await _ready(db_session, books, status="shipped")
    books.hide_shipment_id = True
    doc = await _doc(db_session, "so1")
    doc.detail = {**doc.detail, "packages": [{**p, "shipment_id": ""} for p in doc.detail["packages"]]}
    await db_session.commit()
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert (outcome["failed_step"], outcome["error"]) == ("delivered", "Books returned no shipment id")
    assert outcome["delivered"] == "skipped"
    assert "mark_shipment_delivered" not in _names(books)


@pytest.mark.asyncio
async def test_a_rate_limited_entry_get_package_reraises_raw_and_opens_the_window(db_session, books):
    await _ready(db_session, books)
    books.errors["get_package"] = _rate_limited()
    with pytest.raises(ZohoRateLimited) as e:
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert not isinstance(e.value, sync.ZohoBusy)  # today the raw error escapes, it is not turned into "busy"
    _assert_window_open()
    assert _names(books) == ["get_package"]  # no write, no look after it
    assert books.effects == Counter()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["shipped", "delivered"])
async def test_a_shipped_parcel_of_an_order_off_the_board_still_gets_its_invoice(db_session, books, status):
    await _ready(db_session, books, qty=2, box=2, status=status)
    assert (await sync.read_board(db_session))["rows"] == []
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="delivery", apply_credit=False)
    assert "create_shipment" not in _names(books)
    assert (outcome["shipment"], outcome["invoice"], outcome["failed_step"]) == ("skipped", "created", None)
    assert books.effects["create_invoice"] == 1


@pytest.mark.asyncio
async def test_a_new_shipment_needs_the_row_still_on_the_board(db_session, books, monkeypatch):
    await _ready(db_session, books)

    async def gone(db, salesorder_id):
        return None

    monkeypatch.setattr(sync, "find_board_row", gone)
    with pytest.raises(actions.OrderNotOnBoard):
        await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert _names(books) == ["get_package"]  # refused after the look, before any write
    assert books.effects == Counter()


@pytest.mark.asyncio
async def test_busy_zoho_makes_the_preview_unavailable_without_a_call(db_session, books):
    await _ready(db_session, books)
    books.meter = sync.OPERATOR_CALL_CEILING
    preview = await actions.handover_preview(db_session, "so1", "pk1")
    assert (preview["units"], preview["available"], preview["to_invoice"], preview["manual"]) == (
        2.0,
        False,
        False,
        False,
    )
    assert books.log == []


@pytest.mark.asyncio
async def test_a_rate_limited_prefill_in_the_preview_opens_the_window_and_leaves_it_unavailable(db_session, books):
    await _ready(db_session, books)
    books.errors["invoice_prefill"] = _rate_limited()
    preview = await actions.handover_preview(db_session, "so1", "pk1")
    assert (preview["available"], preview["to_invoice"]) == (False, False)
    _assert_window_open()


# --- Invoice now: packed units or the whole order, before the hand-over ------------------------------------------


@pytest.mark.asyncio
async def test_invoice_packed_bills_the_parcel_before_it_ships_and_the_hand_over_bills_nothing_more(db_session, books):
    await _ready(db_session, books, qty=3, box=2)
    outcome = await actions.invoice_shipped(db_session, "so1", apply_credit=False, scope="packed")
    (payload,) = _calls(books, "create_invoice")[0]
    assert [(line["salesorder_item_id"], line["quantity"]) for line in payload["line_items"]] == [("l1", 2)]
    assert (outcome["invoice"], outcome["invoice_number"], outcome["shipment"]) == ("created", "INV-1", "skipped")
    assert "create_shipment" not in _names(books)
    books.log.clear()
    outcome = await actions.hand_over(db_session, "so1", "pk1", mode="pickup", apply_credit=False)
    assert (outcome["shipment"], outcome["invoice"]) == ("done", "none")
    assert "create_invoice" not in _names(books)


@pytest.mark.asyncio
async def test_invoice_whole_bills_every_unit_not_invoiced_yet(db_session, books):
    await _ready(db_session, books, qty=3, box=2, invoiced=1)
    await actions.invoice_shipped(db_session, "so1", apply_credit=False, scope="whole")
    (payload,) = _calls(books, "create_invoice")[0]
    assert [(line["salesorder_item_id"], line["quantity"]) for line in payload["line_items"]] == [("l1", 2)]


@pytest.mark.asyncio
async def test_invoice_shipped_still_ignores_a_parcel_waiting_to_go_out(db_session, books):
    await _ready(db_session, books, qty=3, box=2)
    outcome = await actions.invoice_shipped(db_session, "so1", apply_credit=False)
    assert outcome["invoice"] == "none"
    assert "get_package" not in _names(books)


@pytest.mark.asyncio
async def test_invoice_packed_reports_a_books_failure_reading_the_parcel(db_session, books):
    await _ready(db_session, books, qty=3, box=2)
    books.errors["get_package"] = ZohoUpstreamError("down")
    outcome = await actions.invoice_shipped(db_session, "so1", apply_credit=False, scope="packed")
    assert (outcome["invoice"], outcome["failed_step"]) == ("failed", "invoice")
    assert "create_invoice" not in _names(books)


@pytest.mark.asyncio
async def test_invoice_preview_totals_packed_and_whole(db_session, books):
    await _ready(db_session, books, qty=3, box=2, advance=600)
    preview = await actions.invoice_preview(db_session, "so1")
    assert preview == {
        "available": True,
        "credit": 600.0,
        "drafts": [],
        "packed": {"units": 2.0, "invoice_total": 1000.0, "manual_reason": None},
        "whole": {"units": 3.0, "invoice_total": 1500.0, "manual_reason": None},
    }
    assert _names(books) == ["get_package", "invoice_prefill"]


@pytest.mark.asyncio
async def test_invoice_preview_with_nothing_to_invoice_does_not_ask_for_a_prefill(db_session, books):
    await _ready(db_session, books, qty=3, box=2, invoiced=3)
    preview = await actions.invoice_preview(db_session, "so1")
    assert preview["available"] is True
    assert preview["packed"]["units"] == preview["whole"]["units"] == 0
    assert "invoice_prefill" not in _names(books)


@pytest.mark.asyncio
async def test_invoice_preview_names_a_blocking_draft_and_survives_books(db_session, books):
    doc = handover_order(books)
    doc["invoices"] = [{"invoice_id": "d1", "invoice_number": "INV-0", "status": "draft"}]
    await sync.run_pass(db_session)
    await sync.run_pass(db_session)
    preview = await actions.invoice_preview(db_session, "so1")
    assert (preview["available"], preview["drafts"]) == (True, ["INV-0"])
    books.orders["so1"]["invoices"] = []
    await sync.run_pass(db_session)
    await sync.run_pass(db_session)
    books.errors["get_package"] = ZohoUpstreamError("down")
    assert (await actions.invoice_preview(db_session, "so1"))["available"] is False


# --- Parcel edit: refusals and partial failures ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_parcel_gone_from_books_is_unknown(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    del parcels.packages["p1"]
    with pytest.raises(actions.OrderActionRefused, match="unknown_package"):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 3})
    assert parcels.steps == []
    assert sync_common._rate_limited_until == 0.0


@pytest.mark.asyncio
async def test_a_rate_limited_parcel_read_is_busy_and_opens_the_window(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _packed(parcels))

    async def limited(db, package_id):
        raise _rate_limited()

    monkeypatch.setattr(zoho_service, "get_package", limited)
    with pytest.raises(sync.ZohoBusy):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 3})
    _assert_window_open()
    assert parcels.steps == []


@pytest.mark.asyncio
async def test_busy_zoho_gives_no_parcel_content(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    parcels.meter = sync.OPERATOR_CALL_CEILING
    reads = parcels.calls["detail"]
    with pytest.raises(sync.ZohoBusy):
        await actions.package_content(db_session, "so1", "p1")
    assert parcels.calls["detail"] == reads


def _no_picklist_row(zoho):
    zoho.packages["p1"]["line_items"][0]["picklist_item_id"] = ""


def _row_on_no_picklist(zoho):
    zoho.packages["p1"]["line_items"][0]["picklist_item_id"] = "zz"


def _split_over_two_picklists(zoho):
    doc = zoho.orders["so1"]
    doc["picklists"].append({"picklist_id": "pl2", "picklist_number": "PL-00002", "status": "completed"})
    row = {**zoho.picklists["pl1"]["line_items"][0], "line_item_id": "r2", "so_line_item_id": "l2"}
    zoho.picklists["pl2"] = {**zoho.picklists["pl1"], "picklist_id": "pl2", "line_items": [row]}
    zoho.packages["p1"]["line_items"].append({"so_line_item_id": "l2", "quantity": 1, "picklist_item_id": "r2"})


@pytest.mark.asyncio
@pytest.mark.parametrize("setup", [_no_picklist_row, _row_on_no_picklist, _split_over_two_picklists])
async def test_a_parcel_without_one_picklist_of_its_own_is_refused(db_session, parcels, setup):
    await _board(db_session, parcels, _packed(parcels))
    setup(parcels)
    with pytest.raises(actions.OrderActionRefused, match="picklist_shared"):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 3})
    assert parcels.steps == []


@pytest.mark.asyncio
async def test_a_picklist_row_that_never_appeared_stops_the_edit_before_the_package_write(
    db_session, parcels, monkeypatch
):
    await _board(db_session, parcels, _packed(parcels))

    async def swallowed(db, picklist_id, body):  # Books accepted the call but the new row is not on the picklist
        parcels.steps.append(("picklist", body))

    monkeypatch.setattr(zoho_service, "update_picklist", swallowed)
    with pytest.raises(ZohoUpstreamError, match="picklist row missing"):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 2, "l2": 1})
    assert _labels(parcels) == ["picklist"]  # the package was never written
    assert await events_of(db_session, "so1") == []


@pytest.mark.asyncio
async def test_a_stale_marker_is_dropped_by_a_save_with_no_change(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    stale = {"old": {"l1": 2}, "new": {"l1": 3}}  # the parcel holds 2, not what the marked edit asked for
    db_session.add(OrderBoardDoc(kind="parcel_edit", zoho_id="p1", header=stale))
    await db_session.commit()
    with pytest.raises(actions.OrderActionRefused, match="nothing_changed"):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 2})
    assert await parcel_edit._marker(db_session, "p1") is None
    assert parcels.steps == []


@pytest.mark.asyncio
async def test_a_marker_that_cannot_be_cleared_is_logged_and_rolled_back(caplog):
    class Broken:
        rolled_back = False

        async def execute(self, *_):
            raise RuntimeError("db gone")

        async def rollback(self):
            self.rolled_back = True

    broken = Broken()
    with caplog.at_level("WARNING"):
        await parcel_edit._unmark(broken, "p1")
    assert broken.rolled_back
    assert "clearing a parcel edit marker failed for p1 (RuntimeError)" in caplog.text


@pytest.mark.asyncio
async def test_a_parcel_edit_that_takes_the_order_off_the_board_returns_nothing(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _packed(parcels))
    real, calls = parcel_edit._row, []

    async def vanishing(db, salesorder_id):
        calls.append(salesorder_id)
        if len(calls) > 1:  # the read for the editor's floors works; the read after the write finds nothing
            raise actions.OrderNotOnBoard(salesorder_id)
        return await real(db, salesorder_id)

    monkeypatch.setattr(parcel_edit, "_row", vanishing)
    assert await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 3}) == {}
    assert _labels(parcels) == ["picklist", "parcel"]


def _applied_then_fail(monkeypatch, name, error, after=None):
    """Books applies the package write, then the call ends with ``error`` (a timeout that went through)."""
    real = getattr(zoho_service, name)

    async def write(*args):
        await real(*args)
        if after:
            after()
        raise error("timed out")

    monkeypatch.setattr(zoho_service, name, write)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ZohoUnreachable, ZohoAmbiguous])
async def test_a_parcel_edit_that_timed_out_but_applied_is_recorded(db_session, parcels, monkeypatch, error):
    await _board(db_session, parcels, _packed(parcels))
    _applied_then_fail(monkeypatch, "update_package", error)
    with pytest.raises(error):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["package.edited"]
    assert events[0].changes == [{"field": events[0].changes[0]["field"], "from": 2, "to": 1}]
    assert "package" in events[0].detail


@pytest.mark.asyncio
async def test_a_parcel_delete_that_timed_out_but_went_through_is_recorded(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _packed(parcels))
    _applied_then_fail(monkeypatch, "delete_package", ZohoUnreachable)
    with pytest.raises(ZohoUnreachable):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    events = await events_of(db_session, "so1")
    assert [e.kind for e in events] == ["package.edited"]
    assert events[0].detail["deleted"] is True


@pytest.mark.asyncio
async def test_a_parcel_timeout_that_did_not_apply_records_nothing(db_session, parcels):
    await _board(db_session, parcels, _packed(parcels))
    parcels.fail_with, parcels.fail_step = ZohoUnreachable, "parcel"
    with pytest.raises(ZohoUnreachable):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    assert await events_of(db_session, "so1") == []


@pytest.mark.asyncio
async def test_a_parcel_timeout_whose_confirming_read_fails_records_nothing(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _packed(parcels))
    real, down = zoho_service.get_package, []

    async def flaky(db, package_id):
        if down:
            raise ZohoUpstreamError("down")
        return await real(db, package_id)

    monkeypatch.setattr(zoho_service, "get_package", flaky)
    _applied_then_fail(monkeypatch, "update_package", ZohoUnreachable, after=lambda: down.append(1))
    with pytest.raises(ZohoUnreachable):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    assert await events_of(db_session, "so1") == []


@pytest.mark.asyncio
async def test_a_parcel_timeout_while_books_is_busy_makes_no_confirming_read(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _packed(parcels))
    _applied_then_fail(
        monkeypatch,
        "update_package",
        ZohoUnreachable,
        after=lambda: setattr(parcels, "meter", sync.OPERATOR_CALL_CEILING),
    )
    with pytest.raises(ZohoUnreachable):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    assert await events_of(db_session, "so1") == []


@pytest.mark.asyncio
async def test_a_parcel_timeout_whose_confirming_read_is_rate_limited_opens_the_window(
    db_session, parcels, monkeypatch
):
    await _board(db_session, parcels, _packed(parcels))
    real, down = zoho_service.get_package, []

    async def limited(db, package_id):
        if down:
            raise _rate_limited()
        return await real(db, package_id)

    monkeypatch.setattr(zoho_service, "get_package", limited)
    _applied_then_fail(monkeypatch, "update_package", ZohoUnreachable, after=lambda: down.append(1))
    with pytest.raises(ZohoUnreachable):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    _assert_window_open()
    assert await events_of(db_session, "so1") == []


_PREVIEW_UNKNOWN = {
    "available": False,
    "credit": 0.0,
    "drafts": [],
    "packed": {"units": 0.0, "invoice_total": None, "manual_reason": None},
    "whole": {"units": 0.0, "invoice_total": None, "manual_reason": None},
}


@pytest.mark.asyncio
async def test_invoice_preview_of_a_package_with_an_unexpected_status_is_unknown(db_session, books):
    await _ready(db_session, books)
    books.packages["pk1"]["status"] = "lost"  # the stored copy still says not_shipped
    assert await actions.invoice_preview(db_session, "so1") == _PREVIEW_UNKNOWN
    assert "invoice_prefill" not in _names(books)


@pytest.mark.asyncio
async def test_invoice_preview_skips_a_parcel_without_an_id_and_one_that_has_shipped_since(db_session, books):
    handover_order(books, qty=3, box=2)
    books.orders["so1"]["packages"].append({"package_number": "PKG-X", "status": "not_shipped", "quantity": 1})
    await sync.run_pass(db_session)
    await sync.run_pass(db_session)
    books.log.clear()
    books.packages["pk1"]["status"] = "shipped"  # shipped since the stored copy: already in quantity_shipped
    preview = await actions.invoice_preview(db_session, "so1")
    assert _calls(books, "get_package") == [("pk1",)]  # the id-less parcel is never read
    assert preview["available"] is True
    assert preview["packed"]["units"] == 0.0
    assert preview["whole"]["units"] == 3.0


@pytest.mark.asyncio
async def test_invoice_preview_is_unknown_while_books_is_busy(db_session, books):
    await _ready(db_session, books)
    books.meter = sync.OPERATOR_CALL_CEILING
    assert await actions.invoice_preview(db_session, "so1") == _PREVIEW_UNKNOWN
    assert books.log == []


@pytest.mark.asyncio
async def test_invoice_preview_is_unknown_when_books_refuses_the_prefill_for_owed_units(db_session, books):
    await _ready(db_session, books)
    books.prefill_refused = True
    assert await actions.invoice_preview(db_session, "so1") == _PREVIEW_UNKNOWN
    assert _calls(books, "invoice_prefill") == [("so1",)]


@pytest.mark.asyncio
async def test_invoice_preview_is_unknown_and_opens_the_window_on_a_rate_limited_read(db_session, books):
    await _ready(db_session, books)
    books.errors["get_package"] = _rate_limited()
    assert await actions.invoice_preview(db_session, "so1") == _PREVIEW_UNKNOWN
    _assert_window_open()


@pytest.mark.asyncio
async def test_search_items_while_zoho_is_busy_does_not_call_books(db_session, lines_edit, monkeypatch):
    sync.open_rate_limit_window(_rate_limited())
    asked = []

    async def list_items(db, search_text):
        asked.append(search_text)
        return []

    monkeypatch.setattr(zoho_service, "list_items", list_items)
    with pytest.raises(sync.ZohoBusy):
        await actions.search_items(db_session, "item")
    assert asked == []


@pytest.mark.asyncio
async def test_a_rate_limited_item_search_is_busy_and_opens_the_window(db_session, lines_edit, monkeypatch):
    async def list_items(db, search_text):
        raise _rate_limited()

    monkeypatch.setattr(zoho_service, "list_items", list_items)
    with pytest.raises(sync.ZohoBusy):
        await actions.search_items(db_session, "item")
    _assert_window_open()


@pytest.mark.asyncio
async def test_naming_a_line_twice_is_refused_without_writing(db_session, lines_edit):
    await _board(db_session, lines_edit, _edit_order())
    with pytest.raises(actions.OrderActionRefused, match="unknown_line"):
        await actions.edit_lines(
            db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l1", "quantity": 4}]
        )
    assert "lines" not in lines_edit.bodies


@pytest.mark.asyncio
async def test_a_rate_limited_item_lookup_on_edit_is_busy_and_writes_nothing(db_session, lines_edit, monkeypatch):
    await _board(db_session, lines_edit, _edit_order())

    async def list_items_by_ids(db, ids):
        raise _rate_limited()

    monkeypatch.setattr(zoho_service, "list_items_by_ids", list_items_by_ids)
    with pytest.raises(sync.ZohoBusy):
        await actions.edit_lines(
            db_session,
            "so1",
            VERSION,
            [{"line_id": "l1", "quantity": 2}, {"line_id": "l2", "quantity": 1}, {"item_id": "B", "quantity": 1}],
        )
    _assert_window_open()
    assert "lines" not in lines_edit.bodies


@pytest.mark.asyncio
async def test_a_failed_prep_stamp_delete_after_a_parcel_is_logged_and_the_number_returned(
    db_session, parcels, monkeypatch, caplog
):
    await _board(db_session, parcels, order(1, qty=2))
    pl = await _pick(db_session, "so1", {"l1": 1})
    await actions.stamp_print(db_session, "so1", "paul")
    real_execute = db_session.execute

    async def execute(stmt, *a, **kw):
        if str(stmt).startswith("DELETE"):
            raise OperationalError("DELETE", {}, Exception("database is locked"))
        return await real_execute(stmt, *a, **kw)

    monkeypatch.setattr(db_session, "execute", execute)
    with caplog.at_level("WARNING"):
        assert await actions.create_parcel(db_session, "so1", pl, {"l1": 1}) == "PKG-00001"
    assert "bookkeeping after a parcel failed" in caplog.text
    assert "OperationalError" in caplog.text
    assert parcels.writes.count("create_package") == 1
    assert (await _doc(db_session, "so1")).pending is True


@pytest.mark.asyncio
async def test_no_books_re_read_inside_the_429_window_and_the_order_is_left_pending(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1))
    pl = await _pick(db_session, "so1", {"l1": 1})
    parcels.create_error = _rate_limited()
    reads = []
    real = zoho_service.get_salesorder

    async def counting(db, salesorder_id):
        reads.append(salesorder_id)
        return await real(db, salesorder_id)

    monkeypatch.setattr(zoho_service, "get_salesorder", counting)
    with pytest.raises(ZohoRateLimited):
        await actions.create_parcel(db_session, "so1", pl, {"l1": 1})
    assert reads == []
    assert (await _doc(db_session, "so1")).pending is True


@pytest.mark.asyncio
async def test_the_best_effort_re_read_still_runs_outside_the_window(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1))
    reads = []
    real = zoho_service.get_salesorder

    async def counting(db, salesorder_id):
        reads.append(salesorder_id)
        return await real(db, salesorder_id)

    monkeypatch.setattr(zoho_service, "get_salesorder", counting)
    await actions._common._best_effort_refresh(db_session, "so1", "SO-1")
    assert reads == ["so1"]


async def _gone_from_the_board(monkeypatch):
    async def not_stored(db, salesorder_id):
        raise sync.OrderNotStored(salesorder_id)

    monkeypatch.setattr(sync, "refresh_order", not_stored)


@pytest.mark.asyncio
async def test_edit_lines_re_read_429_is_busy_and_opens_the_window(db_session, lines_edit, monkeypatch):
    await _board(db_session, lines_edit, _edit_order())

    async def limited(db, salesorder_id):
        raise _rate_limited()

    monkeypatch.setattr(zoho_service, "get_salesorder", limited)
    with pytest.raises(sync.ZohoBusy):
        await actions.edit_lines(db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}])
    _assert_window_open()
    assert lines_edit.writes == []


@pytest.mark.asyncio
async def test_edit_parcel_re_read_429_is_busy_and_opens_the_window(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _packed(parcels))

    async def limited(db, salesorder_id):
        raise _rate_limited()

    monkeypatch.setattr(zoho_service, "get_salesorder", limited)
    with pytest.raises(sync.ZohoBusy):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    _assert_window_open()
    assert parcels.writes == [] and parcels.steps == []


@pytest.mark.asyncio
async def test_edit_lines_re_read_of_a_vanished_order_is_not_on_board(db_session, lines_edit, monkeypatch):
    await _board(db_session, lines_edit, _edit_order())
    await _gone_from_the_board(monkeypatch)
    with pytest.raises(actions.OrderNotOnBoard):
        await actions.edit_lines(db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}])
    assert lines_edit.writes == []


@pytest.mark.asyncio
async def test_edit_parcel_re_read_of_a_vanished_order_is_not_on_board(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _packed(parcels))
    await _gone_from_the_board(monkeypatch)
    with pytest.raises(actions.OrderNotOnBoard):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    assert parcels.writes == [] and parcels.steps == []


@pytest.mark.asyncio
async def test_a_pending_copy_that_vanishes_on_the_entry_refresh_is_not_on_board(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, order(1))
    (await _doc(db_session, "so1")).pending = True
    await db_session.commit()
    await _gone_from_the_board(monkeypatch)
    with pytest.raises(actions.OrderNotOnBoard):
        await actions.confirm_stored_copy(db_session, "so1")


@pytest.mark.asyncio
async def test_a_failed_best_effort_re_read_of_an_unstored_order_is_false(db_session, parcels):
    from backend.app.services.order_board_actions import _common

    assert await _common._best_effort_refresh(db_session, "nope", "SO-X") is False


def test_num_reads_garbage_as_zero():
    from backend.app.services.order_board_actions import _common

    assert (_common._num("abc"), _common._num([1]), _common._num(None), _common._num("2.5")) == (0.0, 0.0, 0.0, 2.5)


def test_to_box_skips_a_picklist_row_without_both_ids():
    from backend.app.services.order_board_actions import _common

    row = {"salesorder_id": "so1", "so_line_item_id": "l1", "line_item_id": "", "quantity_to_be_picked": 2}
    assert _common._to_box({"status": "open", "line_items": [row]}, "so1") == {}


async def _credit_ready(db, books, monkeypatch, *, advance=600, balance=1000, unused=900):
    """so1 with an invoice inv-1 (live balance ``balance``), ``advance`` of credit on the board and ``unused`` in Books."""
    handover_order(books, advance=advance)
    books.orders["so1"]["invoices"] = [{"invoice_id": "inv-1", "invoice_number": "FA-1", "status": "sent"}]
    await sync.run_pass(db)
    await sync.run_pass(db)
    books.log.clear()
    books.unused = [{"payment_id": "p1", "date": "2026-09-01", "unused_amount": unused}] if unused else []

    async def get_invoice(db, invoice_id):
        return {"invoice_id": invoice_id, "balance": balance}

    monkeypatch.setattr(zoho_service, "get_invoice", get_invoice)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cap", "amount"),
    [
        (None, 600),  # no cap: the advance
        (250, 250),  # below the advance
        (100.126, 100.13),  # rounded to the cent
        (9999, 600),  # above the advance
    ],
)
async def test_apply_credit_applies_the_smallest_of_balance_advance_and_cap(
    db_session, books, monkeypatch, cap, amount
):
    await _credit_ready(db_session, books, monkeypatch)
    assert await actions.apply_credit(db_session, "so1", "inv-1", cap=cap) == amount
    assert _calls(books, "apply_invoice_credits") == [("inv-1", [{"payment_id": "p1", "amount_applied": amount}])]
    [event] = [e for e in await events_of(db_session, "so1") if e.kind == "credit.applied"]
    assert event.detail == {"invoice": "FA-1", "amount": amount}


@pytest.mark.asyncio
async def test_apply_credit_cap_is_also_bounded_by_the_live_balance(db_session, books, monkeypatch):
    await _credit_ready(db_session, books, monkeypatch, balance=150)
    assert await actions.apply_credit(db_session, "so1", "inv-1") == 150
    assert _calls(books, "apply_invoice_credits") == [("inv-1", [{"payment_id": "p1", "amount_applied": 150}])]


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [0, 0.004])
async def test_apply_credit_with_a_cap_under_a_cent_is_refused_without_writing(db_session, books, monkeypatch, cap):
    await _credit_ready(db_session, books, monkeypatch)
    with pytest.raises(actions.OrderActionRefused) as refused:
        await actions.apply_credit(db_session, "so1", "inv-1", cap=cap)
    assert refused.value.args[0] == "no_credit"
    assert _calls(books, "apply_invoice_credits") == []
    assert [e for e in await events_of(db_session, "so1") if e.kind == "credit.applied"] == []


@pytest.mark.asyncio
async def test_apply_credit_that_applies_nothing_logs_no_event(db_session, books, monkeypatch):
    await _credit_ready(db_session, books, monkeypatch, unused=0)  # the board counts credit Books no longer holds
    assert await actions.apply_credit(db_session, "so1", "inv-1") == 0.0
    assert _calls(books, "apply_invoice_credits") == []
    assert [e for e in await events_of(db_session, "so1") if e.kind == "credit.applied"] == []


@pytest.mark.asyncio
async def test_apply_credit_to_an_unlisted_invoice_is_refused(db_session, books, monkeypatch):
    await _credit_ready(db_session, books, monkeypatch)
    with pytest.raises(actions.OrderActionRefused) as refused:
        await actions.apply_credit(db_session, "so1", "inv-9")
    assert refused.value.args[0] == "unknown_invoice"


@pytest.mark.asyncio
async def test_a_line_discount_on_a_whole_order_discount_refuses_but_item_level_is_accepted(db_session, lines_edit):
    doc = _edit_order()
    doc["discount_type"] = "entity_level"
    await _board(db_session, lines_edit, doc)
    edit = [{"line_id": "l1", "quantity": 2}, {"line_id": "l2", "quantity": 1, "discount": "10%"}]
    with pytest.raises(actions.OrderActionRefused, match="bad_discount"):
        await actions.edit_lines(db_session, "so1", VERSION, edit)
    assert "lines" not in lines_edit.bodies
    lines_edit.orders["so1"]["discount_type"] = "item_level"
    await actions.edit_lines(db_session, "so1", VERSION, edit)
    assert lines_edit.bodies["lines"]["discount_type"] == "item_level"


# --- A parcel delete whose picklist-down step failed after the package went --------------------------------------


def _shared(zoho):
    return _packed(zoho, qty=5, picked=5, parcels_=(("p1", 2), ("p2", 3)))


@pytest.mark.asyncio
async def test_a_shared_picklist_delete_writes_package_then_picklist_down(db_session, parcels):
    await _board(db_session, parcels, _shared(parcels))
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert _labels(parcels) == ["delete_package", "picklist"]
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 3
    assert await _marker_rows(db_session) == []


@pytest.mark.asyncio
async def test_retrying_a_delete_whose_picklist_step_failed_finishes_it(db_session, parcels):
    await _board(db_session, parcels, _shared(parcels))
    parcels.fail_step = "picklist"
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert _labels(parcels) == ["delete_package"] and "p1" not in parcels.packages
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 5
    assert await _marker_rows(db_session) == ["p1"]
    parcels.steps.clear()
    version = (await actions.package_content(db_session, "so1", "p2"))["version"]
    await actions.edit_parcel(db_session, "so1", "p1", version, {"l1": 2}, {})  # the same request again
    assert _labels(parcels) == ["picklist"]
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 3
    assert await _marker_rows(db_session) == []
    assert [e.kind for e in await events_of(db_session, "so1")] == ["package.edited"]  # logged once
    version = (await actions.package_content(db_session, "so1", "p2"))["version"]
    with pytest.raises(actions.OrderActionRefused, match="unknown_package"):  # nothing owed any more
        await actions.edit_parcel(db_session, "so1", "p1", version, {"l1": 2}, {})


@pytest.mark.asyncio
async def test_retrying_a_delete_whose_picklist_step_went_through_behind_a_timeout(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _shared(parcels))
    real = zoho_service.update_picklist
    _applied_then_fail(monkeypatch, "update_picklist", ZohoUnreachable)
    with pytest.raises(ZohoUnreachable):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 3
    monkeypatch.setattr(zoho_service, "update_picklist", real)
    parcels.steps.clear()
    version = (await actions.package_content(db_session, "so1", "p2"))["version"]
    await actions.edit_parcel(db_session, "so1", "p1", version, {"l1": 2}, {})
    assert parcels.steps == []  # Books already shows the step: not taken twice
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 3
    assert await _marker_rows(db_session) == []


@pytest.mark.asyncio
async def test_a_package_never_on_the_order_is_still_unknown_after_a_delete(db_session, parcels):
    await _board(db_session, parcels, _shared(parcels))
    with pytest.raises(actions.OrderActionRefused, match="unknown_package"):
        await actions.edit_parcel(db_session, "so1", "nope", VERSION, {"l1": 2}, {})
    assert parcels.steps == []


@pytest.mark.asyncio
async def test_a_lowering_marker_of_a_package_gone_from_books_does_not_resume_a_delete(db_session, parcels):
    await _board(db_session, parcels, _shared(parcels))
    parcels.fail_step = "picklist"
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    await zoho_service.delete_package(None, "p1")  # removed in Books by someone else
    parcels.steps.clear()
    with pytest.raises(actions.OrderActionRefused, match="unknown_package"):
        await actions.edit_parcel(db_session, "so1", "p1", parcels.orders["so1"]["last_modified_time"], {"l1": 1}, {})
    assert parcels.steps == []


def _quote_mirror_setup(monkeypatch, lines_edit, *, read_error=None, write_error=None):
    """An order on quote est1 whose quote read / write raises; returns the Books order reads made after the save."""
    monkeypatch.setattr(sync_common, "_rate_limited_until", 0.0)  # restored at teardown: no leak across tests
    doc = _edit_order()
    doc["estimate_id"] = "est1"
    quote_lines = [
        {"line_item_id": f"q-{raw['line_item_id']}", "item_id": raw["item_id"], "rate": raw["rate"], "quantity": 9}
        for raw in doc["line_items"]
        if raw.get("item_id")
    ]
    order_reads = []

    async def get_estimate(db, estimate_id):
        if read_error:
            raise read_error
        return {"is_inclusive_tax": True, "discount_type": "item_level", "line_items": quote_lines}

    async def update_estimate_lines(db, estimate_id, lines, **kw):
        raise write_error

    real_get = zoho_service.get_salesorder

    async def get_salesorder(db, salesorder_id):
        order_reads.append(salesorder_id)
        return await real_get(db, salesorder_id)

    monkeypatch.setattr(zoho_service, "get_estimate", get_estimate)
    monkeypatch.setattr(zoho_service, "update_estimate_lines", update_estimate_lines)
    monkeypatch.setattr(zoho_service, "get_salesorder", get_salesorder)
    return doc, order_reads


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["read", "write"])
async def test_a_throttled_quote_copy_opens_the_window_and_the_re_read_waits(
    db_session, lines_edit, monkeypatch, where
):
    errors = {"read_error": _rate_limited()} if where == "read" else {"write_error": _rate_limited()}
    doc, order_reads = _quote_mirror_setup(monkeypatch, lines_edit, **errors)
    await _board(db_session, lines_edit, doc)
    order_reads.clear()
    row = await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    assert row["_quote"] == "failed" and "lines" in lines_edit.bodies  # the order itself is saved
    _assert_window_open()
    assert order_reads == ["so1"]  # only the edit's own read before the save: none after, inside the back-off


@pytest.mark.asyncio
async def test_another_quote_copy_failure_leaves_the_window_closed(db_session, lines_edit, monkeypatch):
    doc, order_reads = _quote_mirror_setup(monkeypatch, lines_edit, write_error=ZohoUpstreamError("down"))
    await _board(db_session, lines_edit, doc)
    order_reads.clear()
    row = await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    assert row["_quote"] == "failed"
    assert sync_common._rate_limited_until == 0.0
    assert order_reads == ["so1", "so1"]  # the edit's own read, then the re-read after the save as before


# --- The retry of an owed parcel delete is not "out of date" when the delete itself moved the version ------------


@pytest.mark.asyncio
async def test_the_same_delete_request_with_its_stale_version_finishes_an_owed_picklist_step(db_session, parcels):
    await _board(db_session, parcels, _shared(parcels))
    parcels.fail_step = "picklist"
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert parcels.orders["so1"]["last_modified_time"] != VERSION  # the package delete moved it
    parcels.steps.clear()
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})  # same request, same stale version
    assert _labels(parcels) == ["picklist"]
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 3
    assert await _marker_rows(db_session) == []


@pytest.mark.asyncio
async def test_a_stale_version_on_a_non_empty_edit_of_a_gone_package_with_a_delete_marker_is_still_version(
    db_session, parcels
):
    await _board(db_session, parcels, _shared(parcels))
    parcels.fail_step = "picklist"
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    parcels.steps.clear()
    with pytest.raises(actions.OrderActionRefused, match="version"):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {"l1": 1})
    assert parcels.steps == [] and await _marker_rows(db_session) == ["p1"]


@pytest.mark.asyncio
async def test_a_current_version_non_empty_edit_of_a_gone_package_with_a_delete_marker_is_unknown_package(
    db_session, parcels
):
    await _board(db_session, parcels, _shared(parcels))
    parcels.fail_step = "picklist"
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    parcels.steps.clear()
    current = parcels.orders["so1"]["last_modified_time"]
    with pytest.raises(actions.OrderActionRefused, match="unknown_package"):
        await actions.edit_parcel(db_session, "so1", "p1", current, {"l1": 2}, {"l1": 1})
    assert parcels.steps == [] and await _marker_rows(db_session) == ["p1"]


@pytest.mark.asyncio
async def test_a_stale_version_on_a_gone_package_without_a_marker_is_still_version(db_session, parcels):
    await _board(db_session, parcels, _shared(parcels))
    await zoho_service.delete_package(None, "p1")  # gone, and no delete of ours owes anything
    parcels.steps.clear()
    with pytest.raises(actions.OrderActionRefused, match="version"):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert parcels.steps == []


@pytest.mark.asyncio
async def test_a_stale_version_on_an_ordinary_edit_is_still_version(db_session, parcels):
    await _board(db_session, parcels, _shared(parcels))
    with pytest.raises(actions.OrderActionRefused, match="version"):
        await actions.edit_parcel(db_session, "so1", "p1", "2026-01-01T00:00:00-1000", {"l1": 2}, {"l1": 1})
    assert parcels.steps == []


# --- A repeated parcel delete finishes whatever step is owed (user-approved 2026-12-15) --------------------------


def _other_parcel_goes_with_ours(monkeypatch):
    """Books drops parcel p2 right after our package delete, so the picklist has nothing packed left to re-read."""
    real = zoho_service.delete_package

    async def delete_both(db, package_id):
        await real(db, package_id)
        await real(db, "p2")

    monkeypatch.setattr(zoho_service, "delete_package", delete_both)
    return real


@pytest.mark.asyncio
async def test_a_delete_whose_package_step_timed_out_but_applied_is_finished_by_the_retry(
    db_session, parcels, monkeypatch
):
    await _board(db_session, parcels, _shared(parcels))
    real = zoho_service.delete_package
    _applied_then_fail(monkeypatch, "delete_package", ZohoUnreachable)
    with pytest.raises(ZohoUnreachable):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert _labels(parcels) == ["delete_package"] and "p1" not in parcels.packages
    assert await _marker_rows(db_session) == ["p1"]
    monkeypatch.setattr(zoho_service, "delete_package", real)
    parcels.steps.clear()
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert _labels(parcels) == ["picklist"]
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 3
    assert await _marker_rows(db_session) == []


@pytest.mark.asyncio
async def test_a_delete_whose_picklist_re_read_failed_is_finished_by_the_retry(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _shared(parcels))
    real_get, real_delete = zoho_service.get_picklist, zoho_service.delete_package
    armed = []

    async def delete_then_arm(db, package_id):
        await real_delete(db, package_id)
        armed.append(True)

    async def get_failing_once(db, picklist_id):
        if armed:
            armed.clear()
            raise ZohoUpstreamError("picklist read failed")
        return await real_get(db, picklist_id)

    monkeypatch.setattr(zoho_service, "delete_package", delete_then_arm)
    monkeypatch.setattr(zoho_service, "get_picklist", get_failing_once)
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert _labels(parcels) == ["delete_package"] and await _marker_rows(db_session) == ["p1"]
    parcels.steps.clear()
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert _labels(parcels) == ["picklist"]
    assert parcels.picklists["pl1"]["line_items"][0]["quantity_picked"] == 3
    assert await _marker_rows(db_session) == []


@pytest.mark.asyncio
async def test_a_retried_delete_with_nothing_packed_left_deletes_the_picklist(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _shared(parcels))
    _other_parcel_goes_with_ours(monkeypatch)
    parcels.fail_step = "delete_picklist"
    with pytest.raises(ZohoUpstreamError):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert _labels(parcels) == ["delete_package", "delete_package"] and "pl1" in parcels.picklists
    assert await _marker_rows(db_session) == ["p1"]
    parcels.steps.clear()
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert parcels.steps == [("delete_picklist", "pl1")]  # not lowered to zero with update_picklist
    assert "pl1" not in parcels.picklists
    assert await _marker_rows(db_session) == []


@pytest.mark.asyncio
async def test_a_retried_delete_whose_picklist_is_already_gone_writes_nothing(db_session, parcels, monkeypatch):
    await _board(db_session, parcels, _shared(parcels))
    _other_parcel_goes_with_ours(monkeypatch)
    _applied_then_fail(monkeypatch, "delete_picklist", ZohoUnreachable)
    with pytest.raises(ZohoUnreachable):
        await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert "pl1" not in parcels.picklists and await _marker_rows(db_session) == ["p1"]
    parcels.steps.clear()
    await actions.edit_parcel(db_session, "so1", "p1", VERSION, {"l1": 2}, {})
    assert parcels.steps == []
    assert await _marker_rows(db_session) == []


def _twin_quote_setup(monkeypatch, lines_edit, *, twin):
    """An order on quote est1; with twin=True its l2 carries the same item as l1. Returns (doc, Books calls)."""
    doc = _edit_order()
    doc["estimate_id"] = "est1"
    if twin:
        doc["line_items"][1]["item_id"] = doc["line_items"][0]["item_id"]
    quote_lines = [
        {"line_item_id": "q-A", "item_id": doc["line_items"][0]["item_id"], "rate": 1000, "quantity": 9},
        {"line_item_id": "q-C", "item_id": "C", "rate": 1000, "quantity": 9},
    ]
    calls = []

    async def get_estimate(db, estimate_id):
        calls.append(("get_estimate", estimate_id))
        return {"is_inclusive_tax": True, "discount_type": "item_level", "line_items": quote_lines}

    async def update_estimate_lines(db, estimate_id, lines, **kw):
        calls.append(("update_estimate_lines", estimate_id, lines))

    monkeypatch.setattr(zoho_service, "get_estimate", get_estimate)
    monkeypatch.setattr(zoho_service, "update_estimate_lines", update_estimate_lines)
    return doc, calls


@pytest.mark.asyncio
async def test_an_order_with_one_item_on_two_lines_saves_but_skips_the_quote(db_session, lines_edit, monkeypatch):
    doc, calls = _twin_quote_setup(monkeypatch, lines_edit, twin=True)
    await _board(db_session, lines_edit, doc)
    row = await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    assert row["_quote"] == "skipped"
    assert "lines" in lines_edit.bodies  # the order itself is saved
    assert not [c for c in calls if c[0] == "update_estimate_lines"]  # the quote is not rewritten
    assert (await events_of(db_session, "so1"))[0].detail["quote"] == "skipped"


@pytest.mark.asyncio
async def test_the_same_order_with_distinct_items_still_updates_the_quote(db_session, lines_edit, monkeypatch):
    doc, calls = _twin_quote_setup(monkeypatch, lines_edit, twin=False)
    await _board(db_session, lines_edit, doc)
    row = await actions.edit_lines(
        db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 3}, {"line_id": "l2", "quantity": 1}]
    )
    assert row["_quote"] == "updated"
    assert calls[-1] == (
        "update_estimate_lines",
        "est1",
        [
            {"line_item_id": "q-A", "item_id": "A", "rate": 1000, "quantity": 3, "discount": 0},
            {"line_item_id": "q-C", "item_id": "C", "rate": 1000, "quantity": 1, "discount": 0},
        ],
    )


@pytest.mark.asyncio
async def test_saving_unchanged_lines_of_a_repeated_item_order_is_nothing_changed(db_session, lines_edit, monkeypatch):
    doc, calls = _twin_quote_setup(monkeypatch, lines_edit, twin=True)
    await _board(db_session, lines_edit, doc)
    with pytest.raises(actions.OrderActionRefused, match="nothing_changed"):  # the quote copy is skipped, not a retry
        await actions.edit_lines(
            db_session, "so1", VERSION, [{"line_id": "l1", "quantity": 2}, {"line_id": "l2", "quantity": 1}]
        )
    assert "lines" not in lines_edit.bodies and not [c for c in calls if c[0] == "update_estimate_lines"]
