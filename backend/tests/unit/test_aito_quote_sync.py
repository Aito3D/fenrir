"""The Aito -> Zoho outbox worker, driven through zoho_service's MockTransport
seam. No network, no real Books org."""

import itertools
import json
import time
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.api.routes.settings import set_setting
from backend.app.models.aito_event import AitoEvent
from backend.app.models.aito_project import AitoProject
from backend.app.models.aito_task import AitoTask
from backend.app.services.aito_quote_export import Catalogue
from backend.app.services.aito_quote_sync import (
    SYNC_FAILURE_LIMIT,
    ShippingCatalogueUnavailable,
    _bump_requeue_marker,
    _customer_retainers,
    _deferred_reasons,
    _referenced_retainer_total,
    _requeue_marker,
    _snapshot_pushed_costs,
    _still_selected,
    _sweep_predicate,
    _update_quote,
    _write_back_rounded_costs,
    load_export_shipping,
    run_sync_once,
    sync_project,
)
from backend.app.services.aito_search import document_numbers_of
from backend.app.services.aito_shipping import SERVICE_LABELS
from backend.app.services.revenue.dates import org_today
from backend.app.services.zoho import ZohoUnreachable, ZohoUpstreamError, zoho_service
from backend.tests.aito_request_fixture import direct_request


@pytest.fixture(autouse=True)
def reset_zoho_service():
    """Undo the MockTransport + cached token each test installs on the module
    singleton, so no state leaks into unrelated tests (mirrors the reset
    fixture in test_zoho_service.py)."""
    zoho_service.invalidate_token()
    zoho_service.transport = None
    yield
    zoho_service.invalidate_token()
    zoho_service.transport = None


@pytest.fixture(autouse=True)
def fresh_wake_event():
    """Give each test its own ``_wake``.

    ``asyncio.Event`` binds itself to the first event loop that awaits it
    (``_LoopBoundMixin``), and ``_wake`` is a module-level singleton while
    every test gets a fresh loop. So the first test to drive ``run_sync_loop``
    binds the event for the whole session and every later one dies with
    "bound to a different event loop" — silently, inside a background task,
    which reads as "the wake simply never drained". Rebinding here is what
    lets more than one test exercise the loop.
    """
    import asyncio

    from backend.app.services import aito_quote_sync

    aito_quote_sync._wake = asyncio.Event()
    aito_quote_sync._drain_requested = False
    yield
    aito_quote_sync._drain_requested = False


@pytest.fixture(autouse=True)
def no_change_pass_in_loop_tests(monkeypatch):
    """The loop runs a change pass on every tick. Loop tests fake a session
    or a narrow MockTransport ("GET /estimates" is also how a create looks
    its reference up), so the loop's lookup of ``run_change_pass`` is stubbed
    here. Tests of the pass itself import the real function by name."""
    from backend.app.services import aito_quote_sync

    async def _no_change_pass(db):
        return 0

    monkeypatch.setattr(aito_quote_sync, "run_change_pass", _no_change_pass)


@pytest.fixture(autouse=True)
def reset_deferred_reasons():
    """_deferred_reasons is process-local, module-level state (deliberately —
    see its own comment), so it survives across tests in the same run just
    like the module singleton above and needs the same reset."""
    _deferred_reasons.clear()
    yield
    _deferred_reasons.clear()


@pytest.fixture(autouse=True)
def reset_requeue_marker():
    """_requeue_marker is process-local, module-level state too (see its own
    comment), and needs the same per-test reset as _deferred_reasons above."""
    from backend.app.services.aito_quote_sync import _requeue_marker

    _requeue_marker.clear()
    yield
    _requeue_marker.clear()


@pytest.fixture(autouse=True)
def stub_inbox_sweep(monkeypatch):
    """The loop's inbox step is a no-op here: it has its own hourly gate, so
    whether it ran (and, on the FakeDB tests' sessions, failed and rolled
    back) would depend on which test last spent the gate in this xdist
    worker. The rollback counts below therefore count only the step under
    test. The step itself is covered by test_aito_invoice_sweep.py and by
    test_a_failing_inbox_sweep_rolls_back_before_reconciling_payment_links."""
    from backend.app.services import aito_quote_sync

    async def _no_inbox_sweep(db, *, force=False):
        return None

    monkeypatch.setattr(aito_quote_sync, "sweep_inbox", _no_inbox_sweep)


async def _configure_zoho(db) -> None:
    """Seed the settings the sync worker needs to consider Zoho configured.

    Mirrors ``_configure`` in test_zoho_service.py, but writes straight to the
    settings table via ``db_session`` rather than through the HTTP API, since
    this module has no ``async_client`` dependency to spare.
    """
    for key, value in {
        "zoho_client_id": "1000.FAKE",
        "zoho_client_secret": "fake-secret",
        "zoho_refresh_token": "1000.fake.refresh",
        "zoho_organization_id": "999",
    }.items():
        await set_setting(db, key, value)
    await db.commit()


def zoho_handler(routes: dict[tuple[str, str], dict], seen: list | None = None):
    """Map (METHOD, path-suffix) -> JSON body. Token requests are auto-answered."""

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if seen is not None:
            seen.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        for (method, suffix), body in routes.items():
            if request.method == method and request.url.path.endswith(suffix):
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"message": "no route"})

    return handler


@pytest.mark.asyncio
async def test_pending_project_without_a_quote_gets_one_created(db_session):
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client de passage",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice grise", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_id == "E1"
    assert project.quote_number == "DEV26-9001"
    assert project.quote_status == "draft"
    assert project.quote_synced_at == "2026-07-29T10:00:00-1000"
    assert project.quote_sync_state == "idle"
    assert project.quote_url.startswith("https://books.")
    # T-026: _apply_estimate's copy-back guard just adopted Books' own status
    # from this same push response — a direct observation of agreement.
    assert project.quote_status_confirmed is True

    post = next(entry for entry in seen if entry[0] == "POST")
    assert post[2]["customer_id"] == "C1"
    assert post[2]["reference_number"] == f"AITO-{project.id}"
    assert post[2]["is_inclusive_tax"] is True
    # The task's header row, then its one line: Books refuses ``header_name`` on an item line.
    assert [line.get("line_item_category") for line in post[2]["line_items"]] == ["header", None]
    assert all("header_name" not in line for line in post[2]["line_items"])


@pytest.mark.asyncio
async def test_quote_sync_aito_changed_goes_out_through_the_filtered_fan_out(db_session, monkeypatch):
    """T-067: run_sync_once's own ``aito_changed`` broadcast (action
    "quote-sync") must be routed through ``ws_manager.broadcast_aito`` — the
    AITO_READ-filtered fan-out routes/aito.py's ``_broadcast_changed`` uses —
    and never through the unfiltered ``ws_manager.broadcast``. Regression
    test for a second, unfiltered emitter of ``aito_changed`` that T-038
    missed."""
    from unittest.mock import AsyncMock

    from backend.app.services import aito_quote_sync

    broadcast_spy = AsyncMock()
    broadcast_aito_spy = AsyncMock()
    monkeypatch.setattr(aito_quote_sync.ws_manager, "broadcast", broadcast_spy)
    monkeypatch.setattr(aito_quote_sync.ws_manager, "broadcast_aito", broadcast_aito_spy)

    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client de passage",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice grise", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1

    quote_sync_calls = [
        call
        for call in broadcast_aito_spy.await_args_list
        if call.args[0]["type"] == "aito_changed" and call.args[0]["action"] == "quote-sync"
    ]
    assert len(quote_sync_calls) == 1
    assert quote_sync_calls[0].args[0]["project_id"] == project.id

    unfiltered_quote_sync_calls = [
        call
        for call in broadcast_spy.await_args_list
        if call.args and call.args[0].get("type") == "aito_changed" and call.args[0].get("action") == "quote-sync"
    ]
    assert unfiltered_quote_sync_calls == []


@pytest.mark.asyncio
async def test_tick_survives_a_broadcast_that_raises(db_session, monkeypatch, caplog):
    """T-014: the best-effort ``ws_manager.broadcast_aito`` call at the end of
    each project's iteration is wrapped in its own try/except (see the
    module's own comment on it) — a broadcast failure must not unwind the
    commit that already landed, nor abort the tick. Mirrors the failure shape
    routes/aito.py's emitter is already tested against in
    test_aito_broadcasts.py::test_broadcast_failure_never_fails_the_request."""
    from unittest.mock import AsyncMock

    from backend.app.services import aito_quote_sync

    monkeypatch.setattr(aito_quote_sync.ws_manager, "broadcast_aito", AsyncMock(side_effect=RuntimeError("ws down")))

    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client de passage",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice grise", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    with caplog.at_level("WARNING"):
        assert await run_sync_once(db_session) == 1

    await db_session.refresh(project)
    assert project.quote_id == "E1"
    assert project.quote_sync_state == "idle"
    assert "aito_changed broadcast failed for quote-sync" in caplog.text


@pytest.mark.asyncio
async def test_idle_project_is_never_touched(db_session):
    """An old quote-less card. The migration default excludes it from sync."""
    db_session.add(AitoProject(description="Vieux", board_column="devis", position=0, quote_sync_state="idle"))
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(zoho_handler({}))
    assert await run_sync_once(db_session) == 0


@pytest.mark.asyncio
async def test_unexpected_bug_in_one_project_does_not_abort_the_next(db_session, monkeypatch):
    """The catch-all in ``sync_project`` isolates one project's unexpected bug
    from its neighbours: a plain, non-Zoho exception (here a ``TypeError``
    from ``build_line_items``) is caught and recorded on that project alone,
    and ``run_sync_once`` still processes the rest of the batch.

    This does NOT exercise per-project commit placement — the exception is
    caught inside ``sync_project``'s own try block, so it never reaches
    ``run_sync_once``'s loop at all. See
    ``test_commit_failure_for_one_project_does_not_roll_back_a_good_ones_write``
    for that guarantee.
    """
    good = AitoProject(
        description="Bonne piece",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client OK",
        quote_sync_state="pending",
    )
    bad = AitoProject(
        description="Piece cassee",
        board_column="devis",
        position=1,
        client_id="C2",
        client_name="Client KO",
        quote_sync_state="pending",
    )
    db_session.add_all([good, bad])
    await db_session.flush()
    db_session.add(AitoTask(project_id=good.id, position=0, title="Good", scan_cost=5000))
    db_session.add(AitoTask(project_id=bad.id, position=0, title="Bad", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    # Simulate an unexpected, non-Zoho bug (a plain TypeError) in the export
    # step, but only for the "bad" project's task, so "good" still syncs
    # cleanly through the real code path first.
    from backend.app.services import aito_quote_sync

    original_build_line_items = aito_quote_sync.build_line_items

    def flaky_build_line_items(tasks, existing_line_items, catalogue, shipping=None, priority=None):
        if any(t.title == "Bad" for t in tasks):
            raise TypeError("simulated bug in export")
        return original_build_line_items(tasks, existing_line_items, catalogue, shipping=shipping, priority=priority)

    monkeypatch.setattr(aito_quote_sync, "build_line_items", flaky_build_line_items)

    assert await run_sync_once(db_session) == 2

    await db_session.refresh(good)
    await db_session.refresh(bad)
    assert good.quote_id == "E1"
    assert good.quote_sync_state == "idle"
    assert bad.quote_sync_state == "error"
    assert bad.quote_id is None
    # The class name, not the exception text: quote_sync_error is rendered to
    # users and copied into the timeline, so the catch-all deliberately does not
    # store str(e) (a DBAPIError's would carry the SQL and its bound PII).
    assert bad.quote_sync_error == "Unexpected sync error (TypeError)"


@pytest.mark.asyncio
async def test_run_sync_once_reloads_the_project_before_apply_rules_after_a_terminal_rollback(db_session, monkeypatch):
    """T-003: ``sync_project``'s own terminal handlers roll the session back
    on a repeated flush failure (``_terminal_error`` via
    ``_rollback_after_terminal_failure``), which -- per that helper's own
    docstring -- expires every attribute on the project instance still held
    in the identity map, primary key included. ``sync_project`` protects
    itself from ever touching that expired instance again by reading
    everything it needs from a ``project_id`` local snapshotted at its own
    top (see aito_quote_sync.py's block starting "``project.id`` itself is
    not exempt from this"), but its caller, ``run_sync_once``, did not: it
    fed the SAME, now-expired ``project`` instance straight into
    ``_apply_rules`` via a bare ``project.id`` read -- a lazy reload attempted
    outside the greenlet context an awaited SQLAlchemy call runs inside,
    which raises ``MissingGreenlet`` rather than silently reloading.

    Reproduced here without wiring up a full Zoho race (a racing
    ``zoho_comment_id`` or a duplicate ``quote_id``): a fake ``sync_project``
    triggers the exact same "a flush genuinely fails and poisons the
    session" mechanism with a plain primary-key collision, rolls the session
    back exactly as ``_rollback_after_terminal_failure`` does, and then
    writes new state the way ``_terminal_error`` does -- plain attribute
    assignments, which need no I/O and stay safe on an expired instance --
    before returning normally, honouring ``sync_project``'s own "never
    raises" contract.

    Before the fix: the MissingGreenlet raised by the bare ``project.id``
    read is swallowed by ``run_sync_once``'s own except-all, logged as a
    commit failure, and the whole block (including the 'error' state
    ``fake_sync_project`` just wrote) is rolled back -- so the project is
    left exactly as it was before this tick, as if nothing happened, even
    though the real failure was already fully diagnosed. After the fix, the
    loop reloads the row through ``db.get()`` (an awaited call, safe) before
    handing it to ``_apply_rules``, so the 'error' state survives the commit.
    """
    from sqlalchemy.exc import IntegrityError

    from backend.app.services import aito_quote_sync

    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice", scan_cost=5000))
    await db_session.commit()
    project_id = project.id

    async def fake_sync_project(db, proj, credit_cache=None, retainer_cache=None):
        # A real flush failure -- the same "poisons the session" mechanism
        # every real terminal handler relies on (an IntegrityError from a
        # racing zoho_comment_id, or a duplicate quote_id under
        # uq_aito_project_active_quote) -- reproduced here with a plain
        # primary-key collision so this test needs no Zoho or migration
        # wiring.
        db.add(
            AitoProject(
                id=project_id,
                description="Collision",
                board_column="devis",
                position=0,
                client_id="C1",
                client_name="Client",
            )
        )
        with pytest.raises(IntegrityError):
            await db.flush()
        # Exactly _rollback_after_terminal_failure's own recovery.
        await db.rollback()
        # Exactly _terminal_error's own post-rollback writes: plain
        # assignments, safe on an expired instance because they need no I/O.
        proj.quote_sync_state = "error"
        proj.quote_sync_error = "Duplicate comment id"
        proj.quote_sync_failures = 0

    monkeypatch.setattr(aito_quote_sync, "sync_project", fake_sync_project)

    assert await run_sync_once(db_session) == 1

    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == "Duplicate comment id"


@pytest.mark.asyncio
async def test_an_unexpected_error_never_leaks_its_message_into_the_card(db_session, monkeypatch):
    """quote_sync_error is a public field of AitoProjectResponse, rendered
    verbatim in the detail panel and as a card tooltip, and copied into the
    immutable sync.failed event. A SQLAlchemy DBAPIError's str() embeds the
    statement and its bound parameters -- client names, phones, emails -- so
    the catch-all must record the exception's class, never its text."""
    project = AitoProject(
        description="Piece",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="T", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    secret = "contact@example.pf / +689 87 75 56 69"

    from backend.app.services import aito_quote_sync

    def leaky(*args, **kwargs):
        raise RuntimeError(f"UPDATE aito_projects SET client_email=? [{secret}]")

    monkeypatch.setattr(aito_quote_sync, "build_line_items", leaky)

    await run_sync_once(db_session)
    await db_session.refresh(project)

    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == "Unexpected sync error (RuntimeError)"
    assert secret not in (project.quote_sync_error or "")

    events = (
        (
            await db_session.execute(
                select(AitoEvent).where(AitoEvent.project_id == project.id, AitoEvent.kind == "sync.failed")
            )
        )
        .scalars()
        .all()
    )
    assert events, "the failure should still be recorded"
    assert all(secret not in json.dumps(e.detail or {}) for e in events)


@pytest.mark.asyncio
async def test_commit_failure_for_one_project_does_not_roll_back_a_good_ones_write(db_session, monkeypatch):
    """Regression guard for the duplicate-quote bug: committing per project
    means an unexpected failure that escapes ``sync_project`` entirely — a
    failure in ``db.commit()`` itself, not one ``sync_project``'s catch-all
    can intercept — must not discard an earlier project's already-successful,
    already-committed write.

    Unlike a bug in ``build_line_items``, a broken commit is NOT caught by
    ``sync_project``'s try/except (commit happens in ``run_sync_once``, after
    ``sync_project`` returns), so this is the only scenario that actually
    exercises per-project vs. batch commit placement. To prove that, this
    test is written to fail if ``run_sync_once`` is reverted to a single
    ``if projects: await db.commit()`` after the loop: under a batch commit,
    the second project's failure would take the first project's write down
    with it, because both are still sitting in one uncommitted transaction
    when the failure hits.
    """
    good = AitoProject(
        description="Bonne piece",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client OK",
        quote_sync_state="pending",
    )
    bad = AitoProject(
        description="Piece cassee",
        board_column="devis",
        position=1,
        client_id="C2",
        client_name="Client KO",
        quote_sync_state="pending",
    )
    db_session.add_all([good, bad])
    await db_session.flush()
    db_session.add(AitoTask(project_id=good.id, position=0, title="Good", scan_cost=5000))
    db_session.add(AitoTask(project_id=bad.id, position=0, title="Bad", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    # Both projects sync cleanly through the real code path — no injected bug
    # in the export step this time. What fails is the second project's
    # commit itself.
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    # Fail commit once "bad" has been synced (its in-memory quote_id is set by
    # sync_project, no DB round-trip needed to see that). Under per-project
    # commits this is specifically the second commit call: "good"'s own
    # commit already landed before "bad" was even touched. Under a reverted
    # batch commit there is only one call, and by the time it runs both
    # projects' in-memory state already includes "bad"'s quote_id — so this
    # same condition fails that single call too, taking "good" down with it.
    original_commit = db_session.commit

    async def flaky_commit():
        if bad.quote_id is not None:
            raise RuntimeError("simulated commit failure")
        await original_commit()

    monkeypatch.setattr(db_session, "commit", flaky_commit)

    assert await run_sync_once(db_session) == 2

    await db_session.refresh(good)
    await db_session.refresh(bad)
    # Under per-project commits, good's write already landed before bad's
    # commit ever failed — it survives untouched.
    assert good.quote_id == "E1"
    assert good.quote_sync_state == "idle"
    # bad's commit failed, so run_sync_once's own guard rolled it back: its
    # in-memory "idle"/quote_id update was discarded, and its row is exactly
    # as it was before this tick started — still pending, ready to be
    # retried on the next tick rather than stuck in a broken state.
    assert bad.quote_sync_state == "pending"
    assert bad.quote_id is None


@pytest.mark.asyncio
async def test_commit_failure_for_middle_project_does_not_abort_the_last_one(db_session, monkeypatch):
    """Regression guard for the ``MissingGreenlet`` cascade: with three pending
    projects, the middle one's ``db.commit()`` failing must not take the third
    one down with it.

    ``rollback()`` expires every object in the session's identity map, not
    just the failing project's — so if ``run_sync_once`` still held a list of
    ORM instances loaded before the loop, touching the third project's
    already-expired attributes after the second project's rollback would
    raise ``MissingGreenlet`` (a lazy-load attempted outside a greenlet
    context), aborting the tick before the third project is ever synced.
    First and last project (a two-project version of the existing commit-
    failure test) can't reproduce this: nothing is left to expire once the
    failing project is the last one processed.
    """
    first = AitoProject(
        description="Premiere piece",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client A",
        quote_sync_state="pending",
    )
    middle = AitoProject(
        description="Piece du milieu",
        board_column="devis",
        position=1,
        client_id="C2",
        client_name="Client B",
        quote_sync_state="pending",
    )
    last = AitoProject(
        description="Derniere piece",
        board_column="devis",
        position=2,
        client_id="C3",
        client_name="Client C",
        quote_sync_state="pending",
    )
    db_session.add_all([first, middle, last])
    await db_session.flush()
    db_session.add(AitoTask(project_id=first.id, position=0, title="First", scan_cost=5000))
    db_session.add(AitoTask(project_id=middle.id, position=0, title="Middle", scan_cost=5000))
    db_session.add(AitoTask(project_id=last.id, position=0, title="Last", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    # All three sync cleanly through the real code path — no injected bug in
    # the export step. What fails is the middle project's commit itself.
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    # Fail exactly the middle project's own per-project commit at the end of
    # its run_sync_once iteration. T-024: each brand-new project (no
    # tracking_token yet) now spends TWO commits, not one -- an early one
    # inside notes_with_tracking for the freshly minted token, then the
    # loop's usual end-of-iteration commit -- so the call to fail here is the
    # middle project's SECOND (its own commit #4 overall: first project
    # spends #1-#2, middle's token mint is #3, middle's own commit is #4).
    # Counting calls rather than inspecting project state avoids touching an
    # already-expired instance after the rollback below, which would itself
    # raise trying to lazily reload outside a greenlet context.
    original_commit = db_session.commit
    commit_calls = 0

    async def flaky_commit():
        nonlocal commit_calls
        commit_calls += 1
        if commit_calls == 4:
            raise RuntimeError("simulated commit failure")
        await original_commit()

    monkeypatch.setattr(db_session, "commit", flaky_commit)

    assert await run_sync_once(db_session) == 3

    await db_session.refresh(first)
    await db_session.refresh(middle)
    await db_session.refresh(last)
    # First project's write already landed before the middle one's commit
    # ever failed — it survives untouched.
    assert first.quote_id == "E1"
    assert first.quote_sync_state == "idle"
    # Middle project's commit failed, so run_sync_once's own guard rolled it
    # back: still pending, ready for retry on the next tick.
    assert middle.quote_sync_state == "pending"
    assert middle.quote_id is None
    # The point of the test: the last project must still be processed and
    # committed, even though it was loaded before the rollback that expired
    # every object in the session's identity map.
    assert last.quote_id == "E1"
    assert last.quote_sync_state == "idle"


@pytest.mark.asyncio
async def test_zoho_not_configured_leaves_project_pending(db_session):
    """No credentials entered yet: stay pending, not a failure."""
    project = AitoProject(
        description="Sans creds",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Task", scan_cost=5000))
    await db_session.commit()
    # Deliberately not calling _configure_zoho: settings table has no Zoho keys.

    zoho_service.transport = httpx.MockTransport(zoho_handler({}))
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert project.quote_id is None
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_zoho_request_rejected_goes_straight_to_error(db_session):
    """Books rejects the payload (HTTP 400): not retried, message recorded."""
    project = AitoProject(
        description="Payload invalide",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Task", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.method == "GET" and request.url.path.endswith("/estimates"):
            return httpx.Response(200, json={"estimates": []})
        if request.method == "POST" and request.url.path.endswith("/estimates"):
            return httpx.Response(400, json={"message": "Invalid customer_id"})
        return httpx.Response(404, json={"message": "no route"})

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == "Invalid customer_id"
    assert project.quote_sync_failures == 0
    assert project.quote_id is None


async def _project_with_quote(db, **task_fields) -> AitoProject:
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_id="E1",
        quote_number="DEV26-9001",
        quote_sync_state="pending",
    )
    db.add(project)
    await db.flush()
    db.add(AitoTask(project_id=project.id, position=0, title="Helice", **task_fields))
    await db.commit()
    return project


@pytest.mark.asyncio
async def test_update_preserves_foreign_lines_and_refreshes_status(db_session):
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        # Already set: the expiry-once guard in _update_quote
                        # must not fire a second PUT here — this test is about
                        # the line-item push, not the expiry write.
                        "expiry_date": "2026-08-13",
                        "line_items": [
                            {"line_item_id": "OLD", "sku": "P3DSCAN", "item_order": 1},
                            {"line_item_id": "FOREIGN", "sku": "", "name": "Bobine", "item_order": 2},
                        ],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "sent",
                        "total": 8500,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.quote_status == "sent"
    assert project.quote_total == 8500

    put = next(entry for entry in seen if entry[0] == "PUT")
    assert set(put[2]) == {"line_items"}  # partial PUT: nothing else is sent
    assert put[2]["line_items"][-1] == {"line_item_id": "FOREIGN", "item_order": 3}  # header row, task line, then it


@pytest.mark.asyncio
async def test_a_successful_push_with_no_concurrent_edit_still_settles_idle(db_session):
    """The ordinary path the race guard below must not disturb: with nothing
    bumping the requeue marker mid-round-trip, a successful push still lands
    'idle' and resets the failure accounting, exactly as before that guard
    existed."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    project.quote_sync_failures = 3
    project.quote_sync_error = "a stale message from a past outage"
    await db_session.commit()
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "sent",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_failures == 0
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_update_path_commits_a_freshly_minted_tracking_token_before_the_books_call(
    db_session, test_engine, monkeypatch
):
    """T-024. ``_update_quote`` used to evaluate
    ``notes=await notes_with_tracking(...)`` as the argument to
    ``update_estimate_lines`` itself: for a card whose ``tracking_token`` was
    still NULL, that mint only flushed (``ensure_tracking_token``), leaving
    the session's write transaction open for the whole PUT round trip. The
    fix commits the freshly minted token, right inside ``notes_with_tracking``,
    before returning control to that PUT call.

    Driven the same way the race tests above prove ordering: a real SECOND
    session reads the row from inside a patched ``update_estimate_lines`` --
    the exact point a slow PUT would still be in flight in real life. A
    non-null token read there is only possible if the mint was already
    committed (a flush alone is invisible outside its own session)."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    assert project.tracking_token is None
    await _configure_zoho(db_session)

    real_update_estimate_lines = zoho_service.update_estimate_lines
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    seen_token: list[str | None] = []

    async def interleaved_update_estimate_lines(db, quote_id, line_items, notes=None):
        async with maker() as read_db:
            row = await read_db.get(AitoProject, project.id)
            seen_token.append(row.tracking_token)
        return await real_update_estimate_lines(db, quote_id, line_items, notes=notes)

    monkeypatch.setattr(zoho_service, "update_estimate_lines", interleaved_update_estimate_lines)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "expiry_date": "2026-08-13",
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "sent",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    assert seen_token and seen_token[0] is not None
    await db_session.refresh(project)
    assert project.tracking_token == seen_token[0]


@pytest.mark.asyncio
async def test_update_path_with_an_existing_token_takes_no_extra_commit(db_session, monkeypatch):
    """A card that already carries a token mints nothing, so
    ``notes_with_tracking`` must not add a commit before the Books call --
    the existing per-project transaction boundary (one commit, in
    ``run_sync_once``) stays exactly as it was before T-024."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    project.tracking_token = "K7F3XQ"
    await db_session.commit()
    await _configure_zoho(db_session)

    commit_count = 0
    real_commit = db_session.commit

    async def counting_commit(*args, **kwargs):
        nonlocal commit_count
        commit_count += 1
        return await real_commit(*args, **kwargs)

    monkeypatch.setattr(db_session, "commit", counting_commit)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "expiry_date": "2026-08-13",
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "sent",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    # Exactly the one commit run_sync_once's own per-project loop already
    # made before this fix; no extra commit was inserted for an existing
    # token.
    assert commit_count == 1
    await db_session.refresh(project)
    assert project.tracking_token == "K7F3XQ"


@pytest.mark.asyncio
async def test_update_path_keeps_the_committed_tracking_token_when_books_then_fails(db_session, monkeypatch):
    """The token commit happens before the Books call, so a subsequent
    failure of that same call (sync_project never raises -- it catches and
    records the error) must not roll the mint back. Without the fix, the
    mint would still be sitting flushed-not-committed on the session when
    the failing call raised, and would be lost the moment sync_project's own
    error handling rolled that back.

    ``quote_sync_failures`` is pre-set one short of ``SYNC_FAILURE_LIMIT`` so
    this single failure escalates the project to 'error' -- the branch that
    calls ``_rollback_after_terminal_failure`` -- exercising the strongest
    version of "Books then fails" this module has."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    assert project.tracking_token is None
    project.quote_sync_failures = SYNC_FAILURE_LIMIT - 1
    await db_session.commit()
    await _configure_zoho(db_session)

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.method == "GET" and request.url.path.endswith("/estimates/E1"):
            return httpx.Response(
                200,
                json={
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "expiry_date": "2026-08-13",
                        "line_items": [],
                    }
                },
            )
        if request.method == "PUT" and request.url.path.endswith("/estimates/E1"):
            return httpx.Response(500, json={"message": "Books is down"})
        return httpx.Response(404, json={"message": "no route"})

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.tracking_token is not None


@pytest.mark.asyncio
async def test_an_edit_committed_during_the_books_round_trip_leaves_the_project_pending(db_session, monkeypatch):
    """_update_quote reads the project's own rows (load_export_tasks,
    load_export_shipping) BEFORE the network write to Books, and
    _apply_estimate used to write 'idle' unconditionally once that write
    returned. An edit whose commit lands anywhere in that window is never in
    the line_items just pushed, and routes/aito.py's own _mark_pending is a
    same-value no-op on an already-'pending' row -- nothing else ever
    re-queues it (see aito_quote_sync._requeue_marker's own comment for the
    full shape of the race). The fix: _update_quote snapshots the
    process-local requeue marker before its own read, and _apply_estimate
    only writes 'idle' when nothing bumped it in between.

    Driven deterministically by performing the "concurrent edit" INSIDE the
    patched update_estimate_lines call -- the same point in real life a slow
    PUT to Books would still be in flight -- rather than by racing real
    timing.
    """
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)

    real_update_estimate_lines = zoho_service.update_estimate_lines

    async def interleaved_update_estimate_lines(db, quote_id, line_items, notes=None):
        # Same shape as routes/aito.py:_mark_pending -- re-marks an
        # ALREADY-pending project pending (a same-value no-op on the row
        # itself) and bumps the process-local requeue marker, exactly as the
        # real route handler does via _bump_requeue_marker.
        project.quote_sync_state = "pending"
        project.quote_sync_failures = 0
        _bump_requeue_marker(project.id)
        return await real_update_estimate_lines(db, quote_id, line_items, notes=notes)

    monkeypatch.setattr(zoho_service, "update_estimate_lines", interleaved_update_estimate_lines)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "sent",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    # The push itself succeeded -- Books now holds the right total, and the
    # failure accounting resets exactly as it does on any successful push.
    assert project.quote_total == 5000
    assert project.quote_sync_failures == 0
    assert project.quote_sync_error is None
    # But the edit that landed mid-round-trip was never in the line_items
    # just sent, so the project must stay 'pending' for the next tick to
    # pick it up -- not 'idle', which would tell the card it is in sync.
    assert project.quote_sync_state == "pending"


@pytest.mark.asyncio
async def test_settling_to_idle_prunes_the_requeue_marker_entry(db_session):
    """T-050. ``_requeue_marker``'s sibling ``_deferred_reasons``, in the same
    module and used for the same kind of process-local bookkeeping, is popped
    on every settle path in ``sync_project``; the marker never was, growing
    by one entry per project id for the process lifetime. Fixed by popping on
    the MATCHING branch of ``_apply_estimate`` -- exactly where the marker
    has just been confirmed unchanged since the snapshot this push captured,
    i.e. the one moment this entry's job is provably done.

    A project bumped once before its push starts is what makes this
    observable: a project whose marker was never touched would trivially
    read as "absent" whether or not the pop ran at all.
    """
    project = await _project_with_quote(db_session, scan_cost=5000)
    _bump_requeue_marker(project.id)
    assert project.id in _requeue_marker

    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "sent",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.id not in _requeue_marker


@pytest.mark.asyncio
async def test_a_raced_projects_marker_entry_survives_the_settle_it_prevented(db_session, monkeypatch):
    """T-050's other direction: the pop must NOT run on the non-matching
    branch. That branch leaves the project 'pending' precisely because a
    newer edit bumped the marker while the push was in flight, and discarding
    the entry there would throw away the very signal the next tick needs to
    notice the edit -- reintroducing Critical 1's bug in a new shape (see
    ``_apply_estimate``'s own comment on the pop). Same interleaving shape as
    ``test_an_edit_committed_during_the_books_round_trip_leaves_the_project_pending``
    above, with the one assertion that test cannot make: that the entry the
    interleaved edit bumped is still there afterwards.
    """
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)

    real_update_estimate_lines = zoho_service.update_estimate_lines

    async def interleaved_update_estimate_lines(db, quote_id, line_items, notes=None):
        project.quote_sync_state = "pending"
        project.quote_sync_failures = 0
        _bump_requeue_marker(project.id)
        return await real_update_estimate_lines(db, quote_id, line_items, notes=notes)

    monkeypatch.setattr(zoho_service, "update_estimate_lines", interleaved_update_estimate_lines)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "sent",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert project.id in _requeue_marker


@pytest.mark.asyncio
async def test_a_mark_pending_call_that_rolls_back_before_commit_does_not_bump_the_marker(db_session, test_engine):
    """T-051, direction 2 of one root cause. The bump used to live inside
    routes/aito.py's ``_mark_pending`` itself, which runs BEFORE that
    handler's own commit -- so a handler that called
    ``_mark_pending_if_ours`` and then hit a DB error before ever reaching
    ``_commit_and_wake`` (get_db's own exception handling always rolls back;
    see core/database.py) left a bumped marker behind for an edit that never
    became visible to any other session. That phantom bump costs the next
    tick an extra Books PUT and a misleading ``sync.pushed`` event for a
    project that never actually changed.

    Fixed by moving the bump into ``_commit_and_wake`` (and the equivalent
    post-commit site in ``restore_project``), so it only ever fires once the
    commit it is reporting has actually happened. A rollback before that
    point now leaves no trace in the marker at all -- driven here with a real
    second session so the rollback is the genuine SQLAlchemy operation a
    request's exception handling would perform, not a stand-in for it.
    """
    from backend.app.api.routes import aito as aito_routes

    project = await _project_with_quote(db_session, scan_cost=5000)
    baseline = _requeue_marker.get(project.id)

    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as edit_db:
        edit_project = await edit_db.get(AitoProject, project.id)
        aito_routes._mark_pending_if_ours(edit_project)
        assert edit_project.quote_sync_state == "pending"
        # The DB error a real handler would have hit before reaching
        # _commit_and_wake -- simulated directly, since what matters here is
        # that this session's changes never commit.
        await edit_db.rollback()

    assert _requeue_marker.get(project.id) == baseline


@pytest.mark.asyncio
async def test_an_edit_marked_pending_before_the_workers_capture_but_committed_only_after_its_read_leaves_the_project_pending(
    db_session, test_engine, monkeypatch
):
    """T-051, direction 1 of the same root cause. With the marker bumped
    inside ``_mark_pending`` (before that handler's own commit), an edit
    whose ``_mark_pending`` call ran BEFORE the sync worker captured its own
    snapshot -- but whose COMMIT landed only after the worker's own row read
    -- still slipped through the equal-marker check: the worker's snapshot
    already included a bump for row changes that were not yet visible to it
    when it read them, so the push it built never contained this edit, yet
    the marker still matched at the end and the project settled 'idle'
    anyway.

    Fixed by moving the bump to fire only once the edit's own commit has
    actually returned (see ``_commit_and_wake``): a ``_mark_pending_if_ours``
    call on its own -- with no commit behind it yet -- cannot move the
    marker any more, so the worker's snapshot cannot include an edit whose
    row changes it has not yet been able to see.

    Driven deterministically: the "edit already marked pending" step runs, in
    memory, before ``run_sync_once`` is even called (so it can never race the
    worker's own snapshot by timing), and the edit's actual commit -- via the
    real ``routes/aito.py._commit_and_wake``, on its own DB session -- is
    performed from inside the mocked ``update_estimate_lines`` PUT, the same
    point ``_update_quote``'s own read of the project's task rows
    (``load_export_tasks``) has already completed and the push it built is
    already on the wire.
    """
    from backend.app.api.routes import aito as aito_routes

    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)

    # The "edit's _mark_pending call", performed before the worker ever
    # starts. Under the OLD (pre-T-051) code this alone bumped the marker;
    # under the fix it must not, since nothing has committed yet.
    aito_routes._mark_pending_if_ours(project)
    assert _requeue_marker.get(project.id) is None

    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    real_update_estimate_lines = zoho_service.update_estimate_lines

    async def interleaved_update_estimate_lines(db, quote_id, line_items, notes=None):
        # The edit's own commit, on its own session, landing only now --
        # strictly after _update_quote's requeue_marker snapshot (captured as
        # the very first line of that function) and after its own read of
        # the project's task rows (load_export_tasks, which line_items above
        # already proves ran).
        async with maker() as edit_db:
            edit_project = await edit_db.get(AitoProject, project.id)
            await aito_routes._commit_and_wake(edit_db, True, edit_project.id)
        return await real_update_estimate_lines(db, quote_id, line_items, notes=notes)

    monkeypatch.setattr(zoho_service, "update_estimate_lines", interleaved_update_estimate_lines)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "sent",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"


@pytest.mark.asyncio
async def test_sync_recomputes_board_column_so_the_card_does_not_go_stale(db_session):
    """Critical 2: sync_project writes quote_status straight onto the project
    but has no notion of board_column, and _to_response derives move_lock from
    the LIVE quote_status while returning the STORED board_column. Without
    run_sync_once also recomputing and storing board_column, a card sitting in
    Printing whose quote comes back `sent` renders self-contradictory: parked
    in Printing but locked with a "waiting on the client" badge. A project
    that sits in `print` while Books reports its estimate `sent` must end the
    sync tick relocated to `waiting`.

    The local status here is deliberately UNDECIDED ('draft'): a DECIDED one is
    no longer overwritten by an undecided remote (see _apply_estimate's guard
    and test_a_local_acceptance_survives_a_task_edit_while_books_still_says_sent),
    so staging this with a local 'accepted' would exercise a write the module
    is now specifically built not to make, and prove nothing about
    board_column."""
    project = await _project_with_quote(db_session, impression_cost=5000, impression_done=True)
    project.board_column = "print"
    project.quote_status = "draft"
    await db_session.commit()
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "sent",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_status == "sent"
    assert project.board_column == "waiting"


@pytest.mark.asyncio
async def test_invoiced_quote_is_locked_and_never_written(db_session):
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "accepted",
                        "is_transaction_created": True,
                        "invoiced_amount": 8500,
                    }
                }
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert not any(entry[0] == "PUT" for entry in seen)


@pytest.mark.asyncio
async def test_invoiced_lock_stamps_quote_invoiced(db_session):
    """Task 10: 'locked' also covers tax-exclusive quotes (see
    test_tax_exclusive_estimate_is_locked_and_never_written below), so the
    board's "this job is billed" glow cannot key off quote_sync_state alone.
    An estimate Books reports as invoiced (is_transaction_created) must stamp
    the dedicated quote_invoiced flag alongside the existing lock."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "accepted",
                        "is_transaction_created": True,
                        "invoiced_amount": 8500,
                    }
                }
            },
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert project.quote_invoiced is True


@pytest.mark.asyncio
async def test_invoicing_a_quote_never_unmakes_the_local_acceptance(db_session):
    """Books reporting 'invoiced' is not evidence against our 'accepted'.

    Every other invoiced-lock test above has Books still reporting 'accepted'
    on the estimate it has already billed, which is why none of them caught
    this: once Books flips the estimate's own status to 'invoiced', the lock
    used to adopt that string straight over the local decision. 'invoiced' is
    not a board status — `evaluate` reads anything that is not 'accepted' as
    "not authorised yet" — so the card fell back to Devis, and `_apply_rules`
    then PERSISTED that, destroying the stored Finish/Done choice for good.

    Observed in production: project 21 was dragged to Done at 13:19:44 and the
    very next tick's `sync.locked` moved it done -> devis at 13:20:27.
    """
    project = await _project_with_quote(db_session, scan_cost=5000, scan_done=True)
    project.quote_status = "accepted"
    project.board_column = "done"
    await db_session.commit()
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "invoiced",
                        "is_transaction_created": True,
                        "invoiced_amount": 8500,
                    }
                }
            },
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert project.quote_invoiced is True
    # The acceptance survives the invoice...
    assert project.quote_status == "accepted"
    # ...and so does the operator's manual Done.
    assert project.board_column == "done"


@pytest.mark.asyncio
async def test_tax_exclusive_lock_does_not_stamp_quote_invoiced(db_session):
    """Task 10: a tax-exclusive estimate locks for a reason that has nothing
    to do with Books invoicing it — the glow must not claim it was invoiced
    just because it shares the same quote_sync_state."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": False,
                        "line_items": [],
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert project.quote_invoiced is False


@pytest.mark.asyncio
async def test_accepted_quote_still_pushes(db_session):
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "accepted",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted", "total": 5000}},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert any(entry[0] == "PUT" for entry in seen)


@pytest.mark.asyncio
async def test_impression_cost_is_written_back_to_what_the_quote_can_express(db_session):
    project = await _project_with_quote(db_session, impression_cost=2401, impression_quantity=2)
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "draft", "total": 2400}},
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    task_row = (await db_session.execute(select(AitoTask).where(AitoTask.project_id == project.id))).scalar_one()
    # 2401 over 2 units cannot be expressed at price_precision 0; the project
    # adopts the achievable figure so the two sides never disagree.
    assert task_row.impression_cost == 2400


@pytest.mark.asyncio
async def test_a_cost_edited_by_another_session_mid_round_trip_survives_the_write_back(
    db_session, test_engine, monkeypatch
):
    """T-007. ``_write_back_rounded_costs`` used to re-derive "what was
    pushed" from a re-select of the project's AitoTask rows, run AFTER
    ``update_estimate_lines``'s network round trip returned. That re-select
    is not trustworthy either way: if the session's identity map still holds
    the rows ``load_export_tasks`` loaded a moment earlier (unexpired, since
    this app runs with ``expire_on_commit=False``), SQLAlchemy hands back
    those SAME in-memory objects without repopulating them from the
    database, so the re-select silently returns pre-round-trip data even
    though the database itself has moved on; if nothing still references
    those rows, the re-select instead returns whatever is in the database
    *right now* — which, if an operator committed a cost edit on a different
    session while the round trip was on the wire, is the OPERATOR'S figure,
    not the one that was pushed. Either way, the old code's unconditional
    ``setattr`` + flush (an UPDATE by primary key, no value check at all)
    stomped that edit with a total rounded from data that does not describe
    what Books was actually just told: 2401 over 2 units pushed, rounded to
    2400, and written back over the operator's 5000 regardless of how the
    5000 got there.

    Fixed by capturing the pushed cost snapshot (``_snapshot_pushed_costs``)
    in the same breath as ``load_export_tasks``, BEFORE the round trip opens
    the window, and writing back only via a Core UPDATE conditioned on
    ``<service>_cost == pushed_value``: a row whose stored cost no longer
    equals what was actually pushed is left exactly as the operator
    committed it.
    """
    project = await _project_with_quote(db_session, impression_cost=2401, impression_quantity=2)
    await _configure_zoho(db_session)

    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    real_update_estimate_lines = zoho_service.update_estimate_lines

    async def interleaved_update_estimate_lines(db, quote_id, line_items, notes=None):
        # The operator's own edit, committed on its own session while this
        # round trip is still in flight -- exactly the window
        # `_write_back_rounded_costs` must not let leak into its own write.
        async with maker() as edit_db:
            edit_row = (await edit_db.execute(select(AitoTask).where(AitoTask.project_id == project.id))).scalar_one()
            edit_row.impression_cost = 5000
            await edit_db.commit()
        return await real_update_estimate_lines(db, quote_id, line_items, notes=notes)

    monkeypatch.setattr(zoho_service, "update_estimate_lines", interleaved_update_estimate_lines)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "draft", "total": 2400}},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1

    # A fresh session, deliberately -- so this read cannot be an identity-map
    # hit against anything either db_session or the interleaved edit_db
    # session loaded; it is the database's own current truth.
    async with maker() as check_db:
        task_row = (await check_db.execute(select(AitoTask).where(AitoTask.project_id == project.id))).scalar_one()
    # The operator's edit survives untouched -- NOT re-rounded (5000 is
    # already an exact multiple of the quantity, so if the write-back had
    # rounded from the operator's OWN new figure instead of skipping outright
    # it would also land on 5000 by coincidence; the real proof is the next
    # test, which confirms the write-back is skipped, not merely a no-op).
    assert task_row.impression_cost == 5000


@pytest.mark.asyncio
async def test_write_back_is_skipped_entirely_once_a_concurrent_edit_lands(db_session, test_engine, monkeypatch):
    """Same interleaving as above, but with an edited figure (5001) that is
    NOT an exact multiple of the quantity -- so a write-back that rounded
    from the operator's post-edit value (rather than skipping the row
    outright) would visibly change it to 5000, right on top of the edit.
    Proves the fix's conditional UPDATE genuinely no-ops on a superseded row
    rather than coincidentally reproducing the right answer.
    """
    project = await _project_with_quote(db_session, impression_cost=2401, impression_quantity=2)
    await _configure_zoho(db_session)

    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    real_update_estimate_lines = zoho_service.update_estimate_lines

    async def interleaved_update_estimate_lines(db, quote_id, line_items, notes=None):
        async with maker() as edit_db:
            edit_row = (await edit_db.execute(select(AitoTask).where(AitoTask.project_id == project.id))).scalar_one()
            edit_row.impression_cost = 5001
            await edit_db.commit()
        return await real_update_estimate_lines(db, quote_id, line_items, notes=notes)

    monkeypatch.setattr(zoho_service, "update_estimate_lines", interleaved_update_estimate_lines)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "draft", "total": 2400}},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1

    async with maker() as check_db:
        task_row = (await check_db.execute(select(AitoTask).where(AitoTask.project_id == project.id))).scalar_one()
    # Must stay exactly 5001 -- untouched, unrounded. 5000 would mean the
    # write-back rounded the operator's post-edit figure instead of skipping
    # a row whose cost no longer matches what was pushed.
    assert task_row.impression_cost == 5001


@pytest.mark.asyncio
async def test_write_back_rounds_every_services_cost(db_session):
    """A line is rate x quantity at price_precision 0, so 2401 over 2 units
    is unrepresentable on ANY service, not just printing."""
    project = await _project_with_quote(
        db_session,
        usinage_cost=2401.0,
        usinage_quantity=2,
        scan_cost=1000.0,
        scan_quantity=4,
        impression_cost=2401.0,
        impression_quantity=2,
    )

    pushed_costs = await _snapshot_pushed_costs(db_session, project.id)
    await _write_back_rounded_costs(db_session, pushed_costs)
    task_row = (await db_session.execute(select(AitoTask).where(AitoTask.project_id == project.id))).scalar_one()

    # 2401 / 2 = 1200.5 -> rate 1200 (banker's rounding on .5) x 2 = 2400
    assert task_row.usinage_cost == round(2401.0 / 2) * 2
    assert task_row.impression_cost == round(2401.0 / 2) * 2
    # An exactly-divisible cost is left alone.
    assert task_row.scan_cost == 1000.0


@pytest.mark.asyncio
async def test_upstream_failures_escalate_to_error_after_the_limit(db_session):
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(503, json={"message": "down"})

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    for _ in range(SYNC_FAILURE_LIMIT - 1):
        await run_sync_once(db_session)
        await db_session.refresh(project)
        assert project.quote_sync_state == "pending"
    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"


@pytest.mark.asyncio
async def test_a_500_still_increments_failures_unlike_a_429(db_session):
    """Contrast with the 429 tests below: a genuine outage (any non-429
    upstream error) keeps spending SYNC_FAILURE_LIMIT's retry budget exactly
    as it did before T-009 -- only the 429 case was carved out into a
    deferral."""
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(503, json={"message": "down"})

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert project.quote_sync_failures == 1
    assert project.quote_sync_error == "Zoho Books error (HTTP 503)"


@pytest.mark.asyncio
async def test_429_defers_a_pending_project_without_touching_failures_or_error(db_session):
    """T-009: a rate limit is not evidence anything is wrong with the
    project. Unlike the 500/503 case just above, it must leave
    quote_sync_failures and quote_sync_error exactly as they were and stay
    'pending' -- no card-visible error, no spent retry budget."""
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client de passage",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice grise", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(429, json={"message": "Rate limited"})

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert project.quote_sync_failures == 0
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_429_on_first_of_three_selected_projects_stops_the_tick(db_session):
    """The bug T-009 fixes: without the break, a 429 on the first project of
    a tick was followed by one more throttled request per remaining project,
    deepening the throttle. The other two projects here must never be
    attempted at all this tick -- left exactly as the sweep found them, to
    retry next tick."""
    projects = []
    for i in range(3):
        project = AitoProject(
            description=f"Piece {i}",
            board_column="devis",
            position=i,
            client_id="C1",
            client_name="Client",
            quote_sync_state="pending",
        )
        db_session.add(project)
        await db_session.flush()
        db_session.add(AitoTask(project_id=project.id, position=0, title="Piece", scan_cost=5000))
        projects.append(project)
    await db_session.commit()
    await _configure_zoho(db_session)

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        calls.append(request.url.path)
        return httpx.Response(429, json={"message": "Rate limited"})

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    assert len(calls) == 1  # only the first project's request ever reached Books

    for project in projects:
        await db_session.refresh(project)
        assert project.quote_sync_state == "pending"
        assert project.quote_sync_failures == 0
        assert project.quote_sync_error is None


class _FakeMonotonicClock:
    """Stands in for ``aito_quote_sync``'s ``time`` name, handing back a
    scripted sequence of ``monotonic()`` values -- the same approach
    ``test_zoho_service.py``'s ``_ScriptedClock`` uses for ``zoho.datetime``.

    Rebinds the MODULE-LEVEL ``time`` name inside ``aito_quote_sync`` itself
    (``monkeypatch.setattr(aito_quote_sync, "time", ...)``), not
    ``time.monotonic`` on the real, process-wide ``time`` module: that module
    is a single shared object, and ``zoho.py``'s own OAuth token cache
    (``self._expires_at``, compared against ``time.monotonic()``) reads the
    very same name -- mutating it globally desyncs a scripted call count from
    what the test controls (Books' access-token check/set costs its own
    ``monotonic()`` reads on every request) and, worse, an exhausted or
    frozen global clock can wedge asyncio/httpx internals that also lean on
    real wall-clock progress, hanging the test in teardown rather than
    failing it. Once the script is down to its last value, every further
    call repeats it, exactly like ``_ScriptedClock``.
    """

    def __init__(self, values):
        self._values = list(values)

    def monotonic(self):
        return self._values.pop(0) if len(self._values) > 1 else self._values[0]


@pytest.mark.asyncio
async def test_429_with_retry_after_holds_reconciles_but_not_pushes(db_session, monkeypatch):
    """T-028, as revised 2026-10-01: a 429's ``Retry-After`` arms a hold on
    BACKGROUND reads. It does not hold a push: before that revision a hold
    earned by the sweep parked every creation and edit until Books'
    Retry-After ran out (15 minutes at a time in production, while Books was
    accepting writes). A wake drain inside the window still attempts the
    pending card — one Books request, and if that is refused too the card
    simply stays pending with no failure counted. A push that succeeds clears
    the hold."""
    from backend.app.services import aito_quote_sync

    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)

    calls: list[str] = []

    def rate_limited(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        calls.append(request.url.path)
        return httpx.Response(429, json={"message": "Rate limited"}, headers={"Retry-After": "30"})

    zoho_service.transport = httpx.MockTransport(rate_limited)
    zoho_service.invalidate_token()

    # A frozen clock: every read (run_sync_once's own, the 429 handler's)
    # sees 100.0, so the hold is exactly Retry-After past it and every drain
    # below runs well inside the window.
    monkeypatch.setattr(aito_quote_sync, "time", _FakeMonotonicClock([100.0]))

    assert await run_sync_once(db_session) == 1
    assert len(calls) == 1
    assert aito_quote_sync._throttled_until == 130.0  # 100.0 + Retry-After: 30

    # The wake drain, fired immediately by an operator's next edit: still
    # inside the 30s window, and the push is attempted all the same.
    assert await run_sync_once(db_session, pending_only=True) == 1
    assert len(calls) == 2

    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert project.quote_sync_failures == 0
    assert project.quote_sync_error is None

    # A full sweep inside the window is a push-only pass too: the pending
    # card is tried again, nothing is reconciled.
    assert await run_sync_once(db_session) == 1
    assert len(calls) == 3

    # Books answers again: the push lands and a successful sync clears the
    # hold.
    monkeypatch.setattr(aito_quote_sync, "time", _FakeMonotonicClock([131.0]))
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "sent",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session, pending_only=True) == 1
    assert any(entry[0] == "PUT" for entry in seen)
    assert aito_quote_sync._throttled_until is None

    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_failures == 0
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_429_without_retry_after_uses_the_fallback_window(db_session, monkeypatch):
    """T-028: Books does not always send a ``Retry-After`` header. Absent one,
    the throttle must still use a bounded fallback window rather than not
    deferring at all."""
    from backend.app.services import aito_quote_sync

    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)

    def rate_limited(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(429, json={"message": "Rate limited"})  # no Retry-After header

    zoho_service.transport = httpx.MockTransport(rate_limited)
    zoho_service.invalidate_token()
    monkeypatch.setattr(aito_quote_sync, "time", _FakeMonotonicClock([100.0]))

    assert await run_sync_once(db_session) == 1
    assert aito_quote_sync._throttled_until == 100.0 + aito_quote_sync._RATE_LIMIT_FALLBACK_SECONDS

    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert project.quote_sync_failures == 0
    assert project.quote_sync_error is None


@pytest.mark.asyncio
@pytest.mark.parametrize("header_value", ["999999", "inf", "nan", "-5"])
async def test_429_retry_after_is_bounded_or_falls_back_on_a_bad_value(db_session, monkeypatch, header_value):
    """T-028/T-025 (triaged): a huge-but-finite ``Retry-After`` must be capped
    rather than trusted outright, and a non-finite or negative one (which
    ``_parse_retry_after`` happily hands back as ``float("inf")``/``"nan"``/a
    negative number -- it only rejects a value that fails ``float()``
    entirely) must fall back to the fixed window instead of deferring
    forever, not at all, or blowing up the comparison against it."""
    from backend.app.services import aito_quote_sync

    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)

    def rate_limited(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(429, json={"message": "Rate limited"}, headers={"Retry-After": header_value})

    zoho_service.transport = httpx.MockTransport(rate_limited)
    zoho_service.invalidate_token()
    monkeypatch.setattr(aito_quote_sync, "time", _FakeMonotonicClock([100.0]))

    assert await run_sync_once(db_session) == 1

    if header_value == "999999":
        expected_window = aito_quote_sync._RATE_LIMIT_MAX_RETRY_SECONDS
    else:
        expected_window = aito_quote_sync._RATE_LIMIT_FALLBACK_SECONDS
    assert aito_quote_sync._throttled_until == 100.0 + expected_window

    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert project.quote_sync_failures == 0
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_an_errored_project_with_no_quote_id_is_reselected_and_retried(db_session):
    """T-008: a project whose very first push (the CREATE) never succeeded
    has no quote_id, so once it escalates to 'error' after SYNC_FAILURE_LIMIT
    outages it used to match neither of run_sync_once's SELECT branches
    ('pending', or 'quote_id is not None') and would sit showing "Zoho Books
    unreachable" forever -- retried only if a human edited the card. The
    sweep's new second clause (active, quote_id IS NULL, 'error') fixes
    that: this project must be reselected on its own, with no edit, and its
    quote actually created the moment Books answers again."""
    project = AitoProject(
        description="Jamais cree",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Piece", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    def failing(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(503, json={"message": "down"})

    zoho_service.transport = httpx.MockTransport(failing)
    zoho_service.invalidate_token()

    for _ in range(SYNC_FAILURE_LIMIT):
        await run_sync_once(db_session)
        await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_id is None
    assert project.quote_sync_error is not None
    assert project.quote_sync_failures == SYNC_FAILURE_LIMIT

    # Books answers again. No route handler ever marks the project pending
    # again -- this must be the sweep re-selecting it on its own.
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E-RECOVERED",
                        "estimate_number": "DEV26-9010",
                        "date": "2026-09-03",
                        "status": "draft",
                        "total": 5000,
                        "last_modified_time": "2026-09-03T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_id == "E-RECOVERED"
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_error is None
    assert project.quote_sync_failures == 0
    assert any(entry[0] == "POST" for entry in seen)


@pytest.mark.asyncio
async def test_an_errored_project_with_no_quote_id_adopts_an_orphan_estimate_on_retry(db_session):
    """T-008 + I4 combined: the IntegrityError scenario in the audit finding
    -- a CREATE's POST reaches Books, but the commit that would have
    recorded the returned quote_id fails (e.g. it collides with
    ``uq_aito_project_active_quote``) -- leaves the project 'error' with
    quote_id still NULL locally, while Books already holds an orphan
    estimate under this project's AITO-{id} reference. Once the sweep
    reselects that project (see the test above), the retry must go through
    _create_quote's own find_estimate_by_reference guard and adopt the
    orphan's identity instead of POSTing a duplicate -- exactly the
    protection a 'pending' project with no quote_id already gets."""
    project = AitoProject(
        description="Orpheline",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="error",
        quote_sync_error="Zoho Books unreachable",
        quote_sync_failures=SYNC_FAILURE_LIMIT,
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Piece", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {
                    "estimates": [
                        {
                            "estimate_id": "E-ORPHAN",
                            "estimate_number": "DEV26-9011",
                            "reference_number": f"AITO-{project.id}",
                            "customer_id": "C1",
                            "date": org_today(),
                            "status": "draft",
                            "total": 5000,
                            "last_modified_time": "2026-09-03T09:00:00-1000",
                        }
                    ]
                },
                ("GET", "/estimates/E-ORPHAN"): {
                    "estimate": {
                        "estimate_id": "E-ORPHAN",
                        "estimate_number": "DEV26-9011",
                        "status": "draft",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "expiry_date": "2026-08-13",
                        "line_items": [{"line_item_id": "L1", "sku": "P3DSCAN", "item_order": 1}],
                    }
                },
                ("PUT", "/estimates/E-ORPHAN"): {
                    "estimate": {
                        "estimate_id": "E-ORPHAN",
                        "estimate_number": "DEV26-9011",
                        "status": "draft",
                        "total": 5000,
                        "last_modified_time": "2026-09-30T09:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_id == "E-ORPHAN"
    assert project.quote_number == "DEV26-9011"
    assert not any(entry[0] == "POST" for entry in seen)
    # And the same pass finished the job: full re-read, line push, idle.
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_failures == 0
    assert any(entry[0] == "PUT" and entry[1].endswith("/estimates/E-ORPHAN") for entry in seen)
    # The adopted object is only a list summary (no line_items), so the
    # adoption itself lands on 'pending', not 'error' -- staying 'error'
    # would send the update down the reconcile branch instead of
    # _update_quote (quote_id is now set), which would never push this
    # project's real lines and would leave the card's error icon showing
    # forever despite the retry having half-succeeded. The same pass then
    # runs _update_quote, which is what settles it to 'idle' above.
    assert project.quote_sync_error is None
    assert project.quote_sync_failures == 0


@pytest.mark.asyncio
async def test_project_row_vanished_before_the_loop_reaches_it_is_skipped(db_session, monkeypatch):
    """The id was selected up front by run_sync_once's initial SELECT, but the
    row is gone by the time the per-iteration db.get() runs for it — e.g. hard
    deleted by something else in the same tick window. Must be skipped
    silently: no Zoho call, and the (nonexistent) project is certainly never
    flipped to 'error'."""
    project = AitoProject(
        description="Va disparaitre",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Task", scan_cost=5000))
    await db_session.commit()
    project_id = project.id
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(zoho_handler({}, seen))
    zoho_service.invalidate_token()

    original_get = db_session.get

    async def get_as_if_deleted(model, ident, *args, **kwargs):
        if model is AitoProject and ident == project_id:
            return None
        return await original_get(model, ident, *args, **kwargs)

    monkeypatch.setattr(db_session, "get", get_as_if_deleted)

    assert await run_sync_once(db_session) == 0
    assert seen == []

    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_trashing_a_project_declines_its_quote_and_snapshots_the_status(db_session):
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.status = "deleted"
    await db_session.commit()
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {"estimate_id": "E1", "status": "sent", "invoiced_amount": 0, "line_items": []}
                },
                ("POST", "/status/declined"): {"message": "ok"},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status_before_trash == "sent"
    assert project.quote_status == "declined"
    assert project.quote_sync_state == "idle"
    assert any(entry[1].endswith("/status/declined") for entry in seen)
    assert not any(entry[0] == "PUT" for entry in seen)


@pytest.mark.asyncio
async def test_a_restore_committed_during_the_get_estimate_round_trip_is_not_declined(
    db_session, test_engine, monkeypatch
):
    """T-068. ``_reconcile_status`` branched on ``project.status`` as loaded
    by ``run_sync_once``'s ``db.get()``, BEFORE ``_update_quote``'s own
    ``get_estimate`` round trip -- and nothing refreshed it in between. A
    card trashed and then restored while that Books call was still in
    flight got declined anyway: the worker resumed on its stale 'deleted'
    snapshot, took the decline branch, and POSTed
    ``advance_estimate_status(..., 'declined', ...)`` against the live
    estimate for a card the operator had already put back on the board.

    Driven deterministically: the "operator hits Restore" step runs, on a
    real second session, from inside a patched ``get_estimate`` -- the exact
    point in real life a slow GET to Books would still be in flight.
    """
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.status = "deleted"
    await db_session.commit()

    real_get_estimate = zoho_service.get_estimate
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def interleaved_get_estimate(db, quote_id):
        # The "operator hits Restore" -- a real commit from a real second
        # session, landing while the worker's own get_estimate call is still
        # in flight.
        async with maker() as edit_db:
            edit_project = await edit_db.get(AitoProject, project.id)
            edit_project.status = "active"
            await edit_db.commit()
        return await real_get_estimate(db, quote_id)

    monkeypatch.setattr(zoho_service, "get_estimate", interleaved_get_estimate)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("POST", "/status/declined"): {"message": "ok"},
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "total": 1,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)

    # The restore survives (it always did -- `status` was never overwritten
    # by the worker's own session). What must ALSO be true: the worker never
    # declines the live estimate the operator just restored, and never
    # writes a 'declined' quote_status onto a card that is back on the board.
    assert project.status == "active"
    assert project.quote_status != "declined"
    assert not any(entry[1].endswith("/status/declined") for entry in seen)


@pytest.mark.asyncio
async def test_restoring_reapplies_the_snapshotted_status(db_session):
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.quote_status = "declined"
    project.quote_status_before_trash = "accepted"
    await db_session.commit()
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "declined",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("POST", "/status/accepted"): {"message": "ok"},
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted", "total": 1}},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status_before_trash is None
    assert any(entry[1].endswith("/status/accepted") for entry in seen)
    # The status restore is only half the tick: with is_inclusive_tax present,
    # the worker must fall through to the normal push afterwards. Without this
    # field a fail-closed guard would lock the project here and skip the PUT
    # entirely, which is exactly the coverage gap this test now closes.
    assert any(entry[0] == "PUT" for entry in seen)
    assert project.quote_sync_state == "idle"


@pytest.mark.asyncio
async def test_a_quote_that_was_a_draft_comes_back_as_sent_on_restore(db_session):
    """Books offers no /status/draft, so a restore puts the estimate back to
    'sent' — its nearest legal state, and the literal truth: the trash path's
    sent-first chain really did mark it sent before declining it.

    This replaces an assertion that such a quote simply STAYED declined. That
    was written when a decline POST against a draft still 400'd (so the case
    was unreachable) and when the board still offered Accept on a declined
    card. Both changed, and 'declined' became an absorbing state a restored
    project could never leave."""
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.quote_status = "declined"
    project.quote_status_before_trash = "draft"
    await db_session.commit()
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "declined",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("POST", "/status/sent"): {"message": "ok"},
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "sent", "total": 1}},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status == "sent"
    assert project.quote_status_before_trash is None
    assert any(entry[1].endswith("/status/sent") for entry in seen)
    assert not any(entry[1].endswith("/status/declined") for entry in seen)
    # Same as the accepted-snapshot restore above: the status hop is only half
    # the tick, the line-item push must still happen.
    assert any(entry[0] == "PUT" for entry in seen)


@pytest.mark.asyncio
async def test_a_local_acceptance_survives_a_task_edit_while_books_still_says_sent(db_session):
    """Important 2. Accepting a card whose estimate was still a draft marks it
    sent first; if the accept POST then fails, the board holds 'accepted' while
    Books holds 'sent'. The next task edit takes the pending path, and
    _apply_estimate used to copy Books' 'sent' straight back over the local
    acceptance — knocking the card off its work columns, hiding the Done
    toggle, 422-ing every tick, and leaving reconcile_quote_status unable to
    repair it (with an UNDECIDED local status it adopts Books' forever).

    A DECIDED local status is never replaced by an UNDECIDED remote one."""
    project = await _project_with_quote(db_session, impression_cost=5000, impression_done=True)
    await _configure_zoho(db_session)
    project.quote_status = "accepted"
    project.board_column = "print"
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {"estimate_id": "E1", "status": "sent", "total": 5000},
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_status == "accepted"
    # And the card stays on a WORK column — the rules advance it to 'finish'
    # because its impression is ticked — rather than being sent back to
    # 'waiting' by a status the shop never left.
    assert project.board_column == "finish"


@pytest.mark.asyncio
async def test_an_accept_committed_during_the_push_round_trip_is_not_overwritten_by_a_stale_remote_status(
    db_session, test_engine, monkeypatch
):
    """T-069. ``_apply_estimate``'s ``_DECIDED`` guard read
    ``project.quote_status`` as loaded before ``_update_quote``'s own
    ``get_estimate``/``update_estimate_lines`` round trip, and nothing
    refreshed it in between. An Accept committed by a DIFFERENT session
    (``routes/aito.py``'s ``set_quote_status``, which does not mark the
    project pending and so bumps no ``_requeue_marker`` either -- that
    machinery cannot see this) while either network call was in flight was
    therefore invisible to the guard: it read the stale, still-undecided
    local status, the guard passed, and Books' still-stale 'sent' was copied
    straight back over the fresh acceptance.

    Driven deterministically: the "operator clicks Accept" step runs, on a
    real second session, from inside a patched ``update_estimate_lines`` --
    the exact point in real life a slow PUT to Books would still be in
    flight.
    """
    project = await _project_with_quote(db_session, scan_cost=5000)
    project.quote_status = "sent"
    await db_session.commit()
    await _configure_zoho(db_session)

    real_update_estimate_lines = zoho_service.update_estimate_lines
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def interleaved_update_estimate_lines(db, quote_id, line_items, notes=None):
        async with maker() as edit_db:
            edit_project = await edit_db.get(AitoProject, project.id)
            edit_project.quote_status = "accepted"
            edit_project.quote_accepted_at = datetime(2026, 7, 29, 12, 0, 0)
            await edit_db.commit()
        return await real_update_estimate_lines(db, quote_id, line_items, notes=notes)

    monkeypatch.setattr(zoho_service, "update_estimate_lines", interleaved_update_estimate_lines)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        # Deliberately DIFFERENT from the project's pre-race
                        # 'sent' status, not merely undecided: adopting this
                        # over a stale 'sent' local snapshot is a genuine
                        # write, so a broken guard is caught even if
                        # SQLAlchemy would otherwise treat a same-value
                        # reassignment as nothing to flush.
                        "status": "viewed",
                        "total": 5000,
                        "last_modified_time": "2026-07-29T11:00:00-1000",
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_status == "accepted"


@pytest.mark.asyncio
async def test_a_push_never_resolves_two_disagreeing_decisions_in_books_favour(db_session):
    """The C1 exit, undone by a copy-back. Accept on a DECLINED card writes
    'accepted' locally while the Books POST is best-effort (it can return
    zoho_synced=False), so the board holds 'accepted' against a Books
    'declined'. The next pending event of any kind — a task edit, an
    add/delete, the panel's Retry sync — comes through _apply_estimate.

    A guard phrased as "remote not in _DECIDED" passes here, because 'declined'
    IS decided, and silently re-declines the card. Two disagreeing decisions
    are the reconciler's conflict to record, never this path's to resolve."""
    project = await _project_with_quote(db_session, impression_cost=5000, impression_done=True)
    await _configure_zoho(db_session)
    project.quote_status = "accepted"
    project.board_column = "print"
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "declined",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "declined", "total": 5000}},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_status == "accepted"
    # And the card stays on a work column rather than being swept to 'done' by
    # a decline nobody on this side made.
    assert project.board_column == "finish"


@pytest.mark.asyncio
async def test_a_push_still_adopts_books_status_when_ours_is_undecided(db_session):
    """The other half of the same guard: the copy-back is not disabled, only
    made asymmetric. A client viewing the quote is still news to us."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    project.quote_status = "sent"
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "viewed",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "viewed", "total": 5000}},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_status == "viewed"


@pytest.mark.asyncio
async def test_an_invoiced_quote_is_never_declined_by_trashing(db_session):
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.status = "deleted"
    await db_session.commit()
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {"estimate_id": "E1", "status": "accepted", "invoiced_amount": 900}
                }
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert not any("/status/" in entry[1] for entry in seen)


@pytest.mark.asyncio
async def test_a_trashed_project_with_no_quote_costs_no_call(db_session):
    await _configure_zoho(db_session)
    db_session.add(
        AitoProject(
            description="Jamais devise",
            board_column="devis",
            position=0,
            status="deleted",
            quote_sync_state="pending",
        )
    )
    await db_session.commit()
    seen: list = []
    zoho_service.transport = httpx.MockTransport(zoho_handler({}, seen))
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    assert seen == []


@pytest.mark.asyncio
async def test_project_state_changed_away_from_pending_before_the_loop_reaches_it_is_skipped(db_session, monkeypatch):
    """The id was selected up front, but something else already moved the
    project's state on (e.g. a concurrent request handler) by the time the
    loop's db.get() reaches it. Must be skipped, not reprocessed and not
    flipped to 'error'."""
    project = AitoProject(
        description="Deja traite ailleurs",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Task", scan_cost=5000))
    await db_session.commit()
    project_id = project.id
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(zoho_handler({}, seen))
    zoho_service.invalidate_token()

    original_get = db_session.get

    async def get_with_state_moved_on(model, ident, *args, **kwargs):
        obj = await original_get(model, ident, *args, **kwargs)
        if model is AitoProject and ident == project_id and obj is not None:
            obj.quote_sync_state = "idle"
        return obj

    monkeypatch.setattr(db_session, "get", get_with_state_moved_on)

    assert await run_sync_once(db_session) == 0
    assert seen == []

    # refresh() re-queries the DB and overwrites the in-memory attribute,
    # discarding the uncommitted "idle" the monkeypatch set above — proving
    # the guard never persisted anything for this project either.
    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert project.quote_sync_error is None


# --- Instant quote creation: wake-driven pending-only drain ------------------


def _estimate_body(estimate_id: str = "E1") -> dict:
    return {
        "estimate": {
            "estimate_id": estimate_id,
            "estimate_number": "DEV26-9001",
            "date": "2026-07-29",
            "status": "draft",
            "total": 5000,
            "last_modified_time": "2026-07-29T10:00:00-1000",
            "is_inclusive_tax": True,
        }
    }


@pytest.mark.asyncio
async def test_pending_only_drain_creates_the_quote_but_reconciles_nothing(db_session):
    """The wake path must cost only the Books calls the pending project was
    going to spend anyway. A quoted idle project — which a full tick WOULD
    poll for status — is left untouched, so waking on every creation cannot
    burn reconcile quota."""
    pending = AitoProject(
        description="Nouveau",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    idle = AitoProject(
        description="Ancien",
        board_column="devis",
        position=1,
        client_id="C2",
        client_name="Autre",
        quote_id="E9",
        quote_sync_state="idle",
    )
    db_session.add_all([pending, idle])
    await db_session.flush()
    db_session.add(AitoTask(project_id=pending.id, position=0, title="Helice", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): _estimate_body(),
                # Present so that if the drain DOES wrongly reconcile the idle
                # project, the call is recorded in `seen` rather than 404ing
                # into an unrelated failure path.
                ("GET", "/estimates/E9"): _estimate_body("E9"),
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session, pending_only=True) == 1
    await db_session.refresh(pending)
    assert pending.quote_id == "E1"
    assert pending.quote_sync_state == "idle"
    assert not any(path.endswith("/estimates/E9") for _, path, _ in seen)


@pytest.mark.asyncio
async def test_wake_drains_a_pending_project_without_waiting_for_the_interval(db_session, test_engine, monkeypatch):
    """End to end through run_sync_loop: request_immediate_sync() must get a
    fresh project its quote within moments, not at the next 300s tick."""
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from backend.app.services import aito_quote_sync

    # The worker's sessions are tracked so the teardown below can wait for
    # them to CLOSE before cancelling the loop. The test's success poll sees
    # `quote_id` the moment the drain commits — while the tick's tail (the
    # `async with async_session()` exit, reset-on-return) is still running.
    # Cancelling there interrupts that close mid-await, SQLAlchemy terminates
    # the pooled aiosqlite connection — and on the in-memory StaticPool engine
    # that is THE connection, so db_session's own teardown then rolls back on
    # a dead connection ("no active connection"), failing the test at
    # teardown deterministically whenever this test runs first in a worker.
    # Set the moment a worker session is OPENED (in ``__init__``, i.e. the
    # instant ``async_session()`` is called), so the startup full pass below
    # can be waited IN rather than merely waited OUT: waiting only for
    # `live_sessions` to go empty right after `create_task` could pass
    # trivially before the loop task has even been scheduled once.
    startup_session_opened = asyncio.Event()
    live_sessions: set[AsyncSession] = set()

    class TrackedSession(AsyncSession):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            live_sessions.add(self)
            startup_session_opened.set()

        async def close(self) -> None:
            try:
                await super().close()
            finally:
                live_sessions.discard(self)

    maker = async_sessionmaker(test_engine, class_=TrackedSession, expire_on_commit=False)
    monkeypatch.setattr(aito_quote_sync, "async_session", maker)

    # Deterministic completion signal, not a wall-clock poll: run_sync_once
    # commits the drained project's row (and every side effect of it) before
    # it returns, so wrapping it and setting an Event right after the ORIGINAL
    # awaits it out is exactly "the drain this wake asked for has landed" --
    # no race against how promptly the event loop gets scheduled under load.
    # Gated on `pending_only` so it fires only for the WAKE drain below, never
    # for run_sync_loop's own startup full pass (which runs first, before the
    # project even exists, and would otherwise set the event too early).
    original_run_sync_once = aito_quote_sync.run_sync_once
    drain_completed = asyncio.Event()

    async def _tracking_run_sync_once(db, pending_only=False, fast_retry=False, attention_only=False):
        result = await original_run_sync_once(db, pending_only=pending_only)
        if pending_only:
            drain_completed.set()
        return result

    monkeypatch.setattr(aito_quote_sync, "run_sync_once", _tracking_run_sync_once)

    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): _estimate_body(),
            }
        )
    )
    zoho_service.invalidate_token()

    loop_task = asyncio.create_task(aito_quote_sync.run_sync_loop())
    try:
        # Two-phase, condition-based wait for the startup full pass -- not a
        # fixed sleep. db_session and every worker session share ONE physical
        # aiosqlite connection (StaticPool, see the class comment above), so
        # the project below must not be added/committed until that pass's own
        # session has fully CLOSED: if it is still mid-transaction (its SELECTs
        # autobegin one) when db_session's insert lands and commits on that
        # same connection, the startup session's later rollback-on-close can
        # silently discard the just-committed insert.
        #
        # Phase 1: wait for the startup pass's session to have OPENED at all
        # (`startup_session_opened`, set in `TrackedSession.__init__`) --
        # without this, phase 2 ("wait for `live_sessions` to be empty") could
        # pass trivially before the loop task has even been scheduled once.
        await asyncio.wait_for(startup_session_opened.wait(), timeout=5)
        # Phase 2: now that the startup session is known to exist, wait for it
        # (and anything else transiently open) to CLOSE before writing.
        for _ in range(100):
            if not live_sessions:
                break
            await asyncio.sleep(0.01)
        assert not live_sessions
        project = AitoProject(
            description="Nouveau",
            board_column="devis",
            position=0,
            client_id="C1",
            client_name="Client",
            quote_sync_state="pending",
        )
        db_session.add(project)
        await db_session.flush()
        db_session.add(AitoTask(project_id=project.id, position=0, title="Helice", scan_cost=5000))
        await db_session.commit()

        aito_quote_sync.request_immediate_sync()

        # 30s, not the 300s tick: this is a generous ceiling for the drain to
        # land, not a budget the drain is expected to use — asserting via
        # timeout (loud failure) rather than a fixed sleep count means CPU
        # contention under a parallel test run can never turn a genuine
        # drain into a false failure the way a wall-clock poll could.
        await asyncio.wait_for(drain_completed.wait(), timeout=30)
        # Condition-based, not a sleep: wait for every worker session to
        # fully close before doing anything else. This gates two things --
        # the refresh below (so it can never land on the shared pooled
        # connection while the worker's own close/reset is still in
        # flight) and the cancellation in `finally` (so it lands in the
        # loop's idle wait_for and can never terminate that connection).
        for _ in range(100):
            if not live_sessions:
                break
            await asyncio.sleep(0.01)
        assert not live_sessions
        await db_session.refresh(project)
        assert project.quote_id == "E1"
        assert project.quote_sync_state == "idle"
    finally:
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_run_sync_loop_survives_a_failing_periodic_tick(monkeypatch, caplog):
    """T-021: run_sync_loop's own docstring promises that one bad tick must
    not kill the loop, or a single transient failure would silently end
    syncing until the next restart. Drive the periodic-tick ``except`` block
    directly -- the first tick's sync-enabled read raises (T-124 gave the
    attention pass its own guard, so a ``run_sync_once`` error no longer
    reaches this block), and the loop must log it, then keep calling
    ``run_sync_once`` on the following tick rather than dying.

    Driven against the loop's own collaborators (as
    ``test_an_edit_drains_on_the_debounce_not_the_interval`` below does),
    not a real database: this is a scheduling/resilience property, not a
    persistence one, and a fake session avoids risking the shared in-memory
    engine at teardown for a test that spins the loop through two ticks.
    """
    import asyncio
    import contextlib

    from backend.app.services import aito_quote_sync

    @contextlib.asynccontextmanager
    async def fake_session():
        yield None

    tick_calls: list[None] = []
    second_tick_done = asyncio.Event()
    third_tick_started = asyncio.Event()
    hang = asyncio.Event()

    enabled_reads = 0

    async def flaky_sync_enabled(db):
        nonlocal enabled_reads
        enabled_reads += 1
        if enabled_reads == 1:
            raise RuntimeError("boom")
        return True

    async def flaky_run_sync_once(db, pending_only=False, fast_retry=False, attention_only=False):
        tick_calls.append(None)
        n = len(tick_calls)
        if n == 1:
            second_tick_done.set()
            return 0
        # A later tick that hangs: lets the test cancel the loop while it is
        # genuinely in flight inside this same try block, proving real
        # cancellation still propagates through the guard that just
        # swallowed the RuntimeError above (and through the attention
        # pass's own guard) rather than being swallowed too.
        third_tick_started.set()
        await hang.wait()
        return 0

    monkeypatch.setattr(aito_quote_sync, "async_session", fake_session)
    monkeypatch.setattr(aito_quote_sync, "run_sync_once", flaky_run_sync_once)
    monkeypatch.setattr(aito_quote_sync, "sync_enabled", flaky_sync_enabled)
    monkeypatch.setattr(aito_quote_sync.zoho_service, "is_configured", _always(True))
    # Tiny interval: only the loop's own retry cadence, never the mechanism
    # the test blocks on -- the assertion below waits on an Event, not a
    # sleep, so scheduler jitter can never turn this into a flake.
    monkeypatch.setattr(aito_quote_sync, "sync_interval_seconds", _always(0.01))
    monkeypatch.setattr(aito_quote_sync, "sweep_invoices", _always(0))

    loop_task = asyncio.create_task(aito_quote_sync.run_sync_loop())
    try:
        with caplog.at_level("ERROR"):
            await asyncio.wait_for(second_tick_done.wait(), timeout=10)
        assert "Aito quote sync tick failed" in caplog.text
        assert enabled_reads >= 2  # the failed tick, then the one that drained
        assert len(tick_calls) >= 1
        assert not loop_task.done()

        await asyncio.wait_for(third_tick_started.wait(), timeout=10)
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task
        assert loop_task.cancelled()
    finally:
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task


@pytest.mark.asyncio
async def test_run_sync_loop_survives_a_failing_wake_drain(monkeypatch, caplog):
    """T-021: the wake-drain's own ``except`` block around
    ``run_sync_once(pending_only=True)`` must not kill the loop either -- the
    first drain triggered by ``request_immediate_sync()`` raises, and a
    second wake afterwards must still drain successfully.
    """
    import asyncio
    import contextlib

    from backend.app.services import aito_quote_sync

    @contextlib.asynccontextmanager
    async def fake_session():
        yield None

    drain_calls: list[None] = []
    first_drain_attempted = asyncio.Event()
    second_drain_done = asyncio.Event()
    third_drain_started = asyncio.Event()
    hang = asyncio.Event()

    async def flaky_run_sync_once(db, pending_only=False, fast_retry=False, attention_only=False):
        if not pending_only:
            # The loop's own startup full pass -- not what this test is about.
            return 0
        drain_calls.append(None)
        n = len(drain_calls)
        if n == 1:
            first_drain_attempted.set()
            raise RuntimeError("boom-wake")
        if n == 2:
            second_drain_done.set()
            return 0
        # A third drain that hangs: lets the test cancel the loop while it
        # is genuinely in flight inside this same try block, proving real
        # cancellation still propagates through the guard that just
        # swallowed the RuntimeError above rather than being swallowed too.
        third_drain_started.set()
        await hang.wait()
        return 0

    monkeypatch.setattr(aito_quote_sync, "async_session", fake_session)
    monkeypatch.setattr(aito_quote_sync, "run_sync_once", flaky_run_sync_once)
    monkeypatch.setattr(aito_quote_sync, "sync_enabled", _always(True))
    monkeypatch.setattr(aito_quote_sync.zoho_service, "is_configured", _always(True))
    # Long interval: the periodic tick must not fire again mid-test and be
    # mistaken for a second wake drain.
    monkeypatch.setattr(aito_quote_sync, "sync_interval_seconds", _always(300))
    monkeypatch.setattr(aito_quote_sync, "sweep_invoices", _always(0))

    loop_task = asyncio.create_task(aito_quote_sync.run_sync_loop())
    try:
        # Let the startup full pass run before the first wake.
        await asyncio.sleep(0.05)

        with caplog.at_level("ERROR"):
            aito_quote_sync.request_immediate_sync()
            await asyncio.wait_for(first_drain_attempted.wait(), timeout=10)
        assert "Aito quote sync wake drain failed" in caplog.text
        assert not loop_task.done()

        aito_quote_sync.request_immediate_sync()
        await asyncio.wait_for(second_drain_done.wait(), timeout=10)
        assert len(drain_calls) == 2
        assert not loop_task.done()

        aito_quote_sync.request_immediate_sync()
        await asyncio.wait_for(third_drain_started.wait(), timeout=10)
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task
        assert loop_task.cancelled()
    finally:
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task


@pytest.mark.asyncio
async def test_periodic_tick_rolls_back_a_failed_purge_before_reconciling_payment_links(monkeypatch, caplog):
    """T-016: ``purge_tracking_views`` ends in its own ``db.commit()``
    (aito_tracking.py) -- a failed commit (e.g. SQLite "database is locked")
    leaves the shared per-tick session poisoned, and the very next block in
    the same tick is ``reconcile_payment_links`` on that same ``db``. Without
    a rollback in the purge's ``except``, that poisoned session would raise
    its own unrelated ``InvalidRequestError`` there instead of ever running
    the reconcile -- and would mask the lock that actually caused the purge
    to fail. Prove the fix: when purge raises, the tick still rolls the
    session back AND still calls ``reconcile_payment_links`` on it.

    Driven against the loop's own collaborators, like the two failing-tick
    tests above it, rather than a real database -- this is about which
    collaborators get called on which session, not persistence.
    """
    import asyncio
    import contextlib as _contextlib

    from backend.app.services import aito_contact_poll, aito_invoice_poll, aito_payment_links, aito_quote_sync

    class FakeDB:
        def __init__(self):
            self.rollback_calls = 0

        async def rollback(self):
            self.rollback_calls += 1

    fake_db = FakeDB()

    @_contextlib.asynccontextmanager
    async def fake_session():
        yield fake_db

    reconcile_called_with: list[object] = []
    reconcile_done = asyncio.Event()

    async def fake_purge_tracking_views(db):
        raise RuntimeError("database is locked")

    async def fake_reconcile_payment_links(db, **_kwargs):
        reconcile_called_with.append(db)
        reconcile_done.set()

    monkeypatch.setattr(aito_quote_sync, "async_session", fake_session)
    monkeypatch.setattr(aito_quote_sync, "run_sync_once", _always(0))
    monkeypatch.setattr(aito_quote_sync, "sync_enabled", _always(True))
    monkeypatch.setattr(aito_quote_sync.zoho_service, "is_configured", _always(True))
    # Long interval: only one periodic tick should fire during this test.
    monkeypatch.setattr(aito_quote_sync, "sync_interval_seconds", _always(300))
    monkeypatch.setattr(aito_quote_sync, "sweep_invoices", _always(0))
    monkeypatch.setattr(aito_invoice_poll, "poll_invoices", _always(0))
    monkeypatch.setattr(aito_contact_poll, "poll_contacts", _always(0))
    monkeypatch.setattr(aito_quote_sync, "_throttled_until", None)
    monkeypatch.setattr(aito_quote_sync, "purge_tracking_views", fake_purge_tracking_views)
    monkeypatch.setattr(aito_payment_links, "reconcile_payment_links", fake_reconcile_payment_links)

    loop_task = asyncio.create_task(aito_quote_sync.run_sync_loop())
    try:
        with caplog.at_level("WARNING"):
            await asyncio.wait_for(reconcile_done.wait(), timeout=10)
        assert "Tracking-view purge failed" in caplog.text
        # The reconcile ran on the SAME (now-rolled-back) session, not a
        # fresh one -- proving the rollback happened in place rather than by
        # abandoning the poisoned session.
        assert reconcile_called_with == [fake_db]
        assert fake_db.rollback_calls == 1
    finally:
        loop_task.cancel()
        with _contextlib.suppress(asyncio.CancelledError):
            await loop_task


@pytest.mark.asyncio
async def test_a_failing_inbox_sweep_rolls_back_before_reconciling_payment_links(monkeypatch, caplog):
    """The inbox step rolls back its own SQLAlchemy failures; anything else
    escaping it is caught by the loop, which rolls the shared session back
    like the purge above does, so the payment-link pass still runs on it."""
    import asyncio
    import contextlib as _contextlib

    from backend.app.services import aito_contact_poll, aito_invoice_poll, aito_payment_links, aito_quote_sync

    class FakeDB:
        def __init__(self):
            self.rollback_calls = 0

        async def rollback(self):
            self.rollback_calls += 1

    fake_db = FakeDB()

    @_contextlib.asynccontextmanager
    async def fake_session():
        yield fake_db

    reconcile_called_with: list[object] = []
    reconcile_done = asyncio.Event()

    async def failing_sweep_inbox(db, *, force=False):
        raise RuntimeError("inbox step blew up")

    async def fake_reconcile_payment_links(db, **_kwargs):
        reconcile_called_with.append(db)
        reconcile_done.set()

    monkeypatch.setattr(aito_quote_sync, "async_session", fake_session)
    monkeypatch.setattr(aito_quote_sync, "run_sync_once", _always(0))
    monkeypatch.setattr(aito_quote_sync, "sync_enabled", _always(True))
    monkeypatch.setattr(aito_quote_sync.zoho_service, "is_configured", _always(True))
    monkeypatch.setattr(aito_quote_sync, "sync_interval_seconds", _always(300))
    monkeypatch.setattr(aito_quote_sync, "sweep_invoices", _always(0))
    monkeypatch.setattr(aito_invoice_poll, "poll_invoices", _always(0))
    monkeypatch.setattr(aito_contact_poll, "poll_contacts", _always(0))
    monkeypatch.setattr(aito_quote_sync, "_throttled_until", None)
    monkeypatch.setattr(aito_quote_sync, "purge_tracking_views", _always(None))
    monkeypatch.setattr(aito_quote_sync, "sweep_inbox", failing_sweep_inbox)
    monkeypatch.setattr(aito_payment_links, "reconcile_payment_links", fake_reconcile_payment_links)

    loop_task = asyncio.create_task(aito_quote_sync.run_sync_loop())
    try:
        with caplog.at_level("ERROR"):
            await asyncio.wait_for(reconcile_done.wait(), timeout=10)
        assert "Inbox sweep failed" in caplog.text
        assert "Aito quote sync tick failed" not in caplog.text
        assert reconcile_called_with == [fake_db]
        assert fake_db.rollback_calls == 1
    finally:
        loop_task.cancel()
        with _contextlib.suppress(asyncio.CancelledError):
            await loop_task


@pytest.mark.asyncio
async def test_a_periodic_tick_polls_contacts_and_survives_that_poll_failing(monkeypatch, caplog):
    """The contact poll (services/aito_contact_poll.py) runs on the periodic
    tick beside the invoice poll, on the tick's own session, and a failure in
    it is contained: logged, the session rolled back, and the non-Books passes
    after it (purge, payment links) still run on that same tick."""
    import asyncio
    import contextlib as _contextlib

    from backend.app.services import aito_contact_poll, aito_invoice_poll, aito_payment_links, aito_quote_sync

    class FakeDB:
        def __init__(self):
            self.rollback_calls = 0

        async def rollback(self):
            self.rollback_calls += 1

    fake_db = FakeDB()

    @_contextlib.asynccontextmanager
    async def fake_session():
        yield fake_db

    polled_with: list[object] = []
    reconcile_done = asyncio.Event()

    async def failing_poll_contacts(db):
        polled_with.append(db)
        raise RuntimeError("Books hiccup")

    async def fake_reconcile_payment_links(db, **_kwargs):
        reconcile_done.set()

    monkeypatch.setattr(aito_quote_sync, "async_session", fake_session)
    monkeypatch.setattr(aito_quote_sync, "run_sync_once", _always(0))
    monkeypatch.setattr(aito_quote_sync, "sync_enabled", _always(True))
    monkeypatch.setattr(aito_quote_sync.zoho_service, "is_configured", _always(True))
    monkeypatch.setattr(aito_quote_sync, "sync_interval_seconds", _always(300))
    monkeypatch.setattr(aito_quote_sync, "sweep_invoices", _always(0))
    monkeypatch.setattr(aito_invoice_poll, "poll_invoices", _always(0))
    monkeypatch.setattr(aito_contact_poll, "poll_contacts", failing_poll_contacts)
    monkeypatch.setattr(aito_quote_sync, "_throttled_until", None)
    monkeypatch.setattr(aito_quote_sync, "purge_tracking_views", _always(None))
    monkeypatch.setattr(aito_payment_links, "reconcile_payment_links", fake_reconcile_payment_links)

    loop_task = asyncio.create_task(aito_quote_sync.run_sync_loop())
    try:
        with caplog.at_level("ERROR"):
            await asyncio.wait_for(reconcile_done.wait(), timeout=10)
        assert polled_with == [fake_db]
        assert "Aito contact poll failed" in caplog.text
        assert "Aito quote sync tick failed" not in caplog.text
        assert fake_db.rollback_calls == 1
    finally:
        loop_task.cancel()
        with _contextlib.suppress(asyncio.CancelledError):
            await loop_task


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["sweep_invoices", "poll_invoices"])
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ZohoUpstreamError("HTTP 503"), id="5xx"),
        pytest.param(ZohoUnreachable("connect error"), id="unreachable"),
    ],
)
async def test_a_books_failure_in_the_invoice_passes_still_runs_the_heimdall_passes(
    monkeypatch, caplog, failing, error
):
    """T-052: a non-429 Books failure (5xx, unreachable) from the invoice sweep
    or the invoice poll is contained in that block -- logged and rolled back --
    rather than reaching the tick's outer handler. So the rest of the tick
    still runs on the same session: the contact poll, the purge, and above
    all the two Heimdall passes, which must keep detecting paid payment links
    and terminal payments while Books is down. A 5xx is not a 429: it arms no
    throttle window."""
    import asyncio
    import contextlib as _contextlib

    from backend.app.services import (
        aito_contact_poll,
        aito_invoice_poll,
        aito_payment_links,
        aito_quote_sync,
        aito_terminal_payments,
    )

    class FakeDB:
        def __init__(self):
            self.rollback_calls = 0

        async def rollback(self):
            self.rollback_calls += 1

    fake_db = FakeDB()

    @_contextlib.asynccontextmanager
    async def fake_session():
        yield fake_db

    calls: list[tuple[str, object]] = []
    terminal_done = asyncio.Event()

    async def boom(db, **_kwargs):
        calls.append((failing, db))
        raise error

    def recorder(name, done=None):
        async def _call(db, *args, **kwargs):
            calls.append((name, db))
            if done is not None:
                done.set()

        return _call

    monkeypatch.setattr(aito_quote_sync, "async_session", fake_session)
    monkeypatch.setattr(aito_quote_sync, "run_sync_once", _always(0))
    monkeypatch.setattr(aito_quote_sync, "sync_enabled", _always(True))
    monkeypatch.setattr(aito_quote_sync.zoho_service, "is_configured", _always(True))
    # Long interval: only one periodic tick should fire during this test.
    monkeypatch.setattr(aito_quote_sync, "sync_interval_seconds", _always(300))
    monkeypatch.setattr(aito_quote_sync, "_throttled_until", None)
    monkeypatch.setattr(
        aito_quote_sync, "sweep_invoices", boom if failing == "sweep_invoices" else recorder("sweep_invoices")
    )
    monkeypatch.setattr(
        aito_invoice_poll, "poll_invoices", boom if failing == "poll_invoices" else recorder("poll_invoices")
    )
    monkeypatch.setattr(aito_contact_poll, "poll_contacts", recorder("poll_contacts"))
    monkeypatch.setattr(aito_quote_sync, "purge_tracking_views", recorder("purge_tracking_views"))
    monkeypatch.setattr(aito_payment_links, "reconcile_payment_links", recorder("reconcile_payment_links"))
    monkeypatch.setattr(
        aito_terminal_payments, "poll_open_terminal_payments", recorder("poll_open_terminal_payments", terminal_done)
    )

    loop_task = asyncio.create_task(aito_quote_sync.run_sync_loop())
    try:
        with caplog.at_level("ERROR"):
            await asyncio.wait_for(terminal_done.wait(), timeout=10)
        names = [name for name, _ in calls]
        # The failing call stops its own block (a sweep failure skips the poll
        # after it, exactly as before) and nothing else.
        expected_invoice_calls = (
            ["sweep_invoices"] if failing == "sweep_invoices" else ["sweep_invoices", "poll_invoices"]
        )
        assert names == [
            *expected_invoice_calls,
            "poll_contacts",
            "purge_tracking_views",
            "reconcile_payment_links",
            "poll_open_terminal_payments",
        ]
        assert all(db is fake_db for _, db in calls)
        assert "Aito invoice sweep/poll failed" in caplog.text
        assert "Aito quote sync tick failed" not in caplog.text
        assert fake_db.rollback_calls == 1
        assert aito_quote_sync._throttled_until is None
    finally:
        loop_task.cancel()
        with _contextlib.suppress(asyncio.CancelledError):
            await loop_task


@pytest.mark.asyncio
async def test_sync_interval_falls_back_to_three_hundred_seconds(db_session):
    from backend.app.services.aito_quote_sync import sync_interval_seconds

    assert await sync_interval_seconds(db_session) == 300


@pytest.mark.asyncio
async def test_sync_is_skipped_when_disabled_in_settings(db_session):
    from backend.app.services.aito_quote_sync import sync_enabled

    assert await sync_enabled(db_session) is True
    await set_setting(db_session, "aito_quote_sync_enabled", "false")
    assert await sync_enabled(db_session) is False


# --- Final pre-merge review fixes -------------------------------------------


@pytest.mark.asyncio
async def test_tax_exclusive_estimate_is_locked_and_never_written(db_session):
    """C1: board costs are stored TTC and this module never converts. Pushing
    our line items onto a tax-EXCLUSIVE estimate would have Books add tax on
    top of a figure that already includes it, silently inflating the total by
    the tax rate on every push. Must be locked exactly like an invoiced quote,
    and nothing may be PUT."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": False,
                        "line_items": [],
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert project.quote_sync_error
    assert not any(entry[0] == "PUT" for entry in seen)


@pytest.mark.asyncio
async def test_tax_exclusive_relock_does_not_duplicate_sync_locked_event(db_session):
    """T-002: the tax-exclusive branch of _update_quote (aito_quote_sync.py)
    must debounce its own 'sync.locked' event exactly like the sibling lock
    sites (the invoiced branch above, _create_quote, and the swept branch's
    own `_lock_project` call), all four of which share the same
    `_lock_project` helper, which captures `was_already_locked` before
    mutating quote_sync_state and skips record() when it was already True.
    Calling _update_quote directly, and re-entering it a second time with
    quote_sync_state already 'locked', exercises that shared guard in
    isolation: in production, sync_project only ever reaches _update_quote
    from the 'pending' branch (its swept branch returns before it, see
    sync_project), so no real call path re-enters _update_quote already
    locked -- this test constructs that state directly rather than depending
    on how the project got into 'locked'.

    First call: project is not yet locked, so exactly one sync.locked event
    must land. Second call, entered with quote_sync_state already 'locked'
    from the first: it must record no additional event."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": False,
                        "line_items": [],
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    async def _locked_events():
        return (
            (
                await db_session.execute(
                    select(AitoEvent).where(AitoEvent.project_id == project.id, AitoEvent.kind == "sync.locked")
                )
            )
            .scalars()
            .all()
        )

    assert project.quote_sync_state != "locked"
    await _update_quote(db_session, project)
    await db_session.commit()
    assert project.quote_sync_state == "locked"

    events = await _locked_events()
    assert len(events) == 1, "first lock must record exactly one sync.locked event"

    # Re-entering with quote_sync_state already 'locked' -- a state no real
    # call path re-enters through, since sync_project only ever calls
    # _update_quote from 'pending'; constructed directly here to exercise
    # _lock_project's own debounce guard in isolation -- must not write a
    # second sync.locked row.
    await _update_quote(db_session, project)
    await db_session.commit()
    assert project.quote_sync_state == "locked"

    events = await _locked_events()
    assert len(events) == 1, "re-locking an already-locked project must not duplicate the sync.locked event"


@pytest.mark.asyncio
async def test_update_response_omitting_is_inclusive_tax_is_locked_not_pushed(db_session):
    """Important 4: the fail-OPEN bug this replaces checked
    `estimate.get("is_inclusive_tax") is False`, which lets a response that
    OMITS the field entirely (None, not False) fall through to the PUT —
    exactly what the existing test_update_preserves_foreign_lines... mock
    used to do by accident. A guard protecting real customer money must fail
    CLOSED: an absent field is treated the same as an explicit False."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        # is_inclusive_tax deliberately absent.
                        "line_items": [],
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert project.quote_sync_error
    assert not any(entry[0] == "PUT" for entry in seen)


@pytest.mark.asyncio
async def test_create_response_omitting_is_inclusive_tax_is_locked(db_session):
    """Important 4, create path: the original code never checked the create
    response at all, so in a tax-exclusive org (or on any response that omits
    the field) `_create_quote` could produce a brand-new customer estimate
    inflated by the tax rate with no lock and no error. The estimate already
    exists in Books by the time the response is back, so its identity
    (quote_id/url) is still captured — only further writes are blocked."""
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E-EXCL",
                        "estimate_number": "DEV26-9003",
                        "status": "draft",
                        "total": 5500,
                        # is_inclusive_tax deliberately absent.
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert project.quote_sync_error
    assert project.quote_id == "E-EXCL"
    assert project.quote_url.startswith("https://books.")


@pytest.mark.asyncio
async def test_create_writes_back_rounded_impression_immediately(db_session):
    """I3: the write-back must happen on the CREATE path too, not just
    update — otherwise a brand new project shows a stale, unrounded figure on
    its card until some unrelated later edit converges the two sides."""
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(
        AitoTask(project_id=project.id, position=0, title="Helice", impression_cost=2401, impression_quantity=2)
    )
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "draft",
                        "total": 2400,
                        "is_inclusive_tax": True,
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    task_row = (await db_session.execute(select(AitoTask).where(AitoTask.project_id == project.id))).scalar_one()
    # 2401 over 2 units cannot be expressed at price_precision 0, same as the
    # update-path test above — this one exercises the create path instead.
    assert task_row.impression_cost == 2400
    # With is_inclusive_tax present, the create must land 'idle', not fall
    # through to the tax-exclusive lock guard — proving the create-success
    # path is still exercised end to end, not just the write-back that
    # happens before the guard runs.
    assert project.quote_sync_state == "idle"


@pytest.mark.asyncio
async def test_create_adopts_an_existing_estimate_with_the_same_reference_instead_of_duplicating(db_session):
    """I4: simulates the aftermath of a POST that succeeded but whose commit
    then failed — the project is still `pending` and quote_id-less, but Books
    already holds an estimate under this exact AITO-{id} reference. The next
    pass must adopt that orphan's IDENTITY, not POST a second one.

    Important 3: adopting the list summary must NOT by itself declare the
    project in sync — it has no line_items, and the project may have been
    edited since the orphaned POST. So the same pass continues into the
    normal update path: full re-read, line push, and only then 'idle'. See
    ``test_adopted_orphan_is_brought_into_sync_in_the_same_pass`` for the
    full scenario this protects."""
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {
                    "estimates": [
                        {
                            "estimate_id": "E-ORPHAN",
                            "estimate_number": "DEV26-9002",
                            "reference_number": f"AITO-{project.id}",
                            "customer_id": "C1",
                            "date": org_today(),
                            "status": "draft",
                            "total": 5000,
                            "last_modified_time": "2026-07-29T09:00:00-1000",
                        }
                    ]
                },
                ("GET", "/estimates/E-ORPHAN"): {
                    "estimate": {
                        "estimate_id": "E-ORPHAN",
                        "estimate_number": "DEV26-9002",
                        "status": "draft",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "expiry_date": "2026-08-13",
                        "line_items": [{"line_item_id": "L1", "sku": "P3DSCAN", "item_order": 1}],
                    }
                },
                ("PUT", "/estimates/E-ORPHAN"): {
                    "estimate": {
                        "estimate_id": "E-ORPHAN",
                        "estimate_number": "DEV26-9002",
                        "status": "draft",
                        "total": 5000,
                        "last_modified_time": "2026-09-30T09:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_id == "E-ORPHAN"
    assert project.quote_number == "DEV26-9002"
    assert project.quote_url.startswith("https://books.")
    # NOT 'idle': see the Important-3 note in the docstring above.
    assert project.quote_sync_state == "idle"
    assert not any(entry[0] == "POST" for entry in seen)
    assert any(entry[0] == "PUT" and entry[1].endswith("/estimates/E-ORPHAN") for entry in seen)


@pytest.mark.asyncio
async def test_adopted_orphan_is_brought_into_sync_in_the_same_pass(db_session):
    """Important 3: the exact scenario the fix targets. POST succeeds with a
    scan-only line, the commit that would have recorded its estimate_id
    fails, and — before the next pass — the user enables Impression3D on the
    same task. The pass that finds the orphan adopts its identity (proven by
    the previous test) and, in that SAME pass, takes the normal update path:
    re-reads the FULL estimate and pushes BOTH services — not just the one
    Books already had. Before the fix, the adopt branch declared the card
    'idle' on the first pass and no push ever ran, leaving Books diverged
    from the board forever; after the first fix it waited for the next tick,
    up to a poll interval, with the print button disabled meanwhile."""
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    task = AitoTask(project_id=project.id, position=0, title="Helice", scan_cost=5000)
    db_session.add(task)
    await db_session.commit()
    # The edit that landed between the orphaned POST and this pass.
    task.impression_cost = 1000
    task.impression_quantity = 1
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {
                    "estimates": [
                        {
                            "estimate_id": "E-ORPHAN",
                            "reference_number": f"AITO-{project.id}",
                            "customer_id": "C1",
                            "date": org_today(),
                            "status": "draft",
                            "total": 5000,
                        }
                    ]
                },
                ("GET", "/estimates/E-ORPHAN"): {
                    "estimate": {
                        "estimate_id": "E-ORPHAN",
                        "estimate_number": "DEV26-9011",
                        "status": "draft",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "expiry_date": "2026-08-13",
                        "line_items": [{"line_item_id": "L1", "sku": "P3DSCAN", "item_order": 1}],
                    }
                },
                ("PUT", "/estimates/E-ORPHAN"): {
                    "estimate": {
                        "estimate_id": "E-ORPHAN",
                        "estimate_number": "DEV26-9011",
                        "status": "draft",
                        "total": 6000,
                        "last_modified_time": "2026-09-30T09:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_id == "E-ORPHAN"
    assert project.quote_sync_state == "idle"
    assert project.quote_total == 6000
    assert not any(entry[0] == "POST" for entry in seen)
    # Exactly one line push, built from the task as it is NOW (both
    # services), not from the summary Books returned for the orphan.
    puts = [entry for entry in seen if entry[0] == "PUT" and entry[1].endswith("/estimates/E-ORPHAN")]
    assert len(puts) == 1
    assert puts[0][2]["line_items"]


@pytest.mark.asyncio
async def test_create_lookup_failure_retries_rather_than_blindly_creating(db_session):
    """I4: when the reference-number lookup itself fails, creation must NOT
    fall back to POSTing anyway — that risks the exact duplicate this fix
    exists to prevent. It is treated as an ordinary upstream failure and
    retried next tick, the same as any other Zoho outage."""
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        seen.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path.endswith("/estimates"):
            return httpx.Response(503, json={"message": "down"})
        return httpx.Response(500, json={"message": "should not be reached"})

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert project.quote_id is None
    assert project.quote_sync_failures == 1
    assert not any(method == "POST" for method, _ in seen)


@pytest.mark.asyncio
async def test_create_does_not_adopt_when_the_reference_number_is_ambiguous(db_session):
    """Critical 2: Books does not enforce reference_number uniqueness. If two
    estimates both carry AITO-{id}, the unverified original code took
    estimates[0] and adopted whichever one happened to sort first — this
    project's tasks would then overwrite a real, unrelated customer estimate
    on the very next push. The fix refuses to guess: no adoption, no POST
    (which would risk a THIRD estimate under the same reference), a terminal
    'error' state naming the ambiguity."""
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {
                    "estimates": [
                        {
                            "estimate_id": "E-MINE",
                            "reference_number": f"AITO-{project.id}",
                            "customer_id": "C1",
                        },
                        {
                            "estimate_id": "E-SOMEONE-ELSES",
                            "reference_number": f"AITO-{project.id}",
                            "customer_id": "C1",
                        },
                    ]
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_id is None
    assert project.quote_sync_error
    assert not any(entry[0] == "POST" for entry in seen)


@pytest.mark.asyncio
async def test_create_does_not_adopt_an_estimate_belonging_to_a_different_customer(db_session):
    """Critical 2, the actual money-risk scenario: a single exact-reference
    match exists, but its customer_id does not match this project's
    client_id — Books' reference_number filter matched (or the query was
    ignored and it fell through to a coincidental collision), and the
    unverified original code would have adopted a LIVE, unrelated customer's
    estimate. This project's line items would then overwrite it on the very
    next push. Must be refused, not adopted, terminal 'error' recorded."""
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {
                    "estimates": [
                        {
                            "estimate_id": "E-STRANGER",
                            "reference_number": f"AITO-{project.id}",
                            "customer_id": "SOMEONE_ELSE",
                        }
                    ]
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_id is None
    assert project.quote_sync_error
    assert not any(entry[0] == "POST" for entry in seen)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "found",
    [{"status": "sent", "date": org_today()}, {"status": "draft", "date": "2020-01-01"}],
    ids=["not-a-draft", "older-than-the-card"],
)
async def test_create_does_not_adopt_a_foreign_estimate_under_its_reference(db_session, found):
    """Card ids are per database: another database's card (a dev DB, a
    restored backup) can own AITO-{id} for the same customer. Only a draft
    dated on or after the card's creation is this card's orphan."""
    project = AitoProject(
        description="Helice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    estimate = {"estimate_id": "E-FOREIGN", "reference_number": f"AITO-{project.id}", "customer_id": "C1", **found}
    zoho_service.transport = httpx.MockTransport(zoho_handler({("GET", "/estimates"): {"estimates": [estimate]}}, seen))
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_id is None
    assert not any(entry[0] in ("POST", "PUT") for entry in seen)


@pytest.mark.asyncio
async def test_create_with_no_priced_service_becomes_a_terminal_error(db_session):
    """Minor 5: mirrors the update-path test of the same name, on the create
    path. A project whose only task has every service disabled must not spin
    forever re-attempting creation every tick — it lands in a terminal state.

    Since T-008, this project (now 'error' with no quote_id) IS reselected by
    a later sweep — see run_sync_once's second SELECT clause — so a second
    tick no longer counts as zero attempted. It still makes no Zoho call at
    all: the no-priced-service guard fires before any lookup or POST, on
    every tick, exactly as it did on the first."""
    project = AitoProject(
        description="Vide",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Rien"))  # no cost fields set at all
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(zoho_handler({}, seen))
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error
    assert seen == []  # no Zoho call at all: caught before any lookup or POST

    seen.clear()
    # T-008: reselected (attempted == 1, not 0 as before) because this
    # project is now 'error' with no quote_id — but still zero Zoho calls,
    # the guard above catches it again before any network call.
    assert await run_sync_once(db_session) == 1
    assert seen == []


@pytest.mark.asyncio
async def test_trashing_before_first_tick_then_restoring_and_editing_is_re_enqueued(db_session):
    """Critical 1: the exact reported sequence — create, trash before the
    first sync tick ever runs, tick, restore, edit — must end with the
    project re-enqueued ('pending'), not permanently frozen like a legacy
    card. Runs the REAL route handlers and a REAL sync tick (unlike the
    hand-set-state version in test_aito_quote_protection.py), so this is the
    end-to-end regression guard for Critical 1's first bug."""
    from fastapi import BackgroundTasks

    from backend.app.api.routes.aito import create_project, delete_project, restore_project, update_project
    from backend.app.schemas.aito import AitoProjectCreate, AitoProjectUpdate, AitoTaskCreate

    payload = AitoProjectCreate(
        description="Helice",
        client_id="C1",
        client_name="Client",
        client_phone="+689 87 00 00 13",
        tasks=[AitoTaskCreate(title="Helice", scan_cost=5000)],
    )
    created = await create_project(payload=payload, request=direct_request(), db=db_session, current_user=None)
    assert created.quote_sync_state == "pending"

    await delete_project(project_id=created.id, db=db_session, current_user=None)
    row = (await db_session.execute(select(AitoProject).where(AitoProject.id == created.id))).scalar_one()
    assert row.status == "deleted"
    assert row.quote_sync_state == "pending"  # still queued — the tick hasn't run yet

    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(zoho_handler({}))
    zoho_service.invalidate_token()
    assert await run_sync_once(db_session) == 1
    await db_session.refresh(row)
    assert row.status == "deleted"
    assert row.quote_id is None
    # Ticked out of the pending queue, but NOT 'unmanaged': see
    # sync_project's quote-less-deleted branch. Under the OLD, inferred-
    # ownership guard this row and a true legacy card were indistinguishable
    # from here on, and restoring left it frozen forever.
    assert row.quote_sync_state != "pending"
    assert row.quote_sync_state != "unmanaged"

    restored = await restore_project(project_id=created.id, db=db_session, current_user=None)
    assert restored.quote_sync_state == "pending"

    edited = await update_project(
        background_tasks=BackgroundTasks(),
        project_id=created.id,
        payload=AitoProjectUpdate(description="Helice modifiee"),
        db=db_session,
        current_user=None,
    )
    assert edited.quote_sync_state == "pending"


@pytest.mark.asyncio
async def test_update_with_no_priced_service_does_not_wipe_the_quotes_lines(db_session):
    """I6: clearing the only priced service on the only task of an existing
    quote must not PUT an empty line_items array onto it — Books would delete
    every Aito line the live estimate has.

    Minor 5: also must not spin forever RE-PUSHING the line items. Left as
    'pending', this project would be re-selected and re-GET every single tick
    indefinitely for a line-item retry that could never succeed; it must land
    in a terminal state instead, with the explanatory error kept. The
    quote-status sweep (Task 7) still reaches an 'error' project that has a
    quote_id — only 'pending', 'unmanaged' and 'locked' are excluded from it,
    deliberately, since a status mismatch is worth reconciling even when the
    line-item push is broken — so the second tick below is re-armed to prove
    that reconciliation read never turns into a PUT, rather than asserting no
    call happens at all."""
    project = await _project_with_quote(db_session)  # no cost fields set -> nothing priced
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert not any(entry[0] == "PUT" for entry in seen)
    assert project.quote_sync_error
    assert project.quote_sync_state == "error"

    # Second tick: the sweep's GET is a no-op for status too, since this
    # project's quote_status was never set (the create/update path errored out
    # before _apply_estimate ran) — mocking Books' status as absent matches
    # that "unset" local value, so reconcile_quote_status's own early return
    # (zoho_status falsy) fires and nothing is written.
    seen.clear()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1"}}}, seen)
    )
    assert await run_sync_once(db_session) == 1
    assert not any(entry[0] == "PUT" for entry in seen)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error


@pytest.mark.asyncio
async def test_an_accepted_board_pushes_to_a_draft_quote(db_session):
    """The live divergence: the board decided, the push failed, nothing
    retried. Books rejects a direct draft -> accepted push, so the reconciler
    must chain through advance_estimate_status's sent-first behaviour: a
    POST to /status/sent followed by one to /status/accepted."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "draft"}},
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("POST", "/status/sent"): {"message": "ok"},
                ("POST", "/status/accepted"): {"message": "ok"},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    # Scoped to the estimate GET specifically (not just "GET"): the sweep now
    # also fires a GET at /estimates/E1/comments to mirror Books' history
    # (Task 7), which is unrelated to what this test is proving and would
    # otherwise be conflated with a redundant estimate re-read.
    estimate_gets = [entry for entry in seen if entry[0] == "GET" and entry[1].endswith("/estimates/E1")]
    posts = [entry[1] for entry in seen if entry[0] == "POST"]
    assert len(posts) == 2
    assert posts[0].endswith("/status/sent")
    assert posts[1].endswith("/status/accepted")
    # M4: proves `current=zoho_status` (the estimate the sweep already read)
    # was actually passed through to advance_estimate_status, not left as the
    # default None — with current=None the sent-first chain would re-read the
    # estimate itself before POSTing, costing a second GET this mock does not
    # even provide a route for.
    assert len(estimate_gets) == 1
    assert project.quote_status == "accepted"
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_a_comment_mirror_failure_does_not_corrupt_the_syncs_own_state(db_session, monkeypatch):
    """AitoEvent.zoho_comment_id is a UNIQUE column, so mirror_comments' own
    write path can raise (e.g. an IntegrityError from two overlapping ticks
    racing the same comment_id), not just the network fetch. Before the fix,
    only the fetch sat inside sync_project's try -- mirror_comments and the
    watermark writes ran in the else branch, outside it, so a raise from
    mirror_comments escaped straight to sync_project's own outer catch-all.
    That flips quote_sync_state to 'error' and overwrites quote_sync_error,
    discarding this tick's already-successful reconcile_quote_status result
    for what is only a history-mirroring problem. Mirror failures must stay
    contained."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted"}},
                ("GET", "/estimates/E1/comments"): {"comments": []},
            }
        )
    )
    zoho_service.invalidate_token()

    from backend.app.services import aito_quote_sync

    async def boom(*args, **kwargs):
        raise RuntimeError("simulated IntegrityError from a racing tick")

    monkeypatch.setattr(aito_quote_sync, "mirror_comments", boom)

    await sync_project(db_session, project)

    assert project.quote_sync_state != "error"
    assert project.quote_sync_error is None
    # The reconciler's own successful work from this same tick must survive
    # the mirror's failure too.
    assert project.quote_status == "accepted"


@pytest.mark.asyncio
async def test_an_undecided_board_adopts_books_status(db_session):
    """A client opening a sent quote is news to us, not something to
    overwrite — the board adopts Books' status with no push."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "sent"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "viewed"}}}, seen)
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status == "viewed"
    assert not any(entry[0] == "POST" for entry in seen)
    # T-026: this IS a direct observation of agreement — the value just
    # adopted is Books' own, from this same read.
    assert project.quote_status_confirmed is True


@pytest.mark.asyncio
async def test_an_accept_committed_during_the_sweeps_get_estimate_is_pushed_not_overwritten(
    db_session, test_engine, monkeypatch
):
    """T-069 (the ``reconcile_quote_status`` half of the same finding, called
    out explicitly in its evidence). ``reconcile_quote_status`` read
    ``project.quote_status`` right after the SAME ``get_estimate`` round trip
    ``sync_project``'s sweep branch performs -- and that project row was
    loaded by ``run_sync_once``'s own ``db.get()`` *before* even that call,
    with nothing refreshing it in between. An Accept committed by a
    different session while the sweep's ``get_estimate`` call was still in
    flight was therefore invisible: the stale, still-undecided local status
    lost to Books' own still-stale status, and the acceptance was silently
    overwritten instead of being pushed.

    Driven deterministically: the "operator clicks Accept" step runs, on a
    real second session, from inside a patched ``get_estimate`` -- the exact
    point in real life a slow GET to Books would still be in flight.
    """
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "sent"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    real_get_estimate = zoho_service.get_estimate
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def interleaved_get_estimate(db, quote_id):
        async with maker() as edit_db:
            edit_project = await edit_db.get(AitoProject, project.id)
            edit_project.quote_status = "accepted"
            edit_project.quote_accepted_at = datetime(2026, 7, 29, 12, 0, 0)
            await edit_db.commit()
        return await real_get_estimate(db, quote_id)

    monkeypatch.setattr(zoho_service, "get_estimate", interleaved_get_estimate)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "viewed"}},
                ("POST", "/status/accepted"): {"message": "ok"},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)

    assert project.quote_status == "accepted"
    assert any(entry[1].endswith("/status/accepted") for entry in seen)


@pytest.mark.asyncio
async def test_two_conflicting_decisions_change_nothing(db_session):
    """Overwriting either side is destructive and unrecoverable, so neither
    wins: the conflict is recorded and both sides are left alone.

    Round 4 moved the record from a sentence in quote_sync_error to the
    quote_status_block/quote_status_remote pair, and dropped the
    quote_sync_state = 'error' flip that I4's ruling had required only because
    the panel's sync row was the sole place a message could surface. The panel
    now renders a recorded block for ANY sync state, so the conflict reaches a
    human without this module borrowing another subsystem's field (or its
    error badge, which also gates a Retry button that cannot help here)."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "declined"}}}, seen)
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert not any(entry[0] == "POST" for entry in seen)
    assert project.quote_status == "accepted"
    assert project.quote_status_block == "conflict"
    assert project.quote_status_remote == "declined"
    # Neither side changed, and neither did the field this module does not own.
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_agreeing_statuses_cost_no_write(db_session):
    """Both sides already agree: reconcile_quote_status's early return means
    no push and no local write, just the sweep's one GET.

    M3: asserting only "no POST" also passes if the sweep never reached this
    project at all (e.g. the old pending-only WHERE, or a regression that
    re-narrows it) — that would prove nothing was pushed for the wrong
    reason. Asserting `run_sync_once(...) == 1` first proves the sweep
    actually attempted this project, so "no POST" is then evidence the
    reconciler chose not to write, not evidence it was never asked."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted"}}}, seen)
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert not any(entry[0] == "POST" for entry in seen)
    assert project.quote_status == "accepted"
    assert project.quote_sync_state == "idle"


@pytest.mark.asyncio
async def test_the_sweep_never_touches_an_unmanaged_project(db_session):
    """'unmanaged' is the ONE state meaning this feature must not touch the
    quote — see _mark_pending_if_ours. run_sync_once's widened select must
    exclude it, so sync_project (and therefore Zoho) is never even reached.

    M3: without a managed sibling that IS reached, this test also passes
    under the OLD pending-only WHERE (which excludes 'unmanaged' too, simply
    by excluding every non-pending state) — proving nothing about the new
    predicate specifically. The second project below is 'idle' with a
    quote_id, exactly the shape the widened sweep exists to reach, so a
    regression that accidentally excludes everything (not just 'unmanaged')
    fails this test via that project's missing GET."""
    unmanaged = await _project_with_quote(db_session, impression_cost=1000)
    unmanaged.quote_status = "accepted"
    unmanaged.quote_sync_state = "unmanaged"
    managed = AitoProject(
        description="Gerable",
        board_column="devis",
        position=1,
        client_id="C2",
        client_name="Client",
        quote_id="E2",
        quote_number="DEV26-9002",
        quote_status="accepted",
        quote_sync_state="idle",
    )
    db_session.add(managed)
    await db_session.flush()
    db_session.add(AitoTask(project_id=managed.id, position=0, title="Autre", impression_cost=1000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E2"): {"estimate": {"estimate_id": "E2", "status": "accepted"}}}, seen)
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    assert not any(entry[1].endswith("/estimates/E1") for entry in seen)
    assert any(entry[1].endswith("/estimates/E2") for entry in seen)


@pytest.mark.asyncio
async def test_a_done_column_quoted_project_is_not_selected_by_the_sweep(db_session):
    """T-010: archiving a card (dragging it to Done) sets only
    ``board_column``, never ``quote_sync_state`` or ``status`` — so before
    this fix the reconcile branch kept polling it forever, one GET
    /estimates/{id} per tick for the rest of the install's life, with no
    action a human could take on the card to stop it short of trashing it.
    A 'done' card must simply drop out of the swept set — but (T-026) only
    once Books has been directly OBSERVED to agree
    (``quote_status_confirmed``); this fixture models that observation
    explicitly, since the exclusion is what is under test here, not how a
    card gets confirmed (see the T-026 tests below for that)."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    project.board_column = "done"
    project.quote_status_confirmed = True
    await db_session.commit()
    await _configure_zoho(db_session)

    assert _still_selected(project) is False

    # No route registered at all: any Books call this project's sync would
    # make (a GET on /estimates/E1) 404s, which would fail this assertion by
    # tripping the sweep's own error handling, not merely go unasserted.
    zoho_service.transport = httpx.MockTransport(zoho_handler({}))
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 0
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"


@pytest.mark.asyncio
async def test_a_confirmed_declined_quote_is_not_selected_by_the_sweep(db_session):
    """T-010, gated by T-026: a quote Books itself already settled the other
    way (``quote_status`` 'declined') is equally terminal — nothing about
    reconciling it further changes anything a human would act on, so it is
    excluded the same way an archived 'done' card is, independent of which
    board column it happens to still sit in — but only once
    ``quote_status_confirmed`` is True, i.e. Books has been directly
    OBSERVED to agree with the decline (not merely assumed to, from a local
    write alone — see ``test_an_unconfirmed_decline_is_still_selected_by_the_sweep``
    for the case this guards against)."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "declined"
    project.quote_sync_state = "idle"
    project.board_column = "waiting"
    project.quote_status_confirmed = True
    await db_session.commit()
    await _configure_zoho(db_session)

    assert _still_selected(project) is False

    zoho_service.transport = httpx.MockTransport(zoho_handler({}))
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 0
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.quote_status == "declined"


@pytest.mark.asyncio
async def test_an_unconfirmed_decline_is_still_selected_by_the_sweep(db_session):
    """T-026: a decline written locally (``quote_status`` 'declined',
    ``board_column`` 'done' — both T-010 terminal conditions — via
    ``set_quote_status``) while Books was unreachable leaves
    ``quote_status_confirmed`` False. Unlike the confirmed case above, this
    card must NOT drop out of the swept set: Books is still stuck at its old
    status ('sent'), and only the reconcile sweep's ``ours_decided`` push
    retries the decision. This tick observes Books still disagreeing
    ('sent'), so ``advance_estimate_status`` is retried (the POST below),
    and once it succeeds ``quote_status_confirmed`` flips True — excluding
    the card from then on, proving the retry is not permanent."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "declined"
    project.quote_sync_state = "idle"
    project.board_column = "done"
    project.quote_status_confirmed = False
    await db_session.commit()
    await _configure_zoho(db_session)

    assert _still_selected(project) is True

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {"estimate_id": "E1", "status": "sent"},
                },
                ("POST", "/estimates/E1/status/declined"): {"code": 0},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    assert any(entry[0] == "POST" and entry[1].endswith("/status/declined") for entry in seen)
    await db_session.refresh(project)
    assert project.quote_status == "declined"
    assert project.quote_status_confirmed is True

    # Now that Books has confirmed the decline, the card drops out of the
    # swept set exactly like the already-confirmed case above.
    assert _still_selected(project) is False
    seen.clear()
    assert await run_sync_once(db_session) == 0
    assert seen == []


@pytest.mark.asyncio
async def test_a_locked_terminal_unconfirmed_card_is_not_selected(db_session):
    """T-026 ordering note: ``_still_selected`` checks
    ``quote_sync_state in ("unmanaged", "locked")`` BEFORE the
    terminal-and-confirmed check, so a 'locked' card that ALSO looks
    terminal-but-unconfirmed (e.g. a declined quote that was later invoiced,
    or simply never got confirmed before Books locked it) does not poll
    forever waiting for a confirmation that will never arrive — 'locked'
    projects are never pushed to again. The SQL mirror in ``run_sync_once``
    behaves the same way for a different reason: its predicate is a flat
    ``AND``, so ``quote_sync_state.not_in(("pending", "unmanaged", "locked"))``
    excludes the row regardless of the confirmed-or-terminal ``OR`` clause's
    own value."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "declined"
    project.quote_sync_state = "locked"
    project.board_column = "done"
    project.quote_status_confirmed = False
    await db_session.commit()
    await _configure_zoho(db_session)

    assert _still_selected(project) is False

    zoho_service.transport = httpx.MockTransport(zoho_handler({}))
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 0
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"


@pytest.mark.asyncio
async def test_an_active_non_terminal_quoted_project_is_still_selected_by_the_sweep(db_session):
    """T-010's exclusion must not overreach: a quoted project that is
    neither archived (board_column != 'done') nor settled the other way
    (quote_status not in 'declined'/'expired') is exactly the ordinary
    ongoing case the sweep exists to reconcile, and must still be attempted
    every tick, same as before this fix."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "sent"
    project.quote_sync_state = "idle"
    project.board_column = "print"
    await db_session.commit()
    await _configure_zoho(db_session)

    assert _still_selected(project) is True

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "sent"}}}, seen)
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    assert any(entry[1].endswith("/estimates/E1") for entry in seen)
    # T-026: Books' status ("sent") just matched ours — a direct observation
    # of agreement, even though nothing here is terminal yet.
    await db_session.refresh(project)
    assert project.quote_status_confirmed is True


@pytest.mark.asyncio
async def test_a_terminal_card_explicitly_edited_pending_still_syncs_once(db_session):
    """T-010's exclusion is scoped to the RECONCILE branch only: the PENDING
    branch of the sweep is untouched, so a terminal card (here archived AND
    declined, to exercise both exclusion conditions at once) that a human
    explicitly edits — which marks it 'pending' via _mark_pending_if_ours —
    still gets that one edit synced, exactly as it would for any other
    pending project."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "declined"
    project.board_column = "done"
    project.quote_sync_state = "pending"
    await db_session.commit()
    await _configure_zoho(db_session)

    assert _still_selected(project) is True

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "declined",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "declined",
                        "total": 1000,
                        "last_modified_time": "2026-09-03T10:00:00-1000",
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    assert any(entry[0] == "PUT" for entry in seen)
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    # Neither exclusion field was touched by the sync itself — the PENDING
    # branch pushes line items and settles the state, nothing else.
    assert project.board_column == "done"
    assert project.quote_status == "declined"


@pytest.mark.asyncio
async def test_decline_snapshot_survives_a_commit_failure_that_happens_after_the_decline_call(db_session, monkeypatch):
    """Deferred item 5: quote_status_before_trash must be durably persisted
    BEFORE the (irreversible) decline call, not only by the caller's later
    commit. Failing every commit issued once Books has actually recorded the
    decline characterises "the commit after the decline call fails" without
    hardcoding a specific call count — which would differ between the pre-fix
    (one commit total) and post-fix (two commits) versions of this code."""
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.status = "deleted"
    await db_session.commit()

    decline_seen = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.method == "GET" and request.url.path.endswith("/estimates/E1"):
            return httpx.Response(
                200,
                json={"estimate": {"estimate_id": "E1", "status": "sent", "invoiced_amount": 0, "line_items": []}},
            )
        if request.method == "POST" and request.url.path.endswith("/status/declined"):
            decline_seen["done"] = True
            return httpx.Response(200, json={"message": "ok"})
        return httpx.Response(404, json={"message": "no route"})

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    original_commit = db_session.commit

    async def flaky_commit():
        if decline_seen["done"]:
            raise RuntimeError("simulated commit failure after the decline call")
        await original_commit()

    monkeypatch.setattr(db_session, "commit", flaky_commit)

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status_before_trash == "sent"


# --- Round-1 review fixes (I1-I5) -------------------------------------------


@pytest.mark.asyncio
async def test_a_rejected_status_push_is_not_retried_every_tick(db_session):
    """I1: Books rejecting a status transition is terminal, exactly like a
    rejected line-item payload, because retrying an identical payload cannot
    help. Without a guard, the next tick's status-only branch would re-GET
    (fine) and then re-POST the exact same rejected, non-idempotent mutation
    against a real customer estimate — every 60s, forever. The second tick
    below proves the push is skipped, not the read: zero POSTs, but the GET
    still happens.

    Round 4: the rejection is recorded as quote_status_block = 'rejected'
    rather than as a parseable sentence in quote_sync_error, and no longer
    drags quote_sync_state to 'error' — that flip was what made a single
    rejection unrepairable in round 1 (see N1 below)."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.method == "GET" and request.url.path.endswith("/estimates/E1"):
            return httpx.Response(200, json={"estimate": {"estimate_id": "E1", "status": "draft"}})
        if request.method == "POST" and request.url.path.endswith("/status/sent"):
            return httpx.Response(200, json={"message": "ok"})
        if request.method == "POST" and request.url.path.endswith("/status/accepted"):
            return httpx.Response(400, json={"message": "Books will not accept this estimate directly"})
        return httpx.Response(404, json={"message": "no route"})

    seen: list = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        if "oauth" not in request.url.path:
            seen.append((request.method, request.url.path))
        return handler(request)

    zoho_service.transport = httpx.MockTransport(wrapped)
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status_block == "rejected"
    assert project.quote_status_remote == "draft"

    seen.clear()
    assert await run_sync_once(db_session) == 1
    assert not any(method == "POST" for method, _ in seen)
    assert any(method == "GET" for method, _ in seen)
    await db_session.refresh(project)
    assert project.quote_status_block == "rejected"


@pytest.mark.asyncio
async def test_transient_read_failures_do_not_permanently_strand_a_healthy_project(db_session):
    """I2: quote_sync_failures used to be monotonic on the sweep path — a run
    of transient outages during the status-only GET could tip an otherwise
    healthy, already-agreeing project over SYNC_FAILURE_LIMIT and leave it in
    'error' forever, with no way back except a user edit. A read that then
    succeeds and finds nothing to reconcile (the two sides already agree)
    must both reset the counter and restore 'idle'."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    def failing(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(503, json={"message": "down"})

    zoho_service.transport = httpx.MockTransport(failing)
    zoho_service.invalidate_token()

    for _ in range(SYNC_FAILURE_LIMIT - 1):
        await run_sync_once(db_session)
        await db_session.refresh(project)
        assert project.quote_sync_state == "idle"
    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_failures == SYNC_FAILURE_LIMIT

    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted"}}})
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_failures == 0
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_an_unrelated_error_diagnostic_survives_a_status_pull(db_session):
    """I3: reachable today — a project in 'error' for a reason the status
    reconciler has no visibility into (here, _update_quote's "no priced
    service left" guard) still gets swept for its STATUS, since only
    'pending', 'unmanaged' and 'locked' are excluded from the sweep. Its
    quote_status is unset, so any real status Books returns differs from
    local and the undecided/pull branch fires — that must still adopt the
    status (nothing here contradicts it) without erasing the only
    diagnostic the user has for the actual, still-live problem."""
    project = await _project_with_quote(db_session)  # no cost fields -> nothing priced
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    original_message = project.quote_sync_error
    assert original_message

    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "viewed"}}})
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_status == "viewed"
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == original_message


@pytest.mark.asyncio
async def test_a_resolved_conflict_is_cleared_once_both_sides_agree(db_session):
    """I4b: a recorded conflict must not persist forever once a human resolves
    it — a since-fixed Books status that now matches ours must clear the
    record, not leave it behind as a permanent, now-false ghost that
    misdescribes a project that is actually fine again.

    Round 4: the record is the quote_status_block/quote_status_remote pair,
    and clearing it is now unconditional — no "is this error mine?" guard,
    because these columns are the reconciler's own and there is nothing of
    anyone else's to destroy."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "declined"}}})
    )
    zoho_service.invalidate_token()
    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status_block == "conflict"
    assert project.quote_status_remote == "declined"

    # The human resolves it in Books, bringing its status back to match ours.
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted"}}})
    )
    zoho_service.invalidate_token()
    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_status_block is None
    assert project.quote_status_remote is None
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_the_sweep_locks_a_quote_invoiced_since_the_last_sync(db_session):
    """I5: 'locked' was previously excluded from the sweep by REMEMBERED
    quote_sync_state alone — an estimate invoiced in Books since the last
    successful sync would still read whatever state it last settled into
    (here 'idle') and get a decided status POSTed onto a live transaction,
    exactly the write run_sync_once's own exclusion comment calls "no safer
    than a line-item write". The status-only branch must re-check
    is_transaction_created / invoiced_amount on the estimate it already
    fetched (no extra API call) and refuse to push."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "is_transaction_created": True,
                        "invoiced_amount": 8500,
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    # Task 10: this is the sweep's own lock branch (sync_project), not
    # _update_quote's — the two are separate call sites and each must stamp
    # the flag independently, or a future refactor could silently drop it
    # from just this one.
    assert project.quote_invoiced is True
    assert not any(entry[0] == "POST" for entry in seen)
    assert not any(entry[0] == "PUT" for entry in seen)
    # N3: the estimate's "draft" must NOT silently replace the board's own
    # "accepted" decision — that overwrite (and the board-column move it
    # would then feed into via _apply_rules) is exactly what this branch
    # must never do, unlike _update_quote's one-shot pending-path lock.
    assert project.quote_status == "accepted"


@pytest.mark.asyncio
async def test_the_sweep_lock_branch_does_not_clear_an_unrelated_error(db_session):
    """N3, second half: the lock branch used to also clear quote_sync_error
    unconditionally, for the same reason the status adoption above was
    dropped — discovering an invoice is not evidence that whatever ELSE this
    project's quote_sync_error was recording is now resolved."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "error"
    project.quote_sync_error = "Project has no priced service left; nothing was written to the quote"
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "is_transaction_created": True,
                        "invoiced_amount": 8500,
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert project.quote_sync_error == "Project has no priced service left; nothing was written to the quote"


# --- Round-2 review fixes (N1, N2, N3) --------------------------------------


@pytest.mark.asyncio
async def test_a_status_change_in_books_unblocks_a_previously_rejected_push(db_session):
    """N1: the round-1 fix keyed the "don't retry a rejected push" guard off
    quote_sync_state alone, which — since the equality branch is the ONLY
    place that ever clears an 'error' set here, and it only fires when the
    two sides already match — meant a rejected push could never be retried
    by this worker again, ever, for any reason: not a Books outage that
    happened to coincide, not a human resolving the conflict to something
    OTHER than our exact status. That is precisely the population this task
    exists to repair (five accepted-vs-draft projects) becoming
    unrepairable after one contiguous rejection. The fix keys off the
    recorded attempt instead: once Books' status changes to anything other
    than the one that was rejected, the next tick attempts the push again —
    proven here by a status change from 'draft' (rejected) to 'sent' (not yet
    attempted), which this time succeeds.

    Round 4: that recorded attempt is quote_status_remote, a stored fact,
    rather than an (ours, theirs) pair re-parsed out of a prose message. Our
    side needs no recording at all, because set_quote_status clears the whole
    record whenever the board's status moves."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    def rejecting(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.method == "GET" and request.url.path.endswith("/estimates/E1"):
            return httpx.Response(200, json={"estimate": {"estimate_id": "E1", "status": "draft"}})
        if request.method == "POST" and request.url.path.endswith("/status/sent"):
            return httpx.Response(200, json={"message": "ok"})
        if request.method == "POST" and request.url.path.endswith("/status/accepted"):
            return httpx.Response(400, json={"message": "Books will not accept this estimate directly"})
        return httpx.Response(404, json={"message": "no route"})

    zoho_service.transport = httpx.MockTransport(rejecting)
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status_block == "rejected"
    assert project.quote_status_remote == "draft"

    # Books' status moves on (a human, or the client, changed it) — no
    # longer the attempt that was rejected. accepted-from-sent needs no
    # sent-first hop, so a single POST /status/accepted is expected.
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "sent"}},
                ("POST", "/status/accepted"): {"message": "ok"},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert any(entry[0] == "POST" and entry[1].endswith("/status/accepted") for entry in seen)
    assert project.quote_status_block is None
    assert project.quote_status_remote is None
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_an_unrelated_error_survives_even_when_status_already_agreed(db_session):
    """N2: the round-1 immunity argument ("local is None, so equality can
    never fire") only covers a project that never synced. The common,
    reachable shape is a project that HAS synced before — quote_status
    pulled from Books and still equal to it, a real value like 'sent', not
    None — and then loses its priced service via an unrelated edit:
    _update_quote's guard sets 'error' with a real diagnostic but never
    touches quote_status, which is still exactly what Books itself last
    reported. The very next sweep tick's GET returns that same, unmoved
    status, landing on the TRUE-equality branch — which must not read
    "nothing changed" as "nothing is wrong"."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    await _configure_zoho(db_session)

    # First tick: an ordinary successful push, landing 'idle' with a real,
    # non-None quote_status pulled straight from Books.
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "sent", "total": 1000}},
            }
        )
    )
    zoho_service.invalidate_token()
    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.quote_status == "sent"

    # The user clears the only task's priced service; an edit elsewhere
    # would re-mark the project pending exactly like this.
    task_row = (await db_session.execute(select(AitoTask).where(AitoTask.project_id == project.id))).scalar_one()
    task_row.impression_cost = None
    project.quote_sync_state = "pending"
    await db_session.commit()

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()
    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    original_message = project.quote_sync_error
    assert original_message
    assert project.quote_status == "sent"
    assert project.quote_sync_failures == 0

    # Next sweep tick: Books still reads "sent", completely unchanged — the
    # true-equality branch fires, and must not treat that as proof the error
    # is resolved.
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "sent"}}})
    )
    zoho_service.invalidate_token()
    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == original_message


# --- Round-3 review fix (N4) -------------------------------------------------


@pytest.mark.asyncio
async def test_a_rejected_push_does_not_overwrite_an_unrelated_diagnostic(db_session):
    """N4: the ZohoRequestRejected handler used to overwrite quote_sync_error
    unconditionally, even when the project was ALREADY in 'error' for an
    unrelated reason (no priced service). That both destroyed the only
    record of the real problem AND manufactured false evidence for the
    equality branch, which read that same field back: a later tick would see a
    message carrying this module's own rejection wording, conclude the error
    was its own doing, and wrongly restore 'idle' — leaving the card reading
    as in-sync while Books still holds the stale, broken lines, with no error
    badge and no Retry button to fix it (both gated on the error state).

    Round 4 removes the whole class: this module no longer writes or reads
    quote_sync_error at all, so there is nothing to overwrite and no message
    to misread.

    Sequence: an unrelated no-priced-service error lands first (quote_status
    stays a real DECIDED value, "accepted", since that guard never touches
    it) -> a sweep tick's push is rejected -> the ORIGINAL message must
    survive, not the rejection -> Books is then edited to match ours -> the
    equality branch must leave that still-unrelated message (and its 'error'
    state) exactly as it found them."""
    project = await _project_with_quote(db_session)  # no cost fields -> nothing priced
    project.quote_status = "accepted"
    project.quote_sync_state = "pending"
    await db_session.commit()
    await _configure_zoho(db_session)

    # Tick 1: the pending path hits the no-priced-service guard. quote_status
    # is left untouched at "accepted" — a real, decided value, not None.
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()
    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    original_message = project.quote_sync_error
    assert original_message
    assert "priced service" in original_message
    assert project.quote_status == "accepted"

    # Tick 2: the sweep's pair guard does not match (no rejection recorded
    # yet), so the push is attempted — sent-first, then accepted — and Books
    # rejects it. The original, unrelated message must survive verbatim.
    def rejecting(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.method == "GET" and request.url.path.endswith("/estimates/E1"):
            return httpx.Response(200, json={"estimate": {"estimate_id": "E1", "status": "draft"}})
        if request.method == "POST" and request.url.path.endswith("/status/sent"):
            return httpx.Response(200, json={"message": "ok"})
        if request.method == "POST" and request.url.path.endswith("/status/accepted"):
            return httpx.Response(400, json={"message": "Books will not accept this estimate directly"})
        return httpx.Response(404, json={"message": "no route"})

    zoho_service.transport = httpx.MockTransport(rejecting)
    zoho_service.invalidate_token()
    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == original_message
    # Round 4: the rejection is not lost either — it lands in the reconciler's
    # own columns, where recording it destroys nothing. Under the old design
    # this branch had to return without recording anything at all to protect
    # the unrelated message, which is what made a rejected push repeat forever.
    assert project.quote_status_block == "rejected"
    assert project.quote_status_remote == "draft"

    # Tick 3: a human accepts in Books, matching the board's decision. The
    # equality branch must not mistake the surviving, unrelated message for
    # evidence this reconciler owns the error.
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted"}}})
    )
    zoho_service.invalidate_token()
    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == original_message


# --- Round-4: the reconciler records facts, not prose -------------------------


@pytest.mark.asyncio
async def test_a_rejected_push_is_recorded_as_a_fact_not_a_message(db_session):
    """The block is a stored fact. quote_sync_error belongs to another
    subsystem and the reconciler must not touch it."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    project.quote_sync_error = "a message this reconciler does not own"
    await db_session.commit()
    await _configure_zoho(db_session)

    def rejecting(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.method == "GET" and request.url.path.endswith("/estimates/E1"):
            return httpx.Response(200, json={"estimate": {"estimate_id": "E1", "status": "draft"}})
        if request.method == "POST" and request.url.path.endswith("/status/sent"):
            return httpx.Response(200, json={"message": "ok"})
        if request.method == "POST" and request.url.path.endswith("/status/accepted"):
            return httpx.Response(400, json={"message": "Books will not accept this estimate directly"})
        return httpx.Response(404, json={"message": "no route"})

    zoho_service.transport = httpx.MockTransport(rejecting)
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_status_block == "rejected"
    assert project.quote_status_remote == "draft"
    assert project.quote_sync_error == "a message this reconciler does not own"


@pytest.mark.asyncio
async def test_a_recorded_rejection_suppresses_only_the_identical_attempt(db_session):
    """Bounded retry: the same attempt is not repeated, but a Books-side move
    unblocks it on the next tick."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    def rejecting(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.method == "GET" and request.url.path.endswith("/estimates/E1"):
            return httpx.Response(200, json={"estimate": {"estimate_id": "E1", "status": "draft"}})
        if request.method == "POST" and request.url.path.endswith("/status/sent"):
            return httpx.Response(200, json={"message": "ok"})
        if request.method == "POST" and request.url.path.endswith("/status/accepted"):
            return httpx.Response(400, json={"message": "Books will not accept this estimate directly"})
        return httpx.Response(404, json={"message": "no route"})

    zoho_service.transport = httpx.MockTransport(rejecting)
    zoho_service.invalidate_token()

    # Tick 1: rejected, and the block is recorded against Books' 'draft'.
    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status_block == "rejected"
    assert project.quote_status_remote == "draft"

    # Tick 2: Books has not moved, so the identical attempt is not repeated.
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "draft"}}}, seen)
    )
    zoho_service.invalidate_token()
    assert await run_sync_once(db_session) == 1
    assert not any(entry[0] == "POST" for entry in seen)
    assert any(entry[0] == "GET" for entry in seen)
    await db_session.refresh(project)
    assert project.quote_status_block == "rejected"

    # Tick 3: Books moved to 'sent', so this is no longer the attempt that
    # failed and the push is made again — this time it succeeds.
    seen.clear()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "sent"}},
                ("POST", "/status/accepted"): {"message": "ok"},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()
    assert await run_sync_once(db_session) == 1
    assert any(entry[0] == "POST" and entry[1].endswith("/status/accepted") for entry in seen)
    await db_session.refresh(project)
    assert project.quote_status_block is None
    assert project.quote_status_remote is None


@pytest.mark.asyncio
async def test_an_unrelated_error_survives_and_never_blocks_the_push(db_session):
    """The case that produced findings I3, N2 and N4. An error owned by the
    line-item path is not evidence about status, in either direction."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "error"
    project.quote_sync_error = "Project has no priced service left; nothing was written to the quote"
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "draft"}},
                ("POST", "/status/sent"): {"message": "ok"},
                ("POST", "/status/accepted"): {"message": "ok"},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert [entry[1] for entry in seen if entry[0] == "POST"][-1].endswith("/status/accepted")
    assert project.quote_sync_error == "Project has no priced service left; nothing was written to the quote"
    assert project.quote_sync_state == "error"
    assert project.quote_status_block is None
    assert project.quote_status_remote is None


@pytest.mark.asyncio
async def test_a_conflict_is_recorded_and_clears_when_books_agrees(db_session):
    """Both sides decided and differ -> neither wins, and the record clears
    itself once a human resolves it."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "declined"}}}, seen)
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert not any(entry[0] == "POST" for entry in seen)
    assert project.quote_status_block == "conflict"
    assert project.quote_status_remote == "declined"
    assert project.quote_status == "accepted"

    # A human resolves it in Books.
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted"}}})
    )
    zoho_service.invalidate_token()
    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_status_block is None
    assert project.quote_status_remote is None


@pytest.mark.asyncio
async def test_a_different_terminal_error_is_not_erased_by_the_outage_recovery(db_session):
    """Fix-round 1, Important 1: the sweep path's I2 recovery reads
    `quote_sync_failures >= SYNC_FAILURE_LIMIT` as proof that an 'error' is
    the ZohoUpstreamError escalation and nothing else. That is only true while
    every OTHER path that sets 'error' resets the counter — which four of
    sync_project's exception handlers did not.

    The hole: a project escalated by an outage run (failures == 5) that then
    hits a terminal error of a different kind lands a new, unrelated
    diagnostic with the counter still at 5, and the next successful read
    erases it and reports the card as in sync while the real fault stands.
    """
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)

    def failing(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(503, json={"message": "down"})

    zoho_service.transport = httpx.MockTransport(failing)
    zoho_service.invalidate_token()
    for _ in range(SYNC_FAILURE_LIMIT):
        await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_failures == SYNC_FAILURE_LIMIT

    # A terminal error of a DIFFERENT kind: the estimate is gone from Books.
    def gone(request: httpx.Request) -> httpx.Response:
        if "oauth" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(404, json={"message": "not found"})

    zoho_service.transport = httpx.MockTransport(gone)
    zoho_service.invalidate_token()
    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == "The quote no longer exists in Zoho Books"
    # The handler must not leave this project wearing the outage's count.
    assert project.quote_sync_failures == 0

    # The quote reappears (restored in Books, or the 404 was transient) and
    # the read succeeds with both sides agreeing. The recovery must not read
    # this as "the outage passed" and erase a message it never wrote.
    zoho_service.transport = httpx.MockTransport(
        zoho_handler({("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted"}}})
    )
    zoho_service.invalidate_token()
    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == "The quote no longer exists in Zoho Books"


@pytest.mark.asyncio
async def test_an_invoiced_quote_does_not_keep_a_block_it_can_never_clear(db_session):
    """Fix-round 1, Minor 3: 'locked' leaves the sweep permanently, so a block
    recorded before the estimate was invoiced would render beside "Quote
    invoiced" forever, describing a push this module will never attempt
    again."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    project.quote_status_block = "rejected"
    project.quote_status_remote = "draft"
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "draft",
                        "is_transaction_created": True,
                        "invoiced_amount": 8500,
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert project.quote_status_block is None
    assert project.quote_status_remote is None


@pytest.mark.asyncio
async def test_adopting_books_status_on_a_push_clears_a_recorded_block(db_session):
    """Fix-round 1, Minor 2: _apply_estimate writes quote_status too, so it
    clears the block like every other writer. The model's invariant — a block
    always describes an attempt made from the CURRENT quote_status — is true
    by construction rather than by an argument about what values these sites
    happen to write."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status_block = "conflict"
    project.quote_status_remote = "declined"
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "sent", "total": 1000}},
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status == "sent"
    assert project.quote_status_block is None
    assert project.quote_status_remote is None


@pytest.mark.asyncio
async def test_adopting_books_acceptance_stamps_quote_accepted_at(db_session):
    """The swept reconciler noticing a client acceptance stamps the same
    timestamp as the panel's Accept button would."""
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.quote_status = "sent"
    project.quote_sync_state = "idle"
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "accepted",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted", "total": 1}},
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status == "accepted"
    assert project.quote_accepted_at is not None


@pytest.mark.asyncio
async def test_adopting_a_non_acceptance_does_not_stamp(db_session):
    """Regression guard: swept reconciler adopting a non-decided status
    never stamps quote_accepted_at."""
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.quote_status = "sent"
    project.quote_sync_state = "idle"
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "viewed",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "viewed", "total": 1}},
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status == "viewed"
    assert project.quote_accepted_at is None


@pytest.mark.asyncio
async def test_a_locked_quotes_adopted_acceptance_still_stamps(db_session):
    """An invoiced estimate takes the locked branch, which adopts Books'
    status without the reconciler — the acceptance is still news."""
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.quote_status = "sent"
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "accepted",
                        "is_transaction_created": True,
                        "invoiced_amount": 1,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert project.quote_status == "accepted"
    assert project.quote_accepted_at is not None


@pytest.mark.asyncio
async def test_restore_from_trash_does_not_restamp_the_acceptance(db_session):
    """Mirror of test_restoring_reapplies_the_snapshotted_status: the restore
    returns the pre-trash 'accepted', but the job was accepted long ago —
    the old stamp must survive, not reset the card's clock to today."""
    old = datetime(2020, 3, 15, 8, 30, 0)
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.quote_status = "declined"
    project.quote_status_before_trash = "accepted"
    project.quote_accepted_at = old
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "declined",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("POST", "/status/accepted"): {"message": "ok"},
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted", "total": 1}},
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status == "accepted"
    assert project.quote_accepted_at == old


@pytest.mark.asyncio
async def test_restore_of_a_draft_starts_the_sent_clock(db_session):
    """The restore branch assigns quote_status directly (to protect an old
    acceptance stamp), which used to mean a draft coming back as 'sent' got no
    quote_sent_at at all -- the board read "sent" while the "quotes out"
    follow-up bucket never saw the card.

    The PUT here echoes no ``status``, which is what isolates the restore
    branch: when Books does echo one, ``_apply_estimate`` adopts it later in
    the same tick and adopt_quote_status stamps the card as a side effect,
    masking the miss."""
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.quote_status = "declined"
    project.quote_status_before_trash = "draft"
    project.quote_sent_at = None
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "declined",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("POST", "/status/sent"): {"message": "ok"},
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "total": 1}},
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status == "sent"
    assert project.quote_sent_at is not None


@pytest.mark.asyncio
async def test_restore_keeps_the_original_sent_stamp_and_never_stamps_an_acceptance(db_session):
    """Once-only, both ways: an 'accepted' restore keeps its old acceptance
    stamp (existing behaviour) and does not touch a quote_sent_at that was
    already set -- the quote left the shop back then, not today."""
    old_accepted = datetime(2020, 3, 15, 8, 30, 0)
    old_sent = datetime(2020, 3, 1, 9, 0, 0)
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.quote_status = "declined"
    project.quote_status_before_trash = "accepted"
    project.quote_accepted_at = old_accepted
    project.quote_sent_at = old_sent
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "declined",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("POST", "/status/accepted"): {"message": "ok"},
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted", "total": 1}},
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status == "accepted"
    assert project.quote_accepted_at == old_accepted
    assert project.quote_sent_at == old_sent


@pytest.mark.asyncio
async def test_a_push_discovered_acceptance_stamps_quote_accepted_at(db_session):
    """A task-edit push discovers that Books reports 'accepted' — the pending
    path's _apply_estimate adoption (which reconcile_quote_status never sees)
    must also stamp the timestamp."""
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.quote_status = "sent"
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "accepted",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted", "total": 1}},
            }
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_status == "accepted"
    assert project.quote_accepted_at is not None


@pytest.mark.asyncio
async def test_material_resolves_from_the_calculator_filament_the_drawer_picked(db_session):
    """The drawer's filament picker stores CALCULATOR filament ids
    (api.getCalculatorFilaments), so that is the table the exporter must
    resolve `Matériau:` from. It used to query the AMS inventory `filaments`
    table instead — a different id-space, empty on a workshop install — so
    every quote silently lost its material row."""
    from backend.app.models.calculator import CalculatorFilament
    from backend.app.services.aito_quote_sync import load_export_tasks

    # sale_price_per_kg is derived: round(cost_per_kg * (1 + margin_pct / 100), 2).
    filament = CalculatorFilament(
        name="SUNLU PETG", brand="SUNLU", material="PETG", cost_per_kg=20, sale_price_per_kg=80, margin_pct=300
    )
    project = AitoProject(description="Helice", board_column="devis", position=0, client_id="C1")
    db_session.add_all([filament, project])
    await db_session.flush()
    db_session.add(
        AitoTask(
            project_id=project.id,
            position=0,
            title="Helice grise",
            impression_cost=5000,
            impression_filament_id=filament.id,
        )
    )
    await db_session.commit()

    tasks = await load_export_tasks(db_session, project.id)

    assert tasks[0].material == "PETG"


# --- Task 5: push the shipping line ----------------------------------------


def _shipped_project():
    return AitoProject(
        id=1,
        description="ship it",
        board_column="devis",
        position=0,
        shipping_island="rangiroa",
        shipping_service="tuamotu",
        shipping_first_name="Jean-Pierre",
        shipping_last_name="DUPONT",
        shipping_phone="+689-89645864",
        shipping_price=3200.0,
    )


def test_load_export_shipping_returns_none_without_an_island():
    project = AitoProject(id=1, description="x", board_column="devis", position=0)
    assert load_export_shipping(project, Catalogue("S", "M", "I", "U", "T", "MO", {"tuamotu": "SHIP"})) is None


def test_load_export_shipping_resolves_the_island_label():
    shipping = load_export_shipping(_shipped_project(), Catalogue("S", "M", "I", "U", "T", "MO", {"tuamotu": "SHIP"}))
    assert shipping.island_label == "Rangiroa"
    assert shipping.service == "tuamotu"
    assert shipping.price == 3200.0


def test_load_export_shipping_refuses_an_unresolved_catalogue():
    with pytest.raises(ShippingCatalogueUnavailable):
        load_export_shipping(_shipped_project(), Catalogue("S", "M", "I", "U", "T", "MO", {}))


def test_load_export_shipping_falls_back_to_the_raw_key_when_the_island_table_forgot_it():
    """A table edit is not a reason to stop billing a job already in flight:
    an island key no longer present in the lookup must still export, using
    the stored key itself as the label."""
    project = _shipped_project()
    project.shipping_island = "no-longer-in-the-table"
    shipping = load_export_shipping(project, Catalogue("S", "M", "I", "U", "T", "MO", {"tuamotu": "SHIP"}))
    assert shipping.island_label == "no-longer-in-the-table"


async def _project_with_shipping_and_a_priced_task(db_session) -> AitoProject:
    project = AitoProject(
        description="Hélice",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client de passage",
        quote_sync_state="pending",
        shipping_island="rangiroa",
        shipping_service="tuamotu",
        shipping_first_name="Jean-Pierre",
        shipping_last_name="DUPONT",
        shipping_phone="+689-89645864",
        shipping_price=3200.0,
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Hélice grise", scan_cost=5000))
    await db_session.commit()
    return project


@pytest.mark.asyncio
async def test_a_project_with_an_unresolvable_service_stays_pending_and_pushes_nothing(db_session):
    """Silence beats a wrong quote. A quote written without its shipping line
    is one a client can be sent."""
    project = await _project_with_shipping_and_a_priced_task(db_session)
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/items"): {"items": []},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
    assert (project.quote_sync_failures or 0) == 0
    assert not any(method in ("POST", "PUT") for method, _, _ in seen), "no create/update call should have reached Zoho"
    # A deferral leaves no trace on the row: quote_sync_error belongs to the
    # line-item sync path (see AitoProject.quote_status_block's comment on
    # why recording another subsystem's state there is a defect, not a
    # convenience), so it must stay exactly as it was before this handler ran.
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_an_unresolvable_shipping_service_warms_the_catalogue_cache_for_the_next_tick(db_session, monkeypatch):
    """Requirement A: ``get_catalogue`` always reads the shipping cache with
    ``refresh=False``, so nothing else in this worker would ever warm it, and
    the drawer endpoint that will eventually warm it on the happy path does
    not exist yet — today this deferral handler is the SOLE warmer. The
    deferral path must itself call ``get_shipping_catalogue(refresh=True)``,
    or a project that gained shipping without going through that future
    drawer flow (an importer path, a wiped settings row, first boot with
    Books down) would have no self-healing route back to a warm cache."""
    await _project_with_shipping_and_a_priced_task(db_session)
    await _configure_zoho(db_session)

    calls: list = []
    real_get_shipping_catalogue = zoho_service.get_shipping_catalogue

    async def tracking_get_shipping_catalogue(db, *, refresh):
        # `refresh` has no default here on purpose: the point of this test is
        # to pin the LITERAL argument the deferral path passes. A default of
        # True would make the assertion below pass even if the
        # implementation started calling this with no `refresh` kwarg at all.
        calls.append(refresh)
        return await real_get_shipping_catalogue(db, refresh=refresh)

    monkeypatch.setattr(zoho_service, "get_shipping_catalogue", tracking_get_shipping_catalogue)
    zoho_service.transport = httpx.MockTransport(zoho_handler({("GET", "/items"): {"items": []}}))
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    assert True in calls, "the deferral must warm the cache with refresh=True before giving up for this tick"


@pytest.mark.asyncio
async def test_a_deferral_logs_once_then_stays_silent_for_the_same_reason(db_session, monkeypatch):
    """The suppression is process-local (see ``_deferred_reasons``' own
    comment for why it is deliberately NOT a column on the project). Two
    consecutive ticks that defer for the SAME reason must log exactly once."""
    from backend.app.services import aito_quote_sync

    project = await _project_with_shipping_and_a_priced_task(db_session)
    await _configure_zoho(db_session)

    calls: list = []
    monkeypatch.setattr(aito_quote_sync.logger, "warning", lambda *args, **kwargs: calls.append(args))

    zoho_service.transport = httpx.MockTransport(zoho_handler({("GET", "/items"): {"items": []}}))
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await run_sync_once(db_session)

    deferred_calls = [c for c in calls if c and c[0] == "Aito project %s deferred: %s"]
    assert len(deferred_calls) == 1, "the second tick's identical deferral must not log again"
    assert project.id in aito_quote_sync._deferred_reasons


@pytest.mark.asyncio
async def test_a_second_exception_during_the_warm_up_retry_does_not_abort_the_batch(db_session, monkeypatch):
    """T-022. The warm-up call inside the ``ShippingCatalogueUnavailable``
    handler (``zoho_service.get_shipping_catalogue(db, refresh=True)``) has
    its own ``except Exception`` specifically because a SECOND, unrelated
    failure there — a DB error, a bug in ``merge_shipping_catalogue`` — must
    not escape ``sync_project`` and abort the rest of the tick's batch. Only
    the ``refresh=True`` (warm-up) call is made to fail here; ``get_catalogue``'s
    own ``refresh=False`` read, used to notice the service is unresolved in
    the first place, is left working so the deferral is reached genuinely
    rather than by a shortcut."""
    from backend.app.services import aito_quote_sync

    deferred_project = await _project_with_shipping_and_a_priced_task(db_session)

    # A second, ordinary project (no shipping) selected in the SAME tick.
    # AitoProject rows are created in ascending id order and run_sync_once
    # selects `order_by(AitoProject.id)`, so this project is only reached if
    # the batch keeps going past the first project's warm-up failure.
    other_project = AitoProject(
        description="Autre piece",
        board_column="devis",
        position=1,
        client_id="C2",
        client_name="Autre client",
        quote_sync_state="pending",
    )
    db_session.add(other_project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=other_project.id, position=0, title="Piece", scan_cost=4000))
    await db_session.commit()
    assert other_project.id > deferred_project.id

    await _configure_zoho(db_session)

    real_get_shipping_catalogue = zoho_service.get_shipping_catalogue

    async def failing_warm_up(db, *, refresh):
        if refresh:
            raise RuntimeError("boom")
        return await real_get_shipping_catalogue(db, refresh=refresh)

    monkeypatch.setattr(zoho_service, "get_shipping_catalogue", failing_warm_up)

    calls: list = []
    monkeypatch.setattr(aito_quote_sync.logger, "warning", lambda *args, **kwargs: calls.append(args))

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/items"): {"items": []},
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E2",
                        "estimate_number": "DEV26-9002",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 4000,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    # (a) sync_project's "never raises" promise holds even with the warm-up
    # itself raising, so run_sync_once returns normally instead of the
    # RuntimeError escaping the loop.
    assert await run_sync_once(db_session) == 2

    # (b) the warm-up's own failure is logged, not silently dropped.
    warm_up_calls = [c for c in calls if c and c[0] == "Aito shipping catalogue warm-up failed for project %s"]
    assert len(warm_up_calls) == 1

    # (c) the deferred project is unchanged by the warm-up's own failure: no
    # error state, still pending, still remembered as deferred.
    await db_session.refresh(deferred_project)
    assert deferred_project.quote_sync_state == "pending"
    assert deferred_project.quote_sync_error is None
    assert (deferred_project.quote_sync_failures or 0) == 0
    assert deferred_project.id in aito_quote_sync._deferred_reasons

    # (d) the batch was not aborted: the second project, later in the same
    # tick, still synced successfully.
    await db_session.refresh(other_project)
    assert other_project.quote_id == "E2"
    assert other_project.quote_sync_state == "idle"


@pytest.mark.asyncio
async def test_a_deferred_reason_is_cleared_once_the_project_syncs_successfully(db_session):
    """Once resolved, the process-local suppression entry must not linger: a
    project that recovers and later defers again for some new reason (a
    later catalogue change, say) must log afresh rather than staying
    silently suppressed by a stale entry from before whatever changed."""
    from backend.app.services import aito_quote_sync

    project = await _project_with_shipping_and_a_priced_task(db_session)
    await _configure_zoho(db_session)

    # Tick 1: catalogue unresolved -> defers, records a suppression entry.
    zoho_service.transport = httpx.MockTransport(zoho_handler({("GET", "/items"): {"items": []}}))
    zoho_service.invalidate_token()
    await run_sync_once(db_session)
    assert project.id in aito_quote_sync._deferred_reasons

    # Tick 2: catalogue is now warm (seeded directly -- no drawer endpoint
    # exists yet), so the push succeeds this time.
    await _seed_warm_shipping_catalogue(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 8200,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.id not in aito_quote_sync._deferred_reasons


async def _seed_warm_shipping_catalogue(db, service: str = "tuamotu", item_id: str = "SHIP-TUAMOTU") -> None:
    """Writes a resolved shipping catalogue directly into settings, the same
    shape ``zoho.get_shipping_catalogue`` itself produces, so a test can
    exercise a project whose shipping IS resolvable without spending a real
    ``/items`` network call to get there."""
    catalogue = {service: {"item_id": item_id, "name": SERVICE_LABELS[service], "rate": 3200.0}}
    await set_setting(db, "zoho_shipping_catalogue", json.dumps(catalogue))
    await set_setting(db, "zoho_shipping_catalogue_at", datetime.utcnow().isoformat())
    await db.commit()


@pytest.mark.asyncio
async def test_create_with_shipping_but_no_priced_task_still_becomes_a_terminal_error(db_session):
    """CRITICAL: shipping alone must never make a project quotable.
    ``build_line_items`` appends the shipping line unconditionally, so gating
    the no-priced-service guard on the BUILT ``line_items`` array (rather
    than on task content) would let a project with zero priced tasks but
    shipping attached slip past it and POST a shipping-only estimate."""
    project = AitoProject(
        description="Rien a imprimer",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
        shipping_island="rangiroa",
        shipping_service="tuamotu",
        shipping_first_name="Jean-Pierre",
        shipping_last_name="DUPONT",
        shipping_phone="+689-89645864",
        shipping_price=3200.0,
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Rien"))  # no cost fields set at all
    await db_session.commit()
    await _configure_zoho(db_session)
    await _seed_warm_shipping_catalogue(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(zoho_handler({}, seen))
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == "Project has no priced service yet"
    assert not any(method == "POST" for method, _, _ in seen)


@pytest.mark.asyncio
async def test_update_with_shipping_but_no_priced_task_does_not_wipe_the_quotes_lines(db_session):
    """CRITICAL, the destructive half: the same guard on the update path.
    Without it, clearing a project's only priced task while shipping stays
    attached would PUT a ``line_items`` array containing ONLY the shipping
    line onto a LIVE quote, deleting every real task line Books had — exactly
    what the pre-existing "no priced service" guard exists to prevent for the
    no-shipping case. This is the one that must be pinned."""
    project = AitoProject(
        description="Rien a imprimer",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_id="E1",
        quote_number="DEV26-9001",
        quote_sync_state="pending",
        shipping_island="rangiroa",
        shipping_service="tuamotu",
        shipping_first_name="Jean-Pierre",
        shipping_last_name="DUPONT",
        shipping_phone="+689-89645864",
        shipping_price=3200.0,
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Rien"))  # no cost fields set at all
    await db_session.commit()
    await _configure_zoho(db_session)
    await _seed_warm_shipping_catalogue(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [
                            {"line_item_id": "TASK1", "sku": "P3DSCAN", "item_order": 1},
                        ],
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == "Project has no priced service left; nothing was written to the quote"
    assert not any(method == "PUT" for method, _, _ in seen)


@pytest.mark.asyncio
async def test_create_refuses_a_labour_line_with_no_description(db_session):
    """The push guard's create-path half: a priced Main d'oeuvre line with no
    ``Info:`` text must block the POST entirely, not send a quote whose only
    labour line names nothing about the work."""
    project = AitoProject(
        description="Pose sur site",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client de passage",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Pose", maindoeuvre_cost=4000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    # Seeded the same way the positive neighbour below is: without these two
    # routes the orphan lookup's GET /estimates 404s before the guard is ever
    # reached, which would make the POST unreachable regardless of the guard
    # and leave the "nothing pushed" assertion below decorative.
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 4000,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == "Main d'oeuvre line has no description"
    assert not any(method == "POST" for method, _, _ in seen)


@pytest.mark.asyncio
async def test_update_refuses_a_labour_line_with_no_description(db_session):
    """The destructive half: the same guard on the update path. Without it, a
    labour line emptied of its description on a live quote would still be
    PUT to Books, overwriting the real line items with one that names
    nothing about the work — exactly what the no-priced-service update guard
    exists to prevent for the no-service case. This is the one that must be
    pinned, and it must also leave a ``sync.failed`` event for the card's
    history, same as that guard."""
    project = AitoProject(
        description="Pose sur site",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client de passage",
        quote_id="E1",
        quote_number="DEV26-9001",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Pose", maindoeuvre_cost=4000))
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        "line_items": [
                            {"line_item_id": "TASK1", "sku": "PM-CM-D", "item_order": 1},
                        ],
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "error"
    assert project.quote_sync_error == "Main d'oeuvre line has no description"
    assert not any(method == "PUT" for method, _, _ in seen)

    events = (await db_session.execute(select(AitoEvent).where(AitoEvent.project_id == project.id))).scalars().all()
    failed = [e for e in events if e.kind == "sync.failed"]
    assert failed
    assert failed[-1].detail["error"] == "Main d'oeuvre line has no description"


@pytest.mark.asyncio
async def test_filling_the_description_lets_a_labour_only_push_through(db_session):
    """The guard must not over-fire: a labour line with real text pushes
    normally, same as any other priced service."""
    project = AitoProject(
        description="Pose sur site",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client de passage",
        quote_sync_state="pending",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(
        AitoTask(
            project_id=project.id,
            position=0,
            title="Pose",
            maindoeuvre_cost=4000,
            maindoeuvre_description="Pose et reglage sur site",
        )
    )
    await db_session.commit()
    await _configure_zoho(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 4000,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert any(method == "POST" for method, _, _ in seen)


@pytest.mark.asyncio
async def test_create_with_a_priced_task_and_shipping_still_pushes_normally(db_session):
    """The guard must not over-fire: a project that genuinely has a priced
    service must still create its quote even though shipping is attached."""
    project = await _project_with_shipping_and_a_priced_task(db_session)
    await _configure_zoho(db_session)
    await _seed_warm_shipping_catalogue(db_session)

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 8200,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.quote_id == "E1"

    post = next(entry for entry in seen if entry[0] == "POST" and entry[1].endswith("/estimates"))
    assert len(post[2]["line_items"]) == 3  # the task's header row and line, plus the shipping line


@pytest.mark.asyncio
async def test_update_pushes_the_shipping_line_too_not_only_on_create(db_session):
    """Important 2: shipping must not silently vanish on every push after the
    first. ``_update_quote`` has its own ``build_line_items`` call site and
    needs its own ``shipping=`` argument threaded through, independently of
    ``_create_quote``'s — deleting it there breaks nothing any OTHER test
    catches, because every other shipping integration test here exercises a
    project with no ``quote_id`` (the create path only)."""
    project = AitoProject(
        description="Helice grise",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_id="E1",
        quote_number="DEV26-9001",
        quote_sync_state="pending",
        shipping_island="rangiroa",
        shipping_service="tuamotu",
        shipping_first_name="Jean-Pierre",
        shipping_last_name="DUPONT",
        shipping_phone="+689-89645864",
        shipping_price=3200.0,
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice grise", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)
    await _seed_warm_shipping_catalogue(db_session, item_id="SHIP-TUAMOTU")

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        # Already set: keeps the expiry-once guard from firing
                        # a second PUT this test is not about.
                        "expiry_date": "2026-08-13",
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "sent", "total": 8200}},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    put = next(entry for entry in seen if entry[0] == "PUT")
    shipping_lines = [line for line in put[2]["line_items"] if line.get("item_id") == "SHIP-TUAMOTU"]
    assert len(shipping_lines) == 1
    assert shipping_lines[0]["rate"] == 3200.0


@pytest.mark.asyncio
async def test_detaching_a_shipment_pushes_line_items_without_the_shipping_line(db_session):
    """CRITICAL 1, at the sync level: a project that HAD a shipment, then has
    ``shipping_island`` cleared (the operator pressed Retirer), must push a
    quote with NO shipping line — not an echo of the old one at the old
    price. Books already carries the line this project wrote on an earlier
    push (a recognised island), so the fix under test is that
    ``build_line_items`` drops it instead of echoing it back forever."""
    project = AitoProject(
        description="Helice grise",
        board_column="devis",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_id="E1",
        quote_number="DEV26-9001",
        quote_sync_state="pending",
        shipping_island=None,
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(AitoTask(project_id=project.id, position=0, title="Helice grise", scan_cost=5000))
    await db_session.commit()
    await _configure_zoho(db_session)
    await _seed_warm_shipping_catalogue(db_session, item_id="SHIP-TUAMOTU")

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "sent",
                        "invoiced_amount": 0,
                        "is_inclusive_tax": True,
                        # Already set: keeps the expiry-once guard from firing
                        # a second PUT this test is not about.
                        "expiry_date": "2026-08-13",
                        "line_items": [
                            {
                                "line_item_id": "L9",
                                "item_id": "SHIP-TUAMOTU",
                                "item_order": 2,
                                "rate": 3200.0,
                                "description": ("Nom: Jean-Pierre DUPONT\nTéléphone: +689-89645864\nÎle: Rangiroa"),
                            }
                        ],
                    }
                },
                ("PUT", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "sent", "total": 5000}},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    put = next(entry for entry in seen if entry[0] == "PUT")
    shipping_lines = [line for line in put[2]["line_items"] if line.get("item_id") == "SHIP-TUAMOTU"]
    assert shipping_lines == []
    echoed = [line for line in put[2]["line_items"] if line.get("line_item_id") == "L9"]
    assert echoed == [], "the old shipping line must be deleted, not echoed back"


@pytest.mark.asyncio
async def test_a_resolvable_shipping_service_reaches_books_with_the_right_item_and_description(db_session):
    """Important 3: nothing so far asserted that a RESOLVABLE shipping
    service actually reaches Books correctly — every other shipping
    integration test in this file is about the deferral. Pin the pushed
    line's content."""
    await _project_with_shipping_and_a_priced_task(db_session)
    await _configure_zoho(db_session)
    await _seed_warm_shipping_catalogue(db_session, item_id="SHIP-TUAMOTU")

    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates"): {"estimates": []},
                ("POST", "/estimates"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "date": "2026-07-29",
                        "status": "draft",
                        "total": 8200,
                        "last_modified_time": "2026-07-29T10:00:00-1000",
                        "is_inclusive_tax": True,
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    post = next(entry for entry in seen if entry[0] == "POST" and entry[1].endswith("/estimates"))
    shipping_line = next(line for line in post[2]["line_items"] if line.get("item_id") == "SHIP-TUAMOTU")
    assert shipping_line["rate"] == 3200.0
    assert shipping_line["quantity"] == 1
    assert "Jean-Pierre DUPONT" in shipping_line["description"]
    assert "Rangiroa" in shipping_line["description"]
    assert "header_name" not in shipping_line


# --- Edits reach Books on a debounced wake, not at the next 300s tick --------


def _always(value):
    """An async stand-in for the loop's gating coroutines, which this test
    neither drives nor cares about."""

    async def _call(*args, **kwargs):
        return value

    return _call


@pytest.mark.asyncio
async def test_an_edit_drains_on_the_debounce_not_the_interval(monkeypatch):
    """run_sync_loop must honour the card's edit window: one PENDING-only
    drain for a burst of edits, and not before the card has gone quiet. (The
    window's own rules — per card, restarted by each edit, bounded — are
    pinned in test_aito_push_schedule.py.)

    Driven against the loop's own collaborators rather than a database. Two
    reasons: the scheduling IS the change under test (which drain runs, and
    when), and a second test spinning a real run_sync_loop over the in-memory
    StaticPool engine risks poisoning the shared connection at teardown —
    the wake test now waits for the worker's sessions to close before
    cancelling for exactly that reason.
    """
    import asyncio
    import contextlib

    from backend.app.services import aito_push_schedule, aito_quote_sync

    drains: list[tuple[bool, float]] = []

    @contextlib.asynccontextmanager
    async def fake_session():
        yield None

    async def fake_run_sync_once(db, pending_only=False, fast_retry=False, attention_only=False):
        drains.append((pending_only, time.monotonic()))
        # What the real drain does with the windows it serves.
        aito_push_schedule.drop_due_except(time.monotonic(), set())
        return 0

    monkeypatch.setattr(aito_quote_sync, "async_session", fake_session)
    monkeypatch.setattr(aito_quote_sync, "run_sync_once", fake_run_sync_once)
    monkeypatch.setattr(aito_quote_sync, "sync_enabled", _always(True))
    monkeypatch.setattr(aito_quote_sync.zoho_service, "is_configured", _always(True))
    monkeypatch.setattr(aito_quote_sync, "sync_interval_seconds", _always(300))
    monkeypatch.setattr(aito_push_schedule, "EDIT_QUIET_SECONDS", 0.3)

    loop_task = asyncio.create_task(aito_quote_sync.run_sync_loop())
    try:
        # The startup full pass, which is not what this test is about.
        await asyncio.sleep(0.05)
        assert drains == [(False, drains[0][1])]

        # A burst of three edits to one card, well inside one window.
        opened = time.monotonic()
        aito_quote_sync.request_debounced_sync(7)
        await asyncio.sleep(0.05)
        aito_quote_sync.request_debounced_sync(7)
        aito_quote_sync.request_debounced_sync(7)

        # Still nothing: the window has not closed.
        await asyncio.sleep(0.05)
        assert len(drains) == 1

        for _ in range(100):
            await asyncio.sleep(0.02)
            if len(drains) > 1:
                break
        # Exactly one drain for the three edits, PENDING-only (a wake must
        # never reconcile the quoted-but-idle projects the interval budgets
        # for), and not before the window closed.
        assert len(drains) == 2
        pending_only, at = drains[1]
        assert pending_only is True
        assert at - opened >= 0.3
    finally:
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_the_sweep_adopts_the_estimates_current_total(db_session):
    """A price edited directly in Books must become visible to the board.

    `quote_total` used to be written only by `_apply_estimate`, which runs on
    a PUSH — so a quote edited in Books kept reporting whatever it totalled at
    the last push, indefinitely, for a project nobody edited again. The sweep
    already reads the estimate to reconcile its status; adopting the total
    from that same read costs no extra call.
    """
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    project.quote_total = 5000
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted", "total": 7200}},
                ("GET", "/estimates/E1/comments"): {"comments": []},
            }
        )
    )
    zoho_service.invalidate_token()

    await sync_project(db_session, project)

    assert project.quote_total == 7200


@pytest.mark.asyncio
async def test_the_sweep_leaves_the_total_alone_when_the_estimate_omits_it(db_session):
    """A response without a `total` is no evidence the quote is worth nothing.

    `_apply_estimate` can use `or 0` because it reads the response to a write
    it just made, where an absent total means "no lines yet". A sweep reads an
    estimate that already exists, so the same coercion would zero a real
    quote's total on any partial payload.
    """
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    project.quote_total = 5000
    await db_session.commit()
    await _configure_zoho(db_session)

    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {"estimate": {"estimate_id": "E1", "status": "accepted"}},
                ("GET", "/estimates/E1/comments"): {"comments": []},
            }
        )
    )
    zoho_service.invalidate_token()

    await sync_project(db_session, project)

    assert project.quote_total == 5000


# --- Retainer invoices are deposits, not invoices (2026-09-05) ---------------
#
# Books sets `is_transaction_created` the moment ANY transaction hangs off the
# estimate, and a retainer invoice (a deposit) is one. Observed in production:
# project 18's `sync.locked` landed 2026-07-31, the day RET-00268 was raised
# and weeks before its real invoice. A deposit is no reason the print weight
# cannot be corrected, so only a real invoice may lock.

_RETAINER = [
    {
        "retainerinvoice_id": "RI1",
        "retainerinvoice_number": "RET-00268",
        "status": "paid",
        "date": "2026-07-31",
        "balance": 0,
        "total": 28500,
    }
]


@pytest.mark.asyncio
async def test_retainer_only_estimate_is_not_locked_and_still_pushes(db_session):
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "accepted",
                        "is_transaction_created": True,
                        "invoiced_amount": 0,
                        "invoice_ids": [],
                        "retainerinvoices": _RETAINER,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
                ("PUT", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "estimate_number": "DEV26-9001",
                        "status": "accepted",
                        "total": 5000,
                        "last_modified_time": "2026-07-31T11:00:00-1000",
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.quote_invoiced is False
    assert any(entry[0] == "PUT" for entry in seen)


@pytest.mark.asyncio
async def test_sweep_does_not_lock_an_idle_quote_over_a_retainer(db_session):
    """The sweep's own catch-up branch shares the rule: an accepted quote that
    only gained a deposit since the last sync stays swept, not locked."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "accepted",
                        "is_transaction_created": True,
                        "invoiced_amount": 0,
                        "invoice_ids": [],
                        "retainerinvoices": _RETAINER,
                        "is_inclusive_tax": True,
                    }
                },
                ("GET", "/estimates/E1/comments"): {"comments": []},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.quote_invoiced is False


@pytest.mark.asyncio
async def test_real_invoice_beside_a_retainer_still_locks(db_session):
    """Regression guard for the rule above: `invoiced_amount` is 0 on every
    invoiced estimate Books actually returns (the figure lives in
    `uninvoiced_amount`), so the real-invoice signal is `invoice_ids` /
    status 'invoiced' -- and a deposit beside it must not un-lock anything."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "invoiced",
                        "is_transaction_created": True,
                        "invoiced_amount": 0,
                        "invoice_ids": ["INV1"],
                        "retainerinvoices": _RETAINER,
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert project.quote_invoiced is True
    assert not any(entry[0] == "PUT" for entry in seen)


@pytest.mark.asyncio
async def test_unexplained_transaction_flag_still_locks(db_session):
    """Fail closed: `is_transaction_created` with neither list explaining it
    is an unknown transaction type, and unknown means locked."""
    project = await _project_with_quote(db_session, scan_cost=5000)
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "accepted",
                        "is_transaction_created": True,
                        "invoiced_amount": 0,
                        "invoice_ids": [],
                        "retainerinvoices": [],
                        "is_inclusive_tax": True,
                        "line_items": [],
                    }
                },
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "locked"
    assert not any(entry[0] == "PUT" for entry in seen)


@pytest.mark.asyncio
async def test_still_selected_agrees_with_the_sweep_select_across_the_full_state_space(db_session):
    """T-022: ``_still_selected`` re-implements ``_sweep_predicate`` (the SQL
    ``run_sync_once`` selects with) in Python, by hand, and nothing enforced
    the two staying in agreement — a future edit to one (as already happened
    for T-010's terminal-card exclusion, added to both by hand) could
    silently drift from the other with no test failing.

    This exercises every combination of the five columns both predicates
    read — ``status``, ``quote_id`` presence, ``quote_sync_state``,
    ``board_column``, ``quote_status``, and ``quote_status_confirmed`` — and
    asserts the SQL SELECT (``_sweep_predicate``, the same expression
    ``run_sync_once`` uses when not ``pending_only``) picks exactly the ids
    ``_still_selected`` would also allow through its per-iteration re-check.

    One test inserting every row and asserting per-row (rather than one
    ``pytest.mark.parametrize`` case per combination) — parametrizing would
    rebuild the whole schema (every model in the app) once per case, which
    across ~400 cases dwarfs the couple of hundred milliseconds this single
    batched version costs.
    """
    statuses = ("active", "deleted")
    quote_ids = (None, "E1")
    quote_sync_states = ("pending", "idle", "error", "unmanaged", "locked")
    board_columns = ("devis", "done")
    quote_statuses = (None, "sent", "accepted", "declined", "expired")
    quote_status_confirmed_values = (False, True)

    combos = list(
        itertools.product(
            statuses,
            quote_ids,
            quote_sync_states,
            board_columns,
            quote_statuses,
            quote_status_confirmed_values,
        )
    )
    assert len(combos) == 400

    projects: list[AitoProject] = []
    for i, (status, quote_id, quote_sync_state, board_column, quote_status, quote_status_confirmed) in enumerate(
        combos
    ):
        project = AitoProject(
            description=f"T-022 parity case {i}",
            board_column=board_column,
            position=0,
            status=status,
            quote_id=quote_id,
            quote_sync_state=quote_sync_state,
            quote_status=quote_status,
            quote_status_confirmed=quote_status_confirmed,
        )
        db_session.add(project)
        projects.append(project)
    await db_session.commit()

    selected_ids = set((await db_session.execute(select(AitoProject.id).where(_sweep_predicate()))).scalars().all())

    mismatches = [
        (
            p.id,
            p.status,
            p.quote_id,
            p.quote_sync_state,
            p.board_column,
            p.quote_status,
            p.quote_status_confirmed,
            p.id in selected_ids,
            _still_selected(p),
        )
        for p in projects
        if (p.id in selected_ids) != _still_selected(p)
    ]
    assert not mismatches, (
        "SQL selection and _still_selected disagree for "
        f"{len(mismatches)}/{len(projects)} combinations "
        "(id, status, quote_id, quote_sync_state, board_column, quote_status, "
        f"quote_status_confirmed, sql_selected, still_selected): {mismatches}"
    )


_PAYMENTS = [
    {"payment_id": "P1", "amount": 10000, "unused_amount": 10000, "retainerinvoice_id": "RI1"},
    {"payment_id": "P2", "amount": 80000, "unused_amount": 0, "retainerinvoice_id": "RI2"},
    {"payment_id": "P3", "amount": 5700, "unused_amount": 700, "retainerinvoice_id": ""},
]


def _accepted_estimate_with_retainer() -> dict:
    return {
        "estimate": {
            "estimate_id": "E1",
            "customer_id": "C1",
            "status": "accepted",
            "is_transaction_created": True,
            "invoiced_amount": 0,
            "invoice_ids": [],
            "retainerinvoices": _RETAINER,
            "is_inclusive_tax": True,
        }
    }


@pytest.mark.asyncio
async def test_sweep_reads_the_customers_unspent_deposits_beside_the_estimates_retainers(db_session):
    """Two figures, two meanings. `retainer_paid_total` stays the estimate's
    own paid retainers (it drives auto-accept and the payment link, which
    are per-quote). `customer_credit_total` is what the customer still has
    on account across ALL their deposits — the panel's "deposit available",
    which drops the moment a payment is spent on any invoice."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _accepted_estimate_with_retainer(),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/customerpayments"): {"customerpayments": _PAYMENTS},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 28500.0
    assert project.customer_credit_total == 10700.0
    assert project.quote_sync_state == "idle"


@pytest.mark.asyncio
async def test_sync_project_remembers_the_estimates_retainer_numbers(db_session):
    """A deposit number a customer quotes back finds the card: the retainers
    attached to the estimate are stored for the board search on every sync,
    from the estimate read already in hand."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _accepted_estimate_with_retainer(),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/customerpayments"): {"customerpayments": _PAYMENTS},
            }
        )
    )
    zoho_service.invalidate_token()

    await sync_project(db_session, project)
    await db_session.refresh(project)

    assert "RET-00268" in document_numbers_of(project)


@pytest.mark.asyncio
async def test_sweep_asks_books_once_per_customer_per_tick(db_session):
    """Two projects of one customer, one payments read."""
    for _ in range(2):
        project = await _project_with_quote(db_session, impression_cost=1000)
        project.quote_status = "accepted"
        project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _accepted_estimate_with_retainer(),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/customerpayments"): {"customerpayments": _PAYMENTS},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 2
    assert [path for method, path, _ in seen if path.endswith("/customerpayments")] == ["/books/v3/customerpayments"]


@pytest.mark.asyncio
async def test_a_failed_deposit_read_leaves_the_figure_and_the_sync_alone(db_session):
    """No /customerpayments route: the read 404s. The estimate reconcile
    already succeeded, so the card stays idle and the stored figure is kept."""
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_status = "accepted"
    project.quote_sync_state = "idle"
    project.customer_credit_total = 4200.0
    await db_session.commit()
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _accepted_estimate_with_retainer(),
                ("GET", "/estimates/E1/comments"): {"comments": []},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_sync_state == "idle"
    assert project.customer_credit_total == 4200.0


# --- Deposits taken at the counter (T-010, loop-20) --------------------------
#
# A retainer invoice is a CUSTOMER document. Books lists it under the estimate
# only when it was raised from the estimate, so a deposit taken at the counter
# (aito_manual_payments) or booked by Heimdall for a paid link — both carry the
# quote number in `reference_number` and nothing else — is invisible to
# `_paid_retainer_total`. Trigger B folds those in, by the sweep's own
# reference rule, so a paid deposit stops the link, the tracking page's pay
# button and the panel's "due" figure, and accepts the quote.


def _quoted_estimate(total: int = 50000, retainers: list[dict] | None = None) -> dict:
    return {
        "estimate": {
            "estimate_id": "E1",
            "customer_id": "C1",
            "status": "sent",
            "total": total,
            "is_inclusive_tax": True,
            "retainerinvoices": retainers or [],
        }
    }


def _counter_retainer(**over) -> dict:
    row = {
        "retainerinvoice_id": "RI9",
        "retainerinvoice_number": "RET26-00295",
        "status": "paid",
        "reference_number": "DEV26-9001",
        "total": 50000,
    }
    row.update(over)
    return row


async def _quoted_project(db) -> AitoProject:
    project = await _project_with_quote(db, impression_cost=1000)
    project.quote_status = "sent"
    project.quote_sync_state = "idle"
    await db.commit()
    return project


def _retainer_reads(seen: list) -> list[str]:
    return [path for _method, path, _body in seen if path.endswith("/retainerinvoices")]


@pytest.mark.asyncio
async def test_counter_deposit_counts_towards_the_required_amount_and_accepts(db_session):
    """The quote's deposit was paid in cash: Books holds a paid retainer
    referencing DEV26-9001 that the estimate does not list. It covers the
    required amount, so the card accepts instead of still asking to be paid."""
    project = await _quoted_project(db_session)
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _quoted_estimate(),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/retainerinvoices"): {"retainerinvoices": [_counter_retainer()]},
                ("GET", "/customerpayments"): {"customerpayments": []},
                ("POST", "/estimates/E1/status/accepted"): {"code": 0},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 50000.0
    assert project.quote_status == "accepted"
    assert project.quote_sync_state == "idle"


@pytest.mark.asyncio
async def test_a_retainer_for_another_job_is_not_this_quotes_deposit(db_session):
    """Per-quote, not per-customer: an advance referencing a sibling quote
    (or nothing at all) leaves this card's deposit unpaid."""
    project = await _quoted_project(db_session)
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _quoted_estimate(),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/retainerinvoices"): {
                    "retainerinvoices": [
                        _counter_retainer(retainerinvoice_id="RI7", reference_number="DEV26-8000"),
                        _counter_retainer(retainerinvoice_id="RI8", reference_number=""),
                    ]
                },
                ("GET", "/customerpayments"): {"customerpayments": []},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 0.0
    assert project.quote_status == "sent"


@pytest.mark.asyncio
async def test_an_unpaid_referenced_retainer_is_not_money(db_session):
    """A retainer raised for this quote but not yet paid is an invitation to
    pay, exactly like the online link — it must not accept anything."""
    project = await _quoted_project(db_session)
    await _configure_zoho(db_session)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _quoted_estimate(),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/retainerinvoices"): {
                    "retainerinvoices": [
                        _counter_retainer(retainerinvoice_id="RI5", status="draft"),
                        _counter_retainer(retainerinvoice_id="RI6", status="sent"),
                    ]
                },
                ("GET", "/customerpayments"): {"customerpayments": []},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 0.0
    assert project.quote_status == "sent"


@pytest.mark.asyncio
async def test_a_retainer_both_attached_and_referenced_is_counted_once(db_session):
    """A deposit raised FROM the quote in Books appears in both lists. Counting
    it twice would accept a quote on half its deposit."""
    project = await _quoted_project(db_session)
    await _configure_zoho(db_session)
    attached = {"retainerinvoice_id": "RI9", "status": "paid", "total": 20000}
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _quoted_estimate(retainers=[attached]),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/retainerinvoices"): {"retainerinvoices": [_counter_retainer(total=20000)]},
                ("GET", "/customerpayments"): {"customerpayments": []},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 20000.0
    assert project.quote_status == "sent"


@pytest.mark.asyncio
async def test_a_counter_deposit_tops_up_the_estimates_own_retainers(db_session):
    """Both halves count: 10 000 raised from the quote plus 40 000 taken at
    the counter cover the 50 000 the quote asks for."""
    project = await _quoted_project(db_session)
    await _configure_zoho(db_session)
    attached = {"retainerinvoice_id": "RI1", "status": "paid", "total": 10000}
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _quoted_estimate(retainers=[attached]),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/retainerinvoices"): {"retainerinvoices": [_counter_retainer(total=40000)]},
                ("GET", "/customerpayments"): {"customerpayments": []},
                ("POST", "/estimates/E1/status/accepted"): {"code": 0},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 50000.0
    assert project.quote_status == "accepted"


@pytest.mark.asyncio
async def test_a_failed_retainer_listing_leaves_the_estimates_own_figure(db_session):
    """No /retainerinvoices route: the listing 404s. The reconcile already
    succeeded, so the tick keeps the estimate-attached total and the card
    stays idle rather than flipping to a sync error."""
    project = await _quoted_project(db_session)
    await _configure_zoho(db_session)
    attached = {"retainerinvoice_id": "RI1", "status": "paid", "total": 10000}
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _quoted_estimate(retainers=[attached]),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/customerpayments"): {"customerpayments": []},
            }
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 10000.0
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_error is None
    assert project.quote_status == "sent"


@pytest.mark.asyncio
async def test_no_retainer_listing_when_there_is_nothing_to_look_for(db_session):
    """Budget: the call is skipped when the quote asks for nothing (no total
    yet) — there is no threshold for a deposit to reach."""
    project = await _quoted_project(db_session)
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "customer_id": "C1",
                        "status": "sent",
                        "is_inclusive_tax": True,
                        "retainerinvoices": [],
                    }
                },
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/retainerinvoices"): {"retainerinvoices": [_counter_retainer()]},
                ("GET", "/customerpayments"): {"customerpayments": []},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.quote_total is None
    assert _retainer_reads(seen) == []


@pytest.mark.asyncio
async def test_no_retainer_listing_when_the_estimates_own_retainers_already_cover_it(db_session):
    """Budget: the estimate already says the deposit is paid, so nothing a
    listing could add would change the answer."""
    project = await _quoted_project(db_session)
    await _configure_zoho(db_session)
    seen: list = []
    attached = {"retainerinvoice_id": "RI1", "status": "paid", "total": 50000}
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _quoted_estimate(retainers=[attached]),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/retainerinvoices"): {"retainerinvoices": [_counter_retainer()]},
                ("GET", "/customerpayments"): {"customerpayments": []},
                ("POST", "/estimates/E1/status/accepted"): {"code": 0},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 50000.0
    assert project.quote_status == "accepted"
    assert _retainer_reads(seen) == []


@pytest.mark.asyncio
async def test_the_retainer_listing_is_asked_once_per_customer_per_tick(db_session):
    """Two projects of one customer, one retainer read — the same per-tick
    memo the customer-credit read uses."""
    for _ in range(2):
        project = await _project_with_quote(db_session, impression_cost=1000)
        project.quote_status = "sent"
        project.quote_sync_state = "idle"
    await db_session.commit()
    await _configure_zoho(db_session)
    seen: list = []
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): _quoted_estimate(),
                ("GET", "/estimates/E1/comments"): {"comments": []},
                ("GET", "/retainerinvoices"): {"retainerinvoices": []},
                ("GET", "/customerpayments"): {"customerpayments": []},
            },
            seen,
        )
    )
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 2
    assert _retainer_reads(seen) == ["/books/v3/retainerinvoices"]


@pytest.mark.asyncio
async def test_a_rate_limited_retainer_listing_defers_the_tick(db_session):
    """A 429 on the side read is not swallowed: it is the sweep's own signal
    to stand down, exactly as it is out of the customer-credit read. The card
    keeps its stored deposit figure, spends no retry budget and shows no
    error, the throttle is armed from THAT 429, and the tick stops before the
    next project. T-046 (user-approved 2026-09-26): the customer-credit
    figure beside it is still refreshed that tick instead of staying stale."""
    from backend.app.services import aito_quote_sync

    project = await _quoted_project(db_session)
    project.retainer_paid_total = 7000.0
    project.customer_credit_total = 3000.0
    sibling = await _quoted_project(db_session)
    await db_session.commit()
    await _configure_zoho(db_session)
    seen: list = []
    routes = {
        ("GET", "/estimates/E1"): _quoted_estimate(),
        ("GET", "/estimates/E1/comments"): {"comments": []},
        ("GET", "/customerpayments"): {"customerpayments": [{"payment_id": "P1", "unused_amount": 12000}]},
    }
    inner = zoho_handler(routes, seen)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/retainerinvoices"):
            seen.append((request.method, request.url.path, None))
            return httpx.Response(429, json={"message": "Rate limited"}, headers={"Retry-After": "30"})
        return inner(request)

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    await db_session.refresh(sibling)
    assert project.retainer_paid_total == 7000.0
    assert project.customer_credit_total == 12000.0
    assert project.quote_status == "sent"
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_error is None
    assert project.quote_sync_failures == 0
    remaining = aito_quote_sync._throttled_until - time.monotonic()
    assert 0 < remaining <= 30
    # The stand-down: the sibling was never reconciled this tick.
    assert sibling.customer_credit_total != 12000.0
    assert _retainer_reads(seen) == ["/books/v3/retainerinvoices"]


@pytest.mark.asyncio
async def test_a_retainer_429_keeps_the_stored_deposit_but_refreshes_the_credit(db_session):
    """T-046: the attached-only figure computed before the throttled listing
    is NOT written over the stored `retainer_paid_total` (it would under-count
    a counter deposit), while the customer's credit read still lands."""
    project = await _quoted_project(db_session)
    project.retainer_paid_total = 50000.0
    project.customer_credit_total = None
    await db_session.commit()
    await _configure_zoho(db_session)
    attached = {"retainerinvoice_id": "RI1", "status": "paid", "total": 10000}
    routes = {
        ("GET", "/estimates/E1"): _quoted_estimate(retainers=[attached]),
        ("GET", "/estimates/E1/comments"): {"comments": []},
        ("GET", "/customerpayments"): {"customerpayments": [{"payment_id": "P1", "unused_amount": 700}]},
    }
    inner = zoho_handler(routes)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/retainerinvoices"):
            return httpx.Response(429, json={"message": "Rate limited"})
        return inner(request)

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 50000.0
    assert project.customer_credit_total == 700.0
    assert project.quote_status == "sent"
    assert project.quote_sync_failures == 0
    assert project.quote_sync_error is None


@pytest.mark.asyncio
async def test_a_retainer_429_and_a_credit_429_keep_both_figures_and_report_the_first(db_session):
    """Both side reads throttled: both stored figures stay, the tick still
    stands down without spending budget, and the throttle window is the one
    the retainer listing's 429 asked for (the first one raised, as before)."""
    from backend.app.services import aito_quote_sync

    project = await _quoted_project(db_session)
    project.retainer_paid_total = 7000.0
    project.customer_credit_total = 3000.0
    await db_session.commit()
    await _configure_zoho(db_session)
    inner = zoho_handler(
        {
            ("GET", "/estimates/E1"): _quoted_estimate(),
            ("GET", "/estimates/E1/comments"): {"comments": []},
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/retainerinvoices"):
            return httpx.Response(429, json={"message": "Rate limited"}, headers={"Retry-After": "30"})
        if request.url.path.endswith("/customerpayments"):
            return httpx.Response(429, json={"message": "Rate limited"}, headers={"Retry-After": "900"})
        return inner(request)

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 7000.0
    assert project.customer_credit_total == 3000.0
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_error is None
    assert project.quote_sync_failures == 0
    remaining = aito_quote_sync._throttled_until - time.monotonic()
    assert 0 < remaining <= 30


@pytest.mark.asyncio
async def test_a_credit_429_alone_still_defers_the_tick(db_session):
    """Unchanged by T-046: with the retainer listing answering fine, a 429 on
    the customer-credit read still escapes and stands the tick down — the
    fresh deposit figure computed just before it is kept, the stored credit
    figure is left alone, and no retry budget is spent."""
    from backend.app.services import aito_quote_sync

    project = await _quoted_project(db_session)
    project.retainer_paid_total = 0.0
    project.customer_credit_total = 3000.0
    await db_session.commit()
    await _configure_zoho(db_session)
    inner = zoho_handler(
        {
            ("GET", "/estimates/E1"): _quoted_estimate(),
            ("GET", "/estimates/E1/comments"): {"comments": []},
            ("GET", "/retainerinvoices"): {"retainerinvoices": [_counter_retainer(total=20000)]},
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/customerpayments"):
            return httpx.Response(429, json={"message": "Rate limited"}, headers={"Retry-After": "30"})
        return inner(request)

    zoho_service.transport = httpx.MockTransport(handler)
    zoho_service.invalidate_token()

    assert await run_sync_once(db_session) == 1
    await db_session.refresh(project)
    assert project.retainer_paid_total == 20000.0
    assert project.customer_credit_total == 3000.0
    assert project.quote_status == "sent"
    assert project.quote_sync_state == "idle"
    assert project.quote_sync_error is None
    assert project.quote_sync_failures == 0
    assert aito_quote_sync._throttled_until is not None


@pytest.mark.asyncio
async def test_the_retainer_listing_is_refused_without_a_customer_id(db_session):
    """Books reads an empty `customer_id` filter as NO filter and answers with
    the whole org's retainers — refused before any call, same as the payments
    read. No transport is installed, so a call here would raise."""
    assert await _customer_retainers(db_session, "") is None


def test_a_malformed_retainer_total_reads_as_zero_not_a_crash():
    """Same tolerance as `_paid_retainer_total`: one odd row from Books must
    not blank the deposits beside it."""
    rows = [
        {"retainerinvoice_id": "RI1", "status": "paid", "reference_number": "DEV26-9001", "total": "nonsense"},
        {"retainerinvoice_id": "RI2", "status": "paid", "reference_number": "DEV26-9001", "total": 3000},
    ]
    assert _referenced_retainer_total({"retainerinvoices": []}, rows, "DEV26-9001") == 3000.0


def test_the_reference_match_ignores_case_and_surrounding_space():
    """The sweep's own rule (`_same_reference`), reused rather than re-read:
    an operator typing the quote number by hand still matches."""
    rows = [{"retainerinvoice_id": "RI1", "status": "paid", "reference_number": " dev26-9001 ", "total": 500}]
    assert _referenced_retainer_total({}, rows, "DEV26-9001") == 500.0
    assert _referenced_retainer_total({}, rows, None) == 0.0


@pytest.mark.asyncio
async def test_the_sweeps_commit_drains_the_inbox_rows_its_mirror_wrote(db_session, monkeypatch):
    """A client acceptance mirrored from Books comments becomes an inbox row
    for the card's watcher, and the worker's per-project commit pushes it."""
    from backend.app.models.notification_inbox import AitoWatch, Notification
    from backend.app.services import inbox
    from backend.tests.unit.test_inbox_service import _user

    alice = await _user(db_session, "alice")
    alice_id = alice.id
    project = await _project_with_quote(db_session, impression_cost=1000)
    project.quote_sync_state = "idle"
    project.quote_status = "sent"
    db_session.add(AitoWatch(user_id=alice_id, project_id=project.id, kinds_json=None, created_at=datetime(2026, 1, 1)))
    await db_session.commit()
    await _configure_zoho(db_session)
    pushes: list[int] = []

    async def fake_broadcast_to_user(user_id, message):
        pushes.append(user_id)

    monkeypatch.setattr(inbox.ws_manager, "broadcast_to_user", fake_broadcast_to_user)
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {
                        "estimate_id": "E1",
                        "status": "accepted",
                        "customer_id": "C1",
                        "is_transaction_created": False,
                        "invoiced_amount": 0,
                    }
                },
                ("GET", "/estimates/E1/comments"): {
                    "comments": [
                        {
                            "comment_id": "c-acc",
                            "description": "Devis accepté à l'aide du lien public",
                            "comment_type": "system",
                            "date": "2026-07-28",
                            "time": "01:02",
                        }
                    ]
                },
            }
        )
    )
    zoho_service.invalidate_token()
    try:
        await run_sync_once(db_session)
    finally:
        zoho_service.transport = None

    rows = list((await db_session.execute(select(Notification))).scalars())
    assert [(r.user_id, r.kind) for r in rows] == [(alice_id, "aito.quote_accepted")]
    assert pushes == [alice_id]


@pytest.mark.asyncio
async def test_a_restore_committed_during_the_decline_call_is_not_settled_idle(db_session, monkeypatch):
    """The restore left the card pending and bumped the marker: writing 'idle' over it would leave an active card
    on a declined quote with nothing to push it back."""
    project = await _project_with_quote(db_session, scan_cost=1)
    await _configure_zoho(db_session)
    project.status = "deleted"
    project.quote_sync_state = "pending"
    await db_session.commit()
    zoho_service.transport = httpx.MockTransport(
        zoho_handler(
            {
                ("GET", "/estimates/E1"): {
                    "estimate": {"estimate_id": "E1", "status": "sent", "invoiced_amount": 0, "line_items": []}
                },
            },
            [],
        )
    )
    zoho_service.invalidate_token()

    async def decline_while_a_restore_lands(db, estimate_id, target, current=None):
        _bump_requeue_marker(project.id)  # what restore_project does right after its commit

    monkeypatch.setattr(zoho_service, "advance_estimate_status", decline_while_a_restore_lands)

    await run_sync_once(db_session)
    await db_session.refresh(project)
    assert project.quote_sync_state == "pending"
