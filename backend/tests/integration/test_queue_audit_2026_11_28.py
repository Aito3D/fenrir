"""Queue audit 2026-11-28: batch PATCH can't change status, reorder takes queue:reorder
and validates positions, PATCH item recomputes the model job's filament types."""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient

from backend.app.models.print_batch import PrintBatch
from backend.app.models.print_queue import PrintQueueItem
from backend.tests.integration.test_printer_scope_1727 import TEAM_PERMISSIONS, _admin_token, _auth, _group, _user

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def test_batch_patch_ignores_status(async_client: AsyncClient, db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    batch = PrintBatch(name="order", archive_id=archive.id, quantity=1, status="active")
    db_session.add(batch)
    await db_session.flush()
    db_session.add(PrintQueueItem(printer_id=printer.id, archive_id=archive.id, batch_id=batch.id, status="pending"))
    await db_session.commit()

    response = await async_client.patch(f"/api/v1/queue/batches/{batch.id}", json={"status": "cancelled"})

    assert response.status_code == 200
    assert response.json()["status"] == "active"
    assert response.json()["pending_count"] == 1


async def test_reorder_needs_queue_reorder_not_update_all(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    first = PrintQueueItem(printer_id=printer.id, archive_id=archive.id, status="pending", position=1)
    second = PrintQueueItem(printer_id=printer.id, archive_id=archive.id, status="pending", position=2)
    db_session.add_all([first, second])
    await db_session.commit()

    admin = await _admin_token(async_client)
    perms = await _group(async_client, admin, "reorderers", permissions=[*TEAM_PERMISSIONS, "queue:reorder"])
    member = _auth((await _user(async_client, admin, "reorderer", [perms]))[0])
    body = {"items": [{"id": first.id, "position": 2}, {"id": second.id, "position": 1}]}

    response = await async_client.post("/api/v1/queue/reorder", headers=member, json=body)

    assert response.status_code == 200, response.text
    await db_session.refresh(first)
    await db_session.refresh(second)
    assert (first.position, second.position) == (2, 1)


async def test_reorder_rejects_non_positive_positions(async_client: AsyncClient):
    response = await async_client.post("/api/v1/queue/reorder", json={"items": [{"id": 1, "position": 0}]})
    assert response.status_code == 422


async def test_patch_overrides_recompute_model_filament_types(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)  # file not on disk: types come from overrides only
    item = PrintQueueItem(
        target_model="X1C",
        archive_id=archive.id,
        status="pending",
        position=1,
        required_filament_types=json.dumps(["PLA"]),
    )
    db_session.add(item)
    await db_session.commit()

    response = await async_client.patch(
        f"/api/v1/queue/{item.id}", json={"filament_overrides": [{"slot_id": 1, "type": "PETG", "color": "#000000"}]}
    )

    assert response.status_code == 200, response.text
    assert response.json()["required_filament_types"] == ["PETG"]
