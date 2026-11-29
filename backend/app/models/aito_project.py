from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text, event, func, inspect as sa_inspect
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base


class AitoProject(Base):
    """Aito production-board project (quote -> model -> print -> finish).

    Soft-delete only: ``status`` flips to 'deleted', rows are never removed,
    so the autoincrement ``id`` doubles as a stable visible project number.
    Client fields are a snapshot taken at attach time (Zoho outages never
    affect board rendering); legacy cards migrated from localStorage have
    NULL client fields.
    """

    __tablename__ = "aito_projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    description: Mapped[str] = mapped_column(Text)
    board_column: Mapped[str] = mapped_column(String(20), index=True)  # devis|waiting|scan|model|print|finish|done
    position: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)  # active|deleted
    client_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    client_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    client_phone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    client_email: Mapped[str | None] = mapped_column(String(200), nullable=True)
    client_is_company: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # An optional third contact channel, standing in for a phone or an email:
    # some clients are only reachable on Messenger or Instagram. Card-only, and
    # that is the difference from the two fields above — Zoho Books has no field
    # for it, so this is never pushed back to the contact and never prefills
    # when the same contact is picked again.
    # The pair is atomic: both set or both NULL. Enforced in schemas/aito.py
    # rather than by a DB constraint, so a legacy row cannot fail to load.
    client_social_network: Mapped[str | None] = mapped_column(String(20), nullable=True)
    client_social_handle: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # The Zoho contact PERSON the card is for — a company's employee, or for
    # an individual the client themselves (Books' primary person) or someone
    # they named (a spouse, a colleague). Card-only snapshot: the id names
    # Books' contactpersons record, the name is the display name at pick time
    # so a later rename in Books never rewrites a card. Both NULL on cards
    # made before this existed and on walk-in cards. The person's phone/email
    # still land in client_phone/client_email above — reachability never
    # looks here.
    client_contact_person_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    client_contact_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # The card owes Books its customer: set by transfer-client, cleared by the
    # sync once a PUT that carried customer_id succeeded. It is what decides
    # who owns the estimate's customer when card and Books disagree — set, the
    # card changed and the push sends it; unset, Books changed and the sweep
    # follows it (services/aito_quote_sync.py). Never exposed to the frontend.
    client_push_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # Public tracking link token (services/aito_tracking.py). Minted lazily
    # the first time a link is needed; Regenerate replaces it. NOT in
    # VERSIONED_FIELDS: rotating a link is not an edit the panel conflicts on.
    tracking_token: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    # Snapshot of the Zoho quote this project was imported from; NULL on cards
    # created by hand. quote_total is the quote's own total, not the project's.
    quote_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    quote_number: Mapped[str | None] = mapped_column(String(50), nullable=True)
    quote_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    quote_total: Mapped[float | None] = mapped_column(Float, nullable=True)
    quote_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # The quote's salesperson, snapshotted at import like the other quote
    # fields. NULL on hand-made cards and on projects imported before this
    # column existed — Zoho is never re-queried to backfill.
    quote_salesperson: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # The quote's Zoho status (draft/sent/viewed/accepted/declined/expired) as
    # it stood at import. A snapshot like the rest, which means it can go
    # stale: accepting a quote in Zoho does not update the card. That is the
    # trade for a board that renders with Zoho unreachable and costs no
    # request per card.
    quote_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # When the quote last transitioned INTO 'accepted' — the client's
    # go-ahead. Stamped only by services/aito_quote_status.adopt_quote_status
    # (the sites where an acceptance is news); restore-from-trash deliberately
    # bypasses the helper so an old acceptance is never restamped. Survives a
    # later decline (ignored while the status is not 'accepted'). NULL on
    # cards imported already-accepted and on pre-migration rows without a
    # quote.accepted event: the card's age then falls back to created_at.
    quote_accepted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # When the quote first left the shop — the moment the "quotes out with no
    # answer" follow-up counts from. Stamped ONCE (see adopt_quote_status and
    # create_project): re-sending never restarts the clock, and unaccepting
    # never clears it. Naive UTC like quote_accepted_at. NULL for a card that
    # was never sent.
    quote_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Username of the webapp user who created the card, snapshotted rather than
    # referenced so it survives that user being renamed or deleted. NULL when
    # auth is disabled, and for API-key requests, which carry no user identity.
    created_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Outbox state for the Zoho push. 'idle' (ours, nothing to do right now —
    # freshly created and not yet quoted, or synced and up to date) |
    # 'pending' (the worker owes this project a write) | 'error' (gave up, see
    # quote_sync_error) | 'locked' (the quote has been invoiced, or the org's
    # tax setting makes further writes unsafe; edits stay local) | 'unmanaged'
    # (a legacy/imported card this feature must never touch — see
    # routes/aito.py:_mark_pending_if_ours, the ONLY state that guard treats
    # as "not ours"). 'pending' with a NULL quote_id means "create the quote".
    quote_sync_state: Mapped[str] = mapped_column(String(20), default="idle", server_default="idle", index=True)
    # True once Books reports a REAL invoice on the estimate (invoice_ids /
    # status 'invoiced' — see aito_quote_sync._is_locked; a retainer invoice
    # is a deposit and does not count). Sticky: an invoice is accounting and
    # does not un-happen, bar the one-time retainer-unlock migration in
    # core/database.py. Separate from quote_sync_state == 'locked', which also covers
    # tax-exclusive quotes — the board's "this job is billed, archive it" glow
    # must not fire for those.
    quote_invoiced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # The newest Zoho invoice as last read by the hourly sweep
    # (services/aito_invoice_sweep.py): status, what is still owed, its due
    # date, and when we last looked. All NULL until the first successful read.
    # Background facts, never edited in the panel — not in VERSIONED_FIELDS.
    invoice_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    invoice_balance: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The newest invoice's total, cached alongside its balance by the same
    # writers (2026-10-13) so the public tracking page can show what was
    # already paid on it. NULL for invoices cached before this column.
    invoice_total: Mapped[float | None] = mapped_column(Float, nullable=True)
    invoice_due_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    invoice_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Zoho invoice / retainer numbers this card has been billed under, as a
    # JSON array of strings (services/aito_search.remember_document_numbers).
    # Sticky and capped at 20 — a customer quoting an old number should still
    # find the card. Background fact like invoice_status: never edited, not in
    # VERSIONED_FIELDS. Only the board search reads it.
    document_numbers: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The estimate's expiry_date as Books reports it, copied back like
    # quote_date (services/aito_quote_sync._apply_estimate). Books is the
    # source of truth: the payment link's expiry is derived from this, so an
    # expiry edited in Books moves the link. Not in VERSIONED_FIELDS.
    quote_expiry_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # Sum of the estimate's PAID retainer invoices as last read by the status
    # reconcile (aito_quote_sync.sync_project). A background fact like
    # invoice_balance — never edited in the panel, not versioned. Drives the
    # paid-retainer auto-accept and tells the link reconciler to stand down.
    retainer_paid_total: Mapped[float | None] = mapped_column(Float, nullable=True)
    # What the CUSTOMER still has on account across every deposit — the sum
    # of their payments' unused amounts, as last read by the status reconcile
    # (see services/aito_customer_credit.py for why this is not the figure
    # above). The panel's "deposit available". A retainer raised by hand in
    # Books references no quote and only ever shows up here; a deposit spent
    # on any invoice drops out of here on the next tick, and at once when
    # this app raised the invoice. Background fact like the one above —
    # never edited in the panel, not versioned.
    customer_credit_total: Mapped[float | None] = mapped_column(Float, nullable=True)
    # A local board signal with five states: NULL, 'urgent' ("this job is late
    # / promised / on fire"), 'sav' ("it came back and needs handling again"),
    # 'pause' ("set this aside for now"), or 'fiverr' ("on standby until the
    # Fiverr operator sends the part"). Mutually exclusive by construction —
    # that is why this is one nullable column and not four booleans. Urgent
    # and sav rise to the top of their column; pause and fiverr sink to the
    # bottom instead — see the board's rank comparator. Zoho has no
    # field for any of them and must never be told, which is why it is
    # written by its own route rather than by update_project — that one ends
    # with an unconditional
    # _mark_pending_if_ours, and queueing a quote push for a field the quote
    # does not have is pure noise (and churns the sync state on locked quotes,
    # where writes are already known to be unsafe).
    #
    # Never cleared automatically: not on a column move, not on trash, not on
    # restore. A flag someone set by hand is theirs to clear by hand, and
    # silently dropping it would make the board lie in the one direction that
    # costs money.
    flag: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The day promised to the client, as an ISO calendar date string
    # (`YYYY-MM-DD`, same representation as `quote_date`). NULL means no
    # promise. A local scheduling fact with no Zoho mirror: like `flag` it is
    # NOT in VERSIONED_FIELDS and is written by its own route, never through
    # `update_project`, so setting it queues no quote push.
    due_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # Rush level: 'normal' | 'priority' | 'urgent'. Unlike due_date it changes
    # the quote (a surcharge line), so its own route marks the quote pending.
    priority: Mapped[str] = mapped_column(String(10), nullable=False, default="normal", server_default="normal")
    # When the client was told the job is ready to collect (or that it has
    # shipped). NULL means nobody has told them yet, which is why this is a
    # timestamp and not a boolean: the card shows how long they have been
    # waiting on that call, and the timeline records the moment.
    #
    # It GATES Finish -> Done — see `move_project`, which 409s the archive of
    # an uncontacted project. The gate lives on the server because two
    # surfaces offer that transition (the board card's hold button and the
    # detail panel footer), plus every caller that reaches the endpoint
    # another way: a rule enforced only in a button is a convention.
    #
    # Unlike `flag`, this one IS cleared automatically, and only in
    # `_apply_rules`: work reappearing on a finished project (a task added, a
    # step re-opened) sends the card back to a production column, and what the
    # client was told is no longer true. Retracting it there means they must
    # be told again before the job can be closed a second time. Moving between
    # Finish and Done never clears it — nothing about the work changed.
    client_contacted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # When the card LAST arrived in Done, or NULL while it is anywhere else.
    # Stamped by the two writers of board_column (`_apply_rules` on a decline,
    # `move_project` on the Finish -> Done drag) and cleared by the same two
    # when the card leaves, so it always answers "when was this finished" for
    # the archive's sort and the card's "finished on" footer. `updated_at` used
    # to stand in for it and drifted on every sweep that touched the row. The
    # statistics keep their own FIRST-completion reading from the event log;
    # this is the latest, because a re-opened and re-closed job was finished
    # again. Backfilled once from the same `stage.changed` events.
    done_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    quote_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    quote_sync_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # The estimate's last_modified_time as Zoho reported it on our last write.
    # Written here, read by the Phase 2 poller to suppress our own echo.
    quote_synced_at: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # quote_status as it stood before the project was trashed, so restoring can
    # put it back. Zoho has no /status/draft, so a quote that was a draft
    # cannot be recovered and this stays the record of what it was.
    quote_status_before_trash: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # Why the reconciler is blocked, if it is. This is the status reconciler's
    # OWN record and no other subsystem's: only aito_quote_sync writes a value
    # here (recorded by the status reconciler, cleared everywhere else via its
    # _clear_block helper), and set_quote_status clears it. That ownership is
    # the whole point: before these existed, the reconciler recorded its state
    # inside quote_sync_error — a field owned by the line-item sync path — and
    # then read that same field back as evidence of what had happened, which
    # produced five defects across four review rounds.
    #   'conflict' — both sides made a decision and they disagree.
    #   'rejected' — Books refused the status push we attempted.
    quote_status_block: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Books' status at the moment the block was recorded. Our side is simply
    # quote_status, which is always current, because EVERY site that writes
    # quote_status clears both of these in the same breath: set_quote_status
    # (routes/aito.py) inline, and every writer inside aito_quote_sync via its
    # _clear_block helper. Keep that true of any new writer — a block left
    # behind by a status change describes an attempt that no longer exists,
    # and would suppress a push that ought to be retried.
    quote_status_remote: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # Whether Books has been directly OBSERVED (a successful status push, or a
    # read that matched) to agree with the CURRENT project.quote_status.
    # Internal bookkeeping only — never exposed on any Pydantic schema/route.
    #
    # This exists for the reconcile sweep's terminal-card exclusion (see
    # run_sync_once/_still_selected, T-010): that exclusion drops a card once
    # it looks settled (board_column 'done', or quote_status
    # 'declined'/'expired'), but "looks settled" was reachable purely from a
    # LOCAL write — routes/aito.py's set_quote_status writes the decision here
    # first and pushes to Books best-effort, so a decline made while Books is
    # unreachable matched the exclusion immediately, stranding Books at its
    # old status ('sent') forever with no further retry. The exclusion now
    # only fires when this flag is also True.
    #
    # Reset to False at set_quote_status's own local write (alongside its
    # existing quote_status_block/quote_status_remote reset) — a fresh local
    # decision is, by definition, not yet confirmed. Set True at every site
    # that DIRECTLY OBSERVES agreement with Books: set_quote_status when its
    # best-effort push succeeds; reconcile_quote_status's genuine-agreement
    # branch (zoho_status == local) and its ours_decided successful-push
    # branch (advance_estimate_status returned without raising); and the
    # copy-back guards in reconcile_quote_status's undecided-adopt branch and
    # in _apply_estimate, both only once the copy actually lands the same
    # value locally (adopt_quote_status can itself refuse an unrecognised
    # remote status, which is not agreement).
    #
    # Backfills to False (server_default "0") on every pre-existing row, so
    # every already-terminal card is swept once more until confirmed — a
    # one-shot cost, not a regression, since none of those rows have ever
    # been directly observed to agree.
    quote_status_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # The estimate's last_modified_time as it stood when the comment mirror
    # last pulled, and when that pull happened. Read by the mirror's fetch
    # policy (services/aito_quote_sync.py): pull comments only when the
    # watermark has moved, or when the last pull is more than 4 hours old.
    zoho_comments_watermark: Mapped[str | None] = mapped_column(String(30), nullable=True)
    zoho_comments_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Optional air freight to an outer island. `shipping_island IS NULL` IS the
    # definition of "no shipping" — one field decides it, so no half-existing
    # state is representable, and every read site tests that field and nothing
    # else.
    #
    # The island KEY is stored, not its display label, so respelling a label in
    # services/aito_shipping.py never orphans a project.
    shipping_island: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Snapshotted rather than re-derived from the island on read, for the same
    # reason the client fields are: a project must keep rendering — and keep
    # billing — the service it was quoted at, even if the lookup table later
    # moves that island into another group.
    shipping_service: Mapped[str | None] = mapped_column(String(20), nullable=True)
    shipping_first_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    shipping_last_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # House format, +CC-XXXXXXXX, same as client_phone.
    shipping_phone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Frozen at attach time exactly like a task's cost. The Zoho rate is a
    # default, not a live figure: the quote bills what the operator was shown.
    shipping_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The Air Tahiti air waybill (lettre de transport aérien) number, typed
    # once the parcel is handed over — days after the shipment was entered.
    # Free text the client quotes at the freight counter; there is no carrier
    # tracking site to link it to. Rides on the shipment: cleared with the
    # other six columns when the shipment is detached, never set without one.
    shipping_lta: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # The Books tax on every line of this card's quote; NULL = the services tax from settings
    # (zoho_service_tax_id). `tax_pct` is its rate when set, so prices rescale without a Books read.
    tax_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    tax_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    # Content-fields revision, backing the detail panel's optimistic-
    # concurrency guard (PATCH expected_version -> 409). Bumped by the
    # before_update listener below ONLY when a VERSIONED_FIELDS member
    # changed: background writers (quote sync, rule moves, flags, ticks)
    # rewrite this row constantly, and bumping on those would 409 an
    # operator's edit because a sync ticked in the background.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


# The fields the detail panel edits and the version guard protects. A field
# added to AitoProjectUpdate later must be added here too, or concurrent
# edits to it will silently last-write-win.
VERSIONED_FIELDS: frozenset[str] = frozenset(
    {
        "description",
        "client_id",
        "client_name",
        "client_phone",
        "client_email",
        "client_is_company",
        "client_social_network",
        "client_social_handle",
        "client_contact_person_id",
        "client_contact_name",
        "shipping_island",
        "shipping_service",
        "shipping_first_name",
        "shipping_last_name",
        "shipping_phone",
        "shipping_price",
        "shipping_lta",
        "tax_id",
    }
)


@event.listens_for(AitoProject, "before_update")
def _bump_version_on_content_change(_mapper, _connection, target: "AitoProject") -> None:
    state = sa_inspect(target)
    changed = {attr.key for attr in state.attrs if attr.history.has_changes()}
    if changed & VERSIONED_FIELDS:
        # SQL-side increment against the live row, not the value this session
        # loaded: a background writer and a guarded PATCH must not both claim V+1.
        target.version = AitoProject.version + 1
