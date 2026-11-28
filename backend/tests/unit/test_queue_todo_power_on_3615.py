"""Smart-plug power-ons and the "To do" list: failed ones are listed, a wake keeps the filament entry (#3615)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.queue_todo import FilamentHold, TodoFilament
from backend.tests.unit.test_monitor_only_plugs_3583 import _add_typed_plug
from backend.tests.unit.test_scheduler_class_target_smart_plug_2786 import (  # noqa: F401 - fixture
    _add_item,
    _add_plug,
    _external,
    _get_item,
    _run,
    _woken_printer_ids,
    queue_db,
)


@pytest.mark.asyncio
async def test_pinned_power_on_failure_is_recorded_per_pass(queue_db):
    scheduler = PrintScheduler()
    await _add_typed_plug(queue_db, 1, "rest")
    item_id = await _add_item(queue_db, printer_id=1)

    await _run(queue_db, scheduler, power_on=AsyncMock(return_value=False))

    assert "could not power it on" in ((await _get_item(queue_db, item_id)).waiting_reason or "")
    assert scheduler.power_on_failed_printers() == {1}

    # Inside the cool-off the plug is not tried again (#2786).
    retry = await _run(queue_db, scheduler, power_on=AsyncMock(return_value=True))
    retry.assert_not_awaited()
    assert scheduler.power_on_failed_printers() == {1}

    # Once it is over the printer powers on: the record is swapped out.
    scheduler._wake_failures.clear()
    await _run(queue_db, scheduler, power_on=AsyncMock(return_value=True))
    assert 1 not in scheduler.power_on_failed_printers()


@pytest.mark.asyncio
async def test_a_pinned_printer_just_powered_on_is_not_dispatched_to_in_the_same_pass(queue_db):
    """Its AMS has not reported yet, so a mapping built now would be empty."""
    scheduler = PrintScheduler()
    await _add_typed_plug(queue_db, 1, "rest")
    item_id = await _add_item(queue_db, printer_id=1)
    launched = MagicMock()

    with patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)):
        power_on = await _run(queue_db, scheduler, power_on=AsyncMock(return_value=True), launched=launched)

    power_on.assert_awaited_once()
    launched.assert_not_called()
    assert (await _get_item(queue_db, item_id)).status == "pending"


@pytest.mark.asyncio
async def test_a_wake_keeps_the_filament_wait_on_the_other_printers(queue_db):
    """The pass that switches a printer on ends early for the job; its entry must not vanish for it."""
    scheduler = PrintScheduler()
    await _add_plug(queue_db, 1)
    await _add_plug(queue_db, 2)
    item_id = await _add_item(queue_db, target_model="X1C", required_filament_types=["PETG"])
    # Printer 1 last reported PLA only, so it is not woken; printer 2 is.
    statuses = {1: _external("PLA", "FFFFFFFF"), 2: _external("PETG", "FFFFFFFF")}

    power_on = await _run(queue_db, scheduler, power_on=AsyncMock(return_value=True), statuses=statuses)

    assert _woken_printer_ids(power_on) == [2]
    assert scheduler.filament_holds_snapshot() == {
        item_id: [FilamentHold(item_id, 1, "X1C", (TodoFilament("PETG", ""),))]
    }
