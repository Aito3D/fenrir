"""One bounded sync pass: list Books, reconcile the stored rows, fetch pending details, reload stock."""

import logging
import time
from datetime import date, datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.aito_payment_link import AitoPaymentLink
from backend.app.models.order_board_doc import OrderBoardDoc
from backend.app.services import order_board_events
from backend.app.services.aito_poll_watermark import format_books_time
from backend.app.services.inbox import broadcast_pending
from backend.app.services.order_board import order_row
from backend.app.services.order_board_payment import quote_number_missing
from backend.app.services.order_board_quotes import is_converted, quote_state
from backend.app.services.order_board_sync import _common
from backend.app.services.order_board_sync._board import find_board_row
from backend.app.services.order_board_sync._catalog import refresh_catalog_if_stale
from backend.app.services.order_board_sync._common import (
    CALL_CEILING,
    ITEM_BATCH,
    MAX_DETAILS_PER_PASS,
    OrderBoardSettings,
    ZohoBusy,
    _find_state,
    _is_candidate,
    _is_finished,
    _now,
    _pass_lock,
    _state,
    _written_at,
    announce_board_change,
    load_settings,
    open_rate_limit_window,
    refused_recently,
    zoho_busy,
)
from backend.app.services.order_board_sync._events import _observe, _record_fetch_events
from backend.app.services.order_board_sync._finished import (
    _archived,
    _drop_archived_detail,
    _ensure_finished_detail,
    _is_stale,
    _store_quote_number,
)
from backend.app.services.order_board_sync._quotes import reconcile_quotes, store_quote
from backend.app.services.order_board_sync._recompute import recompute
from backend.app.services.order_board_sync._retainers import _kept_quote_number, _retainers
from backend.app.services.zoho import (
    ZohoAmbiguous,
    ZohoNotConfiguredError,
    ZohoNotFound,
    ZohoRateLimited,
    ZohoRequestRejected,
    ZohoUnreachable,
    ZohoUpstreamError,
    zoho_service,
)

logger = logging.getLogger(__name__)

# List-row fields whose change means the stored detail is out of date.
_SO_FIELDS = (
    "last_modified_time",
    "status",
    "quantity",
    "quantity_packed",
    "quantity_shipped",
    "quantity_invoiced",
    "paid_status",
    "invoiced_status",
)
_PO_FIELDS = ("last_modified_time", "status", "billed_status", "received_status", "quantity_yet_to_receive")


async def _reconcile_listings(db: AsyncSession, settings: OrderBoardSettings) -> dict[tuple[str, str], OrderBoardDoc]:
    """List Zoho and reconcile the stored rows with it. Returns the stored rows by (kind, id)."""
    began = time.monotonic()
    listings = (
        ("salesorder", "salesorder_id", _SO_FIELDS, await zoho_service.list_salesorders(db)),
        ("purchaseorder", "purchaseorder_id", _PO_FIELDS, await zoho_service.list_purchaseorders(db)),
    )
    stored = {
        (d.kind, d.zoho_id): d
        for d in (
            await db.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind.in_(("salesorder", "purchaseorder"))))
        )
        .scalars()
        .all()
    }
    # A sales order first listed after a successful pass is news: marked here, it rings when its detail lands, however
    # many passes that takes. No previous success (first load, reset): no marker, no bell.
    state = await _find_state(db)
    mark_new = bool(((state.detail if state else None) or {}).get("last_success_at"))
    marked = set(
        (await db.execute(select(OrderBoardDoc.zoho_id).where(OrderBoardDoc.kind == "alert_new"))).scalars().all()
    )
    # An order with a customer tracking link keeps its stored copy: the public page is built from it.
    tracked = set((await db.execute(select(OrderBoardDoc.zoho_id).where(OrderBoardDoc.kind == "track"))).scalars())
    listed: set[tuple[str, str]] = set()
    for kind, id_field, fields, headers in listings:
        for header in headers:
            key = (kind, str(header.get(id_field) or ""))
            listed.add(key)
            candidate = _is_candidate(kind, header, settings)
            doc = stored.get(key)
            if doc is None:
                doc = stored[key] = OrderBoardDoc(kind=kind, zoho_id=key[1], header=header, pending=candidate)
                db.add(doc)
                if kind == "salesorder" and mark_new and key[1] not in marked:
                    db.add(OrderBoardDoc(kind="alert_new", zoho_id=key[1], header={}))
                continue
            if not candidate:
                if _written_at.get(key[1], -1.0) >= began:
                    continue  # written here since the listing began (a confirmed order): this row predates it
                doc.header = header
                kept = kind == "salesorder" and key[1] in tracked and header.get("status") not in ("draft", "void")
                if not kept and (not (kind == "salesorder" and _is_finished(header)) or _drop_archived_detail(doc)):
                    doc.detail = None
                doc.pending = False
            elif doc.detail is None or any(doc.header.get(f) != header.get(f) for f in fields):
                doc.pending = True
            doc.header = header
    # Deleted in Zoho; an order written here since the listing began (a quote's new order) is not in it yet.
    # An empty sales-order listing is a Books hiccup, not a shop without orders: nothing is deleted on it.
    orders_listed = any(kind == "salesorder" for kind, _ in listed)
    gone = {
        key
        for key in set(stored) - listed
        if key[0] != "salesorder" or (orders_listed and _written_at.get(key[1], -1.0) < began)
    }
    for key in gone:
        await db.delete(stored.pop(key))
    gone_orders = [zoho_id for kind, zoho_id in gone if kind == "salesorder"]
    if gone_orders:  # never fetched, never news; its print and SMS stamps go with it
        await db.execute(
            delete(OrderBoardDoc).where(
                OrderBoardDoc.kind.in_(("alert_new", "prep", "contact")), OrderBoardDoc.zoho_id.in_(gone_orders)
            )
        )
    await db.commit()
    return stored


async def _mark_payment_changes(
    db: AsyncSession, stored: dict[tuple[str, str], OrderBoardDoc], settings: OrderBoardSettings, started: datetime
) -> None:
    # A payment on the customer does not touch the sales order's list row, but
    # it changes the credit stored in the detail: find those customers.
    state = await _state(db)
    since = (state.detail or {}).get("payments_since")
    paid = await zoho_service.list_customer_payments_modified_since(db, since) if since else None
    state = await _state(db)  # read again: a user's action may have stored a newer board during the Books call
    everyone = paid is None or paid.truncated
    customers = set() if paid is None or everyone else {p.get("customer_id") for p in paid}
    for doc in stored.values():
        if doc.kind != "salesorder" or not (everyone or doc.header.get("customer_id") in customers):
            continue
        if _is_candidate("salesorder", doc.header, settings):
            doc.pending = True
        elif doc.detail is not None and _is_finished(doc.header):
            doc.detail = {**doc.detail, "_stale": True}
    state.detail = {**(state.detail or {}), "payments_since": format_books_time(started)}
    await db.commit()


async def _fetch_pending_details(db: AsyncSession, stored: dict[tuple[str, str], OrderBoardDoc]) -> None:
    # Oldest sales orders first: they are served first, so they matter most. Then purchase orders, then quotes
    # newest first (the ones still in play).
    pending = sorted(
        (d for d in stored.values() if d.pending and not refused_recently(d.zoho_id)),
        key=lambda d: (d.kind != "salesorder", d.header.get("date") or "", d.zoho_id),
    ) + sorted(
        (
            await db.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind == "estimate", OrderBoardDoc.pending))
        ).scalars(),
        key=lambda d: (d.header.get("date") or "", d.zoho_id),
        reverse=True,
    )
    fetched_count = 0
    payments: dict[str, list[dict]] = {}  # each customer's payments, read once this pass
    for doc in pending[:MAX_DETAILS_PER_PASS]:
        if _common.pass_calls() >= CALL_CEILING:
            logger.info("Order board: Zoho call ceiling reached, the remaining details wait for the next pass")
            break
        fetched_count += 1
        began = time.monotonic()
        try:
            fetched = await getattr(zoho_service, f"get_{doc.kind}")(db, doc.zoho_id)
        except (ZohoRequestRejected, ZohoNotFound) as e:
            if doc.kind != "estimate":
                # One document Books refuses must not stop the board for every other order: it stays pending and
                # is asked again after REFUSED_RETRY_SECONDS (a deleted one leaves with the next listing).
                logger.warning("Order board: %s %s not read (%s), skipped", doc.kind, doc.zoho_id, type(e).__name__)
                _common._refused_at[doc.zoho_id] = time.monotonic()
                continue
            await db.delete(doc)  # gone or refused in Books: the next listing says whether it comes back
            await db.commit()
            continue
        _common._refused_at.pop(doc.zoho_id, None)
        await db.refresh(doc)  # the copy loaded at the pass start may predate a write: diff against what is stored now
        written_here = doc.kind in ("salesorder", "estimate")
        if _written_at.get(doc.zoho_id, -1.0) >= began and written_here:
            continue  # a write here is newer than this copy: keep it, and the pending mark
        if doc.kind == "estimate":
            if str(fetched.get("estimate_id") or "") != doc.zoho_id:  # never store a body under another id
                logger.warning("Order board: Books answered estimate %s with another body, dropped", doc.zoho_id)
                await db.delete(doc)  # as a 404: the next full listing re-adds a real one
                await db.commit()
                continue
            await store_quote(db, fetched)  # a quote takes none of the order's payment or alert work
        else:
            previous = doc.detail
            retainers = await _retainers(db, fetched, previous, payments) if doc.kind == "salesorder" else {}
            if _written_at.get(doc.zoho_id, -1.0) >= began and written_here:
                await db.refresh(doc)  # a write landed during the retainer calls: its copy is newer, and pending
                continue
            doc.detail = {**fetched, **_kept_quote_number(fetched, previous), "_fetched_at": _now(), **retainers}
            doc.pending = False
            if doc.kind == "salesorder":
                await _observe(db, doc.zoho_id, _record_fetch_events, doc.zoho_id, previous, fetched)
        await db.commit()  # a later failure must not lose what was fetched
        await broadcast_pending(db)
        if _written_at.get(doc.zoho_id, -1.0) >= began and written_here:
            doc.pending = True  # a write began while this copy was being stored: it may predate the write
            await db.commit()

    # Finished orders are served from the copy too. The slots this pass has left fill in the ones with no
    # copy or an out-of-date one, newest first (the ones operators open), so opening one never calls Books.
    finished = sorted(
        (
            d
            for d in stored.values()
            if d.kind == "salesorder"
            and _is_finished(d.header)
            and not _archived(d.header)
            and (d.detail is None or _is_stale(d))
        ),
        key=lambda d: (d.header.get("date") or "", d.zoho_id),
        reverse=True,
    )
    for doc in finished[: max(0, MAX_DETAILS_PER_PASS - fetched_count)]:
        if zoho_busy(CALL_CEILING):
            break
        try:
            await _ensure_finished_detail(db, doc)
        except ZohoBusy:
            break
        except (ZohoRequestRejected, ZohoNotFound) as e:
            logger.warning("Order board: finished order %s not read (%s), skipped", doc.zoho_id, type(e).__name__)

    # The quote's number is not on the order: read it once, kept with the order from then on.
    for doc in stored.values():
        if doc.kind != "salesorder" or not doc.detail or not quote_number_missing(doc.detail):
            continue
        if _common.pass_calls() >= CALL_CEILING:
            break
        await _store_quote_number(db, doc)


async def _reload_stock(
    db: AsyncSession, stored: dict[tuple[str, str], OrderBoardDoc], settings: OrderBoardSettings, *, quotes: bool
) -> None:
    # Stock has no change feed in Books, so it is re-read on every pass: for open orders and for live quotes.
    today = date.today()
    quotes_live = (
        d
        for d in (await db.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind == "estimate"))).scalars()
        if quote_state(d.header, today) in ("draft", "sent", "accepted")
        and not (d.header.get("status") == "accepted" and is_converted(d.detail or {}))  # quote_row hides these
    )
    orders_open = (d for d in stored.values() if d.kind == "salesorder" and _is_candidate(d.kind, d.header, settings))
    item_ids = sorted(
        {
            line["item_id"]
            for d in (*orders_open, *quotes_live)
            if d.detail
            for line in d.detail.get("line_items") or []
            if line.get("item_id")
        }
    )
    items: list[dict] = []
    for start in range(0, len(item_ids), ITEM_BATCH):
        items += await zoho_service.list_items_by_ids(db, item_ids[start : start + ITEM_BATCH])
    # Update in place: rewriting every row each pass churns the database for stock that rarely moves.
    old = {
        d.zoho_id: d for d in (await db.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind == "item"))).scalars()
    }
    for item in items:
        item_id = str(item.get("item_id") or "")
        doc = old.pop(item_id, None)
        if doc is None:
            db.add(OrderBoardDoc(kind="item", zoho_id=item_id, header=item))
        elif doc.header != item:
            doc.header = item
    for doc in old.values():
        await db.delete(doc)

    state = await _state(db)
    state.detail = {**(state.detail or {}), "stock_loaded_at": _now()}
    await db.flush()
    changed = await recompute(db)
    state.detail = {**(state.detail or {}), "last_success_at": _now(), "last_error": None, "last_error_at": None}
    await db.commit()
    await broadcast_pending(db)
    if changed or quotes:
        await announce_board_change(finished=bool(changed), quotes=quotes)
    await _cancel_overtaken_links(db, stored, today)


async def _cancel_overtaken_links(db: AsyncSession, stored: dict[tuple[str, str], OrderBoardDoc], today: date) -> None:
    """An open payment link asking more than its order still owes (paid another way, edited or voided in Books)
    would take the money twice: cancelled here, best effort. An order whose state is unknown keeps its link."""
    from backend.app.services.aito_terminal_payments import _cancel_open_order_link

    links = (
        await db.execute(
            select(AitoPaymentLink.salesorder_id, AitoPaymentLink.amount).where(
                AitoPaymentLink.salesorder_id.is_not(None),
                AitoPaymentLink.status == "pending",
                AitoPaymentLink.heimdall_id.is_not(None),
            )
        )
    ).all()
    for salesorder_id, amount in links:
        doc = stored.get(("salesorder", salesorder_id or ""))
        if not salesorder_id or doc is None or doc.pending:
            continue  # not listed (another kind of doubt), or its copy is being re-read: decide next pass
        row = await find_board_row(db, salesorder_id)
        if row is None and doc.header.get("status") != "void":
            if not doc.detail or doc.detail.get("_stale"):
                continue
            row = order_row(doc.detail, {}, today)
        payment = (row or {}).get("payment")
        if row is not None and (not payment or payment["left"] >= amount):
            continue
        await _cancel_open_order_link(db, salesorder_id, reason="paid_elsewhere")


async def _quote_marks(db: AsyncSession) -> set[tuple]:
    """What tells a stored quote changed: inserted or deleted, marked pending, its detail landed, a new list row."""
    rows = await db.execute(
        select(OrderBoardDoc.zoho_id, OrderBoardDoc.pending, OrderBoardDoc.header).where(
            OrderBoardDoc.kind == "estimate"
        )
    )
    return {(zoho_id, pending, header.get("last_modified_time")) for zoho_id, pending, header in rows}


async def _sync(db: AsyncSession) -> None:
    started = datetime.now(timezone.utc)
    settings = await load_settings(db)
    calls_before = zoho_service.calls_in_last_minute()
    stored = await _reconcile_listings(db, settings)
    listed = zoho_service.calls_in_last_minute() - calls_before
    _common._listing_calls = max(0, min(_common.LISTING_ALLOWANCE, listed))
    await _mark_payment_changes(db, stored, settings, started)
    before = await _quote_marks(db)
    try:
        await reconcile_quotes(db, settings)
    except ZohoRateLimited:
        raise
    except ZohoUpstreamError as e:  # the orders do not wait on the /estimates endpoint
        await db.rollback()  # expires what the pass loaded: take the order docs again
        stored = {
            (d.kind, d.zoho_id): d
            for d in (
                await db.execute(select(OrderBoardDoc).where(OrderBoardDoc.kind.in_(("salesorder", "purchaseorder"))))
            ).scalars()
        }
        logger.warning("Order board: the quote listing failed (%s), the pass goes on with the orders", type(e).__name__)
    await _fetch_pending_details(db, stored)
    await _reload_stock(db, stored, settings, quotes=await _quote_marks(db) != before)
    await refresh_catalog_if_stale(db)


async def _record_void_failed(db: AsyncSession, salesorder_id: str, number: str) -> None:
    await order_board_events.record(
        db, salesorder_id, "order.void_failed", actor_class="system", detail={"order": number}
    )


async def _void_pending_drafts(db: AsyncSession) -> None:
    """Void the half-made orders a rate-limited confirm left behind. A 429 propagates (the entry stays, the window
    reopens); a transient failure keeps the entry for a later pass until the attempt cap; any other failure is named
    in an order event and the draft is dropped."""
    for salesorder_id, number in list(_common._pending_voids.items()):
        try:
            await zoho_service.void_salesorder(db, salesorder_id)
        except ZohoRateLimited:
            raise
        except Exception as e:
            if isinstance(e, ZohoUnreachable | ZohoAmbiguous | ZohoNotConfiguredError):
                attempts = _common._void_attempts.get(salesorder_id, 0) + 1
                if attempts < _common._VOID_ATTEMPT_CAP:
                    _common._void_attempts[salesorder_id] = attempts
                    logger.warning(
                        "Order board: voiding %s failed (%s), retrying on a later pass", number, type(e).__name__
                    )
                    continue
            logger.error(
                "Order board: voiding %s failed (%s), a draft order is left in Books", number, type(e).__name__
            )
            await _observe(db, "void_failed", _record_void_failed, salesorder_id, number)
            await db.commit()
            await broadcast_pending(db)
        _common._void_attempts.pop(salesorder_id, None)
        del _common._pending_voids[salesorder_id]


async def run_pass(db: AsyncSession) -> bool:
    """One bounded sync pass. False when nothing ran: another pass is already
    running, or Books asked us to back off and that window is still open.

    Any failure ends the pass, is recorded for the page to show, and leaves
    the stored board as it was.
    """
    # During a 429 back-off even a Refresh click sends nothing: the Kanban
    # shares this budget and freezes while Books is throttling.
    if _pass_lock.locked() or time.monotonic() < _common._rate_limited_until:
        return False
    async with _pass_lock:
        try:
            await _void_pending_drafts(db)
            await _sync(db)
            _common._listing_calls = 0
        except (ZohoUpstreamError, ZohoNotConfiguredError) as e:
            _common._listing_calls = 0
            await db.rollback()
            if isinstance(e, ZohoRateLimited):
                open_rate_limit_window(e)
            logger.warning("Order board sync pass failed: %s", e)
            state = await _state(db)
            state.detail = {**(state.detail or {}), "last_error": str(e)[:300], "last_error_at": _now()}
            await db.commit()
        except Exception as e:
            _common._listing_calls = 0
            # Not str(e): a SQLAlchemy error carries SQL text and bound parameters (customer data).
            logger.exception("Order board sync pass failed")
            try:
                await db.rollback()
                state = await _state(db)
                state.detail = {
                    **(state.detail or {}),
                    "last_error": f"{type(e).__name__}: the sync pass failed, see the server log"[:300],
                    "last_error_at": _now(),
                }
                await db.commit()
            except Exception:
                # Recording failed too (e.g. DB locked again): keep the original for the loop's backstop.
                logger.exception("Order board sync pass: could not record the failure")
                raise e from None
    return True
