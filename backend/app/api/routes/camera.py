"""Camera streaming API endpoints for Bambu Lab printers."""

import asyncio
import contextlib
import dataclasses
import json
import logging
import math
import os
import random
import re
import signal
import struct
import subprocess
import sys
import time
import uuid
import zlib
from collections.abc import AsyncGenerator, Callable
from dataclasses import field
from typing import Annotated, Literal

import anyio.lowlevel
import psutil
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from websockets.asyncio.client import connect as _open_go2rtc_ws
from websockets.exceptions import WebSocketException

from backend.app.core import database
from backend.app.core.auth import (
    RequestPrinterScope,
    RequireAnyPermissionIfAuthEnabled,
    RequireCameraStreamTokenIfAuthEnabled,
    RequireCameraStreamTokenOrOwnPrintIfAuthEnabled,
    RequireCameraViewAccessIfAuthEnabled,
    RequireCameraViewOrOwnPrintIfAuthEnabled,
    RequirePermissionIfAuthEnabled,
    RequirePrinterPermissionIfAuthEnabled,
    StreamOpener,
    authorize_api_key,
    create_camera_stream_token,
    is_auth_enabled,
    security,
    stream_opener_still_allowed,
    validated_api_key_from_request,
    verify_camera_stream_token,
)
from backend.app.core.database import async_session, get_db
from backend.app.core.logging_filters import redact_url_credentials
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import PrinterScope
from backend.app.models.api_key import APIKey
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.user import User
from backend.app.services.camera import (
    ChamberConnectionClosed,
    capture_camera_frame,
    close_tls_proxy,
    create_tls_proxy,
    detect_vaapi_support,
    generate_chamber_image_stream,
    get_camera_port,
    get_ffmpeg_path,
    get_rtsp_semaphore,
    is_chamber_image_model,
    read_next_chamber_frame,
    resolve_camera_quality,
    rtsp_socket_timeout_flag,
    test_camera_connection,
    wait_for_inflight_capture,
)
from backend.app.services.camera_light import camera_light
from backend.app.services.camera_own_view import print_changes
from backend.app.services.camera_profiles import get_camera_profile
from backend.app.services.go2rtc import go2rtc_service
from backend.app.utils.ffmpeg_output import (
    FFMPEG_RTSP_LOGLEVEL,
    NO_FFMPEG_OUTPUT,
    refuse_rtsp_redirect,
    rtsp_log_event,
    summarize_ffmpeg_stderr,
)

logger = logging.getLogger(__name__)

# How long a live stream about to connect waits for a one-shot capture of the
# same camera, and a capture for a starting stream's first frame (#4063).
_INFLIGHT_CAPTURE_WAIT = 15.0
_LIVE_FRAME_WAIT = 10.0
router = APIRouter(prefix="/printers", tags=["camera"])

CAMERA_QUALITY_PRESETS = {
    "low": {
        "grid": {"fps": 2, "quality": 20, "scale": 0.25},
        "single": {"fps": 10, "quality": 10, "scale": 0.5},
        "threads": 1,
    },
    "medium": {
        "grid": {"fps": 5, "quality": 15, "scale": 0.5},
        "single": {"fps": 15, "quality": 5, "scale": 1.0},
        "threads": 0,
    },
    "high": {
        "grid": {"fps": 10, "quality": 5, "scale": 0.75},
        "single": {"fps": 30, "quality": 2, "scale": 1.0},
        "threads": 0,
    },
}

# Grace period for a SIGTERMed ffmpeg to shut down before we SIGKILL it. Only
# reachable when ffmpeg genuinely ignores SIGTERM: _terminate_ffmpeg drains the
# pipes first, and a drained ffmpeg exits in ~0.15s.
_FFMPEG_TERM_TIMEOUT = 2.0

# Upper bound on waiting for a SIGKILLed ffmpeg to be reaped (#2580).
#
# The original diagnosis — "a killed ffmpeg stuck in uninterruptible I/O on a
# dead RTSP socket" — was wrong, and this bound was capping a deadlock of our
# own making rather than waiting out a stuck process. A process that survives
# SIGKILL would have to be in uninterruptible sleep (state D); the ffmpeg seen
# doing this was in state S, and its returncode was already set to -9 while
# wait() was still blocked. The real cause was undrained pipes (see
# _terminate_ffmpeg), which made this timeout fire on *every* camera close.
#
# Kept as a backstop now that the cause is fixed: it should no longer be
# reachable, and if it ever is, abandoning the wait is still safe because
# cleanup_orphaned_streams' /proc scan reaps any Bambu ffmpeg not attached to
# an active stream on its next pass.
_FFMPEG_KILL_TIMEOUT = 2.0
# How long a printer RTSP session waits for ffmpeg's log to confirm the input
# open (ffmpeg writes that line before any frame) before giving up on it.
_FFMPEG_INPUT_OPEN_WAIT = 10.0

# How long an RTSP stream may keep emitting byte-identical JPEGs before the
# ffmpeg behind it is restarted (#3218). A dead upstream can leave ffmpeg
# repeating its last frame indefinitely: measured on a P2S, ~29 fps of one
# frame for two hours with no socket to the printer left at all, while every
# check that counts frames saw a healthy stream. A live camera practically
# never repeats a frame byte for byte -- sensor noise changes every one (2262
# of 2262 distinct on an idle X1C chamber, #3189) -- so a run this long means
# the picture is frozen.
_RTSP_FROZEN_SECONDS = 20.0
# "Practically never" is not never: a dark, idle chamber can encode to the same
# frame every time. When the first frame after such a restart is the frozen one
# again, the camera really is showing that picture, and the stream only
# re-checks at this much longer interval until the picture changes -- so a
# still scene costs one reconnect every few minutes instead of every 20 s, and a
# real freeze on it is still recovered.
#
# Here the RTSP session is a single ffmpeg under SharedStreamHub: a frozen
# session ends itself and the hub's dead-producer restart spawns the next one,
# so the frame it froze on is remembered per printer in _StreamState rather
# than in a reconnect loop inside the generator.
_RTSP_STILL_RECHECK_SECONDS = 300.0

# Track active ffmpeg processes for cleanup
_active_streams: dict[str, asyncio.subprocess.Process] = {}

# Grid stream auto-restart constants
_GRID_MAX_RESTARTS = 8
_GRID_RESTART_BASE_DELAY = 1.5  # seconds
_GRID_RESTART_MAX_DELAY = 20.0  # cap on exponential backoff (also used for slow retry cadence)
_GRID_MAX_CONCURRENT_RESTARTS = 4  # max cameras restarted per loop iteration (prevents resource spikes)
_GRID_SPAWN_STAGGER_DELAY = 0.15  # seconds between initial producer spawns
_GRID_RECOVERY_SECS = 60.0  # producer must deliver frames this long before its restart backoff resets

# Chamber image in-place reconnect: delays between attempts after a broken
# connection.  Keeps the shared producer (and all its viewers) alive through
# brief network hiccups instead of tearing the whole stream down and paying
# the grid restart backoff (5-20s of black card).
_CHAMBER_RECONNECT_DELAYS = (1.0, 2.0, 4.0)

# Immutable constants
_FRAME_BUFFER_MAX_AGE = 300.0  # Max age for stale frame buffer entries (5 minutes)
_CLEANUP_INTERVAL = 10.0  # seconds between periodic cleanup runs
_RTSP_BUFFER_LIMIT = 3 * 1024 * 1024  # 3 MB — enough for 2-3 large JPEG frames
_CPU_PCT_KILL_THRESHOLD = 50.0  # Kill if avg CPU% exceeds this between samples
_CPU_WATCHDOG_GRACE_SECS = 10.0  # Skip processes younger than this (startup probe can be CPU-heavy)
_FLEET_CPU_PCT_THRESHOLD = (os.cpu_count() or 4) * 50.0  # Fleet-level CPU cap (e.g. 200% on 4 cores)
_SPAWN_LOAD_THRESHOLD = (os.cpu_count() or 4) * 1.5  # Spawn-time load gate
_GRID_SPAWN_REFUSED_RETRY_AFTER = 5  # Retry-After (s) on a grid 503 when the load gate refused every producer
_FLEET_COOLDOWN_DURATION = 15.0  # Only triggers on fleet-level aggregate CPU overload
_PER_PRINTER_COOLDOWN_DURATION = 10.0
_STDERR_RECENT_CAP = 20  # Max recent error lines kept per stream


@dataclasses.dataclass
class _StreamState:
    """Mutable state for camera stream lifecycle management."""

    active_streams: dict[str, asyncio.subprocess.Process] = field(default_factory=dict)
    active_chamber_streams: dict[str, tuple] = field(default_factory=dict)
    last_frame_times: dict[int, float] = field(default_factory=dict)
    # Latest raw frame of an external camera stream, per printer (the built-in
    # paths keep theirs in the shared hub): reused by one-shot consumers.
    last_frames: dict[int, bytes] = field(default_factory=dict)
    stream_start_times: dict[int, float] = field(default_factory=dict)
    # CRC of the frame a printer's RTSP session froze on (#3218), kept across
    # the hub restart so the next session can tell a still scene from a freeze.
    frozen_frame_crc: dict[int, int] = field(default_factory=dict)
    # Open external camera streams per printer ID: a count, so one viewer's
    # stream ending leaves the printer active for the others while theirs run.
    active_external_streams: dict[int, int] = field(default_factory=dict)
    # Last frame time per external stream id (wall clock): a viewer's /camera/stop
    # ends another viewer's stream only once it has gone quiet.
    stream_last_frame_times: dict[str, float] = field(default_factory=dict)
    spawned_ffmpeg_pids: dict[int, float] = field(default_factory=dict)
    cleanup_task: asyncio.Task | None = None
    ffmpeg_cpu_samples: dict[int, tuple[float, float]] = field(default_factory=dict)
    cleanup_interval_override: float | None = None
    fleet_cooldown_until: float = 0.0
    watchdog_killed_printers: set[int] = field(default_factory=set)
    per_printer_cooldown: dict[int, float] = field(default_factory=dict)
    # Printer id -> monotonic time it was deleted: an open camera wall drops the
    # tile instead of restarting it, and never streams a later printer given the id.
    forgotten_printers: dict[int, float] = field(default_factory=dict)
    stderr_error_counts: dict[str, int] = field(default_factory=dict)
    stderr_error_details: dict[str, dict[str, int]] = field(default_factory=dict)
    stderr_recent_errors: dict[str, list[str]] = field(default_factory=dict)


_state = _StreamState()
_disconnect_events: dict[str, asyncio.Event] = {}

# Back-compat aliases: main.py's snapshot/finish-photo paths import these flat
# names. They alias the _state fields (same dict objects, never rebound).
_active_streams = _state.active_streams
_active_chamber_streams = _state.active_chamber_streams
_spawned_ffmpeg_pids = _state.spawned_ffmpeg_pids
_active_external_streams = _state.active_external_streams
_last_frames = _state.last_frames
_last_frame_times = _state.last_frame_times
_stream_start_times = _state.stream_start_times
_stream_last_frame_times = _state.stream_last_frame_times

# The viewer that opened an external camera stream (a random id per viewer,
# sent with its stream and its /camera/stop): that viewer's stop ends its own
# streams and leaves the other viewers' running. External cameras do not use the
# fan-out, so the subscriber guard cannot see their other viewers.
_stream_viewers: dict[str, str] = {}

# A /camera/stop with a viewer id also ends any external stream that sent no
# frame for this long, whoever opened it (stuck, or orphaned by a skipped
# cleanup, #2675). Same threshold as /camera/status's "stalled".
STOP_STALE_EXTERNAL_SECONDS = 10.0

# A viewer id: what the frontend generates, and nothing that could forge a log line.
ViewerId = Annotated[str | None, Query(pattern=r"^[A-Za-z0-9_-]{1,64}$")]

# The stop events of the streams each viewer has open, by printer and viewer id
# (#4002). A viewer's /camera/stop ends its own streams from the server side:
# Safari keeps an MJPEG <img> connection open after the viewer is gone, whatever
# the frontend does to the element, and that connection kept the camera (and
# its ffmpeg) running as a subscriber until the tab closed.
_viewer_stops: dict[tuple[int, str], set[asyncio.Event]] = {}


@contextlib.contextmanager
def _viewer_stream(printer_id: int, viewer: str | None):
    """A stop event for one stream of a viewer, registered while the stream runs."""
    if not viewer:
        yield None
        return
    key = (printer_id, viewer)
    event = asyncio.Event()
    _viewer_stops.setdefault(key, set()).add(event)
    try:
        yield event
    finally:
        events = _viewer_stops.get(key)
        if events is not None:
            events.discard(event)
            if not events:
                _viewer_stops.pop(key, None)


def _stop_viewer_streams(printer_id: int, viewer: str) -> int:
    """End the streams a viewer has open on a printer; how many there were."""
    events = _viewer_stops.pop((printer_id, viewer), set())
    for event in events:
        event.set()
    return len(events)


# How much of a streaming ffmpeg's stderr to retain: enough for the input
# analysis plus a burst of errors, capped so a long-running stream can't grow it.
_FFMPEG_STDERR_TAIL_BYTES = 16384


def _scan_dead_pids() -> list[int]:
    """Check which tracked ffmpeg PIDs no longer exist (sync, safe for executor)."""
    dead = []
    for pid in list(_state.spawned_ffmpeg_pids):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            dead.append(pid)
        except PermissionError:
            pass  # Process exists but we can't signal it
    return dead


def _read_ffmpeg_cpu_times() -> dict[int, float]:
    """Read cumulative CPU seconds for tracked FFmpeg PIDs via psutil.

    Returns {pid: cpu_seconds}.  Runs in a thread-pool executor (sync I/O).
    Cross-platform: works on Linux, macOS, and Windows.
    """
    result: dict[int, float] = {}
    for pid in list(_state.spawned_ffmpeg_pids):
        try:
            p = psutil.Process(pid)
            times = p.cpu_times()
            result[pid] = times.user + times.system
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return result


async def _cleanup_stale_frame_buffers() -> None:
    """Remove stale entries from module-level frame dicts.

    Called periodically to prevent unbounded growth if stream generators
    crash without running their finally blocks.
    """
    now = time.monotonic()
    stale_ids = [pid for pid, ts in _state.last_frame_times.items() if now - ts > _FRAME_BUFFER_MAX_AGE]
    for pid in stale_ids:
        _state.last_frame_times.pop(pid, None)
        _state.stream_start_times.pop(pid, None)
        _state.per_printer_cooldown.pop(pid, None)
        _state.watchdog_killed_printers.discard(pid)
        # Backstop: _drain_stderr already evicts a printer's older stream_id
        # summaries as soon as a new attempt's summary is written (see
        # _evict_printer_stderr_summary), but a printer that stops respawning
        # entirely still needs its last stderr summary swept once it goes stale.
        _evict_printer_stderr_summary(pid)
    if stale_ids:
        logger.info("Cleaned up stale frame buffers for printers: %s", stale_ids)

    # Clean up PIDs for processes that no longer exist — offload to thread pool
    # to avoid blocking the event loop with os.kill() syscalls
    if _state.spawned_ffmpeg_pids:
        dead_pids = await asyncio.get_running_loop().run_in_executor(None, _scan_dead_pids)
        for pid in dead_pids:
            _state.spawned_ffmpeg_pids.pop(pid, None)
            _state.ffmpeg_cpu_samples.pop(pid, None)
        if dead_pids:
            logger.info("Cleaned up %d dead ffmpeg PIDs from tracking", len(dead_pids))

    # CPU watchdog runs as part of the same periodic loop
    await _cpu_watchdog()


async def _cpu_watchdog() -> None:
    """Detect and kill FFmpeg processes stuck in high-CPU loops.

    Uses psutil (cross-platform) to compare cumulative CPU time between
    cleanup cycles.  Kills individual processes that exceed the per-process
    threshold, then checks fleet-level aggregate CPU and kills worst
    offenders if the fleet total exceeds the fleet threshold.
    """
    now = time.monotonic()

    if _state.spawned_ffmpeg_pids:
        cpu_times = await asyncio.get_running_loop().run_in_executor(None, _read_ffmpeg_cpu_times)
        killed = []
        pid_cpu_pcts: dict[int, float] = {}  # Collected for fleet-level check
        for pid, cpu_secs in cpu_times.items():
            spawn_ts = _state.spawned_ffmpeg_pids.get(pid)
            if spawn_ts is not None and now - spawn_ts < _CPU_WATCHDOG_GRACE_SECS:
                # Still in grace period — just record the baseline sample
                _state.ffmpeg_cpu_samples[pid] = (now, cpu_secs)
                continue
            prev = _state.ffmpeg_cpu_samples.get(pid)
            if prev is not None:
                prev_wall, prev_cpu = prev
                wall_delta = now - prev_wall
                if wall_delta > 5:  # Need a meaningful window
                    cpu_pct = (cpu_secs - prev_cpu) / wall_delta * 100
                    if cpu_pct > _CPU_PCT_KILL_THRESHOLD:
                        # Find stream_id for this PID to correlate with stderr
                        kill_stream_id = None
                        for sid, proc in _state.active_streams.items():
                            if proc.pid == pid:
                                kill_stream_id = sid
                                break
                        stderr_info = ""
                        if kill_stream_id:
                            details = _state.stderr_error_details.get(kill_stream_id)
                            recent = _state.stderr_recent_errors.get(kill_stream_id)
                            if details:
                                stderr_info = f", stderr={details}"
                            if recent:
                                stderr_info += f", last_errors={recent[-3:]}"
                        logger.warning(
                            "CPU watchdog: FFmpeg PID %d at %.0f%% CPU (%.1fs cpu / %.0fs wall), killing%s",
                            pid,
                            cpu_pct,
                            cpu_secs - prev_cpu,
                            wall_delta,
                            stderr_info,
                        )
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                        killed.append(pid)
                        continue
                    pid_cpu_pcts[pid] = cpu_pct
            _state.ffmpeg_cpu_samples[pid] = (now, cpu_secs)
        # Map killed PIDs to printer IDs and activate per-printer cooldown
        # (only fleet-level aggregate kills set _state.fleet_cooldown_until)
        if killed:
            for killed_pid in killed:
                for stream_id, proc in _state.active_streams.items():
                    if proc.pid == killed_pid:
                        # stream_id format: "{printer_id}-{uuid_hex}"
                        try:
                            printer_id_str = stream_id.split("-")[0]
                            pid_printer = int(printer_id_str)
                            _state.watchdog_killed_printers.add(pid_printer)
                            _state.per_printer_cooldown[pid_printer] = now + _PER_PRINTER_COOLDOWN_DURATION
                        except (ValueError, IndexError):
                            pass
                        break
        for pid in killed:
            _state.spawned_ffmpeg_pids.pop(pid, None)
            _state.ffmpeg_cpu_samples.pop(pid, None)
        # Prune samples for PIDs no longer tracked
        for pid in list(_state.ffmpeg_cpu_samples):
            if pid not in _state.spawned_ffmpeg_pids:
                del _state.ffmpeg_cpu_samples[pid]

        # Fleet-level CPU watchdog — safety net for mass stream corruption
        # where individual processes stay under the per-process threshold
        # but collectively saturate the CPU (e.g. 11 × 30% = 330%).
        fleet_total = sum(pid_cpu_pcts.values())

        # Adaptive cleanup interval — speed up detection under load
        if fleet_total > _FLEET_CPU_PCT_THRESHOLD * 0.5:
            _state.cleanup_interval_override = 5.0
        else:
            _state.cleanup_interval_override = None

        if fleet_total > _FLEET_CPU_PCT_THRESHOLD and pid_cpu_pcts:
            # Sort by CPU% descending, kill worst offenders until under threshold
            sorted_pids = sorted(pid_cpu_pcts.items(), key=lambda x: x[1], reverse=True)
            fleet_killed = []
            remaining = fleet_total
            for pid, pct in sorted_pids:
                if remaining <= _FLEET_CPU_PCT_THRESHOLD:
                    break
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                fleet_killed.append(pid)
                remaining -= pct
                _state.spawned_ffmpeg_pids.pop(pid, None)
                _state.ffmpeg_cpu_samples.pop(pid, None)
            if fleet_killed:
                # Activate circuit breaker for fleet kills
                _state.fleet_cooldown_until = now + _FLEET_COOLDOWN_DURATION
                for killed_pid in fleet_killed:
                    for stream_id, proc in _state.active_streams.items():
                        if proc.pid == killed_pid:
                            try:
                                printer_id_str = stream_id.split("-")[0]
                                _state.watchdog_killed_printers.add(int(printer_id_str))
                            except (ValueError, IndexError):
                                pass
                            break
                # Correlate killed PIDs with their stderr error summaries
                fleet_stderr = {}
                for killed_pid in fleet_killed:
                    for sid, proc in _state.active_streams.items():
                        if proc.pid == killed_pid:
                            details = _state.stderr_error_details.get(sid)
                            if details:
                                fleet_stderr[killed_pid] = details
                            break
                logger.warning(
                    "Fleet CPU watchdog: total %.0f%% > %.0f%% threshold, killed %d processes (PIDs: %s), cooldown %.0fs, stderr=%s",
                    fleet_total,
                    _FLEET_CPU_PCT_THRESHOLD,
                    len(fleet_killed),
                    fleet_killed,
                    _FLEET_COOLDOWN_DURATION,
                    fleet_stderr or "none",
                )


async def _periodic_cleanup_loop() -> None:
    """Background task that runs stale frame buffer cleanup on a fixed interval.

    Uses _state.cleanup_interval_override when set (adaptive interval under CPU load).
    """
    while True:
        await asyncio.sleep(_state.cleanup_interval_override or _CLEANUP_INTERVAL)
        await _cleanup_stale_frame_buffers()


def start_frame_buffer_cleanup() -> None:
    """Start the periodic cleanup background task."""

    if _state.cleanup_task is None:
        _state.cleanup_task = asyncio.create_task(_periodic_cleanup_loop())
        logger.info("Started periodic frame buffer cleanup (every %.0fs)", _CLEANUP_INTERVAL)


def stop_frame_buffer_cleanup() -> None:
    """Stop the periodic cleanup background task."""

    if _state.cleanup_task is not None:
        _state.cleanup_task.cancel()
        _state.cleanup_task = None
        logger.info("Stopped periodic frame buffer cleanup")


def get_buffered_frame(printer_id: int) -> bytes | None:
    """Get the last buffered frame for a printer from an active stream."""
    return _hub.get_last_frame(printer_id)


def live_frame_for_capture(printer_id: int) -> tuple[bool, bytes | None]:
    """Should a one-shot capture stand down for the live view, and to what frame?

    Returns ``(defer, frame)``. ``defer`` True means DO NOT open a capture of
    your own: use ``frame`` when it isn't None, and otherwise skip this attempt
    rather than competing.

    Ported from upstream (#2707) onto this fork's SharedStreamHub rather than
    taken verbatim: upstream reads its per-printer frame dicts, this fork's
    single reader is the hub, so the hub's last fan-out frame is the answer.
    Skipping when the buffer is momentarily empty (stream starting, mid-
    reconnect) rather than falling through to a capture is the #1348 rule:
    opening a competing handle kicks the viewer off, which is a worse outcome
    than missing one frame.
    """
    if not is_stream_active(printer_id):
        return False, None
    return True, _hub.get_last_frame(printer_id)


def _builtin_stream_active(printer_id: int) -> bool:
    """A live view of the printer's own camera (RTSP or chamber image) is running; not an external camera's."""
    return (
        _hub.is_active(printer_id)
        or any(k.startswith(f"{printer_id}-") and not k.startswith(f"{printer_id}-ext-") for k in _state.active_streams)
        or any(k.startswith(f"{printer_id}-") for k in _state.active_chamber_streams)
    )


async def wait_for_live_frame(printer_id: int, timeout: float = _LIVE_FRAME_WAIT) -> tuple[bool, bytes | None]:
    """For a capture from the printer's own camera: ``(streaming, frame)`` of its live view (#4063).

    A capture taken while that live view is starting would open a second
    camera connection, and the view then gets no frames, so this waits up to
    ``timeout`` s for its first frame. ``streaming`` True with no frame means
    do not capture. ``(False, None)`` when no live view of the built-in camera
    runs, an external camera's included: the caller captures as before.
    """
    deadline = time.monotonic() + timeout
    while True:
        if not _builtin_stream_active(printer_id):
            return False, None
        frame = _hub.get_last_frame(printer_id)
        if frame is not None or time.monotonic() >= deadline:
            return True, frame
        await asyncio.sleep(0.25)


# Viewers of an external camera with no snapshot URL: its live view is then the
# camera's one reader, and a one-shot capture must use its frame (SP-C7). An
# MJPEG or snapshot camera runs no process the stream registry sees. A camera
# with a snapshot URL serves captures from that URL beside the live view, at
# full quality (#1177).
_external_live_readers: dict[int, int] = {}


def is_stream_active(printer_id: int) -> bool:
    """Return True iff a fan-out camera stream is currently registered for this printer.

    Snapshot callers (Obico polling, manual /camera/snapshot) MUST NOT open a
    second concurrent RTSP/chamber-image socket while a viewer is attached:
    most Bambu firmwares allow only one camera connection, so the competing
    socket either kicks the live viewer off or gets refused itself, and the
    resulting reconnect storm tears down the fan-out broadcaster (see #1348).

    Callers should consult this BEFORE trying to open a fresh socket and skip
    the capture cycle when it returns True — even if try_get_active_buffered_frame
    returns None (the stream may be running but the first frame hasn't landed
    in the buffer yet, or the upstream is mid-reconnect).
    """
    return (
        _hub.is_active(printer_id)
        or printer_id in _external_live_readers
        or any(k.startswith(f"{printer_id}-") for k in _state.active_streams)
        or any(k.startswith(f"{printer_id}-") for k in _state.active_chamber_streams)
    )


def try_get_active_buffered_frame(printer_id: int) -> bytes | None:
    """Return a buffered frame iff a stream is currently running for this printer.

    Snapshot callers (Obico polling, manual /camera/snapshot) tap the fan-out
    broadcaster's running upstream instead of opening a second concurrent
    RTSP/chamber-image socket. Critical for printers that allow only one
    camera connection (e.g. X2D firmware 01.01.00.00; see #1271).

    Returns None when no broadcaster is active for this printer, so callers
    fall through to their existing fresh-socket path unchanged.

    NB: returning None does NOT mean "safe to open a fresh socket" — it also
    fires when the stream is registered but no frame has been buffered yet
    (startup race, mid-reconnect). Callers that must avoid competing sockets
    should consult is_stream_active() first; see #1348.
    """
    if not is_stream_active(printer_id):
        return None
    return _hub.get_last_frame(printer_id)


def _has_other_stream(printer_id: int) -> bool:
    """Return True if any RTSP or chamber stream is still registered for this printer."""
    prefix = f"{printer_id}-"
    return any(sid.startswith(prefix) for sid in _state.active_streams) or any(
        sid.startswith(prefix) for sid in _state.active_chamber_streams
    )


async def get_printer_or_404(printer_id: int, db: AsyncSession) -> Printer:
    """Get printer by ID or raise 404."""
    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(status_code=404, detail="Printer not found")
    return printer


class _SharedStream:
    """State for a single shared camera stream.

    Viewers poll frame_seq to detect new frames.  No ref counting — viewers
    are independent polling loops with zero cleanup requirements.  The producer
    self-stops after IDLE_TIMEOUT seconds without any viewer activity.

    Note: viewer_count is approximate — incremented/decremented without locks.
    Used only for logging and idle-timeout heuristics, not for correctness.
    """

    __slots__ = (
        "frame",
        "frame_seq",
        "task",
        "error",
        "alive",
        "last_accessed",
        "params_key",
        "viewer_count",
        "frame_event",
        "last_frame_produced",
    )

    def __init__(self, params_key: str = "") -> None:
        self.frame: bytes | None = None
        self.frame_seq: int = 0
        self.task: asyncio.Task | None = None
        self.error: str | None = None
        self.alive: bool = True
        self.last_accessed: float = time.monotonic()
        self.params_key: str = params_key  # e.g. "5-15-0.5" for fps-quality-scale
        self.viewer_count: int = 0
        self.frame_event: asyncio.Event = asyncio.Event()
        self.last_frame_produced: float = 0.0


async def _await_displaced_task(task: asyncio.Task, timeout: float) -> None:
    """Best-effort wait for a producer task that a caller is displacing.

    Used after cancelling (or discovering the natural death of) a producer
    task that is about to be replaced, so its ``finally`` block (ffmpeg/SSL
    teardown) completes before the printer's camera slot is handed to a new
    producer or considered free. Any outcome of *task* itself — result,
    exception, or its own cancellation — is irrelevant here and ignored.

    Deliberately uses ``asyncio.wait`` rather than ``asyncio.wait_for``:
    ``wait_for`` always force-cancels and awaits its target before
    propagating a ``CancelledError``, so by the time it raises, the target
    is already done — indistinguishable from the target having merely
    cancelled/failed on its own. That made the *caller's own* cancellation
    (e.g. an HTTP client disconnecting mid-swap) look identical to routine
    "old task finished" cleanup and get swallowed too, leaking a producer
    for a viewer that already left. ``asyncio.wait`` never cancels its
    members and never raises based on their outcome — it only propagates a
    ``CancelledError`` when the *caller* of this function is itself
    cancelled, which is exactly the case we want to let through here.
    """
    _done, pending = await asyncio.wait({task}, timeout=timeout)
    if pending:
        # Timed out — mirror wait_for's behavior of forcing completion
        # before the caller proceeds to claim/free the camera slot.
        task.cancel()
        await asyncio.wait({task})


def _track_teardown(registry: dict[int, asyncio.Task], printer_id: int, task: asyncio.Task | None) -> None:
    """Record *task* as the producer still tearing down for *printer_id*.

    Called under the hub lock whenever a dying entry is detached from
    ``_streams``. Every caller that later wants to start a producer for the
    same printer waits on this task (see ``_replace_producer``), not just the
    caller that detached it, so two ffmpeg/SSL connections never overlap on
    one camera. The record clears itself when the task finishes, unless a
    newer teardown has replaced it.
    """
    if task is None or task.done():
        return
    registry[printer_id] = task

    def _clear(done_task: asyncio.Task) -> None:
        if registry.get(printer_id) is done_task:
            del registry[printer_id]

    task.add_done_callback(_clear)


def _producer_is_stale(entry: "_SharedStream", timeout: float) -> bool:
    """True when *entry* delivered frames before but none for over *timeout* seconds.

    A producer that has never produced a frame (``frame_seq == 0``, still
    connecting) is never stale. Shared by the hub's get_or_start(), restart()
    and get_existing() so every lookup applies the same predicate.
    """
    return entry.frame_seq > 0 and time.monotonic() - entry.last_frame_produced > timeout


class SharedStreamHub:
    """One camera source per printer, shared across multiple viewers.

    Design: producers and viewers are fully decoupled.
    - Producer: a background task that reads raw frames from ffmpeg/chamber
      and writes them into _SharedStream.frame.  Self-stops after
      IDLE_TIMEOUT seconds with no viewer activity.
    - Viewer: a simple async-generator polling loop returned by make_viewer().
      It has NO cleanup — when the HTTP connection drops, the generator is
      just abandoned.  No locks, no ref counting, no aclose() chains.

    This eliminates all async-generator lifecycle bugs that caused the
    "toggle off then on → black screen / backend stuck" issue.
    """

    IDLE_TIMEOUT = 30.0  # seconds without a viewer before producer auto-stops
    STALE_PRODUCER_TIMEOUT = 45.0  # seconds without a frame = stalled

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._streams: dict[int, _SharedStream] = {}
        # Producer tasks detached from _streams whose finally (ffmpeg/SSL
        # teardown) may still be running; see _track_teardown.
        self._tearing_down: dict[int, asyncio.Task] = {}

    async def get_or_start(self, printer_id: int, starter_fn, params_key: str = "") -> _SharedStream:
        """Return the shared stream for a printer, starting a producer if needed.

        Always reuses an existing alive producer regardless of params — this
        prevents different clients (grid vs single camera) from fighting over
        quality settings.  Use restart() to explicitly change quality.
        """
        old_task: asyncio.Task | None = None

        async with self._lock:
            entry = self._streams.get(printer_id)
            if entry is not None and entry.alive:
                # Detect stalled producers: if frames were flowing but stopped, treat as dead
                if _producer_is_stale(entry, self.STALE_PRODUCER_TIMEOUT):
                    logger.warning(
                        "Stale producer for printer %s (no frame for %.0fs), replacing",
                        printer_id,
                        time.monotonic() - entry.last_frame_produced,
                    )
                    entry.alive = False
                    old_task = entry.task
                    if old_task and not old_task.done():
                        old_task.cancel()
                    _track_teardown(self._tearing_down, printer_id, old_task)
                    del self._streams[printer_id]
                else:
                    entry.last_accessed = time.monotonic()
                    return entry
            elif entry is not None:
                # Entry dead but task may still be cleaning up (e.g. ffmpeg terminating).
                # Await it to avoid two ffmpeg processes competing for the same RTSP slot.
                old_task = entry.task if entry.task and not entry.task.done() else None
                _track_teardown(self._tearing_down, printer_id, old_task)
                del self._streams[printer_id]

        return await self._replace_producer(
            printer_id,
            starter_fn,
            params_key,
            old_task,
            reuse_existing=lambda _existing: True,
            log_new_producer=lambda total: logger.info(
                "Started new producer for printer %s (params=%s, total_producers=%s)",
                printer_id,
                params_key,
                total,
            ),
        )

    async def restart(self, printer_id: int, starter_fn, params_key: str) -> _SharedStream:
        """Stop the existing producer and start a new one with different params.

        Called when a client explicitly changes quality settings.

        Three-phase approach avoids racing on the camera resource:
        1. Under lock: mark old entry dead, cancel its task, remove from registry
        2. No lock: await old task so its finally block (ffmpeg kill) completes
        3. Re-acquire lock: guard against concurrent get_or_start(), create new entry
        """
        old_task: asyncio.Task | None = None

        # Phase 1 — cancel under lock
        async with self._lock:
            old = self._streams.get(printer_id)
            if old is not None and old.alive:
                if old.params_key == params_key:
                    # Same params — check if stalled before reusing
                    if _producer_is_stale(old, self.STALE_PRODUCER_TIMEOUT):
                        logger.warning(
                            "Stale producer for printer %s during restart (no frame for %.0fs), replacing",
                            printer_id,
                            time.monotonic() - old.last_frame_produced,
                        )
                        old.alive = False
                        old_task = old.task
                        if old_task and not old_task.done():
                            old_task.cancel()
                        _track_teardown(self._tearing_down, printer_id, old_task)
                        del self._streams[printer_id]
                    else:
                        old.last_accessed = time.monotonic()
                        return old
                else:
                    logger.info(
                        "Restarting producer for printer %s (%s → %s)",
                        printer_id,
                        old.params_key,
                        params_key,
                    )
                    old.alive = False
                    old_task = old.task
                    if old_task:
                        old_task.cancel()
                    _track_teardown(self._tearing_down, printer_id, old_task)
                    # Remove so the old producer's finally block identity check won't match
                    del self._streams[printer_id]
            elif old is not None:
                # Entry dead but task may still be cleaning up (e.g. ffmpeg terminating).
                # Await it to avoid two ffmpeg processes competing for the same RTSP slot.
                old_task = old.task if old.task and not old.task.done() else None
                _track_teardown(self._tearing_down, printer_id, old_task)
                del self._streams[printer_id]

        # Phase 2 & 3 — await old task outside lock, then re-acquire lock to create new entry
        return await self._replace_producer(
            printer_id,
            starter_fn,
            params_key,
            old_task,
            reuse_existing=lambda existing: existing.params_key == params_key,
            log_new_producer=lambda _total: logger.info(
                "Started new producer for printer %s (params=%s)", printer_id, params_key
            ),
        )

    async def _replace_producer(
        self,
        printer_id: int,
        starter_fn,
        params_key: str,
        old_task: asyncio.Task | None,
        reuse_existing: Callable[[_SharedStream], bool],
        log_new_producer: Callable[[int], None],
    ) -> _SharedStream:
        """Shared phase-2/phase-3 body for get_or_start() and restart().

        Phase 2 (no lock): await the old task so its finally block (ffmpeg kill)
        completes before a new producer is started for the same printer.
        Phase 3 (re-acquire lock): guard against a concurrently created entry —
        if `reuse_existing` accepts it, return it as-is; otherwise cancel it, record
        it in `_tearing_down`, await its teardown, and only then register a fresh
        producer for `params_key`.

        Any producer still tearing down for this printer (recorded in
        `_tearing_down` by whichever caller detached it, or a dead entry still
        in `_streams`) is awaited first, bounded by the same timeout, so a
        concurrent caller never dials the camera while that teardown runs.
        """
        pending = old_task
        while True:
            # Await old task outside lock so its finally block (ffmpeg kill) completes
            if pending is not None:
                await _await_displaced_task(pending, timeout=8.0)

            # Re-acquire lock to create new entry (guard against concurrent calls)
            async with self._lock:
                existing = self._streams.get(printer_id)
                if existing is not None and existing.alive:
                    if reuse_existing(existing):
                        existing.last_accessed = time.monotonic()
                        return existing
                    # Not reusable (e.g. different params) — cancel it, record its
                    # teardown so every caller waits on it, and await it (outside the
                    # lock) before creating the new entry, like every other detach site.
                    existing.alive = False
                    if existing.task:
                        existing.task.cancel()
                    _track_teardown(self._tearing_down, printer_id, existing.task)
                    del self._streams[printer_id]
                    pending = existing.task
                    if pending is not None and not pending.done():
                        continue
                else:
                    # Another producer's teardown still running — wait for it (outside the lock)
                    pending = self._tearing_down.get(printer_id)
                    if pending is None or pending.done():
                        # A dead entry still in _streams whose producer is mid-teardown
                        pending = existing.task if existing is not None else None
                    if pending is not None and not pending.done():
                        continue
                entry = _SharedStream(params_key=params_key)
                self._streams[printer_id] = entry
                entry.task = asyncio.create_task(self._run_producer(printer_id, starter_fn, entry))
                log_new_producer(len(self._streams))
                return entry

    # NOTE: viewer_count uses plain += which is safe because all access
    # runs on a single asyncio event loop (no threads, no awaits between
    # read and write). If this ever moves to multi-threaded execution,
    # protect with self._lock.
    def make_viewer(self, entry: _SharedStream, fps: int) -> AsyncGenerator[bytes, None]:
        """Create a viewer generator that polls the shared frame buffer.

        This generator has lightweight cleanup: it increments viewer_count
        on start and decrements on exit.  When the HTTP response ends
        (client disconnect, CancelledError, GC), the finally block runs
        automatically.  No locks, no unsubscribe, no aclose() needed.
        """

        async def _viewer():
            entry.viewer_count += 1
            try:
                frame_interval = 1.0 / fps if fps > 0 else 0.1
                seen_seq = 0
                last_yield = 0.0

                while entry.alive:
                    # Touch last_accessed so the producer knows someone is watching
                    entry.last_accessed = time.monotonic()

                    # Snapshot both seq and frame together so they stay consistent
                    # (producer may update both between our reads otherwise)
                    seq = entry.frame_seq
                    frame = entry.frame

                    if seq <= seen_seq:
                        # Capture a reference to the *current* event before waiting.
                        # The producer replaces it with a fresh one each frame, then
                        # sets the old one — so this wait always wakes reliably.
                        evt = entry.frame_event
                        try:
                            await asyncio.wait_for(evt.wait(), timeout=frame_interval)
                        # asyncio.TimeoutError is only an alias of the builtin TimeoutError on
                        # Python 3.11+; on 3.10 wait_for raises asyncio.exceptions.TimeoutError,
                        # which a bare `except TimeoutError` misses. Catch both explicitly.
                        except TimeoutError:
                            pass
                        continue

                    if frame is None:
                        break

                    # Per-viewer rate limiting — sleep until the next frame interval
                    now = time.monotonic()
                    remaining = frame_interval - (now - last_yield)
                    if remaining > 0:
                        await asyncio.sleep(remaining)

                    seen_seq = seq
                    last_yield = time.monotonic()

                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        b"Content-Length: " + str(len(frame)).encode() + b"\r\n"
                        b"\r\n"
                    )
                    yield frame
                    yield b"\r\n"
            finally:
                entry.viewer_count -= 1
                if entry.viewer_count < 0:
                    logger.warning("viewer_count underflow for entry params=%s, resetting to 0", entry.params_key)
                    entry.viewer_count = 0

        return _viewer()

    async def _run_producer(self, printer_id: int, starter_fn, entry: _SharedStream) -> None:
        """Background task: read raw frames from ffmpeg/chamber into the shared buffer.

        Self-cleans when done: sets alive=False and removes itself from _streams.
        """
        source = None
        try:
            source = starter_fn()
            async for frame in source:
                if not entry.alive:
                    logger.info("Producer for printer %s marked dead, exiting", printer_id)
                    break
                entry.frame = frame
                entry.frame_seq += 1
                entry.last_frame_produced = time.monotonic()
                # Replace with a fresh event, then set the old one so all
                # viewers waiting on it are reliably woken (no set/clear race).
                old_event = entry.frame_event
                entry.frame_event = asyncio.Event()
                old_event.set()
                # Auto-stop if no viewer has polled recently
                if time.monotonic() - entry.last_accessed > self.IDLE_TIMEOUT:
                    logger.info(
                        "Producer idle for printer %s (%.0fs, viewers=%s), auto-stopping",
                        printer_id,
                        self.IDLE_TIMEOUT,
                        entry.viewer_count,
                    )
                    # Mark dead before breaking so get_or_start() won't hand out
                    # this dying entry to a new viewer during cleanup
                    entry.alive = False
                    break
        except asyncio.CancelledError:
            logger.info("Producer cancelled for printer %s", printer_id)
            raise
        except Exception as e:
            logger.exception("Producer error for printer %s: %s", printer_id, e)
            entry.error = str(e)
        finally:
            # 1. Mark dead so viewers stop polling immediately
            entry.alive = False
            entry.frame = None
            # 2. Close the source generator (terminates ffmpeg / closes SSL)
            if source is not None:
                try:
                    await source.aclose()
                except Exception:
                    pass
            # 3. Remove from registry — identity check ensures we don't remove
            #    a replacement entry created by get_or_start() during our cleanup
            async with self._lock:
                if self._streams.get(printer_id) is entry:
                    del self._streams[printer_id]
            logger.info(
                "Producer for printer %s stopped and cleaned up (remaining_producers=%s)",
                printer_id,
                len(self._streams),
            )

    async def stop_all(self) -> int:
        """Stop all active producers. Returns count of stopped streams."""
        async with self._lock:
            entries = list(self._streams.items())
            self._streams.clear()
            for pid, entry in entries:
                _track_teardown(self._tearing_down, pid, entry.task)
        count = 0
        for _pid, entry in entries:
            entry.alive = False
            entry.frame = None
            if entry.task and not entry.task.done():
                entry.task.cancel()
            count += 1
        for _, entry in entries:
            if entry.task and not entry.task.done():
                await _await_displaced_task(entry.task, timeout=5.0)
        return count

    async def stop(self, printer_id: int) -> bool:
        """Force-stop the shared stream for a printer."""
        async with self._lock:
            entry = self._streams.pop(printer_id, None)
            if entry is not None:
                _track_teardown(self._tearing_down, printer_id, entry.task)
        if entry is None:
            return False
        # Mark dead — viewers will stop on next poll
        entry.alive = False
        entry.frame = None
        # Cancel and await the producer so its finally block runs (closes ffmpeg/SSL)
        if entry.task and not entry.task.done():
            entry.task.cancel()
            await _await_displaced_task(entry.task, timeout=5.0)
        return True

    def is_active(self, printer_id: int) -> bool:
        entry = self._streams.get(printer_id)
        return entry is not None and entry.alive

    def viewer_count(self, printer_id: int) -> int:
        """Number of viewers currently attached to a printer's shared stream."""
        entry = self._streams.get(printer_id)
        return entry.viewer_count if entry is not None else 0

    def get_last_frame(self, printer_id: int) -> bytes | None:
        """Return the current frame from the shared producer, or None."""
        entry = self._streams.get(printer_id)
        if entry is not None and entry.alive and entry.frame is not None:
            return entry.frame
        return None

    async def get_existing(self, printer_id: int) -> "_SharedStream | None":
        """Return an alive, non-stale producer for *printer_id*, or ``None``.

        A producer that delivered frames but none for over
        STALE_PRODUCER_TIMEOUT is reported as missing (and left untouched), so
        the caller falls through to get_or_start(), which replaces it, instead
        of attaching a viewer to a frozen stream. get_existing_batch() keeps
        returning such entries: the grid stream's own stuck-producer detection
        kills them and schedules a backoff-governed restart.
        """
        async with self._lock:
            entry = self._streams.get(printer_id)
            if entry is not None and entry.alive and not _producer_is_stale(entry, self.STALE_PRODUCER_TIMEOUT):
                entry.last_accessed = time.monotonic()
                return entry
        return None

    async def get_existing_batch(self, printer_ids: list[int]) -> tuple[dict[int, "_SharedStream"], list[int]]:
        """Return ``(found, missing)`` for a batch of printer IDs in one pass."""
        found: dict[int, _SharedStream] = {}
        missing: list[int] = []
        now = time.monotonic()
        async with self._lock:
            for pid in printer_ids:
                entry = self._streams.get(pid)
                if entry is not None and entry.alive:
                    entry.last_accessed = now
                    found[pid] = entry
                else:
                    missing.append(pid)
        return found, missing

    def status(self) -> dict:
        """Return a snapshot of all active producers for debugging."""
        now = time.monotonic()
        producers = {}
        for pid, entry in self._streams.items():
            producers[pid] = {
                "alive": entry.alive,
                "viewers": entry.viewer_count,
                "params": entry.params_key,
                "idle_seconds": round(now - entry.last_accessed, 1),
                "frames_produced": entry.frame_seq,
            }
        return {"producer_count": len(self._streams), "producers": producers}


# Shared stream hub instance — one source per printer, many viewers
_hub = SharedStreamHub()


async def generate_chamber_mjpeg_stream(
    ip_address: str,
    access_code: str,
    fps: int = 5,
    stream_id: str | None = None,
    printer_id: int | None = None,
    raw: bool = False,
    disconnect_event: asyncio.Event | None = None,
) -> AsyncGenerator[bytes, None]:
    """Generate MJPEG stream from A1/P1 printer using chamber image protocol.

    This connects to port 6000 and reads JPEG frames using the Bambu binary protocol.
    On a broken connection it reconnects in place (bounded attempts) so the shared
    producer and all its viewers survive brief network hiccups.
    """
    logger.info("Starting chamber image stream for %s (stream_id=%s)", ip_address, stream_id)

    connection = await generate_chamber_image_stream(ip_address, access_code)
    if connection is None:
        logger.error("Failed to connect to chamber image stream for %s", ip_address)
        if not raw:
            yield (
                b"--frame\r\n"
                b"Content-Type: text/plain\r\n\r\n"
                b"Error: Camera connection failed. Check printer is on and camera is enabled.\r\n"
            )
        return

    reader, writer = connection

    # Track active connection for cleanup; register disconnect event so the
    # stop endpoint / stale-stream janitor can signal us (mirrors RTSP path)
    if stream_id:
        _state.active_chamber_streams[stream_id] = (reader, writer)
        if disconnect_event:
            _disconnect_events[stream_id] = disconnect_event

    def _stop_requested() -> bool:
        return disconnect_event is not None and disconnect_event.is_set()

    async def _close_connection() -> None:
        try:
            writer.close()
            await writer.wait_closed()
        except OSError:
            pass  # Connection already closed or broken; cleanup is best-effort

    try:
        frame_interval = 1.0 / fps if fps > 0 else 0.2
        last_frame_time = 0.0
        consecutive_timeouts = 0

        while True:
            if _stop_requested():
                logger.info("Chamber image stream disconnect requested (stream_id=%s)", stream_id)
                break

            # Read next frame
            frame = None
            broken_reason: str | None = None
            try:
                frame = await read_next_chamber_frame(reader, timeout=30.0)
            except ChamberConnectionClosed as e:
                broken_reason = str(e)

            if broken_reason is None and frame is None:
                # Timeout — retry a few times before treating the connection as broken
                consecutive_timeouts += 1
                if consecutive_timeouts >= 3:
                    broken_reason = f"stalled ({consecutive_timeouts} timeouts)"
                else:
                    continue

            if broken_reason is not None:
                if _stop_requested():
                    break
                logger.warning("Chamber image stream broken for %s: %s", stream_id, broken_reason)
                # Printer allows a single camera connection — close ours before dialing again
                await _close_connection()
                new_connection = None
                for attempt, delay in enumerate(_CHAMBER_RECONNECT_DELAYS, start=1):
                    await asyncio.sleep(delay)
                    if _stop_requested():
                        break
                    logger.info(
                        "Chamber image reconnect attempt %d/%d for %s",
                        attempt,
                        len(_CHAMBER_RECONNECT_DELAYS),
                        stream_id,
                    )
                    new_connection = await generate_chamber_image_stream(ip_address, access_code)
                    if new_connection is not None:
                        break
                if new_connection is None:
                    logger.warning("Chamber image reconnect failed for %s, stopping stream", stream_id)
                    break
                reader, writer = new_connection
                if stream_id:
                    _state.active_chamber_streams[stream_id] = (reader, writer)
                consecutive_timeouts = 0
                logger.info("Chamber image stream reconnected for %s", stream_id)
                continue

            consecutive_timeouts = 0

            # Track timestamp for stall detection; frame is served via hub for snapshots
            if printer_id is not None:
                _state.last_frame_times[printer_id] = time.monotonic()

            # Rate limiting - skip frames if needed to maintain target FPS
            current_time = time.monotonic()
            if current_time - last_frame_time < frame_interval:
                continue
            last_frame_time = current_time

            if raw:
                yield frame
            else:
                # Yield frame in MJPEG format — separate chunks to avoid copying frame
                yield (
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(frame)).encode() + b"\r\n\r\n"
                )
                yield frame
                yield b"\r\n"

    except asyncio.CancelledError:
        logger.info("Chamber image stream cancelled (stream_id=%s)", stream_id)
        raise
    except GeneratorExit:
        logger.info("Chamber image stream generator exit (stream_id=%s)", stream_id)
        raise
    except Exception as e:
        logger.exception("Chamber image stream error: %s", e)
    finally:
        # Remove from active streams
        if stream_id:
            _state.active_chamber_streams.pop(stream_id, None)
            _disconnect_events.pop(stream_id, None)

        # Only clean up timestamps if no other active stream exists for this printer
        if printer_id is not None and not _has_other_stream(printer_id):
            _state.last_frame_times.pop(printer_id, None)
            _state.stream_start_times.pop(printer_id, None)

        await _close_connection()
        logger.info("Chamber image stream stopped for %s (stream_id=%s)", ip_address, stream_id)


def _categorize_ffmpeg_error(line: str) -> str:
    """Categorize an FFmpeg stderr error line into a debug-friendly bucket."""
    lower = line.lower()
    if any(kw in lower for kw in ("broken", "corrupt", "invalid nal", "missing reference", "concealment")):
        return "decoder_corruption"
    if any(kw in lower for kw in ("overread", "bitstream", "cabac", "slice")):
        return "bitstream_error"
    if any(kw in lower for kw in ("timeout", "timed out", "connection refused", "connection reset")):
        return "network_timeout"
    if any(kw in lower for kw in ("eof", "end of file", "server returned")):
        return "stream_eof"
    if "fatal" in lower:
        return "fatal"
    if "error" in lower or "failed" in lower:
        return "generic_error"
    return "other"


async def _drain_pipe(reader) -> None:
    """Read a subprocess pipe to EOF and discard, so it can never block.

    Best-effort by design: any read failure means we cannot drain further, and
    the caller is tearing the process down regardless.
    """
    if reader is None:
        return
    try:
        while await reader.read(65536):
            pass
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — teardown must not fail on a dying pipe
        return


async def _terminate_ffmpeg(process: asyncio.subprocess.Process, stream_id: str | None = None) -> None:
    """Terminate an ffmpeg process gracefully, then kill if needed.

    Drains stdout/stderr throughout, which is load-bearing rather than hygiene.
    ffmpeg is spawned with both as pipes, and every caller of this has already
    stopped reading stdout — so by the time we get here ffmpeg is typically
    blocked in write() on a full 64 KiB pipe. Two things then go wrong:

    * SIGTERM cannot be acted on. ffmpeg's handler only sets a flag that its
      main loop polls, and a loop blocked in write() never reaches the check,
      so the whole grace period is dead time.
    * SIGKILL does kill it, but wait() cannot observe that. asyncio resolves
      Process.wait()'s waiter through BaseSubprocessTransport._try_finish(),
      which requires every pipe transport to report disconnected; paused,
      unread pipes never reach EOF, so wait() blocks with returncode already
      set. That is what made the "did not exit within Ns of SIGKILL" error
      fire on every single camera close, and unbounded it was the 12-hour
      hang in #2580.

    Draining fixes both: SIGTERM becomes actionable and the exit observable.
    Measured on an H2D: 4.0s of dead time per close before, ~0.15s after —
    which matters because the printer allows exactly one camera connection,
    so every one of those seconds was a connection nobody could use.

    Discarding what we drain is deliberate. The stream loop already reads
    stderr on its error paths (_read_ffmpeg_stderr), and it does so before
    calling this, so nothing diagnostic is lost.
    """
    if process.returncode is not None:
        _state.spawned_ffmpeg_pids.pop(process.pid, None)
        return  # Already dead

    drainers = [
        asyncio.create_task(_drain_pipe(process.stdout)),
        asyncio.create_task(_drain_pipe(process.stderr)),
    ]
    try:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=_FFMPEG_TERM_TIMEOUT)
        except TimeoutError:
            logger.warning("ffmpeg didn't terminate gracefully, killing (stream_id=%s)", stream_id)
            process.kill()
            try:
                await asyncio.wait_for(process.wait(), timeout=_FFMPEG_KILL_TIMEOUT)
            except TimeoutError:
                # Do NOT keep waiting (#2580): the caller is the stream
                # generator, and blocking here pins the fan-out pump forever.
                # The orphan janitor reaps the process later. With the pipes
                # drained this should be unreachable — see _FFMPEG_KILL_TIMEOUT.
                logger.error(
                    "ffmpeg did not exit within %.1fs of SIGKILL; abandoning wait (stream_id=%s)",
                    _FFMPEG_KILL_TIMEOUT,
                    stream_id,
                )
    except ProcessLookupError:
        pass  # Already dead
    except OSError as e:
        logger.warning("Error terminating ffmpeg: %s", e)
    finally:
        for drainer in drainers:
            drainer.cancel()
        await asyncio.gather(*drainers, return_exceptions=True)
        _state.spawned_ffmpeg_pids.pop(process.pid, None)


# The banner-stripping summariser moved to backend.app.utils.ffmpeg_output so
# the seven other places that log ffmpeg stderr could stop truncating it from
# the front (#2968). Imported under the private name this module has always
# used: _FfmpegStderrTail and the tests both reach for it by that name.
_summarize_ffmpeg_stderr = summarize_ffmpeg_stderr


async def _read_ffmpeg_stderr(process: asyncio.subprocess.Process) -> str | None:
    """Read whatever ffmpeg has written to stderr so far (best-effort).

    ffmpeg's stderr must be drained *incrementally*. A stalled-but-still-alive
    ffmpeg — the typical P2S RTSP failure, where it connects but never produces
    a frame — never closes stderr, so a plain ``stderr.read()`` (read-to-EOF)
    blocks until the wait_for timeout and returns nothing, discarding the
    banner + stream-analysis lines ffmpeg already printed. Reading in bounded
    chunks returns the buffered output promptly whether or not ffmpeg has
    exited. Returns the content with ffmpeg's boilerplate banner stripped.

    Not wired into the streaming paths in this fork: ``_drain_stderr`` below
    owns the stderr pipe for the whole life of a stream, and two concurrent
    readers on one pipe would split the output between them. Kept as the
    one-shot reader for callers that own a process outright.
    """
    if not process or not process.stderr:
        return None
    chunks: list[bytes] = []
    total = 0
    cap = 65536
    try:
        while total < cap:
            chunk = await asyncio.wait_for(process.stderr.read(8192), timeout=2.0)
            if not chunk:
                break  # EOF — ffmpeg has exited
            chunks.append(chunk)
            total += len(chunk)
    except Exception:
        # Timed out waiting for more data — ffmpeg is alive but quiet now.
        # Fall through and return whatever it already printed.
        pass
    if not chunks:
        return None
    return _summarize_ffmpeg_stderr(b"".join(chunks).decode(errors="replace")) or None


_STDERR_ERROR_KEYWORDS = (
    "error",
    "fatal",
    "failed",
    "broken",
    "timeout",
    "timed out",
    "overread",
    "corrupt",
    "invalid",
)


def _evict_printer_stderr_summary(printer_id: int, keep_stream_id: str | None = None) -> None:
    """Drop the stderr summaries of every stream_id for ``printer_id`` except ``keep_stream_id``.

    stream_ids are minted per attempt (format ``"{printer_id}-{uuid}"`` or
    ``"{printer_id}-ext-{uuid}"``), and the grid restart loop mints a fresh one
    on every retry (1.5-20s apart) — so a camera that never produces a frame
    would otherwise grow ``stderr_error_counts``/``_details``/``_recent_errors``
    by 3 entries (plus up to ``_STDERR_RECENT_CAP`` strings) per retry, forever,
    for as long as it stays unreachable, since the periodic sweep in
    ``_cleanup_stale_frame_buffers`` is keyed off ``last_frame_times`` and a
    camera that never frames never enters it.

    ``GET /camera/hub-status`` aggregates these dicts by printer_id to answer
    "why did my camera fail", so only the most recent completed attempt's
    summary needs to stay user-visible. Called from ``_drain_stderr``'s
    ``finally`` right after it records its own stream_id's summary — not at
    stream_id mint time — so the previous attempt's summary remains visible
    for the whole duration of an in-flight retry, and disappears only once the
    new attempt has actually produced one to replace it.
    """
    prefix = f"{printer_id}-"
    for key in list(_state.stderr_error_counts):
        if key.startswith(prefix) and key != keep_stream_id:
            _state.stderr_error_counts.pop(key, None)
            _state.stderr_error_details.pop(key, None)
            _state.stderr_recent_errors.pop(key, None)


async def _yield_to_loop() -> None:
    """Let every other ready task run once, as ``asyncio.sleep(0)`` would."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    loop.call_soon(fut.set_result, None)
    await fut


async def _drain_stderr(process: asyncio.subprocess.Process, stream_id: str, log_state: dict | None = None) -> None:
    """Continuously read stderr to prevent pipe buffer deadlock.

    Categorizes error lines for structured debugging.  Logs each captured error
    at INFO level so it appears in normal log output for post-mortem analysis.
    """
    error_count = 0
    categories: dict[str, int] = {}
    recent: list[str] = []
    try:
        while True:
            data = await process.stderr.read(65536)
            if not data:
                break
            # Yield between reads: a reader that never suspends (always data)
            # must not starve the loop, now that this runs from the spawn on.
            # Not asyncio.sleep(0): tests patch that module-wide.
            await _yield_to_loop()
            if log_state is not None:
                # The session reads ffmpeg's input-open and redirect lines from
                # here (upstream's stderr tail does the same): no frame is
                # served before the input is confirmed open, and a redirect
                # ffmpeg followed is refused — the camera URL was checked, its
                # target was not. ffmpeg is killed and the session ends; the
                # hub's restart budget keeps a redirecting source from looping.
                log_state["tail"] = (log_state.get("tail", b"") + data)[-_FFMPEG_STDERR_TAIL_BYTES:]
                pending = log_state.get("line", b"") + data
                lines = pending.split(b"\n")
                log_state["line"] = lines.pop()[-_FFMPEG_STDERR_TAIL_BYTES:]
                for raw_line in lines:
                    event = rtsp_log_event(raw_line)
                    if event == "redirected":
                        log_state["redirected"] = True
                        log_state["decided"].set()
                        refuse_rtsp_redirect(process, raw_line)
                        _state.stderr_error_counts[stream_id] = _state.stderr_error_counts.get(stream_id, 0) + 1
                    elif event == "open" and not log_state.get("redirected"):
                        log_state["open"] = True
                        log_state["decided"].set()
            text = data.decode("utf-8", errors="replace")
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                lower = stripped.lower()
                if any(kw in lower for kw in _STDERR_ERROR_KEYWORDS):
                    category = _categorize_ffmpeg_error(stripped)
                    categories[category] = categories.get(category, 0) + 1
                    error_count += 1
                    if len(recent) < _STDERR_RECENT_CAP:
                        recent.append(redact_url_credentials(stripped))
                    logger.warning(
                        "ffmpeg[%s][%s]: %s",
                        stream_id,
                        category,
                        redact_url_credentials(stripped),
                    )
    except asyncio.CancelledError:
        raise
    except Exception:
        pass
    finally:
        if log_state is not None:
            log_state["ended"] = True
            log_state["decided"].set()
        if error_count > 0:
            _state.stderr_error_counts[stream_id] = error_count
            _state.stderr_error_details[stream_id] = categories
            _state.stderr_recent_errors[stream_id] = recent
            logger.info(
                "ffmpeg stderr summary [%s]: %d errors — %s",
                stream_id,
                error_count,
                ", ".join(f"{k}={v}" for k, v in sorted(categories.items())),
            )
            # This attempt's summary is now recorded — evict any older
            # stream_id summaries for the same printer so hub-status keeps at
            # most one (the latest completed attempt) per printer. Done here,
            # after writing, rather than at stream_id mint time, so a
            # previous attempt's summary stays visible for the whole duration
            # of an in-flight retry.
            try:
                printer_id = int(stream_id.split("-")[0])
            except (ValueError, IndexError):
                pass
            else:
                _evict_printer_stderr_summary(printer_id, keep_stream_id=stream_id)


async def generate_rtsp_mjpeg_stream(
    ip_address: str,
    access_code: str,
    model: str | None,
    fps: int = 10,
    stream_id: str | None = None,
    printer_id: int | None = None,
    raw: bool = False,
    quality: int = 5,
    scale: float = 1.0,
    threads: int = 0,
    gpu_accel: bool = False,
    skip_frames: bool = False,
    read_timeout: float = 30.0,
    disconnect_event: asyncio.Event | None = None,
) -> AsyncGenerator[bytes, None]:
    """Generate MJPEG stream from printer camera using ffmpeg/RTSP.

    This is for X1/H2/P2 models that support RTSP streaming.

    Args:
        skip_frames: When True, adds ``-skip_frame nokey`` to tell the H.264
            decoder to only decode keyframes (I-frames).  This reduces CPU
            usage by ~80-90% per stream at the cost of lower temporal
            resolution (~0.5-1 fps from keyframes).  Ideal for grid view
            thumbnails where smooth video is unnecessary.
        read_timeout: Seconds to wait for stdout data before considering the
            stream dead.  Higher values are appropriate when *skip_frames* is
            True because keyframe-only decode can have long inter-frame gaps.
    """
    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        logger.error("ffmpeg not found - camera streaming requires ffmpeg")
        if not raw:
            yield (b"--frame\r\nContent-Type: text/plain\r\n\r\nError: ffmpeg not installed\r\n")
        return

    if not math.isfinite(quality) or not math.isfinite(scale) or not math.isfinite(fps):
        logger.warning("Non-finite stream parameter: fps=%s quality=%s scale=%s", fps, quality, scale)
        if not raw:
            yield (b"--frame\r\nContent-Type: text/plain\r\n\r\nError: invalid parameters\r\n")
        return
    quality = max(2, min(quality, 31))
    scale = max(0.1, min(scale, 1.0))

    port = get_camera_port(model)

    # Use a local TLS proxy so Python's OpenSSL handles TLS instead of
    # ffmpeg's GnuTLS.  This fixes P2S (and potentially other models)
    # dropping the RTSP session after a few seconds due to GnuTLS's
    # hardened Debian defaults rejecting TLS renegotiation.
    proxy_port, proxy_server = await create_tls_proxy(ip_address, port)

    # Register disconnect event so the stop endpoint can signal us
    if stream_id and disconnect_event:
        _disconnect_events[stream_id] = disconnect_event

    inner = _rtsp_mjpeg_frames(
        ffmpeg=ffmpeg,
        ip_address=ip_address,
        access_code=access_code,
        model=model,
        fps=fps,
        stream_id=stream_id,
        printer_id=printer_id,
        raw=raw,
        quality=quality,
        scale=scale,
        threads=threads,
        gpu_accel=gpu_accel,
        skip_frames=skip_frames,
        read_timeout=read_timeout,
        disconnect_event=disconnect_event,
        proxy_port=proxy_port,
    )
    try:
        async for chunk in inner:
            yield chunk
    finally:
        # Structural cleanup on every exit path — early spawn failure,
        # watchdog break, client disconnect — so the inner generator never
        # has to release the proxy or the event registration itself.
        with contextlib.suppress(Exception):
            await inner.aclose()
        if stream_id:
            _disconnect_events.pop(stream_id, None)
        await close_tls_proxy(proxy_server)


async def _rtsp_mjpeg_frames(
    ffmpeg: str,
    ip_address: str,
    access_code: str,
    model: str | None,
    fps: int,
    stream_id: str | None,
    printer_id: int | None,
    raw: bool,
    quality: int,
    scale: float,
    threads: int,
    gpu_accel: bool,
    skip_frames: bool,
    read_timeout: float,
    disconnect_event: asyncio.Event | None,
    proxy_port: int,
) -> AsyncGenerator[bytes, None]:
    """Inner RTSP/ffmpeg streaming loop.

    The caller (generate_rtsp_mjpeg_stream) owns the TLS proxy and the
    disconnect-event registration and releases both when this generator
    exits — no early-return path here needs manual cleanup.
    """
    camera_url = f"rtsp://bblp:{access_code}@127.0.0.1:{proxy_port}/streaming/live/1"

    # ffmpeg command to output MJPEG stream to stdout
    # -rtsp_transport tcp: Use TCP for reliability
    # -rtsp_flags prefer_tcp: Prefer TCP for RTSP
    # -timeout: Socket I/O timeout in microseconds (30 seconds)
    # -buffer_size: Larger buffer for network jitter
    # -max_delay: Maximum demuxing delay
    # -f mjpeg: Output as MJPEG
    # -q:v: Quality (2=best, 31=worst). Default 5 for full view, 15+ for grid thumbnails
    # -r: Output framerate
    # -vf scale: Downscale for grid view to save bandwidth

    # Detect VAAPI capability (cached after first call)
    use_vaapi = False
    vaapi_info = None
    if gpu_accel and not skip_frames:
        vaapi_info = await detect_vaapi_support()
        use_vaapi = vaapi_info["available"]

    # Build filter chain
    vf_filters = []
    if use_vaapi:
        if scale < 1.0:
            vf_filters.append(f"scale_vaapi=w=iw*{scale}:h=ih*{scale}")
        if not vaapi_info["has_mjpeg_encode"]:
            # No hardware JPEG encode — download frames for software encode
            vf_filters.extend(["hwdownload", "format=nv12"])
            # fps AFTER hwdownload — filter needs CPU-side frames
            vf_filters.append(f"fps={fps}")
        # Full GPU pipeline (has_mjpeg_encode=True): -r output option suffices
    else:
        # fps BEFORE scale — drops decoded frames early so scale only runs
        # at target fps. Without this, -r output option adds fps AFTER -vf
        # filters, so scale processes every decoded frame (~30fps) instead
        # of the target (~5fps for grid). ~6x CPU reduction for scale step.
        vf_filters.append(f"fps={fps}")
        if scale < 1.0:
            vf_filters.append(f"scale=iw*{scale}:ih*{scale}")

    # First call probes ffmpeg with a sync subprocess.run (cached afterwards) —
    # run in a thread so the event loop isn't blocked for up to 5s after boot.
    socket_timeout_flag = await asyncio.to_thread(rtsp_socket_timeout_flag)

    cmd = [ffmpeg, *FFMPEG_RTSP_LOGLEVEL]
    if sys.platform != "win32":
        cmd = ["nice", "-n", "10"] + cmd

    if use_vaapi:
        cmd.extend(
            [
                "-hwaccel",
                "vaapi",
                "-hwaccel_device",
                vaapi_info["device"],
                "-hwaccel_output_format",
                "vaapi",
            ]
        )
    elif gpu_accel and not skip_frames:
        # Don't combine with -skip_frame nokey — hardware decoders
        # (VideoToolbox, NVDEC) silently ignore it, decoding ALL frames.
        cmd.extend(["-hwaccel", "auto"])

    cmd.extend(
        [
            "-rtsp_transport",
            "tcp",
            "-rtsp_flags",
            "prefer_tcp",
            # Socket I/O timeout name varies by ffmpeg version (#1504); see
            # rtsp_socket_timeout_flag(). The 30s value is microseconds for
            # both names.
            f"-{socket_timeout_flag}",
            "30000000",
            "-buffer_size",
            "1024000",  # 1MB buffer
            "-max_delay",
            "500000",  # 0.5 seconds max delay
        ]
    )
    # Discard corrupt packets (prevents decode busy-loop on degraded streams)
    # and cap probe phase so FFmpeg doesn't hang on broken connections.
    cmd.extend(
        [
            "-fflags",
            "+discardcorrupt",
            "-probesize",
            "2097152",  # 2 MB
            "-analyzeduration",
            "2000000",  # 2 s in microseconds
        ]
    )
    # Disable H.264 error concealment — prevents CPU-intensive frame
    # reconstruction on degraded streams.  Without this, the decoder can
    # spike to 50-65% CPU per process trying to reconstruct damaged keyframes.
    cmd.extend(["-ec", "0"])
    # Error detection — flags corruption patterns (CRC mismatches, bitstream
    # syntax violations) so they are logged and counted.  We intentionally
    # omit +explode (which promotes warnings to fatal errors) and -xerror
    # (which exits on any decode error): a single corrupt WiFi packet should
    # cause a brief visual artifact, not a 30-60s stream outage.
    # Safety nets: -fflags +discardcorrupt (demuxer), -ec 0 (decoder),
    # CPU watchdog (kills stuck processes), frame watchdog (kills no-output).
    cmd.extend(["-err_detect", "+crccheck+bitstream+buffer"])
    # Cap decoder threads — single-threaded H.264 decode handles 1080p@30fps
    # easily (~20-30% CPU) and caps any single FFmpeg at ~100% max CPU.
    cmd.extend(["-threads", "1"])
    if skip_frames and not use_vaapi:
        # Only decode keyframes (I-frames).  Skips all P/B-frame decoding,
        # reducing CPU by ~80-90%.  Keyframes arrive every 1-2 s which is
        # sufficient for low-fps grid thumbnails.
        # Skipped with VAAPI — hardware decode handles all frames efficiently.
        cmd.extend(["-skip_frame", "nokey"])
    cmd.extend(["-i", camera_url])
    if vf_filters:
        cmd.extend(["-vf", ",".join(vf_filters)])

    if use_vaapi and vaapi_info["has_mjpeg_encode"]:
        # Full VAAPI pipeline: decode + scale + JPEG encode on GPU
        # Map q:v scale (2=best, 31=worst) → global_quality (100=best, 1=worst)
        vaapi_quality = max(1, min(100, round((32 - quality) * 100 / 30)))
        output_args = [
            "-c:v",
            "mjpeg_vaapi",
            "-global_quality",
            str(vaapi_quality),
            "-r",
            str(fps),
            "-an",
        ]
    else:
        output_args = [
            "-f",
            "mjpeg",
            "-q:v",
            str(quality),
            "-an",  # No audio
        ]
        # Only add -r when -vf doesn't already include an fps filter.
        # When fps= is in -vf, adding -r causes frame duplication —
        # especially bad with -skip_frame nokey where keyframes arrive
        # irregularly and -r pads them to the target rate at full resolution.
        if not any(f.startswith("fps=") for f in vf_filters):
            output_args.extend(["-r", str(fps)])

    if threads > 0:
        output_args.extend(["-threads", str(threads)])
    output_args.append("-")  # Output to stdout
    cmd.extend(output_args)

    logger.info(
        "Starting RTSP camera stream for %s (stream_id=%s, model=%s, fps=%s, q:v=%s, scale=%s, threads=%s, gpu_accel=%s, skip_frames=%s)",
        ip_address,
        stream_id,
        model,
        fps,
        quality,
        scale,
        threads,
        gpu_accel,
        skip_frames,
    )
    # Log full command with RTSP credentials redacted
    redacted_cmd = [redact_url_credentials(arg) for arg in cmd]
    logger.info("ffmpeg command: %s", redacted_cmd)

    semaphore = get_rtsp_semaphore()
    process = None

    # What ffmpeg's log said so far (see _drain_stderr): the session serves no
    # frame before "open", and ends on "redirected" or "ended" first.
    log_state: dict = {"decided": asyncio.Event()}

    # A one-shot capture holding the camera leaves a session opened now
    # without frames on a printer that allows one connection (#4063).
    await wait_for_inflight_capture(ip_address, _INFLIGHT_CAPTURE_WAIT)
    if disconnect_event and disconnect_event.is_set():
        return
    # Short until the first frame: a session that hangs at its start ends, and
    # the hub restarts it, instead of leaving the view blank (#4063).
    first_frame_timeout = min(read_timeout, get_camera_profile(model).rtsp_first_frame_timeout)

    # Acquire semaphore only for process creation — release before liveness sleep
    logger.debug("Waiting for RTSP semaphore (stream_id=%s)", stream_id)
    async with semaphore:
        logger.debug("Acquired RTSP semaphore (stream_id=%s)", stream_id)
        try:
            kwargs: dict = {}
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **kwargs,
            )
            # Drain stderr from the start: the pipe never fills, and the
            # input-open / redirect lines are seen before any frame is served.
            stderr_drain_task = asyncio.create_task(_drain_stderr(process, stream_id or "unknown", log_state))

            # Track active process for cleanup
            if stream_id:
                _state.active_streams[stream_id] = process
                _state.spawned_ffmpeg_pids[process.pid] = time.monotonic()
                # Pre-seed CPU baseline so watchdog only needs grace + one compare pass
                _state.ffmpeg_cpu_samples[process.pid] = (time.monotonic(), 0.0)
        except FileNotFoundError:
            logger.error("ffmpeg not found - camera streaming requires ffmpeg")
            if not raw:
                yield (b"--frame\r\nContent-Type: text/plain\r\n\r\nError: ffmpeg not installed\r\n")
            return

    # Liveness check outside semaphore — avoids 0.5s * N queuing
    await asyncio.sleep(0.5)
    if process.returncode is not None:
        # The drain owns the pipe; it ends with ffmpeg's log, or is stopped here.
        with contextlib.suppress(TimeoutError, Exception):
            await asyncio.wait_for(asyncio.shield(stderr_drain_task), 2.0)
        stderr_drain_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await stderr_drain_task
        stderr = log_state.get("tail", b"")
        # The summariser masks the access code the input URL carries (#2968).
        logger.error("ffmpeg failed immediately: %s", summarize_ffmpeg_stderr(stderr) or NO_FFMPEG_OUTPUT)
        if stream_id:
            _state.active_streams.pop(stream_id, None)
            _state.spawned_ffmpeg_pids.pop(process.pid, None)
        if not raw:
            yield (
                b"--frame\r\n"
                b"Content-Type: text/plain\r\n\r\n"
                b"Error: Camera connection failed. Check printer is on and camera is enabled.\r\n"
            )
        return

    # Semaphore released — streaming loop runs without holding it
    try:
        # Read JPEG frames from ffmpeg output
        # JPEG images start with 0xFFD8 and end with 0xFFD9
        buffer = bytearray()
        jpeg_start = b"\xff\xd8"
        jpeg_end = b"\xff\xd9"
        last_frame_yielded = time.monotonic()
        frame_watchdog_timeout = 30.0 if skip_frames else 15.0

        # A frame that differs from the one before, not any frame, is what
        # shows the picture is live: ffmpeg can repeat its last one forever
        # (#3218). The frame the previous session froze on, if any, tells a
        # still scene from a freeze (see _RTSP_STILL_RECHECK_SECONDS).
        frozen_crc = _state.frozen_frame_crc.get(printer_id) if printer_id is not None else None
        last_frame_crc: int | None = None
        last_change = time.monotonic()
        identical_frames = 0
        still_scene = False
        frozen = False
        refused = False
        input_confirmed = False

        while True:
            if disconnect_event and disconnect_event.is_set():
                logger.info("Camera stream disconnect requested (stream_id=%s)", stream_id)
                break
            if frozen or refused:
                break
            try:
                # Read chunk from ffmpeg — larger reads reduce syscalls
                chunk_timeout = first_frame_timeout if last_frame_crc is None else read_timeout
                chunk = await asyncio.wait_for(process.stdout.read(65536), timeout=chunk_timeout)

                if not chunk:
                    logger.warning("Camera stream ended (no more data)")
                    break

                buffer.extend(chunk)

                if time.monotonic() - last_frame_yielded > frame_watchdog_timeout:
                    logger.warning(
                        "Frame watchdog: no JPEG frame in %.0fs despite data flow (stream_id=%s, buffer=%d bytes)",
                        frame_watchdog_timeout,
                        stream_id,
                        len(buffer),
                    )
                    break

                if len(buffer) > _RTSP_BUFFER_LIMIT:
                    logger.error(
                        "RTSP buffer exceeded %d bytes — dropping (stream_id=%s)", _RTSP_BUFFER_LIMIT, stream_id
                    )
                    break

                # Find complete JPEG frames in buffer
                while True:
                    start_idx = buffer.find(jpeg_start)
                    if start_idx == -1:
                        # No start marker, keep last byte (could be 0xFF)
                        del buffer[: max(0, len(buffer) - 1)]
                        break

                    # Trim anything before the start marker
                    if start_idx > 0:
                        del buffer[:start_idx]

                    end_idx = buffer.find(jpeg_end, 2)  # Skip first 2 bytes
                    if end_idx == -1:
                        break

                    # Extract complete frame as immutable bytes
                    frame = bytes(buffer[: end_idx + 2])
                    del buffer[: end_idx + 2]

                    if not input_confirmed:
                        # No frame before ffmpeg reported its input open: a
                        # redirect it followed on the way (or an exit before
                        # opening) ends the session without a frame.
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(log_state["decided"].wait(), _FFMPEG_INPUT_OPEN_WAIT)
                        if not log_state.get("open"):
                            logger.error(
                                "RTSP input not confirmed open for %s (stream_id=%s), stopping the stream",
                                ip_address,
                                stream_id,
                            )
                            refused = True
                            break
                        input_confirmed = True

                    # Track timestamp for stall detection
                    now = time.monotonic()
                    last_frame_yielded = now
                    if printer_id is not None:
                        _state.last_frame_times[printer_id] = now

                    frame_crc = zlib.crc32(frame)
                    if last_frame_crc is None:
                        # First frame of this session. The same frame the
                        # last session froze on means the camera really
                        # shows that picture.
                        still_scene = frozen_crc is not None and frame_crc == frozen_crc
                        if still_scene:
                            logger.info(
                                "RTSP picture unchanged after restart for %s (stream_id=%s): "
                                "treating it as a still scene, re-checking every %.0fs",
                                ip_address,
                                stream_id,
                                _RTSP_STILL_RECHECK_SECONDS,
                            )
                        last_frame_crc = frame_crc
                        last_change = now
                    elif frame_crc != last_frame_crc:
                        last_frame_crc = frame_crc
                        last_change = now
                        identical_frames = 0
                        # The picture moves: back to the normal check.
                        if still_scene or frozen_crc is not None:
                            still_scene = False
                            frozen_crc = None
                            if printer_id is not None:
                                _state.frozen_frame_crc.pop(printer_id, None)
                    else:
                        identical_frames += 1

                    if raw:
                        yield frame
                    else:
                        yield (
                            b"--frame\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            b"Content-Length: " + str(len(frame)).encode() + b"\r\n"
                            b"\r\n"
                        )
                        yield frame
                        yield b"\r\n"

                    if now - last_change > (_RTSP_STILL_RECHECK_SECONDS if still_scene else _RTSP_FROZEN_SECONDS):
                        # End the session; the hub restarts the producer and the
                        # next session checks its first frame against this one.
                        if printer_id is not None:
                            _state.frozen_frame_crc[printer_id] = last_frame_crc
                        if still_scene:
                            logger.info(
                                "RTSP still-scene re-check for %s (stream_id=%s), restarting ffmpeg",
                                ip_address,
                                stream_id,
                            )
                        else:
                            logger.warning(
                                "RTSP output frozen for %s (stream_id=%s): %d identical frames over %.0fs, "
                                "restarting ffmpeg",
                                ip_address,
                                stream_id,
                                identical_frames,
                                now - last_change,
                            )
                        frozen = True
                        break

            except TimeoutError:
                logger.warning("Camera stream read timeout")
                break
            except asyncio.CancelledError:
                logger.info("Camera stream cancelled (stream_id=%s)", stream_id)
                raise
            except GeneratorExit:
                logger.info("Camera stream generator exit (stream_id=%s)", stream_id)
                raise

    except asyncio.CancelledError:
        logger.info("Camera stream task cancelled (stream_id=%s)", stream_id)
        raise
    except GeneratorExit:
        logger.info("Camera stream generator closed (stream_id=%s)", stream_id)
        raise
    except Exception as e:
        logger.exception("Camera stream error: %s", e)
    finally:
        # Stop stderr drain before process termination — await the cancel so
        # the task's outcome is retrieved (avoids "Task was destroyed" noise)
        stderr_drain_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await stderr_drain_task

        # Remove from active streams
        if stream_id and stream_id in _state.active_streams:
            del _state.active_streams[stream_id]

        # Only clean up timestamps if no other active stream exists for this printer
        if printer_id is not None and not _has_other_stream(printer_id):
            _state.last_frame_times.pop(printer_id, None)
            _state.stream_start_times.pop(printer_id, None)

        if process:
            if process.returncode is None:
                logger.info("Terminating ffmpeg process for stream %s", stream_id)
            # Bounded (#2580): a killed-but-unreaped ffmpeg must not hang this
            # cleanup — it would pin the hub's producer task forever. The
            # orphan janitor reaps the process later.
            await _terminate_ffmpeg(process, stream_id)

        logger.info("Camera stream stopped for %s (stream_id=%s)", ip_address, stream_id)


async def _resolve_quality_from_settings(
    db: AsyncSession, stream_count: int, mode: str = "grid"
) -> tuple[int, int, float, int, bool, bool, str]:
    """Resolve camera quality settings from DB.

    Returns (fps, quality, scale, threads, gpu_accel, skip_frames, preset_name).
    """
    # Batch both settings in one query
    result = await db.execute(select(Settings).where(Settings.key.in_(["camera_quality", "camera_gpu_accel"])))
    settings_map = {s.key: s.value for s in result.scalars()}

    raw_preset = settings_map.get("camera_quality") or "auto"
    preset_name = await resolve_camera_quality(raw_preset, stream_count)
    preset = CAMERA_QUALITY_PRESETS.get(preset_name, CAMERA_QUALITY_PRESETS["medium"])
    fps = preset[mode]["fps"]
    quality = preset[mode]["quality"]
    scale = preset[mode]["scale"]
    threads = preset["threads"]
    gpu_accel = (settings_map.get("camera_gpu_accel") or "true").lower() == "true"
    # Keyframe-only decoding for grid mode when there are multiple streams.
    # Tells ffmpeg to skip all non-keyframe H.264 decoding, cutting CPU by ~80-90%.
    # Keyframes arrive every 1-2s which is sufficient for low-fps grid thumbnails.
    skip_frames = mode == "grid" and stream_count >= 4 and preset_name in ("low", "medium")
    return fps, quality, scale, threads, gpu_accel, skip_frames, preset_name


def _check_system_load() -> float | None:
    """Return the 1-minute load average, or None if unavailable (Windows)."""
    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):
        return None


async def _ensure_producer(
    printer_id: int,
    db: AsyncSession | None,
    fps: int,
    quality: int,
    scale: float,
    printer: Printer | None = None,
    force_quality: bool = False,
    threads: int = 0,
    gpu_accel: bool = False,
    skip_frames: bool = False,
    hub: SharedStreamHub | None = None,
) -> _SharedStream | None:
    """Start or reuse a shared producer for a single printer.

    Returns the _SharedStream entry, or None if the printer doesn't exist
    or has an external camera (not supported via the hub).

    Pass an already-fetched ``printer`` to skip the DB lookup (``db`` may then
    be ``None``; it is only used to look the printer up).
    Set ``force_quality=True`` to restart the producer if params changed
    (used when a client explicitly switches quality).
    """
    hub = hub or _hub
    # Fast path: if a producer is already alive and we're not forcing a
    # quality change, grab it directly (no DB query).  This is the common case
    # when multiple clients connect to the same camera grid.
    if not force_quality:
        existing = await hub.get_existing(printer_id)
        if existing is not None:
            return existing

    if printer is None:
        if db is None:
            raise ValueError("_ensure_producer needs a db session when no printer is passed")
        result = await db.execute(select(Printer).where(Printer.id == printer_id))
        printer = result.scalar_one_or_none()
    if not printer:
        return None

    # External cameras are not supported in the multiplexed stream
    if printer.external_camera_enabled and printer.external_camera_url:
        logger.debug("Skipping grid producer for printer %s: external camera not supported in grid mode", printer_id)
        return None

    # Load gate — refuse to spawn new FFmpeg processes when system is overloaded
    load = _check_system_load()
    if load is not None and load > _SPAWN_LOAD_THRESHOLD:
        logger.warning(
            "Load gate: refusing to spawn FFmpeg for printer %d (load=%.1f, threshold=%.1f)",
            printer_id,
            load,
            _SPAWN_LOAD_THRESHOLD,
        )
        return None

    if is_chamber_image_model(printer.model):
        fps_clamped = min(max(fps, 1), 5)
        stream_generator = generate_chamber_mjpeg_stream
    else:
        fps_clamped = min(max(fps, 1), 30)
        stream_generator = generate_rtsp_mjpeg_stream

    stream_id = f"{printer_id}-{uuid.uuid4().hex[:8]}"
    gen_kwargs: dict = {
        "ip_address": printer.ip_address,
        "access_code": printer.access_code,
        "fps": fps_clamped,
        "stream_id": stream_id,
        "printer_id": printer_id,
        "raw": True,
        # Registered under stream_id by the generator so the stop endpoint and
        # the stale-stream janitor can signal a prompt, reconnect-free shutdown.
        "disconnect_event": asyncio.Event(),
    }
    if stream_generator is generate_rtsp_mjpeg_stream:
        gen_kwargs["model"] = printer.model
        gen_kwargs["quality"] = quality
        gen_kwargs["scale"] = scale
        gen_kwargs["threads"] = threads
        gen_kwargs["gpu_accel"] = gpu_accel
        gen_kwargs["skip_frames"] = skip_frames
        if skip_frames:
            gen_kwargs["read_timeout"] = 30.0

    def starter_fn():
        return stream_generator(**gen_kwargs)

    params_key = f"{fps_clamped}-{quality}-{scale}-{threads}-{gpu_accel}-{skip_frames}"
    if force_quality:
        entry = await hub.restart(printer_id, starter_fn, params_key=params_key)
    else:
        entry = await hub.get_or_start(printer_id, starter_fn, params_key=params_key)
    # Only update start time when a new producer was actually created
    if printer_id not in _state.stream_start_times:
        _state.stream_start_times[printer_id] = time.monotonic()
    return entry


async def _grid_stream_api_key_if_auth_enabled(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> "APIKey | None":
    """Resolve the calling API key for the grid stream's ``printer_ids`` filter —
    but only when auth is enabled.

    Mirrors ``require_permission_if_auth_enabled``'s own gate (auth.py:1870):
    when auth is disabled, an ``X-API-Key``/``Authorization: Bearer bb_...``
    header is not even looked at, so a stale or bogus key does not 401 a
    request that would otherwise sail through unauthenticated — matching how
    the CAMERA_VIEW permission dependency just above already treats this
    route when auth is off. Only once auth is enabled does an attached key
    get validated (and, if invalid, rejected) the normal way via
    ``validated_api_key_from_request``.
    """
    async with database.async_session() as db:
        if not await is_auth_enabled(db):
            return None
    return await validated_api_key_from_request(credentials, x_api_key)


async def _require_grid_stream_force_permission(user: User | None, api_key: APIKey | None) -> None:
    """Gate ``?force=true`` on the grid stream behind ``SETTINGS_UPDATE``.

    A forced restart tears down the shared ffmpeg producers every other wall
    and single-camera viewer is watching, so it is an administrative action
    rather than a viewing one — the same permission that changes the camera
    quality preset (which already stops every producer from the settings
    route). Plain ``camera:view`` callers keep streaming exactly as before;
    only the restart is refused.

    ``user`` / ``api_key`` are what the route's auth dependencies resolved:
    both are ``None`` when auth is disabled, so ``force`` keeps working there.
    API keys go through the normal key gate, which refuses administrative
    permissions.
    """
    if api_key is not None:
        async with database.async_session() as db:
            await authorize_api_key(db, api_key, [Permission.SETTINGS_UPDATE.value])
        return
    if user is not None and not user.has_permission(Permission.SETTINGS_UPDATE.value):
        raise HTTPException(403, f"Missing required permissions: {Permission.SETTINGS_UPDATE.value}")


@dataclasses.dataclass
class _GridConnState:
    """Per-connection state a grid stream's send loop shares with its restart
    processing. The dicts are the loop's own objects (aliased, not copied), so
    mutations on either side are visible to the other."""

    entries: dict[int, _SharedStream]
    registered_entries: dict[int, _SharedStream]
    seen_seqs: dict[int, int]
    pending_restarts: dict[int, tuple[int, float]]
    restart_history: dict[int, tuple[int, float]]
    # pid -> (background restart task, attempts when it was spawned, pass time it
    # was spawned at). A pid stays in pending_restarts while its task is in
    # flight; the task's result is adopted by a later _process_grid_restarts pass.
    restart_tasks: dict[int, tuple[asyncio.Task, int, float]] = dataclasses.field(default_factory=dict)
    # Monotonic time the wall connected: a printer deleted after it is dropped.
    opened_at: float = 0.0


def _drop_grid_printer(conn: _GridConnState, pid: int) -> None:
    """Take a printer off this wall for good (deleted, or no longer the caller's to watch)."""
    conn.entries.pop(pid, None)
    conn.pending_restarts.pop(pid, None)
    conn.restart_history.pop(pid, None)
    conn.seen_seqs.pop(pid, None)
    in_flight = conn.restart_tasks.pop(pid, None)
    if in_flight is not None:
        in_flight[0].cancel()
    registered = conn.registered_entries.pop(pid, None)
    if registered is not None:
        registered.viewer_count = max(0, registered.viewer_count - 1)


def _grid_stream_opener(user: object, api_key: APIKey | None) -> StreamOpener:
    """Who opened a camera wall, for the re-check while it runs (SECURITY.md section 2)."""
    if api_key is not None:
        return StreamOpener(auth_on=True, api_key_id=api_key.id, api_key_prefix=api_key.key_prefix)
    if isinstance(user, User):
        # started_at defaults to now: a password change after the wall opened ends it.
        return StreamOpener(auth_on=True, username=user.username)
    return StreamOpener(auth_on=False)


async def _grid_recheck(conn: _GridConnState, opener: StreamOpener) -> bool:
    """Drop every printer the opener may no longer watch. False when the check
    could not be read (never treated as allowed)."""
    for pid in list(dict.fromkeys([*conn.entries, *conn.pending_restarts])):
        allowed = await _opener_allowed(opener, pid)
        if allowed is None:
            return False
        if not allowed:
            logger.info("Camera grid: printer %d dropped, its opener may no longer watch it", pid)
            _drop_grid_printer(conn, pid)
    return True


def _log_grid_stream_stats(
    elapsed: float, now: float, stats_frames: dict[int, list[int]], preset_label: str, fps: int
) -> None:
    """Log one grid connection's bandwidth / load / cooldown stats for the last window."""
    total_bytes = sum(sum(sizes) for sizes in stats_frames.values())
    total_kbps = total_bytes / elapsed / 1024
    parts = []
    for spid in sorted(stats_frames):
        sizes = stats_frames[spid]
        if sizes:
            avg_kb = sum(sizes) / len(sizes) / 1024
            parts.append(f"p{spid}: frames={len(sizes)}, avg={avg_kb:.1f}KB")
        else:
            parts.append(f"p{spid}: frames=0")
    # Include system load and cooldown status
    load_info = ""
    load = _check_system_load()
    if load is not None:
        try:
            load1, load5, load15 = os.getloadavg()
            load_info = f", load={load1:.1f}/{load5:.1f}/{load15:.1f}"
        except (OSError, AttributeError):
            pass
    cooldown_info = ""
    if now < _state.fleet_cooldown_until:
        cooldown_info = f", cooldown={_state.fleet_cooldown_until - now:.0f}s"
    logger.info(
        "Grid stream stats (%.0fs) [preset=%s, fps=%d]: %.1f KB/s total, %d printers: %s%s%s",
        elapsed,
        preset_label,
        fps,
        total_kbps,
        len(stats_frames),
        ", ".join(parts),
        load_info,
        cooldown_info,
    )


async def _grid_restart_producer(conn: _GridConnState, pid: int) -> _SharedStream | None:
    """Background body of one grid producer restart.

    Resolves the quality preset and brings the printer's producer back with a
    fresh DB session — the endpoint's `db` may be stale hours into a stream.
    Returns the entry, or None when the restart failed (errors are logged here).
    """
    try:
        async with async_session() as restart_db:
            (
                r_fps,
                r_quality,
                r_scale,
                r_threads,
                r_gpu_accel,
                r_skip_frames,
                _r_preset,
            ) = await _resolve_quality_from_settings(restart_db, len(conn.entries) + len(conn.pending_restarts), "grid")
            # Not forced: if another viewer already brought
            # this camera back (possibly with params
            # resolved for its own stream count), adopt its
            # producer instead of killing it — forcing here
            # is what made two walls restart each other's
            # cameras indefinitely.
            return await _ensure_producer(
                pid,
                restart_db,
                r_fps,
                r_quality,
                r_scale,
                threads=r_threads,
                gpu_accel=r_gpu_accel,
                skip_frames=r_skip_frames,
            )
    except Exception:
        logger.warning("Grid restart DB/producer error for printer %d", pid, exc_info=True)
        return None


def _adopt_grid_restart(conn: _GridConnState, pid: int, entry: _SharedStream | None, attempts: int, now: float) -> None:
    """Apply one finished restart's outcome to the connection's bookkeeping.

    ``attempts`` and ``now`` are the values from the pass that spawned the
    restart, so the backoff and recovery-window math is unchanged.
    """
    if entry is not None:
        conn.entries[pid] = entry
        # Decrement old entry's viewer_count before replacing
        old_registered = conn.registered_entries.get(pid)
        if old_registered is not None and old_registered is not entry:
            old_registered.viewer_count = max(0, old_registered.viewer_count - 1)
        entry.viewer_count += 1
        conn.registered_entries[pid] = entry
        conn.seen_seqs[pid] = 0
        del conn.pending_restarts[pid]
        # Remember the cycle until the producer proves recovery
        conn.restart_history[pid] = (attempts + 1, now)
        logger.info("Grid producer restarted for printer %d (attempt %d)", pid, attempts + 1)
    else:
        # Exponential backoff with jitter: base * 2^attempt, capped
        base_delay = min(_GRID_RESTART_BASE_DELAY * (2**attempts), _GRID_RESTART_MAX_DELAY)
        delay = base_delay + random.uniform(0, base_delay * 0.3)
        conn.pending_restarts[pid] = (attempts + 1, now + delay)
        if attempts < _GRID_MAX_RESTARTS:  # past it the slow-retry warning speaks, every 10th try
            logger.warning(
                "Grid restart failed for printer %d (attempt %d/%d), next retry in %.0fs",
                pid,
                attempts + 1,
                _GRID_MAX_RESTARTS,
                delay,
            )


def _harvest_grid_restarts(conn: _GridConnState) -> set[int]:
    """Adopt every finished background restart; return the pids harvested."""
    finished = [pid for pid, (task, _attempts, _started) in conn.restart_tasks.items() if task.done()]
    for pid in finished:
        task, attempts, started_at = conn.restart_tasks.pop(pid)
        _adopt_grid_restart(conn, pid, task.result(), attempts, started_at)
    return set(finished)


def _cancel_grid_restarts(conn: _GridConnState) -> list[asyncio.Task]:
    """Cancel every in-flight restart when the connection closes (synchronous).

    Results are discarded, never adopted: a producer a finished-but-unharvested
    task brought up was never registered with this connection (viewer_count
    untouched), so there is nothing to unregister and the hub's idle timeout
    stops it unless another viewer is watching. Each cancelled task unwinds its
    own `async with async_session()` on its next loop turn, whether or not
    anyone awaits it. Returns the cancelled tasks for a best-effort await.
    """
    tasks = [task for task, _attempts, _started in conn.restart_tasks.values()]
    conn.restart_tasks.clear()
    for task in tasks:
        task.cancel()
    return tasks


async def _process_grid_restarts(conn: _GridConnState, now: float) -> None:
    """Run one pass of the grid stream's producer restart processing.

    Adopts restarts that finished since the last pass, applies the
    fleet-cooldown circuit breaker, then spawns due restarts as background
    tasks (at most _GRID_MAX_CONCURRENT_RESTARTS in flight), each with a fresh
    DB session; failures are rescheduled with exponential backoff and jitter
    when harvested. Never awaits a restart inline, so the send loop keeps
    streaming the healthy tiles while one restarts.
    """
    pending_restarts = conn.pending_restarts
    restart_tasks = conn.restart_tasks

    # A pid harvested this pass waits for the next pass before a new attempt,
    # keeping one restart attempt per printer per pass.
    harvested = _harvest_grid_restarts(conn)

    # A printer deleted while this wall was open is dropped, not restarted.
    for pid in list(pending_restarts):
        if _state.forgotten_printers.get(pid, -1.0) >= conn.opened_at:
            logger.info("Grid stream: printer %d was deleted, dropping its tile", pid)
            _drop_grid_printer(conn, pid)

    # Fleet-level circuit breaker — skip ALL restarts during fleet cooldown
    fleet_cooldown_active = now < _state.fleet_cooldown_until
    if fleet_cooldown_active and pending_restarts:
        remaining_cooldown = _state.fleet_cooldown_until - now
        if int(remaining_cooldown) % 10 == 0:  # Log every ~10s
            logger.info(
                "Fleet circuit breaker active: skipping %d pending restarts (cooldown %.0fs remaining)",
                len(pending_restarts),
                remaining_cooldown,
            )
    elif not fleet_cooldown_active:
        _state.watchdog_killed_printers.clear()  # Cooldown expired, reset

    # Process pending restarts (budget-limited to prevent thundering herd)
    if not fleet_cooldown_active:
        for pid in list(pending_restarts):
            if len(restart_tasks) >= _GRID_MAX_CONCURRENT_RESTARTS:
                break
            if pid in restart_tasks or pid in harvested:
                continue
            # Per-printer cooldown — only blocks this specific printer
            printer_cooldown_until = _state.per_printer_cooldown.get(pid, 0.0)
            if now < printer_cooldown_until:
                continue
            attempts, next_retry = pending_restarts[pid]
            if now < next_retry:
                continue
            # Past the budget the backoff is already at its cap
            # (_adopt_grid_restart), so this is the slow retry cadence: never
            # give up — a printer back from a reboot or a Wi-Fi drop must heal.
            if attempts >= _GRID_MAX_RESTARTS and (attempts - _GRID_MAX_RESTARTS) % 10 == 0:
                logger.warning(
                    "Grid producer for printer %d: %d restart attempts, slow-retrying every ~%.0fs",
                    pid,
                    attempts,
                    _GRID_RESTART_MAX_DELAY,
                )
            restart_tasks[pid] = (asyncio.create_task(_grid_restart_producer(conn, pid)), attempts, now)


@router.get("/camera/grid-stream")
async def camera_grid_stream(
    request: Request,
    ids: str = Query(..., max_length=500, description="Comma-separated printer IDs"),
    fps: int | None = Query(default=None, ge=1, le=30),
    quality: int | None = Query(default=None, ge=2, le=31),
    scale: float | None = Query(default=None, ge=0.1, le=1.0),
    force: bool = Query(False, description="Force restart producers with new quality settings"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.CAMERA_VIEW),
    api_key: APIKey | None = Depends(_grid_stream_api_key_if_auth_enabled),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Multiplexed camera stream for the camera grid.

    Streams JPEG frames for multiple printers over a SINGLE HTTP connection
    using a binary framing protocol.  This avoids the browser's
    6-connection-per-origin limit that makes the page unresponsive when many
    cameras are open.

    Binary frame format (little-endian):
        [4 bytes: printer_id][4 bytes: jpeg_length][jpeg_data]

    The frontend reads this stream with one fetch() and demuxes frames to
    the correct <canvas> element by printer ID.
    """
    if force:
        await _require_grid_stream_force_permission(_, api_key)

    # Parse printer IDs early so we know the actual stream count for quality resolution
    try:
        printer_ids = [int(x.strip()) for x in ids.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(400, "ids must be comma-separated integers")

    if not printer_ids:
        raise HTTPException(400, "No printer IDs provided")

    # Resolve the quality preset AND run the printer batch query in a short-lived
    # session so the pooled DB connection is released BEFORE we start streaming.
    # A grid stream runs for as long as the browser tab stays open (potentially
    # hours); holding a Depends(get_db, scope="function") session across it pinned one pooled
    # connection per open camera-wall tab — the single-printer stream hit the
    # exact same issue and was fixed the same way (issue #2572).
    #
    # Reference async_session via the module (not a top-level import binding) so
    # the session maker is looked up at call time — that keeps it in sync with
    # reinitialize_database() and lets the test harness's patch of
    # backend.app.core.database.async_session take effect here.
    threads = 0
    gpu_accel = False
    skip_frames = False
    preset_label = "custom"
    async with database.async_session() as db:
        # Resolve quality preset from DB when no explicit params provided
        if fps is None and quality is None and scale is None:
            fps, quality, scale, threads, gpu_accel, skip_frames, preset_label = await _resolve_quality_from_settings(
                db, len(printer_ids), "grid"
            )
            # Deliberately NOT forcing a producer restart here. The resolved
            # params depend on *this* caller's stream count (skip_frames flips
            # at 4 printers, the "auto" preset scales with the count), so two
            # walls watching different subsets — or a wall and a single-camera
            # viewer — would each restart the other's producers on connect and
            # then ping-pong forever via the dead-producer restart path below.
            # An alive producer is reused whatever its params (see
            # SharedStreamHub.get_or_start); a preset change already stops
            # every producer from the settings route, so nothing stale
            # survives it. Callers that really want a restart pass ?force=true.
        else:
            fps = fps or 5
            quality = quality or 15
            scale = scale or 0.5

        # Deduplicate while preserving order
        printer_ids = list(dict.fromkeys(printer_ids))

        if len(printer_ids) > 30:
            raise HTTPException(400, "Maximum 30 printers per grid stream")

        # The caller only ever sees the printers in its scope (#1727): an API
        # key's printer_ids allowlist within its owner's scope, or a user's
        # group-limited printers — the same boundary
        # RequirePrinterPermissionIfAuthEnabled enforces on the single-printer
        # camera routes. Ids outside it are dropped rather than rejecting the
        # whole request, so a camera wall driven by a partially-restricted
        # caller keeps working for the printers it can see. This runs AFTER
        # the 30-printer cap so the cap error a caller sees always reflects
        # the ids they actually asked for, not the filtered set.
        printer_ids = printer_scope.filter_ids(printer_ids)

        # Start producers for all requested printers.
        # First, collect IDs that already have a live producer (fast path — no DB).
        entries, need_db = await _hub.get_existing_batch(printer_ids)

        # When force=True, check existing producers for param mismatches.
        # Without this, quality preset changes are silently ignored for already-running producers.
        if force and entries:
            for pid in list(entries):
                new_entry = await _ensure_producer(
                    pid,
                    db,
                    fps,
                    quality,
                    scale,
                    force_quality=True,
                    threads=threads,
                    gpu_accel=gpu_accel,
                    skip_frames=skip_frames,
                )
                if new_entry is not None:
                    entries[pid] = new_entry

        # Single batch DB query for printers that need a new producer. Only
        # the query runs inside the session — the spawn loop below sleeps
        # between producers (0.15s each, 1s under load: up to ~30s for a full
        # wall), and doing that here pinned a pooled connection for the whole
        # stagger on every cold connect.
        printers_by_id: dict[int, Printer] = {}
        if need_db:
            result = await db.execute(select(Printer).where(Printer.id.in_(need_db)))
            printers_by_id = {p.id: p for p in result.scalars().all()}

    # Spawn producers for printers that had none, staggered to spread the
    # ffmpeg start-up cost. Runs outside the DB session (see above); the
    # printers are already fetched so _ensure_producer never touches the db.
    spawn_ids = [pid for pid in need_db if pid in printers_by_id]
    # Set when a printer that CAN stream through the hub (it exists and has no
    # external camera) got no producer: _ensure_producer's only remaining
    # refusal is the spawn-time load gate, which is transient.
    spawn_refused = False
    for i, pid in enumerate(spawn_ids):
        if i > 0:
            # Increase stagger under load to reduce spawn pressure
            load = _check_system_load()
            stagger = 1.0 if (load is not None and load > _SPAWN_LOAD_THRESHOLD * 0.5) else _GRID_SPAWN_STAGGER_DELAY
            await asyncio.sleep(stagger)
            # A tab closed or navigated away mid-stagger has no use for the
            # rest of the fleet's ffmpeg processes; whatever was spawned
            # already idles out 30s after its last viewer.
            if await request.is_disconnected():
                logger.info("Grid stream client left mid-spawn; skipping %d remaining producers", len(spawn_ids) - i)
                break
        entry = await _ensure_producer(
            pid,
            None,
            fps,
            quality,
            scale,
            printer=printers_by_id[pid],
            force_quality=force,
            threads=threads,
            gpu_accel=gpu_accel,
            skip_frames=skip_frames,
        )
        if entry is not None:
            entries[pid] = entry
        else:
            printer = printers_by_id[pid]
            if not (printer.external_camera_enabled and printer.external_camera_url):
                spawn_refused = True

    if not entries:
        if spawn_refused:
            # Printers exist but the load gate refused every producer. That is
            # transient (restart / ffmpeg start-up burst), so answer 503 and let
            # the camera wall back off and retry instead of treating a 404 as
            # terminal.
            raise HTTPException(
                503,
                "Camera producers temporarily unavailable (system under load)",
                headers={"Retry-After": str(_GRID_SPAWN_REFUSED_RETRY_AFTER)},
            )
        raise HTTPException(404, "No valid printers found")

    opener = _grid_stream_opener(_, api_key)

    async def generate():
        """Round-robin across all printers, yielding binary-framed JPEG data."""
        from backend.app.services.printer_manager import printer_manager

        frame_interval = 1.0 / fps
        # Idle/finished printers are throttled to 1 fps to save bandwidth;
        # printing printers keep the standard preset rate.
        idle_frame_interval = max(frame_interval, 1.0)
        send_intervals: dict[int, float] = {}
        last_state_check = 0.0
        # Track last seen sequence per printer to avoid sending duplicates
        seen_seqs: dict[int, int] = dict.fromkeys(entries, 0)
        # Per-printer rate limiting — stagger initial sends across frame_interval
        # so printers fire ~(frame_interval / N) apart instead of all at once
        now_init = time.monotonic()
        last_sent: dict[int, float] = {}
        for i, pid in enumerate(entries):
            last_sent[pid] = now_init - frame_interval + (frame_interval * i / max(len(entries), 1))
        # Periodic stats tracking
        stats_interval = 30.0
        stats_start = time.monotonic()
        stats_frames: dict[int, list[int]] = {pid: [] for pid in entries}

        # Per-camera restart tracking: pid -> (attempt_count, next_retry_monotonic)
        pending_restarts: dict[int, tuple[int, float]] = {}
        # pid -> (attempts_so_far, restart_time) for producers restarted by this
        # loop.  A restart only counts as recovered once the producer has
        # delivered frames for _GRID_RECOVERY_SECS — otherwise a printer that
        # dies right after spawn would reset its backoff every cycle and
        # crash-loop at the base delay forever.
        restart_history: dict[int, tuple[int, float]] = {}

        def _restart_attempts(pid: int, entry: _SharedStream, base: int, now: float) -> int:
            """Initial attempt count for a new restart cycle, escalating across
            cycles until the producer genuinely recovered."""
            prev = restart_history.get(pid)
            if prev is None:
                return base
            prev_attempts, restarted_at = prev
            if entry.frame_seq == 0 or now - restarted_at < _GRID_RECOVERY_SECS:
                return max(base, prev_attempts)
            restart_history.pop(pid, None)  # genuine recovery — reset backoff
            return base

        # Register as viewer on all entries (keyed by printer_id for clean replacement on restart)
        registered_entries: dict[int, _SharedStream] = {}
        conn = _GridConnState(
            entries=entries,
            registered_entries=registered_entries,
            seen_seqs=seen_seqs,
            pending_restarts=pending_restarts,
            restart_history=restart_history,
            opened_at=time.monotonic(),
        )
        next_recheck = conn.opened_at + STREAM_RECHECK_SECONDS
        recheck_failed = False
        for pid, entry in entries.items():
            entry.viewer_count += 1
            registered_entries[pid] = entry

        try:
            last_disconnect_check = 0.0
            while True:
                now = time.monotonic()
                # Throttle disconnect check to once per second
                if now - last_disconnect_check > 1.0:
                    if await request.is_disconnected():
                        break
                    last_disconnect_check = now

                if now >= next_recheck:
                    if await _grid_recheck(conn, opener):
                        recheck_failed = False
                        next_recheck = now + STREAM_RECHECK_SECONDS
                    elif not recheck_failed:
                        # Could not be read: one retry, then the wall ends (as _while_allowed).
                        recheck_failed = True
                        next_recheck = now + STREAM_RECHECK_RETRY_SECONDS
                    else:
                        logger.info("Camera grid stream ended: its opener could not be re-checked")
                        break

                # Refresh per-printer send intervals once per second
                if now - last_state_check > 1.0:
                    for spid in entries:
                        status = printer_manager.get_status(spid)
                        throttled = status is not None and status.state in ("IDLE", "FINISH")
                        send_intervals[spid] = idle_frame_interval if throttled else frame_interval
                    last_state_check = now

                sent_any = False
                rate_limited = False
                for pid, entry in list(entries.items()):
                    if not entry.alive:
                        # Producer died — schedule restart instead of permanent removal
                        entries.pop(pid, None)
                        if pid not in pending_restarts:
                            # If watchdog killed this printer, start with higher attempt count
                            # to accelerate backoff and avoid immediate respawn
                            initial_attempts = 2 if pid in _state.watchdog_killed_printers else 0
                            _state.watchdog_killed_printers.discard(pid)
                            initial_attempts = _restart_attempts(pid, entry, initial_attempts, now)
                            pending_restarts[pid] = (initial_attempts, now + _GRID_RESTART_BASE_DELAY)
                            logger.warning(
                                "Grid producer died for printer %d, scheduling restart (attempts=%d)",
                                pid,
                                initial_attempts,
                            )
                        continue

                    # Detect stuck producers from outside the blocked generator
                    if entry.frame_seq > 0 and entry.last_frame_produced > 0 and now - entry.last_frame_produced > 30.0:
                        logger.warning(
                            "Grid stale detection: printer %d no frame for %.0fs, killing producer",
                            pid,
                            now - entry.last_frame_produced,
                        )
                        entry.alive = False
                        if entry.task and not entry.task.done():
                            entry.task.cancel()
                        entries.pop(pid, None)
                        if pid not in pending_restarts:
                            pending_restarts[pid] = (
                                _restart_attempts(pid, entry, 0, now),
                                now + _GRID_RESTART_BASE_DELAY,
                            )
                        continue

                    # Touch last_accessed so the producer stays alive
                    entry.last_accessed = now

                    seq = entry.frame_seq
                    frame = entry.frame
                    if seq <= seen_seqs.get(pid, 0):
                        continue

                    if frame is None:
                        continue

                    # Per-printer rate limiting — skip frames that arrive too soon
                    if now - last_sent.get(pid, 0.0) < send_intervals.get(pid, frame_interval):
                        rate_limited = True
                        continue

                    seen_seqs[pid] = seq

                    # Binary header: [printer_id u32 LE][length u32 LE]
                    header = struct.pack("<II", pid, len(frame))
                    yield header + frame
                    sent_any = True
                    last_sent[pid] = now
                    # Track for periodic stats
                    if pid not in stats_frames:
                        stats_frames[pid] = []
                    stats_frames[pid].append(len(frame))

                # Periodic bandwidth stats
                elapsed = now - stats_start
                if elapsed >= stats_interval:
                    _log_grid_stream_stats(elapsed, now, stats_frames, preset_label, fps)
                    stats_start = now
                    stats_frames = {p: [] for p in entries}

                await _process_grid_restarts(conn, now)

                if not entries and not pending_restarts:
                    break

                if not entries:
                    # All producers dead, restarts pending — wait before retrying
                    await asyncio.sleep(frame_interval)
                elif sent_any:
                    # Sleep respects staggered send schedule: inter-printer gap
                    await asyncio.sleep(min(frame_interval / max(len(entries), 1), frame_interval / 4))
                elif rate_limited:
                    # Frames available but rate-limited — sleep until next eligible send
                    next_eligible = min(last_sent.get(p, 0.0) + send_intervals.get(p, frame_interval) for p in entries)
                    await asyncio.sleep(max(0.005, next_eligible - time.monotonic()))
                else:
                    # No new frames at all — wait for producer events
                    wait_tasks = [asyncio.create_task(e.frame_event.wait()) for e in entries.values()]
                    try:
                        _, pending = await asyncio.wait(
                            wait_tasks, timeout=frame_interval, return_when=asyncio.FIRST_COMPLETED
                        )
                        for t in pending:
                            t.cancel()
                            try:
                                await t
                            except (asyncio.CancelledError, Exception):
                                pass
                    except asyncio.CancelledError:
                        for t in wait_tasks:
                            t.cancel()
                            try:
                                await t
                            except (asyncio.CancelledError, Exception):
                                pass
                        raise
        finally:
            # Synchronous cleanup first: when the client disconnects, Starlette
            # cancels the enclosing anyio scope, which re-cancels every await in
            # here — nothing that matters may sit behind one.
            cancelled_restarts = _cancel_grid_restarts(conn)
            # Decrement viewer count on all entries we registered with
            for entry in registered_entries.values():
                entry.viewer_count = max(0, entry.viewer_count - 1)
            # Best-effort wait for the cancelled restarts to unwind; if the scope
            # cancels this await, they still finish on their own.
            if cancelled_restarts:
                await asyncio.gather(*cancelled_restarts, return_exceptions=True)

    return StreamingResponse(
        generate(),
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/camera/stream-token")
async def create_stream_token(
    # camera:view_own too (#3854): the stream and snapshot then check the print.
    # It goes first: with any-of, a key short of a scope is told which one by
    # the last permission tried, and camera:view's names can_read_status.
    current_user: User | None = RequireAnyPermissionIfAuthEnabled(Permission.CAMERA_VIEW_OWN, Permission.CAMERA_VIEW),
    api_key: APIKey | None = Depends(_grid_stream_api_key_if_auth_enabled),
):
    """Create a reusable token for camera stream/snapshot access.

    Returns a token valid for 60 minutes that can be appended as ?token=xxx
    to camera stream/snapshot URLs loaded via <img> tags. The token opens only
    the printers its minter may see (#1727).

    Records the issuing principal on the token (T-154 / audit-security): the
    library-thumbnail routes resolve the caller behind this same token to
    apply LIBRARY_READ_ALL/OWN scoping, mirroring how ``/ws-token`` already
    records its principal for ``verify_websocket_token``.

    Refuses printer-restricted API keys (T-001 / audit-security): the fork's
    camera routes that take this token as a bare pass must never see one
    minted for a key with ``printer_ids`` set. Unrestricted keys record their
    id so the token carries their owner's scope (#1727).
    """
    if api_key is not None and api_key.printer_ids is not None:
        raise HTTPException(403, "Stream tokens are not available for printer-restricted API keys")
    return {
        "token": await create_camera_stream_token(
            username=current_user.username if current_user is not None else None,
            api_key_id=api_key.id if api_key is not None else None,
            # Binds the token to this key (SQLite reuses a deleted key's id)
            api_key_prefix=api_key.key_prefix if api_key is not None else None,
        )
    }


# How often an open stream checks that its opener may still watch: a live view
# runs for hours on a token checked once, and a session ending, a key disabled
# or a Cam Wall token revoked must stop it.
STREAM_RECHECK_SECONDS = 30.0
# A re-check that could not be read (the database briefly unavailable) is
# tried once more after this; only a second failure in a row ends the stream.
STREAM_RECHECK_RETRY_SECONDS = 5.0


async def _opener_allowed(opener: StreamOpener, printer_id: int) -> bool | None:
    """The stream re-check; None when it could not be read. Unknown is never
    allowed: _while_allowed retries once, then ends the stream (SECURITY.md section 2)."""
    try:
        return await stream_opener_still_allowed(opener, printer_id)
    except Exception:  # could not be read; never treated as allowed
        return None


async def _while_allowed(frames, opener: StreamOpener, printer_id: int):
    """Pass the stream's chunks on until its opener may no longer watch."""
    next_check = time.monotonic() + STREAM_RECHECK_SECONDS
    failed = False
    async with contextlib.aclosing(frames) as chunks:
        async for chunk in chunks:
            # Opened on camera:view_own for one print (#3854): it ends as soon
            # as a print starts or ends on the printer, not at the re-check.
            if opener.own_run_id is not None and print_changes(printer_id) != opener.own_print_changes:
                logger.info("Camera stream for printer %s ended: the print it was opened for is over", printer_id)
                return
            if time.monotonic() >= next_check:
                started = time.monotonic()
                allowed = await _opener_allowed(opener, printer_id)
                if allowed is None and not failed:
                    # Could not be read: one retry, timed from when this check
                    # began. Due already (it failed slowly, a pool timeout)?
                    # Then now, with no frame in between.
                    failed = True
                    next_check = started + STREAM_RECHECK_RETRY_SECONDS
                    if time.monotonic() < next_check:
                        yield chunk
                        continue
                    # The re-check is shielded, so a viewer who left while it
                    # waited is only told now: let that land before a second
                    # shielded wait, which would keep the stream (#3515).
                    await anyio.lowlevel.checkpoint()
                    allowed = await _opener_allowed(opener, printer_id)
                if not allowed:
                    logger.info("Camera stream for printer %s ended: its opener may no longer watch", printer_id)
                    return
                failed = False
                next_check = time.monotonic() + STREAM_RECHECK_SECONDS
            yield chunk


@router.get("/{printer_id}/camera/stream")
async def camera_stream(
    printer_id: int,
    request: Request,
    fps: int | None = Query(default=None, ge=1, le=30),
    quality: int | None = Query(default=None, ge=2, le=31),
    scale: float | None = Query(default=None, ge=0.1, le=1.0),
    opener: StreamOpener = RequireCameraStreamTokenOrOwnPrintIfAuthEnabled,
    viewer: ViewerId = None,
):
    """Stream live video from printer camera as MJPEG.

    This endpoint returns a multipart MJPEG stream consumed via fetch() + auth
    headers and rendered to a canvas element.

    Requires a stream token query param (?token=xxx) when auth is enabled.

    Uses external camera if configured, otherwise uses built-in camera:
    - External: MJPEG, RTSP, or HTTP snapshot
    - A1/P1: Chamber image protocol (port 6000)
    - X1/H2/P2: RTSP via ffmpeg (port 322)

    Args:
        printer_id: Printer ID
        fps: Target frames per second (default: 10, max: 30)
    """
    # Resolve the quality preset AND fetch the printer in a short-lived session so
    # the pooled DB connection is released BEFORE we start streaming. A live MJPEG
    # stream runs for as long as the browser tab stays open (potentially hours);
    # holding a Depends(get_db, scope="function") session across it pinned one pooled connection per
    # open camera tab per printer — a top contributor to pool exhaustion on large
    # farms (issue #2572). Everything below reads only scalar attributes (model,
    # ip_address, access_code, external_camera_*) — no lazy loads.
    #
    # Reference async_session via the module (not a top-level import binding) so
    # the session maker is looked up at call time — that keeps it in sync with
    # reinitialize_database() and lets the test harness's patch of
    # backend.app.core.database.async_session take effect here.
    threads = 0
    gpu_accel = False
    async with database.async_session() as db:
        # Resolve quality preset from DB when no explicit params provided
        if fps is None and quality is None and scale is None:
            fps, quality, scale, threads, gpu_accel, _skip, _preset = await _resolve_quality_from_settings(
                db, 1, "single"
            )
        else:
            fps = fps or 10
            quality = quality or 5
            scale = scale or 1.0

        printer = await get_printer_or_404(printer_id, db)

    # Check for external camera first
    if printer.external_camera_enabled and printer.external_camera_url:
        from backend.app.services.external_camera import generate_mjpeg_stream

        # Limit external camera FPS to reduce browser load
        fps = min(max(fps, 1), 15)
        logger.info(
            "Using external camera (%s) for printer %s at %s fps", printer.external_camera_type, printer_id, fps
        )

        # Register the stream into the SAME registries the RTSP/chamber paths use
        # (#2675) so `/camera/stop` and cleanup_orphaned_streams can find and kill
        # a leaked ffmpeg holding a USB device open. Before this, external streams
        # only tracked _active_external_streams and were structurally invisible to
        # both the stop endpoint and the janitor. The stream_id keeps the
        # `{printer_id}-` prefix both scanners key on, plus a unique suffix so two
        # concurrent viewers of one printer don't clobber each other's entry.
        stream_id = f"{printer_id}-ext-{uuid.uuid4().hex[:8]}"
        stop_event = asyncio.Event()
        _disconnect_events[stream_id] = stop_event
        # Track stream start
        _state.stream_start_times[printer_id] = time.monotonic()

        frame_interval = 1.0 / fps if fps > 0 else 0.1
        last_yield_time = time.monotonic()

        # Mutable holder so the wrapper's finally can unregister whatever process
        # is currently registered (the RTSP path may respawn across reconnects).
        current_proc: dict[str, asyncio.subprocess.Process] = {}

        def _register_external_process(proc: asyncio.subprocess.Process) -> None:
            prev = current_proc.get("proc")
            if prev is not None and prev.pid != proc.pid:
                _state.spawned_ffmpeg_pids.pop(prev.pid, None)
            current_proc["proc"] = proc
            _state.active_streams[stream_id] = proc
            # monotonic, not wall clock: every other writer of this map uses it
            # and the janitor compares the two.
            _state.spawned_ffmpeg_pids[proc.pid] = time.monotonic()
            _state.stream_last_frame_times[stream_id] = time.time()

        def _publish_external_frame(frame: bytes) -> None:
            """Make the live frame reusable by one-shot consumers (#2707): the
            raw frame, not the multipart chunk, as those consumers expect."""
            if not stop_event.is_set():
                _state.last_frames[printer_id] = frame

        single_reader = not printer.external_camera_snapshot_url

        async def external_stream_wrapper():
            """Wrap external stream to track start/stop and update frame times."""
            nonlocal last_yield_time
            try:
                # Counted here, not in the handler: a body that never starts (the
                # client left first) never runs the finally that uncounts it.
                _active_external_streams[printer_id] = _active_external_streams.get(printer_id, 0) + 1
                if single_reader:
                    _external_live_readers[printer_id] = _external_live_readers.get(printer_id, 0) + 1
                if viewer:
                    _stream_viewers[stream_id] = viewer
                # Chamber light while the viewer watches (#1655).
                async with (
                    camera_light(printer, wait=False),
                    contextlib.aclosing(
                        generate_mjpeg_stream(
                            printer.external_camera_url,
                            # None and "" take the same branch in generate_mjpeg_stream.
                            printer.external_camera_type or "",
                            fps,
                            gpu_accel=gpu_accel,
                            quality=quality,
                            threads=threads,
                            on_process=_register_external_process,
                            on_frame=_publish_external_frame,
                            stop_event=stop_event,
                        )
                    ) as frames,
                ):
                    async for frame in frames:
                        # Set by forget_printer: an MJPEG or snapshot camera runs
                        # no process a stop could kill, and only checks it
                        # between sessions.
                        if stop_event.is_set():
                            break
                        # Rate limit to prevent overwhelming browser
                        current_time = time.monotonic()
                        elapsed = current_time - last_yield_time
                        if elapsed < frame_interval:
                            await asyncio.sleep(frame_interval - elapsed)
                        last_yield_time = time.monotonic()
                        _state.last_frame_times[printer_id] = last_yield_time
                        _state.stream_last_frame_times[stream_id] = time.time()
                        yield frame
            finally:
                # Best-effort unregister. If an abrupt disconnect skips this
                # finally, the registry entries persist — which is exactly what
                # lets the stop endpoint / janitor reap the leaked process.
                stop_event.set()
                proc = current_proc.get("proc")
                if proc is not None:
                    _state.spawned_ffmpeg_pids.pop(proc.pid, None)
                _state.active_streams.pop(stream_id, None)
                _disconnect_events.pop(stream_id, None)
                _state.stream_last_frame_times.pop(stream_id, None)
                _stream_viewers.pop(stream_id, None)
                if single_reader:
                    readers = _external_live_readers.get(printer_id, 0) - 1
                    if readers > 0:
                        _external_live_readers[printer_id] = readers
                    else:
                        _external_live_readers.pop(printer_id, None)
                remaining = _state.active_external_streams.get(printer_id, 0) - 1
                if remaining > 0:
                    _state.active_external_streams[printer_id] = remaining
                else:
                    _state.active_external_streams.pop(printer_id, None)
                    # The buffered frame and the per-printer timings go with the
                    # printer's last external stream, not before: the other
                    # viewers' stall detection needs them (upstream's
                    # _release_printer_frame_state).
                    if not _hub.is_active(printer_id):
                        _state.last_frames.pop(printer_id, None)
                        _state.last_frame_times.pop(printer_id, None)
                        _state.stream_start_times.pop(printer_id, None)
                logger.info("External camera stream ended for printer %s", printer_id)

        return StreamingResponse(
            _while_allowed(external_stream_wrapper(), opener, printer_id),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    # Clamp fps for viewer rate limiting (producer uses its own clamped value)
    if is_chamber_image_model(printer.model):
        fps = min(max(fps, 1), 5)
    else:
        fps = min(max(fps, 1), 30)

    # Reuse the shared producer start logic (skips external-camera check
    # since we already handled it above).
    entry = await _ensure_producer(
        printer_id, db, fps, quality, scale, printer=printer, threads=threads, gpu_accel=gpu_accel, hub=_hub
    )
    if entry is None:
        raise HTTPException(503, "Failed to start camera stream")
    frames = _hub.make_viewer(entry, fps)

    # Wrap with disconnect detection so the response stops promptly when
    # the client goes away (page refresh, tab close).  Without this,
    # Starlette keeps iterating the viewer and buffering frames for a dead
    # connection, blocking the event loop and exhausting connection slots.
    async def with_disconnect_check():
        last_disconnect_check = 0.0
        # Chamber light while this viewer watches (#1655). Held per viewer, so
        # it goes off once the last one leaves.
        async with camera_light(printer, wait=False):
            # A viewer's /camera/stop ends its own stream from here (#4002):
            # Safari keeps the MJPEG connection open after the view is closed.
            with _viewer_stream(printer_id, viewer) as stop_event:
                async for chunk in frames:
                    if stop_event is not None and stop_event.is_set():
                        break
                    now = time.monotonic()
                    if now - last_disconnect_check > 1.0:
                        if await request.is_disconnected():
                            break
                        last_disconnect_check = now
                    yield chunk

    return StreamingResponse(
        _while_allowed(with_disconnect_check(), opener, printer_id),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@router.post("/{printer_id}/camera/stop")
async def stop_camera_stream(
    printer_id: int,
    _: None = RequireCameraViewOrOwnPrintIfAuthEnabled,
    viewer: ViewerId = None,
):
    """Hint that a single viewer has disconnected.

    The shared producer (SharedStreamHub) is NOT stopped here while other
    viewers remain — it auto-stops after 30 s with no active viewers.
    Killing the shared producer would break other viewers (grid on another
    computer, embedded viewer, etc.).

    Non-shared streams and viewer-less chamber connections are stopped
    immediately (the chamber protocol holds the printer's only camera slot).

    POST only (sendBeacon compatibility).
    Reference-count guard: every viewer of a printer subscribes to the same
    fan-out broadcaster, so a force-shutdown triggered by ONE leaving viewer
    used to kill the others' streams (cam-wall tile froze when a user opened
    then closed the embedded viewer). If any subscriber is still attached,
    skip the force-teardown — the broadcaster's natural grace-shutdown (5 s
    after subscribers drop to 0) handles cleanup when the leaving viewer's
    HTTP connection actually closes.

    External cameras do not use the fan-out. A viewer passes its id (the one it
    opened its stream with): its own external streams end at once (also one
    whose cleanup was skipped, #2675), as does any that sends no frames; other
    viewers' live streams keep running. Without an id (an older frontend) every
    stream of the printer ends, as before.
    """
    # The viewer's own hub streams end at their next frame (#4002); the hub
    # stops the camera once nobody watches.
    ended = _stop_viewer_streams(printer_id, viewer) if viewer else 0
    stopped = await _stop_printer_streams(printer_id, viewer=viewer)
    logger.info(
        "Camera stop hint for printer %s (stopped %s, viewer streams ended %s, hub=%s)",
        printer_id,
        stopped,
        ended,
        _hub.is_active(printer_id),
    )
    return {"stopped": stopped}


async def forget_printer(printer_id: int) -> None:
    """End a deleted printer's streams and drop its frames.

    Viewers still attached are cut off: the next printer given the id (SQLite
    reuses it) would otherwise join the old printer's feed, and snapshots read
    its last frame.
    """
    # The shared producer too (it holds the printer's last frame): a stop hint
    # leaves it to its idle timeout, a delete may not.
    _state.forgotten_printers[printer_id] = time.monotonic()
    await _hub.stop(printer_id)
    await _stop_printer_streams(printer_id)
    # External MJPEG and snapshot streams run no process the stop finds; they end
    # at their next frame once told to. Not in _stop_printer_streams: the stop
    # route would end every other viewer's stream of the printer with them.
    for stream_id, event in list(_disconnect_events.items()):
        if stream_id.startswith(f"{printer_id}-"):
            event.set()
    _state.last_frames.pop(printer_id, None)
    _state.last_frame_times.pop(printer_id, None)
    _state.stream_start_times.pop(printer_id, None)
    _state.active_external_streams.pop(printer_id, None)
    _state.frozen_frame_crc.pop(printer_id, None)
    _external_live_readers.pop(printer_id, None)


async def _stop_printer_streams(printer_id: int, *, viewer: str | None = None) -> int:
    """Stop the stream processes of a printer that the shared hub does not own.

    With a viewer (a viewer's /camera/stop), external camera streams other
    viewers opened and that still send frames are left running; that viewer's
    own streams end, and so does any external stream that sent nothing for
    STOP_STALE_EXTERNAL_SECONDS (stuck, or orphaned by a skipped cleanup, #2675).
    """
    stopped = 0
    now = time.time()

    # Stop ffmpeg/RTSP streams — skip hub-owned processes (hub manages its own lifecycle)
    hub_owns_printer = _hub.is_active(printer_id)
    to_remove = []
    for stream_id, process in list(_state.active_streams.items()):
        if stream_id.startswith(f"{printer_id}-"):
            if hub_owns_printer:
                continue
            if viewer is not None and stream_id.startswith(f"{printer_id}-ext-"):
                last_frame = _stream_last_frame_times.get(stream_id)
                stale = last_frame is None or now - last_frame >= STOP_STALE_EXTERNAL_SECONDS
                if _stream_viewers.get(stream_id) != viewer and not stale:
                    logger.info("Leaving external camera stream %s running: another viewer's", stream_id)
                    continue
            to_remove.append(stream_id)
            # Signal the generator to stop reconnecting BEFORE killing the process
            event = _disconnect_events.get(stream_id)
            if event:
                event.set()
            if process.returncode is None:
                # Shared helper, not an inline copy: it bounds the post-kill
                # wait (#2580) — a killed-but-unreaped ffmpeg used to hang this
                # request forever, exactly when the user hit Stop to recover a
                # stuck stream.
                await _terminate_ffmpeg(process, stream_id)
                stopped += 1
                logger.info("Terminated ffmpeg process for stream %s", stream_id)
            _state.spawned_ffmpeg_pids.pop(process.pid, None)

    for stream_id in to_remove:
        _state.active_streams.pop(stream_id, None)
        # The generator's finally pops this too, but an abrupt client disconnect
        # can skip that finally — and then the event would live forever.
        _disconnect_events.pop(stream_id, None)
        _stream_last_frame_times.pop(stream_id, None)
        _stream_viewers.pop(stream_id, None)

    # Stop chamber image streams.  Like the RTSP path above, hub-owned
    # connections with viewers still attached are left alone — closing the
    # shared connection would break those viewers.  With no viewers left we
    # stop immediately so the printer's single camera slot frees up right
    # away instead of after the hub's 30s idle timeout.
    to_remove_chamber = []
    for stream_id, (_reader, writer) in list(_state.active_chamber_streams.items()):
        if stream_id.startswith(f"{printer_id}-"):
            if hub_owns_printer and _hub.viewer_count(printer_id) > 0:
                continue
            to_remove_chamber.append(stream_id)
            # Signal the generator to stop (prevents in-place reconnect)
            event = _disconnect_events.get(stream_id)
            if event:
                event.set()
            try:
                writer.close()
                stopped += 1
                logger.info("Closed chamber image connection for stream %s", stream_id)
            except OSError as e:
                logger.warning("Error stopping chamber stream %s: %s", stream_id, e)

    for stream_id in to_remove_chamber:
        _state.active_chamber_streams.pop(stream_id, None)

    # NOTE: We intentionally do NOT call _hub.stop() here.  The shared
    # producer manages its own lifecycle via an idle timeout (30 s with
    # no viewer polling).  Killing it on a single viewer disconnect would
    # tear down the ffmpeg process that other viewers are still using,
    # causing unnecessary process churn and visual glitches.
    return stopped


@router.get("/{printer_id}/camera/snapshot")
async def camera_snapshot(
    printer_id: int,
    _: None = RequireCameraStreamTokenOrOwnPrintIfAuthEnabled,
):
    """Capture a single frame from the printer camera.

    Returns a JPEG image.

    Requires a stream token query param (?token=xxx) when auth is enabled.
    """
    # Fetch the printer in a short-lived session and release the pooled DB
    # connection BEFORE the camera capture below (up to 15s, longer under a
    # saturated FTP/camera pool). Holding a Depends(get_db, scope="function") session across the
    # grab pinned one connection per snapshot — and the cam wall polls this
    # per tile every 8s — so overlapping captures could pile up connections on
    # a large farm (issue #2572, sibling of the camera_stream fix). Everything
    # below reads only already-loaded scalar columns (expire_on_commit=False).
    async with database.async_session() as db:
        printer = await get_printer_or_404(printer_id, db)

    # Chamber light for the picture (#1655). Home Assistant and other
    # automations take their pictures here.
    async with camera_light(printer):
        return await _snapshot_response(printer_id, printer)


async def _snapshot_response(printer_id: int, printer: Printer) -> Response:
    """The capture behind ``camera_snapshot``."""
    import tempfile
    from pathlib import Path

    # Check for external camera first
    if printer.external_camera_enabled and printer.external_camera_url:
        from backend.app.services.external_camera import capture_frame

        frame_data = await capture_frame(
            printer.external_camera_url,
            printer.external_camera_type,
            timeout=15,
            snapshot_url=printer.external_camera_snapshot_url,
        )
        if not frame_data:
            raise HTTPException(
                status_code=503,
                detail="Failed to capture frame from external camera.",
            )
        return Response(
            content=frame_data,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Content-Disposition": f'inline; filename="snapshot_{printer_id}.jpg"',
            },
        )

    # Reuse the fan-out broadcaster's buffered frame when a viewer is already
    # watching — avoids opening a second concurrent RTSP socket on printers
    # that allow only one camera connection (e.g. X2D firmware 01.01.00.00;
    # see #1271). Buffered frame is <1s old while a viewer is connected.
    buffered = try_get_active_buffered_frame(printer_id)
    if buffered:
        return Response(
            content=buffered,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Content-Disposition": f'inline; filename="snapshot_{printer_id}.jpg"',
            },
        )

    # Create temporary file for the snapshot (0600 so only the app user can read it)
    fd, tmp_name = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    temp_path = Path(tmp_name)
    temp_path.chmod(0o600)

    try:
        success = await capture_camera_frame(
            ip_address=printer.ip_address,
            access_code=printer.access_code,
            model=printer.model,
            output_path=temp_path,
            timeout=15,
        )

        if not success:
            raise HTTPException(
                status_code=503,
                detail="Failed to capture camera frame. Ensure printer is on and camera is enabled.",
            )

        # Read and return the image
        image_data = await asyncio.to_thread(temp_path.read_bytes)

        return Response(
            content=image_data,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Content-Disposition": f'inline; filename="snapshot_{printer_id}.jpg"',
            },
        )
    finally:
        # Clean up temp file
        if temp_path.exists():
            temp_path.unlink()


async def _require_webrtc_printer_access(
    printer_id: int,
    printer_scope: PrinterScope = RequestPrinterScope,
) -> None:
    """Enforce the caller's printer scope (#1727) on the WebRTC offer.

    Same boundary as ``RequirePrinterPermissionIfAuthEnabled``: an API key's
    ``printer_ids`` allowlist within its owner's scope, or a user's
    group-limited printers. With auth disabled the scope is every printer, so
    auth-off requests keep sailing through exactly as they did under the plain
    CAMERA_VIEW dependency.
    """
    printer_scope.ensure(printer_id)


@router.post("/{printer_id}/camera/webrtc")
async def webrtc_offer(
    printer_id: int,
    body: "WebRTCOfferRequest" = Body(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.CAMERA_VIEW),
    __: None = Depends(_require_webrtc_printer_access),
):
    """Exchange WebRTC SDP offer/answer via go2rtc for zero-transcode streaming.

    Only works for RTSP-capable printers (X1/H2/P2 series) when camera_engine
    is set to 'go2rtc'.
    """
    from backend.app.services.camera import build_camera_url, supports_rtsp
    from backend.app.services.go2rtc import go2rtc_service

    if not go2rtc_service.ready:
        raise HTTPException(503, "go2rtc is not ready. It may still be starting up, or is not installed.")

    printer = await get_printer_or_404(printer_id, db)

    if not supports_rtsp(printer.model):
        raise HTTPException(400, "This printer model does not support RTSP/WebRTC (use MJPEG instead)")

    # Register stream source with go2rtc
    rtsp_url = build_camera_url(printer.ip_address, printer.access_code, printer.model)
    registered = await go2rtc_service.ensure_stream(printer_id, rtsp_url)
    if not registered:
        raise HTTPException(503, "Failed to register stream with go2rtc")

    # Proxy the SDP offer
    sdp_offer = body.sdp

    stream_name = f"printer_{printer_id}"
    answer = await go2rtc_service.webrtc_offer(stream_name, sdp_offer)
    if not answer:
        raise HTTPException(503, "go2rtc failed to generate WebRTC answer")

    return answer


# Close codes for the MSE relay. 4401 matches /ws (the SPA refetches a token);
# 1013 "try again later" and 1008 "policy violation" are RFC 6455 codes.
_MSE_CLOSE_UNAUTHORIZED = 4401
_MSE_CLOSE_UNAVAILABLE = 1013
_MSE_CLOSE_REFUSED = 1008


def _is_mse_request(text: str) -> bool:
    try:
        message = json.loads(text)
    except ValueError:
        return False
    return isinstance(message, dict) and message.get("type") == "mse"


async def _relay_mse(client: WebSocket, upstream) -> None:
    """Pump MSE requests browser → go2rtc and fMP4 frames go2rtc → browser
    until either side hangs up."""

    async def client_to_upstream() -> None:
        while True:
            message = await client.receive()
            if message["type"] == "websocket.disconnect":
                return
            text = message.get("text")
            if text is not None and _is_mse_request(text):
                await upstream.send(text)

    async def upstream_to_client() -> None:
        async for frame in upstream:
            if isinstance(frame, bytes):
                await client.send_bytes(frame)
            else:
                await client.send_text(frame)

    tasks = [asyncio.create_task(client_to_upstream()), asyncio.create_task(upstream_to_client())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for task in done:
        exc = task.exception()
        if exc is not None and not isinstance(exc, WebSocketDisconnect | WebSocketException | OSError):
            logger.warning("go2rtc MSE relay ended with an error: %s", exc)


@router.websocket("/{printer_id}/camera/mse")
async def camera_mse_stream(websocket: WebSocket, printer_id: int, token: str | None = Query(default=None)) -> None:
    """Relay go2rtc's MSE stream (fragmented MP4 over WebSocket) to the browser.

    The WebRTC path hands the browser go2rtc's host candidates — LAN addresses
    on :8555 — so it only works when the browser can reach that port. Behind
    an HTTP-only path (a Cloudflare tunnel, a reverse proxy elsewhere) the
    media never connects. The frontend falls back to this route, which carries
    the same H.264 (no transcoding) over the app's own origin.

    Auth mirrors the MJPEG stream: a camera stream token (``?token=``) when
    auth is enabled, checked before ``accept()``.
    """
    from backend.app.services.camera import build_camera_url, supports_rtsp

    try:
        async with async_session() as db:
            auth_required = await is_auth_enabled(db)
    except Exception:  # SEC-AUTH-EXC: DB failure on auth probe → fail-closed, as /ws does
        logger.error("MSE relay auth probe failed; refusing connection", exc_info=True)
        await websocket.close(code=_MSE_CLOSE_UNAUTHORIZED)
        return
    if auth_required:
        # The token's minter may not see this printer (#1727): refused like a
        # bad token, so the relay says nothing about which ids exist.
        scope = await verify_camera_stream_token(token) if token else None
        if scope is None or not scope.allows(printer_id):
            await websocket.close(code=_MSE_CLOSE_UNAUTHORIZED)
            return

    if not go2rtc_service.ready:
        await websocket.close(code=_MSE_CLOSE_UNAVAILABLE)
        return

    async with async_session() as db:
        printer = await db.get(Printer, printer_id)
    if printer is None or not supports_rtsp(printer.model):
        await websocket.close(code=_MSE_CLOSE_REFUSED)
        return

    rtsp_url = build_camera_url(printer.ip_address, printer.access_code, printer.model)
    if not await go2rtc_service.ensure_stream(printer_id, rtsp_url):
        await websocket.close(code=_MSE_CLOSE_UNAVAILABLE)
        return

    accepted = False
    try:
        # go2rtc sends a keyframe fragment as one message; the 1 MiB default can
        # be too small for a high-bitrate I-frame.
        async with _open_go2rtc_ws(
            go2rtc_service.ws_url(f"printer_{printer_id}"), max_size=16 * 1024 * 1024
        ) as upstream:
            await websocket.accept()
            accepted = True
            await _relay_mse(websocket, upstream)
    except (OSError, WebSocketException) as e:
        logger.warning("go2rtc MSE socket failed for printer %s: %s", printer_id, e)
    finally:
        with contextlib.suppress(Exception):
            await websocket.close(code=1000 if accepted else _MSE_CLOSE_UNAVAILABLE)


@router.get("/{printer_id}/camera/test")
async def test_camera(
    printer_id: int,
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.CAMERA_VIEW),
):
    """Test camera connection for a printer.

    Returns success status and any error message.
    """
    # A short session, released before the capture (RC-C10, as #2572).
    async with database.async_session() as db:
        printer = await get_printer_or_404(printer_id, db)

    result = await test_camera_connection(
        ip_address=printer.ip_address,
        access_code=printer.access_code,
        model=printer.model,
    )

    return result


@router.post("/{printer_id}/camera/diagnose")
async def diagnose_camera_route(
    printer_id: int,
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.CAMERA_VIEW),
):
    """Run staged diagnostics for a printer's camera path.

    Returns a structured result the frontend renders inline so users can
    self-diagnose "connection lost" before opening a ticket. See
    ``camera_diagnose`` for stage details and the live-stream shortcut.
    """
    import time

    from backend.app.services.camera_diagnose import diagnose_camera

    # A short session, released before the capture (RC-C10, as #2572).
    async with database.async_session() as db:
        printer = await get_printer_or_404(printer_id, db)

    # Look up live-stream evidence so the diagnostic can short-circuit
    # instead of fighting a viewer for the printer's single camera slot.
    has_live = is_stream_active(printer_id)
    last_ts = _state.last_frame_times.get(printer_id) if has_live else None
    live_age = (time.time() - last_ts) if (has_live and last_ts) else None

    result = await diagnose_camera(
        ip_address=printer.ip_address,
        access_code=printer.access_code,
        model=printer.model,
        printer_id=printer_id,
        has_live_stream=has_live,
        live_frame_age_seconds=live_age,
    )
    return result.to_dict()


@router.get("/{printer_id}/camera/access")
async def camera_access(
    printer_id: int,
    allowed: bool = RequireCameraViewAccessIfAuthEnabled,
):
    """Whether the caller may open this printer's camera now (#3854).

    Always with camera:view. With camera:view_own only while the print open on
    the printer came from a queue job of theirs; the printer card asks this to
    enable its camera button.
    """
    return {"allowed": allowed}


@router.get("/{printer_id}/camera/status")
async def camera_status(
    printer_id: int,
    _: None = RequireCameraViewOrOwnPrintIfAuthEnabled,
):
    """Get the status of an active camera stream.

    Returns whether a stream is active and when the last frame was received.
    Used by the frontend to detect stalled streams and auto-reconnect.
    """
    # Check if there's an active stream for this printer
    # Check shared hub first (O(1) lookup) before falling back to linear scans
    has_active_stream = _hub.is_active(printer_id)

    # Check external camera streams
    if not has_active_stream and printer_id in _state.active_external_streams:
        has_active_stream = True

    # Check ffmpeg/RTSP streams
    if not has_active_stream:
        for stream_id in _state.active_streams:
            if stream_id.startswith(f"{printer_id}-"):
                process = _state.active_streams[stream_id]
                if process.returncode is None:
                    has_active_stream = True
                    break

    # Check chamber image streams
    if not has_active_stream:
        for stream_id in _state.active_chamber_streams:
            if stream_id.startswith(f"{printer_id}-"):
                has_active_stream = True
                break

    # Get timing information (all timestamps use time.monotonic())
    current_time = time.monotonic()
    last_frame_time = _state.last_frame_times.get(printer_id)
    stream_start_time = _state.stream_start_times.get(printer_id)

    # Calculate seconds since last frame
    seconds_since_frame = None
    if last_frame_time is not None:
        seconds_since_frame = current_time - last_frame_time

    # Calculate stream uptime
    stream_uptime = None
    if stream_start_time is not None:
        stream_uptime = current_time - stream_start_time

    return {
        "active": has_active_stream,
        "has_frames": _hub.get_last_frame(printer_id) is not None,
        "seconds_since_frame": seconds_since_frame,
        "stream_uptime": stream_uptime,
        # Consider stalled if no frame for more than 10 seconds after stream started
        "stalled": (
            has_active_stream
            and stream_uptime is not None
            and stream_uptime > 5  # Give 5 seconds for stream to start
            and (seconds_since_frame is None or seconds_since_frame > 10)
        ),
    }


@router.get("/camera/hub-status")
async def camera_hub_status(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.CAMERA_VIEW),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Debug endpoint: return the state of all shared camera producers.

    Shows how many ffmpeg/chamber producers are running, their viewer
    counts, idle times, and frame counters.  Also includes FFmpeg process
    stats, system load, and circuit breaker status.

    A caller limited to certain printers (#1727: an API key's ``printer_ids``
    allowlist, or a user's group-limited printers) only sees the per-printer
    entries (grid producers, stderr summaries, per-printer status, watchdog
    kills) of the printers in its scope — the same boundary the grid stream
    enforces. Such a caller also gets an empty ``ffmpeg_processes`` list (the
    tracked pids carry no printer id) and a ``grid.producer_count`` covering
    only its visible producers. The response shape and the host-wide fields
    are unchanged; unrestricted callers see every printer exactly as before.
    """

    printer_restricted = not printer_scope.is_unrestricted

    def _printer_visible(printer_id: int) -> bool:
        return printer_scope.allows(printer_id)

    def _stream_visible(stream_id: str) -> bool:
        # stream_id format: "{printer_id}-{uuid}" or "{printer_id}-ext-{uuid}".
        # An id that does not map to a printer is only shown to callers whose
        # visibility is not restricted (no key, or a global key).
        try:
            printer_id = int(stream_id.split("-")[0])
        except (ValueError, IndexError):
            return not printer_restricted
        return _printer_visible(printer_id)

    now = time.monotonic()

    # FFmpeg process details
    # Fleet-wide and keyed by OS pid with no printer id, so a printer-restricted
    # key sees none of them.
    ffmpeg_processes = []
    for pid, spawn_ts in () if printer_restricted else _state.spawned_ffmpeg_pids.items():
        entry: dict = {"pid": pid, "uptime_s": round(now - spawn_ts, 1)}
        sample = _state.ffmpeg_cpu_samples.get(pid)
        if sample is not None:
            entry["last_cpu_sample"] = {
                "wall_time_ago_s": round(now - sample[0], 1),
                "cpu_seconds": round(sample[1], 2),
            }
        ffmpeg_processes.append(entry)

    # System load
    system_load: dict = {"cpu_count": os.cpu_count() or 0}
    try:
        load1, load5, load15 = os.getloadavg()
        system_load["load_1m"] = round(load1, 2)
        system_load["load_5m"] = round(load5, 2)
        system_load["load_15m"] = round(load15, 2)
    except (OSError, AttributeError):
        pass

    # Circuit breaker status
    cooldown_active = now < _state.fleet_cooldown_until
    cooldown_remaining = max(0.0, _state.fleet_cooldown_until - now) if cooldown_active else 0.0

    # Per-printer diagnostics — aggregate stderr errors by printer_id
    per_printer_status: dict[int, dict] = {}
    for stream_id, details in _state.stderr_error_details.items():
        try:
            printer_id = int(stream_id.split("-")[0])
        except (ValueError, IndexError):
            continue
        if printer_id not in per_printer_status:
            per_printer_status[printer_id] = {"error_counts": {}, "last_error_category": None}
        entry = per_printer_status[printer_id]
        for category, count in details.items():
            entry["error_counts"][category] = entry["error_counts"].get(category, 0) + count
        # Last error category = highest count
        if entry["error_counts"]:
            entry["last_error_category"] = max(entry["error_counts"], key=entry["error_counts"].get)
    # Add per-printer cooldown info
    for printer_id, cooldown_ts in _state.per_printer_cooldown.items():
        remaining = cooldown_ts - now
        if remaining > 0:
            if printer_id not in per_printer_status:
                per_printer_status[printer_id] = {"error_counts": {}, "last_error_category": None}
            per_printer_status[printer_id]["cooldown_remaining_s"] = round(remaining, 1)

    grid_status = _hub.status()
    grid_status["producers"] = {pid: v for pid, v in grid_status["producers"].items() if _printer_visible(pid)}
    if printer_restricted:
        grid_status["producer_count"] = len(grid_status["producers"])

    return {
        "grid": grid_status,
        "ffmpeg_processes": ffmpeg_processes,
        "system_load": system_load,
        "cooldown_active": cooldown_active,
        "cooldown_remaining_s": round(cooldown_remaining, 1),
        "watchdog_killed_printers": sorted(p for p in _state.watchdog_killed_printers if _printer_visible(p)),
        "stderr_error_counts": {k: v for k, v in _state.stderr_error_counts.items() if _stream_visible(k)},
        "stderr_error_details": {k: dict(v) for k, v in _state.stderr_error_details.items() if _stream_visible(k)},
        "stderr_recent_errors": {k: list(v) for k, v in _state.stderr_recent_errors.items() if _stream_visible(k)},
        "per_printer_status": {str(k): v for k, v in sorted(per_printer_status.items()) if _printer_visible(k)},
        "watchdog_thresholds": {
            "per_process_cpu_pct": _CPU_PCT_KILL_THRESHOLD,
            "fleet_cpu_pct": _FLEET_CPU_PCT_THRESHOLD,
            "grace_secs": _CPU_WATCHDOG_GRACE_SECS,
            "spawn_load_threshold": _SPAWN_LOAD_THRESHOLD,
        },
    }


class WebRTCOfferRequest(BaseModel):
    sdp: str = Field(..., max_length=16_384)


class ExternalCameraTestRequest(BaseModel):
    url: str = Field(..., max_length=2048)
    camera_type: Literal["mjpeg", "rtsp", "snapshot", "usb"]


@router.post("/{printer_id}/camera/external/test")
async def test_external_camera(
    printer_id: int,
    body: ExternalCameraTestRequest | None = Body(default=None),
    url: str | None = None,
    camera_type: str | None = None,
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_UPDATE),
):
    """Test external camera connection.

    The URL comes in the body: it may carry the camera login, and a query
    string ends up in the access log. The query form is still accepted from
    an older page.

    Args:
        printer_id: Printer ID (for authorization)
        body: Request body with url and camera_type

    Returns:
        Dict with {success: bool, error?: str, resolution?: str}
    """
    # In the body: the URL may carry the camera login, and a query string ends
    # up in the server's access log. The query form stays for older clients.
    target_url = body.url if body else url
    target_type = body.camera_type if body else camera_type
    if not target_url or not target_type:
        raise HTTPException(status_code=422, detail="url and camera_type are required")

    # Verify printer exists (for authorization)
    # A short session, released before the capture (RC-C10, as #2572).
    async with database.async_session() as db:
        await get_printer_or_404(printer_id, db)

    from backend.app.services.external_camera import test_connection

    return await test_connection(target_url, target_type)


@router.get("/{printer_id}/camera/check-plate")
async def check_plate_empty(
    printer_id: int,
    plate_type: str | None = None,
    use_external: bool | None = None,
    include_debug_image: bool = False,
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.CAMERA_VIEW),
):
    """Check if the build plate is empty using camera vision.

    Uses calibration-based difference detection - compares current frame
    to a reference image of the empty plate.

    IMPORTANT: Chamber light must be ON for reliable detection.

    Args:
        printer_id: Printer ID
        plate_type: Type of build plate (e.g., "High Temp Plate") for calibration lookup
        use_external: If True, prefer external camera over built-in. When omitted
            (None), defaults to the printer's external_camera_enabled setting —
            mirroring the runtime auto-check at print start (main.py). Without
            this default the UI's manual check would always use the built-in
            camera, mismatching the reference saved during calibration (#1359).
        include_debug_image: If True, return URL to annotated debug image

    Returns:
        Dict with detection results:
        - is_empty: bool - Whether plate appears empty
        - confidence: float - Confidence level (0.0 to 1.0)
        - difference_percent: float - How different from calibration reference
        - message: str - Human-readable result message
        - needs_calibration: bool - True if calibration is required
        - failure_reason: str | None - why the check could not run, None when it ran
        - light_warning: bool - True if chamber light is off
    """
    from backend.app.services.plate_detection import (
        check_plate_empty as do_check,
        is_plate_detection_available,
    )
    from backend.app.services.printer_manager import printer_manager

    # Check printer exists first (before OpenCV check)
    # A short session, released before the capture (RC-C10, as #2572).
    async with database.async_session() as db:
        printer = await get_printer_or_404(printer_id, db)

    if use_external is None:
        use_external = bool(
            printer.external_camera_enabled and printer.external_camera_url and printer.external_camera_type
        )

    if not is_plate_detection_available():
        raise HTTPException(
            status_code=503,
            detail="Plate detection not available. Install opencv-python-headless to enable.",
        )

    # Check chamber light status
    light_warning = False
    state = printer_manager.get_status(printer_id)
    if state and not state.chamber_light:
        light_warning = True

    from backend.app.services.plate_detection import PlateDetector

    # Build ROI tuple from printer settings if available
    roi = None
    if all(
        [
            printer.plate_detection_roi_x is not None,
            printer.plate_detection_roi_y is not None,
            printer.plate_detection_roi_w is not None,
            printer.plate_detection_roi_h is not None,
        ]
    ):
        roi = (
            printer.plate_detection_roi_x,
            printer.plate_detection_roi_y,
            printer.plate_detection_roi_w,
            printer.plate_detection_roi_h,
        )

    result = await do_check(
        printer_id=printer.id,
        ip_address=printer.ip_address,
        access_code=printer.access_code,
        model=printer.model,
        plate_type=plate_type,
        include_debug_image=include_debug_image,
        external_camera_url=printer.external_camera_url if printer.external_camera_enabled else None,
        external_camera_type=printer.external_camera_type if printer.external_camera_enabled else None,
        use_external=use_external,
        roi=roi,
        external_camera_snapshot_url=printer.external_camera_snapshot_url if printer.external_camera_enabled else None,
    )

    # Get reference count for the response
    detector = PlateDetector()
    ref_count = detector.get_calibration_count(printer.id)

    response = result.to_dict()
    response["light_warning"] = light_warning
    response["reference_count"] = ref_count
    response["max_references"] = detector.MAX_REFERENCES
    # Include current ROI in response
    if roi:
        response["roi"] = {"x": roi[0], "y": roi[1], "w": roi[2], "h": roi[3]}
    else:
        # Return default ROI
        response["roi"] = {"x": 0.15, "y": 0.35, "w": 0.70, "h": 0.55}

    # If debug image requested and available, encode as base64 data URL
    if include_debug_image and result.debug_image:
        import base64

        b64_image = base64.b64encode(result.debug_image).decode("utf-8")
        response["debug_image_url"] = f"data:image/jpeg;base64,{b64_image}"

    return response


@router.post("/{printer_id}/camera/plate-detection/calibrate")
async def calibrate_plate_detection(
    printer_id: int,
    label: str | None = Query(default=None, max_length=200),
    use_external: bool | None = None,
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_UPDATE),
):
    """Calibrate plate detection by capturing a reference image of the empty plate.

    The plate MUST be empty when calling this endpoint. The captured image
    will be used as the reference for future detection comparisons.

    Supports up to 5 reference images per printer. When adding a 6th, the oldest
    is automatically removed.

    IMPORTANT: Chamber light should be ON for calibration.

    Args:
        printer_id: Printer ID
        label: Optional label for this reference (e.g., "High Temp Plate", "Wham Bam")
        use_external: If True, prefer external camera over built-in. When omitted
            (None), defaults to the printer's external_camera_enabled setting so
            calibration captures from the same source the runtime auto-check
            uses at print start (#1359).

    Returns:
        Dict with:
        - success: bool - Whether calibration succeeded
        - message: str - Status message
        - index: int - The reference slot used (0-4)
    """
    from backend.app.services.plate_detection import (
        calibrate_plate,
        is_plate_detection_available,
    )
    from backend.app.services.printer_manager import printer_manager

    # Check printer exists first (before OpenCV check)
    # A short session, released before the capture (RC-C10, as #2572).
    async with database.async_session() as db:
        printer = await get_printer_or_404(printer_id, db)

    if use_external is None:
        use_external = bool(
            printer.external_camera_enabled and printer.external_camera_url and printer.external_camera_type
        )

    if not is_plate_detection_available():
        raise HTTPException(
            status_code=503,
            detail="Plate detection not available. Install opencv-python-headless to enable.",
        )

    # Check chamber light - warn but don't block
    state = printer_manager.get_status(printer_id)
    light_warning = state and not state.chamber_light

    success, message, index = await calibrate_plate(
        printer_id=printer.id,
        ip_address=printer.ip_address,
        access_code=printer.access_code,
        model=printer.model,
        label=label,
        external_camera_url=printer.external_camera_url if printer.external_camera_enabled else None,
        external_camera_type=printer.external_camera_type if printer.external_camera_enabled else None,
        use_external=use_external,
        external_camera_snapshot_url=printer.external_camera_snapshot_url if printer.external_camera_enabled else None,
    )

    if light_warning and success:
        message += " (Warning: Chamber light was off)"

    return {"success": success, "message": message, "index": index}


@router.get("/{printer_id}/camera/plate-detection/status")
async def get_plate_detection_status(
    printer_id: int,
    plate_type: str | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.CAMERA_VIEW),
):
    """Check plate detection status for a printer and plate type.

    Returns:
        Dict with:
        - available: bool - Whether OpenCV is installed
        - calibrated: bool - Whether printer has calibration for this plate type
        - plate_type: str - The plate type queried
        - chamber_light: bool - Whether chamber light is on
        - message: str - Status message
    """
    from backend.app.services.plate_detection import (
        get_calibration_status,
        is_plate_detection_available,
    )
    from backend.app.services.printer_manager import printer_manager

    # Verify printer exists first (before OpenCV check)
    await get_printer_or_404(printer_id, db)

    if not is_plate_detection_available():
        return {
            "available": False,
            "calibrated": False,
            "plate_type": plate_type,
            "chamber_light": False,
            "message": "OpenCV not installed",
        }

    # Get chamber light status
    state = printer_manager.get_status(printer_id)
    chamber_light = state.chamber_light if state else False

    status = get_calibration_status(printer_id, plate_type)
    status["chamber_light"] = chamber_light

    return status


@router.get("/{printer_id}/camera/plate-detection/references")
async def get_plate_references(
    printer_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.CAMERA_VIEW),
):
    """Get all calibration references for a printer with metadata.

    Returns list of references with index, label, timestamp, and thumbnail URL.
    """
    from backend.app.services.plate_detection import PlateDetector, is_plate_detection_available

    # Verify printer exists first (before OpenCV check)
    await get_printer_or_404(printer_id, db)

    if not is_plate_detection_available():
        raise HTTPException(503, "Plate detection not available")

    detector = PlateDetector()
    references = detector.get_references(printer_id)

    # Add thumbnail URLs
    for ref in references:
        ref["thumbnail_url"] = (
            f"/api/v1/printers/{printer_id}/camera/plate-detection/references/{ref['index']}/thumbnail"
        )

    return {
        "references": references,
        "max_references": detector.MAX_REFERENCES,
    }


@router.get("/{printer_id}/camera/plate-detection/references/{index}/thumbnail")
async def get_reference_thumbnail(
    printer_id: int,
    index: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: None = RequireCameraStreamTokenIfAuthEnabled,
):
    """Get thumbnail image for a calibration reference.

    Requires a stream token query param (?token=xxx) when auth is enabled.
    """
    from fastapi.responses import Response

    from backend.app.services.plate_detection import PlateDetector, is_plate_detection_available

    # Verify printer exists first (before OpenCV check)
    await get_printer_or_404(printer_id, db)

    if not is_plate_detection_available():
        raise HTTPException(503, "Plate detection not available")

    detector = PlateDetector()
    thumbnail = detector.get_reference_thumbnail(printer_id, index)

    if thumbnail is None:
        raise HTTPException(404, "Reference not found")

    return Response(content=thumbnail, media_type="image/jpeg")


@router.put("/{printer_id}/camera/plate-detection/references/{index}")
async def update_reference_label(
    printer_id: int,
    index: int,
    label: str = Body(..., embed=True),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_UPDATE),
):
    """Update the label for a calibration reference."""
    from backend.app.services.plate_detection import PlateDetector, is_plate_detection_available

    # Verify printer exists first (before OpenCV check)
    await get_printer_or_404(printer_id, db)

    if not is_plate_detection_available():
        raise HTTPException(503, "Plate detection not available")

    detector = PlateDetector()
    success = detector.update_reference_label(printer_id, index, label)

    if not success:
        raise HTTPException(404, "Reference not found")

    return {"success": True, "index": index, "label": label}


@router.delete("/{printer_id}/camera/plate-detection/references/{index}")
async def delete_reference(
    printer_id: int,
    index: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_UPDATE),
):
    """Delete a specific calibration reference."""
    from backend.app.services.plate_detection import PlateDetector, is_plate_detection_available

    # Verify printer exists first (before OpenCV check)
    await get_printer_or_404(printer_id, db)

    if not is_plate_detection_available():
        raise HTTPException(503, "Plate detection not available")

    detector = PlateDetector()
    success = detector.delete_reference(printer_id, index)

    if not success:
        raise HTTPException(404, "Reference not found")

    return {"success": True, "message": "Reference deleted"}


_USB_DEVICE_ARG = re.compile(rb"^/dev/video\d{1,2}$")


def _read_ppid(pid: int) -> int | None:
    """The parent pid of ``pid`` from /proc, or None when it cannot be read."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read()
        # The command name in field 2 may contain spaces; the fields after it don't.
        return int(stat[stat.rindex(b")") + 1 :].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def _is_our_usb_command(argv: list[bytes]) -> bool:
    """The shape of both USB camera commands in services/external_camera:
    ``ffmpeg -f v4l2 ... -i /dev/videoN ... -`` (output to our pipe)."""
    if len(argv) < 5 or argv[1:3] != [b"-f", b"v4l2"] or argv[-1] != b"-":
        return False
    return any(arg == b"-i" and _USB_DEVICE_ARG.match(argv[i + 1]) for i, arg in enumerate(argv[:-1]))


def _is_fenrir_ffmpeg(argv: list[bytes], ppid: int | None, own_pid: int) -> bool:
    """Whether an ffmpeg process is one of ours: our command, run by this
    process or orphaned to init by an earlier run.

    - Bambu RTSP: ``rtsp(s)://bblp:``. Another Fenrir on the same host (a
      second install, a test server) runs the very same command, and matching
      the command alone made each one's cleanup kill the other's live camera
      every minute.
    - External USB (V4L2): our command shape. Other software reads USB cameras
      with ffmpeg too (motion, webcam servers on a bare-metal install).
    """
    if ppid is None or ppid not in (own_pid, 1):
        return False
    joined = b"\x00".join(argv)
    if b"rtsp://bblp:" in joined or b"rtsps://bblp:" in joined:
        return True
    return _is_our_usb_command(argv)


def _scan_bambu_ffmpeg_pids() -> list[int]:
    """Scan /proc for ffmpeg processes that are ours (see ``_is_fenrir_ffmpeg``).

    Only orphans are killed — the caller excludes PIDs still in
    ``_active_streams`` and ``_active_capture_pids``. This catches orphans that
    survive app restarts and are not in any tracking dict.
    """
    import os

    own_pid = os.getpid()
    pids = []
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as f:
                    cmdline = f.read()
                if b"ffmpeg" not in cmdline:
                    continue
                argv = cmdline.rstrip(b"\x00").split(b"\x00")
                if _is_fenrir_ffmpeg(argv, _read_ppid(int(entry)), own_pid):
                    pids.append(int(entry))
            except (OSError, PermissionError, ValueError):
                continue
    except OSError:
        pass
    return pids


def _sync_cleanup_orphaned_pids(active_pids: set[int], tracked_pids: list[int]) -> tuple[list[int], list[int]]:
    """Scan /proc and check tracked PIDs — runs in thread pool to avoid blocking the event loop.

    Returns (killed_pids, dead_pids) so the caller can update module-level dicts back on the event loop.
    """
    import os
    import signal

    killed: list[int] = []
    # Layer 1: /proc scan — kill orphaned Bambu ffmpeg processes
    for pid in _scan_bambu_ffmpeg_pids():
        if pid in active_pids:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except (ProcessLookupError, OSError):
            pass

    # Layer 2: check tracked PIDs for dead processes
    dead: list[int] = []
    for pid in tracked_pids:
        try:
            os.kill(pid, 0)  # existence check
        except ProcessLookupError:
            dead.append(pid)
        except PermissionError:
            pass  # Process exists, owned by different user

    return killed, dead


async def cleanup_orphaned_streams():
    """Clean up orphaned ffmpeg processes and stale stream entries.

    Called periodically from the background task loop in main.py.

    Five-layer cleanup:
    1. /proc scan — finds ALL Bambu ffmpeg processes on the system, even those
       from previous app sessions. This is the nuclear safety net.
    2. _state.spawned_ffmpeg_pids — tracks PIDs spawned this session, catches orphans
       that were removed from _state.active_streams but not killed.
    3. _state.active_streams — kills stale entries with no recent frames.

    Layers 1-2 run in a thread pool to avoid blocking the event loop with
    /proc reads and os.kill() syscalls.
    """
    import time

    cleaned = 0
    now = time.monotonic()

    # Collect PIDs that are legitimately in-use (active stream, process alive)
    active_pids = {proc.pid for proc in _state.active_streams.values() if proc.returncode is None}

    # Also exclude PIDs from one-shot snapshot captures (Obico detection, finish photos, etc.)
    from backend.app.services.camera import _active_capture_pids

    active_pids |= _active_capture_pids

    # Layers 1-2: offload blocking /proc scan + os.kill() to thread pool
    loop = asyncio.get_running_loop()
    killed_pids, dead_pids = await loop.run_in_executor(
        None, _sync_cleanup_orphaned_pids, active_pids, list(_state.spawned_ffmpeg_pids)
    )

    for pid in killed_pids:
        logger.info("Killing orphaned ffmpeg process found via /proc (pid=%d)", pid)
        _state.spawned_ffmpeg_pids.pop(pid, None)
        cleaned += 1

    for pid in dead_pids:
        _state.spawned_ffmpeg_pids.pop(pid, None)

    # 3. Clean up _state.active_streams entries with dead processes. Only these
    # two: a reconnecting RTSP stream starts its next ffmpeg under the same
    # stream id, and its disconnect event and viewer must still reach it.
    # Not one whose generator is still running and was not told to stop: its
    # ffmpeg ended with the session (an X1C ends one about every minute) and it
    # is tearing down to redial. Removing the entry then ended the live view,
    # as the generator reads a missing entry as a stop (RC-C13). Every stop
    # sets the event first.
    dead_streams = [
        sid
        for sid, proc in _state.active_streams.items()
        if proc.returncode is not None and not (sid in _disconnect_events and not _disconnect_events[sid].is_set())
    ]
    for sid in dead_streams:
        proc = _state.active_streams.pop(sid, None)
        if proc:
            _state.spawned_ffmpeg_pids.pop(proc.pid, None)
        try:
            printer_id = int(sid.split("-", 1)[0])
        except (ValueError, IndexError):
            pass
        else:
            _state.last_frame_times.pop(printer_id, None)
            _state.stream_start_times.pop(printer_id, None)
        cleaned += 1

    # 4. Kill stale active streams (alive but no frames for >60s)
    for sid, proc in list(_state.active_streams.items()):
        if proc.returncode is not None:
            continue
        try:
            printer_id = int(sid.split("-", 1)[0])
        except (ValueError, IndexError):
            continue
        spawn_time = _state.spawned_ffmpeg_pids.get(proc.pid, now)
        stream_last_frame = _state.last_frame_times.get(printer_id)
        if stream_last_frame is None:
            stream_last_frame = spawn_time
        if now - spawn_time > 60 and now - stream_last_frame > 30:
            logger.info("Killing stale ffmpeg stream %s (no frames for %.0fs)", sid, now - stream_last_frame)
            # Signal the generator to stop reconnecting
            event = _disconnect_events.get(sid)
            if event:
                event.set()
            try:
                proc.kill()
                # Bounded (#2580): an unreaped SIGKILLed ffmpeg must not hang
                # the periodic cleanup loop — this janitor is the safety net
                # that recovers stalled streams, so it can least afford to
                # block. The /proc scan above retries the kill next pass.
                await asyncio.wait_for(proc.wait(), timeout=_FFMPEG_KILL_TIMEOUT)
            # TimeoutError first: it is a subclass of OSError, so after the
            # OSError handler it would never be reached.
            except TimeoutError:
                logger.error(
                    "ffmpeg (pid=%d) did not exit within %.1fs of SIGKILL; abandoning wait (stream_id=%s)",
                    proc.pid,
                    _FFMPEG_KILL_TIMEOUT,
                    sid,
                )
            except (ProcessLookupError, OSError):
                pass
            _state.active_streams.pop(sid, None)
            _disconnect_events.pop(sid, None)
            _state.stream_last_frame_times.pop(sid, None)
            _stream_viewers.pop(sid, None)
            _state.spawned_ffmpeg_pids.pop(proc.pid, None)
            _state.last_frame_times.pop(printer_id, None)
            _state.stream_start_times.pop(printer_id, None)
            cleaned += 1

    # 5. Clean stale chamber stream entries
    dead_chamber = [sid for sid, (_reader, writer) in _state.active_chamber_streams.items() if writer.is_closing()]
    for sid in dead_chamber:
        _state.active_chamber_streams.pop(sid, None)
        cleaned += 1

    if cleaned:
        logger.info("Cleaned up %d orphaned camera stream(s)", cleaned)
