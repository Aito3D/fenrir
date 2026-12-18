"""Duplicate queued and printing jobs (#3441).

POST /queue/duplicate clones each job the way an order's remaining runs are
cloned, so a copy keeps what the queue response cannot carry (its project, an
H2C rack pick, a virtual printer job's slicer mapping) and an "any printer of
a model" copy leaves the original's printer-specific answers behind.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from backend.app.core import database as _database_module
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.project import Project
from backend.app.services.print_scheduler import _sjf_print_time_sql
from backend.tests.integration import test_queue_review_1620 as review

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _item(db_session, **fields) -> PrintQueueItem:
    item = PrintQueueItem(**{"status": "pending", "position": 1, **fields})
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


async def _library_file(db_session, filename: str) -> LibraryFile:
    library_file = LibraryFile(filename=filename, file_path=f"library/files/{filename}", file_type="3mf", file_size=1)
    db_session.add(library_file)
    await db_session.commit()
    await db_session.refresh(library_file)
    return library_file


async def _load(item_id: int) -> PrintQueueItem:
    async with _database_module.async_session() as session:
        return (await session.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()


async def _duplicate(async_client, item_ids: list[int], headers: dict | None = None):
    response = await async_client.post("/api/v1/queue/duplicate", json={"item_ids": item_ids}, headers=headers or {})
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_copy_keeps_the_job_and_starts_a_new_run(async_client, db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    project = Project(name="Order 42")
    db_session.add(project)
    await db_session.commit()
    other = await _item(db_session, printer_id=printer.id, archive_id=archive.id, position=7)
    original = await _item(
        db_session,
        printer_id=printer.id,
        archive_id=archive.id,
        project_id=project.id,
        plate_id=2,
        ams_mapping="[4, -1]",
        slicer_ams_mapping="[4]",
        nozzle_rack_choice='{"1": 3}',
        skip_filament_check=True,
        timelapse=True,
        manual_start=True,
        scheduled_time=datetime.now() + timedelta(days=1),
        status="printing",
    )

    body = await _duplicate(async_client, [original.id])

    assert body["skipped_count"] == 0
    (copy_id,) = body["created_ids"]
    copy = await _load(copy_id)
    assert copy.id != original.id
    assert (copy.status, copy.position) == ("pending", other.position + 1)
    assert (copy.printer_id, copy.archive_id, copy.plate_id) == (printer.id, archive.id, 2)
    # Not in the queue response, so a copy made in the browser lost them.
    assert copy.project_id == project.id
    assert copy.slicer_ams_mapping == "[4]"
    assert copy.nozzle_rack_choice == '{"1": 3}'
    # The same printer, so its tray pick and "Print Anyway" still apply.
    assert (copy.ams_mapping, copy.skip_filament_check) == ("[4, -1]", True)
    assert (copy.timelapse, copy.manual_start) == (True, True)
    assert copy.scheduled_time is None


async def test_an_any_model_copy_leaves_the_picked_printer_behind(
    async_client, db_session, printer_factory, archive_factory
):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    original = await _item(
        db_session,
        printer_id=printer.id,
        target_model="X1C",
        archive_id=archive.id,
        ams_mapping="[2]",
        skip_filament_check=True,
        status="printing",
    )

    (copy_id,) = (await _duplicate(async_client, [original.id]))["created_ids"]

    copy = await _load(copy_id)
    assert (copy.printer_id, copy.target_model) == (None, "X1C")
    # Worked out for the printer the original runs on.
    assert (copy.ams_mapping, copy.skip_filament_check) == (None, False)


async def test_a_copy_is_not_one_of_the_orders_runs(async_client, db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    order = await async_client.post(
        "/api/v1/queue/batches",
        json={"name": "Order", "archive_id": archive.id, "plates": [{"plate_id": 1, "quantity_target": 1}]},
    )
    original = await _item(db_session, printer_id=printer.id, archive_id=archive.id, batch_id=order.json()["id"])

    (copy_id,) = (await _duplicate(async_client, [original.id]))["created_ids"]

    assert (await _load(copy_id)).batch_id is None


async def test_a_scheduler_hold_is_not_copied(async_client, db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    short = await _item(
        db_session, printer_id=printer.id, archive_id=archive.id, manual_start=True, filament_short=True
    )
    unmatched = await _item(
        db_session, printer_id=printer.id, archive_id=archive.id, manual_start=True, waiting_reason="Needs PLA Red"
    )
    staged = await _item(db_session, printer_id=printer.id, archive_id=archive.id, manual_start=True)

    created = (await _duplicate(async_client, [short.id, unmatched.id, staged.id]))["created_ids"]

    # Staged by the scheduler, a copy would wait for good (#3137); the user's
    # own "wait for manual start" is theirs to keep.
    assert [(await _load(i)).manual_start for i in created] == [False, False, True]


async def test_cross_model_candidates_are_copied(async_client, db_session):
    first = await _library_file(db_session, "a.gcode.3mf")
    second = await _library_file(db_session, "b.gcode.3mf")
    original = await _item(db_session, target_model="X1C")
    db_session.add_all(
        [
            PrintQueueVariant(queue_item_id=original.id, library_file_id=first.id, target_model="X1C", position=0),
            PrintQueueVariant(queue_item_id=original.id, library_file_id=second.id, target_model="H2D", position=1),
        ]
    )
    await db_session.commit()

    (copy_id,) = (await _duplicate(async_client, [original.id]))["created_ids"]

    async with _database_module.async_session() as session:
        variants = (
            (
                await session.execute(
                    select(PrintQueueVariant)
                    .where(PrintQueueVariant.queue_item_id == copy_id)
                    .order_by(PrintQueueVariant.position)
                )
            )
            .scalars()
            .all()
        )
    assert [(v.library_file_id, v.target_model) for v in variants] == [(first.id, "X1C"), (second.id, "H2D")]


@pytest.mark.parametrize("taken", [True, False], ids=["printing", "waiting"])
async def test_a_copy_of_a_job_with_alternatives_orders_by_its_shortest_version(
    async_client, db_session, printer_factory, taken
):
    """The original carries 1200: the time of the version its printer took
    (#671), or, waiting, a version an older scheduler checked last. The copy
    waits for any printer, so Shortest Job First orders it by its shortest
    version, as a newly queued job."""
    printer = await printer_factory(model="H2D")
    first = await _library_file(db_session, "a.gcode.3mf")
    second = await _library_file(db_session, "b.gcode.3mf")
    original = await _item(
        db_session,
        printer_id=printer.id if taken else None,
        target_model="H2D",
        library_file_id=second.id,
        print_time_seconds=1200,
        status="printing" if taken else "pending",
    )
    db_session.add_all(
        [
            PrintQueueVariant(
                queue_item_id=original.id,
                library_file_id=first.id,
                target_model="X1C",
                position=0,
                print_time_seconds=900,
            ),
            PrintQueueVariant(
                queue_item_id=original.id,
                library_file_id=second.id,
                target_model="H2D",
                position=1,
                print_time_seconds=1200,
            ),
        ]
    )
    await db_session.commit()

    (copy_id,) = (await _duplicate(async_client, [original.id]))["created_ids"]

    copy = await _load(copy_id)
    assert copy.printer_id is None
    async with _database_module.async_session() as session:
        sjf_time = (
            await session.execute(select(_sjf_print_time_sql()).where(PrintQueueItem.id == copy_id))
        ).scalar_one()
    assert sjf_time == 900


async def test_jobs_that_cannot_be_copied_are_skipped(async_client, db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    upload = await _library_file(db_session, "card.gcode.3mf")
    queued = await _item(db_session, printer_id=printer.id, archive_id=archive.id)
    # A printer-card upload: its file is deleted when the original dispatches (#2819).
    card_upload = await _item(
        db_session, printer_id=printer.id, library_file_id=upload.id, cleanup_library_after_dispatch=True
    )
    finished_upload = await _item(
        db_session,
        printer_id=printer.id,
        library_file_id=upload.id,
        cleanup_library_after_dispatch=True,
        status="failed",
    )

    body = await _duplicate(async_client, [finished_upload.id, queued.id, card_upload.id, 999999, queued.id])

    assert len(body["created_ids"]) == 1
    assert body["skipped_count"] == 3


async def test_only_jobs_the_caller_may_see_and_queue(async_client, printer_factory, archive_factory):
    printer = await printer_factory(name="Lab")
    archive = await archive_factory(printer.id)
    admin = await review._admin_token(async_client)
    student, _ = await review._user(async_client, admin, "student", review.STUDENT)
    other, _ = await review._user(async_client, admin, "other", review.STUDENT)
    mine = await review._queue(async_client, review._auth(student), printer.id, archive.id)
    theirs = await review._queue(async_client, review._auth(other), printer.id, archive.id)

    body = await _duplicate(async_client, [mine["id"], theirs["id"]], review._auth(student))

    assert body["skipped_count"] == 1
    (copy_id,) = body["created_ids"]
    copy = await _load(copy_id)
    assert copy.created_by_id == (await _load(mine["id"])).created_by_id


async def test_a_copy_by_someone_who_needs_review_waits_for_it(async_client, printer_factory, archive_factory):
    printer = await printer_factory(name="Lab")
    archive = await archive_factory(printer.id)
    admin = await review._admin_token(async_client)
    student, _ = await review._user(async_client, admin, "student", review.STUDENT)
    # A job the student may start (say staff released it): their copy still waits.
    mine = await review._queue(async_client, review._auth(student), printer.id, archive.id)
    async with _database_module.async_session() as session:
        item = await session.get(PrintQueueItem, mine["id"])
        item.manual_start = False
        await session.commit()

    (copy_id,) = (await _duplicate(async_client, [mine["id"]], review._auth(student)))["created_ids"]

    assert await review._manual_start(copy_id) is True


async def test_duplicating_needs_queue_create(async_client, printer_factory, archive_factory):
    printer = await printer_factory(name="Lab")
    archive = await archive_factory(printer.id)
    admin = await review._admin_token(async_client)
    viewer, _ = await review._user(async_client, admin, "viewer", [p for p in review.STUDENT if p != "queue:create"])
    item = await review._queue(async_client, review._auth(admin), printer.id, archive.id)

    response = await async_client.post(
        "/api/v1/queue/duplicate", json={"item_ids": [item["id"]]}, headers=review._auth(viewer)
    )

    assert response.status_code == 403


async def _count_items() -> int:
    async with _database_module.async_session() as session:
        return len((await session.execute(select(PrintQueueItem.id))).scalars().all())


async def _assert_refused_without_a_copy(async_client, item_id: int, headers: dict | None = None):
    before = await _count_items()
    body = await _duplicate(async_client, [item_id], headers)
    assert body == {"created_ids": [], "skipped_count": 1}
    assert await _count_items() == before


async def test_a_job_on_a_printer_outside_the_callers_scope_is_not_copied(
    async_client, db_session, printer_factory, archive_factory
):
    from backend.tests.integration.test_projects_batches_scope import _member

    mine, other = await printer_factory(name="Mine"), await printer_factory(name="Other")
    archive = await archive_factory(other.id)
    item = await _item(db_session, printer_id=other.id, archive_id=archive.id)
    headers, _admin = await _member(async_client, [mine.id])

    await _assert_refused_without_a_copy(async_client, item.id, headers)


async def test_a_job_whose_archive_is_gone_is_not_copied(async_client, db_session, printer_factory):
    printer = await printer_factory()
    item = await _item(db_session, printer_id=printer.id, archive_id=999999)

    await _assert_refused_without_a_copy(async_client, item.id)


async def test_a_job_whose_archive_is_deleted_is_not_copied(async_client, db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id, deleted_at=datetime.now())
    item = await _item(db_session, printer_id=printer.id, archive_id=archive.id)

    await _assert_refused_without_a_copy(async_client, item.id)


async def test_a_job_with_a_deleted_library_file_is_not_copied(async_client, db_session, printer_factory):
    printer = await printer_factory()
    library_file = await _library_file(db_session, "trashed.3mf")
    library_file.deleted_at = datetime.now()
    await db_session.commit()
    item = await _item(db_session, printer_id=printer.id, library_file_id=library_file.id)

    await _assert_refused_without_a_copy(async_client, item.id)


@pytest.mark.parametrize("missing", ["archives:read_all", "archives:reprint_all"])
async def test_a_job_whose_archive_the_caller_cannot_queue_is_not_copied(
    async_client, db_session, printer_factory, archive_factory, missing
):
    printer = await printer_factory(name="Lab")
    archive = await archive_factory(printer.id)
    admin = await review._admin_token(async_client)
    student, student_id = await review._user(
        async_client, admin, "student", [p for p in review.STUDENT if p != missing]
    )
    item = await _item(db_session, printer_id=printer.id, archive_id=archive.id, created_by_id=student_id)

    await _assert_refused_without_a_copy(async_client, item.id, review._auth(student))


# Fenrir: a copy of a job linked to an Aito task credits that task, so it needs aito:read
# (user-approved behavior change, T-027).
async def _link_aito_task(item_id: int, task_id: int | None) -> None:
    async with _database_module.async_session() as session:
        (await session.get(PrintQueueItem, item_id)).aito_task_id = task_id
        await session.commit()


async def _aito_duplicate(async_client, printer_factory, archive_factory, permissions, *, task_id=7):
    printer = await printer_factory(name="Lab")
    archive = await archive_factory(printer.id)
    admin = await review._admin_token(async_client)
    user, _ = await review._user(async_client, admin, "worker", permissions)
    item = await review._queue(async_client, review._auth(user), printer.id, archive.id)
    await _link_aito_task(item["id"], task_id)
    return await _duplicate(async_client, [item["id"]], review._auth(user))


async def test_a_job_linked_to_an_aito_task_is_not_copied_without_aito_read(
    async_client, printer_factory, archive_factory
):
    body = await _aito_duplicate(async_client, printer_factory, archive_factory, review.STUDENT)
    assert body == {"created_ids": [], "skipped_count": 1}


async def test_a_job_linked_to_an_aito_task_is_copied_with_aito_read(async_client, printer_factory, archive_factory):
    body = await _aito_duplicate(async_client, printer_factory, archive_factory, [*review.STUDENT, "aito:read"])
    assert body["skipped_count"] == 0
    (copy_id,) = body["created_ids"]
    assert (await _load(copy_id)).aito_task_id == 7


async def test_a_job_without_an_aito_task_is_copied_without_aito_read(async_client, printer_factory, archive_factory):
    body = await _aito_duplicate(async_client, printer_factory, archive_factory, review.STUDENT, task_id=None)
    assert body["skipped_count"] == 0
    assert len(body["created_ids"]) == 1


async def test_a_job_linked_to_an_aito_task_is_copied_with_auth_off(async_client, db_session, printer_factory):
    printer = await printer_factory()
    original = await _item(
        db_session, printer_id=printer.id, library_file_id=(await _library_file(db_session, "a.3mf")).id, aito_task_id=7
    )
    body = await _duplicate(async_client, [original.id])
    assert body["skipped_count"] == 0
    assert (await _load(body["created_ids"][0])).aito_task_id == 7
