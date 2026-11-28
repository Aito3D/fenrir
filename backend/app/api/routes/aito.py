"""Aito production board: DB-backed Kanban with soft delete."""

import asyncio
import contextlib
import ipaddress
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Literal, cast

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes import auth as auth_routes
from backend.app.api.routes.auth import _get_client_ip
from backend.app.api.routes.project_files import content_length_capped_route
from backend.app.core import database as core_database
from backend.app.core.auth import (
    RequireAdminIfAuthEnabled,
    RequirePermissionIfAuthEnabled,
    require_any_permission_if_auth_enabled,
)
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.core.websocket import ws_manager
from backend.app.models.aito_event import AitoEvent
from backend.app.models.aito_project import AitoProject
from backend.app.models.aito_task import AitoTask
from backend.app.models.aito_task_delivery import AitoTaskDelivery
from backend.app.models.aito_tracking_view import AitoTrackingView
from backend.app.models.notification_inbox import AitoWatch
from backend.app.models.user import User
from backend.app.schemas.aito import (
    AitoApplyDepositRequest,
    AitoClientEdit,
    AitoClientHistoryResponse,
    AitoClientQuoteRatingResponse,
    AitoClientRatingResponse,
    AitoClientTransfer,
    AitoContactedUpdate,
    AitoDepositCredit,
    AitoDueDateUpdate,
    AitoEventPage,
    AitoEventResponse,
    AitoFlagUpdate,
    AitoForceSyncReport,
    AitoForceSyncStep,
    AitoInvoiceCreatedResponse,
    AitoInvoiceDepositsInvoice,
    AitoInvoiceDepositsResponse,
    AitoInvoiceEmailContent,
    AitoInvoiceEmailRequest,
    AitoInvoicePreview,
    AitoInvoiceResponse,
    AitoMergeRequest,
    AitoNoteCreate,
    AitoPaymentLinkView,
    AitoPickupMessageResponse,
    AitoPriority,
    AitoPriorityUpdate,
    AitoProjectCreate,
    AitoProjectImport,
    AitoProjectMove,
    AitoProjectResponse,
    AitoProjectUpdate,
    AitoProofreadRequest,
    AitoProofreadResponse,
    AitoQuoteEmailContent,
    AitoQuoteEmailRecipient,
    AitoQuoteEmailRequest,
    AitoQuoteEmailResponse,
    AitoQuoteStatusResponse,
    AitoQuoteStatusUpdate,
    AitoRetainerApplied,
    AitoRetainerEmailContent,
    AitoRetainerEmailRequest,
    AitoRetainerInvoiceResponse,
    AitoRetainerPreview,
    AitoShippingIsland,
    AitoShippingService,
    AitoShippingServicesResponse,
    AitoStatsResponse,
    AitoSummarizeRequest,
    AitoSummarizeResponse,
    AitoTaskBase,
    AitoTaskCreate,
    AitoTaskReorder,
    AitoTaskResponse,
    AitoTaskStepsResponse,
    AitoTaskTransfer,
    AitoTaskTransferResponse,
    AitoTaskUpdate,
    AitoTax,
    AitoTaxesResponse,
    AitoTaxUpdate,
    AitoTerminalPaymentView,
    AitoTrackingCodeResponse,
    AitoTrackingLinkResponse,
    AitoTrackingResponse,
    AitoTrackingViewsResponse,
    AitoWatchResponse,
    AitoWatchUpdate,
)
from backend.app.services import (
    aito_payment_links,
    aito_quote_sync,
    aito_tax,
    aito_tracking as tracking_service,
    order_board_tracking,
    project_print_trace,
)
from backend.app.services.aito_board_rules import AWAY_STATUSES, SERVICES, TaskSummary, evaluate, summarise
from backend.app.services.aito_client_history import compute_client_history
from backend.app.services.aito_client_rating import read_client_rating
from backend.app.services.aito_customer_credit import read_customer_credit
from backend.app.services.aito_deposit_apply import (
    DepositAmountTooHigh,
    DepositAmountTooSmall,
    DepositNotFound,
    DepositOutcomeUnknown,
    apply_deposit,
    project_deposits,
)
from backend.app.services.aito_events import contact_mark_kind, diff_fields, kinds_for_depth, record, utc_now_naive
from backend.app.services.aito_force_sync import quote_snapshot, run_force_sync
from backend.app.services.aito_invoice_create import (
    apply_retainers,
    build_invoice_payload,
    plan_invoice,
    share_out,
)
from backend.app.services.aito_invoice_sweep import record_deposit_application, record_deposit_refusal
from backend.app.services.aito_payment_links import current_link, current_links, link_view, reconcile_payment_links
from backend.app.services.aito_quote_import import build_preview
from backend.app.services.aito_quote_rating import read_client_quote_rating
from backend.app.services.aito_quote_status import adopt_quote_status, apply_quote_decision, push_quote_status
from backend.app.services.aito_quote_sync import (
    _bump_requeue_marker,
    request_debounced_sync,
    request_immediate_sync,
)
from backend.app.services.aito_retainers import list_project_retainers
from backend.app.services.aito_search import document_numbers_of, remember_document_numbers, task_search_text
from backend.app.services.aito_send_guard import DuplicateSendGuard
from backend.app.services.aito_shipping import (
    SERVICE_LABELS,
    grouped_islands,
    service_for_island,
)
from backend.app.services.aito_stats import (
    MAX_STATS_DATE,
    MAX_STATS_SPAN_DAYS,
    MIN_STATS_DATE,
    compute_aito_stats,
)
from backend.app.services.aito_terminal_payments import (
    current_terminal_payment,
    current_terminal_payments,
    terminal_view,
)
from backend.app.services.aito_tracking import (
    build_tracking_url,
    compute_tracking,
    external_url as tracking_external_url,
    mint_unique_token,
    normalize_token,
    shop_opening_hours,
    with_opening_hours_sms,
    with_tracking_sms,
)
from backend.app.services.inbox import (
    KINDS as INBOX_KINDS,
    auto_watch,
    broadcast_pending,
    effective_watch_kinds,
    preferences_for,
)
from backend.app.services.openrouter import (
    OpenRouterNotConfiguredError,
    OpenRouterUpstreamError,
    pickup_message,
    proofread_text,
    summarize_tasks,
)
from backend.app.services.revenue.dates import org_today
from backend.app.services.zoho import (
    ZohoNotConfiguredError,
    ZohoNotFound,
    ZohoRateLimited,
    ZohoRequestRejected,
    ZohoUnreachable,
    ZohoUpstreamError,
    normalize_display_name,
    zoho_service,
)
from backend.app.utils.http import build_content_disposition

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/aito", tags=["aito"])

# Deliberately stricter than the client's own ClientDraft.formatPhone, which
# will happily emit something as short as +689-123: this is the API boundary
# that has to hold, not the form, so it requires 4+ national digits rather
# than merely matching the country-code-dash shape formatPhone produces.
_SHIPPING_PHONE_RE = re.compile(r"^\+\d{1,4}-\d{4,14}$")

# quote_number is client-supplied (schemas.aito, max_length=50, no pattern) and
# flows straight into a Content-Disposition filename in get_quote_pdf. ASCII
# control characters survive build_content_disposition's own stripping (it only
# drops non-ASCII, quotes, and backslashes). A handful of them (CR, LF, and a
# few other C0 controls) make h11 refuse to send the response at all, so for
# those this guard turns an aborted response into a normal one. The rest
# (TAB, ESC, DEL, and most of the remaining C0 range) are accepted by h11 as-is
# today, so for those this guard changes a working response's filename instead
# — see BASELINE-CHANGELOG.md for the full split and why stripping all of them
# is still correct either way.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# T-024: the shape a Books contact id may have before the rating route will
# spend a Books call (and a permanent cache row) on it. Real Zoho ids are
# ~17-digit decimal strings, but the test fixtures — and any id this shop
# ever typed by hand — use short tokens like "C1", so the guard is the
# conservative superset rather than digits-only: an ASCII token no longer
# than the cache column's String(50). Anything else cannot be a Books id, so
# asking Books about it is pure amplification.
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,50}$")


_SHIPPING_COLUMNS = (
    "shipping_island",
    "shipping_service",
    "shipping_first_name",
    "shipping_last_name",
    "shipping_phone",
    "shipping_price",
)

# The columns where the work itself is over: Finish (done, awaiting the
# client) and Done (archived). ONE set, three consumers — the contacted
# route's guard, the auto-clear in `_apply_rules`, and the Finish -> Done
# gate — because "which columns count as finished" open-coded at each site is
# how they start disagreeing. Mirrored in frontend/src/utils/aitoBoard.ts as
# `isFinished`.
_FINISHED_COLUMNS: frozenset[str] = frozenset({"finish", "done"})

# kind -> event, spelled out rather than f-string-built, so every kind in
# services/aito_events.KINDS stays greppable from its call site.
_FLAG_SET_EVENT: dict[str, str] = {
    "urgent": "project.urgent.set",
    "sav": "project.sav.set",
    "pause": "project.pause.set",
    "fiverr": "project.fiverr.set",
}
_FLAG_CLEARED_EVENT: dict[str, str] = {
    "urgent": "project.urgent.cleared",
    "sav": "project.sav.cleared",
    "pause": "project.pause.cleared",
    "fiverr": "project.fiverr.cleared",
}

# Display rank for the board. Urgent and SAV mean "look at this" and rise;
# pause and fiverr mean the opposite and sink — a card on standby for a
# Fiverr operator's part is one nobody here can act on either; unflagged sits
# between them. Stored `position` breaks ties inside each tier, exactly as
# before.
#
# ONE dict, three consumers — the SQL `case` below, the Python sort in the
# reorder handler, and (mirrored) `flagRank` in frontend/src/utils/aitoBoard.ts.
# Open-coding the comparison at each site is how the board starts saying one
# thing in SQL and another in the client.
_FLAG_RANK: dict[str, int] = {"urgent": 0, "sav": 0, "pause": 2, "fiverr": 2}
_UNFLAGGED_RANK = 1


async def _next_task_position(db: AsyncSession, project_id: int) -> int:
    highest = await db.scalar(select(func.max(AitoTask.position)).where(AitoTask.project_id == project_id))
    return (highest + 1) if highest is not None else 0


def _flag_rank(flag: str | None) -> int:
    """Rank for the Python-side sort. An unrecognised value ranks as
    unflagged rather than raising: this runs on a drag, and a row written by
    a newer version of the app must not make the board un-draggable."""
    return _UNFLAGGED_RANK if flag is None else _FLAG_RANK.get(flag, _UNFLAGGED_RANK)


def _today_iso() -> str:
    """Today's calendar date at the shop, ISO. A function (not a constant)
    so tests can pin it and so a long-running process never freezes 'today'."""
    return org_today()


def _overdue_rank(due_date: str | None, column: str, today: str) -> int:
    """0 when the promise is already broken, else 1. Strictly before today —
    a card due today is not late — and never in a finished column, where
    the card paints no badge either. Mirrors `overdueRank` in
    frontend/src/utils/aitoBoard.ts."""
    if due_date is None or column in _FINISHED_COLUMNS:
        return 1
    return 0 if due_date < today else 1


def _overdue_order(today: str):
    """SQL twin of `_overdue_rank`. Built per request because `today` moves."""
    return case(
        (
            and_(
                AitoProject.due_date.is_not(None),
                AitoProject.due_date < today,
                AitoProject.board_column.not_in(_FINISHED_COLUMNS),
            ),
            0,
        ),
        else_=1,
    )


# NULL compares as NULL (never True) in SQL, so an unflagged row falls
# through to `else_` and lands on _UNFLAGGED_RANK — same as _flag_rank.
_FLAG_ORDER = case(
    *[(AitoProject.flag == name, rank) for name, rank in _FLAG_RANK.items()],
    else_=_UNFLAGGED_RANK,
)


def _mentions_shipping(fields: dict) -> bool:
    """True when the payload touches at least one shipping column.

    Guards the ``get_shipping_catalogue`` RATE lookup that feeds
    ``_validated_shipping``: that call is a genuine Zoho fetch (unlike
    ``_shipping_names``'s cache-only read), so an ordinary edit that never
    mentions shipping — a description tweak, a client change — must not pay
    for it. ``_validated_shipping`` itself would no-op on such a payload
    (``supplied`` comes up empty), but only after the caller already paid for
    the catalogue read.
    """
    return any(key in fields for key in _SHIPPING_COLUMNS)


async def _tasks_by_project(db: AsyncSession, project_ids: list[int]) -> dict[int, list[AitoTask]]:
    """Every task row for the given projects, in ONE query, grouped by project.

    Replaces a hand-written GROUP BY that computed count, total, services and
    pending in SQL — a second definition of rules that already existed in
    aito_board_rules. Same query count, and 250-odd rows for a full board is
    not a volume worth a duplicate implementation.

    Projects with no tasks are absent from the result; callers pass `()` to
    `summarise`, which yields `TaskSummary()`.
    """
    if not project_ids:
        return {}
    stmt = select(AitoTask).where(AitoTask.project_id.in_(project_ids)).order_by(AitoTask.position, AitoTask.id)
    grouped: dict[int, list[AitoTask]] = {}
    for row in (await db.execute(stmt)).scalars().all():
        grouped.setdefault(row.project_id, []).append(row)
    return grouped


async def _summary_for(db: AsyncSession, project_id: int) -> TaskSummary:
    """`summarise` over one project's tasks. The single-project shape every
    handler that returns one card needs."""
    return summarise((await _tasks_by_project(db, [project_id])).get(project_id, ()))


def _validated_shipping(
    fields: dict, rates: dict[str, float | None], current: AitoProject | None = None
) -> dict | None:
    """The six shipping columns to write, or None when nothing was supplied.

    Returns every one of the six, so a caller can `setattr` them wholesale and
    never leave two of them disagreeing.

    Consistency is checked on the MERGED row, not on the payload — the same
    rule the client_id/client_name check in `update_project` follows, and for
    the same reason. On a PATCH, `current` is the stored project, so
    correcting one field of an existing shipment works without resending the
    other three; on a create there is nothing to merge with and a partial
    payload is a 422.

    An explicit `shipping_island: null` returns all six as None — the
    documented way to detach a shipment. A whitespace-only island (`"   "`),
    by contrast, is NOT treated as a detach — it is a 422, the same as a
    blank first name, last name or phone — so a client bug that trims an
    island down to nothing does not silently drop a shipment. `shipping_service`
    is derived from the island here and is never read from `fields`.

    Changing the island ALONE re-derives `shipping_service` from it, but
    KEEPS the stored `shipping_price` — the price is frozen at attach time,
    not re-looked-up on every edit. A caller that changes a shipment's island
    to a DIFFERENT service must resend `shipping_price` in the same request,
    or the shipment keeps billing the previous service's rate under the new
    service's name.
    """
    supplied = {key: fields[key] for key in fields if key in _SHIPPING_COLUMNS}
    if not supplied:
        return None

    def merged(key: str):
        if key in supplied:
            return supplied[key]
        return getattr(current, key, None) if current is not None else None

    raw_island = merged("shipping_island")
    if raw_island is not None and not raw_island.strip():
        # Distinguished from the None case below: an explicit blank string is
        # a client bug (or a UI regression) trying to clear the field, not
        # the documented way to detach a shipment — that is a literal null.
        raise HTTPException(status_code=422, detail="shipping_island must not be blank")
    island = (raw_island or "").strip()
    if not island:
        # Either an explicit detach (raw_island is None because the payload
        # sent shipping_island: null), or a field sent for a project that has
        # no shipment to correct (raw_island is None because neither the
        # payload nor `current` ever set one). Both end with all six
        # cleared, which is the right answer for the first and harmless for
        # the second: there was nothing there to lose.
        return dict.fromkeys(_SHIPPING_COLUMNS)

    service = service_for_island(island)
    if service is None:
        raise HTTPException(status_code=422, detail=f"Unknown shipping island {island!r}")

    first_name = (merged("shipping_first_name") or "").strip()
    last_name = (merged("shipping_last_name") or "").strip()
    phone = (merged("shipping_phone") or "").strip()
    if not first_name or not last_name or not phone:
        raise HTTPException(status_code=422, detail="Shipping needs a first name, a last name and a phone")
    if not _SHIPPING_PHONE_RE.match(phone):
        raise HTTPException(status_code=422, detail="shipping_phone must look like +689-89645864")

    price = merged("shipping_price")
    if price is None:
        price = rates.get(service)
    if price is None:
        raise HTTPException(status_code=422, detail="No rate is known for this service — supply shipping_price")

    return {
        "shipping_island": island,
        # Derived, never taken from the payload.
        "shipping_service": service,
        "shipping_first_name": first_name,
        "shipping_last_name": last_name,
        "shipping_phone": phone,
        "shipping_price": float(price),
    }


async def _shipping_names(db: AsyncSession) -> dict[str, str]:
    """Service key -> Books display name, resolved once per request and
    shared by every card `_to_response` builds for it.

    ``refresh=False``: this sits on the board's hot read path — polled every
    10s while a quote is pending, plus on every WebSocket invalidation and
    window focus (list_projects, list_trash, move_project, set_quote_status,
    restore_project all await it) — and a DISPLAY NAME needs a fresh rate
    even less than the ownership check in ``zoho.get_catalogue`` does: the
    name comes from our own ``SERVICE_LABELS``, not from anything Books
    returns, only the item id needs to have been learned at all. Mirrors the
    reasoning documented there. The cache is warmed elsewhere — the drawer's
    services endpoint and ``aito_quote_sync``'s deferral handler — so a stale
    or cold cache here just means an empty name map, never a network call."""
    return {
        service: item.name for service, item in (await zoho_service.get_shipping_catalogue(db, refresh=False)).items()
    }


async def _island_labels(db: AsyncSession) -> dict[str, str]:
    """Island key -> display label, through the same source `/shipping/services`
    resolves via (``grouped_islands``) — never a hard-coded table. Takes ``db``
    for call-site symmetry with `_shipping_names`, though the island table
    itself is app data, not anything Zoho returns."""
    return {key: label for _service, islands in grouped_islands() for key, label in islands}


async def _external_url(db: AsyncSession) -> str:
    """Resolved once per request and shared by every card `_to_response`
    builds, like `_shipping_names`."""
    return await tracking_external_url(db)


async def _shipping_rates(db: AsyncSession) -> dict[str, float]:
    """Service key -> Books rate, for the two mutation paths that validate a
    shipping payload (create and update) and only need it once
    `_mentions_shipping` has already confirmed the request touches shipping.

    Deliberately NOT `refresh=False` like `_shipping_names` above: that one
    only needs a display name against an id already learned, but this one
    feeds `_validated_shipping`'s `shipping_price`, which gets frozen onto
    the row at attach time — a stale display name is harmless, a stale RATE
    quoted to a client is real money. Do not "unify" the two calls; the
    asymmetry is the point."""
    return {service: item.rate for service, item in (await zoho_service.get_shipping_catalogue(db)).items()}


def _to_response(
    p: AitoProject,
    summary: TaskSummary,
    shipping_names: dict[str, str],
    external_url: str,
    payment_link: AitoPaymentLinkView | None,
    invoice_payment_link: AitoPaymentLinkView | None,
    terminal_payment: AitoTerminalPaymentView | None,
    *,
    search_text: str,
) -> AitoProjectResponse:
    """`summary`, `shipping_names`, `external_url`, `payment_link`,
    `invoice_payment_link` and `terminal_payment` are all required, never
    defaulted — resolved once per request by the caller via
    `current_links`/`current_link`/`current_terminal_payment(s)`, never
    defaulted to None here. The detail panel writes PATCH (and move / quote-status /
    restore) responses straight into the board cache with setQueryData,
    replacing the row — so an endpoint that quietly returned zeros, an empty
    shipping_names map, or a blank external_url when one is configured, would
    blank a card's badges — or its shipping service name, or its tracking
    link — and nothing would fail. Requiring all of them makes every call
    site state its intent instead of forgetting one silently. `search_text` is
    required for the same reason: a response written into the board cache
    without it would silently drop the card's task notes from search.

    `shipping_names` and `external_url` are each resolved ONCE per request by
    the caller (`_shipping_names`, `_external_url`), not per row: both are one
    cached read shared by every card on the board. This function stays
    synchronous — it cannot await either itself, or the board list would
    force one fetch per card. A caller with genuinely no shipment in play may
    pass an explicitly-named empty dict, but should prefer resolving it — it
    costs one cached settings read, and correctness beats the saving."""
    _, lock = evaluate(p.quote_status, p.board_column, summary.pending)
    return AitoProjectResponse(
        id=p.id,
        description=p.description,
        column=p.board_column,
        position=p.position,
        status=p.status,
        client_id=p.client_id,
        client_name=p.client_name,
        client_phone=p.client_phone,
        client_email=p.client_email,
        client_is_company=p.client_is_company,
        client_social_network=p.client_social_network,
        client_social_handle=p.client_social_handle,
        client_contact_person_id=p.client_contact_person_id,
        client_contact_name=p.client_contact_name,
        quote_id=p.quote_id,
        quote_number=p.quote_number,
        quote_date=p.quote_date,
        quote_total=p.quote_total,
        quote_url=p.quote_url,
        quote_salesperson=p.quote_salesperson,
        quote_status=p.quote_status,
        quote_accepted_at=p.quote_accepted_at,
        quote_sent_at=p.quote_sent_at,
        invoice_status=p.invoice_status,
        invoice_balance=p.invoice_balance,
        invoice_due_date=p.invoice_due_date,
        invoice_checked_at=p.invoice_checked_at,
        quote_expiry_date=p.quote_expiry_date,
        retainer_paid_total=p.retainer_paid_total,
        customer_credit_total=p.customer_credit_total,
        payment_link=payment_link,
        invoice_payment_link=invoice_payment_link,
        terminal_payment=terminal_payment,
        created_by=p.created_by,
        quote_sync_state=p.quote_sync_state or "idle",
        # Mirrors quote_sync_state's fallback above: the Python-side default
        # on the model column only applies at flush, so an AitoProject built
        # in memory and never flushed (see test_aito_board_summary.py) still
        # reads quote_invoiced as None here.
        quote_invoiced=bool(p.quote_invoiced),
        # No bool() coercion, unlike quote_invoiced above: the column is
        # nullable, so an in-memory AitoProject that never went through a DB
        # flush already reads as None, which is exactly "no flag".
        flag=p.flag,
        # Nullable like `flag`, and for the same reason needs no coercion: an
        # unflushed in-memory row reads None, which IS "nobody told them yet".
        client_contacted_at=p.client_contacted_at,
        done_at=p.done_at,
        due_date=p.due_date,
        priority=cast(AitoPriority, p.priority),
        tracking_configured=external_url != "",
        # Mirrors quote_invoiced above: in-memory rows that never flushed
        # read None.
        version=p.version or 0,
        quote_sync_error=p.quote_sync_error,
        quote_status_block=p.quote_status_block,
        quote_status_remote=p.quote_status_remote,
        task_count=summary.count,
        tasks_total=summary.total,
        task_services=list(summary.services),
        task_pending=list(summary.pending),
        steps_total=summary.steps_total,
        steps_done=summary.steps_done,
        print_minutes_pending=summary.print_minutes_pending,
        task_steps=[
            AitoTaskStepsResponse(services=list(steps.services), done=list(steps.done), title=steps.title)
            for steps in summary.steps_by_task
        ],
        move_lock=lock,
        shipping_island=p.shipping_island,
        shipping_service=p.shipping_service,
        shipping_first_name=p.shipping_first_name,
        shipping_last_name=p.shipping_last_name,
        shipping_phone=p.shipping_phone,
        shipping_price=p.shipping_price,
        shipping_lta=p.shipping_lta,
        tax_id=p.tax_id,
        tax_pct=p.tax_pct,
        shipping_service_name=shipping_names.get(p.shipping_service or ""),
        search_text=search_text,
        document_numbers=document_numbers_of(p),
        created_at=p.created_at,
        updated_at=p.updated_at,
    )


async def _search_text_for(db: AsyncSession, project_id: int) -> str:
    """One card's task text, for single-project responses — the board list
    derives it from the task rows it already loaded instead."""
    return task_search_text((await _tasks_by_project(db, [project_id])).get(project_id, ()))


async def _project_response(
    db: AsyncSession, p: AitoProject, summary: TaskSummary | None = None
) -> AitoProjectResponse:
    """`_to_response(p, summary, shipping_names, external_url, payment_link,
    invoice_payment_link, terminal_payment)` with `shipping_names`,
    `external_url`, `payment_link`, `invoice_payment_link` and
    `terminal_payment` always resolved here via `_shipping_names`,
    `_external_url`, `current_link` and `current_terminal_payment`, and
    `summary` resolved via `_summary_for` too when the caller has none in
    hand yet.

    Callers that already computed `summary` earlier — because a step before
    the response build needed it too (`_apply_rules`, `evaluate`, or simply
    because it was cheaper to derive from rows already in memory) — pass it
    explicitly, and this function only awaits `_shipping_names` and
    `_external_url`. That keeps the original evaluation order in both cases:
    summary before shipping names and external url.
    """
    if summary is None:
        summary = await _summary_for(db, p.id)
    return _to_response(
        p,
        summary,
        await _shipping_names(db),
        await _external_url(db),
        link_view(await current_link(db, p.id)),
        link_view(await current_link(db, p.id, kind="invoice")),
        terminal_view(await current_terminal_payment(db, p.id)),
        search_text=await _search_text_for(db, p.id),
    )


def _task_to_response(t: AitoTask) -> AitoTaskResponse:
    return AitoTaskResponse(
        id=t.id,
        project_id=t.project_id,
        position=t.position,
        title=t.title,
        scan_description=t.scan_description,
        modelisation_description=t.modelisation_description,
        impression_description=t.impression_description,
        usinage_description=t.usinage_description,
        maindoeuvre_description=t.maindoeuvre_description,
        scan_cost=t.scan_cost,
        modelisation_cost=t.modelisation_cost,
        usinage_cost=t.usinage_cost,
        maindoeuvre_cost=t.maindoeuvre_cost,
        impression_printer_id=t.impression_printer_id,
        impression_filament_id=t.impression_filament_id,
        impression_weight_g=t.impression_weight_g,
        impression_time_min=t.impression_time_min,
        impression_quantity=t.impression_quantity,
        impression_color=t.impression_color,
        impression_cost=t.impression_cost,
        impression_discount_pct=t.impression_discount_pct,
        scan_quantity=t.scan_quantity,
        modelisation_quantity=t.modelisation_quantity,
        usinage_quantity=t.usinage_quantity,
        scan_discount_pct=t.scan_discount_pct,
        modelisation_discount_pct=t.modelisation_discount_pct,
        usinage_discount_pct=t.usinage_discount_pct,
        scan_done=t.scan_done,
        modelisation_done=t.modelisation_done,
        impression_done=t.impression_done,
        usinage_done=t.usinage_done,
        maindoeuvre_done=t.maindoeuvre_done,
        created_at=t.created_at,
        updated_at=t.updated_at,
    )


_DUPLICATE_QUOTE_DETAIL = "This quote already has a project on the board"


async def _reject_duplicate_quote(db: AsyncSession, quote_id: str | None, exclude_id: int | None = None) -> None:
    """A quote may back at most one ACTIVE project.

    Trashing frees the quote: soft-deleted rows are excluded, so re-importing a
    quote whose project was thrown away is allowed. That is a real workflow —
    the board carries several quotes with one active project and one or more
    trashed ones — not an oversight.

    ``quote_id`` NULL is the hand-made card, and never a duplicate of anything:
    a NULL check here rather than at every call site, because forgetting it
    would make every hand-made card collide with the first one.

    ``exclude_id`` is the row being restored, which must not count itself.

    This is a TOCTOU pre-check, not the enforcement: two concurrent requests
    can both pass it and then race each other into `uq_aito_project_active_quote`
    at commit. `_is_duplicate_active_quote_error` catches that race at the
    commit sites and raises this same 409 — this pre-check still has to stay,
    because the index is skipped at startup on installs with pre-existing
    duplicate quotes (see run_migrations in database.py), leaving it as the
    only guard there.
    """
    if quote_id is None:
        return
    stmt = select(AitoProject.id).where(
        AitoProject.quote_id == quote_id,
        AitoProject.status == "active",
    )
    if exclude_id is not None:
        stmt = stmt.where(AitoProject.id != exclude_id)
    if (await db.execute(stmt.limit(1))).scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail=_DUPLICATE_QUOTE_DETAIL)


def _is_duplicate_active_quote_error(exc: IntegrityError) -> bool:
    """True when ``exc`` is the `uq_aito_project_active_quote` race, not some other failure.

    SQLite's message for a partial-unique-index violation names the column the
    index is built on, not the index itself: "UNIQUE constraint failed:
    aito_projects.quote_id". That string is unambiguous here — `quote_id` is a
    plain indexed column (see aito_project.py), so this partial index is the
    only unique constraint that can ever produce it — which safely tells this
    race apart from unrelated IntegrityErrors that can surface from the same
    commit (e.g. `aito_events.zoho_comment_id`).

    This match is SQLite error-text specific by construction, not a generic
    constraint-name check: a different backend, or a future SQLite message
    format, simply would not match. That is deliberate and fails CLOSED — a
    non-match returns False, so both call sites `raise` the original
    IntegrityError unchanged instead of mis-reporting an unrelated failure as
    this 409.
    """
    return "aito_projects.quote_id" in str(exc.orig)


async def _active_in_column(db: AsyncSession, column: str, exclude_id: int | None = None) -> list[AitoProject]:
    stmt = (
        select(AitoProject)
        .where(AitoProject.status == "active", AitoProject.board_column == column)
        .order_by(AitoProject.position, AitoProject.id)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return [r for r in rows if r.id != exclude_id]


def _stamp_done_at(project: AitoProject, column: str) -> None:
    """Keep ``done_at`` in step with ``board_column`` — see the column comment.

    Called by both writers of the column, AFTER they assign it. Arriving in
    Done stamps now; leaving clears. A move that does not cross the Done
    boundary (Devis -> Printing, or a reorder) changes nothing, which is why
    an existing stamp is kept when the destination is Done: the rules re-run
    on every edit, and a card already in Done must not be re-stamped by one.
    """
    if column == "done":
        if project.done_at is None:
            project.done_at = utc_now_naive()
    else:
        project.done_at = None


async def _apply_rules(db: AsyncSession, project: AitoProject, summary: TaskSummary, actor: str | None = None) -> None:
    """Recompute ``project.board_column`` from the rules and relocate it.

    Takes the summary rather than loading the tasks itself: several callers
    already need it for their own response, and loading twice per request was
    exactly the duplication this pass removes.

    An advancing project is appended to the END of its destination column —
    work arriving at a stage joins the back of that stage's queue — and the
    source column is renumbered contiguously. Both column listings are read
    BEFORE the row is mutated, so autoflush cannot make the second query
    observe the half-applied move.

    Does not commit: every caller is already inside a request that does.

    ``actor`` is the acting user's name, or None. actor_class is 'user', not
    'system': the machinery here is automatic, but a person caused it by
    ticking a step or editing a card, and the timeline should say who. The
    sync worker's call (``run_sync_once``, via a function-level import to
    avoid a circular import) passes nothing, which reads as an unattributed
    move rather than a false attribution to whichever user happened to be
    online when the worker's tick ran.
    """
    column, _ = evaluate(project.quote_status, project.board_column, summary.pending)
    if column == project.board_column:
        return

    # Work has reappeared on a project the client was told was ready — a task
    # added, a step re-opened — so what they were told is no longer true.
    # Retract it, which re-closes the Done gate: they have to be told again
    # before the job can be closed a second time.
    #
    # This is the ONLY place the contact is cleared automatically, because
    # this is the only place the rules relocate a card. Note the guard is on
    # the DESTINATION leaving the finished columns, not on the source: Finish
    # -> Done and Done -> Finish never reach here (they are the manual move
    # `move_project` owns), and a card arriving IN Finish is the moment the
    # contact becomes relevant, not the moment it becomes false.
    if column not in _FINISHED_COLUMNS and project.client_contacted_at is not None:
        project.client_contacted_at = None
        await record(
            db,
            project.id,
            contact_mark_kind(project.shipping_island is not None, cleared=True),
            actor_class="user" if actor else "system",
            actor_name=actor,
            subject_type="project",
            subject_id=project.id,
            # Distinguishes this from a person taking the contact back by
            # hand, which records the same kind with no cause — the same
            # convention `stage.changed` uses below.
            detail={"cause": "rule"},
        )

    source = project.board_column
    destination_rows = await _active_in_column(db, column, exclude_id=project.id)
    source_rows = await _active_in_column(db, source, exclude_id=project.id)
    project.board_column = column
    _stamp_done_at(project, column)
    # Not the count: trashing leaves gaps, and a card numbered by count would land before the last one.
    project.position = max((row.position for row in destination_rows), default=-1) + 1
    for index, row in enumerate(source_rows):
        row.position = index

    await record(
        db,
        project.id,
        "stage.changed",
        actor_class="user" if actor else "system",
        actor_name=actor,
        subject_type="project",
        subject_id=project.id,
        changes=[{"field": "column", "from": source, "to": project.board_column}],
        detail={"cause": "rule"},
    )


def _mark_pending(project: AitoProject) -> None:
    """Hand the project to the Zoho sync worker unconditionally.

    The only thing a request path ever does about Zoho. Clearing the failure
    counter is what makes an edit the natural way to retry a project stuck in
    'error' — the user fixes whatever Books objected to and saves.

    Called directly only from ``create_project``'s own-quote branch — every
    other handler edits an EXISTING project and must go through
    ``_mark_pending_if_ours`` instead, which adds the guard that keeps a
    legacy quote-less card from ever being marked. See that function's
    docstring for why the two must not be merged.

    Deliberately does NOT bump ``aito_quote_sync``'s ``_requeue_marker``
    itself — see ``_commit_and_wake``'s own comment for why that has to
    happen after this call's caller commits, not here. A handler that marks
    a project pending and then never reaches a commit (a DB error, an
    IntegrityError rollback) must leave no trace in that marker at all, and
    bumping it here — before the commit that makes this call's effect
    visible to any other session — is exactly the timing that let a
    concurrent edit's own bump be captured by the sync worker's snapshot
    before that edit's row changes were actually visible to it.
    """
    project.quote_sync_state = "pending"
    project.quote_sync_failures = 0


def _mark_pending_if_ours(project: AitoProject) -> None:
    """Like ``_mark_pending``, but only for a project this feature actually
    owns the quote lifecycle of.

    Ownership is EXPLICIT, not inferred: ``quote_sync_state = "unmanaged"`` is
    the only signal for "this feature must never touch this project's quote",
    and the only places that value is ever written are
    ``import_legacy_projects`` and the one-time migration backfill for rows
    that predate this column (``run_migrations`` in core/database.py). Every
    project this feature creates starts 'pending' (see ``create_project``'s
    unconditional ``_mark_pending`` call) and can move through
    'pending' / 'idle' / 'error' / 'locked' from there, but nothing in this
    module ever writes 'unmanaged' onto a project after creation — so any of
    those four states reliably means "yes, mark it", and the guard is a
    single check.

    This replaces an earlier, INCORRECT version of this guard that inferred
    ownership from `quote_id is not None or quote_sync_state != "idle"`,
    reasoning that a project of ours could never be simultaneously 'idle' and
    quote_id-less. That reasoning was false, two ways:

    - A project trashed before its first sync tick had ever run was set to
      'idle' by ``aito_quote_sync.sync_project``'s quote-less-deleted branch
      while still carrying no ``quote_id`` — making it byte-identical to a
      legacy card. Restoring it left it permanently unquotable, silently,
      with no error and no UI signal.
    - ``_apply_estimate`` set 'idle' unconditionally but only set ``quote_id``
      when the response actually carried one, so a 200 whose body omitted it
      could go 'idle' with a NULL ``quote_id`` while an estimate had, in
      fact, just been created in Books — orphaning it.

    Both are fixed at the source now (``sync_project``'s comment on that
    branch, and ``_apply_estimate`` itself), but the guard no longer depends
    on either invariant holding: explicit ownership has no equivalent blind
    spot to find.
    """
    if project.quote_sync_state != "unmanaged":
        _mark_pending(project)


def _wake_worker(queued: bool, immediate: bool = False, project_id: int | None = None) -> None:
    """Ask the sync worker to push, for a write that left a project pending.

    Call AFTER the commit, never before — the worker reads through its own
    session, and a wake that fires ahead of the commit finds nothing (see
    ``request_debounced_sync``). ``queued`` must therefore be captured BEFORE
    the commit: ``expire_on_commit`` expires every attribute, so reading
    ``project.quote_sync_state`` afterwards is a lazy load on an async session.

    Debounced per card: an edit restarts that card's quiet period
    (``request_debounced_sync``), so a burst of task edits collapses into one
    PUT once the operator stops, and one card's editing never delays
    another's push. Creation uses ``request_immediate_sync`` instead.

    ``immediate`` is for the callers that are not edits with more edits
    coming: ``sync_project_now`` (the push a detail panel owes Books when it
    closes, and Force sync), a restore, a merge. It closes the card's window
    on the spot — a window opened by the empty task POST that "+ Add task"
    fires must not outlive the close that proves the card is finished.

    Without a ``project_id`` there is no card to buffer for, so the drain is
    simply asked for now.

    ``transfer_tasks`` passes it for a split too: the split card is a new
    card, so it gets creation's latency rather than an edit's window.
    """
    if queued:
        if immediate or project_id is None:
            request_immediate_sync(project_id)
        else:
            request_debounced_sync(project_id)


# What a route answers when its card's push did not land in time. Structured
# so the frontend picks its own wording (`aito.syncNotConfirmed`) by code.
SYNC_PENDING_DETAIL = {
    "code": "sync_pending",
    "message": "Zoho has not confirmed the latest changes yet — try again in a moment",
}


def _may_push(user: User | None) -> bool:
    """Whether a GET may force a pending card to Books: a caller with aito:read alone is served
    the document as last pushed, never a colleague's half-made edit pushed on their behalf."""
    return user is None or user.has_permission(Permission.AITO_UPDATE.value)


async def ensure_pushed(db: AsyncSession, project: AitoProject, *, strict: bool = False) -> None:
    """Make sure Books holds this card's latest state before a route reads a
    document from it or bills it.

    ``strict`` is for the routes whose effect cannot be undone — raising an
    invoice, emailing the quote to the client. There, a push that was
    attempted for this very request and did NOT land (the card went from
    pending to 'error' or 'locked') is a refusal, 409 with the reason: Books
    still holds the lines as they were before the operator's edit, and
    billing or sending those is the mistake the wait exists to prevent. The
    read-only routes (the PDFs) proceed in that case, as they always did for
    an 'error' card: the panel shows the failure with its retry, and the
    document Books holds may still be the one wanted. A card that was not
    pending on entry is never refused here, whatever its state.

    A card that is not pending returns at once. A pending one is pushed now
    (``flush_and_wait``) and re-read; if it is still pending when the flush
    timeout runs out the route answers 503 rather than serve or bill a
    document that predates the operator's last edit. When no worker is
    serving (sync disabled, Books not configured) nothing will ever push, so
    there is nothing to wait for and the route behaves as it did before this
    existed.

    The drain is asked for once. A card still pending after that attempt (an
    edit landed mid-push, Books refused the push) is waited on, not asked for
    again: the worker's own next attempt — its fast retry, the window the
    edit re-opened — is what the route joins.

    The session's transaction is ended before waiting — the worker writes the
    same row through its own session — and ``project`` is refreshed in place,
    so callers keep using the instance they passed in.
    """
    if project.quote_sync_state != "pending" or not aito_quote_sync.can_flush():
        return
    project_id = project.id
    await db.commit()
    deadline = time.monotonic() + aito_quote_sync.FLUSH_TIMEOUT_SECONDS
    request = True
    while True:
        remaining = deadline - time.monotonic()
        completed = remaining > 0 and await aito_quote_sync.flush_and_wait(
            project_id, timeout=remaining, request=request
        )
        request = False
        await db.refresh(project)
        if project.quote_sync_state != "pending":
            if strict and project.quote_sync_state == "error":
                reason = project.quote_sync_error or "the sync failed"
                raise HTTPException(
                    status_code=409, detail=f"The latest changes did not reach Zoho ({reason}) — fix the sync first"
                )
            if strict and project.quote_sync_state == "locked":
                raise HTTPException(
                    status_code=409,
                    detail="Zoho did not take the latest changes: the quote is locked there",
                )
            return
        if not completed:
            raise HTTPException(status_code=503, detail=SYNC_PENDING_DETAIL)


async def _commit_and_wake(
    db: AsyncSession,
    queued: bool,
    project_id: int | None = None,
    immediate: bool = False,
    also_bump: Sequence[int] = (),
) -> None:
    """Commit the session, bump the sync worker's requeue marker if this call
    left a project pending, then wake the worker.

    ``queued`` must already reflect the pre-commit state — see
    ``_wake_worker``'s docstring for why that capture has to happen before
    the commit performed here, not after. ``project_id`` must be the id of
    the SAME project ``queued`` was computed from; a couple of callers (the
    task endpoints, whose parent project can be missing) may have no project
    at all, in which case ``queued`` is already False and no bump is due
    regardless.

    The bump happens HERE, immediately after ``db.commit()`` returns and with
    no ``await`` in between — never inside ``_mark_pending``/
    ``_mark_pending_if_ours`` themselves, which run before this commit. Two
    bugs come from getting that ordering wrong, in opposite directions: bump
    before commit, and a caller that marks a project pending and then rolls
    back instead of reaching here leaves a phantom bump — the marker no
    longer matches what the sync worker last saw, so the next tick re-pushes
    a project that never actually changed. Bump before commit, and a bump
    that lands before ITS OWN commit can be captured by the sync worker's
    ``_requeue_marker_for`` snapshot before this call's row changes are
    actually visible to that worker's session — narrowing the race
    ``aito_quote_sync._requeue_marker`` exists to catch instead of closing
    it. Bumping only once this call's own commit has actually returned ties
    the marker to an edit being VISIBLE, not merely intended. See that
    module's own comment on ``_requeue_marker`` for the full shape of the
    race this protects.

    Not used by every commit-then-wake site: any handler where the commit is
    itself wrapped in error handling (see ``restore_project``'s
    ``IntegrityError`` branch) keeps its commit and wake calls separate,
    since folding them together here would pull the wake call inside that
    handler's try/except — those sites bump the marker themselves,
    immediately after their own commit, for the same reason as here.
    """
    await db.commit()
    if queued and project_id is not None:
        _bump_requeue_marker(project_id)
    # A second card the same commit left pending (a task transfer's other
    # side, a merge's source): bumped here too, after the commit and BEFORE
    # the wake, so a worker woken by it can never capture that card's stale
    # marker and settle it idle over the edit just committed. Each such card
    # gets its own wake too: push windows are per card, so the other side
    # must not be left riding on this card's window.
    for other_id in also_bump:
        _bump_requeue_marker(other_id)
    if project_id is not None or not also_bump:
        _wake_worker(queued, immediate, project_id)
    for other_id in also_bump:
        _wake_worker(True, immediate, other_id)
    await broadcast_pending(db)  # inbox rows record() wrote during this request


def _actor(user: User | None) -> str | None:
    """The username to snapshot on an event.

    None for auth-disabled installs and for API-key requests, which carry no
    user identity — the same rule ``created_by`` already follows on the
    project itself, so the two never disagree about who did something.
    """
    return user.username if user is not None else None


async def _broadcast_changed(
    action: str, project_id: int | None, actor: str | None, *, column: str | None = None
) -> None:
    """Fan out one board-changed signal to every connected operator.

    Best-effort, after commit: the board must stay correct with the WS layer
    down (same stance as the Zoho push in set_quote_status), so failures are
    logged and swallowed. The payload names WHAT happened, not the new state
    — clients respond by refetching, which keeps one code path for all
    twelve mutations.
    """
    try:
        message = {"type": "aito_changed", "action": action, "project_id": project_id, "actor": actor}
        if column is not None:
            # Only a move ACROSS columns says where the card went: it is what
            # the other operators' "X moved a card to Print" toast reads.
            message["column"] = column
        await ws_manager.broadcast_aito(message)
    except Exception:
        logger.warning("aito_changed broadcast failed for %s on project %s", action, project_id, exc_info=True)


def _reject_task_change_if_invoiced(project: AitoProject | None, fields: dict | None = None) -> None:
    """409 when the parent's estimate has been invoiced in Books.

    An invoiced estimate is accounting: Books refuses to change it, so any
    edit that alters the quote's content — a task added, removed, reordered,
    renamed or repriced — could only ever leave the card on a sync error.
    The panel disables those controls; this is the rule the buttons follow.

    `fields` is the PATCH body for update_task. Done flags are progress, not
    content (the invoice is raised BEFORE the last steps are ticked on the
    way to Done — see test_aito_done_gate.py), so a body carrying nothing but
    `*_done` keys passes. Decided on `quote_invoiced`, never on
    `quote_sync_state == "locked"`: the other lock (a push Books refused) is
    the operator's to fix and force-sync, and its tasks stay open.
    """
    if project is None or not project.quote_invoiced:
        return
    if fields is not None and all(key.endswith("_done") for key in fields):
        return
    raise HTTPException(status_code=409, detail="This project has been invoiced — its tasks can no longer be changed")


def _mark_pending_if_ours_noting(project: AitoProject) -> bool:
    """``_mark_pending_if_ours``, returning whether the project was ALREADY
    pending before the mark. The mark is unconditional and idempotent, so the
    prior state has to be captured first for ``_record_sync_queued_on_transition``
    to tell a genuine transition into 'pending' from a re-mark."""
    was_pending = project.quote_sync_state == "pending"
    _mark_pending_if_ours(project)
    return was_pending


async def _record_sync_queued_on_transition(db: AsyncSession, project: AitoProject, was_pending: bool) -> None:
    """Record ``sync.queued`` only when the project moved into 'pending' since
    ``was_pending`` was captured. Kept separate from the mark so each caller
    records it at the same point in its event sequence as before."""
    if not was_pending and project.quote_sync_state == "pending":
        await record(db, project.id, "sync.queued", actor_class="system")


async def _mark_project_pending_for_task(db: AsyncSession, project_id: int) -> tuple[AitoProject | None, bool]:
    """Task endpoints address a task, not a project, so the parent has to be
    loaded to be marked. A missing parent is not an error here: the task's own
    404 already covers the case that matters. Returns the project (or None) so
    callers that also need to run `_apply_rules` on it don't load it twice.

    Also returns whether the project was ALREADY pending before this call.
    ``_mark_pending_if_ours`` is unconditional and idempotent — it re-marks a
    project that is already pending just as readily as one that was idle — so
    a caller emitting ``sync.queued`` off the post-call state alone would fire
    on every single task edit made before the sync worker's next tick, not
    just the one that actually queued the project. Callers compare this
    against the post-call state to catch only the genuine idle/error/locked
    -> pending transition.
    """
    project = (await db.execute(select(AitoProject).where(AitoProject.id == project_id))).scalar_one_or_none()
    if project is None:
        return None, False
    return project, _mark_pending_if_ours_noting(project)


def _imported_created_at(quote_id: str | None, quote_date: str | None) -> datetime | None:
    """When an import should backdate the card, the instant to use — else None,
    meaning leave ``created_at``'s server default alone.

    Import posts through this same endpoint as a manual card, so ``quote_id``
    is what distinguishes them: a hand-made card keeps its real creation
    instant.

    The hour is NOON, and that is load-bearing. ``quote_date`` is a date with
    no time, ``created_at`` is an instant, and the frontend reads the column as
    UTC (``parseUTCDate`` in utils/date.ts). Midnight UTC renders as the
    PREVIOUS calendar day everywhere west of Greenwich, which would show the
    wrong date on every install in the Americas. Noon is correct from UTC-11 to
    UTC+11; UTC+12/+13 still read a day late, and no single instant can satisfy
    every offset.

    ``quote_date`` is a client-supplied string (see AitoProjectCreate), so it
    is parsed, never trusted: anything unparseable falls back to the default.
    Naive, matching the column.
    """
    if quote_id is None or not quote_date:
        return None
    try:
        parsed = datetime.strptime(quote_date, "%Y-%m-%d")
    except ValueError:
        return None
    return parsed.replace(hour=12)


@router.get("/", response_model=list[AitoProjectResponse])
async def list_projects(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    stmt = (
        select(AitoProject)
        .where(AitoProject.status == "active")
        # Ranked WITHIN each column, and display-only: stored `position`
        # values are untouched, so manual drag order still holds inside each
        # tier. The trade is that a card cannot be dragged out of its tier —
        # a flagged card snaps back above a normal one, and a paused card
        # snaps back below one, on the next fetch. Rewriting `position` on
        # flag would "fix" that by destroying the operator's ordering
        # irreversibly, which is worse.
        .order_by(
            AitoProject.board_column, _overdue_order(_today_iso()), _FLAG_ORDER, AitoProject.position, AitoProject.id
        )
    )
    projects = list((await db.execute(stmt)).scalars().all())
    task_rows = await _tasks_by_project(db, [p.id for p in projects])
    shipping_names = await _shipping_names(db)
    external_url = await _external_url(db)
    links = await current_links(db, [p.id for p in projects])
    invoice_links = await current_links(db, [p.id for p in projects], kind="invoice")
    terminals = await current_terminal_payments(db, [p.id for p in projects])
    return [
        _to_response(
            p,
            summarise(task_rows.get(p.id, ())),
            shipping_names,
            external_url,
            link_view(links.get(p.id)),
            link_view(invoice_links.get(p.id)),
            terminal_view(terminals.get(p.id)),
            search_text=task_search_text(task_rows.get(p.id, ())),
        )
        for p in projects
    ]


@router.get("/trash", response_model=list[AitoProjectResponse])
async def list_trash(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """Deleted projects, newest deletions first. Rows are never removed."""
    stmt = (
        select(AitoProject)
        .where(AitoProject.status == "deleted")
        .order_by(AitoProject.updated_at.desc(), AitoProject.id.desc())
    )
    projects = list((await db.execute(stmt)).scalars().all())
    task_rows = await _tasks_by_project(db, [p.id for p in projects])
    shipping_names = await _shipping_names(db)
    external_url = await _external_url(db)
    links = await current_links(db, [p.id for p in projects])
    invoice_links = await current_links(db, [p.id for p in projects], kind="invoice")
    terminals = await current_terminal_payments(db, [p.id for p in projects])
    return [
        _to_response(
            p,
            summarise(task_rows.get(p.id, ())),
            shipping_names,
            external_url,
            link_view(links.get(p.id)),
            link_view(invoice_links.get(p.id)),
            terminal_view(terminals.get(p.id)),
            search_text=task_search_text(task_rows.get(p.id, ())),
        )
        for p in projects
    ]


@router.get("/stats", response_model=AitoStatsResponse)
async def get_aito_stats(
    date_from: date | None = Query(default=None, description="Inclusive start day, in the caller's local time."),
    date_to: date | None = Query(default=None, description="Inclusive end day, in the caller's local time."),
    tz_offset_minutes: int = Query(0, ge=-840, le=840, description="Client UTC offset in minutes east of UTC"),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """The Stats page's pipeline widget. Read-only aggregates over active
    projects and their events; gated on AITO_READ alone, like the calculator
    insights endpoint, so an Aito reader needs nothing else. Declared ahead of
    the `/{project_id}` routes so `stats` is never parsed as an id.

    The dates are LOCAL calendar days, converted with `tz_offset_minutes` the
    same way `/archives/stats` does it — the Stats page's sibling widgets all
    range over the user's own days, and a UTC-only window would slice the
    board's period differently from the ones beside it."""
    # An out-of-bounds date, or a range spanning more than a few years, either
    # materialises millions of `daily` rows or — combined with a wide
    # `tz_offset_minutes` — overflows `datetime` inside `local_day_bounds`.
    # Both are rejected here rather than left to the "all time" preset's own
    # derived range, which has no caller-supplied date to validate and is
    # instead bounded defensively inside `_daily()`.
    if date_from is not None and not (MIN_STATS_DATE <= date_from <= MAX_STATS_DATE):
        raise HTTPException(status_code=422, detail=f"date_from must be between {MIN_STATS_DATE} and {MAX_STATS_DATE}")
    if date_to is not None and not (MIN_STATS_DATE <= date_to <= MAX_STATS_DATE):
        raise HTTPException(status_code=422, detail=f"date_to must be between {MIN_STATS_DATE} and {MAX_STATS_DATE}")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must not be after date_to")
    if date_from is not None:
        span = ((date_to or date.today()) - date_from).days + 1
        if span > MAX_STATS_SPAN_DAYS:
            raise HTTPException(
                status_code=422, detail=f"date_from/date_to must not span more than {MAX_STATS_SPAN_DAYS} days"
            )
    return await compute_aito_stats(db, date_from, date_to, tz_offset_minutes)


@router.get("/clients/{client_id}/history", response_model=AitoClientHistoryResponse)
async def get_client_history(
    client_id: str,
    limit: int = Query(5, ge=1, le=200, description="Newest cards to return"),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """The drawer's repeat-client recall: a client's newest active cards with
    their tasks, and the latest social pair (Zoho never stores the handle).
    Unknown ids and the walk-in default contact return an empty list — the
    drawer asks for every non-default contact, and most have no history. The
    panel's history timeline asks for 200 — every card the client ever had.
    Declared ahead of the `/{project_id}` routes so `clients` is never parsed
    as an id."""
    return await compute_client_history(db, client_id, limit)


@router.get("/clients/{client_id}/rating", response_model=AitoClientRatingResponse)
async def get_client_rating(
    client_id: str,
    request: Request,
    refresh: bool = Query(False, description="Re-read Books even if the cached rating is fresh"),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """The customer's payment rating for the drawer and the panel masthead.
    Cached an hour per customer; degrades to the stale row or to
    `unavailable` rather than failing when Books cannot answer. `aito:read`
    like the invoice card, the other Aito read that reaches Books. Declared
    ahead of the `/{project_id}` routes so `clients` is never parsed as an
    id."""
    # T-024: `client_id` is whatever the caller put in the path, and a miss
    # costs two Books calls plus a cache row that is never deleted — so the
    # route is bounded three ways before it reaches the service: its own rate
    # limit bucket, an id-shape check, and (in `read_client_rating`) a short
    # negative cache for ids Books does not know. Both guards live in the
    # body, not in the signature: a path-param `pattern=` would change the
    # published OpenAPI schema, and this docstring IS the route's published
    # description. The drawer's "rate the contact I just picked, before any
    # card exists for it" flow is untouched — a picked Books contact passes
    # the shape check and Books knows it.
    _check_rate_limit(
        request,
        current_user,
        bucket="client_rating",
        max_calls=_CLIENT_RATING_MAX_CALLS,
        detail=_CLIENT_RATING_DETAIL,
    )
    if not _CLIENT_ID_RE.match(client_id):
        raise HTTPException(status_code=422, detail="client_id is not a Zoho Books contact id")
    return await read_client_rating(db, client_id, refresh=refresh)


@router.get("/clients/{client_id}/quote-rating", response_model=AitoClientQuoteRatingResponse)
async def get_client_quote_rating(
    client_id: str,
    request: Request,
    refresh: bool = Query(False, description="Re-read Books even if the cached rating is fresh"),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """How readily the customer accepts a quote, for the new-card drawer.
    Cached an hour per customer; degrades to the stale row or to
    `unavailable` rather than failing when Books cannot answer. Declared
    ahead of the `/{project_id}` routes so `clients` is never parsed as an
    id."""
    # Bounded like the payment rating (T-024): its own rate-limit bucket on
    # the same budget, and the same id-shape check before any Books call.
    _check_rate_limit(
        request,
        current_user,
        bucket="client_quote_rating",
        max_calls=_CLIENT_RATING_MAX_CALLS,
        detail=_CLIENT_RATING_DETAIL,
    )
    if not _CLIENT_ID_RE.match(client_id):
        raise HTTPException(status_code=422, detail="client_id is not a Zoho Books contact id")
    return await read_client_quote_rating(db, client_id, refresh=refresh)


# The public tracking route: a 6-character code (services/aito_tracking.py)
# is guessable in principle, so the route is throttled — per client IP, and
# per source network (see below) so a spread of addresses on ONE network
# buys nothing. The caps count MISSES (404s): a guesser only ever produces
# misses, a real client only ever produces hits, so counting hits bought no
# security and cost availability — one scanner sitting at the global cap, or
# a promo SMS to a town behind carrier-grade NAT, locked every client out of
# their own page. T-122: the miss budget used to be ONE bucket shared by
# every visitor on the internet, so a single flooding source could trip it
# and 429 every other client too; it is now keyed per source network
# (IPv4 /24, IPv6 /48) so a flood from one network cannot exhaust the
# budget of clients on other networks — at the cost of a busy /24 now being
# able to exhaust its own (still 600-wide) budget sooner than the old
# shared one. Hits are not free either: a generous per-address ceiling on
# all calls backstops one client looping on a valid code. Past a tripped
# cap everything is a 429, hits included: a hit cannot be told apart before
# the lookup runs, and answering hits through the cap would hand a guesser
# exactly the oracle the cap exists to hide. Same sliding window and the
# same `time` indirection as the AI limiter above, so a test can drive the
# clock.
#
# The per-IP caps assume the address they are keyed on is one visitor.
# Behind a reverse proxy with TRUSTED_PROXY_IPS unset (the default), every
# visitor's `_get_client_ip` resolves to the proxy's own address, and the
# per-IP MISS and CALLS caps would each silently become their own much
# tighter site-wide cap — 120/min for CALLS, 5x tighter than the 600-miss
# per-net budget the collapse path is meant to rely on instead.
# `_track_rate_limited` detects that case (TRUSTED_PROXY_IPS empty but an
# X-Forwarded-For header present) and CAN suspend BOTH per-IP caps for it
# (T-017); the per-net miss cap — still keyed on the proxy's one address —
# is the bound instead. On a collapsed bucket the "network" IS the proxy's
# own /24 or /48, so that budget is once again a single site-wide one for
# that install, same as before T-122. T-028: the suspended per-IP CALLS
# cap means hits alone never trip the per-net MISS budget either — so a
# per-net CALLS ceiling (_TRACK_RATE_MAX_CALLS_PER_NET, generous and
# whole-shop-sized) is recorded on the same collapsed key for every
# admitted call, hit or miss, and is never released; it is the backstop
# on a collapsed bucket's hits.
#
# T-121/T-029: that collapse used to be inferred from the direct TCP
# peer's address looking like an unconfigured proxy (loopback or an
# RFC-1918/private address, via a now-removed `_peer_is_private` helper).
# That inference does not hold behind Docker's bridge networking (the
# default on macOS/Windows, and anything published through docker-proxy):
# the peer the app sees there is the bridge gateway, a private address,
# for EVERY external visitor — so any internet client could add its own
# X-Forwarded-For header and buy the same suspension the peer check was
# meant to gate. The collapse is instead an explicit operator opt-in:
# either TRUSTED_PROXY_IPS is configured — in which case `_get_client_ip`
# already unwraps X-Forwarded-For itself and hosts never collapse — or the
# dedicated AITO_TRACK_COLLAPSED_PROXY=1 env var is set, for an
# unconfigured proxy whose operator has confirmed the direct peer really
# is that proxy. A containerised or otherwise proxied install MUST set
# one of the two, preferably TRUSTED_PROXY_IPS: unset, every visitor
# behind it shares the tighter per-IP caps instead.
#
# T-030: the "__no_ip__" sentinel (see `_track_rate_limited` below) is
# treated as a collapsed bucket too, for the same reason as the proxy case
# above — it is already ONE shared key for every peerless or unparseable
# request on the install, so leaving the per-IP caps active on it would
# turn a single visitor's budget into the whole site's (30 misses or 120
# calls a minute for every unix-socket-bound install with no real TCP
# peer). The per-net miss budget and the per-net calls ceiling, both keyed
# on that same shared sentinel, bound it instead — same as any other
# collapsed bucket. Unlike the proxy case, this one needs no opt-in: an
# empty/unparseable host is unconditionally one shared bucket already.
#
# In-process state, so it assumes the single uvicorn worker the Dockerfile
# starts: `--workers N` would multiply every cap by N.
_TRACK_RATE_WINDOW_S = 60.0
_TRACK_RATE_MAX_MISSES_PER_IP = 30
_TRACK_RATE_MAX_MISSES_PER_NET = 600
_TRACK_RATE_MAX_CALLS_PER_IP = 120
# Whole-shop-sized ceiling on ALL admitted calls per network (T-028): unlike
# the per-net MISS budget above, this one is never released by a hit — it
# exists so a collapsed bucket (every visitor behind an unconfigured proxy
# sharing one net key) cannot rack up unbounded free hits once its misses
# stop growing. 10x the old per-IP CALLS cap, generous enough for a whole
# shop's real traffic.
_TRACK_RATE_MAX_CALLS_PER_NET = 1200
# T-029: explicit operator opt-in for the "unconfigured reverse proxy"
# collapse (see the module comment above) when TRUSTED_PROXY_IPS itself is
# not set. Off by default — a direct install, or one that has not
# confirmed its peer really is its own proxy, keeps the per-IP caps.
_TRACK_RATE_COLLAPSED_PROXY = os.environ.get("AITO_TRACK_COLLAPSED_PROXY", "").strip().lower() in (
    "1",
    "true",
    "yes",
)
# More host keys than this and the stale ones are swept: only addresses that
# called inside the window can be live.
_TRACK_RATE_SWEEP_ABOVE = 2 * _TRACK_RATE_MAX_MISSES_PER_NET
_track_rate_ip_calls: dict[str, list[float]] = {}
_track_rate_ip_misses: dict[str, list[float]] = {}
_track_rate_net_misses: dict[str, list[float]] = {}
_track_rate_net_calls: dict[str, list[float]] = {}


def _reset_track_rate_limits() -> None:
    """Empty every window — tests/conftest.py runs this around each test."""
    _track_rate_ip_calls.clear()
    _track_rate_ip_misses.clear()
    _track_rate_net_misses.clear()
    _track_rate_net_calls.clear()


def _track_rate_net_key(host: str) -> str:
    """The source network a miss is budgeted against (T-122): IPv4 hosts
    collapse to their /24, IPv6 hosts to their /48, so a flood spread over
    many addresses on one network still shares one budget. A host that does
    not parse as an IP gets its own key equal to the raw host: fail closed,
    one bucket per unparseable string. T-012: `_track_rate_limited` no
    longer hands this a per-request-unique `__no_ip_...` placeholder for
    the no-peer case — it collapses that onto one shared sentinel first."""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{host}/{prefix}", strict=False))


def _track_rate_limited(request: Request) -> tuple[str, float] | None:
    """The visitor's address and this call's stamp when the call may
    proceed, or None when it is over a cap. The call is counted here and a
    miss is RESERVED here too — the lookup that decides hit or miss is an
    await, and every request in flight at once would otherwise pass the
    pre-check together, so a scanner spreading addresses could fire a whole
    window's worth of guesses concurrently. A hit hands its reservation back
    through `_track_rate_hit`, so a real client still pays nothing.

    The address is auth.py's proxy-aware `_get_client_ip`, not
    `request.client.host`: behind nginx the latter is the proxy for every
    visitor, and the per-IP cap would silently become a per-shop cap. Once
    a dict outgrows what the window can hold, every host whose entries have
    all aged out is dropped, so a scanner cycling addresses cannot grow it
    without bound on a public route.

    When TRUSTED_PROXY_IPS is unset and the request still carries an
    X-Forwarded-For header, `_get_client_ip` cannot unwrap it and every
    visitor collapses onto the proxy's one address — see the module-level
    comment above the caps. That case CAN suspend BOTH the per-IP MISS and
    CALLS caps (T-017; no reservation is made for either), but only when
    the operator has explicitly opted in via _TRACK_RATE_COLLAPSED_PROXY
    (T-029: no longer inferred from the direct TCP peer's address looking
    private — Docker bridge networking makes that true for every internet
    visitor too, which made the inference spoofable by anyone able to set
    their own X-Forwarded-For). A host with no real TCP peer at all, or
    one that fails to parse — the shared `__no_ip__` sentinel below —
    collapses unconditionally, no opt-in needed (T-030): it is already one
    shared key across the whole install, so leaving the per-IP caps active
    on it would make a single visitor's budget the entire site's. What
    bounds a collapsed bucket is then the per-net MISS cap, keyed on that
    same collapsed address (T-122: on a collapsed bucket the "network" is
    the proxy's own /24 or /48 — or, for `__no_ip__`, that literal string
    — so this is once again a single site-wide budget) — the same budget
    that already limits every other network's traffic too — AND, since
    T-028, the per-net CALLS cap recorded on that same key for every
    admitted call, hit or miss, and never released: hits used to be
    entirely free on a collapsed bucket once misses stopped growing."""
    now = time.monotonic()
    host = _get_client_ip(request)
    try:
        addr = ipaddress.ip_address(host)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            host = str(addr.ipv4_mapped)  # T-037: a mapped client keys like its plain IPv4 address and /24
    except ValueError:
        host = "__no_ip__"  # no real peer, or unparseable — one shared, cappable bucket (T-012)
    net = _track_rate_net_key(host)
    collapsed = host == "__no_ip__" or (
        _TRACK_RATE_COLLAPSED_PROXY
        and not auth_routes._TRUSTED_PROXY_IPS
        and bool(request.headers.get("X-Forwarded-For"))
    )

    def live(calls: Iterable[float]) -> list[float]:
        return [t for t in calls if now - t < _TRACK_RATE_WINDOW_S]

    for bucket in (_track_rate_ip_calls, _track_rate_ip_misses, _track_rate_net_misses, _track_rate_net_calls):
        if len(bucket) > _TRACK_RATE_SWEEP_ABOVE:
            for stale in [h for h, calls in bucket.items() if not live(calls)]:
                del bucket[stale]
    calls = live(_track_rate_ip_calls.get(host, ()))
    misses = live(_track_rate_ip_misses.get(host, ()))
    net_misses = live(_track_rate_net_misses.get(net, ()))
    net_calls = live(_track_rate_net_calls.get(net, ()))
    if (
        (not collapsed and len(calls) >= _TRACK_RATE_MAX_CALLS_PER_IP)
        or (not collapsed and len(misses) >= _TRACK_RATE_MAX_MISSES_PER_IP)
        or len(net_misses) >= _TRACK_RATE_MAX_MISSES_PER_NET
        or len(net_calls) >= _TRACK_RATE_MAX_CALLS_PER_NET
    ):
        return None
    if not collapsed:
        calls.append(now)
        misses.append(now)
    net_misses.append(now)
    net_calls.append(now)
    _track_rate_ip_calls[host] = calls
    _track_rate_ip_misses[host] = misses
    _track_rate_net_misses[net] = net_misses
    _track_rate_net_calls[net] = net_calls
    return host, now


def _release_miss(buckets: dict[str, list[float]], key: str, stamp: float) -> None:
    """Drop one reserved stamp from `buckets[key]`, and the key itself once its
    bucket is empty — a released reservation leaves nothing behind for the
    sweep to collect."""
    bucket = buckets.get(key)
    if bucket is None:
        return
    with contextlib.suppress(ValueError):
        bucket.remove(stamp)
    if not bucket:
        del buckets[key]


def _track_rate_hit(host: str, stamp: float) -> None:
    """Release the miss reserved at arrival: the code was real."""
    _release_miss(_track_rate_ip_misses, host, stamp)
    _release_miss(_track_rate_net_misses, _track_rate_net_key(host), stamp)


async def _log_tracking_view(project_id: int, now: datetime) -> None:
    """Runs after the response, on its own session: a held write lock must
    never delay the public page. The log must never break the page it measures."""
    try:
        async with core_database.async_session() as session:
            await tracking_service.log_view(session, project_id, now)
    except Exception:  # noqa: BLE001
        logger.warning("tracking view log failed for project %s", project_id, exc_info=True)


async def _post_lta_comment(project_id: int, lta: str, invoice_id: str | None = None) -> None:
    """Note the shipping LTA on the card's Books invoice. Runs after the response, on its own
    session, and never fails anything: Books has no waybill field, so the comment is a courtesy copy."""
    try:
        async with core_database.async_session() as session:
            if invoice_id is None:
                project = await session.get(AitoProject, project_id)
                # quote_invoiced gates the Books read: most shipped cards are not invoiced yet.
                if project is None or not project.quote_invoiced or not project.quote_id:
                    return
                invoices = await zoho_service.list_project_invoices(session, project.quote_id, project.client_id or "")
                invoice_id = invoices[0]["id"] if invoices else ""
            if not invoice_id:
                return
            await zoho_service.add_invoice_comment(session, invoice_id, f"LTA Air Tahiti : {lta}")
    except Exception as e:  # noqa: BLE001
        logger.warning("Aito: could not note LTA on the invoice of project %s: %s", project_id, e)


@router.get("/tracking-code/{code}", response_model=AitoTrackingCodeResponse)
async def get_tracking_code_card(
    code: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """The board search's code-de-suivi lookup: which card (active or trashed)
    holds this code. The token is never sent with the board, so the search asks
    here; the answer is only an id, never the token. Ahead of `/{project_id}`."""
    token = normalize_token(code.strip())
    project_id = (
        (await db.execute(select(AitoProject.id).where(AitoProject.tracking_token == token))).scalar_one_or_none()
        if token
        else None
    )
    return AitoTrackingCodeResponse(project_id=project_id)


@router.get("/track/{token}", response_model=AitoTrackingResponse)
async def get_tracking(
    token: str,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> AitoTrackingResponse | JSONResponse:
    """The client's public tracking page. No auth: the token IS the
    credential (a 6-character code, unique-indexed, normalised on lookup
    so case and look-alike letters never matter), and the auth middleware
    exempts this prefix. Declared ahead of the `/{project_id}` routes so
    `track` is never parsed as an id. Unknown, trashed, closed and expired
    links all get the same 404; past the rate limit everything is a 429."""
    response.headers["Cache-Control"] = "no-store"
    admitted = _track_rate_limited(request)
    if admitted is None:
        return JSONResponse(
            status_code=429,
            content={"detail": "Trop de tentatives"},
            headers={"Cache-Control": "no-store", "Retry-After": "60"},
        )
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        found = await compute_tracking(db, token, await _shipping_names(db), await _island_labels(db), now)
    except BaseException:
        # A lookup that raised or was cancelled never answered hit-or-miss, so it is no guess:
        # hand the reservation back (the CALLS ceilings stay counted) and let the error through.
        _track_rate_hit(*admitted)
        raise
    if found is None:
        # The miss reserved at arrival stands, unless the code is a sales order's: its link has the same
        # shape, so the page asks here first and a customer opening their order is no guesser.
        if await order_board_tracking.order_of(db, token) is not None:
            _track_rate_hit(*admitted)
        # Not `raise HTTPException`: FastAPI's exception handler builds a
        # fresh JSONResponse that drops the `response` object's headers
        # entirely, so the no-store guarantee would silently vanish on the
        # majority of real traffic (unknown/trashed/expired links).
        return JSONResponse(
            status_code=404, content={"detail": "Lien introuvable"}, headers={"Cache-Control": "no-store"}
        )
    _track_rate_hit(*admitted)
    project_id, data = found
    background_tasks.add_task(_log_tracking_view, project_id, now)
    return data


async def _with_books_quote_snapshot(db: AsyncSession, payload: AitoProjectCreate) -> AitoProjectCreate:
    """An import's quote snapshot, re-read from Books rather than taken from the body.

    T-061: the browser posts the figures the preview showed, but nothing tied
    them to ``quote_id`` — an aito:create principal could post any
    quote_number/quote_total and the import wake would mint a Heimdall payment
    link for that amount under that reference (and a paid link accepts the
    quote). So the Books-owned snapshot fields are overwritten with Books'
    values, derived through ``build_preview`` exactly as the preview the drawer
    rendered derives them — for an honest client nothing changes. The
    operator's own fields (description, tasks, contact coordinates, shipping,
    due date) are left alone. The payload is re-validated so Books' values go
    through the same schema rules (unknown statuses degrade to None, https
    quote_url, bounds) the posted ones did.

    A hand-made card (no quote_id) makes no Books call and has any posted
    quote_number/quote_date/quote_total/quote_url dropped (T-581): its snapshot
    only ever comes from the sync worker's own create, since the payment-link
    pass mints from those fields. Books unreachable, throttling, or not knowing the quote refuses the
    create: an import whose figures cannot be confirmed is not stored.
    """
    if payload.quote_id is None:
        return payload.model_copy(
            update={"quote_number": None, "quote_date": None, "quote_total": None, "quote_url": None}
        )
    try:
        estimate = await zoho_service.get_estimate(db, payload.quote_id)
        quote_url = await zoho_service.books_app_url(db, payload.quote_id)
    except ZohoNotConfiguredError:
        # 503, not this module's usual 409: the import drawer reads a 409 on
        # create as "this quote already has a card".
        raise HTTPException(status_code=503, detail="Zoho is not configured") from None
    except ZohoNotFound:
        raise HTTPException(status_code=404, detail="Quote not found in Zoho Books") from None
    except ZohoUpstreamError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    preview = build_preview(estimate, None, quote_url)
    if preview["discount_issues"]:
        # The drawer blocks this already; here for a client that skipped it.
        # The first push would rebuild the lines without the discount.
        raise HTTPException(status_code=422, detail="This quote carries a discount the card cannot hold exactly")
    quote = preview["quote"]
    books_fields = {
        "quote_number": quote["number"],
        "quote_date": quote["date"],
        "quote_total": quote["total"],
        "quote_status": quote["status"],
        "quote_url": quote["url"],
    }
    if preview["client"]["id"]:
        books_fields["client_id"] = preview["client"]["id"]
    try:
        return AitoProjectCreate.model_validate({**payload.model_dump(exclude_unset=True), **books_fields})
    except ValidationError as e:
        raise RequestValidationError(e.errors()) from e


async def _validate_create_payload(
    db: AsyncSession,
    payload: AitoProjectCreate,
    current_user: User | None,
) -> dict:
    """Permission, contact and shipping checks for create_project; returns the validated shipping fields.

    The duplicate-quote check is not here: create_project runs it before the
    Books re-read (T-070), since it keys on ``quote_id``, which Books never
    overwrites."""
    if (
        payload.quote_status in ("accepted", "declined")
        and current_user is not None
        and not current_user.has_permission(Permission.AITO_UPDATE.value)
    ):
        # 'accepted'/'declined' are DECISIONS: the same trust boundary
        # `POST /{id}/quote-status` enforces with Permission.AITO_UPDATE.
        # Without this, aito:create alone (a real, supportable group
        # configuration — see the denylist comment on Permission.AITO_CREATE
        # in core/auth.py) could stamp a decided status on an imported quote
        # here and let the sync worker push it straight onto a live Zoho
        # estimate, bypassing set_quote_status's actor recording and 409
        # terminal-transition guards entirely.
        # `current_user is None` means auth is disabled (the only way an
        # AITO_CREATE-gated request reaches this body with no user — API
        # keys are denylisted for AITO_CREATE, see core/auth.py) and the
        # dependency above already granted unconditional access, so this
        # check stays silent for that case too, same as everywhere else in
        # this file.
        raise HTTPException(
            status_code=403,
            detail="quote_status 'accepted'/'declined' requires the aito:update permission",
        )
    if payload.quote_id is None and not (
        (payload.client_phone or "").strip()
        or (payload.client_email or "").strip()
        or (payload.client_social_handle or "").strip()
    ):
        # Every hand-created project must be reachable on SOME channel — walk-in
        # included, whose coordinates live on the project row rather than in
        # Zoho. A social handle counts: some clients are only ever reached on
        # Messenger or Instagram, and the pairing validator has already
        # guaranteed a non-blank handle carries a network. Imports are exempt:
        # an existing Zoho quote's contact may carry none of the three.
        raise HTTPException(status_code=400, detail="Client must have a phone, an email or a social handle")
    create_fields = payload.model_dump(exclude_unset=True)
    rates = {}
    if _mentions_shipping(create_fields):
        rates = await _shipping_rates(db)
    return _validated_shipping(create_fields, rates)


async def _record_creation_events(
    db: AsyncSession,
    project: AitoProject,
    payload: AitoProjectCreate,
    current_user: User | None,
) -> None:
    """The up-to-three timeline entries a freshly created project can carry."""
    await record(
        db,
        project.id,
        "project.created",
        actor_class="user",
        actor_name=_actor(current_user),
        subject_type="project",
        subject_id=project.id,
        detail={"imported_from": project.quote_number} if project.quote_number else None,
    )
    if project.due_date:
        await record(
            db,
            project.id,
            "project.due.set",
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="project",
            subject_id=project.id,
            changes=[{"field": "due_date", "from": None, "to": project.due_date}],
        )
    if payload.quote_status in ("accepted", "declined"):
        # Only reachable with a quote_id (the schema's
        # _decided_status_needs_a_quote_id validator gates the other
        # case), i.e. a genuine import of an already-decided Books quote.
        # Not routed through adopt_quote_status: that helper also stamps
        # quote_accepted_at, which must stay NULL for an import (see the
        # column comment on AitoProject.quote_accepted_at — the decision
        # already happened at some past, unknown moment in Books, so a
        # fresh "now" stamp would misdate it and desync the card's age
        # from its real history). This call exists only so the decision
        # has an actor on the timeline, same as the dedicated
        # /quote-status route records for a hand-made card.
        #
        # detail.cause = "import" marks it as a backfilled decision whose
        # occurred_at is the import moment, NOT the moment the client
        # decided. aito_stats skips these rows for exactly that reason —
        # without the marker an import would credit the import week with a
        # sale (and an invoiced total) that happened weeks earlier.
        await record(
            db,
            project.id,
            f"quote.{payload.quote_status}",
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="project",
            subject_id=project.id,
            detail={"cause": "import"},
        )


async def _create_description(
    request: Request, db: AsyncSession, payload: AitoProjectCreate, current_user: User | None
) -> str:
    """The description a new card is born with.

    The drawer only asks OpenRouter for a summary when its Client section
    OPENS with tasks the last summary did not describe. An operator who picks
    the client first and types the work afterwards — or edits the work with
    the Client section already open — therefore reaches Create with a summary
    of some earlier task list, or with the drawer's fallback enumeration while
    a request is still in flight. Rather than teach the drawer every ordering,
    it flags the text as stale (`regenerate_description`) and the card is
    summarised here, from the tasks actually being created, before anything is
    written. Never over a hand-edit: the drawer only sets the flag when the
    operator has not touched the text.

    Best effort, never a refusal: the card is the point of the request and the
    sentence on it is not. An unconfigured or failing OpenRouter, or a
    principal past the shared AI budget, keeps the description as sent.
    """
    sent = payload.description.strip()
    if not payload.regenerate_description or not payload.tasks:
        return sent
    try:
        _check_ai_rate_limit(request, current_user)
        summary, _model = await summarize_tasks(db, [t.model_dump() for t in payload.tasks])
    except HTTPException as e:
        if e.status_code != 429:
            raise
        return sent
    except (OpenRouterNotConfiguredError, OpenRouterUpstreamError):
        return sent
    return summary.strip() or sent


@router.post("/", response_model=AitoProjectResponse, status_code=201)
async def create_project(
    payload: AitoProjectCreate,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_CREATE),
):
    # T-070: a quote that already has an active card is refused before the
    # Books re-read, so a duplicate import gets its 409 even when Books is
    # unreachable or Zoho is unconfigured. It keys on quote_id, a field the
    # snapshot never overwrites; every Books-dependent check stays after it.
    await _reject_duplicate_quote(db, payload.quote_id)
    payload = await _with_books_quote_snapshot(db, payload)
    shipping = await _validate_create_payload(db, payload, current_user)
    # Before any write: the summary is a network round trip, and nothing here
    # should hold a dirty session open through one.
    description = await _create_description(request, db, payload, current_user)
    # New cards land on top of the quote column: shift existing cards down.
    for row in await _active_in_column(db, "devis"):
        row.position += 1
    created_at = _imported_created_at(payload.quote_id, payload.quote_date)
    project = AitoProject(
        description=description,
        board_column="devis",
        position=0,
        client_id=payload.client_id,
        client_name=payload.client_name,
        client_phone=payload.client_phone,
        client_email=payload.client_email,
        client_is_company=payload.client_is_company,
        client_social_network=payload.client_social_network,
        client_social_handle=payload.client_social_handle,
        client_contact_person_id=payload.client_contact_person_id,
        client_contact_name=payload.client_contact_name,
        quote_id=payload.quote_id,
        quote_number=payload.quote_number,
        quote_date=payload.quote_date,
        quote_total=payload.quote_total,
        quote_url=payload.quote_url,
        quote_salesperson=payload.quote_salesperson,
        due_date=payload.due_date.isoformat() if payload.due_date else None,
        priority=payload.priority,
        quote_status=payload.quote_status,
        # None when auth is disabled, and for API-key requests — the dependency
        # returns None for both rather than a synthetic user.
        created_by=current_user.username if current_user else None,
        # Absent unless an import backdates it — an explicit None would write a
        # NULL rather than fall through to the column's server default.
        **({"created_at": created_at} if created_at else {}),
        **(shipping or {}),
    )
    # An import of a quote Books already sent (or decided) carries no
    # adoption event, so stamp the clock here: the same instant the import
    # backdates created_at to, or now for a hand-made card posted with an
    # away status. Never for a bare draft — it has not left the shop.
    if payload.quote_status in AWAY_STATUSES or payload.quote_status in ("accepted", "declined"):
        project.quote_sent_at = created_at or utc_now_naive()
    # A new card starts with its customer account's tax; an imported quote keeps the one Books has.
    if payload.client_id and not payload.quote_id:
        default_tax = (await aito_tax.customer_defaults(db)).get(payload.client_id)
        if default_tax:
            project.tax_id, project.tax_pct = default_tax.get("tax_id"), default_tax.get("pct")
    for task_payload in payload.tasks:
        _reject_ticks_without_acceptance(payload.quote_status, task_payload.model_dump())
    db.add(project)
    if payload.quote_id is None:
        # A payload with no quote_id is a genuine new job: mark it pending so
        # the worker creates its estimate. A payload that already carries a
        # quote_id came through the Import flow — the imported project is by
        # definition already in sync with that quote (its tasks were derived
        # FROM it), so marking pending here would have the worker take the
        # UPDATE path within one tick and PUT a freshly-regenerated
        # line_items array onto a real customer estimate nobody has touched
        # yet: hand-typed rows deleted, names/SKUs reverted to catalogue
        # values, tax forced onto every line. The user's first real edit
        # marks it pending as normal, and the worker's next tick regenerates
        # the WHOLE line_items array from the project's current tasks —
        # `_update_quote` always rebuilds the full array, it does not diff —
        # and pushes that.
        _mark_pending(project)
    # Flush so the project has an id the tasks can reference; one commit still
    # covers both, so a failure creates neither.
    #
    # The flush (an INSERT of `project`) is the earliest point a concurrent
    # writer's own commit of the same active quote_id can be felt: SQLite
    # enforces the partial unique index immediately, per-statement, not
    # deferred to COMMIT — and every DB call from here on (this flush,
    # record()'s own flush, and any autoflush a later SELECT triggers on the
    # dirty `project` row) can be the one that surfaces it. Everything down to
    # the final commit is wrapped in the same try so none of those spots can
    # leak the race as an unhandled 500.
    try:
        await db.flush()
        await _record_creation_events(db, project, payload, current_user)
        # After the creation events, so importing a decided quote does not
        # notify its own creator.
        await auto_watch(db, project.id, current_user.id if current_user else None)
        new_tasks = [
            AitoTask(project_id=project.id, position=position, **task_payload.model_dump())
            for position, task_payload in enumerate(payload.tasks)
        ]
        db.add_all(new_tasks)
        # The tasks were just inserted from the payload, so they are already in
        # hand: summarise them rather than reading them back.
        summary = summarise(new_tasks)
        await _apply_rules(db, project, summary, actor=_actor(current_user))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if _is_duplicate_active_quote_error(exc):
            raise HTTPException(status_code=409, detail=_DUPLICATE_QUOTE_DETAIL) from exc
        raise
    # After the commit, never before: the sync worker reads through its own
    # session, and a wake racing an uncommitted row drains nothing.
    #
    # BOTH branches wake the loop. An import owes Books nothing (it was not
    # marked pending above, and the drain's `run_sync_once(pending_only=True)`
    # only ever pushes rows in the `pending` state, so the wake costs no Books
    # call) — but it owes Heimdall a payment link exactly like a hand-made
    # card, and the link is minted by the change drain the same wake runs
    # (`reconcile_payment_links(changes_only=True)`). Waking only the
    # own-quote branch, as this once did, left an imported quote with no link
    # until the next full tick, up to `aito_quote_poll_seconds` later — which
    # the operator reads as "no payment link on an imported quote".
    request_immediate_sync(project.id)
    await _broadcast_changed("create", project.id, _actor(current_user))
    await db.refresh(project)
    return await _project_response(db, project, summary)


# T-043: the three OpenRouter-backed routes below (summarize, proofread,
# pickup-message) each bill one completion per call and had no throttle at
# all — proofread fires on every field blur, so a caller pasting into several
# fields in a row (or any client on an auth-disabled install) could run the
# bill up arbitrarily. A tiny in-process sliding window, not mfa.py's
# DB-backed check_rate_limit/AuthRateLimitEvent: that primitive counts FAILED
# auth attempts in an auth-specific event log, and reusing it here would mean
# adding a new EventType to a shared model for something that has nothing to
# do with login failures. 30 calls / 60s is generous enough that an operator
# actually editing a card — even one proofreading every field on a big task
# list — never hits it, while still bounding a runaway loop or an
# auth-disabled install being hammered.
_AI_RATE_LIMIT_WINDOW_S = 60.0
_AI_RATE_LIMIT_MAX_CALLS = 30
_AI_RATE_LIMIT_DETAIL = "Too many AI requests. Please wait a moment and try again."
# Spec §7.1: the panel's Retry button. Its own, much smaller budget in its own
# bucket — a Retry mints or polls a link at Heimdall, so it must not be
# click-spammable, and it must not eat (or be starved by) the AI budget.
_PAYMENT_LINK_REFRESH_MAX_CALLS = 10
_PAYMENT_LINK_REFRESH_DETAIL = "Too many payment link refreshes. Please wait a moment and try again."
_FORCE_SYNC_MAX_CALLS = 6
_FORCE_SYNC_DETAIL = "Too many force syncs. Please wait a moment and try again."
# T-024: the client-rating read. Not billed like a completion, but every
# cache miss costs up to two Books calls for a caller-named id, so it gets
# its own bucket and its own (larger) budget: an operator opening cards and
# picking clients produces one request per card and per contact, each cached
# five minutes in the browser and an hour on the server, so 60 a minute is
# far past any human pace while still bounding an id-scanning loop.
_CLIENT_RATING_MAX_CALLS = 60
_CLIENT_RATING_DETAIL = "Too many client rating requests. Please wait a moment and try again."
# T-025: the draft above is throttled because it is billed; recording a sent
# pickup SMS is throttled to bound timeline spam. Ten a minute is far past
# the human pace.
_PICKUP_SMS_MAX_CALLS = 10
_PICKUP_SMS_DETAIL = "Too many pickup SMS sends. Please wait a moment and try again."
# T-064: the quote and invoice emails. Each send mails the client from the
# company's Zoho account and spends the Books daily API/email quota the sync
# worker also lives on, so both routes share one bucket at the pickup SMS's
# human pace.
_ZOHO_EMAIL_MAX_CALLS = 10
_ZOHO_EMAIL_DETAIL = "Too many email sends. Please wait a moment and try again."
# "<bucket>:<principal>" -> call timestamps (module's own `time.monotonic`,
# see below). One dict, one window, one bucket per rate-limited concern.
_ai_rate_limit_calls: dict[str, list[float]] = {}
# More keys than this and the ones with no timestamp left inside the window
# are swept: every bucket shares _AI_RATE_LIMIT_WINDOW_S, so a key with
# nothing newer than that is dead regardless of which bucket it belongs to.
# Gated on size rather than swept every call for the same reason
# _TRACK_RATE_SWEEP_ABOVE is: a distinct principal/bucket pair that stops
# calling would otherwise sit in the dict for the life of the process.
_AI_RATE_LIMIT_SWEEP_ABOVE = 200


def _ai_rate_limit_key(request: Request, current_user: User | None) -> str:
    """One bucket per authenticated user; per client IP when auth is disabled
    (or the caller authenticated via an API key, which the any-of permission
    checker also surfaces as `None` — see require_any_permission_if_auth_enabled).

    T-032: the IP is resolved through auth.py's proxy-aware `_get_client_ip`,
    not the raw TCP peer — behind a reverse proxy the latter is the proxy
    for every anonymous caller, so the whole shop's AI/counter-payment
    budget would silently collapse onto one bucket, exactly the hazard
    `_track_rate_limited` above already guards against for the tracking
    limiter. `_get_client_ip` only trusts X-Forwarded-For from a peer listed
    in TRUSTED_PROXY_IPS, so an unconfigured/direct install (and an
    untrusted peer's forged header) still resolves the same address as
    before."""
    if current_user is not None:
        return f"user:{current_user.id}"
    host = _get_client_ip(request) if request.client else "unknown"
    return f"ip:{host}"


def _check_rate_limit(request: Request, current_user: User | None, *, bucket: str, max_calls: int, detail: str) -> None:
    """Raise 429 once a principal exceeds `max_calls` calls to `bucket` in
    _AI_RATE_LIMIT_WINDOW_S seconds. Enforced before the expensive call the
    budget is protecting (the OpenRouter request, the Heimdall round trip).

    `bucket` prefixes the principal key so each concern gets its OWN sliding
    window: exhausting the AI budget must not disable the panel's Retry, and
    vice versa.

    Reads the clock through the module's own `time` name (`time.monotonic()`)
    rather than importing `monotonic` directly, so a test can rebind
    `aito_routes.time` to a fake clock. Never patch the real
    `time.monotonic` in an async test — asyncio's own loop internals
    (timeouts, call_later) depend on it too.
    """
    key = f"{bucket}:{_ai_rate_limit_key(request, current_user)}"
    now = time.monotonic()
    if len(_ai_rate_limit_calls) > _AI_RATE_LIMIT_SWEEP_ABOVE:
        for stale in [
            k for k, calls in _ai_rate_limit_calls.items() if not any(now - t < _AI_RATE_LIMIT_WINDOW_S for t in calls)
        ]:
            del _ai_rate_limit_calls[stale]
    calls = _ai_rate_limit_calls.setdefault(key, [])
    calls[:] = [t for t in calls if now - t < _AI_RATE_LIMIT_WINDOW_S]
    if len(calls) >= max_calls:
        raise HTTPException(status_code=429, detail=detail)
    calls.append(now)


def _check_ai_rate_limit(request: Request, current_user: User | None) -> None:
    """The OpenRouter budget: _AI_RATE_LIMIT_MAX_CALLS per principal per window."""
    _check_rate_limit(
        request,
        current_user,
        bucket="ai",
        max_calls=_AI_RATE_LIMIT_MAX_CALLS,
        detail=_AI_RATE_LIMIT_DETAIL,
    )


def _check_payment_link_refresh_rate_limit(request: Request, current_user: User | None) -> None:
    """The panel Retry budget (spec §7.1): 10 per principal per minute."""
    _check_rate_limit(
        request,
        current_user,
        bucket="payment_link_refresh",
        max_calls=_PAYMENT_LINK_REFRESH_MAX_CALLS,
        detail=_PAYMENT_LINK_REFRESH_DETAIL,
    )


@router.post("/summarize", response_model=AitoSummarizeResponse)
async def summarize_project(
    payload: AitoSummarizeRequest,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_CREATE),
):
    """French project summary for the create drawer. Registered before the
    /{project_id} routes on purpose — a literal segment after a parametric
    route would 422 instead of matching."""
    _check_ai_rate_limit(request, current_user)
    try:
        summary, model = await summarize_tasks(db, [t.model_dump() for t in payload.tasks])
    except OpenRouterNotConfiguredError:
        raise HTTPException(status_code=409, detail="OpenRouter is not configured") from None
    except OpenRouterUpstreamError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    return AitoSummarizeResponse(summary=summary, model=model)


@router.post("/proofread", response_model=AitoProofreadResponse)
async def proofread_field(
    payload: AitoProofreadRequest,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = Depends(
        # Any-of, not AITO_CREATE alone: the same field component serves the
        # create drawer and the detail panel's edit mode, and a user who may
        # only update existing projects must still get their spelling fixed.
        require_any_permission_if_auth_enabled(Permission.AITO_CREATE, Permission.AITO_UPDATE)
    ),
):
    """Spell-check one task field's French, on blur. Registered before the
    /{project_id} routes for the same reason /summarize is — a literal segment
    after a parametric route would 422 instead of matching."""
    _check_ai_rate_limit(request, current_user)
    try:
        corrected, model = await proofread_text(db, payload.text)
    except OpenRouterNotConfiguredError:
        raise HTTPException(status_code=409, detail="OpenRouter is not configured") from None
    except OpenRouterUpstreamError as e:
        # The field swallows this on purpose (the user's own text simply
        # stands), so the server log is the only place the reason survives.
        logger.warning("Aito proofread failed upstream: %s", e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    return AitoProofreadResponse(text=corrected, model=model)


# The import keeps the whole upload in memory for the life of its slice job (a project .3mf is a few hundred MB at most).
_IMPORT_3MF_MAX_BYTES = 512 * 1024 * 1024

# Refuses an over-cap body from its Content-Length, before Starlette spools it (as the file-drop route does).
# shortcut: that gate caps at library_max_upload_bytes; a body between 512 MB and a higher setting is still
# spooled before the check below refuses it. Give the helper a cap argument if that setting is ever raised.
_import_router = APIRouter(route_class=content_length_capped_route(Permission.AITO_CREATE))


@_import_router.post("/import-3mf", status_code=202)
async def start_3mf_import(
    file: UploadFile = File(...),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_CREATE),
):
    """Slice a Bambu Studio project .3mf in the background for the create drawer, which turns
    each plate into a print task (design 2026-11-14). Nothing is stored. Poll the GET below."""
    from backend.app.core.config import settings
    from backend.app.services import aito_3mf_import as importer
    from backend.app.services.actor import actor_user_id
    from backend.app.services.slice_dispatch import http_exception_to_job_error, slice_dispatch

    filename = file.filename or ""
    if not filename.lower().endswith(".3mf"):
        raise HTTPException(status_code=400, detail="Only .3mf files can be imported")
    max_bytes = min(_IMPORT_3MF_MAX_BYTES, settings.library_max_upload_bytes)
    source = await file.read(max_bytes + 1)
    if len(source) > max_bytes:
        raise HTTPException(status_code=413, detail="The .3mf is too large")
    try:
        await asyncio.to_thread(importer.check_importable, source)
    except importer.Import3mfError as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc

    async def _run(job_id: int) -> dict:
        try:
            async with core_database.async_session() as task_db:
                sliced = await importer.slice_source(task_db, source, filename, job_id)
            return {"plates": await asyncio.to_thread(importer.plate_facts, source, sliced)}
        except importer.Import3mfError as exc:
            raise http_exception_to_job_error(HTTPException(exc.status_code, exc.detail)) from exc

    job = await slice_dispatch.enqueue(
        kind="aito_import", source_id=0, source_name=filename, owner_id=actor_user_id(current_user), run=_run
    )
    return {"job_id": job.id}


router.include_router(_import_router)  # here, so the route stays ahead of the `/{project_id}` ones


@router.get("/import-3mf/{job_id}")
async def get_3mf_import(
    job_id: int,
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """Progress, then the plate facts, of an import this caller started. 404 for anyone else's."""
    from backend.app.services.actor import actor_user_id
    from backend.app.services.slice_dispatch import slice_dispatch

    job = slice_dispatch.get(job_id)
    if job is None or job.kind != "aito_import" or job.owner_id != actor_user_id(current_user):
        raise HTTPException(status_code=404, detail="Import not found or expired")
    percent = (job.progress or {}).get("total_percent")
    return {
        "status": job.status,
        "percent": round(percent) if isinstance(percent, (int, float)) else None,
        "filename": job.source_name,
        "plates": (job.result or {}).get("plates") if job.status == "completed" else None,
        "error": job.error_detail if job.status == "failed" else None,
    }


@router.delete("/import-3mf/{job_id}", status_code=204)
async def cancel_3mf_import(
    job_id: int,
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """Stop the slice of an import this caller started, so an abandoned one frees its upload and slice slot.
    204 for an own job in any state (a finished one is left as is), 404 for anyone else's or an expired one."""
    from backend.app.services.actor import actor_user_id
    from backend.app.services.slice_dispatch import slice_dispatch

    job = slice_dispatch.get(job_id)
    if job is None or job.kind != "aito_import" or job.owner_id != actor_user_id(current_user):
        raise HTTPException(status_code=404, detail="Import not found or expired")
    slice_dispatch.cancel(job_id)


@router.get("/taxes", response_model=AitoTaxesResponse)
async def list_taxes(
    client_id: str | None = Query(default=None, max_length=50),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """The sales taxes a card may use, from Books. Registered before /{project_id} (see /shipping/services)."""
    try:
        default_id, taxes = await aito_tax.sales_taxes(db)
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    customer = (await aito_tax.customer_defaults(db)).get(client_id or "") if client_id else None
    return AitoTaxesResponse(
        default_tax_id=default_id,
        taxes=[AitoTax(**t) for t in taxes],
        customer_tax_id=(customer or {}).get("tax_id"),
    )


@router.get("/shipping/services", response_model=AitoShippingServicesResponse)
async def list_shipping_services(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """The five air-freight services, their islands and their Books rates.

    Registered before the /{project_id} routes on purpose — a literal segment
    after a parametric route would 422 instead of matching (FastAPI would try
    to parse "shipping" as a project_id). Same reason /summarize sits where it
    does.

    The island list is app data and is always served; only the rates need
    Zoho.
    """
    catalogue = await zoho_service.get_shipping_catalogue(db)
    return AitoShippingServicesResponse(
        catalogue_resolved=bool(catalogue),
        services=[
            AitoShippingService(
                key=service,
                name=catalogue[service].name if service in catalogue else SERVICE_LABELS[service],
                rate=catalogue[service].rate if service in catalogue else None,
                islands=[AitoShippingIsland(key=key, label=label) for key, label in islands],
            )
            for service, islands in grouped_islands()
        ],
    )


@router.get("/{project_id}/tasks", response_model=list[AitoTaskResponse])
async def list_tasks(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    # Any status: the tasks of a trashed card are still read.
    if await db.get(AitoProject, project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    stmt = select(AitoTask).where(AitoTask.project_id == project_id).order_by(AitoTask.position, AitoTask.id)
    return [_task_to_response(t) for t in (await db.execute(stmt)).scalars().all()]


@router.get("/{project_id}/events", response_model=AitoEventPage)
async def list_events(
    project_id: int,
    depth: Literal["story", "detail", "everything"] = "detail",
    before: int | None = None,
    before_at: datetime | None = None,
    limit: int = 50,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
) -> AitoEventPage:
    """This project's timeline, newest first.

    Ordered by occurred_at then id, so the cursor must be the PAIR
    (occurred_at, id), not id alone. An id-only cursor is only equivalent to
    the compound sort while id order and occurred_at order agree, and the
    backfill breaks that: it inserts each project's synthesised
    'project.created' row with a freshly-assigned HIGH id but an OLD
    occurred_at (the project's own created_at, possibly years earlier than
    every organic event). Filtering on `id < before` alone makes that row's
    id un-crossable — the cursor only ever shrinks past it — so it would never
    appear on any page, not merely be mis-ordered. Keying on both halves keeps
    the cursor stable when several events share a timestamp (also routine
    after a backfill) while still reaching rows whose id and occurred_at
    disagree.
    """
    project = await db.get(AitoProject, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")

    if (before is None) != (before_at is None):
        raise HTTPException(status_code=422, detail="The cursor needs both 'before' and 'before_at'")

    limit = max(1, min(limit, 200))
    query = (
        select(AitoEvent)
        .where(AitoEvent.project_id == project_id, AitoEvent.kind.in_(kinds_for_depth(depth)))
        .order_by(AitoEvent.occurred_at.desc(), AitoEvent.id.desc())
        .limit(limit + 1)  # one extra row is how has_more is answered without a count
    )
    if before is not None:
        query = query.where(
            or_(AitoEvent.occurred_at < before_at, and_(AitoEvent.occurred_at == before_at, AitoEvent.id < before))
        )

    rows = list((await db.execute(query)).scalars().all())
    return AitoEventPage(
        events=[AitoEventResponse.model_validate(row) for row in rows[:limit]],
        has_more=len(rows) > limit,
    )


@router.post("/{project_id}/events", response_model=AitoEventResponse, status_code=201)
async def add_note(
    project_id: int,
    payload: AitoNoteCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
) -> AitoEventResponse:
    """Append a note to the timeline.

    Local only — notes are never pushed to Zoho. The kind and actor_class are
    fixed here rather than taken from the body: this is the one client-writable
    event, and a caller able to name its own kind could fabricate an acceptance.
    """
    await _get_active_project_or_404(db, project_id)

    event = await record(
        db,
        project_id,
        "note.added",
        actor_class="user",
        actor_name=_actor(current_user),
        subject_type="project",
        subject_id=project_id,
        note=payload.note,
    )
    await db.commit()
    await _broadcast_changed("comment", project_id, _actor(current_user))
    await db.refresh(event)
    return AitoEventResponse.model_validate(event)


@router.get("/{project_id}/invoice")
async def get_invoice(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
) -> AitoInvoiceResponse | None:
    """The invoice Books raised from this project's quote, if there is one.

    Read live rather than from a stored snapshot — see ``AitoInvoiceResponse``
    for why. That makes this the one Aito card that needs Zoho reachable.

    Returns ``null``, not a 404, when the project simply has no invoice: that
    is the ordinary state of every quoted job that has not been billed yet,
    and a 404 would have the client treat the commonest case as an error. A
    404 here means the PROJECT does not exist, which is a different fact.

    A project with no ``quote_id`` short-circuits without touching Zoho. That
    is not just an optimisation: see ``list_project_invoices`` for what Books
    does with an empty ``estimate_id``.
    """
    project = await _get_live_project_or_404(db, project_id)
    if not project.quote_id:
        return None
    try:
        invoices = await zoho_service.list_project_invoices(db, project.quote_id, project.client_id or "")
        if not invoices:
            return None
        newest = invoices[0]
        url = await zoho_service.books_invoice_url(db, newest["id"])
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        # 502 for the same reason get_quote_pdf below uses it: the failure is
        # upstream, and that is what tells the operator to check Zoho rather
        # than this app's logs.
        logger.warning("Aito invoice lookup failed for project %s: %s", project_id, e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    return AitoInvoiceResponse(**newest, url=url, invoice_count=len(invoices))


async def _rollback_quietly(db: AsyncSession) -> None:
    """Roll back, swallowing any exception the rollback itself raises.

    For the paths past a real, irreversible act (an email or SMS already
    sent, an invoice already raised): a 500 there invites a retry that
    repeats the act, so not even a failed rollback (SQLite lock, cancelled
    task, whatever) may propagate. Swallowing it is safe: the only thing an
    unrolled-back session risks is ``get_db``'s own trailing commit raising
    PendingRollbackError, which a later rollback on the same path still gets
    a chance to clear. ``Exception``, not ``BaseException``: a cancellation
    still propagates.
    """
    try:
        await db.rollback()
    except Exception:  # noqa: BLE001 — see the docstring
        pass


def _retainer_fields(row: dict) -> dict:
    """The card's fields of a retainer row — everything but its ``url``.
    Picked explicitly rather than ``**row`` so the resolver may grow fields
    the card does not render."""
    return {
        "id": row["id"],
        "number": row["number"],
        "date": row["date"],
        "total": row["total"],
        "balance": row["balance"],
        "currency_code": row["currency_code"],
        "status": row["status"],
    }


async def _retainer_response(db: AsyncSession, row: dict) -> AitoRetainerInvoiceResponse:
    """A resolver row plus its Books deep link. Built explicitly rather than
    ``**row`` so the resolver may grow fields the card does not render."""
    return AitoRetainerInvoiceResponse(
        **_retainer_fields(row),
        url=await zoho_service.books_retainer_url(db, row["id"]),
    )


@router.get("/{project_id}/retainers", response_model=list[AitoRetainerInvoiceResponse])
async def get_retainers(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
) -> list[AitoRetainerInvoiceResponse]:
    """The retainer (deposit) invoices Books holds for this project's quote.

    Read live, like ``get_invoice`` — see ``AitoRetainerInvoiceResponse``.
    ``[]`` (not 404) for a project with no quote: that is the ordinary state
    of a hand-made card, and a 404 here means the PROJECT is missing.
    """
    project = await _get_live_project_or_404(db, project_id)
    if not project.quote_id:
        return []
    try:
        rows = await list_project_retainers(db, project)
        return [await _retainer_response(db, row) for row in rows]
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        logger.warning("Aito retainer lookup failed for project %s: %s", project_id, e)
        raise HTTPException(status_code=502, detail=str(e)) from e


@router.get("/{project_id}/invoice-deposits", response_model=AitoInvoiceDepositsResponse)
async def get_invoice_deposits(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
) -> AitoInvoiceDepositsResponse:
    """What the invoice row's Apply-deposit button offers: this quote's own
    unspent deposits and the open invoice. Live, like get_invoice."""
    project = await _get_active_project_or_404(db, project_id)
    try:
        invoice, credits = await project_deposits(db, project)
    except ZohoRateLimited as e:
        aito_quote_sync._arm_rate_limit_throttle(e)
        raise HTTPException(status_code=429, detail=str(e)) from e
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        logger.warning("Aito deposit lookup failed for project %s: %s", project_id, e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    return AitoInvoiceDepositsResponse(
        invoice=None
        if invoice is None
        else AitoInvoiceDepositsInvoice(
            id=str(invoice["id"]),
            number=str(invoice.get("number") or invoice["id"]),
            balance=float(invoice.get("balance") or 0),
            currency_code=str(invoice.get("currency_code") or ""),
        ),
        deposits=[AitoDepositCredit(id=c.id, number=c.number, applicable=c.applicable, total=c.total) for c in credits],
    )


@router.post("/{project_id}/invoice-deposits/apply", response_model=AitoInvoiceResponse)
async def apply_invoice_deposit(
    project_id: int,
    payload: AitoApplyDepositRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
) -> AitoInvoiceResponse:
    """Spend part or all of one of this quote's deposits on its open invoice.
    Every figure is re-read from Books; see aito_deposit_apply."""
    project = await _get_active_project_or_404(db, project_id)
    quote_id, client_id = project.quote_id or "", project.client_id or ""
    try:
        fresh = await apply_deposit(
            db,
            project,
            invoice_id=payload.invoice_id,
            retainer_id=payload.retainer_id,
            amount=payload.amount,
            actor_name=_actor(current_user),
        )
    except DepositNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except DepositAmountTooSmall as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except DepositAmountTooHigh as e:
        raise HTTPException(
            status_code=409, detail={"code": "amount_too_high", "message": str(e), "cap": round(e.cap, 2)}
        ) from e
    except DepositOutcomeUnknown as e:
        # The attempt is already on record; other boards must refetch too.
        await _broadcast_changed("invoice", project_id, _actor(current_user))
        raise HTTPException(status_code=502, detail={"code": "outcome_unknown", "message": str(e)}) from e
    except ZohoRateLimited as e:
        aito_quote_sync._arm_rate_limit_throttle(e)
        raise HTTPException(status_code=429, detail=str(e)) from e
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        logger.warning("Aito deposit apply failed for project %s: %s", project_id, e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    # The deposit is already applied; these only decorate the response, so a
    # Books failure degrades them rather than reporting the apply as failed.
    try:
        invoices = await zoho_service.list_project_invoices(db, quote_id, client_id)
    except (ZohoNotConfiguredError, ZohoUpstreamError):
        invoices = []
    try:
        url = await zoho_service.books_invoice_url(db, payload.invoice_id)
    except (ZohoNotConfiguredError, ZohoUpstreamError):
        url = ""
    await _broadcast_changed("invoice", project_id, _actor(current_user))
    return AitoInvoiceResponse(**fresh, url=url, invoice_count=len(invoices) or 1)


async def _resolve_project_retainer(db: AsyncSession, project: AitoProject, retainer_id: str) -> dict:
    """The chosen retainer, membership-checked server-side.

    The candidate set is ALWAYS resolved from the project's own quote;
    ``retainer_id`` only narrows it — it is checked for membership, never
    trusted — so it cannot reach another customer's retainer by walking ids.
    Same control, same 404-not-403 reasoning as ``_resolve_project_invoice``.
    Caller has already checked ``project.quote_id``.
    """
    rows = await list_project_retainers(db, project)
    row = next((r for r in rows if r["id"] == retainer_id), None)
    if row is None:
        raise HTTPException(status_code=404, detail="That retainer invoice is not one of this project's")
    return row


async def _get_live_project_or_404(db: AsyncSession, project_id: int) -> AitoProject:
    """The project, unless it is missing or soft-deleted — any other status is
    live. Unlike ``_get_active_project_or_404`` this is a primary-key ``get``,
    so it answers from the session's identity map when the row is loaded."""
    project = await db.get(AitoProject, project_id)
    if project is None or project.status == "deleted":
        raise HTTPException(status_code=404, detail="Project not found")
    return project


async def _load_project_with_quote_or_404(db: AsyncSession, project_id: int, *, push: bool = True) -> AitoProject:
    """The shared prologue of the three document-PDF routes: a live card,
    pushed, that has a Zoho quote — else the matching 404.

    ``push=False`` is the two email-content loaders' variant: the same
    checks, without waiting for a pending edit to reach Books."""
    project = await _get_live_project_or_404(db, project_id)
    # Before the quote_id check: a card whose quote is still being created is
    # pending too, and the wait is what gives it one.
    if push:
        await ensure_pushed(db, project)
    if not project.quote_id:
        raise HTTPException(status_code=404, detail="This project has no Zoho quote")
    return project


def _pdf_response(pdf: bytes, number_or_id: str) -> Response:
    """The shared response tail of the three document-PDF routes.

    inline, not attachment: the browser fetches this into a blob to drive its
    own print dialog, and a download prompt would defeat that. Built with the
    shared header helper rather than a hand-written header: the document
    number is client-supplied (quote_number) or upstream text (invoice and
    retainer numbers), and Starlette encodes response headers as latin-1 — a
    curly quote, em dash, or any other non-Latin-1 character in it would raise
    UnicodeEncodeError and turn this into an unhandled 500. Control characters
    are stripped first (_CONTROL_CHARS_RE): they are ASCII, so the helper's own
    non-ASCII stripping never touches them.
    """
    filename = _CONTROL_CHARS_RE.sub("", f"{number_or_id}.pdf")
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": build_content_disposition(filename, disposition="inline")},
    )


@router.get("/{project_id}/retainer.pdf")
async def get_retainer_pdf(
    project_id: int,
    retainer_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
) -> Response:
    """One of this project's retainer invoices, rendered as a PDF.

    A proxy returned whole, inline, for the reasons on ``get_quote_pdf``.
    ``retainer_id`` is required: unlike the invoice there is no "newest"
    default worth having, since the card always knows which row was clicked.
    """
    project = await _load_project_with_quote_or_404(db, project_id, push=_may_push(current_user))
    try:
        retainer = await _resolve_project_retainer(db, project, retainer_id)
        pdf = await zoho_service.get_retainer_invoice_pdf(db, retainer["id"])
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        logger.warning("Aito retainer PDF failed for project %s: %s", project_id, e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    return _pdf_response(pdf, retainer["number"] or retainer["id"])


async def _load_retainer_email_content(
    db: AsyncSession, project_id: int, retainer_id: str, *, rollback_on_error: bool = False
) -> tuple[AitoProject, dict, dict, str | None]:
    """Shared preamble for both retainer-email routes — the retainer twin of
    ``_load_invoice_email_content``, including the widening of recipients
    with the card's own ``client_email`` and the casing rule for the default.
    """
    project = await _load_project_with_quote_or_404(db, project_id, push=False)
    try:
        retainer = await _resolve_project_retainer(db, project, retainer_id)
        content = await zoho_service.get_retainer_email_content(db, retainer["id"])
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        logger.warning("Aito retainer email prefill failed for project %s: %s", project_id, e)
        if rollback_on_error:
            await db.rollback()
        raise _zoho_email_http_error(e) from e

    recipients = list(content["recipients"])
    client_email = (project.client_email or "").strip()
    if client_email and not any(r["email"].lower() == client_email.lower() for r in recipients):
        recipients.insert(0, {"email": client_email, "name": project.client_name or "", "contact_person_id": ""})
    default = next((r["email"] for r in recipients if r["email"].lower() == client_email.lower()), None) or (
        recipients[0]["email"] if recipients else None
    )
    return project, retainer, {**content, "recipients": recipients}, default


@router.get("/{project_id}/retainer-email", response_model=AitoRetainerEmailContent)
async def get_retainer_email(
    project_id: int,
    retainer_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """What Books would send if this retainer invoice were emailed now.
    Preview only; the send re-reads everything — see ``send_retainer_email``."""
    _project, retainer, content, default_email = await _load_retainer_email_content(db, project_id, retainer_id)
    return AitoRetainerEmailContent(
        subject=content["subject"],
        body=content["body"],
        recipients=[AitoQuoteEmailRecipient(**r) for r in content["recipients"]],
        default_email=default_email,
        retainer_id=retainer["id"],
        retainer_number=retainer["number"],
    )


@router.post("/{project_id}/retainer-email", response_model=AitoRetainerInvoiceResponse)
async def send_retainer_email(
    project_id: int,
    payload: AitoRetainerEmailRequest,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Email one of this project's retainer invoices through Books.

    ZOHO-FIRST, for the reason on ``send_invoice_email``: the email IS the
    act, so nothing is written locally until Books confirms. One
    ``retainer.emailed`` event, no board move. The response is the retainer
    re-read AFTER the send (Books marks it ``sent``); if that re-read fails
    the pre-send row is returned with an empty ``url`` — the mail has gone
    out, and a 500 would invite a real second send.

    Every field still needed off ``project`` is captured into a local BEFORE
    the send, for the MissingGreenlet reason ``send_invoice_email`` spells
    out; ``project`` is not touched again past that line.
    """
    _check_zoho_email_rate_limit(request, current_user)
    project, retainer, content, _default_email = await _load_retainer_email_content(
        db, project_id, payload.retainer_id, rollback_on_error=True
    )
    project_pk = project.id
    project_snapshot = SimpleNamespace(
        quote_id=project.quote_id, quote_number=project.quote_number, client_id=project.client_id
    )

    recipient = payload.to.strip()
    if recipient.lower() not in {r["email"].lower() for r in content["recipients"]}:
        raise HTTPException(status_code=422, detail="That address is not a recipient of this retainer invoice")

    # Re-read state, updated step by step so a re-read that fails half-way
    # keeps what it already got (see `_send_document_email`).
    fresh, url = retainer, ""

    async def reread() -> None:
        nonlocal fresh, url
        rows = await list_project_retainers(db, project_snapshot)
        fresh = next((r for r in rows if r["id"] == retainer["id"]), retainer)
        url = await zoho_service.books_retainer_url(db, fresh["id"])

    await _send_document_email(
        db,
        kind="retainer",
        project_id=project_id,
        project_pk=project_pk,
        document_id=retainer["id"],
        recipient=recipient,
        current_user=current_user,
        send=lambda: zoho_service.email_retainer(db, retainer["id"], to_mail_ids=[recipient]),
        event_detail=lambda: {"email": recipient, "retainer_number": retainer["number"]},
        reread=reread,
    )
    return AitoRetainerInvoiceResponse(**_retainer_fields(fresh), url=url)


# One string for every "this card is already billed" refusal — the local
# flag check in `_project_ready_to_invoice`, the re-check under the lock and
# both Books-list guards — so the operator reads the same sentence whichever
# of them fires first.
_ALREADY_INVOICED_DETAIL = "This project already has an invoice in Zoho"

# Serialises `create_invoice`'s duplicate read -> Books create -> local
# `quote_invoiced` commit. See the comment at the `async with` for why this
# one is held across the network when the feature's other locks are not.
_invoice_lock = asyncio.Lock()


async def _project_ready_to_invoice(db: AsyncSession, project_id: int, *, push: bool = True) -> AitoProject:
    """The project, or the reason it must not be billed right now.

    Every guard here is also the button's own visibility rule on the
    frontend, restated server-side because the button is not the only way to
    reach this endpoint and because raising a real invoice is the one Aito
    action nothing in this app can undo.

    409 throughout rather than 422: none of these is a malformed request, it
    is a request that is right but arrives at the wrong moment, and the
    frontend distinguishes them only by the message it shows.
    """
    project = await _get_live_project_or_404(db, project_id)
    if not project.quote_id:
        raise HTTPException(status_code=409, detail="This project has no Zoho quote to invoice")
    if project.board_column != "finish":
        # The rule the operator asked for: a job is billed when it is
        # finished, not while it is still on a printer.
        raise HTTPException(status_code=409, detail="Only a project in Finish can be invoiced")
    # An edit still on its way to Books is pushed now, and waited for. Strict:
    # an invoice cannot be undone, so a push that fails is a refusal.
    if push:
        await ensure_pushed(db, project, strict=True)
    if project.quote_sync_state == "pending":
        # Reached only when no worker is serving (`ensure_pushed` waits
        # otherwise, and answers 503 itself if the push does not land).
        # Billing now would invoice the lines as they were BEFORE the edit,
        # and no amount of re-syncing afterwards would correct a document
        # already issued.
        raise HTTPException(status_code=409, detail="This quote has changes still syncing to Zoho")
    if project.quote_invoiced:
        # The last of the button's rules to be restated here, and the only
        # one answered from local state alone: `create_invoice` itself sets
        # this flag the moment Books confirms, and `canCreateInvoice` hides
        # the button on it. Without it an already-billed card still reached
        # Books — and in the "estimate link did not stick" case (logged at
        # the end of create_invoice) the invoice list the guard there reads
        # is empty, so nothing at all stopped a second real bill. Checked
        # last so that a card which is also out of Finish, quote-less or
        # mid-sync keeps naming that reason first, as it always did.
        raise HTTPException(status_code=409, detail=_ALREADY_INVOICED_DETAIL)
    return project


@router.get("/{project_id}/invoice-preview", response_model=AitoInvoicePreview)
async def get_invoice_preview(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """What "Create invoice" would do, so the confirm dialog can say it.

    Reads only. Runs the same guards as the create route so the dialog can
    never open on a project the create would refuse — the alternative is an
    operator reading a full confirmation and then being told no.
    """
    project = await _project_ready_to_invoice(db, project_id, push=_may_push(current_user))
    try:
        existing = await zoho_service.list_project_invoices(db, project.quote_id, project.client_id or "")
        if existing:
            raise HTTPException(status_code=409, detail=_ALREADY_INVOICED_DETAIL)
        plan = await plan_invoice(db, project)
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        logger.warning("Aito invoice preview failed for project %s: %s", project_id, e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    # The SAME split the create will perform — capped, first-listed-first-spent
    # — not each retainer's raw unused amount. Two deposits that together
    # exceed a shrunken job would otherwise both display in full under a
    # balance that had already netted them off, and the dialog would be
    # promising a split the create does not do.
    shares = share_out(plan.retainers, plan.total)
    applied = sum(p["amount_applied"] for _retainer, payments in shares for p in payments)
    return AitoInvoicePreview(
        quote_number=plan.estimate_number,
        currency_code=plan.currency_code,
        total=plan.total,
        line_count=len(plan.line_items),
        retainers=[
            AitoRetainerPreview(
                id=retainer.id,
                number=retainer.number,
                status=retainer.status,
                total=retainer.total,
                applicable=sum(p["amount_applied"] for p in payments),
            )
            for retainer, payments in shares
        ],
        projected_balance=round(plan.total - applied, 2),
    )


@router.post("/{project_id}/invoice", response_model=AitoInvoiceCreatedResponse)
async def create_invoice(
    project_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Raise the invoice for a finished project, paid down by its deposits.

    ZOHO-FIRST, like ``send_invoice_email``: the invoice IS the act, and
    nothing is written locally until Books confirms it exists. A timeline
    entry for an invoice that was never raised is worse than none.

    The plan is re-read here rather than taken from the preview the dialog
    showed, for the same reason the send route re-reads its recipients: what
    the client echoes back is not evidence. That costs one extra estimate
    read and buys the guarantee that the lines billed are the lines Books
    holds at the moment of billing.

    The retainer application deliberately cannot fail this request. Once
    ``create_invoice`` returns, a real document exists in the client's
    account; a 500 after that point would invite a retry that raises a
    SECOND one. So ``apply_retainers`` swallows its own upstream errors and
    reports what it managed, and the response says which deposits landed.

    One consequence worth naming: the new invoice makes
    ``aito_quote_sync._is_locked`` true (non-empty ``invoice_ids``), so the
    quote stops accepting line edits from this app on the next sync pass.
    That is the existing, intended rule — an invoiced estimate is accounting,
    not a draft — and it is why the confirm dialog exists.
    """
    project = await _project_ready_to_invoice(db, project_id)
    # Captured before any Zoho call: every rollback below expires `project`
    # in the identity map, and reading an expired attribute from async code
    # raises MissingGreenlet rather than lazily re-loading it. Same rule, and
    # the same hard-won reason, as send_invoice_email.
    project_pk, quote_id, client_id = project.id, project.quote_id, project.client_id or ""
    lta = project.shipping_lta

    # T-041: the duplicate read, the Books create and the local
    # `quote_invoiced` commit are ONE critical section. Between the read
    # below and the create there are three more Books round trips (the
    # estimate, the customer's payments, their retainers) and this request
    # routinely runs 10s+, so two operators on one card — or one retry after
    # a client-side timeout — both read an empty invoice list and both raise
    # a REAL invoice for the client, which is the one thing in this app that
    # nothing can undo.
    #
    # Unlike `aito_payment_links._reserve_lock` and
    # `aito_terminal_payments._start_lock`, this one IS held across the
    # network: the guard and the act cannot be separated here, and invoicing
    # is rare and operator-driven, so the second click waiting out the first
    # is exactly what should happen. It is released before the post-create
    # re-read. In-process only, like those two — but the fact it protects is
    # now a committed FLAG, so a second process meets the 409 below anyway.
    async with _invoice_lock:
        # Re-read now that the lock is held: the guard in
        # `_project_ready_to_invoice` passed against a row the request ahead
        # of us may have flagged while we were waiting. This is where the
        # second of two concurrent clicks stops.
        await db.refresh(project)
        if project.quote_invoiced:
            raise HTTPException(status_code=409, detail=_ALREADY_INVOICED_DETAIL)
        if project.quote_sync_state == "pending":
            # An edit committed while this request waited for the lock (or
            # since `ensure_pushed` ran): Books still holds the lines as they
            # were before it, and billing those is what the push guard exists
            # to prevent. Refused rather than pushed here, so the lock is
            # never held across a flush wait; the click is simply retried.
            raise HTTPException(status_code=503, detail=SYNC_PENDING_DETAIL)
        try:
            existing = await zoho_service.list_project_invoices(db, quote_id, client_id)
            if existing:
                # Idempotency, not politeness: two operators on the same card, or
                # one double-click, would otherwise bill the client twice.
                raise HTTPException(status_code=409, detail=_ALREADY_INVOICED_DETAIL)
            plan = await plan_invoice(db, project)
            if not plan.line_items:
                raise HTTPException(status_code=409, detail="This quote has no lines to invoice")
            created = await zoho_service.create_invoice(db, build_invoice_payload(plan))
        except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
            logger.warning("Aito invoice creation failed for project %s: %s", project_id, e)
            await db.rollback()
            raise HTTPException(status_code=502, detail=str(e)) from e

        invoice_id = str(created.get("invoice_id") or "")
        invoice_number = str(created.get("invoice_number") or invoice_id)
        if invoice_id and not str(created.get("estimate_id") or ""):
            # Books took the invoice but did not link it to the quote. Repaired
            # here rather than reported, because an unlinked invoice is invisible
            # to `list_project_invoices` and therefore to the duplicate-invoice
            # guard — the one thing standing between a double-click and a client
            # billed twice. Never fatal: the invoice is already real, and a 500
            # now would invite exactly the retry the guard cannot catch.
            try:
                await zoho_service.link_invoice_to_estimate(db, invoice_id, quote_id)
            except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
                logger.warning("Aito invoice %s could not be linked to estimate %s: %s", invoice_number, quote_id, e)
        if invoice_id and lta:
            # An LTA typed before the invoice existed had nowhere to go.
            background_tasks.add_task(_post_lta_comment, project_pk, lta, invoice_id)
        applications = await apply_retainers(db, invoice_id, float(created.get("balance") or 0), plan.retainers)
        for a in applications:
            if a.rate_limited is not None:
                aito_quote_sync._arm_rate_limit_throttle(a.rate_limited)
        # The deposits just spent must leave "deposit available" NOW, not at the
        # sweep's next tick: the panel re-renders off this response's board
        # refetch. Best-effort like the sweep's own read — None keeps the old
        # figure, and the sweep corrects it within the tick. `read_customer_credit`
        # already swallows a plain Books failure and returns None itself; the one
        # thing it re-raises is `ZohoRateLimited` (a `ZohoUpstreamError` subclass),
        # by design, so the sweep can stand down for the tick on a 429. This route
        # is not the sweep and the invoice above is already real: a 429 here must
        # not 500 an invoice that was already raised, so it gets the same
        # best-effort treatment as `link_invoice_to_estimate` just above. This
        # call only reads Books, not the database, so no `SQLAlchemyError` can
        # come out of it.
        try:
            credit = await read_customer_credit(db, plan.customer_id)
        except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
            logger.warning("Aito: could not refresh customer %s's credit after invoicing: %s", plan.customer_id, e)
            credit = None

        try:
            # Adopt the fact locally, in the same transaction as the event. The
            # hourly quote-sync sweep would set this eventually, but three
            # surfaces read it NOW: `canCreateInvoice` (or the button stays
            # offering to bill a billed job), `mayHaveInvoice` (or reopening the
            # panel hides the Invoice card for a real invoice), and the invoice
            # sweep's own selection. Books is the authority and Books has just
            # confirmed — there is nothing to wait for.
            project.quote_invoiced = True
            remember_document_numbers(project, created.get("invoice_number"))
            if credit is not None:
                project.customer_credit_total = credit
            await record(
                db,
                project_pk,
                "invoice.created",
                actor_class="user",
                actor_name=_actor(current_user),
                subject_type="project",
                subject_id=project_pk,
                detail={
                    "invoice_number": invoice_number,
                    "total": float(created.get("total") or 0),
                    "retainers_applied": round(sum(a.applied for a in applications), 2),
                },
            )
            # A deposit whose answer was lost may have been spent: put it on the timeline, marked unknown.
            for a in applications:
                if a.unknown_amount > 0:
                    await record_deposit_application(
                        db, project_pk, {"number": invoice_number}, a, "user", _actor(current_user)
                    )
                elif a.outcome == "refused":
                    await record_deposit_refusal(
                        db, project_pk, {"number": invoice_number}, a, "user", _actor(current_user)
                    )
            await db.commit()
        except SQLAlchemyError as e:
            # Never 500 past the create, for the reason in the docstring: the
            # invoice exists, and a retry would raise a second one. The timeline
            # loses an entry; the books do not gain a duplicate.
            logger.error(
                "Aito invoice %s for project %s WAS RAISED in Books but recording the local "
                "invoice.created event failed: %s",
                invoice_number,
                project_id,
                e,
            )
            await _rollback_quietly(db)

    # The deposit link is moot now (wanted_link -> None for an invoiced card);
    # cancel it immediately rather than on the loop's next pass, so the client
    # cannot pay a deposit on a job that already has an invoice. Best-effort:
    # the invoice exists, a Heimdall hiccup must not turn this into an error.
    try:
        await reconcile_payment_links(db, only_project_id=project_pk, force=True)
    except Exception as exc:  # noqa: BLE001 — see above
        logger.warning("Deposit link cancel after invoicing project %s failed: %s", project_pk, exc)

    # Re-read BY ID, not through the estimate filter: the create response was
    # written before `apply_retainers` ran, so it still says draft and owes
    # the full total, and the deposits are exactly what the operator is
    # waiting to see land. Reading the invoice itself also means the card is
    # right even when the estimate link did not stick — that is a
    # discoverability bug (below), not a reason to show stale money.
    # Degrades to the create response rather than 500ing, same rule as
    # send_invoice_email's post-send re-read.
    fresh, url, count = None, "", 1
    try:
        fresh = await zoho_service.get_invoice(db, invoice_id) or None
        if fresh:
            url = await zoho_service.books_invoice_url(db, invoice_id)
        # Only for "and N more" on the card. A failure to count must not cost
        # the figures above, so it rides its own try.
        try:
            linked = await zoho_service.list_project_invoices(db, quote_id, client_id)
        except (ZohoNotConfiguredError, ZohoUpstreamError, SQLAlchemyError):
            linked = []
        count = len(linked) or 1
        if not any(i["id"] == invoice_id for i in linked):
            # Raised, but not reachable from the quote. Every other invoice
            # surface keys off the estimate — the card on reopen, the
            # duplicate-invoice guard, the balance sweep, `_is_locked` — so
            # this is the difference between a bill the app can see and one
            # it cannot. Loud, because nothing else in the request fails.
            logger.warning(
                "Aito invoice %s for project %s is not listed under estimate %s — the estimate link "
                "did not stick, so the Invoice card and the duplicate guard cannot see it",
                invoice_number,
                project_id,
                quote_id,
            )
    except (ZohoNotConfiguredError, ZohoUpstreamError, SQLAlchemyError) as e:
        logger.warning("Aito invoice re-read failed for project %s after creating it: %s", project_id, e)
        await _rollback_quietly(db)
    if fresh is None:
        fresh = {
            "id": invoice_id,
            "number": invoice_number,
            "date": str(created.get("date") or ""),
            "due_date": str(created.get("due_date") or ""),
            "total": float(created.get("total") or 0),
            "balance": float(created.get("balance") or 0),
            "currency_code": str(created.get("currency_code") or plan.currency_code),
            "status": str(created.get("status") or ""),
        }

    await _broadcast_changed("invoice", project_pk, _actor(current_user))
    return AitoInvoiceCreatedResponse(
        **fresh,
        url=url,
        invoice_count=count,
        retainers=[
            AitoRetainerApplied(number=a.number, total=a.total, applied=a.applied, outcome=a.outcome)
            for a in applications
        ],
    )


async def _resolve_project_invoice(db: AsyncSession, project: AitoProject, invoice_id: str | None) -> tuple[dict, int]:
    """The chosen invoice, resolved and membership-checked server-side, plus how many exist.

    The candidate invoices are ALWAYS resolved server-side from the project's
    own estimate. ``invoice_id`` may only NARROW that set — it is checked for
    membership, never trusted — so it cannot be used to reach an invoice this
    project has no claim to by walking ids. This is the single control that
    stops one project from addressing another customer's invoice, so both
    ``get_invoice_pdf`` and ``_load_invoice_email_content`` call this one copy
    rather than each carrying its own.

    Raises 404, not 403, for a miss: from here "belongs to another customer"
    and "was this project's until Books voided it a minute ago" are
    indistinguishable, and they mean the same thing to the caller — reopen
    the card and resolve again from a fresh read.

    The caller is expected to have already checked ``project.quote_id`` — an
    empty ``estimate_id`` is not this helper's concern, see
    ``list_project_invoices`` for what Books does with one.
    """
    invoices = await zoho_service.list_project_invoices(db, project.quote_id, project.client_id or "")
    if not invoices:
        raise HTTPException(status_code=404, detail="This project has no Zoho invoice")
    if invoice_id:
        invoice = next((i for i in invoices if i["id"] == invoice_id), None)
        if invoice is None:
            raise HTTPException(status_code=404, detail="That invoice is not one of this project's")
    else:
        invoice = invoices[0]
    return invoice, len(invoices)


@router.get("/{project_id}/invoice.pdf")
async def get_invoice_pdf(
    project_id: int,
    invoice_id: str | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
) -> Response:
    """This project's Zoho invoice, rendered as a PDF for printing.

    A proxy rather than a redirect, and returned whole rather than streamed,
    for the reasons spelled out on ``get_quote_pdf`` below.

    Invoice resolution and its membership check live in
    ``_resolve_project_invoice`` — see its docstring for why ``invoice_id``
    may only narrow, never widen, the candidate set.

    Why pinning exists: the card renders from a cached read (see
    InvoiceCard's staleTime) while this endpoint resolves live, and Books
    allows an estimate to be invoiced in parts. Without pinning, a second
    invoice raised while the panel sat open would make Print emit a document
    whose number the operator never saw. Omitting it keeps the previous
    behaviour — newest invoice — so existing callers are unaffected.
    """
    project = await _load_project_with_quote_or_404(db, project_id, push=_may_push(current_user))
    try:
        invoice, _count = await _resolve_project_invoice(db, project, invoice_id)
        pdf = await zoho_service.get_invoice_pdf(db, invoice["id"])
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        logger.warning("Aito invoice PDF failed for project %s: %s", project_id, e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    return _pdf_response(pdf, invoice["number"] or invoice["id"])


async def _load_invoice_email_content(
    db: AsyncSession, project_id: int, invoice_id: str | None, *, rollback_on_error: bool = False
) -> tuple[AitoProject, dict, dict, str | None, int]:
    """Shared preamble for both invoice-email routes.

    Returns the project, the chosen invoice, Books' email prefill with its
    recipients widened, the address to preselect, and how many invoices this
    project currently has (the pre-send count, for the send route's degrade
    path — see ``send_invoice_email``).

    Invoice resolution and its membership check are shared with
    ``get_invoice_pdf`` via ``_resolve_project_invoice`` — see its docstring
    for why ``invoice_id`` may only narrow, never widen, the candidate set.

    Recipients are widened with the project's own ``client_email`` when Books
    does not already offer it, and that address becomes the default — the
    same reasoning as ``_quote_email_content``: it is an address a human
    attached to this card on purpose, and dropping it would leave a
    hand-attached client unsendable.

    ``rollback_on_error`` is only set by the send path, mirroring
    ``_load_quote_email_content``: it leaves the session clean immediately
    rather than relying on get_db's own unwinding.
    """
    project = await _load_project_with_quote_or_404(db, project_id, push=False)
    try:
        invoice, count = await _resolve_project_invoice(db, project, invoice_id)
        content = await zoho_service.get_invoice_email_content(db, invoice["id"])
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        logger.warning("Aito invoice email prefill failed for project %s: %s", project_id, e)
        if rollback_on_error:
            await db.rollback()
        raise _zoho_email_http_error(e) from e

    recipients = list(content["recipients"])
    client_email = (project.client_email or "").strip()
    if client_email and not any(r["email"].lower() == client_email.lower() for r in recipients):
        recipients.insert(0, {"email": client_email, "name": project.client_name or "", "contact_person_id": ""})
    # Not `client_email or ...`: when Books already offers this address under
    # different casing, `client_email` is deliberately NOT inserted above (the
    # `any(...)` guard sees it as already present) — but the project's own
    # casing is not necessarily a casing Books actually offers. The <select>
    # this feeds binds `value={to}` against the option values built from
    # `recipients`, so preselecting an address string that is not exactly one
    # of those options gives the browser no match at all: React sets
    # selectedIndex = -1 and the operator sees a blank, empty-looking
    # required field on a dialog whose whole job is to mail a bill. Matching
    # case-insensitively against `recipients` and taking the casing already
    # there is what keeps the preselection landing on a real option.
    default = next((r["email"] for r in recipients if r["email"].lower() == client_email.lower()), None) or (
        recipients[0]["email"] if recipients else None
    )
    return project, invoice, {**content, "recipients": recipients}, default, count


@router.get("/{project_id}/invoice-email", response_model=AitoInvoiceEmailContent)
async def get_invoice_email(
    project_id: int,
    invoice_id: str | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """What Books would send if this invoice were emailed right now.

    Preview only. The send path deliberately re-reads all of this rather than
    trusting whatever the client echoes back — see ``send_invoice_email``.
    """
    _project, invoice, content, default_email, _count = await _load_invoice_email_content(db, project_id, invoice_id)
    return AitoInvoiceEmailContent(
        subject=content["subject"],
        body=content["body"],
        recipients=[AitoQuoteEmailRecipient(**r) for r in content["recipients"]],
        default_email=default_email,
        invoice_id=invoice["id"],
        invoice_number=invoice["number"] or invoice["id"],
    )


# T-064: the quote and invoice emails' duplicate-send guard. A second tap — or
# the reflex retry after an answer the operator read as a failure — must not
# mail the client the same document twice. Same one-minute window, same
# lifecycle: armed before the send, kept on success and on ZohoUnreachable
# (a transport failure says nothing about whether Books already sent it),
# dropped again on a clean refusal from Books and on any other exception the
# send itself raises, so an honest retry after a real failure goes through.
# Kept out of the docstrings: FastAPI publishes those as the endpoints'
# OpenAPI descriptions.
_EMAIL_DUPLICATE_WINDOW_S = 60.0
# (kind, project_id, Books document id, lower-cased recipient) ->
# time.monotonic() of the last send that MAY have reached the client. Pruned
# on every call: the recipient is caller-supplied (if allowlisted), so an
# unevicted dict would only ever grow.
_EMAIL_GUARD = DuplicateSendGuard(_EMAIL_DUPLICATE_WINDOW_S)
_recent_emails = _EMAIL_GUARD.entries
_EMAIL_DUPLICATE_DETAIL = (
    "Already sent — this email went to that address less than a minute ago; check with the client before sending again"
)


def _reset_recent_emails() -> None:
    """Test hook: the guard is module state, so a test that fills it must be
    able to empty it again."""
    _EMAIL_GUARD.clear()


def _email_guard_key_or_409(kind: str, project_id: int, document_id: str, recipient: str) -> tuple[str, int, str, str]:
    """Prune the guard and return this send's key, raising 409 if the same
    document already went (or may have gone) to the same address inside the
    window. Reads the clock through the module's own `time` name, like
    _check_rate_limit, so a test can rebind it to a fake clock."""
    now = time.monotonic()
    key = (kind, project_id, document_id, recipient.lower())
    if _EMAIL_GUARD.is_recent(key, now):
        raise HTTPException(status_code=409, detail=_EMAIL_DUPLICATE_DETAIL)
    return key


def _check_zoho_email_rate_limit(request: Request, current_user: User | None) -> None:
    """The quote-, invoice- and retainer-email budget: one shared bucket,
    checked before any lookup so a loop spends neither Books calls nor client
    inboxes."""
    _check_rate_limit(
        request,
        current_user,
        bucket="zoho_email",
        max_calls=_ZOHO_EMAIL_MAX_CALLS,
        detail=_ZOHO_EMAIL_DETAIL,
    )


async def _send_document_email(
    db: AsyncSession,
    *,
    kind: Literal["invoice", "retainer"],
    project_id: int,
    project_pk: int,
    document_id: str,
    recipient: str,
    current_user: User | None,
    send: Callable[[], Awaitable[object]],
    event_detail: Callable[[], dict],
    reread: Callable[[], Awaitable[None]],
) -> None:
    """The shared send of ``send_invoice_email`` and ``send_retainer_email``,
    from arming the duplicate-send guard to the broadcast. The callers keep
    their prologue (rate limit, loader, allowlist 422) and their response.

    ``kind`` names everything kind-specific that is not a callable: the guard
    key, the ``{kind}.emailed`` event, the log lines and the
    ``{kind}-email`` broadcast. ``send`` mails the document through Books;
    ``event_detail`` builds the event's detail, called at record time;
    ``reread`` refreshes the caller's own response state and may fail
    half-way — whatever it updated before failing is kept.
    """
    key = _email_guard_key_or_409(kind, project_pk, document_id, recipient)
    # Armed before the send; nothing is awaited between the check and here.
    _EMAIL_GUARD.arm(key, time.monotonic())
    try:
        await send()
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        if not isinstance(e, ZohoUnreachable):
            # Books refused cleanly: nothing was sent, so an honest retry may go.
            _EMAIL_GUARD.release(key)
        logger.warning(f"Aito {kind} email failed for project %s: %s", project_id, e)
        await db.rollback()
        raise _zoho_email_http_error(e) from e
    except Exception:
        # Not one of Books' answers, so nothing is known to have been sent.
        _EMAIL_GUARD.release(key)
        raise

    event_recorded = True
    try:
        await record(
            db,
            project_pk,
            f"{kind}.emailed",
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="project",
            subject_id=project_pk,
            detail=event_detail(),
        )
        await db.commit()
    except SQLAlchemyError as e:
        # Deliberately diverges from send_quote_email, which still 500s when
        # its own record()+commit() fails: there, the failed half (the card
        # move) is independently recoverable through set_quote_status or the
        # sync worker's own reconciliation, so a 500 costs nothing. Here the
        # mail has ALREADY gone out through Books — there is no recoverable
        # half, and a 500 would invite a retry that sends the client a real
        # second document, which is worse than a timeline with a gap in it.
        # Logged loudly because this is the one path where a real send
        # leaves no `{kind}.emailed` row at all. ``event_recorded`` is
        # threaded into the re-read's own warning below so a second,
        # independent failure there logs as a compounding problem rather
        # than masquerading as the ONLY thing that went wrong.
        event_recorded = False
        logger.error(
            f"Aito {kind} email for project %s WAS SENT via Books but recording the local "
            f"{kind}.emailed event failed — no event exists for this send: %s",
            project_id,
            e,
        )
        # Guarded (`_rollback_quietly`), not a bare `await db.rollback()`: a
        # real send must never 500 past this point. The re-read block's
        # rollback below (or the one right before `_broadcast_changed`) still
        # gets a chance to clear the session if this one fails.
        await _rollback_quietly(db)

    try:
        await reread()
    except (ZohoNotConfiguredError, ZohoUpstreamError, SQLAlchemyError) as e:
        # Degrade, never 500 — see send_invoice_email's docstring. The card
        # shows the document as it was a moment before the send; its own
        # query will correct it on the next fetch. SQLAlchemyError belongs
        # here alongside the Zoho exceptions because the Books helpers reach
        # this app's own SQLite file (_load_config runs several get_setting
        # SELECTs), which the aito_quote_sync worker also writes — a lock
        # there is as real a failure as Zoho being unreachable, and must
        # degrade the same way rather than 500 after the mail has already
        # gone out. The rollback is required, not cosmetic: without it
        # get_db's own trailing commit would raise PendingRollbackError on the
        # dirtied session and turn this degrade into the very 500 this block
        # exists to avoid.
        #
        # This is genuinely a re-read failure, not the earlier record()
        # failure in disguise — the re-read reads only the caller's plain
        # locals, not attributes on the now-possibly-expired ``project``, so
        # nothing here can raise MissingGreenlet on ``project``'s behalf. When
        # ``event_recorded`` is already False, this is a second, independent
        # failure on top of the first, so the log says so instead of reading
        # like the send's only problem.
        logger.warning(
            f"Aito {kind} re-read after emailing project %s failed%s: %s",
            project_id,
            "" if event_recorded else f" ({kind}.emailed event was also not recorded — see the error above)",
            e,
        )
        await _rollback_quietly(db)

    # Reached on the SUCCESS path too, where neither except-block above ran:
    # the re-read's SELECTs still leave a read transaction open on `db`, which
    # nothing else has rolled back. Without this, get_db's own trailing
    # `session.commit()` commits THAT open transaction on the way out —
    # mostly harmless for a pure read, but not a guarantee this handler wants
    # to depend on, and cheap enough to close explicitly. Guarded the same
    # way as its siblings above: a real send must never 500 on the way out.
    await _rollback_quietly(db)

    await _broadcast_changed(f"{kind}-email", project_pk, _actor(current_user))


@router.post("/{project_id}/invoice-email", response_model=AitoInvoiceResponse)
async def send_invoice_email(
    project_id: int,
    payload: AitoInvoiceEmailRequest,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Email this project's invoice through Books.

    ZOHO-FIRST, for the reason given on ``send_quote_email``: the email IS
    the act, so nothing is written locally until Books confirms. A timeline
    entry for a message the client never received is worse than none.

    Unlike the quote send, nothing on the board moves. An invoice going out
    is not a board transition — no column is derived from it — so this
    records one ``invoice.emailed`` event and stops. That is also why there
    is no ``marked_sent`` tri-state here: there is no second local write that
    can half-succeed.

    The response is the invoice re-read AFTER the send, because Books marks
    it ``sent`` as a side effect of emailing it and the card should show that
    without a second round trip. If that re-read fails, the pre-send invoice
    is returned instead — and so are its ``url`` and ``invoice_count``, not
    just its body: the mail has gone out and the event is committed, so
    500ing would erase nothing but would invite a real second send on retry.

    Every field this function still needs off ``project`` is captured into a
    local BEFORE the send, because every rollback below — the send failing,
    the event failing to record, or the re-read hitting this app's own
    locked SQLite file — expires ``project`` in SQLAlchemy's identity map.
    ``expire_on_commit=False`` only governs commit; ``Session.rollback()``
    expires every object regardless. Reading an expired attribute afterwards
    from async code does not lazily re-fetch it — it raises
    ``MissingGreenlet``, which is a ``SQLAlchemyError`` and so gets silently
    swallowed by the very except-blocks meant to degrade gracefully,
    producing a 500 anyway. Locals sidestep that entirely; ``project`` itself
    must not be touched again past this point.
    """
    _check_zoho_email_rate_limit(request, current_user)
    project, invoice, content, _default_email, pre_send_count = await _load_invoice_email_content(
        db, project_id, payload.invoice_id, rollback_on_error=True
    )
    project_pk, quote_id, client_id = project.id, project.quote_id, project.client_id or ""

    # Re-read rather than trust the request. An allowlist the caller supplies
    # is not an allowlist: without this the endpoint is an open relay, and any
    # authenticated user could send arbitrary addresses mail from the
    # company's Zoho account, on the company's own template. The same accepted
    # residual as send_quote_email applies — a holder of AITO_UPDATE can widen
    # the list by editing the card's client_email first. That edit is not a
    # reliable audit trail on its own: `project.updated` coalesces within a
    # 5-minute window and a merge whose net change is nil deletes the row, so
    # an edit-send-revert cycle inside that window can leave no trace the card
    # ever carried the widened address. The `invoice.emailed` event's own
    # `detail.email` still names the recipient that was actually sent to, so
    # the residual stays detectable there even when it is not.
    recipient = payload.to.strip()
    if recipient.lower() not in {r["email"].lower() for r in content["recipients"]}:
        raise HTTPException(status_code=422, detail="That address is not a recipient of this invoice")

    # Re-read state, updated step by step so a re-read that fails half-way
    # keeps what it already got (see `_send_document_email`).
    fresh, invoice_count, url = invoice, pre_send_count, ""

    async def reread() -> None:
        nonlocal fresh, invoice_count, url
        invoices = await zoho_service.list_project_invoices(db, quote_id, client_id)
        fresh = next((i for i in invoices if i["id"] == invoice["id"]), invoice)
        invoice_count = len(invoices) or pre_send_count
        url = await zoho_service.books_invoice_url(db, fresh["id"])

    await _send_document_email(
        db,
        kind="invoice",
        project_id=project_id,
        project_pk=project_pk,
        document_id=invoice["id"],
        recipient=recipient,
        current_user=current_user,
        send=lambda: zoho_service.email_invoice(db, invoice["id"], to_mail_ids=[recipient]),
        event_detail=lambda: {"email": recipient, "invoice_number": invoice["number"] or invoice["id"]},
        reread=reread,
    )
    return AitoInvoiceResponse(**fresh, url=url, invoice_count=invoice_count)


@router.get("/{project_id}/quote.pdf")
async def get_quote_pdf(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
) -> Response:
    """This project's Zoho estimate, rendered as a PDF for printing.

    A proxy rather than a redirect: the Books OAuth token is server-side only,
    and the browser has no way to authenticate against Zoho directly.

    Returned whole rather than streamed. A quote is a few pages, ``httpx`` has
    already buffered the whole body inside ``get_estimate_pdf`` by the time we
    see it, and a StreamingResponse over an in-memory ``bytes`` buys nothing
    but a harder failure mode: a mid-stream Zoho error becomes a truncated
    PDF the browser renders as a blank print dialog, instead of the 502 below.
    """
    project = await _load_project_with_quote_or_404(db, project_id, push=_may_push(current_user))
    try:
        pdf = await zoho_service.get_estimate_pdf(db, project.quote_id)
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        # 502, not 500: the failure is upstream, and the distinction is what
        # tells the operator to check Zoho rather than the app's own logs.
        logger.warning("Aito quote PDF failed for project %s: %s", project_id, e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    return _pdf_response(pdf, project.quote_number or project.quote_id)


async def _quote_email_content(db: AsyncSession, project: AitoProject) -> tuple[dict, str | None]:
    """Books' email prefill for this project's quote, plus the address to preselect.

    The project's own ``client_email`` is folded in when Books does not
    already offer it: it is an address a human attached to this card on
    purpose, and dropping it would leave a hand-attached client unsendable.
    It also becomes the default — the card's client is who the shop means
    when they hit Send, whichever contact person Books happens to flag.

    Returns the content with its recipients widened, and the default address
    (None when there is nobody at all to send to).
    """
    content = await zoho_service.get_estimate_email_content(db, project.quote_id)
    recipients = list(content["recipients"])
    client_email = (project.client_email or "").strip()
    if client_email and not any(r["email"].lower() == client_email.lower() for r in recipients):
        recipients.insert(0, {"email": client_email, "name": project.client_name or "", "contact_person_id": ""})
    default = client_email or (recipients[0]["email"] if recipients else None)
    return {**content, "recipients": recipients}, default


def _zoho_email_http_error(e: Exception) -> HTTPException:
    """Books' failures, mapped for the quote-, invoice- and retainer-email routes.

    The isinstance order is load-bearing: ZohoNotFound and
    ZohoRequestRejected both subclass ZohoUpstreamError, so testing the base
    first would swallow them both into a 502 and lose Books' own message —
    which is what tells the user "this contact has no email address".
    """
    if isinstance(e, ZohoNotFound):
        return HTTPException(status_code=404, detail=str(e))
    if isinstance(e, ZohoRequestRejected):
        return HTTPException(status_code=400, detail=str(e))
    return HTTPException(status_code=502, detail=str(e))


async def _load_quote_email_content(
    db: AsyncSession, project: AitoProject, project_id: int, *, rollback_on_error: bool = False
) -> tuple[dict, str | None]:
    """Shared preamble for both quote-email routes: no-quote 404, then Books lookup.

    ``project`` is already resolved by the caller — the two routes fetch it
    differently (get_quote_email accepts any non-deleted status,
    send_quote_email requires "active" via ``_get_active_project_or_404``),
    so that part stays at the call site rather than being folded in here.

    ``rollback_on_error`` is only set by the send path. See the comment in
    ``send_quote_email`` for why it needs a clean session before re-raising;
    the preview path (``get_quote_email``) never had a rollback here and must
    not gain one.
    """
    if not project.quote_id:
        raise HTTPException(status_code=404, detail="This project has no Zoho quote")
    try:
        return await _quote_email_content(db, project)
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        logger.warning("Aito quote email prefill failed for project %s: %s", project_id, e)
        if rollback_on_error:
            await db.rollback()
        raise _zoho_email_http_error(e) from e


@router.get("/{project_id}/quote-email", response_model=AitoQuoteEmailContent)
async def get_quote_email(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """What Books would send if this quote were emailed right now.

    Preview only. The send path deliberately re-reads all of this rather than
    trusting whatever the client echoes back — see ``send_quote_email``.
    """
    project = await _get_live_project_or_404(db, project_id)
    # Strict, like the send it previews: the dialog must not open on a quote
    # Books refused the latest edit of.
    if _may_push(current_user):
        await ensure_pushed(db, project, strict=True)
    if project.quote_id and project.quote_sync_state == "pending":
        # Reached only when no worker is serving, as in
        # `_project_ready_to_invoice` (and, as there, a card with no quote yet
        # keeps its "no Zoho quote" answer): the preview would show the quote
        # as it was BEFORE the edit.
        raise HTTPException(status_code=409, detail="This quote has changes still syncing to Zoho")
    content, default_email = await _load_quote_email_content(db, project, project_id)
    return AitoQuoteEmailContent(
        subject=content["subject"],
        body=content["body"],
        recipients=[AitoQuoteEmailRecipient(**r) for r in content["recipients"]],
        default_email=default_email,
    )


@router.post("/{project_id}/quote-email", response_model=AitoQuoteEmailResponse)
async def send_quote_email(
    project_id: int,
    payload: AitoQuoteEmailRequest,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Email this project's quote through Books, then move the card.

    ZOHO-FIRST, deliberately against the local-first rule the rest of this
    file follows. In ``set_quote_status`` the board records a decision a human
    already made, so it must survive Books being unreachable. Here the email
    IS the act: a card parked in Waiting after a failed send is a lie about a
    message the client never received. So nothing is written locally until
    Books confirms.

    The card only moves when it is in the Quote column. Re-sending a quote
    that is already out — or already accepted — is a real thing to want, and
    it must never demote the card. Gated on ``board_column`` rather than
    ``quote_status`` because that is the rule as specified; ``evaluate()``
    derives one from the other, so they cannot disagree.

    The ``quote.emailed`` event is committed on its own, immediately after
    Books confirms the send and before the card-move work below. Once the
    email has gone out, that fact must survive even if moving the card hits
    a locked database (this app's single SQLite file is also written by the
    aito_quote_sync worker): losing the event AND 500ing the request would
    both erase the send from the timeline and invite a real second send on
    retry, which is the one thing this handler exists to prevent. The
    card-move half is left to fail independently and best-effort — it is
    idempotent and recoverable through the existing "already out" flows
    (``set_quote_status``, the sync worker's own reconciliation) without
    re-sending anything, so a failure there degrades to ``marked_sent=False``
    rather than a 500.
    """
    _check_zoho_email_rate_limit(request, current_user)
    project = await _get_active_project_or_404(db, project_id)
    # The quote that goes out must carry the card's latest lines. Strict: an
    # email cannot be recalled, so a push that fails is a refusal.
    await ensure_pushed(db, project, strict=True)
    if project.quote_id and project.quote_sync_state == "pending":
        # Reached only when no worker is serving, as in
        # `_project_ready_to_invoice` (and, as there, a card with no quote yet
        # keeps its "no Zoho quote" answer): Books would email the quote as it
        # was BEFORE the edit, and an email cannot be recalled.
        raise HTTPException(status_code=409, detail="This quote has changes still syncing to Zoho")
    content, _ = await _load_quote_email_content(db, project, project_id, rollback_on_error=True)

    # Re-read rather than trust the request. An allowlist the caller supplies
    # is not an allowlist: without this the endpoint is an open relay, and any
    # authenticated user could send arbitrary addresses mail from the
    # company's Zoho account, on the company's own template and branding.
    #
    # Residual: this is not "addresses Books offers" — _quote_email_content
    # widens it with the project's own client_email, and client_email is
    # editable by anyone holding AITO_UPDATE, the same permission this route
    # requires. So a holder of that permission can widen the allowlist
    # themselves by editing the card's client_email first, then sending. This
    # is accepted, not closed: the widening is what lets a hand-attached
    # address stay sendable (see _quote_email_content), and it is already
    # audited — as a `project.updated` event when the edit happens, not as
    # part of `quote.emailed` here.
    recipient = payload.to.strip()
    if recipient.lower() not in {r["email"].lower() for r in content["recipients"]}:
        raise HTTPException(status_code=422, detail="That address is not a recipient of this quote")

    key = _email_guard_key_or_409("quote", project.id, project.quote_id, recipient)
    # Armed before the send; nothing is awaited between the check and here.
    _EMAIL_GUARD.arm(key, time.monotonic())
    try:
        await zoho_service.email_estimate(db, project.quote_id, to_mail_ids=[recipient])
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        if not isinstance(e, ZohoUnreachable):
            # Books refused cleanly: nothing was sent, so an honest retry may go.
            _EMAIL_GUARD.release(key)
        logger.warning("Aito quote email failed for project %s: %s", project_id, e)
        # Belt-and-braces, not load-bearing: unlike set_quote_status, this
        # handler re-raises rather than swallowing the error, so get_db's own
        # except-BaseException clause already rolls the session back before
        # propagating it — there is no implicit commit() on this path for a
        # PendingRollbackError to break. Rolling back here just leaves the
        # session clean immediately, in case any code is ever added between
        # this line and the raise that reads it.
        await db.rollback()
        raise _zoho_email_http_error(e) from e
    except Exception:
        # Not one of Books' answers, so nothing is known to have been sent.
        _EMAIL_GUARD.release(key)
        raise

    await record(
        db,
        project.id,
        "quote.emailed",
        actor_class="user",
        actor_name=_actor(current_user),
        subject_type="project",
        subject_id=project.id,
        detail={"email": recipient},
    )
    # Committed here, on its own — see the docstring above. Everything past
    # this point is the card-move half, which is allowed to fail without
    # taking this event down with it.
    await db.commit()

    summary = await _summary_for(db, project.id)
    should_move_card = project.board_column == "devis"
    # None (not False): "no move was attempted" and "the move was attempted
    # and failed" are different stories for the client — see
    # AitoQuoteEmailResponse.marked_sent. Only the except branch below sets
    # this back to False, deliberately, once a move was actually attempted.
    marked_sent: bool | None = None
    if should_move_card:
        try:
            adopt_quote_status(project, "sent")
            # Our side just moved, so any recorded block describes an attempt
            # that no longer exists — same reasoning as set_quote_status.
            project.quote_status_block = None
            project.quote_status_remote = None
            await _apply_rules(db, project, summary, actor=_actor(current_user))
            await record(
                db,
                project.id,
                "quote.sent",
                actor_class="user",
                actor_name=_actor(current_user),
                subject_type="project",
                subject_id=project.id,
            )
            await db.commit()
            marked_sent = True
        except SQLAlchemyError:
            # Narrowed to database errors only ("database is locked" from the
            # aito_quote_sync worker sharing this SQLite file is the realistic
            # case this branch exists for — see the docstring above). A
            # genuine programming error (AttributeError, TypeError, or an
            # HTTPException raised from a helper) must propagate as a 500
            # rather than being reported to the client as a 200 with
            # marked_sent=False, which would hide a real bug behind a
            # "the send worked, only the card move failed" story.
            logger.warning(
                "Aito quote email for project %s was sent, but moving the card failed; "
                "quote.emailed is already recorded and the card stays where it was",
                project_id,
                exc_info=True,
            )
            # Explicit, not a fallthrough from the None default above: this is
            # the one branch where a move was actually attempted and failed,
            # which the client (see useSendQuoteMutation) surfaces as a
            # warning rather than the plain success toast the None/True
            # cases get.
            marked_sent = False
            # Undo the half-applied move so the session (and the response
            # built from it below) reflect what is actually committed, not
            # an in-memory state that was never persisted. rollback() expires
            # every object regardless of expire_on_commit, which is exactly
            # why the explicit db.refresh(project) below is unconditional.
            await db.rollback()

    # Refresh BEFORE broadcasting: the card-move rollback above (if it ran)
    # expired every attribute on `project` — including `id` — regardless of
    # expire_on_commit, and reading an expired attribute here would be a
    # synchronous lazy-load attempt on an async session (MissingGreenlet).
    await db.refresh(project)
    await _broadcast_changed("quote-email", project.id, _actor(current_user))
    return AitoQuoteEmailResponse(
        project=await _project_response(db, project, summary),
        marked_sent=marked_sent,
    )


def _reject_ticks_without_acceptance(quote_status: str | None, fields: dict) -> None:
    """A step may only be ticked once the quote is accepted.

    Acceptance is the board's single gate: ``evaluate()`` sends every other
    status to devis, waiting or done, so a tick on an unaccepted quote cannot
    move the card and does not describe authorised work.

    Only SETTING a flag is refused. Clearing one to False stays legal at every
    call site — a tick stranded by a status flip (a decline entered in Books)
    must always be undoable, or a mis-declined project keeps work marked done
    with no way back.
    """
    if quote_status == "accepted":
        return
    for service in SERVICES:
        if fields.get(f"{service}_done"):
            raise HTTPException(
                status_code=422,
                detail=f"{service} cannot be marked done until the quote is accepted",
            )


async def _get_task_or_404(db: AsyncSession, task_id: int) -> AitoTask:
    """Only used by the task WRITE endpoints (update_task, delete_task) — the
    join on AitoProject.status gates writes on a trashed project's tasks.
    list_tasks (the read path) does not call this helper and stays
    unfiltered on purpose: reading tasks on a trashed project must keep
    working. See BASELINE-CHANGELOG.md T-002.
    """
    task = (
        await db.execute(
            select(AitoTask)
            .join(AitoProject, AitoTask.project_id == AitoProject.id)
            .where(AitoTask.id == task_id, AitoProject.status == "active")
        )
    ).scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


async def _get_active_project_or_404(db: AsyncSession, project_id: int) -> AitoProject:
    project = (
        await db.execute(select(AitoProject).where(AitoProject.id == project_id, AitoProject.status == "active"))
    ).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@router.post("/{project_id}/tasks", response_model=AitoTaskResponse, status_code=201)
async def add_task(
    project_id: int,
    payload: AitoTaskCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_CREATE),
):
    project = await _get_active_project_or_404(db, project_id)
    _reject_task_change_if_invoiced(project)
    task_fields = payload.model_dump()
    _reject_ticks_without_acceptance(project.quote_status, task_fields)
    if (
        any(task_fields.get(f"{service}_done") for service in SERVICES)
        and current_user is not None
        and not current_user.has_permission(Permission.AITO_UPDATE.value)
    ):
        # A ticked step is a DECISION about work already done: the same trust
        # boundary PATCH /aito/tasks/{id} (update_task) enforces with
        # Permission.AITO_UPDATE. Without this, aito:create alone (a real,
        # supportable group configuration — see the denylist comment on
        # Permission.AITO_CREATE in core/auth.py) could stamp ticked steps
        # onto an existing, already-accepted project here, and _apply_rules /
        # the sync worker would push the resulting priced line straight onto
        # a live Zoho estimate, bypassing update_task's guards entirely.
        # `current_user is None` means auth is disabled (the only way an
        # AITO_CREATE-gated request reaches this body with no user — API
        # keys are denylisted for AITO_CREATE, see core/auth.py) and the
        # dependency above already granted unconditional access, so this
        # check stays silent for that case too, same as everywhere else in
        # this file.
        #
        # This runs AFTER _reject_ticks_without_acceptance so that a ticked
        # step on a NON-accepted project still surfaces as 422 (the pre-
        # existing, unapproved-change baseline), and the 403 only fires once
        # acceptance has already cleared the tick to reach _apply_rules /
        # the sync worker.
        raise HTTPException(
            status_code=403,
            detail="a task with a step already marked done requires the aito:update permission",
        )
    # Captured before the mark: it is unconditional and idempotent, so
    # checking the post-mark state alone would fire sync.queued on every task
    # added to an already-pending project, not just the transition into it.
    was_pending = _mark_pending_if_ours_noting(project)
    task = AitoTask(project_id=project_id, position=await _next_task_position(db, project_id), **task_fields)
    db.add(task)
    await db.flush()  # so _summary_for's SELECT sees the new row
    await record(
        db,
        project_id,
        "task.added",
        actor_class="user",
        actor_name=_actor(current_user),
        subject_type="task",
        subject_id=task.id,
        subject_label=task.title,
    )
    await _record_sync_queued_on_transition(db, project, was_pending)
    await _apply_rules(db, project, await _summary_for(db, project_id), actor=_actor(current_user))
    queued = project.quote_sync_state == "pending"
    await _commit_and_wake(db, queued, project.id)
    await _broadcast_changed("task", task.project_id, _actor(current_user))
    await db.refresh(task)
    return _task_to_response(task)


@router.patch("/tasks/{task_id}", response_model=AitoTaskResponse)
async def update_task(
    task_id: int,
    payload: AitoTaskUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Only fields present in the body are written, so an omitted key is left
    alone and an explicit null disables that service.

    Three invariants hold across the write:

    - A done flag may not be set unless the project's quote is accepted.
      Acceptance is what authorises the work; clearing a flag stays legal
      regardless, so a tick stranded by a status flip can always be undone.
    - Clearing a cost to NULL clears its done flag. The step no longer exists,
      and leaving the flag set would bring the service back pre-ticked if it
      were ever re-enabled.
    - A done flag may not be set for a service with no cost. Checked against
      the MERGED row rather than the stored one, so enabling a service and
      ticking it in the same PATCH is legal while ticking a service that stays
      absent is a 422.
    """
    task = await _get_task_or_404(db, task_id)
    fields = payload.model_dump(exclude_unset=True)

    # Loaded before the write, not after: the guard needs the parent's quote
    # status, and one load then serves the pending mark and _apply_rules too.
    # Marking pending ahead of a possible 422 is safe — get_db rolls back on
    # ANY exception (core/database.py:220), so a rejected PATCH persists
    # nothing, including this mark.
    project, was_pending = await _mark_project_pending_for_task(db, task.project_id)
    # Safe ahead of the mark for the same reason as the 422 below: get_db
    # rolls back on any exception, so a refused PATCH persists no pending.
    _reject_task_change_if_invoiced(project, fields)
    _reject_ticks_without_acceptance(project.quote_status if project else None, fields)

    for service in SERVICES:
        cost_key, done_key = f"{service}_cost", f"{service}_done"
        merged_cost = fields.get(cost_key, getattr(task, cost_key))
        merged_done = fields.get(done_key, getattr(task, done_key))
        if merged_cost is None:
            if fields.get(done_key):
                raise HTTPException(status_code=422, detail=f"{service} has no cost, so it cannot be marked done")
            if merged_done:
                fields[done_key] = False

    # Captured after the SERVICES loop above but before the setattr loop
    # below applies fields to task: diff_fields must still run before the
    # write (it compares against task's pre-patch state), but the SERVICES
    # loop can itself flip a *_done flag to False when a cost is cleared —
    # a diff taken before that loop would miss that implicit untick, and
    # the board can move on it via _apply_rules even though no client ever
    # sent the flag, so skipping it here would silently drop the
    # task.step.unticked event an audit is most likely to be asked about.
    changes = diff_fields(task, fields)
    tick_changes = [c for c in changes if c["field"].endswith("_done")]
    field_changes = [c for c in changes if not c["field"].endswith("_done")]

    for key, value in fields.items():
        setattr(task, key, value)
    await record(
        db,
        task.project_id,
        "task.updated",
        actor_class="user",
        actor_name=_actor(current_user),
        subject_type="task",
        subject_id=task.id,
        subject_label=task.title,
        changes=field_changes,
    )
    for change in tick_changes:
        # One event per tick, never coalesced: each is a discrete decision
        # about whether work is finished, and the board column moves on it.
        await record(
            db,
            task.project_id,
            "task.step.ticked" if change["to"] else "task.step.unticked",
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="task",
            subject_id=task.id,
            subject_label=task.title,
            detail={"service": change["field"].removesuffix("_done")},
        )
    if project is not None:
        await _record_sync_queued_on_transition(db, project, was_pending)
        await _apply_rules(db, project, await _summary_for(db, task.project_id), actor=_actor(current_user))
    queued = project is not None and project.quote_sync_state == "pending"
    await _commit_and_wake(db, queued, project.id if project is not None else None)
    await _broadcast_changed("task", task.project_id, _actor(current_user))
    await db.refresh(task)
    return _task_to_response(task)


@router.delete("/tasks/{task_id}", status_code=204)
async def delete_task(
    task_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_DELETE),
):
    """Hard delete, unlike projects: tasks need no stable visible number, and
    hold-to-remove is already a deliberate gesture."""
    task = await _get_task_or_404(db, task_id)
    task_project_id = task.project_id  # captured before delete: unreadable on the row after
    project, _was_pending = await _mark_project_pending_for_task(db, task.project_id)
    _reject_task_change_if_invoiced(project)
    await record(
        db,
        task.project_id,
        "task.removed",
        actor_class="user",
        actor_name=_actor(current_user),
        subject_type="task",
        subject_id=task.id,
        subject_label=task.title,
    )
    # Fenrir: delivery records have no FK, so they go with the task; otherwise a
    # revision it delivered would stay "used" (files frozen) forever.
    await db.execute(delete(AitoTaskDelivery).where(AitoTaskDelivery.task_id == task.id))
    # Its prints neither: SQLite reuses the deleted id for the next task created.
    await project_print_trace.clear_task_print_trace(db, task.id)
    await db.delete(task)
    await db.flush()  # so the deleted row is out of _summary_for's SELECT
    if project:
        await _apply_rules(db, project, await _summary_for(db, task_project_id), actor=_actor(current_user))
    queued = project is not None and project.quote_sync_state == "pending"
    await _commit_and_wake(db, queued, project.id if project is not None else None)
    await _broadcast_changed("task", task_project_id, _actor(current_user))


@router.patch("/{project_id}/tasks/reorder", response_model=list[AitoTaskResponse])
async def reorder_tasks(
    project_id: int,
    payload: AitoTaskReorder,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Renumber the project's tasks to the payload's order. `position` is what
    every consumer sorts by — the task list endpoints and the Zoho quote sync
    (aito_quote_sync.py) — so persisting it here IS the quote reorder; no
    quote code is touched.

    The payload must be exactly the current task-id set. Anything else
    (missing, foreign, duplicate) means the client's list is stale — a
    concurrent add or delete — and renumbering from it would drop or collide
    positions, so it draws a 409 and the client refetches.

    No `_apply_rules` call, unlike the other task writes: order changes
    neither costs nor ticks, so the board column cannot move.
    """
    project = await _get_active_project_or_404(db, project_id)
    _reject_task_change_if_invoiced(project)
    stmt = select(AitoTask).where(AitoTask.project_id == project_id).order_by(AitoTask.position, AitoTask.id)
    tasks = list((await db.execute(stmt)).scalars())
    by_id = {t.id: t for t in tasks}
    if sorted(payload.task_ids) != sorted(by_id):
        raise HTTPException(status_code=409, detail="The task list changed — refresh and try again")
    if payload.task_ids == [t.id for t in tasks]:
        # Dropped back into its own slot: nothing changed, so no event and no
        # Zoho push — an idle project must not be woken for a no-op.
        return [_task_to_response(t) for t in tasks]
    for index, task_id in enumerate(payload.task_ids):
        by_id[task_id].position = index
    was_pending = _mark_pending_if_ours_noting(project)
    await record(
        db,
        project.id,
        "task.reordered",
        actor_class="user",
        actor_name=_actor(current_user),
        subject_type="project",
        subject_id=project.id,
    )
    await _record_sync_queued_on_transition(db, project, was_pending)
    queued = project.quote_sync_state == "pending"
    await _commit_and_wake(db, queued, project.id)
    await _broadcast_changed("task", project.id, _actor(current_user))
    for task_id in payload.task_ids:
        await db.refresh(by_id[task_id])
    return [_task_to_response(by_id[task_id]) for task_id in payload.task_ids]


@router.post("/import", response_model=list[AitoProjectResponse], status_code=201)
async def import_legacy_projects(
    payload: AitoProjectImport,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_CREATE),
):
    """One-time localStorage migration. Guard counts ALL rows (incl. soft-deleted)
    so a double-fire can never duplicate the board."""
    total = await db.scalar(select(func.count(AitoProject.id)))
    if total:
        raise HTTPException(status_code=409, detail="Aito board is not empty")
    created = []
    for item in payload.projects:
        p = AitoProject(
            description=item.description,
            board_column=item.column,
            position=item.position,
            # Explicit ownership marker (see _mark_pending_if_ours): a legacy
            # card must never be picked up by the Zoho sync worker, even after
            # being edited, trashed and restored. 'idle' (the old default)
            # does NOT mean this — it is also the state an ordinary project
            # of ours can sit in — so this is spelled out here rather than
            # inferred from quote_id being NULL.
            quote_sync_state="unmanaged",
        )
        db.add(p)
        created.append(p)
    await db.flush()  # so each new row has an id for _apply_rules' column queries
    for p in created:
        # A legacy card's imported column is a hint, not a fact: with
        # quote_status NULL and no tasks, the rules may derive somewhere else
        # entirely (e.g. `devis`), and without this the card would land with
        # board_column == item.column while move_lock says otherwise.
        #
        # TaskSummary() rather than a query: these projects are task-free by
        # construction (the legacy localStorage board had no tasks), so the
        # per-project SELECT this used to run could only ever return nothing.
        await _apply_rules(db, p, TaskSummary())
    await db.commit()
    for p in created:
        await db.refresh(p)
    await _broadcast_changed("import", None, _actor(current_user))
    # Imported projects are task-free by construction: the legacy localStorage
    # board had no concept of tasks. Explicit empty map, not a resolved one:
    # AitoProjectImportItem carries no shipping fields at all, so no imported
    # project can have a shipment — an empty map is correct here, not merely
    # a shortcut.
    external_url = await _external_url(db)
    return [_to_response(p, TaskSummary(), {}, external_url, None, None, None, search_text="") for p in created]


@router.patch("/{project_id}/move", response_model=AitoProjectResponse)
async def move_project(
    project_id: int,
    payload: AitoProjectMove,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    project = await _get_active_project_or_404(db, project_id)

    summary = await _summary_for(db, project.id)

    # Reordering inside a column is always allowed: it changes priority, not
    # state. Crossing columns is allowed only for a card the rules have
    # released, and only between Finish and Done — every other placement is
    # derived, so honouring a drag there would just be overwritten by the next
    # recompute. The UI already disables those droppables; this is the guard
    # for anything that reaches the API another way.
    if payload.column != project.board_column:
        _, lock = evaluate(project.quote_status, project.board_column, summary.pending)
        if (
            lock is not None
            or project.board_column not in ("finish", "done")
            or payload.column not in ("finish", "done")
        ):
            raise HTTPException(status_code=409, detail="This project's column is set by its quote and task steps")

        # The client has to be told before a job can be archived. Enforced
        # HERE rather than only by the two buttons that offer this transition
        # (the board card's hold button and the detail panel footer): those
        # are two places to keep in agreement, plus every caller that reaches
        # this endpoint another way — an API key, a script, a future surface.
        # A rule that lives in a button is a convention; this is the rule.
        #
        # Today's board cannot bypass it by dragging — `allowedColumns`
        # (frontend/src/utils/aitoBoard.ts) permits a drop only into a card's
        # own column, and Done is not even a rendered droppable — but that is
        # a property of the current UI, not of the transition.
        #
        # One direction only. Done -> Finish stays open whatever this says,
        # because every project archived before this feature existed has no
        # contact recorded and never will — gating the way out of the archive
        # too would strand all of them there.
        if payload.column == "done" and project.client_contacted_at is None:
            # The same stamp means "parcel handed over" on a job that ships
            # (see `set_project_contacted`), so the refusal names that step
            # rather than a phone call nobody is expected to make.
            raise HTTPException(
                status_code=409,
                detail=(
                    "Send the parcel before archiving the project"
                    if project.shipping_island is not None
                    else "Tell the client the project is ready before archiving it"
                ),
            )

        # The second step of the same sequence: the job is billed when the
        # client comes for it, and archived once they have paid and left.
        # A quoted project reaches Done only once its quote is invoiced in
        # Books — `quote_invoiced` is what the create route writes the moment
        # Books confirms, and what the hourly sweep sets for an invoice raised
        # by hand. Same one-direction shape as the contact gate above, for the
        # same reason: nothing archived before this rule must be stranded.
        #
        # A card with no quote is exempt: it never went through Books, so
        # nothing here could ever invoice it, and the gate would hold it in
        # Finish forever.
        if payload.column == "done" and project.quote_id and not project.quote_invoiced:
            raise HTTPException(status_code=409, detail="Create the invoice before archiving it")

    source_column = project.board_column
    destination = await _active_in_column(db, payload.column, exclude_id=project.id)
    # The client's `position` is an index into the DISPLAYED order, which puts
    # flagged cards first (see list_projects and the same sort in
    # frontend/src/utils/aitoBoard.ts). `_active_in_column` returns the STORED
    # order and must keep doing so — grouping flagged cards in `position`
    # itself would bake the flag into the operator's manual ordering
    # permanently. So renumber in display order here instead: without this,
    # every drag in a column holding a flagged card that is not already top
    # lands N slots off, and some slots become unreachable. Python's sort is
    # stable, so `position, id` order still holds inside each of the three
    # tiers.
    # Overdue outranks the flag tier — same order as list_projects. The
    # client's own date wins when it sends one: `position` is an index into
    # the order the operator SAW, and that order was computed in their
    # timezone, not the container's. See AitoProjectMove.today.
    today = payload.today.isoformat() if payload.today else _today_iso()
    destination.sort(key=lambda row: (_overdue_rank(row.due_date, payload.column, today), _flag_rank(row.flag)))
    insert_at = min(payload.position, len(destination))
    destination.insert(insert_at, project)
    project.board_column = payload.column
    if source_column != payload.column:
        _stamp_done_at(project, payload.column)
    for i, row in enumerate(destination):
        row.position = i
    if source_column != payload.column:
        for i, row in enumerate(await _active_in_column(db, source_column, exclude_id=project.id)):
            row.position = i
        # Only a genuine cross-column move is a stage change — reordering
        # within a column has source_column == payload.column and must stay
        # silent, or every in-column drag would fill the timeline with
        # from == to non-events.
        await record(
            db,
            project.id,
            "stage.changed",
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="project",
            subject_id=project.id,
            changes=[{"field": "column", "from": source_column, "to": project.board_column}],
        )
    await db.commit()
    await _broadcast_changed(
        "move",
        project.id,
        _actor(current_user),
        column=project.board_column if project.board_column != source_column else None,
    )
    await db.refresh(project)
    return await _project_response(db, project, summary)


def _version_conflict() -> HTTPException:
    """The 409 both `update_project` and `edit_project_client` raise, twice
    each — once for the cheap pre-check, once for the atomic re-check right
    before the write (`_claim_expected_version`/`_claim_and_bump_version`).
    One builder so the code/message pair can't drift between the two guarded
    routes."""
    return HTTPException(
        status_code=409, detail={"code": "version_conflict", "message": "Project was updated by someone else"}
    )


async def _claim_expected_version(db: AsyncSession, project: AitoProject, expected: int) -> bool:
    """Atomically claim the right to write `project`, for `update_project`'s
    `expected_version` guard (T-046).

    A plain ``if expected != project.version`` compares against a SELECT that
    may be arbitrarily stale by the time the row is actually written — this
    handler can sit behind a live Zoho catalogue fetch (`_shipping_rates`) in
    between. Two operators who both read version 5 both pass that compare,
    and the second write lands on top of the first with neither seeing a
    conflict.

    This closes the window instead of narrowing it: `UPDATE ... WHERE id =
    :id AND version = :expected` is evaluated by the database against the
    LIVE row, not a Python-side snapshot, and taking the row's write lock is
    what makes it atomic — a concurrent caller racing the same claim either
    sees the pre-update version (and wins, if it gets there first) or blocks
    until this transaction resolves and then evaluates the WHERE clause
    against the now-changed row (and loses). `SET version = version` is a
    deliberate no-op: this claims the row, it does not bump it — the real
    bump is still `_bump_version_on_content_change`'s job, unconditionally
    triggered by the ORM writes that follow in the same transaction.

    Returns True if the caller may proceed, False if the version has already
    moved and the caller should 409.
    """
    result = await db.execute(
        update(AitoProject)
        .where(AitoProject.id == project.id, AitoProject.version == expected)
        # `updated_at` must be pinned explicitly, or it is NOT a no-op: the
        # column is `onupdate=func.now()`, and Core auto-appends a column's
        # `onupdate` default to the SET clause for any column absent from
        # `.values()` — self-assigning `version` alone left `updated_at`
        # silently getting `CURRENT_TIMESTAMP` here, on every guarded PATCH,
        # even a no-op one that touches no VERSIONED_FIELDS and so must NOT
        # move `updated_at` (verified emitted SQL both ways — see T-046's
        # changelog entry). Naming `updated_at` here with its own current
        # value suppresses that default, same as `version` above.
        .values(version=AitoProject.version, updated_at=AitoProject.updated_at)
        # `project` is already loaded and neither `version` nor `updated_at`
        # is actually changing (see the no-op SET above), so there is
        # nothing for the ORM to reconcile against the identity map here —
        # and the default "evaluate" sync strategy cannot evaluate a
        # column-valued SET expression client-side anyway.
        .execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


async def _claim_active_projects(db: AsyncSession, project_ids: list[int]) -> bool:
    """Atomically claim the right to write these cards for a request that
    checked they were active, for `merge_project` (T-126).

    Same no-op `UPDATE ... WHERE` claim as `_claim_expected_version`, keyed
    on `status = 'active'` instead of the version: it takes each row's write
    lock, so a concurrent request that trashed one of them either committed
    first (the WHERE misses, this returns False and the caller 409s) or
    blocks until this transaction resolves. Taken in id order so two
    requests claiming the same pair the other way round cannot deadlock.
    Returns False as soon as one card is no longer active.
    """
    for project_id in sorted(set(project_ids)):
        result = await db.execute(
            update(AitoProject)
            .where(AitoProject.id == project_id, AitoProject.status == "active")
            .values(version=AitoProject.version, updated_at=AitoProject.updated_at)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 0:
            return False
    return True


async def _claim_and_bump_version(db: AsyncSession, project: AitoProject, expected: int) -> bool:
    """`_claim_expected_version` for a caller that then talks to the network:
    the claim BUMPS the version and COMMITS, for `edit_project_client` (T-040).

    Same atomic `WHERE version = :expected` as the sibling above, and the same
    return contract (True = the caller may proceed, False = 409). Two things
    differ, and both follow from what happens next in that route:

    * It commits. SQLite has one write lock, and an open claim holds it for
      every await that follows — there, three Books calls at the Zoho
      client's 10s timeout each. `PRAGMA busy_timeout = 15000` only makes
      other writers WAIT that long, so one slow contact edit made a peer's
      PATCH, the quote-sync worker's commit and the invoice poll fail with
      "database is locked". Committing hands the lock back before the round
      trip starts.
    * It bumps. Once the transaction is gone, a no-op `SET version = version`
      would claim nothing at all — the next request's `WHERE version =
      :expected` would match just as happily. Moving the version to
      `expected + 1` IS the claim: it is what makes the second racer miss.
      The cost is that the bump survives a failure after it (the caller
      cannot roll it back any more) — an approved, documented trade in
      `edit_project_client`, not something to copy without thinking.

    `updated_at` is deliberately NOT pinned (unlike the sibling): this
    statement really does change the row, so it takes the column's `onupdate`
    default like any other write.

    A LOST claim commits nothing — it leaves the transaction exactly where
    `_claim_expected_version` leaves it, for the caller's 409 and the
    rollback `get_db` does on it. Only a won claim is made durable, so this
    never turns some unrelated pending write of the caller's into a commit
    the caller did not ask for.
    """
    result = await db.execute(
        update(AitoProject)
        .where(AitoProject.id == project.id, AitoProject.version == expected)
        .values(version=expected + 1)
        # The in-memory `project` is deliberately left holding the pre-claim
        # version: the caller re-reads the row after its network call, and
        # "evaluate" cannot synchronise a criteria-bearing UPDATE anyway.
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 0:
        return False
    await db.commit()
    return True


@router.patch("/{project_id}", response_model=AitoProjectResponse)
async def update_project(
    project_id: int,
    payload: AitoProjectUpdate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Edit a card's content. Only fields present in the body are written, so a
    null client_phone clears it while an omitted one is left alone."""
    project = await _get_active_project_or_404(db, project_id)
    old_lta = project.shipping_lta

    if payload.expected_version is not None and payload.expected_version != (project.version or 0):
        raise _version_conflict()

    fields = payload.model_dump(exclude_unset=True)
    # A guard token, not a column — it must not reach diff_fields or setattr.
    fields.pop("expected_version", None)
    # Normalised BEFORE the diff so a re-sent "  123 " against a stored "123"
    # stays the silent no-op every other repeated write is. Blank clears.
    if "shipping_lta" in fields:
        fields["shipping_lta"] = (fields["shipping_lta"] or "").strip() or None
    # Captured before anything is applied, or diff_fields would compare the
    # new value against itself and return [].
    changes = diff_fields(project, fields)

    # The client snapshot must stay consistent: a client_id with no name
    # attached is refused. The body can no longer carry either key (T-154,
    # the schema 422s them), so this guards the stored row as it always did.
    if project.client_id is not None and not project.client_name:
        raise HTTPException(status_code=422, detail="client_name is required when client_id is set")

    # Only fetched when the payload actually mentions a shipping column: an
    # ordinary description or client edit must not pay for a Zoho catalogue
    # read it will never use. See `_mentions_shipping`.
    rates = {}
    if _mentions_shipping(fields):
        rates = await _shipping_rates(db)

    # Re-assert the guard here, ATOMICALLY, immediately before any field is
    # written and with no network call between this compare and the write
    # that follows — the top-of-function compare above is a plain SELECT and
    # only fast-fails the common case; `_shipping_rates` just above can be a
    # live Zoho HTTP call, and two operators who both passed that first
    # compare can both still be here. See `_claim_expected_version`.
    if payload.expected_version is not None and not await _claim_expected_version(
        db, project, payload.expected_version
    ):
        raise _version_conflict()

    # `current=project` so correcting ONE field of an existing shipment works
    # without resending the other three — the merged row is what has to be
    # consistent, not the payload.
    shipping = _validated_shipping(fields, rates, current=project)
    if (
        shipping is not None
        and project.quote_invoiced
        # What makes the quote's shipping line. The recipient's name and phone can still be corrected.
        and any(shipping[k] != getattr(project, k) for k in ("shipping_island", "shipping_service", "shipping_price"))
    ):
        # The estimate is locked: the worker would drop the change without a word and the card would show a
        # shipment the invoice does not bill.
        raise HTTPException(status_code=409, detail="This project has been invoiced — its shipment cannot change")
    if shipping is not None:
        was_shipping = project.shipping_island is not None
        for key, value in shipping.items():
            setattr(project, key, value)
        if shipping["shipping_island"] is None:
            # A detached shipment takes its waybill with it — the number is
            # meaningless without the parcel, and a later re-attach must not
            # inherit a stale one.
            project.shipping_lta = None
        # The Finish-step stamp means "client told to collect" on a pickup
        # job and "parcel handed over" on a shipping one (see
        # `set_project_contacted`). Switching a finished card between the
        # two leaves a stamp that records the WRONG step as done — a parcel
        # nobody has sent, or a client nobody has rung — and would open the
        # Done gate on it. Retract it, under the kind it was set as, so the
        # card owes the step it now actually has.
        if was_shipping != (project.shipping_island is not None) and project.client_contacted_at is not None:
            project.client_contacted_at = None
            await record(
                db,
                project.id,
                contact_mark_kind(was_shipping, cleared=True),
                actor_class="user",
                actor_name=_actor(current_user),
                subject_type="project",
                subject_id=project.id,
                detail={"cause": "shipping"},
            )

    # Checked on the MERGED row, after the shipping columns above have been
    # applied: a PATCH that attaches a shipment and its LTA in one body is
    # fine, one that sets an LTA on a card with no shipment is a client bug.
    if fields.get("shipping_lta") is not None and project.shipping_island is None:
        raise HTTPException(status_code=422, detail="shipping_lta needs a shipment on the card")
    if "shipping_lta" in fields and project.shipping_island is not None:
        project.shipping_lta = fields["shipping_lta"]

    if "description" in fields:
        project.description = fields["description"].strip()
    for key in (
        "client_phone",
        "client_email",
        "client_is_company",
        "client_social_network",
        "client_social_handle",
        "client_contact_person_id",
        "client_contact_name",
    ):
        if key in fields:
            setattr(project, key, fields[key])
    # Captured before the mark: it is unconditional and idempotent, so
    # checking the post-mark state alone would fire sync.queued on every edit
    # to an already-pending project, not just the transition into it. The
    # shipping fields above are applied before this line runs, so a
    # shipping-only PATCH on a project that had settled to idle/error/locked
    # is marked pending by this same call, exactly like any other field edit
    # — see test_patch_attaches_shipping_and_requeues_the_quote, which drives
    # a project to idle first and asserts the transition back into pending.
    was_pending = project.quote_sync_state == "pending"
    # Books mirrors the quote's CONTENT — description, client, and the shipping
    # line. It has no field for the waybill number, so a payload whose ONLY
    # field is `shipping_lta` must not queue a push: it would re-send an
    # unchanged quote, and on a LOCKED (invoiced) quote `_mark_pending` would
    # trade a purely local note for a 'pending' state the worker can only turn
    # into a sync error. Same reasoning that gave `set_project_flag` its own
    # route; kept as a one-field exemption here because, unlike a flag, the
    # waybill belongs to the shipment this endpoint already owns. A body that
    # ALSO moves something Books mirrors still queues, exactly as before.
    if set(fields) - {"shipping_lta"}:
        _mark_pending_if_ours(project)
    await record(
        db,
        project.id,
        "project.updated",
        actor_class="user",
        actor_name=_actor(current_user),
        subject_type="project",
        subject_id=project.id,
        changes=changes,
    )
    await _record_sync_queued_on_transition(db, project, was_pending)
    queued = project.quote_sync_state == "pending"
    new_lta = project.shipping_lta
    await _commit_and_wake(db, queued, project.id)
    if new_lta and new_lta != old_lta:
        background_tasks.add_task(_post_lta_comment, project_id, new_lta)
    # Same no-op silence `set_project_flag` and `set_quote_status` already
    # give a repeated/empty write — see their own comments. `changes` alone
    # is not enough here: a shipping PATCH sends its six columns through
    # `_validated_shipping`/setattr rather than `diff_fields`, so `shipping
    # is not None` (the payload touched at least one shipping column) is
    # ORed in even though it does not itself prove the merged row changed —
    # matching the spec's error-handling table (only guarded PATCHes that
    # actually change something need the rest of the board to hear about it).
    if changes or shipping is not None:
        await _broadcast_changed("update", project.id, _actor(current_user))
    await db.refresh(project)
    return await _project_response(db, project)


@router.put("/{project_id}/tax", response_model=AitoProjectResponse)
async def set_project_tax(
    project_id: int,
    payload: AitoTaxUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Change the Books tax of every line of the card's quote, then push it. Refused once invoiced: the invoice
    keeps its tax."""
    project = await _get_active_project_or_404(db, project_id)
    if payload.expected_version is not None and payload.expected_version != (project.version or 0):
        raise _version_conflict()
    _reject_task_change_if_invoiced(project)
    try:
        default_id, taxes = await aito_tax.sales_taxes(db)
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    by_id = {t["tax_id"]: t for t in taxes}
    tax, default = by_id.get(payload.tax_id), by_id.get(default_id)
    if tax is None or default is None:  # a stale or forged id, or Books lost the services tax
        raise HTTPException(status_code=422, detail="Unknown tax")
    # Re-claimed after the Books read above, as update_project does.
    if payload.expected_version is not None and not await _claim_expected_version(
        db, project, payload.expected_version
    ):
        raise _version_conflict()
    before = {"tax_id": project.tax_id, "tax_pct": project.tax_pct}
    tasks = (await _tasks_by_project(db, [project.id])).get(project.id, [])
    aito_tax.apply_tax(project, tasks, tax, default, keep_price_before_tax=payload.keep_price_before_tax)
    if payload.remember and project.client_id:
        await aito_tax.remember_for_customer(db, project.client_id, None if tax is default else tax)
    changed = before != {"tax_id": project.tax_id, "tax_pct": project.tax_pct}
    was_pending = project.quote_sync_state == "pending"
    if changed:
        _mark_pending_if_ours(project)
        await record(
            db,
            project.id,
            "project.updated",
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="project",
            subject_id=project.id,
            changes=[{"field": "tax_id", "from": before["tax_id"], "to": project.tax_id}],
        )
    await _record_sync_queued_on_transition(db, project, was_pending)
    await _commit_and_wake(db, project.quote_sync_state == "pending", project.id)
    if changed:
        await _broadcast_changed("update", project.id, _actor(current_user))
    await db.refresh(project)
    return await _project_response(db, project)


@router.put("/{project_id}/transfer-client", response_model=AitoProjectResponse)
async def transfer_client(
    project_id: int,
    payload: AitoClientTransfer,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Re-point the card at another contact. Unlike `edit_project_client`,
    Books' contact is not edited: the card leaves it for another one.

    Quote status is kept (operator decision: a sent quote stays sent); the
    card is marked pending so the sync worker pushes the estimate's new
    customer. The social pair belonged to the old client and is cleared, and
    so is the contact person's name — the body carries only the new person's
    id, and the panel refreshes the name from Books. Until it does, a later
    `edit_project_client` that names no person falls back to the card's
    `client_contact_name` (its `target_person_name`) and so sees None — the
    person id still routes the write, only the name is missing. The same
    contact id is a silent no-op: no event, no wake, no broadcast, and the
    body's other fields are ignored.
    """
    project = await _get_active_project_or_404(db, project_id)
    if project.quote_invoiced:
        raise HTTPException(status_code=409, detail="This project has been invoiced — it cannot change client")
    if payload.client_id == project.client_id:
        return await _project_response(db, project)
    detail = {
        "from_id": project.client_id,
        "from_name": project.client_name,
        "to_id": payload.client_id,
        "to_name": payload.client_name,
    }
    project.client_id = payload.client_id
    project.client_name = payload.client_name
    project.client_phone = payload.client_phone
    project.client_email = payload.client_email
    project.client_is_company = payload.client_is_company
    project.client_contact_person_id = payload.client_contact_person_id
    project.client_contact_name = None
    project.client_social_network = None
    project.client_social_handle = None
    # The public tracking link was handed to the OLD client (sent to them,
    # printed in the estimate's notes): it must stop showing this job. A
    # card that never had a link keeps having none; ensure_tracking_token
    # mints one lazily for the new client. The push queued below rewrites
    # the estimate's notes with the new link (notes_with_tracking).
    if project.tracking_token:
        project.tracking_token = await mint_unique_token(db)
    was_pending = _mark_pending_if_ours_noting(project)
    # The estimate's customer is now the card's to push (see
    # AitoProject.client_push_pending): without it the sync would read Books'
    # old customer as a reassignment made in Books and follow it back. Only
    # with an estimate to move: a card not yet quoted is created under the
    # card's customer, which needs no flag.
    if project.quote_sync_state == "pending" and project.quote_id:
        project.client_push_pending = True
    actor = _actor(current_user)
    await record(
        db,
        project.id,
        "client.transferred",
        actor_class="user",
        actor_name=actor,
        subject_type="project",
        subject_id=project.id,
        subject_label=payload.client_name,
        detail=detail,
    )
    await _record_sync_queued_on_transition(db, project, was_pending)
    queued = project.quote_sync_state == "pending"
    await _commit_and_wake(db, queued, project.id)
    await _broadcast_changed("project", project.id, actor)
    await db.refresh(project)
    return await _project_response(db, project)


def _apply_patch(target: AitoProject, patch: dict) -> list[dict]:
    """Diff ``patch`` against ``target`` (before writing, as ``diff_fields``
    requires), then write it. Returns the changes for the event."""
    changes = diff_fields(target, patch)
    for key, value in patch.items():
        setattr(target, key, value)
    return changes


async def _push_contact_to_books(
    db: AsyncSession,
    client_id: str,
    *,
    company: str,
    is_company: bool,
    first: str,
    last: str,
    email: str,
    phone: str,
    phone_field: str,
    target_person_id: str | None,
) -> str:
    """``edit_project_client``'s Books write and its error ladder. Returns the
    name Books settled on. Takes plain values only: it runs after the claim
    has committed, so it must not read the (now stale) card row."""
    try:
        return await zoho_service.update_contact(
            db,
            client_id,
            company_name=company if is_company else None,
            first_name=None if is_company else first,
            last_name=None if is_company else last,
            email=email,
            phone=phone,
            phone_field=phone_field,
            contact_person_id=target_person_id,
        )
    except ZohoNotConfiguredError:
        raise HTTPException(status_code=409, detail="Zoho is not configured") from None
    except ZohoNotFound as e:
        # A 404 here means Books rejected the request; that's only ever
        # a stale contact_person_id (deleted between page-load and save).
        # A person card and a card-less company edit never send one, so
        # for those the 404 is some other kind of "not found" upstream —
        # surfaced as the pre-existing 502, not the person-specific 409.
        if target_person_id is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "contact_person_gone",
                    "message": "This contact person no longer exists in Zoho Books",
                },
            ) from None
        raise HTTPException(status_code=502, detail=str(e)) from e
    except ZohoRequestRejected as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ZohoUpstreamError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


async def _fan_out_client_edit(
    db: AsyncSession,
    project: AitoProject,
    *,
    is_zoho_contact: bool,
    name: str,
    phone: str,
    email: str,
    target_person_id: str | None,
    own_changes: list[dict],
    current_user: User | None,
) -> None:
    """``edit_project_client``'s card writes: the edited card, then (for a
    real Books contact) every active sibling, each with its own
    ``project.updated`` event. ``own_changes`` (the card-only social and
    person changes already applied) lead the edited card's event."""
    # The company name is contact-level and reaches every active sibling of
    # the client; the coordinates are person-level and reach only siblings
    # whose contact person matches the one this edit targets (both `None`
    # counts as a match — a person-less sibling agrees with a person-less
    # edit).
    name_snapshot = {"client_name": name}
    coords_snapshot = {"client_phone": phone or None, "client_email": email or None}
    all_siblings: list[AitoProject] = []
    if is_zoho_contact:
        all_siblings = list(
            (
                await db.execute(
                    select(AitoProject).where(
                        AitoProject.client_id == project.client_id,
                        AitoProject.status == "active",
                        AitoProject.id != project.id,
                    )
                )
            ).scalars()
        )
    for target in [project, *all_siblings]:
        same_person = target is project or target.client_contact_person_id == target_person_id
        patch = {**name_snapshot, **(coords_snapshot if same_person else {})}
        changes = _apply_patch(target, patch)
        if target is project:
            changes = own_changes + changes
        await record(
            db,
            target.id,
            "project.updated",
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="project",
            subject_id=target.id,
            changes=changes,
        )


@router.put("/{project_id}/client", response_model=AitoProjectResponse)
async def edit_project_client(
    project_id: int,
    payload: AitoClientEdit,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Edit the contact behind a card: name, phone and email, written to
    Zoho Books FIRST and to the board only once Books has accepted them.

    Its own route rather than more fields on `update_project`, for three
    reasons that route cannot absorb:

    - Ordering. Books is the record; the card is a snapshot of it. A PATCH
      that wrote the card and then tried Books would leave the two disagreeing
      on every Zoho outage. Here a Books failure returns before any field is
      written. The version claim is taken FIRST, ahead of the Books call and
      committed on its own, so an edit that loses the race to a concurrent
      one is refused with 409 having sent nothing upstream, and the database
      is not locked for the length of the round trip. The claim moves the
      version, so a Books failure after it leaves the card's fields untouched
      but its version bumped — another editor's stale draft is refused.
    - Fan-out. One contact sits on however many open cards; every active one
      is rewritten so the board never shows two names for one client. Only
      the edited card is version-guarded — the others bump but were never the
      base of this session's draft.
    - No quote push. Books derives a quote's customer name from the contact
      itself, so nothing is queued (`_mark_pending_if_ours` is NOT called):
      a push on a locked quote could only end in a sync error.

    The walk-in default contact is shared by every passing customer and Books
    refuses edits to it (routes/zoho.py's patch_contact), so those cards take
    a card-only edit — the operator is told so in the editor.
    """
    project = await _get_active_project_or_404(db, project_id)
    if payload.expected_version is not None and payload.expected_version != (project.version or 0):
        raise _version_conflict()

    is_company = bool(project.client_is_company)
    company = payload.company_name.strip()
    first, last = payload.first_name.strip(), payload.last_name.strip()
    if is_company and not company:
        raise HTTPException(status_code=422, detail="company_name is required for a company client")
    if not is_company and not (first and last):
        raise HTTPException(status_code=422, detail="first_name and last_name are required for a person client")

    phone = payload.phone.strip()
    email = payload.email.strip()
    # The social pair is card-only and optional in the body: mentioned, it is
    # the value the card will carry after this edit (and what reachability is
    # judged against); absent, the card's own handle stays as it was.
    social_mentioned = bool({"client_social_network", "client_social_handle"} & payload.model_fields_set)
    social_handle = payload.client_social_handle if social_mentioned else project.client_social_handle
    if not (phone or email or (social_handle or "").strip()):
        raise HTTPException(status_code=400, detail="Client must have a phone, an email or a social handle")

    # Which Books person the coordinates are written to, on any card kind:
    # when the body names one it is the card's new person; otherwise the
    # card's current one; a card with none writes to Books' primary. An
    # individual's first/last name always lands on the primary person (that
    # IS the client in Books) — see update_contact_person for the split.
    person_mentioned = bool({"client_contact_person_id", "client_contact_name"} & payload.model_fields_set)
    target_person_id = payload.client_contact_person_id if person_mentioned else project.client_contact_person_id
    target_person_name = payload.client_contact_name if person_mentioned else project.client_contact_name

    default_id, _default_name = await zoho_service.get_default_contact(db)
    # A real Books contact, as opposed to the shared walk-in bucket (or a
    # legacy card with no contact at all): only these are pushed to Zoho, and
    # only these fan out — every passing customer shares the walk-in id, so
    # rewriting its siblings would rename every counter sale after this one
    # person.
    is_zoho_contact = bool(project.client_id) and project.client_id != default_id
    # Captured before the claim below commits: the contact id is the one
    # field of the card the Books call needs, and after that commit the row
    # in hand is a snapshot the route deliberately re-reads only once Books
    # has answered.
    client_id = project.client_id

    # T-031: claimed BEFORE the Books write, not after it. The cheap compare
    # above passed against a SELECT that a concurrent edit can invalidate
    # while this request is inside Books' round trip; with the claim placed
    # after that trip, the loser of the race had already renamed the contact
    # in Books when the 409 aborted every local write and the fan-out —
    # leaving Books holding an edit no card showed, and the operator reading
    # "Project was updated by someone else", which sounds like nothing
    # happened. Claiming first means a lost race costs nothing upstream.
    #
    # T-040: and the claim is COMMITTED here, on its own, rather than left
    # open until the end of the request. `update_project`'s claim can stay
    # inside its transaction because nothing but local work follows it; this
    # one is followed by three Books calls, each at the Zoho client's 10s
    # httpx timeout with a 401-retry-once. An uncommitted claim holds
    # SQLite's single write lock for all of it, and `PRAGMA busy_timeout`
    # (database.py) only makes other writers wait 15s: one slow contact edit
    # was enough to fail a peer's PATCH, the quote-sync worker's commit and
    # the invoice poll with "database is locked". Committing releases the
    # lock while httpx is in flight; `version = expected + 1` in the same
    # statement is what keeps the claim EXCLUSIVE once it is no longer held
    # by a lock — a concurrent edit's `WHERE version = :expected` now misses.
    #
    # The user-approved cost (2026-09-24): a claim that commits cannot be
    # undone by the rollback get_db does on an HTTPException, so a Books
    # refusal below leaves the card at the new version with none of its
    # fields touched, and another editor holding the old number is told
    # "Project was updated by someone else" on a card nothing changed on.
    # The number an accepted edit ends on is unchanged — expected + 1, see
    # the pin before the final commit.
    claimed_version: int | None = None
    if payload.expected_version is not None:
        if not await _claim_and_bump_version(db, project, payload.expected_version):
            raise _version_conflict()
        claimed_version = payload.expected_version + 1

    if is_zoho_contact:
        name = await _push_contact_to_books(
            db,
            client_id,
            company=company,
            is_company=is_company,
            first=first,
            last=last,
            email=email,
            phone=phone,
            phone_field=payload.phone_field,
            target_person_id=target_person_id,
        )
    else:
        # A walk-in card keeps its name: renaming the customer means
        # transferring the card to a real contact, not editing the shared bucket.
        name = project.client_name or (company if is_company else normalize_display_name(first, last))

    # Re-read before the local writes below diff against it: the claim above
    # committed mid-request, so the row in hand is a snapshot taken before
    # that commit (and before however long Books took to answer). Only the
    # claiming path needs it — an unguarded edit has committed nothing and
    # still holds the transaction it read the card in.
    # T-053: whether the card is still exactly where the claim left it. An
    # unguarded write that committed during the Books round trip (a PATCH
    # without expected_version, a flag, the contact poll) has already moved
    # it past the claim, and pinning back over that would move the version
    # BACKWARDS — re-arming a draft read before that write.
    pin_to_claim = False
    if claimed_version is not None:
        await db.refresh(project)
        pin_to_claim = project.version == claimed_version

    # Never fanned out: the handle is this card's channel, not the contact's —
    # Books does not hold it, so a sibling card has no record to agree with.
    social_changes: list[dict] = []
    if social_mentioned:
        social_changes = _apply_patch(
            project,
            {
                "client_social_network": payload.client_social_network,
                "client_social_handle": payload.client_social_handle,
            },
        )
    person_changes: list[dict] = []
    if person_mentioned:
        person_changes = _apply_patch(
            project,
            {
                "client_contact_person_id": target_person_id,
                "client_contact_name": target_person_name,
            },
        )
    await _fan_out_client_edit(
        db,
        project,
        is_zoho_contact=is_zoho_contact,
        name=name,
        phone=phone,
        email=email,
        target_person_id=target_person_id,
        own_changes=social_changes + person_changes,
        current_user=current_user,
    )
    if claimed_version is not None:
        # The claim already spent this edit's bump. The field writes above
        # would earn a SECOND one from `_bump_version_on_content_change`, so
        # the row is flushed (letting the listener do its unconditional
        # thing) and then pinned back to the claimed number: a guarded edit
        # still lands on expected + 1 exactly, which is what the panel's
        # optimistic layer is holding. A no-op edit changes no versioned
        # field, the listener does not fire, `project.version` is already the
        # claimed number and nothing extra is written. Siblings are untouched
        # here: they are not version-guarded and bump as they always did.
        # Only when nobody else wrote in the meantime (T-053): otherwise the
        # listener's bump stands, so the version stays monotonic.
        await db.flush()
        await db.refresh(project, ["version"])
        if pin_to_claim and project.version != claimed_version:
            project.version = claimed_version
    await db.commit()
    await _broadcast_changed("update", project.id, _actor(current_user))
    await db.refresh(project)
    return await _project_response(db, project)


@router.patch("/{project_id}/flag", response_model=AitoProjectResponse)
async def set_project_flag(
    project_id: int,
    payload: AitoFlagUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Set a project's board flag — 'urgent', 'sav', 'pause', 'fiverr' — or clear it.

    Its own route rather than a field on `AitoProjectUpdate`, and the reason is
    the last thing `update_project` does: `_mark_pending_if_ours` runs
    unconditionally there, queueing a Zoho quote push on every edit. That is
    right for description and client fields, which Zoho mirrors. It is wrong
    for `flag` — Zoho has no field for any of them, so the push would carry
    nothing; it would churn `quote_sync_state` on `locked` quotes, where writes
    are already known to be unsafe; and it would fill the timeline with
    `sync.queued` noise generated by a purely local toggle. So this route
    deliberately does NOT call it, and a test asserts the sync state survives.

    Reuses `Permission.AITO_UPDATE` rather than introducing a permission: a new
    one would need adding to the API-key classification lists and the role
    defaults, and "may edit an Aito card" is exactly the right authority here.
    """
    project = await _get_active_project_or_404(db, project_id)

    # Idempotent: re-sending the value the row already holds is a 200 with no
    # event, so a double-tap does not spam the timeline with non-decisions.
    if project.flag != payload.flag:
        previous = project.flag
        project.flag = payload.flag
        # Switching flags is two facts, so it is two rows. Cleared first, so
        # the timeline reads in the order the change actually happened.
        if previous:
            await record(
                db,
                project.id,
                _FLAG_CLEARED_EVENT[previous],
                actor_class="user",
                actor_name=_actor(current_user),
                subject_type="project",
                subject_id=project.id,
            )
        if payload.flag:
            await record(
                db,
                project.id,
                _FLAG_SET_EVENT[payload.flag],
                actor_class="user",
                actor_name=_actor(current_user),
                subject_type="project",
                subject_id=project.id,
            )
        await db.commit()
        await _broadcast_changed("flag", project.id, _actor(current_user))
        await db.refresh(project)

    return await _project_response(db, project)


@router.patch("/{project_id}/due-date", response_model=AitoProjectResponse)
async def set_project_due_date(
    project_id: int,
    payload: AitoDueDateUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Set or clear the day promised to the client.

    Its own route for exactly the reason `set_project_flag` is: `update_project`
    ends with an unconditional `_mark_pending_if_ours`, and Zoho has no field
    for this date, so routing it through there would queue an empty push and
    churn `quote_sync_state` on locked quotes. Not a VERSIONED_FIELDS member
    either — last write wins and the board broadcast shows the loser.
    """
    project = await _get_active_project_or_404(db, project_id)
    new_value = payload.due_date.isoformat() if payload.due_date else None

    if project.due_date != new_value:
        previous = project.due_date
        project.due_date = new_value
        # One decision, one row: changing a date is a `set` carrying both
        # sides, never a clear followed by a set.
        await record(
            db,
            project.id,
            "project.due.set" if new_value else "project.due.cleared",
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="project",
            subject_id=project.id,
            changes=[{"field": "due_date", "from": previous, "to": new_value}],
        )
        await db.commit()
        await _broadcast_changed("due_date", project.id, _actor(current_user))
        await db.refresh(project)

    return await _project_response(db, project)


@router.patch("/{project_id}/priority", response_model=AitoProjectResponse)
async def set_project_priority(
    project_id: int,
    payload: AitoPriorityUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Set the rush level. Own route (not `update_project`) so an unchanged
    value queues nothing; a change alters the quote, so it is refused on an
    invoiced card and marks the quote pending."""
    project = await _get_active_project_or_404(db, project_id)

    if project.priority != payload.priority:
        _reject_task_change_if_invoiced(project)
        previous = project.priority
        project.priority = payload.priority
        await record(
            db,
            project.id,
            "project.priority.set",
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="project",
            subject_id=project.id,
            changes=[{"field": "priority", "from": previous, "to": payload.priority}],
        )
        _mark_pending_if_ours(project)
        # Bumps the requeue marker and wakes the worker: a bare commit left Books on the old surcharge until the
        # next full tick, and a push already in flight settled the card as synced with it.
        await _commit_and_wake(db, project.quote_sync_state == "pending", project.id)
        await _broadcast_changed("priority", project.id, _actor(current_user))
        await db.refresh(project)

    return await _project_response(db, project)


@router.patch("/{project_id}/contacted", response_model=AitoProjectResponse)
async def set_project_contacted(
    project_id: int,
    payload: AitoContactedUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Record — or take back — the fact that the client has been told the job
    is ready to collect — or, on a job that ships, that the parcel has left.

    One stamp for both: the Finish step a pickup job owes is a phone call and
    the one a shipping job owes is the hand-over at the freight counter, and
    either is what opens the Done gate. The column does not change meaning
    per project; the event kind does (`contact_mark_kind`), so the timeline
    says which of the two actually happened.

    Its own route rather than a field on `AitoProjectUpdate`, for the identical
    reason `set_project_flag` is: `update_project` ends with an unconditional
    `_mark_pending_if_ours`, and Zoho has no field for this. Queueing an
    estimate push here would carry nothing, churn `quote_sync_state` on locked
    quotes where writes are already known to be unsafe, and fill the timeline
    with `sync.queued` noise from a purely local act.

    Refused outside Finish and Done: "the client can come and collect" is not a
    statement anyone can make about a job still on a printer, and allowing it
    early would let someone pre-open the Done gate on work that is not
    finished. Done is included so a card dragged back from the archive can
    still have a mistaken contact corrected.

    Reuses `Permission.AITO_UPDATE` — a new permission would need adding to the
    API-key classification lists and the role defaults, and "may edit an Aito
    card" is the right authority for this.
    """
    project = await _get_active_project_or_404(db, project_id)

    # The DERIVED column, not the stored one: a card whose last step was just
    # unticked is still stored in 'finish' until the rules relocate it, and
    # that stale row must not be marked contactable.
    summary = await _summary_for(db, project.id)
    column, _ = evaluate(project.quote_status, project.board_column, summary.pending)
    if column not in _FINISHED_COLUMNS:
        raise HTTPException(
            status_code=409,
            detail="A client can only be marked as contacted once the project is finished",
        )

    # Idempotent, like `set_project_flag`: re-sending the state the row already
    # holds is a 200 with no event, so a double-tap does not spam the timeline
    # with a non-decision. Note this compares PRESENCE, not equality — the
    # payload carries a bool and the column a timestamp, so re-marking an
    # already-contacted project must not restamp the time and reset the "how
    # long have they been waiting" clock.
    if payload.contacted != (project.client_contacted_at is not None):
        # Naive UTC, matching every other DATETIME on this row — `created_at`
        # is `func.now()` (SQLite CURRENT_TIMESTAMP, naive) and
        # `quote_accepted_at` is stamped the same way in
        # services/aito_quote_status.py. A tz-aware value here would compare
        # wrong against all of them.
        project.client_contacted_at = utc_now_naive() if payload.contacted else None
        await record(
            db,
            project.id,
            contact_mark_kind(project.shipping_island is not None, cleared=not payload.contacted),
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="project",
            subject_id=project.id,
        )
        await db.commit()
        await _broadcast_changed("contacted", project.id, _actor(current_user))
        await db.refresh(project)

    return await _project_response(db, project)


@router.get("/{project_id}/tracking-link", response_model=AitoTrackingLinkResponse)
async def get_tracking_link(
    project_id: int,
    response: Response,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """The panel's Copy button. An UPDATE, not a read: the first call mints
    the token. Null while `external_url` is unset."""
    response.headers["Cache-Control"] = "no-store"
    project = await _get_active_project_or_404(db, project_id)
    url = await build_tracking_url(db, project)
    await db.commit()
    return AitoTrackingLinkResponse(tracking_url=url)


@router.get("/{project_id}/tracking-views", response_model=AitoTrackingViewsResponse)
async def get_tracking_views(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """How often the client opened this card's tracking page, and when last.
    Counts the view log's rows, so opens inside the dedup window count once
    and rows past the log's retention are gone."""
    await _get_active_project_or_404(db, project_id)
    views, last = (
        await db.execute(
            select(func.count(AitoTrackingView.id), func.max(AitoTrackingView.viewed_at)).where(
                AitoTrackingView.project_id == project_id
            )
        )
    ).one()
    return AitoTrackingViewsResponse(views=views, last_viewed_at=last)


async def _own_watch(db: AsyncSession, project_id: int, user_id: int) -> AitoWatch | None:
    return (
        await db.execute(select(AitoWatch).where(AitoWatch.user_id == user_id, AitoWatch.project_id == project_id))
    ).scalar_one_or_none()


async def _watch_response(db: AsyncSession, watch: AitoWatch | None) -> AitoWatchResponse:
    if watch is None:
        return AitoWatchResponse(watching=False, kinds=[])
    prefs = await preferences_for(db, watch.user_id)
    return AitoWatchResponse(
        watching=True,
        kinds=effective_watch_kinds(watch, prefs),
        follows_settings=watch.kinds_json is None,
    )


@router.get("/{project_id}/watch", response_model=AitoWatchResponse)
async def get_watch(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_READ),
):
    """Whether the caller watches this card, and for which inbox kinds.
    Nobody watches anything with auth disabled (no user, no inbox)."""
    await _get_active_project_or_404(db, project_id)
    if current_user is None:
        return await _watch_response(db, None)
    return await _watch_response(db, await _own_watch(db, project_id, current_user.id))


@router.put("/{project_id}/watch", response_model=AitoWatchResponse)
async def set_watch(
    project_id: int,
    payload: AitoWatchUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Watch this card for ``kinds`` (Aito inbox kinds the caller has enabled
    in Settings), replacing any earlier choice; an empty list stops watching.
    A no-op with auth disabled."""
    await _get_active_project_or_404(db, project_id)
    kinds = list(dict.fromkeys(payload.kinds))
    unknown = [k for k in kinds if k not in INBOX_KINDS or INBOX_KINDS[k].family != "aito"]
    if unknown:
        raise HTTPException(status_code=422, detail=f"unknown kinds: {unknown}")
    if current_user is None:
        return await _watch_response(db, None)
    prefs = await preferences_for(db, current_user.id)
    off = [k for k in kinds if k not in (prefs.kinds_json or [])]
    if off:
        raise HTTPException(status_code=422, detail=f"kind disabled in preferences: {off}")

    user_id = current_user.id  # read before a rollback can expire the user
    if not kinds:
        watch = await _own_watch(db, project_id, user_id)
        if watch is not None:
            await db.delete(watch)
            await db.commit()
        return await _watch_response(db, None)
    try:
        return await _save_watch(db, project_id, user_id, kinds)
    except IntegrityError:
        # A concurrent first watch (another tab, or create_project's
        # auto_watch) inserted the row between our read and this insert —
        # (user_id, project_id) is unique. The retry re-reads and updates it.
        await db.rollback()
        return await _save_watch(db, project_id, user_id, kinds)


async def _save_watch(db: AsyncSession, project_id: int, user_id: int, kinds: list[str]) -> AitoWatchResponse:
    watch = await _own_watch(db, project_id, user_id)
    if watch is None:
        watch = AitoWatch(user_id=user_id, project_id=project_id, kinds_json=kinds)
        db.add(watch)
    else:
        watch.kinds_json = kinds
    await db.commit()
    return await _watch_response(db, watch)


@router.post("/{project_id}/payment-link/refresh", response_model=AitoProjectResponse)
async def refresh_payment_link(
    project_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Reconcile and poll this one project's payment link now, instead of
    waiting for the loop's tick — the panel's Retry. Never raises on a
    Heimdall failure: the row's sync_error carries it to the panel.

    `force=True`: Retry is only OFFERED while the row carries a sync_error,
    which is exactly when the row is inside its own backoff window — without
    the bypass the button would be a no-op for the next 5–30 minutes. The
    rate limit above is what keeps that bypass from becoming a way to hammer
    Heimdall past its own backoff.
    """
    _check_payment_link_refresh_rate_limit(request, current_user)
    project = await _get_active_project_or_404(db, project_id)
    await reconcile_payment_links(db, only_project_id=project.id, force=True)
    await db.refresh(project)
    return await _project_response(db, project)


async def _finished_or_409(db: AsyncSession, project: AitoProject) -> None:
    """409 unless the project's DERIVED column is finish/done — the same gate,
    for the same reason, as set_project_contacted: "your part is ready" is not
    a statement anyone can make about a job still on a printer, and the stored
    column can lag the rules (a step just unticked)."""
    summary = await _summary_for(db, project.id)
    column, _ = evaluate(project.quote_status, project.board_column, summary.pending)
    if column not in _FINISHED_COLUMNS:
        raise HTTPException(
            status_code=409,
            detail="A pickup SMS can only be prepared once the project is finished",
        )


@router.post("/{project_id}/pickup-message", response_model=AitoPickupMessageResponse)
async def generate_pickup_message(
    project_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Draft the "come and collect" SMS for a finished project.

    A draft only — nothing leaves the building here. The panel shows the
    answer in an editable textarea and /pickup-sms is the send. AITO_UPDATE
    for the same reason set_project_contacted reuses it: contacting the
    client is an act on the card, and "may edit an Aito card" is the right
    authority for it.
    """
    _check_ai_rate_limit(request, current_user)
    project = await _get_active_project_or_404(db, project_id)
    await _finished_or_409(db, project)
    # The task titles are the names the client knows the parts by — the SMS
    # must list every one of them (see pickup_message). Titles only: the
    # tasks' services, colours and prices are exactly what the prompt forbids.
    tasks = (await _tasks_by_project(db, [project_id])).get(project_id, ())
    try:
        message, model = await pickup_message(
            db, project.description, project.client_name, parts=[t.title for t in tasks]
        )
    except OpenRouterNotConfiguredError:
        raise HTTPException(status_code=409, detail="OpenRouter is not configured") from None
    except OpenRouterUpstreamError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    message = with_opening_hours_sms(message, await shop_opening_hours(db))
    url = await build_tracking_url(db, project)
    if url:
        message = with_tracking_sms(message, url)
    await db.commit()  # the minted token must outlive this draft request
    return AitoPickupMessageResponse(message=message, model=model)


@router.post("/{project_id}/pickup-sms", response_model=AitoProjectResponse)
async def send_pickup_sms(
    project_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    # Admins only (user decision 2026-11-11): it records an SMS sent from the shop's number.
    current_user: User | None = RequireAdminIfAuthEnabled(),
):
    """Record a pickup SMS the browser already sent through the relay on the
    operator's Mac (scripts/sms_relay_mac.py, reached at localhost from the
    page). The server never sends the SMS itself.

    Admin only. On a finished card the SMS is the contact, so it also sets
    the contacted mark (same stamp and event as set_project_contacted) when
    the card has none yet. Returns the card.
    """
    # T-025: bounds a loop to a handful of timeline events.
    _check_rate_limit(
        request,
        current_user,
        bucket="pickup_sms",
        max_calls=_PICKUP_SMS_MAX_CALLS,
        detail=_PICKUP_SMS_DETAIL,
    )
    project = await _get_active_project_or_404(db, project_id)
    phone = (project.client_phone or "").strip()
    if not phone:
        raise HTTPException(status_code=409, detail="The project's client has no phone number")
    actor = _actor(current_user)
    await record(
        db,
        project.id,
        "project.sms.sent",
        actor_class="user",
        actor_name=actor,
        subject_type="project",
        subject_id=project.id,
        detail={"phone": phone},
    )
    # Same gate as set_project_contacted (the DERIVED column): the mark opens
    # the Done gate, so it is never stamped on unfinished work, and an existing
    # stamp is kept so the "how long have they waited" clock is not reset.
    summary = await _summary_for(db, project.id)
    column, _ = evaluate(project.quote_status, project.board_column, summary.pending)
    mark_contacted = column in _FINISHED_COLUMNS and project.client_contacted_at is None
    if mark_contacted:
        project.client_contacted_at = utc_now_naive()
        await record(
            db,
            project.id,
            contact_mark_kind(project.shipping_island is not None, cleared=False),
            actor_class="user",
            actor_name=actor,
            subject_type="project",
            subject_id=project.id,
        )
    await db.commit()
    if mark_contacted:
        await _broadcast_changed("contacted", project.id, actor)
    await db.refresh(project)
    return await _project_response(db, project)


@router.post("/{project_id}/sync", response_model=AitoProjectResponse)
async def sync_project_now(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Queue this card for a Zoho push right now. The detail panel calls this
    once, on close, after every write it made has settled — and again, by
    hand, from the Billing card's "Force sync" control.

    It exists because every other write path wakes the worker through
    ``request_debounced_sync``, whose window is FIXED — the first edit opens
    it and later edits do not push the deadline out. The panel POSTs a task
    the instant "+ Add task" is clicked, empty, and the title and costs arrive
    as later PATCHes; so in practice that window is opened by the empty POST
    and expires while the operator is still typing. ``build_line_items`` emits
    no line at all for a task with no priced service, so the drain pushes a
    quote the new task is simply absent from, and the card reads as "not in
    the quote" until something else queues it again.

    A close is the one moment the card is known to be finished, which is why
    this wakes the worker IMMEDIATELY: ``request_immediate_sync`` cancels the
    standing window rather than queueing behind a deadline set before any of
    the real content existed.

    Deliberately NOT a force-push. It marks the project pending exactly the
    way an edit does and lets the worker decide what that means, so every
    guard the worker already owns still applies unchanged: an 'unmanaged'
    card is never touched (``_mark_pending_if_ours``), a 'locked' one
    re-locks without a write, a trashed one gets its status reconciled
    instead of its lines rewritten. That also keeps a panel opened and closed
    with no edits from costing a Books call at all — the frontend only calls
    this when it actually wrote something.

    Which is exactly what makes it the right route for the panel's manual
    "Force sync" control too. A card the worker REFUSED to push — today only
    a tax-exclusive estimate, whose total our tax-inclusive costs would
    inflate by the tax rate — is left 'locked', and 'locked' leaves the sweep
    permanently (``_still_selected``), so once that estimate has been fixed
    in Books nothing is left running that would ever read it again. Marking
    it pending here is what makes the worker look: it re-reads the estimate
    and re-applies the same guard, pushing if the quote now reads
    tax-inclusive and re-locking with the same recorded reason if it does
    not. The button forces the ATTEMPT; it can never force the write, and
    there is deliberately no parameter here that could.

    Reuses ``Permission.AITO_UPDATE`` for the same reason ``set_project_flag``
    does: this is reachable only by someone who could already edit the card,
    and a new permission would need adding to the API-key classification lists
    and the role defaults for no gain.
    """
    project = await _get_active_project_or_404(db, project_id)

    # Captured before the mark, same as the task endpoints: the mark is
    # unconditional and idempotent, so recording off the post-mark state alone
    # would put a `sync.queued` row on the timeline every time a panel closed.
    was_pending = _mark_pending_if_ours_noting(project)
    await _record_sync_queued_on_transition(db, project, was_pending)

    queued = project.quote_sync_state == "pending"
    await _commit_and_wake(db, queued, project.id, immediate=True)
    await db.refresh(project)
    return await _project_response(db, project)


@router.post("/{project_id}/force-sync", response_model=AitoForceSyncReport)
async def force_sync_project(
    project_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """The ⋯ menu's Force Zoho sync: check every Zoho-backed part of the card
    and repair drift, reporting per step (aito_force_sync). The quote half is
    the same mark-pending as ``sync_project_now`` — it forces the ATTEMPT,
    never the write — then waits for the worker's attempt to land. A card with
    no quote yet is NOT marked: a check must not create a quote."""
    _check_rate_limit(
        request, current_user, bucket="force_sync", max_calls=_FORCE_SYNC_MAX_CALLS, detail=_FORCE_SYNC_DETAIL
    )
    project = await _get_active_project_or_404(db, project_id)
    pid = project.id
    before = quote_snapshot(project)
    if project.quote_id or project.quote_sync_state == "pending":
        was_pending = project.quote_sync_state == "pending"
        _mark_pending_if_ours(project)
        if not was_pending and project.quote_sync_state == "pending":
            await record(db, pid, "sync.queued", actor_class="system")
    queued = project.quote_sync_state == "pending"
    await db.commit()

    steps = await run_force_sync(db, project, quote_queued=queued, quote_before=before)
    await record(
        db,
        pid,
        "project.force_synced",
        actor_class="user",
        actor_name=_actor(current_user),
        detail={"steps": {s.key: s.outcome for s in steps}},
    )
    await db.commit()
    # "invoice": other operators' boards refetch, and their open Invoice card
    # too — a settled deposit changes only what Books reports.
    await _broadcast_changed("invoice", pid, _actor(current_user))
    return AitoForceSyncReport(steps=[AitoForceSyncStep(key=s.key, outcome=s.outcome, detail=s.detail) for s in steps])


@router.post("/{project_id}/quote-status", response_model=AitoQuoteStatusResponse)
async def set_quote_status(
    project_id: int,
    payload: AitoQuoteStatusUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Move a project's quote to sent, accepted or declined.

    `sent` sends the card to Waiting, acceptance is the gate that releases it
    onto the work columns, and a decline sends it straight to Done. `sent` is
    accepted here because nothing else in the app produces that status — it
    would otherwise only ever arrive by importing an already-sent Zoho quote,
    leaving Waiting unreachable for a hand-made card.

    The local write happens FIRST and
    always: the board has to be correct with Zoho unreachable, which is the
    rule the rest of the Aito code follows. The Zoho push is best-effort and
    reported as ``zoho_synced`` — never a non-200, or a Books outage would
    block the shop from recording a decision the client already made.
    """
    project = await _get_active_project_or_404(db, project_id)

    if payload.status == project.quote_status:
        # Someone (possibly this same operator, double-clicking) already
        # applied this exact decision. Nothing to write, record, or push —
        # and no 'Zoho not updated' warning to trigger, hence zoho_synced=True.
        summary = await _summary_for(db, project.id)
        return AitoQuoteStatusResponse(
            project=await _project_response(db, project, summary),
            zoho_synced=True,
            no_op=True,
        )
    # Asymmetric on purpose: 409 fires only on transitions a fresh UI never
    # offers, so they can only arrive from a stale view (someone else already
    # decided while this operator was looking at an older board). "accepted"
    # blocks only a decline: the detail panel's hold-to-unaccept pill offers
    # accepted -> sent as the deliberate revoke path (a mistaken Accept, or a
    # quote modified after acceptance that needs a fresh go-ahead), while no
    # fresh UI offers Decline on an accepted card, so that request must be
    # stale. "declined" is terminal only against "sent" (re-sending an already
    # -declined quote is not a flow the UI offers either). declined ->
    # accepted is deliberately exempt: QuoteStatusActions puts an Accept
    # button on a declined card, and "latest go-ahead wins" is the intended
    # reopen path, not a conflict.
    if (project.quote_status == "accepted" and payload.status == "declined") or (
        project.quote_status == "declined" and payload.status == "sent"
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "quote_status_conflict",
                "current": project.quote_status,
                "message": f"Quote was already {project.quote_status} by someone else",
            },
        )

    await apply_quote_decision(
        db,
        project,
        payload.status,
        actor_class="user",
        actor_name=_actor(current_user),
        source="user",
    )
    # Built BEFORE the Zoho call: push_quote_status rolls the session back
    # on failure, which expires this row, and a _project_response after
    # that would raise instead of returning the intended best-effort
    # zoho_synced=False.
    summary = await _summary_for(db, project.id)
    project_response = await _project_response(db, project, summary)
    if payload.status == "declined":
        # A decline makes the payment link unwanted; the wake drain runs the
        # link reconciler, so the cancel reaches Heimdall within seconds
        # rather than at the next tick — a client holding the link must not
        # be able to pay a declined quote meanwhile. Immediate, not
        # debounced: a decision, not an edit with more edits coming.
        # (Acceptance leaves the link as it is; nothing to wake for.)
        request_immediate_sync()
    zoho_synced = await push_quote_status(db, project, payload.status)
    return AitoQuoteStatusResponse(project=project_response, zoho_synced=zoho_synced)


QUOTE_EXTENSION_DAYS = 15


@router.post("/{project_id}/quote-extend", response_model=AitoProjectResponse)
async def extend_quote_expiry(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Give an expired quote QUOTE_EXTENSION_DAYS more days, counted from today.

    Books FIRST, the opposite of set_quote_status: 'expired' is Books' own
    verdict on the estimate's expiry_date, so a local-only change would be
    undone by the next poll. Books recomputes the status from the new date
    and its reply is adopted as-is ('sent' when the body omits it); the
    payment link the expiry killed is re-minted before the response.
    """
    project = await _get_active_project_or_404(db, project_id)
    if project.quote_status != "expired" or not project.quote_id:
        raise HTTPException(status_code=409, detail="Only an expired Zoho quote can be extended")
    expiry = (date.fromisoformat(org_today()) + timedelta(days=QUOTE_EXTENSION_DAYS)).isoformat()
    try:
        estimate = await zoho_service.update_estimate_fields(db, project.quote_id, {"expiry_date": expiry})
    except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
        logger.warning("Aito quote extension failed for project %s: %s", project_id, e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    project.quote_expiry_date = estimate.get("expiry_date") or expiry
    adopt_quote_status(project, estimate.get("status") or "sent")
    project.quote_status_block = None
    project.quote_status_remote = None
    project.quote_status_confirmed = True
    actor = _actor(current_user)
    summary = await _summary_for(db, project.id)
    await _apply_rules(db, project, summary, actor=actor)
    await record(
        db,
        project.id,
        "quote.extended",
        actor_class="user",
        actor_name=actor,
        subject_type="project",
        subject_id=project.id,
        detail={"expiry_date": project.quote_expiry_date},
    )
    await db.commit()
    await broadcast_pending(db)
    await _broadcast_changed("quote-extend", project.id, actor)
    request_immediate_sync()
    # The expiry cancelled the payment link; mint its replacement now (it
    # lives until the new expiry_date) rather than at the loop's next pass.
    # Never waits behind a busy background pass: the extension is committed,
    # so the woken loop mints the link and the board refresh shows it.
    if not aito_payment_links._pass_lock.locked():
        try:
            await reconcile_payment_links(db, only_project_id=project.id, force=True)
        except Exception:
            logger.exception("Aito quote extension: payment link reconcile failed for project %s", project_id)
            await db.rollback()
    await db.refresh(project)
    return await _project_response(db, project, summary)


@router.post("/{project_id}/restore", response_model=AitoProjectResponse)
async def restore_project(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Un-delete: back onto the board at the end of its original column."""
    project = (
        await db.execute(select(AitoProject).where(AitoProject.id == project_id, AitoProject.status == "deleted"))
    ).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Deleted project not found")
    # Restoring must not produce a second active project for one quote —
    # `exclude_id` because this row is the one being brought back.
    await _reject_duplicate_quote(db, project.quote_id, exclude_id=project.id)
    # Compute the append position before flipping status: autoflush would otherwise
    # include this row in its own column's active count.
    position = max((row.position for row in await _active_in_column(db, project.board_column)), default=-1) + 1
    project.status = "active"
    project.position = position
    _mark_pending_if_ours(project)
    # Flipping `status` to 'active' above only stages the change — SQLite
    # enforces the partial unique index immediately, per-statement, not
    # deferred to COMMIT, so any query from here on can be the one that
    # surfaces a concurrent restore/create of the same quote: autoflush on
    # `_summary_for`'s own SELECT, record()'s flush, or the final commit.
    # Everything down to the commit is wrapped in the same try so none of
    # those spots can leak the race as an unhandled 500.
    try:
        summary = await _summary_for(db, project.id)
        await _apply_rules(db, project, summary, actor=_actor(current_user))
        await record(
            db,
            project.id,
            "project.restored",
            actor_class="user",
            actor_name=_actor(current_user),
            subject_type="project",
            subject_id=project.id,
        )
        queued = project.quote_sync_state == "pending"
        await db.commit()
        # Not routed through `_commit_and_wake`: this commit is inside its
        # own try/except (see the comment above), so the bump lives here
        # instead, at the same point relative to the commit -- immediately
        # after it returns, with no `await` in between -- and for the same
        # reason: see `_commit_and_wake`'s own comment on why the marker must
        # never be bumped before the commit it is reporting.
        if queued:
            _bump_requeue_marker(project.id)
    except IntegrityError as exc:
        await db.rollback()
        if _is_duplicate_active_quote_error(exc):
            raise HTTPException(status_code=409, detail=_DUPLICATE_QUOTE_DETAIL) from exc
        raise
    _wake_worker(queued, immediate=True, project_id=project.id)
    await broadcast_pending(db)
    await _broadcast_changed("restore", project.id, _actor(current_user))
    await db.refresh(project)
    return await _project_response(db, project, summary)


@router.post("/{project_id}/tasks/transfer", response_model=AitoTaskTransferResponse)
async def transfer_tasks(
    project_id: int,
    payload: AitoTaskTransfer,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE),
):
    """Move tasks to another active card, or split them onto a new card for
    the same client (target None).

    Moves, not copies (unlike `merge_project`): the rows change project, so
    each task keeps its id. The moved tasks land after the target's last
    task, in the source's order, and the tasks left behind are renumbered
    from 0.

    Done ticks survive only onto an accepted target — the rule every task
    write follows (`_reject_ticks_without_acceptance`); a split card starts
    as a draft, so its ticks are always cleared.

    Every refusal comes before the first write: an invoiced card on either
    side (409, its lines are accounting), an id that is not this card's
    (409, a stale client list), a split of every task (409, that is a client
    transfer, not a split) and a card transferring to itself (409).
    """
    source = await _get_active_project_or_404(db, project_id)
    _reject_task_change_if_invoiced(source)
    if payload.target_project_id == project_id:
        raise HTTPException(status_code=409, detail="A card cannot transfer tasks to itself")
    stmt = select(AitoTask).where(AitoTask.project_id == project_id).order_by(AitoTask.position, AitoTask.id)
    own = list((await db.execute(stmt)).scalars())
    by_id = {t.id: t for t in own}
    if any(tid not in by_id for tid in payload.task_ids):
        raise HTTPException(status_code=409, detail="The task list changed — refresh and try again")
    moving_ids = set(payload.task_ids)
    moving = [t for t in own if t.id in moving_ids]
    staying = [t for t in own if t.id not in moving_ids]
    split = payload.target_project_id is None
    actor = _actor(current_user)
    if split:
        # Splitting creates a card, so it also needs what create_project
        # needs — the same inline check add_task uses for its tick gate.
        if current_user is not None and not current_user.has_permission(Permission.AITO_CREATE.value):
            raise HTTPException(status_code=403, detail="Splitting creates a card and requires aito:create")
        if not staying:
            raise HTTPException(status_code=409, detail="A card cannot split off every task")
        highest_card = await db.scalar(
            select(func.max(AitoProject.position)).where(
                AitoProject.board_column == "devis", AitoProject.status == "active"
            )
        )
        target = AitoProject(
            description=source.description,
            board_column="devis",
            position=(highest_card + 1) if highest_card is not None else 0,
            status="active",
            client_id=source.client_id,
            tax_id=source.tax_id,
            tax_pct=source.tax_pct,
            client_name=source.client_name,
            client_phone=source.client_phone,
            client_email=source.client_email,
            client_is_company=source.client_is_company,
            client_contact_person_id=source.client_contact_person_id,
            # Travels with the person id: the id alone would show no name.
            client_contact_name=source.client_contact_name,
            client_social_network=source.client_social_network,
            client_social_handle=source.client_social_handle,
            quote_salesperson=source.quote_salesperson,
            quote_status="draft",
            created_by=actor,
        )
        # A brand-new card owns its quote: the worker creates its estimate.
        _mark_pending(target)
        db.add(target)
        await db.flush()  # for target.id
        await auto_watch(db, target.id, current_user.id if current_user else None)
    else:
        target = await _get_active_project_or_404(db, payload.target_project_id)
        if target.quote_invoiced:
            raise HTTPException(
                status_code=409, detail="This project has been invoiced — its tasks can no longer be changed"
            )

    keep_ticks = target.quote_status == "accepted"
    next_position = await _next_task_position(db, target.id)
    for offset, task in enumerate(moving):
        task.project_id = target.id
        task.position = next_position + offset
        if not keep_ticks:
            for service in SERVICES:
                setattr(task, f"{service}_done", False)
    for index, task in enumerate(staying):
        task.position = index

    source_was_pending = _mark_pending_if_ours_noting(source)
    target_was_pending = _mark_pending_if_ours_noting(target)
    await db.flush()  # so _summary_for's SELECTs see the moved rows
    detail = {"task_count": len(moving), "target_id": target.id, "split": split}
    await record(
        db,
        source.id,
        "task.transferred_out",
        actor_class="user",
        actor_name=actor,
        subject_type="project",
        subject_id=target.id,
        subject_label=target.description,
        detail=detail,
    )
    await record(
        db,
        target.id,
        "task.transferred_in",
        actor_class="user",
        actor_name=actor,
        subject_type="project",
        subject_id=source.id,
        subject_label=source.description,
        detail=detail,
    )
    await _record_sync_queued_on_transition(db, source, source_was_pending)
    await _record_sync_queued_on_transition(db, target, target_was_pending)
    # Both columns may move: the source can step back (its ticked work left),
    # the target forward.
    await _apply_rules(db, source, await _summary_for(db, source.id), actor=actor)
    await _apply_rules(db, target, await _summary_for(db, target.id), actor=actor)
    source_queued = source.quote_sync_state == "pending"
    target_queued = target.quote_sync_state == "pending"
    # A split is a card creation: the new card owes Books an estimate now,
    # like create_project's, so it skips the edit window. A move is an edit.
    # The worker tracks the two markers separately: the target's rides along.
    await _commit_and_wake(
        db,
        source_queued or target_queued,
        source.id if source_queued else None,
        immediate=split,
        also_bump=[target.id] if target_queued else [],
    )
    await _broadcast_changed("task", source.id, actor)
    await _broadcast_changed("task", target.id, actor)
    await db.refresh(source)
    await db.refresh(target)
    return AitoTaskTransferResponse(
        source=await _project_response(db, source, await _summary_for(db, source.id)),
        target=await _project_response(db, target, await _summary_for(db, target.id)),
    )


@router.post("/{project_id}/merge", response_model=AitoProjectResponse)
async def merge_project(
    project_id: int,
    payload: AitoMergeRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    # Both, not either: this one request edits the target's quote (update)
    # AND trashes the source (delete), so an operator who may do only one of
    # the two must not get the other through here.
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_UPDATE, Permission.AITO_DELETE),
):
    """Copy another active card's tasks onto this one, then trash that card.

    Copies, never moves: the source keeps its rows, so restoring it from the
    trash brings back the card exactly as it was. The copies land after the
    target's last task, in the source's order, with every service column —
    costs, quantities, discounts, the per-service "subtask" descriptions and
    the printing details — carried over. The copies also carry each task's
    linked project and its delivery records, and the source keeps its own.

    Done ticks travel only when the TARGET is accepted. That is the rule
    every other task write follows (`_reject_ticks_without_acceptance`): a
    tick on an unaccepted quote describes no authorised work. Rather than
    refuse the whole merge for one stale tick, the ticks are cleared.

    An invoiced card on either side is refused: the target's tasks are
    frozen (same 409 as add/update/delete), and the source's lines are
    accounting that must stay on the card that was billed.
    """
    target = await _get_active_project_or_404(db, project_id)
    if payload.source_project_id == project_id:
        raise HTTPException(status_code=409, detail="A project cannot be merged into itself")
    _reject_task_change_if_invoiced(target)
    source = await _get_active_project_or_404(db, payload.source_project_id)
    if source.quote_invoiced:
        raise HTTPException(status_code=409, detail="This project has been invoiced — its tasks stay on it")
    # The checks above read rows that a concurrent merge may trash before this
    # one writes (two operators, a client retry, A<-B racing B<-A). Claim
    # both cards against the LIVE rows before the first write, so only one
    # merge wins and the loser leaves without copying a task or recording
    # an event.
    if not await _claim_active_projects(db, [target.id, source.id]):
        raise HTTPException(status_code=409, detail="One of these cards was just merged or deleted — refresh")

    stmt = select(AitoTask).where(AitoTask.project_id == source.id).order_by(AitoTask.position, AitoTask.id)
    source_tasks = list((await db.execute(stmt)).scalars())
    next_position = await _next_task_position(db, project_id)
    keep_ticks = target.quote_status == "accepted"
    copied_fields = list(AitoTaskBase.model_fields)
    copies: list[tuple[int, AitoTask]] = []  # Fenrir: (source task id, its copy) for the PDM rows below
    for offset, row in enumerate(source_tasks):
        fields = {name: getattr(row, name) for name in copied_fields}
        for service in SERVICES:
            fields[f"{service}_done"] = getattr(row, f"{service}_done") if keep_ticks else False
        # Fenrir: the PDM project link travels with the work (not an API field).
        copy = AitoTask(
            project_id=project_id, position=next_position + offset, linked_project_id=row.linked_project_id, **fields
        )
        db.add(copy)
        copies.append((row.id, copy))

    was_pending = _mark_pending_if_ours_noting(target)
    source.status = "deleted"
    _mark_pending_if_ours(source)
    await db.flush()  # so _summary_for's SELECT sees the copies
    # Fenrir: what the client got stays with the work — each copy gets the
    # source task's delivery rows (the source keeps its own, like its tasks).
    if copies:
        copy_by_source = {source_id: copy.id for source_id, copy in copies}
        delivered = await db.execute(select(AitoTaskDelivery).where(AitoTaskDelivery.task_id.in_(list(copy_by_source))))
        db.add_all(
            AitoTaskDelivery(
                task_id=copy_by_source[d.task_id], revision_id=d.revision_id, created_by_id=d.created_by_id
            )
            for d in delivered.scalars()
        )
        # Fenrir: and so do its prints — queue items and archives move to the copy.
        await project_print_trace.move_task_print_trace(db, copy_by_source)
        await db.flush()
    actor = _actor(current_user)
    await record(
        db,
        target.id,
        "project.merged",
        actor_class="user",
        actor_name=actor,
        subject_type="project",
        subject_id=source.id,
        subject_label=source.description,
        detail={"task_count": len(source_tasks)},
    )
    await record(
        db,
        source.id,
        "project.trashed",
        actor_class="user",
        actor_name=actor,
        subject_type="project",
        subject_id=source.id,
        detail={"merged_into": target.id},
    )
    await _record_sync_queued_on_transition(db, target, was_pending)
    summary = await _summary_for(db, project_id)
    await _apply_rules(db, target, summary, actor=actor)
    queued = target.quote_sync_state == "pending" or source.quote_sync_state == "pending"
    # The worker tracks the two markers separately: the source's rides along.
    # Read before the commit, which expires it.
    source_pending = source.quote_sync_state == "pending"
    await _commit_and_wake(db, queued, target.id, immediate=True, also_bump=[source.id] if source_pending else [])
    if not queued:
        # Same as delete_project: an imported source owes Books nothing, but
        # its payment link still has to be cancelled by the link reconciler.
        request_immediate_sync()
    await _broadcast_changed("merge", target.id, actor)
    await _broadcast_changed("delete", source.id, actor)
    await db.refresh(target)
    return await _project_response(db, target, await _summary_for(db, project_id))


@router.delete("/{project_id}", status_code=204)
async def delete_project(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.AITO_DELETE),
):
    """Soft delete: the row is kept forever, only hidden from the board."""
    project = await _get_active_project_or_404(db, project_id)
    project.status = "deleted"
    _mark_pending_if_ours(project)
    await record(
        db,
        project.id,
        "project.trashed",
        actor_class="user",
        actor_name=_actor(current_user),
        subject_type="project",
        subject_id=project.id,
    )
    queued = project.quote_sync_state == "pending"
    await _commit_and_wake(db, queued, project.id)
    if not queued:
        # An imported quote owes Books nothing here (`_mark_pending_if_ours`
        # left it alone), but its payment link still has to be cancelled
        # now: the wake drain is what runs the link reconciler, and without
        # this the link would stay payable until the next tick.
        request_immediate_sync()
    await _broadcast_changed("delete", project_id, _actor(current_user))
