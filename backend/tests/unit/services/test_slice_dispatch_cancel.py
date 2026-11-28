"""A slice job cancelled before its task ever ran must not stay pending forever."""

from __future__ import annotations

import asyncio

import pytest

from backend.app.services.slice_dispatch import SliceDispatchService


@pytest.mark.asyncio
async def test_cancel_before_first_step_fails_the_job_and_forgets_the_task():
    dispatcher = SliceDispatchService()

    async def runner(job_id: int) -> dict:
        raise AssertionError("never runs")

    job = await dispatcher.enqueue(kind="library_file", source_id=1, source_name="x.stl", run=runner)
    dispatcher.cancel(job.id)  # before the event loop has started the task
    for _ in range(3):
        await asyncio.sleep(0)

    assert (job.status, job.error_status, job.error_detail) == ("failed", 499, "Cancelled")
    assert job.completed_at is not None
    assert dispatcher._tasks == {}
