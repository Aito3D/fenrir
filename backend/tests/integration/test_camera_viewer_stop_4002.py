"""A viewer's /camera/stop ends its own stream from the server side (#4002).

Safari keeps an MJPEG <img> connection open after the viewer unmounts, until the
tab closes, so the server never sees that viewer leave. The frontend sends a
viewer id on both its stream and its stop; the stop ends that viewer's streams,
and only those.

Fenrir serves a built-in camera through SharedStreamHub (one producer per
printer, one viewer generator per request), not upstream's broadcaster, so the
producer and the hub viewer are faked here and the tests cover the hub path.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.api.routes import camera
from backend.app.core.auth import StreamOpener
from backend.app.models.printer import Printer

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _endless_viewer():
    while True:
        yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8f\xff\xd9\r\n"
        await asyncio.sleep(0.01)


@pytest.fixture
def hub():
    async def _ensure_producer(*_args, **_kwargs):
        return MagicMock()

    with (
        patch.object(camera, "_ensure_producer", _ensure_producer),
        patch.object(camera._hub, "make_viewer", lambda _entry, _fps: _endless_viewer()),
    ):
        yield


@pytest.fixture
async def printers(async_client, db_session) -> list[int]:  # noqa: ARG001 - points the session factory at the test DB
    rows = [
        Printer(
            name=f"P2S-{n}", serial_number=f"CAM-4002-{n}", ip_address=f"192.0.2.8{n}", access_code="x", model="P2S"
        )
        for n in (1, 2)
    ]
    db_session.add_all(rows)
    await db_session.commit()
    return [row.id for row in rows]


def _connected() -> MagicMock:
    """A client that never reports leaving: Safari's open <img> connection."""
    request = MagicMock()
    request.is_disconnected = AsyncMock(return_value=False)
    return request


async def _open(printer_id: int, viewer: str | None):
    response = await camera.camera_stream(
        printer_id, _connected(), fps=5, opener=StreamOpener(auth_on=False), viewer=viewer
    )
    stream = response.body_iterator
    await asyncio.wait_for(anext(stream), 2)
    return stream


async def _ended(stream) -> bool:
    try:
        for _ in range(200):
            await asyncio.wait_for(anext(stream), 2)
    except StopAsyncIteration:
        return True
    return False


async def test_a_viewers_stop_ends_its_stream(hub, printers):
    overlay = await _open(printers[0], "overlay-1")

    await camera.stop_camera_stream(printers[0], _=None, viewer="overlay-1")

    assert await _ended(overlay)
    assert not camera._viewer_stops


async def test_another_viewer_keeps_watching(hub, printers):
    overlay = await _open(printers[0], "overlay-1")
    tile = await _open(printers[0], "tile-2")

    await camera.stop_camera_stream(printers[0], _=None, viewer="overlay-1")

    assert await _ended(overlay)
    assert await asyncio.wait_for(anext(tile), 2)
    assert set(camera._viewer_stops) == {(printers[0], "tile-2")}
    await tile.aclose()
    assert not camera._viewer_stops


async def test_reopened_streams_of_one_viewer_all_end(hub, printers):
    """Every reconnect of a Safari viewer left one more connection behind."""
    first = await _open(printers[0], "overlay-1")
    second = await _open(printers[0], "overlay-1")

    await camera.stop_camera_stream(printers[0], _=None, viewer="overlay-1")

    assert await _ended(first)
    assert await _ended(second)


async def test_a_stop_for_another_printer_leaves_the_stream(hub, printers):
    overlay = await _open(printers[0], "overlay-1")

    await camera.stop_camera_stream(printers[1], _=None, viewer="overlay-1")

    assert await asyncio.wait_for(anext(overlay), 2)
    await overlay.aclose()


async def test_a_stop_without_a_viewer_leaves_attached_viewers(hub, printers):
    overlay = await _open(printers[0], "overlay-1")

    await camera.stop_camera_stream(printers[0], _=None)

    assert await asyncio.wait_for(anext(overlay), 2)
    await overlay.aclose()
