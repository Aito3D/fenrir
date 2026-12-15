# backend/app/services/aito_payment_links.py
"""Payment links for Aito quotes, minted through Heimdall.

Spec: docs/superpowers/specs/2026-09-12-aito-heimdall-payment-links-design.md.
This module starts with the money rule; the reconcile loop follows.
"""

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from backend.app.models.aito_payment_link import AitoPaymentLink
from backend.app.models.aito_project import AitoProject
from backend.app.services.aito_events import record, utc_now_naive as _now
from backend.app.services.aito_payment_documents import (
    PaymentDocument,
    Scope,
    record_order_payment,
    refresh_order_after_payment,
    scope_columns,
    scope_where,
)
from backend.app.services.heimdall import (
    HeimdallConflict,
    HeimdallNotConfigured,
    HeimdallNotFound,
    HeimdallRateLimited,
    HeimdallUnreachable,
    HeimdallUpstreamError,
    LinkView,
    heimdall_service,
)
from backend.app.services.inbox import broadcast_pending

if TYPE_CHECKING:  # the runtime import stays function-level (import cycle)
    from backend.app.schemas.aito import AitoPaymentLinkView

logger = logging.getLogger(__name__)


async def deposit_pct(db: AsyncSession) -> int:
    """`aito_deposit_pct`: 0 = the link asks for the full total."""
    from backend.app.api.routes.settings import get_setting

    raw = await get_setting(db, "aito_deposit_pct")
    try:
        return max(0, min(100, int(raw))) if raw else 0
    except ValueError:
        return 0


def required_amount(quote_total: float | None, pct: int) -> int | None:
    """What the client must pay online for the quote to count as accepted —
    the ONE function the link amount, the retainer rule and the panel
    warning all read. Integer XPF: the full total rounded, or the deposit
    share rounded UP so a deposit is never a franc short. None when there
    is nothing to pay (no total yet, or a zero total)."""
    if quote_total is None or quote_total <= 0:
        return None
    if pct <= 0:
        return int(round(quote_total))
    return int(math.ceil(quote_total * pct / 100))


def outstanding_amount(required: int, retainer_paid_total: float | None) -> int:
    """What is still owed once the estimate's PAID retainer invoices are
    netted off ``required`` — the link asks for this, not the gross figure.
    Rounded UP so a fractional retainer never leaves the client a franc
    short; zero or negative means the retainers cover it."""
    return int(math.ceil(required - (retainer_paid_total or 0)))


MAX_POLLS_PER_TICK = 40
# How long an unminted INVOICE reservation may sit before the pass writes it
# off (mirrors `aito_terminal_payments.ABANDONED_RESERVATION_SECONDS`). Only
# an operator's own create replays a reservation; the sweep never calls
# Heimdall about one, it only stops it standing in for a link that is never
# coming.
ABANDONED_RESERVATION_SECONDS = 600
# One tick of the quote-sync loop; the per-row backoff counts in these.
_TICK_SECONDS = 300
_MAX_BACKOFF_TICKS = 6
_DEAD_STATUSES = frozenset({"failed", "cancelled", "expired"})
# `processing`: the client's card was accepted and OSB has not settled the money yet (up to a day). Still polled,
# still blocks a second collection, and can be neither cancelled nor replaced.
OPEN_STATUSES = frozenset({"pending", "processing"})
_CLOSED_QUOTE_STATUSES = frozenset({"declined", "expired"})
# time.monotonic() until which the whole reconciler stands down after a 429.
_throttled_until: float | None = None
# One pass at a time. The loop's tick and the panel's Retry
# (routes/aito.py:refresh_payment_link) can reach the same quote in the same
# instant; two passes that both read "no row yet" would both reserve and both
# POST, and the loser's reservation dies on the unique idempotency key while
# a stray live link sits at OSB. Single-process app, so a lock is the whole
# fix — no partial unique index, no migration.
_pass_lock = asyncio.Lock()
# The task running the pass `_pass_lock` guards, while it runs. T-157: the loop
# serves due pushes between the pass's rows, and a served push ends in
# `reconcile_payment_links(changes_only=True)` ON THE SAME TASK. `asyncio.Lock`
# is not re-entrant, so that call would wait forever on the lock its own task
# holds; it runs its pass nested instead (see `reconcile_payment_links`).
_pass_owner: "asyncio.Task | None" = None
# Serialises the RESERVATION window alone — the `current_link` guard read,
# `_next_key`, the insert and its commit — for every path that reserves a row:
# the reconciler's `_create` (already under `_pass_lock`; a second, small lock
# nested inside it costs nothing) and `create_invoice_link`, which is an
# operator HTTP call and takes no pass lock at all. `_next_key` counts rows and
# only then inserts, with awaits in between, while `idempotency_key` is
# `unique=True`: two Create-link clicks (two tabs, two operators on one card),
# or one click landing inside a reconcile pass, would otherwise both compute
# `aito:{pid}:{n}` and the loser's commit would raise IntegrityError — a 500 on
# the button. Same rationale as `aito_terminal_payments._start_lock`; held only
# through the reservation commit, never across a Heimdall round trip, so an
# operator never waits on the network. Single-process app, so a lock is the
# whole fix in-process; `create_invoice_link` also answers a cross-process
# collision as the documented 409.
_reserve_lock = asyncio.Lock()


def _arm_throttle(retry_after: float | None) -> None:
    global _throttled_until
    _throttled_until = time.monotonic() + (retry_after if retry_after and retry_after > 0 else 60.0)


@dataclass(frozen=True)
class Wanted:
    reference: str
    amount: int
    expires_on: str
    # Whether `amount` is a deposit share (pct > 0) or the full total; recorded on the row at mint.
    deposit: bool = field(default=False, compare=False)


# How long a quote Aito writes to Books stays valid, and the life of a
# payment link minted before the quote carries its own expiry.
QUOTE_VALIDITY = timedelta(days=30)


def wanted_link(project: AitoProject, *, pct: int, today: date) -> Wanted | None:
    """The link this project should have right now, or None for "no live
    link": trashed, decided the other way, invoiced, already covered by paid
    retainers, or nothing to pay. Spec §5.3."""
    if project.status != "active" or not project.quote_number:
        return None
    if project.quote_status in _CLOSED_QUOTE_STATUSES or project.quote_invoiced:
        return None
    required = required_amount(project.quote_total, pct)
    if required is None:
        return None
    amount = outstanding_amount(required, project.retainer_paid_total)
    if amount <= 0:
        return None
    expires_on = project.quote_expiry_date or (today + QUOTE_VALIDITY).isoformat()
    return Wanted(reference=project.quote_number, amount=amount, expires_on=expires_on, deposit=pct > 0)


def expires_in_days(expires_on: str, today: date) -> int:
    """Heimdall takes a day count (1–365), never a date; a quote expiring
    today still gets a one-day link."""
    try:
        days = (date.fromisoformat(expires_on) - today).days
    except ValueError:
        days = 1
    return max(1, min(365, days))


def _confirmed_expiry(view: LinkView, fallback: str) -> str:
    """The calendar day (UTC) `view.expires_at` confirms the link actually
    closes on, or `fallback` when Heimdall omitted the field or returned
    something this cannot parse.

    Heimdall closes a link at 23:59:59.999 UTC on `expires_at`'s day (see
    the `expires_on` comment in models/aito_payment_link.py), so the UTC
    calendar date is taken verbatim — never shifted to a local zone, which
    would move the boundary by hours depending on where this process
    happens to run. `expires_on` is `String(10) NOT NULL`, and this feeds
    the reconciler's own drift comparison (`_fields_match`), so a missing
    or malformed value must never raise or produce something unparseable:
    falling back to `fallback` (in practice, the day we asked Heimdall for)
    is the conservative choice — it reproduces exactly what `expires_on`
    held before this function existed, for the one case (an upstream that
    omitted an optional field) that isn't actually new information."""
    if not view.expires_at:
        return fallback
    try:
        parsed = datetime.fromisoformat(view.expires_at.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc)
        return parsed.date().isoformat()
    except (ValueError, TypeError):
        return fallback


def _fields_match(row: AitoPaymentLink, wanted: Wanted, today: date) -> bool:
    """Does the row already satisfy `wanted`? `expires_on` is compared
    against what Heimdall would confirm for `wanted.expires_on` as of a
    REFERENCE day, not the raw quote date. `row.expires_on` stores
    Heimdall's CONFIRMED expiry (see `_adopt`/`_confirmed_expiry`), which
    `expires_in_days` clamps to 365 days out — a quote wanting more than
    that can never produce a row whose `expires_on` equals its raw date, so
    comparing raw dates would mismatch FOREVER and the drift branch below
    would re-PATCH such a link on every single pass. Comparing against the
    clamped target tolerates that: a link already sitting at Heimdall's
    ceiling reads as matching.

    The reference day is `row.checked_at`'s calendar day when the row has
    one (T-011's follow-on to T-012's own comment here), never the live
    `today` — that is what makes a clamped link stop being drift instead of
    merely slowing its rate. `today` alone would still move the ceiling
    forward by one day every day the quote stays clamped (`today + 365`),
    so a permanently-clamped link would keep re-mismatching, and re-PATCHing,
    about once per calendar day forever. `checked_at` is the day Heimdall
    last actually confirmed something for this row, so once a clamped link
    converges it is NOT touched again — `checked_at` stays put, the ceiling
    computed from it stays put, and the comparison keeps agreeing with
    itself indefinitely. A genuine change to `wanted.expires_on` is still
    caught immediately: it changes the raw date being clamped, not the
    reference day, so the recomputed target moves too UNLESS the change
    still resolves to the same ceiling (extending an already-maxed-out quote
    even further out) — and in that case there is truly nothing for
    Heimdall to do, so that is correctly not drift either. `checked_at` is
    only absent for a row nothing has adopted yet, which never reaches this
    comparison with a NULL value in practice (see `reconcile_project`); the
    fallback to `today` exists for the pure-function tests that build a
    detached row by hand."""
    if row.amount != wanted.amount:
        return False
    if row.expires_on == wanted.expires_on:
        # Exactly what was asked for. Checked before the clamp below, which
        # floors at one day out and so can never equal a date already past:
        # a link whose quote has expired would read as drift on every pass
        # while the patch built from the raw dates has nothing in it.
        return True
    reference = row.checked_at.date() if row.checked_at is not None else today
    target = reference + timedelta(days=expires_in_days(wanted.expires_on, reference))
    return row.expires_on == target.isoformat()


def needs_action(row: AitoPaymentLink | None, wanted: Wanted | None, today: date) -> bool:
    """Would `reconcile_project` do anything for this pair? The §5.4 table
    read as a predicate, with no Heimdall call: the wake path uses it to
    visit only the projects whose link drifted from the quote (a total or
    expiry moved, a renumber, an invoicing, a link still owed) and leave
    the steady state alone."""
    if row is None:
        return wanted is not None
    if row.heimdall_id is None:
        return True  # a reservation is always completed
    if row.status in ("paid", "processing"):
        return False
    if row.status in _DEAD_STATUSES:
        return wanted is not None
    # pending
    return wanted is None or row.reference != wanted.reference or not _fields_match(row, wanted, today)


def _adopt(row: AitoPaymentLink, view: LinkView, now: datetime, *, expires_fallback: str | None = None) -> None:
    """`expires_on` becomes the calendar day Heimdall's `expires_at`
    confirms (`_confirmed_expiry`) — never the day we merely asked for
    (see T-012). Falls back to `expires_fallback` when given, else the
    row's own current value, when Heimdall omitted or garbled the field."""
    row.heimdall_id = view.id
    row.status = view.status
    row.amount = view.amount
    if view.url:
        row.url = view.url
    row.expires_on = _confirmed_expiry(view, expires_fallback if expires_fallback is not None else row.expires_on)
    row.checked_at = now
    row.sync_error = None
    row.sync_failures = 0


class PatchDidNotConverge(Exception):
    """T-011: Heimdall answered the PATCH with 2xx, but the view it returned
    still does not satisfy `wanted` once `_adopt` has recorded it (clamped
    server-side, a stale read, or the write simply not sticking). Never
    raised past `reconcile_project` — only ever fed to `_fail`, so the row
    gets the same backoff and visible `sync_error` as any other Heimdall
    failure, rather than looking healthy while re-sending an identical PATCH
    every single tick forever."""


def _fail(row: AitoPaymentLink, exc: Exception, now: datetime) -> None:
    """`checked_at` is the last Heimdall CONTACT (success or failure), not
    the last success: the backoff below counts from it. Stamped with the
    caller's `now`, never the DB's onupdate clock, so tests can drive it."""
    row.sync_error = str(exc)[:500]
    row.sync_failures = (row.sync_failures or 0) + 1
    row.checked_at = now


def _in_backoff(row: AitoPaymentLink, now: datetime) -> bool:
    if not row.sync_failures or row.checked_at is None:
        return False
    wait = timedelta(seconds=_TICK_SECONDS * min(row.sync_failures, _MAX_BACKOFF_TICKS))
    return now - row.checked_at < wait


async def current_link(db: AsyncSession, scope: Scope, *, kind: str | None = "quote") -> AitoPaymentLink | None:
    """The newest un-superseded link of one kind. The reconciler, the
    tracking page and the board all mean the QUOTE link; invoice links are
    reached only by the block that created them (`kind="invoice"`). `scope`
    is a project id or `("order", salesorder_id)`; `kind=None` is any kind
    (an order has one link slot, whatever document it is for)."""
    stmt = select(AitoPaymentLink).where(scope_where(AitoPaymentLink, scope), AitoPaymentLink.superseded_at.is_(None))
    if kind is not None:
        stmt = stmt.where(AitoPaymentLink.document_kind == kind)
    stmt = stmt.order_by(AitoPaymentLink.id.desc()).limit(1)
    return (await db.execute(stmt)).scalar_one_or_none()


async def current_links(db: AsyncSession, project_ids: list[int], *, kind: str = "quote") -> dict[int, AitoPaymentLink]:
    """One query for a whole board: the newest un-superseded row of one kind per project."""
    if not project_ids:
        return {}
    stmt = (
        select(AitoPaymentLink)
        .where(
            AitoPaymentLink.project_id.in_(project_ids),
            AitoPaymentLink.salesorder_id.is_(None),
            AitoPaymentLink.superseded_at.is_(None),
            AitoPaymentLink.document_kind == kind,
        )
        .order_by(AitoPaymentLink.project_id, AitoPaymentLink.id.desc())
    )
    out: dict[int, AitoPaymentLink] = {}
    for row in (await db.execute(stmt)).scalars():
        out.setdefault(row.project_id, row)
    return out


async def _next_key(db: AsyncSession, scope: Scope) -> str:
    count = (await db.execute(select(AitoPaymentLink.id).where(scope_where(AitoPaymentLink, scope)))).scalars().all()
    if isinstance(scope, tuple):
        return f"order:{scope[1]}:{len(count) + 1}"
    return f"aito:{scope}:{len(count) + 1}"


async def _after_invoice_paid(db: AsyncSession, project_id: int) -> None:
    """Hook for the figures refresh a paid INVOICE link triggers. Filled by
    aito_manual_payments.refresh_after_payment once that module exists; a
    lazy import here keeps this module free of the Zoho client."""
    from backend.app.services.aito_manual_payments import refresh_after_payment

    await refresh_after_payment(db, project_id, "invoice")


async def _became_paid(db: AsyncSession, row: AitoPaymentLink, *, now: datetime) -> None:
    """Everything a link's transition to `paid` triggers, wherever it was
    discovered — a poll, a cancel racing a payment (409), a patch racing one
    (409). `row.status` must already be `'paid'` (the caller's `_adopt` set
    it) before this runs. Stamps `paid_at`, records the story event and —
    for a QUOTE link — accepts the quote if the project is still active, then
    commits. An INVOICE link accepts nothing: the quote was accepted long
    before it was billed; it only refreshes the invoice figures.

    For a QUOTE link the paid state, its event and the acceptance commit
    TOGETHER (`apply_quote_decision`'s commit, or the one below when nothing
    is accepted): a failure before that commit is rolled back here, whole —
    `status` included, since the caller's `_adopt` is not committed yet — so
    the link is still `pending` and the pass's poll credits it again on a
    later tick, instead of a paid row the poll never revisits and a quote
    that is never accepted.

    An ORDER row (`salesorder_id` set) loads no project and accepts nothing:
    its paid state commits with the order's `payment.received` (the status
    transition is the once-only marker: a rollback leaves it `pending`, so
    the poll credits it again), then the order is refreshed, best effort."""
    if row.salesorder_id is not None:
        salesorder_id = row.salesorder_id
        row.paid_at = now
        try:
            await record_order_payment(db, salesorder_id, amount=row.amount, method="link", since=row.created_at)
            await db.commit()
            await broadcast_pending(db)
        except Exception:
            await db.rollback()
            raise
        await refresh_order_after_payment(db, salesorder_id)
        await db.refresh(row)  # a failed refresh rolls back and expires `row`; callers read it after this
        return
    project_id = row.project_id
    kind = row.document_kind or "quote"
    amount = row.amount
    reference = row.reference
    row.paid_at = now
    try:
        await record(
            db,
            project_id,
            "payment_link.paid",
            actor_class="system",
            subject_type="project",
            subject_id=project_id,
            detail={
                "reference": reference,
                "amount": amount,
                "heimdall_id": row.heimdall_id,
                "document_kind": kind,
            },
        )
        if kind == "quote":
            from backend.app.services.aito_quote_status import accept_or_notify

            project = await db.get(AitoProject, project_id)
            if project is not None and project.status == "active":
                await accept_or_notify(
                    db, project, source="payment_link", detail={"amount": amount, "reference": reference}
                )
        await db.commit()
        await broadcast_pending(db)
    except Exception:
        # Never let a caller commit the paid state without the acceptance it
        # triggers: discard both, so the link reads `pending` and is re-polled.
        await db.rollback()
        raise
    if kind == "invoice":
        await _after_invoice_paid(db, project_id)
    else:
        project = await db.get(AitoProject, project_id)
        if project is not None and project.quote_invoiced:
            # Paid in the window between Create invoice and the link's cancel:
            # put the money on the invoice now, not at the hourly sweep.
            from backend.app.services import aito_manual_payments

            await aito_manual_payments.refresh_after_payment(db, project_id, "quote")


async def _create(
    db: AsyncSession,
    project: AitoProject,
    wanted: Wanted,
    *,
    now: datetime,
    kind: str,
    extra_detail: dict | None = None,
) -> None:
    """Reserve, commit, POST, complete. A crash between the two commits
    leaves a reservation the next pass re-POSTs under the same key.
    `created_at` is stamped explicitly (not left to the server default) so a
    retry days later still asks Heimdall for the SAME `expires_in_days` —
    see `_complete`. The reservation runs under `_reserve_lock` so an
    operator's `create_invoice_link` cannot compute the same `:n` key from
    the same per-project counter at the same instant."""
    async with _reserve_lock:
        row = AitoPaymentLink(
            project_id=project.id,
            idempotency_key=await _next_key(db, project.id),
            reference=wanted.reference,
            amount=wanted.amount,
            expires_on=wanted.expires_on,
            created_at=now,
            document_kind="quote",
            document_number=wanted.reference,
            deposit=wanted.deposit,
        )
        db.add(row)
        await db.commit()
    await _complete(db, project, row, now=now, kind=kind, extra_detail=extra_detail)


async def _complete(
    db: AsyncSession,
    project: AitoProject,
    row: AitoPaymentLink,
    *,
    now: datetime,
    kind: str,
    extra_detail: dict | None = None,
    record_event: bool = True,
) -> None:
    """POST the reservation. `expires_in_days` is computed from the
    reservation's OWN day (`row.created_at`), never `today`: a retry of an
    unfinished reservation on a later day must send the exact same body
    under the same idempotency key, or Heimdall sees a changed body and
    answers 409 forever instead of replaying the first response.

    `record_event=False` lets a caller that is about to cancel this same
    reservation right back (the quote it was for has moved on since the POST
    was reserved) complete it WITHOUT telling the story it was ever offered
    to the client — only the `payment_link.cancelled`/`.replaced` that
    follows gets recorded."""
    view = await heimdall_service.create_link(
        db,
        idempotency_key=row.idempotency_key,
        reference=row.reference,
        amount=row.amount,
        expires_in_days=expires_in_days(row.expires_on, row.created_at.date()),
    )
    _adopt(row, view, now)
    if record_event:
        await record(
            db,
            project.id,
            kind,
            actor_class="system",
            subject_type="project",
            subject_id=project.id,
            detail={
                "reference": row.reference,
                "amount": row.amount,
                "expires_on": row.expires_on,
                "heimdall_id": row.heimdall_id,
                **(extra_detail or {}),
            },
        )
    await db.commit()


async def _cancel(
    db: AsyncSession,
    project: AitoProject | None,
    row: AitoPaymentLink,
    *,
    now: datetime,
    reason: str,
    record_event: bool = True,
) -> bool:
    """`record_event=False` lets a caller that already records its OWN event
    for this transition (a renumber, which records `payment_link.replaced`
    with `detail.reason` instead) suppress the `payment_link.cancelled` that
    would otherwise double up the story.

    Returns True when the link turned out to be PAID instead of cancellable —
    money wins over the cancel we were attempting. Callers must branch on
    this return value and never on `row.status` afterwards: the `_became_paid`
    below reaches `accept_quote`, whose best-effort Books push rolls the
    session back on failure and EXPIRES `row`, so a bare `row.status` read
    after this call can raise `MissingGreenlet`."""
    try:
        view = await heimdall_service.cancel_link(db, row.heimdall_id)
        _adopt(row, view, now)
    except HeimdallConflict:
        # Already settled at OSB (paid/expired meanwhile): read the truth.
        was = row.status
        _adopt(row, await heimdall_service.get_payment(db, row.heimdall_id), now)
        if row.status == "paid":
            if was != "paid":
                await _became_paid(db, row, now=now)  # commits (and may roll back)
            else:
                # Unreachable today (a paid row never reaches a cancel), but
                # `_adopt` has already dirtied the session: commit rather than
                # return with pending writes for someone else to trip over.
                await db.commit()
            return True  # money wins over the cancel we were attempting
        if row.status in OPEN_STATUSES:
            # The card was accepted, or Heimdall refused while its own copy still says pending (the bank holds a
            # payment Heimdall has not recorded yet): recording a cancel here would let the caller collect the same
            # money again, and would say "cancelled" of a link that is still live.
            await db.commit()
            raise
    if record_event:
        assert project is not None  # an order row (no project) always passes record_event=False
        await record(
            db,
            project.id,
            "payment_link.cancelled",
            actor_class="system",
            subject_type="project",
            subject_id=project.id,
            detail={"reference": row.reference, "reason": reason, "heimdall_id": row.heimdall_id},
        )
    await db.commit()
    return False


async def _record_failure(db: AsyncSession, project_id: int, exc: Exception, now: datetime) -> None:
    """Store a Heimdall failure on the project's current row (backoff and
    the panel read it). The caller has already rolled the session back."""
    row = await current_link(db, project_id)
    if row is not None:
        _fail(row, exc, now)
        await db.commit()


async def _store_unexpected_failure(
    db: AsyncSession, exc: Exception, now: datetime, *, row_id: int | None = None, project_id: int = 0
) -> None:
    """T-083: store a failure nothing more specific caught (e.g. `accept_quote`
    raising inside `_became_paid`) on a PENDING row, so it backs off and shows
    a `sync_error` instead of being retried first on every tick. The caller
    has rolled back, so the row is RE-FETCHED here — by `row_id`, or as the
    project's current quote link — never the pre-rollback object, whose
    expired attributes would lazy-load and raise `MissingGreenlet`. A row
    that is no longer pending (an invoice link whose paid state committed
    before its follow-up failed) is left alone: a paid row is never
    re-adopted, so an error stamped on it would stick forever. A failure of
    this write itself is only logged."""
    try:
        row = await db.get(AitoPaymentLink, row_id) if row_id is not None else await current_link(db, project_id)
        if row is not None and row.status == "pending":
            _fail(row, exc, now)
            await db.commit()
    except SQLAlchemyError as exc2:
        logger.warning("payment link: storing failure on row failed: %s", exc2)
        await db.rollback()


async def _replace_lost(
    db: AsyncSession,
    project_id: int,
    exc: HeimdallNotFound,
    *,
    now: datetime,
    pct: int,
    today: date,
) -> None:
    """Heimdall answered 404 for an id this ledger holds: the link was
    deleted there, or Heimdall came back from a backup that predates it.
    Retrying the same id would fail forever, and the quote would sit without
    a live link. So: the row goes dead (`failed`, the 404 as its error, NO
    backoff — dead is not "try later"), and if the quote still wants a link
    a fresh one is minted right now, in the same pass, recorded as a
    replacement with `reason: "lost"`. Unwanted, it is just told once in the
    story as a cancellation for the same reason.

    The caller has rolled back; row and project are re-read here."""
    row = await current_link(db, project_id)
    project = await db.get(AitoProject, project_id)
    if row is None or project is None or row.heimdall_id is None:
        return
    if row.status == "paid" or row.status in _DEAD_STATUSES:
        return  # settled already; a poll never touched it, nothing to replace
    row.status = "failed"
    row.sync_error = str(exc)[:500]
    row.checked_at = now
    wanted = wanted_link(project, pct=pct, today=today)
    if wanted is None:
        await record(
            db,
            project_id,
            "payment_link.cancelled",
            actor_class="system",
            subject_type="project",
            subject_id=project_id,
            detail={"reference": row.reference, "reason": "lost", "heimdall_id": row.heimdall_id},
        )
        await db.commit()
        return
    row.superseded_at = now
    await db.commit()
    await _create(db, project, wanted, now=now, kind="payment_link.replaced", extra_detail={"reason": "lost"})


def _cancel_reason(project: AitoProject, amount: int | None) -> str:
    if project.status != "active":
        return "trashed"
    if project.quote_status in _CLOSED_QUOTE_STATUSES:
        return str(project.quote_status)
    if project.quote_invoiced:
        return "invoiced"
    if amount is not None and (project.retainer_paid_total or 0) >= amount:
        return "retainer"
    # Outside the spec's cancel vocabulary (declined/expired/invoiced/retainer/
    # trashed) on purpose: reached only when `required_amount` came back None,
    # i.e. the quote total dropped to zero or below and there is simply nothing
    # left to pay. The timeline renders the token raw; mapping tokens to
    # translated phrases is a phase-2 lead.
    return "nothing_to_pay"


async def reconcile_project(
    db: AsyncSession,
    project: AitoProject,
    *,
    pct: int,
    today: date,
    now: datetime,
    force: bool = False,
) -> bool:
    """Spec §5.4, one project. Commits its own work; a Heimdall failure is
    stored on the row and never raises past here — except a 429, which the
    pass handler turns into a throttle. The WHOLE body runs under one
    try/except, including the very first read off `project`: nothing is
    read before the try, so even a stale/expired `project` handed in by a
    caller (a bare attribute access raises `MissingGreenlet`, a
    `SQLAlchemyError` subclass) is caught and isolated like any other
    failure, rather than escaping and aborting the whole pass.

    `force=True` bypasses the per-row backoff. The loop never passes it; the
    panel's Retry (routes/aito.py:refresh_payment_link) always does, because
    Retry is only OFFERED while the row carries a sync_error — which is
    precisely when the row is inside its backoff window.

    Returns True only when the failure it stored was a `HeimdallUnreachable`
    (no answer at all), which tells the pass to stop calling Heimdall for the
    rest of that pass; every other outcome returns False."""
    project_id: int | None = None
    try:
        project_id = project.id
        wanted = wanted_link(project, pct=pct, today=today)
        row = await current_link(db, project_id)
        if row is not None and not force and _in_backoff(row, now):
            return False
        if row is None:
            if wanted is not None:
                await _create(db, project, wanted, now=now, kind="payment_link.created")
            return False
        if row.heimdall_id is None:
            # A reservation: the POST it stands for may already have reached
            # Heimdall and only the commit that would have recorded
            # `heimdall_id` failed — that is the whole reason reservations
            # exist. So it is never abandoned outright. But it must not be
            # completed BLINDLY under its original terms either: if the
            # quote it was for has since been declined, invoiced or
            # trashed, `_complete` would mint (or reveal) a live, payable
            # link for a dead quote, if only for the instant before the
            # next tick cancels it. Re-check `wanted` against what this
            # reservation promised first.
            if wanted is not None and row.reference == wanted.reference and row.amount == wanted.amount:
                # Unchanged since the reservation was made: proceed exactly
                # as before.
                await _complete(db, project, row, now=now, kind="payment_link.created")
                return False
            # Something moved on. Complete it anyway, under the SAME
            # idempotency key, so a POST that already succeeded is replayed
            # rather than a second link minted — but QUIETLY: the client was
            # never actually offered this link, so no `payment_link.created`
            # enters the story. Then cancel it immediately, in the same
            # pass, so there is no tick where a live link for a dead or
            # stale reservation is exposed to the panel.
            await _complete(db, project, row, now=now, kind="payment_link.created", record_event=False)
            if wanted is None:
                await _cancel(
                    db,
                    project,
                    row,
                    now=now,
                    reason=_cancel_reason(project, required_amount(project.quote_total, pct)),
                )
                return False
            # Still owed, just not what this reservation promised (a
            # renumber or a repricing raced the crash that orphaned it):
            # cancel it and mint a fresh one under the current terms, same
            # as a renumber on an already-completed row.
            reason = "renumbered" if row.reference != wanted.reference else "repriced"
            if await _cancel(db, project, row, now=now, reason=reason, record_event=False):
                return False  # the client paid the stale reservation; nothing to replace
            row.superseded_at = now
            await db.commit()
            await _create(db, project, wanted, now=now, kind="payment_link.replaced", extra_detail={"reason": reason})
            return False
        if row.status in ("paid", "processing"):
            return False
        if row.status in _DEAD_STATUSES:
            if wanted is not None:
                row.superseded_at = now
                await db.commit()
                await _create(db, project, wanted, now=now, kind="payment_link.replaced")
            return False
        # pending
        if wanted is None:
            await _cancel(
                db, project, row, now=now, reason=_cancel_reason(project, required_amount(project.quote_total, pct))
            )
            return False
        if row.reference != wanted.reference:
            # One event for a renumber (payment_link.replaced, reason
            # carried in its detail), not a cancelled/replaced pair.
            #
            # Branch on the RETURN value, never on `row.status`: the paid
            # branch inside `_cancel` reaches `accept_quote`, whose failed
            # Books push rolls the session back and expires `row` — a bare
            # re-read here would raise `MissingGreenlet`, be caught below, and
            # stamp sync_error/sync_failures on a row that had just turned
            # PAID (and is therefore never re-adopted, so the error would
            # stick forever).
            if await _cancel(db, project, row, now=now, reason="renumbered", record_event=False):
                return False  # the client paid the old link; nothing to replace
            row.superseded_at = now
            await db.commit()
            await _create(
                db, project, wanted, now=now, kind="payment_link.replaced", extra_detail={"reason": "renumbered"}
            )
            return False
        if not _fields_match(row, wanted, today):
            try:
                view = await heimdall_service.patch_link(
                    db,
                    row.heimdall_id,
                    amount=wanted.amount if row.amount != wanted.amount else None,
                    expires_in_days=expires_in_days(wanted.expires_on, today)
                    if row.expires_on != wanted.expires_on
                    else None,
                )
                # `_adopt` below unconditionally resets sync_failures/
                # sync_error to a clean bill of health — save what they were
                # BEFORE that, in case the patch turns out not to have
                # converged and they need restoring (T-011).
                prior_failures = row.sync_failures or 0
                prior_amount, prior_expires_on = row.amount, row.expires_on
                _adopt(row, view, now, expires_fallback=wanted.expires_on)
                if row.amount == wanted.amount:
                    row.deposit = wanted.deposit  # the link now asks for this kind of amount
                if _fields_match(row, wanted, today):
                    # Converged: tell the story an amount or expiry change
                    # actually reached the client-facing link (T-011 — this
                    # used to be silent, e.g. `04-amount-drift`'s golden
                    # scenario, `events: []`, on the success path too).
                    await record(
                        db,
                        project.id,
                        "payment_link.updated",
                        actor_class="system",
                        subject_type="project",
                        subject_id=project.id,
                        detail={
                            "reference": row.reference,
                            "amount": row.amount,
                            "expires_on": row.expires_on,
                            "previous_amount": prior_amount,
                            "previous_expires_on": prior_expires_on,
                            "heimdall_id": row.heimdall_id,
                        },
                    )
                    await db.commit()
                else:
                    # Heimdall answered 2xx, but the view it confirmed still
                    # doesn't satisfy `wanted` (clamped server-side, a stale
                    # read, or the write simply didn't stick). Treating that
                    # 2xx as success — the old behavior — left the row
                    # looking perfectly healthy while re-sending the exact
                    # same PATCH every single tick forever, spending
                    # Heimdall's rate-limit budget for nothing. Restore the
                    # failure count `_adopt` just zeroed and fail properly:
                    # same backoff cap and visible `sync_error` as any other
                    # persistent Heimdall failure, offering the operator the
                    # panel's Retry instead of a silent, endless loop.
                    row.sync_failures = prior_failures
                    _fail(
                        row,
                        PatchDidNotConverge(
                            f"Heimdall did not apply the requested change: wanted amount={wanted.amount} "
                            f"expires_on={wanted.expires_on}, confirmed amount={row.amount} "
                            f"expires_on={row.expires_on}"
                        ),
                        now,
                    )
                    await db.commit()
            except HeimdallConflict:
                # The link left `pending` under us: adopt the truth. A
                # patch racing a payment is credited right now instead of
                # waiting for the next poll to notice.
                was = row.status
                _adopt(row, await heimdall_service.get_payment(db, row.heimdall_id), now)
                if row.status == "paid" and was != "paid":
                    await _became_paid(db, row, now=now)
                else:
                    await db.commit()
    except HeimdallRateLimited:
        raise
    except HeimdallNotFound as exc:
        # Before the generic branch (it is a subclass): a 404 is not a
        # transient failure to back off from, it is a link that no longer
        # exists. Replace it now — and treat a failure of the replacement
        # itself exactly like any other Heimdall failure.
        logger.warning("payment link for project %s is gone at Heimdall, replacing: %s", project_id, exc)
        await db.rollback()
        if project_id is None:
            return False
        try:
            await _replace_lost(db, project_id, exc, now=now, pct=pct, today=today)
        except HeimdallRateLimited:
            raise
        except (HeimdallUpstreamError, HeimdallNotConfigured, SQLAlchemyError) as exc2:
            logger.warning("payment link replacement failed for project %s: %s", project_id, exc2)
            await db.rollback()
            await _record_failure(db, project_id, exc2, now)
            return isinstance(exc2, HeimdallUnreachable)
    except (HeimdallUpstreamError, HeimdallNotConfigured, SQLAlchemyError) as exc:
        # `HeimdallNotConfigured` is NOT a `HeimdallUpstreamError` subclass:
        # a token in the wrong shape passes `is_configured` (non-empty) but
        # fails `parse_credential` on every call. Stored like any other
        # Heimdall failure, so the pass moves on and the panel shows it.
        logger.warning("payment link reconcile failed for project %s: %s", project_id, exc)
        await db.rollback()
        if project_id is None:
            # The very first read off `project` was itself what failed (an
            # already-expired object handed in) — there is no id to look a
            # row up by, so there is nothing more to record.
            return False
        await _record_failure(db, project_id, exc, now)
        return isinstance(exc, HeimdallUnreachable)
    return False


async def _age_out_abandoned_invoice_reservations(db: AsyncSession, *, now: datetime) -> int:
    """Write off unminted INVOICE reservations older than
    `ABANDONED_RESERVATION_SECONDS` — the create died between the reservation
    commit and Heimdall's answer, and nothing in the pass would ever touch
    that row again (the mint loop is quote-only, the poll needs a
    `heimdall_id`). No Heimdall call: the row is simply marked `failed` so the
    block offers to create a link again, and the story gets a
    `payment_link.cancelled` with `reason: "abandoned"`. Quote reservations
    are left alone — `reconcile_project` re-POSTs those under their own key
    every pass, which is how they were always meant to resolve."""
    cutoff = now - timedelta(seconds=ABANDONED_RESERVATION_SECONDS)
    stmt = (
        select(AitoPaymentLink.id)
        .where(
            (AitoPaymentLink.document_kind == "invoice") | AitoPaymentLink.salesorder_id.is_not(None),
            AitoPaymentLink.status == "pending",
            AitoPaymentLink.heimdall_id.is_(None),
            AitoPaymentLink.superseded_at.is_(None),
            AitoPaymentLink.created_at < cutoff,
        )
        .order_by(AitoPaymentLink.id)
        .limit(MAX_POLLS_PER_TICK)
    )
    aged = 0
    for rid in list((await db.execute(stmt)).scalars().all()):
        try:
            row = await db.get(AitoPaymentLink, rid)
            if row is None:
                continue
            # A conditional claim, not an ORM set: a reservation a `create_invoice_link` replay minted since the
            # listing above matches nothing and is left alone, with no event (as the terminal sweep does).
            claimed = await db.execute(
                update(AitoPaymentLink)
                .where(
                    AitoPaymentLink.id == rid,
                    AitoPaymentLink.status == "pending",
                    AitoPaymentLink.heimdall_id.is_(None),
                )
                .values(status="failed", sync_error="reservation abandoned", checked_at=now)
                .execution_options(synchronize_session=False)
            )
            if cast(CursorResult, claimed).rowcount != 1:
                await db.rollback()
                continue
            set_committed_value(row, "status", "failed")
            set_committed_value(row, "sync_error", "reservation abandoned")
            set_committed_value(row, "checked_at", now)
            await db.commit()
            if row.salesorder_id is not None:  # an order row: no Aito timeline to tell
                aged += 1
                continue
            await record(
                db,
                row.project_id,
                "payment_link.cancelled",
                actor_class="system",
                subject_type="project",
                subject_id=row.project_id,
                detail={
                    "reference": row.reference,
                    "reason": "abandoned",
                    "heimdall_id": None,
                    "document_kind": "invoice",
                },
            )
            await db.commit()
            aged += 1
        except SQLAlchemyError as exc:
            logger.warning("payment link sweep: ageing out reservation %s failed: %s", rid, exc)
            await db.rollback()
    return aged


async def poll_link(db: AsyncSession, row: AitoPaymentLink, *, now: datetime) -> bool:
    """One GET for a pending link. Spec §5.5. `paid` credits and accepts.
    A 404 propagates: the link is gone at Heimdall and the pass replaces it
    (`_replace_lost`) — that needs the pass's money settings, which a poll
    does not carry. Returns True only when the GET never got an answer
    (`HeimdallUnreachable`, stored on the row like any other failure): the
    pass stops polling on it."""
    try:
        view = await heimdall_service.get_payment(db, row.heimdall_id)
    except (HeimdallRateLimited, HeimdallNotFound):
        raise
    except (HeimdallUpstreamError, HeimdallNotConfigured) as exc:
        _fail(row, exc, now)
        await db.commit()
        return isinstance(exc, HeimdallUnreachable)
    was = row.status
    _adopt(row, view, now)
    if row.status == "paid" and was != "paid":
        await _became_paid(db, row, now=now)
        return False
    await db.commit()
    return False


async def reconcile_payment_links(
    db: AsyncSession,
    *,
    only_project_id: int | None = None,
    only_link_id: int | None = None,
    changes_only: bool = False,
    now: datetime | None = None,
    today: date | None = None,
    force: bool = False,
    serve_due_pushes: Callable[[AsyncSession], Awaitable[int]] | None = None,
) -> int:
    """One pass: reconcile every quoted project, then poll pending links.
    Returns the number of projects visited. Silent no-op when Heimdall is not
    configured or the 429 throttle is armed.

    `force=True` bypasses the per-row backoff in BOTH halves (reconcile and
    poll) — the panel's Retry, which is only offered on a row that IS backed
    off. The loop never sets it.

    `changes_only=True` is the wake path (the drain right after a quote was
    created or pushed): it visits only the projects `needs_action` flags —
    a link still owed, or one whose amount, expiry or reference no longer
    matches the quote Books just confirmed — and skips the poll half, so a
    wake spends nothing of the polling budget. A changed total reaches
    Heimdall within seconds of the push instead of at the next full tick.

    `only_link_id` is the Heimdall webhook's wake (routes/aito_payments.py):
    no project is reconciled and the poll half reads that ONE ledger row —
    a quote, invoice or Order Board link alike — if it is still pending.
    Same lock, same `poll_link`, same lost-link handling as the tick.

    Ids are materialised up front and each row/project is re-fetched with
    `db.get()` INSIDE its own loop iteration, never held onto across
    iterations: a rollback anywhere in this pass (a Heimdall failure, a
    Books push failure inside `accept_quote`, an unexpected DB error)
    expires every ORM object the session is tracking, not just the one the
    failure was about. Holding a list of already-loaded objects across
    iterations would turn iteration N's failure into a bare-attribute
    `MissingGreenlet` on iteration N+1; re-fetching by id avoids it.

    A `HeimdallUnreachable` (DNS, connect, read timeout — a hung Heimdall
    costs the full client timeout per call) is stored on the row it hit, and
    then the pass makes no further Heimdall call: the remaining projects and
    pending links are left untouched for the next tick, so one pass never
    holds `_pass_lock` (and the sync loop) for MAX_POLLS_PER_TICK timeouts.
    Only this pass stands down — no throttle window is armed, so the next
    tick and the panel's Retry both try again. A Heimdall ANSWER (4xx, 5xx,
    `HeimdallAmbiguous`) does not stop the pass.

    T-157: the loop passes ``serve_due_pushes`` (its own
    ``_serve_due_pushes``, handed in rather than imported to avoid the import
    cycle), served before each project of the reconcile half and each link of
    the poll half, so a route waiting in ``flush_and_wait`` waits for one
    Heimdall round trip, not the whole pass. A push served there ends in this
    function again (``changes_only``), on the task already holding
    ``_pass_lock``: that call runs its pass nested, between two rows of the
    outer one, rather than deadlocking on the lock. Left ``None`` (the
    default), nothing is served.
    """
    global _pass_owner
    if not await heimdall_service.is_configured(db):
        return 0
    if _throttled_until is not None and time.monotonic() < _throttled_until:
        return 0
    if _pass_owner is not None and _pass_owner is asyncio.current_task():
        # Re-entered from a push the outer pass served between its rows. Not
        # concurrent with it: the outer pass is suspended at a row boundary,
        # its previous row committed, and it re-fetches every row by id.
        return await _run_pass(
            db,
            only_project_id=only_project_id,
            only_link_id=only_link_id,
            changes_only=changes_only,
            now=now,
            today=today,
            force=force,
        )
    async with _pass_lock:
        # Re-checked under the lock: the pass we just waited for may have
        # hit the 429 that arms this.
        if _throttled_until is not None and time.monotonic() < _throttled_until:
            return 0
        _pass_owner = asyncio.current_task()
        try:
            return await _run_pass(
                db,
                only_project_id=only_project_id,
                only_link_id=only_link_id,
                changes_only=changes_only,
                now=now,
                today=today,
                force=force,
                serve_due_pushes=serve_due_pushes,
            )
        finally:
            _pass_owner = None


async def _run_pass(
    db: AsyncSession,
    *,
    only_project_id: int | None,
    only_link_id: int | None = None,
    changes_only: bool,
    now: datetime | None,
    today: date | None,
    force: bool,
    serve_due_pushes: Callable[[AsyncSession], Awaitable[int]] | None = None,
) -> int:
    """The body of `reconcile_payment_links`, run under `_pass_lock`."""

    global _throttled_until

    async def serve() -> bool:
        """Serve the due pushes; True when a 429 the served push's own nested
        pass hit armed this reconciler's throttle, and the pass must stop.
        ``serve_due_pushes`` contains its own failures (logged, rolled back)."""
        if serve_due_pushes is None:
            return False
        await serve_due_pushes(db)
        return _throttled_until is not None and time.monotonic() < _throttled_until

    now = now or _now()
    today = today or now.date()
    pct = await deposit_pct(db)
    stmt = select(AitoProject.id).where(
        AitoProject.quote_number.is_not(None), AitoProject.quote_sync_state != "unmanaged"
    )
    if only_project_id is not None:
        stmt = stmt.where(AitoProject.id == only_project_id)
    project_ids = list((await db.execute(stmt.order_by(AitoProject.id))).scalars().all())
    if only_link_id is not None:
        project_ids = []  # the webhook's wake polls one row and reconciles nothing
    if changes_only:
        have = await current_links(db, project_ids)
        projects = (await db.execute(select(AitoProject).where(AitoProject.id.in_(project_ids)))).scalars()
        drifted = {p.id for p in projects if needs_action(have.get(p.id), wanted_link(p, pct=pct, today=today), today)}
        project_ids = [pid for pid in project_ids if pid in drifted]
    visited = 0
    stood_down = False  # a HeimdallUnreachable in this pass: no more Heimdall calls
    try:
        for pid in project_ids:
            # Between rows: the previous project committed (or rolled back)
            # and this one is fetched below, after the served push.
            if await serve():
                return visited
            # The `db.get` is INSIDE the try: a previous iteration's rollback
            # can leave the session in a state where even the fetch raises,
            # and a fetch error must isolate to its own item rather than
            # abort the whole pass.
            try:
                project = await db.get(AitoProject, pid)
                if project is None:
                    continue
                visited += 1
                if await reconcile_project(db, project, pct=pct, today=today, now=now, force=force):
                    stood_down = True
                    logger.warning("payment link pass: Heimdall unreachable, standing down for this pass")
                    break
            except HeimdallRateLimited:
                raise
            except SQLAlchemyError as exc:
                logger.warning("payment link reconcile: project %s failed unexpectedly: %s", pid, exc)
                await db.rollback()
            except Exception as exc:  # noqa: BLE001 -- one project's failure must not end the pass
                # T-083: e.g. a 409 racing a payment whose `accept_quote`
                # fails — `_became_paid` rolled the link back to `pending`,
                # so without a stored failure it would abort every pass here.
                logger.warning("payment link reconcile: project %s failed unexpectedly: %s", pid, exc)
                await db.rollback()
                await _store_unexpected_failure(db, exc, now, project_id=pid)
        if not changes_only:
            _throttled_until = None
            await _age_out_abandoned_invoice_reservations(db, now=now)
            pending = (
                select(AitoPaymentLink.id)
                .where(
                    AitoPaymentLink.status.in_(OPEN_STATUSES),
                    AitoPaymentLink.superseded_at.is_(None),
                    AitoPaymentLink.heimdall_id.is_not(None),
                )
                .order_by(AitoPaymentLink.checked_at.asc().nulls_first(), AitoPaymentLink.id)
                .limit(MAX_POLLS_PER_TICK)
            )
            if only_project_id is not None:
                pending = pending.where(AitoPaymentLink.project_id == only_project_id)
            if only_link_id is not None:
                pending = pending.where(AitoPaymentLink.id == only_link_id)
            pending_ids = list((await db.execute(pending)).scalars().all())
            for rid in pending_ids:
                if stood_down:
                    break
                if await serve():
                    break
                project_id: int | None = None
                row_kind = "quote"
                is_order = False
                try:
                    row = await db.get(AitoPaymentLink, rid)
                    if row is None or (not force and _in_backoff(row, now)):
                        continue
                    project_id = row.project_id
                    row_kind = row.document_kind or "quote"
                    is_order = row.salesorder_id is not None
                    if await poll_link(db, row, now=now):
                        stood_down = True
                        logger.warning("payment link poll: Heimdall unreachable, standing down for this pass")
                except HeimdallNotFound as exc:
                    # The poll is the only thing that notices a lost link
                    # in the steady state (no drift, so the reconcile half
                    # had nothing to send). Replace it in this same pass.
                    logger.warning("payment link row %s is gone at Heimdall: %s", rid, exc)
                    await db.rollback()
                    if project_id is None:
                        continue
                    if row_kind == "invoice" or is_order:
                        # Nothing to replace: the block offers "create a new
                        # link" once this one reads as failed.
                        lost = await db.get(AitoPaymentLink, rid)
                        if lost is not None:
                            lost.status = "failed"
                            _fail(lost, exc, now)
                            await db.commit()
                        continue
                    try:
                        await _replace_lost(db, project_id, exc, now=now, pct=pct, today=today)
                    except HeimdallRateLimited:
                        raise
                    except (HeimdallUpstreamError, HeimdallNotConfigured, SQLAlchemyError) as exc2:
                        logger.warning("payment link replacement failed for project %s: %s", project_id, exc2)
                        await db.rollback()
                        await _record_failure(db, project_id, exc2, now)
                        stood_down = isinstance(exc2, HeimdallUnreachable)
                except HeimdallRateLimited:
                    raise
                except SQLAlchemyError as exc:
                    logger.warning("payment link poll: row %s failed unexpectedly: %s", rid, exc)
                    await db.rollback()
                except Exception as exc:  # noqa: BLE001 -- one row's failure must not end the pass
                    # T-083: e.g. `accept_quote` failing inside `_became_paid`,
                    # which rolls the link back to `pending` with its OLD
                    # `checked_at` — first in line again on every tick.
                    # Stored on the row (re-fetched by id: the rollback
                    # expired it) so it backs off and surfaces a sync_error,
                    # and the rest of this pass's links are still polled.
                    logger.warning("payment link poll: row %s failed unexpectedly: %s", rid, exc)
                    await db.rollback()
                    await _store_unexpected_failure(db, exc, now, row_id=rid)
    except HeimdallRateLimited as exc:
        logger.warning("Heimdall rate limit: standing down for %s s", exc.retry_after)
        await db.rollback()
        _arm_throttle(exc.retry_after)
    return visited


def link_view(row: AitoPaymentLink | None) -> "AitoPaymentLinkView | None":
    """The API shape of a ledger row; None only for no row at all.

    A reservation (`heimdall_id` still NULL — the create either never
    reached Heimdall or its reply never got recorded) is NOT hidden: its
    `url` is naturally None (never set while `heimdall_id` is None), so the
    panel's own "is this payable" test (state pending/paid AND a url) already
    keeps it from ever rendering Open/Copy buttons or being mistaken for a
    live link. What DOES cross is `sync_error` — the one thing a reservation
    stuck retrying a permanent Heimdall refusal needs to surface, since that
    is otherwise invisible anywhere a human looks (see T-010)."""
    from backend.app.schemas.aito import AitoPaymentLinkView

    if row is None:
        return None
    return AitoPaymentLinkView(
        id=row.id,
        state=row.status if row.status in ("pending", "paid", "failed", "cancelled", "expired") else "pending",
        amount=row.amount,
        currency=row.currency or "XPF",
        url=row.url,
        expires_on=row.expires_on,
        paid_at=row.paid_at,
        sync_error=row.sync_error,
        minted=row.heimdall_id is not None,
    )


class InvoiceLinkExists(Exception):
    """A MINTED pending invoice link already exists for this project. An
    unminted reservation is not this: it is replayed (see
    `create_invoice_link`)."""


class QuoteLinkManaged(Exception):
    """Quote links belong to the reconciler: cancelling one here would only
    have it re-minted on the next tick."""


async def create_invoice_link(
    db: AsyncSession,
    project: AitoProject,
    *,
    document: PaymentDocument,
    amount: int,
    actor_name: str | None,
    now: datetime,
    today: date,
) -> AitoPaymentLink:
    """On-demand link for an INVOICE (reference `FA…`). Same reservation
    discipline as the quote links: reserve + commit, POST, adopt + commit. A
    Heimdall failure — including `HeimdallNotConfigured`, which is NOT a
    `HeimdallUpstreamError` subclass — is stored on the row (`_fail`) and
    re-raised for the route; the row stays a reservation the next call
    replays under its own key (identical body) rather than minting a second
    link.

    ANY unminted pending reservation is replayed that way — with or without a
    `sync_error` (amended 2026-09-23). Refusing the no-`sync_error` case as
    "a create is still in flight" left the invoice with no link and no button
    whenever the handler died before it could store the failure (client
    disconnect, restart): the reconciler's mint loop is quote-only and its
    poll needs a `heimdall_id`, so nothing else would ever touch that row.
    Unlike a terminal charge, replaying a link create moves no money — the
    worst case is Heimdall handing back the link it already minted under that
    key. A reservation the sweep has already written off (`failed`, see
    `_age_out_abandoned_invoice_reservations`) is history: a new row is
    reserved instead. The typed amount is ignored on a replay; the body must
    stay identical to the one the key was first used with.

    The reservation window (that guard read, the key, the insert and its
    commit) runs under `_reserve_lock`, shared with the reconciler's
    `_create`: two clicks, or a click landing inside a reconcile pass, no
    longer compute the same `:n` key. A collision the lock cannot cover
    (another process) is caught and answered as `InvoiceLinkExists` — the
    route's 409 `link_exists` — instead of an unhandled 500."""
    project_id = project.id

    async def _reserve() -> AitoPaymentLink:
        """The guard read + key + insert + commit window, under the lock."""
        existing = await current_link(db, project_id, kind="invoice")
        if existing is not None and existing.heimdall_id is None and existing.status == "pending":
            return existing  # replay the reservation under its own key
        if existing is not None and existing.status in OPEN_STATUSES:
            raise InvoiceLinkExists("A payment link is already open for this invoice")
        fresh = AitoPaymentLink(
            project_id=project_id,
            idempotency_key=await _next_key(db, project_id),
            reference=document.number,
            amount=int(amount),
            expires_on=(today + QUOTE_VALIDITY).isoformat(),
            created_at=now,
            document_kind="invoice",
            document_number=document.number,
        )
        db.add(fresh)
        await db.commit()
        return fresh

    async with _reserve_lock:
        try:
            row = await _reserve()
        except IntegrityError as exc:
            # The unique `idempotency_key` lost the race to something the lock
            # cannot cover: another PROCESS (or an out-of-band insert) claimed
            # `aito:{pid}:{n}` between our count and our commit. The winner's
            # row is this invoice's link, so answer the refusal the operator
            # already knows — never a 500 on the Create-link button.
            await db.rollback()
            winner = await current_link(db, project_id, kind="invoice")
            if winner is not None and winner.status in OPEN_STATUSES:
                raise InvoiceLinkExists("A payment link is already open for this invoice") from exc
            raise
    try:
        view = await heimdall_service.create_link(
            db,
            idempotency_key=row.idempotency_key,
            reference=row.reference,
            amount=row.amount,
            expires_in_days=expires_in_days(row.expires_on, row.created_at.date()),
        )
    except (HeimdallUpstreamError, HeimdallNotConfigured) as exc:
        _fail(row, exc, now)
        await db.commit()
        raise
    _adopt(row, view, now)
    await record(
        db,
        project_id,
        "payment_link.created",
        actor_class="user",
        actor_name=actor_name,
        subject_type="project",
        subject_id=project_id,
        detail={
            "reference": row.reference,
            "amount": row.amount,
            "expires_on": row.expires_on,
            "heimdall_id": row.heimdall_id,
            "document_kind": "invoice",
        },
    )
    await db.commit()
    return row


async def create_order_invoice_link(
    db: AsyncSession,
    salesorder_id: str,
    *,
    document: PaymentDocument,
    amount: int,
    actor_name: str | None,
    now: datetime,
) -> AitoPaymentLink:
    """`create_invoice_link` for an Order Board order (an invoice or a quote
    retainer, `resolve_order_document`): the same reservation lock, replay of
    an unminted reservation under its own key when it is for the same document
    and amount (one for another amount is written off and a fresh one reserved:
    the money guard checked this request, not the stranded one), refusal
    of a second open link, on a row with `project_id = 0` and `salesorder_id`
    set. One link slot per order, whatever the document. No Aito event."""
    scope: Scope = ("order", salesorder_id)
    today = now.date()

    async def _reserve() -> AitoPaymentLink:
        existing = await current_link(db, scope, kind=None)
        if existing is not None and existing.heimdall_id is None and existing.status == "pending":
            if existing.amount == int(amount) and existing.document_number == document.number:
                return existing  # replay the reservation under its own key
            existing.status = "failed"
            existing.sync_error = "reservation abandoned (replaced by a new link)"
            existing.checked_at = now
            await db.commit()
        elif existing is not None and existing.status in OPEN_STATUSES:
            raise InvoiceLinkExists("A payment link is already open for this order")
        fresh = AitoPaymentLink(
            **scope_columns(scope),
            idempotency_key=await _next_key(db, scope),
            reference=document.number,
            amount=int(amount),
            expires_on=(today + QUOTE_VALIDITY).isoformat(),
            created_at=now,
            document_kind=document.kind,
            document_number=document.number,
        )
        db.add(fresh)
        await db.commit()
        return fresh

    async with _reserve_lock:
        try:
            row = await _reserve()
        except IntegrityError as exc:
            await db.rollback()
            winner = await current_link(db, scope, kind=None)
            if winner is not None and winner.status in OPEN_STATUSES:
                raise InvoiceLinkExists("A payment link is already open for this order") from exc
            raise
    try:
        view = await heimdall_service.create_link(
            db,
            idempotency_key=row.idempotency_key,
            reference=row.reference,
            amount=row.amount,
            expires_in_days=expires_in_days(row.expires_on, row.created_at.date()),
        )
    except (HeimdallUpstreamError, HeimdallNotConfigured) as exc:
        _fail(row, exc, now)
        await db.commit()
        raise
    _adopt(row, view, now)
    if row.status == "paid":
        # A replay answered with a link the client already paid: the poll only
        # visits pending rows, so credit it here (commits with the event).
        await _became_paid(db, row, now=now)
    else:
        await db.commit()
    return row


async def cancel_order_link(
    db: AsyncSession,
    row: AitoPaymentLink,
    *,
    actor_class: str,
    actor_name: str | None,
    reason: str,
    now: datetime,
) -> bool:
    """`cancel_invoice_link` for an Order Board link (`salesorder_id` set): no
    Aito event, the order's `payment_link.cancelled` instead. Returns True when
    the link turned out PAID (money wins, `_became_paid` recorded the order's
    payment). The cancel is committed before the history line, whose failure is
    logged, never raised. Heimdall errors propagate, like `cancel_invoice_link`."""
    from backend.app.services import order_board_events

    salesorder_id = row.salesorder_id
    assert salesorder_id is not None
    detail = {"amount": row.amount, "document": row.document_number, "reason": reason, "heimdall_id": row.heimdall_id}
    if await _cancel(db, None, row, now=now, reason=reason, record_event=False):
        return True
    try:
        await order_board_events.record(
            db, salesorder_id, "payment_link.cancelled", actor_class=actor_class, actor_name=actor_name, detail=detail
        )
        await db.commit()
        await broadcast_pending(db)
    except Exception:
        logger.exception("order %s: recording payment_link.cancelled failed", salesorder_id)
        await db.rollback()
    return False


async def retarget_order_link(
    db: AsyncSession, row: AitoPaymentLink, *, amount: int, actor_name: str | None, now: datetime
) -> str:
    """Give an Order Board link the amount its edited order now asks. "updated" (the order's
    `payment_link.updated` is recorded); "closed" when the link turned out no longer pending (the truth is adopted,
    a payment credited); "stale" when Heimdall answered 2xx without applying the amount. Other Heimdall errors
    propagate. Callers branch on the answer, never on `row` afterwards (`_became_paid` may expire it)."""
    from backend.app.services import order_board_events

    salesorder_id, heimdall_id, previous = row.salesorder_id, row.heimdall_id, row.amount
    assert salesorder_id is not None and heimdall_id is not None  # an order's minted link
    try:
        view = await heimdall_service.patch_link(db, heimdall_id, amount=amount)
    except HeimdallConflict:
        was = row.status
        _adopt(row, await heimdall_service.get_payment(db, heimdall_id), now)
        if row.status == "paid" and was != "paid":
            await _became_paid(db, row, now=now)
            return "closed"
        closed = row.status != "pending"
        await db.commit()
        if closed:
            return "closed"
        raise  # still pending, and refused: the link keeps the old amount
    _adopt(row, view, now)
    converged = row.status == "pending" and row.amount == amount
    detail = {"amount": row.amount, "previous_amount": previous, "document": row.document_number}
    await db.commit()
    if not converged:
        return "stale"
    try:
        await order_board_events.record(
            db, salesorder_id, "payment_link.updated", actor_class="user", actor_name=actor_name, detail=detail
        )
        await db.commit()
        await broadcast_pending(db)
    except Exception:
        logger.exception("order %s: recording payment_link.updated failed", salesorder_id)
        await db.rollback()
    return "updated"


async def cancel_invoice_link(
    db: AsyncSession, project: AitoProject, row: AitoPaymentLink, *, actor_name: str | None, now: datetime
) -> bool:
    """The block's "Annuler le lien". Returns True when the link turned out
    PAID instead (money wins, `_became_paid` already ran). A
    `HeimdallNotConfigured` from `_cancel` propagates uncaught — nothing on
    the row to mark, and the route maps it to a 502 like any other Heimdall
    outage."""
    if (row.document_kind or "quote") != "invoice":
        raise QuoteLinkManaged("Quote links are managed automatically")
    paid = await _cancel(db, project, row, now=now, reason="operator", record_event=False)
    if paid:
        return True
    await record(
        db,
        project.id,
        "payment_link.cancelled",
        actor_class="user",
        actor_name=actor_name,
        subject_type="project",
        subject_id=project.id,
        detail={
            "reference": row.reference,
            "reason": "operator",
            "heimdall_id": row.heimdall_id,
            "document_kind": "invoice",
        },
    )
    await db.commit()
    return False
