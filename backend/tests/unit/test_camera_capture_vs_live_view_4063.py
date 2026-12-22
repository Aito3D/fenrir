"""A live view that starts during a one-shot capture still shows video (#4063).

The X2D allows one camera connection. A live view opened while a capture
(finish photo, AI failure detection) held the camera got no frames, and one
started first lost its picture to a snapshot that opened its own connection.
The stream waited 30 s for a first frame, so the view stayed blank.

Here one call of ``generate_rtsp_mjpeg_stream`` is one ffmpeg session under
SharedStreamHub, which restarts a session that ended, and the live view's
frame is the hub's.
"""

import asyncio
import time
from contextlib import suppress
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.api.routes import camera
from backend.app.services import camera as camera_service
from backend.app.services.camera_profiles import CameraProfile
from backend.tests.unit.test_camera_frozen_output_3218 import _jpeg, rtsp  # noqa: F401

IP = "192.0.2.63"
FRAME = _jpeg(1)
_real_monotonic = time.monotonic


def _stream(stream_id="63-fanout-4063"):
    return camera.generate_rtsp_mjpeg_stream(
        ip_address=IP,
        access_code="test-code",
        model="X2D",
        fps=10,
        stream_id=stream_id,
        disconnect_event=asyncio.Event(),
    )


async def _first_frame(stream) -> bytes:
    async for chunk in stream:
        if b"image/jpeg" in chunk:
            return chunk
    raise AssertionError("stream ended without a frame")


class TestWaitForInflightCapture:
    async def test_nothing_running_returns_at_once(self):
        assert await camera_service.wait_for_inflight_capture(IP, 5.0) is False

    async def test_waits_for_the_running_capture(self):
        release = asyncio.Event()

        async def capture():
            await release.wait()
            return b"jpeg"

        task = asyncio.create_task(capture())
        camera_service._inflight_captures[IP] = task
        try:
            waiter = asyncio.create_task(camera_service.wait_for_inflight_capture(IP, 5.0))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not waiter.done()
            release.set()
            assert await waiter is True
        finally:
            camera_service._inflight_captures.pop(IP, None)

    async def test_gives_up_after_the_timeout_without_cancelling_it(self):
        task = asyncio.create_task(asyncio.Event().wait())
        camera_service._inflight_captures[IP] = task
        try:
            assert await camera_service.wait_for_inflight_capture(IP, 0.01) is True
            assert not task.done()
        finally:
            camera_service._inflight_captures.pop(IP, None)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


class TestTheStream:
    async def test_connects_only_after_a_running_capture(self, rtsp, monkeypatch):  # noqa: F811
        _, sessions, spawned = rtsp
        sessions.append([_jpeg(1), _jpeg(2)])
        release = asyncio.Event()
        task = asyncio.create_task(release.wait())
        camera_service._inflight_captures[IP] = task
        stream = _stream()
        try:
            reader = asyncio.create_task(_first_frame(stream))
            for _ in range(5):
                await asyncio.sleep(0)
            assert spawned == []
            release.set()
            await asyncio.wait_for(reader, 5)
            assert len(spawned) == 1
        finally:
            camera_service._inflight_captures.pop(IP, None)
            await stream.aclose()
            camera._active_streams.pop("63-fanout-4063", None)

    async def test_a_session_without_a_first_frame_ends(self, rtsp, monkeypatch):  # noqa: F811
        """It ends, for the hub to start the next one, well inside the 30 s read timeout."""
        _, sessions, spawned = rtsp
        # The fixture's frozen clock is the event loop's too: no timeout would fire.
        monkeypatch.setattr(camera.time, "monotonic", _real_monotonic)
        monkeypatch.setattr(camera, "get_camera_profile", lambda _m: CameraProfile(rtsp_first_frame_timeout=0.05))

        class _Hung:
            async def read(self, _size=-1):
                await asyncio.Event().wait()

        real_exec = camera.asyncio.create_subprocess_exec

        async def _exec(*args, **kwargs):
            proc = await real_exec(*args, **kwargs)
            proc.stdout = _Hung()
            return proc

        monkeypatch.setattr(camera.asyncio, "create_subprocess_exec", _exec)
        sessions.append([])

        async def drain():
            return [chunk async for chunk in _stream("63-fanout-hung")]

        assert await asyncio.wait_for(drain(), 5) == []
        assert len(spawned) == 1


class TestWaitForLiveFrame:
    @pytest.fixture(autouse=True)
    def _clean(self):
        yield
        camera._hub._streams.pop(63, None)
        for key in [k for k in camera._active_streams if k.startswith("63-")]:
            camera._active_streams.pop(key, None)

    async def test_no_stream_means_capture_as_before(self):
        assert await camera.wait_for_live_frame(63, timeout=5) == (False, None)

    async def test_waits_for_a_starting_streams_first_frame(self):
        entry = camera._SharedStream(params_key="t")
        entry.last_frame_produced = time.monotonic()
        camera._hub._streams[63] = entry

        async def first_frame_later():
            await asyncio.sleep(0.3)
            entry.frame = FRAME

        setter = asyncio.create_task(first_frame_later())
        try:
            assert await camera.wait_for_live_frame(63, timeout=5) == (True, FRAME)
        finally:
            await setter

    async def test_stops_waiting_at_the_timeout(self):
        camera._active_streams["63-fanout-x"] = MagicMock()
        assert await camera.wait_for_live_frame(63, timeout=0.05) == (True, None)

    async def test_an_external_cameras_live_view_leaves_the_printers_camera_free(self):
        # The external view does not hold the printer's own camera connection.
        camera._active_streams["63-ext-abcd"] = MagicMock()
        assert await camera.wait_for_live_frame(63, timeout=5) == (False, None)


class TestTheSnapshot:
    @pytest.mark.asyncio
    async def test_does_not_open_a_second_connection_while_the_view_starts(self):
        from backend.app import main

        printer = MagicMock(external_camera_enabled=False, ip_address=IP, access_code="c", model="X2D")
        capture = AsyncMock(return_value=b"\xff\xd8own\xff\xd9")
        with (
            patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value="true")),
            patch.object(camera, "wait_for_live_frame", AsyncMock(return_value=(True, None))),
            patch("backend.app.services.camera.capture_camera_frame_bytes", capture),
        ):
            assert await main._capture_snapshot_frame(63, printer, MagicMock()) is None
        capture.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_uses_the_live_views_first_frame(self):
        from backend.app import main

        printer = MagicMock(external_camera_enabled=False, ip_address=IP, access_code="c", model="X2D")
        capture = AsyncMock(return_value=b"\xff\xd8own\xff\xd9")
        with (
            patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value="true")),
            patch.object(camera, "wait_for_live_frame", AsyncMock(return_value=(True, FRAME))),
            patch("backend.app.services.camera.capture_camera_frame_bytes", capture),
            patch.object(main, "_apply_camera_rotation", lambda data, _p, _l: data),
        ):
            assert await main._capture_snapshot_frame(63, printer, MagicMock()) == FRAME
        capture.assert_not_awaited()


class TestPlateDetection:
    @pytest.mark.asyncio
    async def test_does_not_open_a_second_connection_while_the_view_starts(self):
        from backend.app.services import plate_detection

        capture = AsyncMock(return_value=True)
        with (
            patch.object(camera, "wait_for_live_frame", AsyncMock(return_value=(True, None))),
            patch("backend.app.services.camera.capture_camera_frame", capture),
        ):
            image, _source = await plate_detection.capture_camera_image(63, IP, "c", "X2D")
        assert image is None
        capture.assert_not_awaited()
