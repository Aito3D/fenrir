"""Scheduler fixes from the 2026-11-28 queue audit.

Each test pins one fix: a deferred "Any <model>" job goes back to the pool,
keep-warm only hands over beds of launched jobs, an aborted dispatch takes its
End G-code flag back, an unpicked cross-model job keeps its own columns, and
an unreadable stored mapping is recomputed.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, update

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services import print_dispatch_context
from backend.app.services.print_scheduler import PrintScheduler, _ModelCandidate
from backend.tests.unit.test_scheduler_concurrent_dispatch import (  # noqa: F401 - fixture
    _scheduler_ctx,
    _UploadRecorder,
    farm,
)

SCHED = "backend.app.services.print_scheduler"


@pytest.mark.asyncio
async def test_a_model_job_the_upload_pool_defers_goes_back_to_the_pool(farm):  # noqa: F811
    """Pinned to the printer it was matched to, it waited there while siblings idled."""
    ctx = await farm(2, max_concurrent=1)
    async with ctx.session_maker() as db:
        await db.execute(update(PrintQueueItem).values(printer_id=None, target_model="A1"))
        await db.commit()
    upload = _UploadRecorder(hold=True)

    async with _scheduler_ctx(ctx, upload) as scheduler:
        await scheduler.check_queue()
        assert len(scheduler._inflight) == 1
        launched = next(iter(scheduler._inflight))
        upload.release()
        for task, _pid in list(scheduler._inflight.values()):
            await task

    async with ctx.session_maker() as db:
        rows = {r.id: r for r in (await db.execute(select(PrintQueueItem))).scalars()}
    deferred = next(r for iid, r in rows.items() if iid != launched)
    assert (deferred.status, deferred.printer_id) == ("pending", None)


@pytest.mark.asyncio
async def test_the_busy_printer_guard_releases_a_model_job(farm):  # noqa: F811
    """The #2598 deferral hands a model-matched job back, like the plate-changer guard."""
    ctx = await farm(1)
    async with ctx.session_maker() as db:
        await db.execute(update(PrintQueueItem).values(target_model="A1"))
        await db.commit()
        item = (await db.execute(select(PrintQueueItem))).scalar_one()

    async with _scheduler_ctx(ctx, _UploadRecorder()) as scheduler:
        with patch(f"{SCHED}.printer_manager.get_status", MagicMock(return_value=SimpleNamespace(state="RUNNING"))):
            await scheduler._dispatch_one(item.id, item.printer_id)

    async with ctx.session_maker() as db:
        row = await db.get(PrintQueueItem, item.id)
    assert (row.status, row.printer_id) == ("pending", None)


@pytest.mark.asyncio
async def test_keep_warm_only_hands_over_beds_of_launched_jobs(farm):  # noqa: F811
    """A deferred job's bed would go to a preheat pin nothing ever unwinds."""
    ctx = await farm(3, max_concurrent=1)
    seen: list[list[int]] = []

    async def keep_warm(_db, _items, dispatch_ids, *_args):
        seen.append(list(dispatch_ids))

    async with _scheduler_ctx(ctx, _UploadRecorder()) as scheduler:
        with patch.object(scheduler, "_apply_keep_warm", keep_warm):
            await scheduler.check_queue()
        launched = list(scheduler._inflight)
        for task, _pid in list(scheduler._inflight.values()):
            await task

    assert seen == [launched]
    assert len(launched) == 1


def test_an_aborted_dispatch_takes_its_end_gcode_flag_back():
    print_dispatch_context.clear(7)
    print_dispatch_context.mark_pending(7)
    print_dispatch_context.discard_pending(7)
    assert print_dispatch_context.adopt(7) is False


@pytest.mark.asyncio
async def test_dispatch_one_discards_the_flag_when_the_start_is_not_confirmed():
    scheduler = PrintScheduler()
    print_dispatch_context.clear(7)
    item = SimpleNamespace(id=11, printer_id=7)

    async def start_print(_db, it):
        print_dispatch_context.mark_pending(7)
        scheduler._unconfirmed_end_gcode[it.id] = 7
        raise RuntimeError("upload failed")

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.get = AsyncMock(return_value=item)
    with (
        patch(f"{SCHED}.async_session", MagicMock(return_value=session)),
        patch.object(scheduler, "_claim_for_dispatch", AsyncMock(return_value=True)),
        patch.object(scheduler, "_claimed_scope_violation", AsyncMock(return_value=None)),
        patch.object(scheduler, "_start_print", start_print),
        patch.object(scheduler, "_release_unconfirmed_budget_reservation", AsyncMock()),
        patch.object(scheduler, "_clear_dispatch_claim", AsyncMock()),
        pytest.raises(RuntimeError),
    ):
        await scheduler._dispatch_one(11, 7)
    assert scheduler._unconfirmed_end_gcode == {}
    assert print_dispatch_context.adopt(7) is False


@pytest.mark.asyncio
async def test_an_unreadable_stored_mapping_is_recomputed():
    """It used to be trusted as it stood, and "Print anyway" kept it outright."""
    scheduler = PrintScheduler()
    item = SimpleNamespace(id=1, ams_mapping="{not json", skip_filament_check=True)
    recompute = AsyncMock(return_value=[2])
    with (
        patch.object(scheduler, "_mapping_uses_blocked_tray", AsyncMock(return_value=False)),
        patch.object(scheduler, "_compute_ams_mapping_for_printer", recompute),
    ):
        assert await scheduler._settle_ams_mapping(AsyncMock(), 1, item) is None
    recompute.assert_awaited_once()
    assert item.ams_mapping == "[2]"


def test_variant_columns_cover_what_resolve_variant_writes():
    """The restore after an unpicked cross-model probe must undo every column."""
    from backend.app.services.print_scheduler import _VARIANT_COLUMNS

    variant = SimpleNamespace(
        library_file_id=2,
        library_file="f",
        target_model="P1S",
        plate_id=3,
        ams_mapping="[1]",
        nozzle_mapping=None,
        nozzle_rack_choice=None,
        filament_overrides=None,
        required_filament_types=None,
        clears_plate=True,
        print_time_seconds=60,
    )
    item = SimpleNamespace(**{name: f"orig-{name}" for name in _VARIANT_COLUMNS})
    before = vars(item).copy()
    PrintScheduler()._resolve_variant(
        item,
        _ModelCandidate(
            target_model="P1S",
            sliced_for="P1S",
            required_filament_types=None,
            filament_overrides=None,
            variant=variant,
        ),
    )
    assert set(vars(item)) == set(_VARIANT_COLUMNS), "resolve_variant wrote a column the restore misses"
    for name, value in before.items():
        setattr(item, name, value)
    assert vars(item) == before
