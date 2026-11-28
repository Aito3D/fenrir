"""Order Board payments on Aito's Heimdall ledgers: `project_id = 0`, `salesorder_id` set, the same reservation,
replay, polling and settle machinery, and never an Aito project, event or acceptance. Heimdall and Zoho are stubbed."""

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.api.routes.settings import set_setting
from backend.app.models.aito_event import AitoEvent
from backend.app.models.aito_payment_link import AitoPaymentLink
from backend.app.models.aito_project import AitoProject
from backend.app.models.aito_terminal_payment import AitoTerminalPayment
from backend.app.models.order_board_event import OrderBoardEvent
from backend.app.services import (
    aito_payment_documents as docs,
    aito_payment_links as links,
    aito_terminal_payments as tpe,
)
from backend.app.services.aito_payment_documents import DocumentMismatch, PaymentDocument, resolve_order_document
from backend.app.services.heimdall import HeimdallUnreachable, LinkView, heimdall_service
from backend.app.services.zoho import zoho_service

NOW = datetime(2026, 11, 11, 1, 0, 0)
SO = "so-77"
INVOICE = PaymentDocument(kind="invoice", id="inv-9", number="FA-26-0900", customer_id="c1", balance=23000)


def _payment(**over):
    base = {
        "id": "h-1",
        "method": "terminal",
        "status": "processing",
        "native_state": "sending_to_tpe",
        "amount": 23000,
        "amount_confirmed": None,
        "currency": "XPF",
        "reference": None,
        "link": None,
        "booking": {"status": "pending", "zoho_payment_id": None, "error": None},
    }
    base.update(over)
    return base


def _view(**over) -> LinkView:
    base = {
        "id": "h-1",
        "status": "paid",
        "amount": 23000,
        "currency": "XPF",
        "reference": "FA-26-0900",
        "url": "https://pay.example/x",
        "expires_at": None,
        "native_state": "confirmed",
        "amount_confirmed": 23000,
        "booking_status": "booked",
    }
    base.update(over)
    return LinkView(**base)


@pytest.fixture(autouse=True)
async def _heimdall(db_session):
    await set_setting(db_session, "heimdall_base_url", "http://pos.local:8081")
    await set_setting(db_session, "heimdall_api_token", "hmd_live.84f32b71ac095ed2.s3cret")
    await db_session.commit()
    heimdall_service._transport = None
    tpe._reset_redrive_failures()
    yield
    heimdall_service._transport = None
    tpe._reset_redrive_failures()


@pytest.fixture
def refreshed(monkeypatch):
    """`refresh_order` stubbed (it re-reads Books); records the orders it was asked for."""
    calls: list[str] = []

    async def fake_refresh(db, salesorder_id):
        calls.append(salesorder_id)

    monkeypatch.setattr("backend.app.services.order_board_sync.refresh_order", fake_refresh)
    return calls


@pytest.fixture
def no_aito(monkeypatch):
    """An order row must never reach Aito's acceptance or figures refresh."""

    async def boom(*args, **kwargs):
        raise AssertionError("an order row reached Aito")

    monkeypatch.setattr("backend.app.services.aito_quote_status.accept_quote", boom)
    monkeypatch.setattr("backend.app.services.aito_manual_payments.refresh_after_payment", boom)


async def _order_events(db, kind="payment.received") -> list[OrderBoardEvent]:
    q = select(OrderBoardEvent).where(OrderBoardEvent.kind == kind).order_by(OrderBoardEvent.id)
    return list((await db.execute(q)).scalars())


async def _aito_events(db) -> list[AitoEvent]:
    return list((await db.execute(select(AitoEvent))).scalars())


def _order_charge(**over) -> AitoTerminalPayment:
    base = {
        "project_id": 0,
        "salesorder_id": SO,
        "document_kind": "invoice",
        "document_id": "inv-9",
        "document_number": "FA-26-0900",
        "idempotency_key": f"order-tpe:{SO}:1",
        "heimdall_id": "h-1",
        "amount": 23000,
        "status": "processing",
        "created_at": NOW,
    }
    base.update(over)
    return AitoTerminalPayment(**base)


# --- terminal: lock, in-flight, replay ----------------------------------------


@pytest.mark.asyncio
async def test_order_terminal_double_click_one_charge(test_engine, db_session):
    seen: list[str] = []

    def handler(request):
        seen.append(request.headers["idempotency-key"])
        return httpx.Response(202, json=_payment())

    heimdall_service._transport = httpx.MockTransport(handler)
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s1, maker() as s2:
        results = await asyncio.gather(
            tpe.start_order_terminal_payment(s1, SO, document=INVOICE, amount=23000, actor_name="paul", now=NOW),
            tpe.start_order_terminal_payment(s2, SO, document=INVOICE, amount=23000, actor_name="paul", now=NOW),
            return_exceptions=True,
        )
    rows = [r for r in results if isinstance(r, AitoTerminalPayment)]
    assert len(rows) == 1 and len([r for r in results if isinstance(r, tpe.TerminalInProgress)]) == 1
    assert seen == [f"order-tpe:{SO}:1"]
    assert rows[0].project_id == 0 and rows[0].salesorder_id == SO
    assert await _aito_events(db_session) == []  # no `payment.terminal.started` on a project


@pytest.mark.asyncio
async def test_order_replay_same_amount_reuses_key(db_session, monkeypatch):
    keys: list[str] = []
    answers = [HeimdallUnreachable("read timeout"), _view(status="processing", amount_confirmed=None)]

    async def fake_create(db, *, idempotency_key, amount, document):
        keys.append(idempotency_key)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(heimdall_service, "create_terminal_payment", fake_create)
    with pytest.raises(HeimdallUnreachable):
        await tpe.start_order_terminal_payment(db_session, SO, document=INVOICE, amount=23000, actor_name=None, now=NOW)
    row = await tpe.start_order_terminal_payment(
        db_session, SO, document=INVOICE, amount=23000, actor_name=None, now=NOW
    )
    assert keys == [f"order-tpe:{SO}:1", f"order-tpe:{SO}:1"]
    assert row.heimdall_id == "h-1" and row.status == "processing"
    assert len((await db_session.execute(select(AitoTerminalPayment))).scalars().all()) == 1


@pytest.mark.asyncio
async def test_order_start_is_independent_of_aito_projects(db_session):
    """An open Aito charge never blocks an order (and the reverse): the scopes are separate."""
    db_session.add(_order_charge(salesorder_id="other", idempotency_key="order-tpe:other:1", heimdall_id="h-x"))
    db_session.add(_order_charge(project_id=5, salesorder_id=None, idempotency_key="aito-tpe:5:1", heimdall_id="h-y"))
    await db_session.commit()
    heimdall_service._transport = httpx.MockTransport(lambda r: httpx.Response(202, json=_payment()))
    row = await tpe.start_order_terminal_payment(db_session, SO, document=INVOICE, amount=1, actor_name=None, now=NOW)
    assert row.idempotency_key == f"order-tpe:{SO}:1"


# --- terminal: sweep, settle-once, redrive, age-out ---------------------------


@pytest.mark.asyncio
async def test_sweep_settles_order_row_without_project(db_session, monkeypatch, refreshed, no_aito):
    db_session.add(_order_charge())
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view()

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    await tpe.poll_open_terminal_payments(db_session, now=NOW)
    row = (await db_session.execute(select(AitoTerminalPayment))).scalar_one()
    assert row.status == "paid" and row.settled_at == NOW and row.effects_pending_at is None
    assert refreshed == [SO]
    assert await _aito_events(db_session) == []


@pytest.mark.asyncio
async def test_order_settle_records_payment_event(db_session, monkeypatch, refreshed, no_aito):
    db_session.add(_order_charge())
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view(amount_confirmed=22000, booking_status="pending")

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    for _ in range(3):  # repeated polls (the paid row is re-polled while its booking is pending)
        await tpe.poll_open_terminal_payments(db_session, now=NOW)
    events = await _order_events(db_session)
    assert len(events) == 1
    assert events[0].salesorder_id == SO and events[0].detail == {"amount": 22000, "method": "terminal"}


@pytest.mark.asyncio
async def test_order_settle_effects_failure_is_redriven_once(db_session, monkeypatch, refreshed, no_aito):
    db_session.add(_order_charge())
    await db_session.commit()
    real_record = docs.record_order_payment
    fails = [True]

    async def flaky_record(db, salesorder_id, **kw):
        if fails.pop(0) if fails else False:
            raise RuntimeError("event write failed")
        await real_record(db, salesorder_id, **kw)

    monkeypatch.setattr(tpe, "record_order_payment", flaky_record)

    async def fake_get(db, payment_id):
        return _view(booking_status="booked")

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    await tpe.poll_open_terminal_payments(db_session, now=NOW)
    row = (await db_session.execute(select(AitoTerminalPayment))).scalar_one()
    await db_session.refresh(row)
    assert row.status == "paid" and row.effects_pending_at == NOW and await _order_events(db_session) == []

    later = NOW + timedelta(seconds=tpe.EFFECTS_REDRIVE_GRACE_SECONDS + 1)
    await tpe.poll_open_terminal_payments(db_session, now=later)
    await tpe.poll_open_terminal_payments(db_session, now=later + timedelta(minutes=10))
    await db_session.refresh(row)
    assert row.effects_pending_at is None
    assert len(await _order_events(db_session)) == 1 and refreshed == [SO]


@pytest.mark.asyncio
async def test_failed_order_refresh_never_undoes_the_settle(db_session, monkeypatch, no_aito):
    """No stored order: the real `refresh_order` raises; the settle and its event stay."""
    db_session.add(_order_charge())
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view()

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    await tpe.poll_open_terminal_payments(db_session, now=NOW)
    row = (await db_session.execute(select(AitoTerminalPayment))).scalar_one()
    assert row.status == "paid" and row.settled_at == NOW and row.effects_pending_at is None
    assert len(await _order_events(db_session)) == 1


@pytest.mark.asyncio
async def test_order_reservation_aged_out_and_lost_row_closed_without_aito_events(db_session, monkeypatch):
    old = NOW - timedelta(seconds=tpe.ABANDONED_RESERVATION_SECONDS + 1)
    db_session.add(_order_charge(heimdall_id=None, status="pending", created_at=old))
    db_session.add(_order_charge(salesorder_id="so-lost", idempotency_key="order-tpe:so-lost:1", heimdall_id="h-2"))
    await db_session.commit()

    from backend.app.services.heimdall import HeimdallNotFound

    async def lost(db, payment_id):
        raise HeimdallNotFound("gone")

    monkeypatch.setattr(heimdall_service, "get_payment", lost)
    await tpe.poll_open_terminal_payments(db_session, now=NOW)
    rows = (await db_session.execute(select(AitoTerminalPayment).order_by(AitoTerminalPayment.id))).scalars().all()
    assert [(r.status, r.sync_error) for r in rows] == [("failed", "reservation abandoned"), ("failed", "gone")]
    assert await _aito_events(db_session) == [] and await _order_events(db_session) == []


# --- scope separation -----------------------------------------------------------


@pytest.mark.asyncio
async def test_aito_lookup_ignores_order_rows(db_session):
    p = AitoProject(description="d", board_column="devis", position=0, status="active")
    db_session.add(p)
    await db_session.commit()
    # Defensive: even an order row carrying a real project id never reads as that project's.
    db_session.add(_order_charge(project_id=p.id, status="pending", heimdall_id=None))
    db_session.add(
        AitoPaymentLink(
            project_id=p.id,
            salesorder_id=SO,
            idempotency_key=f"order:{SO}:1",
            reference="FA-26-0900",
            document_kind="invoice",
            amount=1,
            expires_on="2026-12-11",
        )
    )
    await db_session.commit()
    assert await tpe.current_terminal_payment(db_session, p.id) is None
    assert await tpe.current_terminal_payments(db_session, [p.id]) == {}
    assert await tpe._blocking_row(db_session, p.id) is None
    assert await tpe._next_key(db_session, p.id) == f"aito-tpe:{p.id}:1"
    assert await links.current_link(db_session, p.id, kind="invoice") is None
    assert await links.current_links(db_session, [p.id], kind="invoice") == {}
    assert await links._next_key(db_session, p.id) == f"aito:{p.id}:1"
    # ...while the order scope sees them.
    assert (await tpe.current_terminal_payment(db_session, ("order", SO))).salesorder_id == SO
    assert (await links.current_link(db_session, ("order", SO), kind=None)).salesorder_id == SO
    assert await links._next_key(db_session, ("order", SO)) == f"order:{SO}:2"


# --- payment links ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stranded_order_link_for_another_amount_is_not_replayed(db_session, monkeypatch):
    """The money guard checked the new request: the link minted must carry its amount, not the stranded one's."""
    sent: list[tuple[str, int]] = []
    answers: list = [HeimdallUnreachable("down"), _view(status="pending")]

    async def fake_create(db, *, idempotency_key, reference, amount, expires_in_days):
        sent.append((idempotency_key, amount))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(heimdall_service, "create_link", fake_create)
    with pytest.raises(HeimdallUnreachable):
        await links.create_order_invoice_link(db_session, SO, document=INVOICE, amount=50000, actor_name=None, now=NOW)
    row = await links.create_order_invoice_link(
        db_session, SO, document=INVOICE, amount=20000, actor_name=None, now=NOW
    )
    assert sent == [(f"order:{SO}:1", 50000), (f"order:{SO}:2", 20000)]
    assert row.idempotency_key == f"order:{SO}:2" and row.status == "pending"


@pytest.mark.asyncio
async def test_order_invoice_link_reserves_replays_and_refuses_a_second(db_session, monkeypatch):
    keys: list[str] = []
    answers: list = [HeimdallUnreachable("down"), _view(status="pending")]

    async def fake_create(db, *, idempotency_key, reference, amount, expires_in_days):
        keys.append(idempotency_key)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(heimdall_service, "create_link", fake_create)
    with pytest.raises(HeimdallUnreachable):
        await links.create_order_invoice_link(
            db_session, SO, document=INVOICE, amount=23000, actor_name="paul", now=NOW
        )
    row = await links.create_order_invoice_link(
        db_session, SO, document=INVOICE, amount=23000, actor_name="paul", now=NOW
    )
    assert keys == [f"order:{SO}:1", f"order:{SO}:1"]
    assert row.project_id == 0 and row.salesorder_id == SO and row.amount == 23000 and row.status == "pending"
    with pytest.raises(links.InvoiceLinkExists):
        await links.create_order_invoice_link(db_session, SO, document=INVOICE, amount=1, actor_name=None, now=NOW)
    assert await _aito_events(db_session) == []


@pytest.mark.asyncio
async def test_order_link_paid_by_poll_records_once(db_session, monkeypatch, refreshed, no_aito):
    db_session.add(
        AitoPaymentLink(
            project_id=0,
            salesorder_id=SO,
            idempotency_key=f"order:{SO}:1",
            heimdall_id="h-1",
            reference="FA-26-0900",
            document_kind="invoice",
            amount=23000,
            expires_on="2026-12-11",
            status="pending",
        )
    )
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view()

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    for minute in range(3):
        await links.reconcile_payment_links(db_session, now=NOW + timedelta(minutes=minute))
    row = (await db_session.execute(select(AitoPaymentLink))).scalar_one()
    assert row.status == "paid" and row.paid_at == NOW
    events = await _order_events(db_session)
    assert len(events) == 1 and events[0].detail == {"amount": 23000, "method": "link"}
    assert refreshed == [SO] and await _aito_events(db_session) == []


@pytest.mark.asyncio
async def test_order_link_reservation_aged_out_and_lost_link_closed(db_session, monkeypatch):
    old = NOW - timedelta(seconds=links.ABANDONED_RESERVATION_SECONDS + 1)
    common = {"project_id": 0, "reference": "R-1", "amount": 1, "expires_on": "2026-12-11", "status": "pending"}
    db_session.add(
        AitoPaymentLink(
            **common, salesorder_id=SO, idempotency_key="order:a:1", document_kind="retainer", created_at=old
        )
    )
    db_session.add(
        AitoPaymentLink(
            **common, salesorder_id="so-b", idempotency_key="order:b:1", document_kind="retainer", heimdall_id="h-9"
        )
    )
    await db_session.commit()

    from backend.app.services.heimdall import HeimdallNotFound

    async def lost(db, payment_id):
        raise HeimdallNotFound("gone")

    monkeypatch.setattr(heimdall_service, "get_payment", lost)
    await links.reconcile_payment_links(db_session, now=NOW)
    rows = (await db_session.execute(select(AitoPaymentLink).order_by(AitoPaymentLink.id))).scalars().all()
    assert [r.status for r in rows] == ["failed", "failed"]
    assert await _aito_events(db_session) == []


# --- resolve_order_document -------------------------------------------------------

ORDER = {
    "salesorder_id": SO,
    "customer_id": "c1",
    "invoices": [
        {"invoice_id": "inv-9", "invoice_number": "FA-26-0900", "status": "sent", "balance": 23000},
        {"invoice_id": "inv-void", "invoice_number": "FA-26-0901", "status": "void", "balance": 500},
        {"invoice_id": "inv-paid", "invoice_number": "FA-26-0902", "status": "paid", "balance": 0},
    ],
    "_retainers": [{"id": "ret-1", "number": "RET-0001", "balance": 4000, "status": "sent", "unused": 0}],
}


@pytest.mark.asyncio
async def test_resolve_order_document_refuses_foreign_invoice(db_session, monkeypatch):
    async def raw(db, invoice_id):
        return {"invoice_number": "FA-26-0900", "customer_id": "c1", "balance": 23000}

    async def retainer_raw(db, retainer_id):
        return {"retainerinvoice_number": "RET-0001", "customer_id": "c1", "balance": 4000, "status": "sent"}

    monkeypatch.setattr(zoho_service, "get_invoice_raw", raw)
    monkeypatch.setattr(zoho_service, "get_retainer_raw", retainer_raw)
    for kind, doc_id in (
        ("invoice", "inv-other"),  # not this order's
        ("invoice", "inv-void"),  # void
        ("invoice", "inv-paid"),  # nothing left to pay
        ("retainer", "ret-other"),  # not the order's quote's
        ("quote", "est-1"),  # unknown kind for an order
        ("invoice", ""),
    ):
        with pytest.raises(DocumentMismatch):
            await resolve_order_document(db_session, ORDER, kind, doc_id)
    inv = await resolve_order_document(db_session, ORDER, "invoice", "inv-9")
    assert inv == PaymentDocument(kind="invoice", id="inv-9", number="FA-26-0900", customer_id="c1", balance=23000)
    ret = await resolve_order_document(db_session, ORDER, "retainer", "ret-1")
    assert ret == PaymentDocument(kind="retainer", id="ret-1", number="RET-0001", customer_id="c1", balance=4000)


@pytest.mark.asyncio
async def test_resolve_order_document_refuses_an_invoice_paid_since_the_read(db_session, monkeypatch):
    async def raw(db, invoice_id):
        return {"invoice_number": "FA-26-0900", "customer_id": "c1", "balance": 0}

    monkeypatch.setattr(zoho_service, "get_invoice_raw", raw)
    with pytest.raises(DocumentMismatch):
        await resolve_order_document(db_session, ORDER, "invoice", "inv-9")


@pytest.mark.asyncio
async def test_migration_adds_salesorder_id_to_both_ledgers(test_engine):
    from sqlalchemy import text

    from backend.app.core.database import run_migrations

    tables = ("aito_payment_links", "aito_terminal_payments")
    async with test_engine.begin() as conn:
        for table in tables:
            await conn.execute(text(f"DROP TABLE {table}"))
    for _ in range(2):  # a second boot swallows the duplicate column
        async with test_engine.begin() as conn:
            await run_migrations(conn)  # re-creates the pre-feature tables, then adds the column and index
    async with test_engine.begin() as conn:
        for table in tables:
            assert "salesorder_id" in {r[1] for r in (await conn.execute(text(f"PRAGMA table_info({table})"))).all()}
            indexes = {r[1] for r in (await conn.execute(text(f"PRAGMA index_list({table})"))).all()}
            assert f"ix_{table}_salesorder_id" in indexes


# --- review rulings -------------------------------------------------------------


def _board_event(occurred_at, amount=23000) -> OrderBoardEvent:
    """What a board pass records when it sees Books' paid figure rise: no `method`."""
    return OrderBoardEvent(
        salesorder_id=SO,
        occurred_at=occurred_at,
        kind="payment.received",
        actor_class="system",
        detail={"amount": amount, "paid": amount, "total": 23000},
    )


@pytest.mark.asyncio
async def test_board_first_then_terminal_settle_annotates_one_event(db_session, monkeypatch, refreshed, no_aito):
    db_session.add(_board_event(NOW - timedelta(minutes=5), amount=999))  # before the charge: another payment
    db_session.add(_order_charge())
    db_session.add(_board_event(NOW + timedelta(seconds=30), amount=22000))
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view(amount_confirmed=23000)

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    await tpe.poll_open_terminal_payments(db_session, now=NOW + timedelta(minutes=1))
    events = await _order_events(db_session)
    # hybrid rule: 22000 < the settled 23000, so it is another payment and the terminal one is recorded anew
    assert sorted((e.detail["amount"], e.detail.get("method")) for e in events) == [
        (999, None),
        (22000, None),
        (23000, "terminal"),
    ]


@pytest.mark.asyncio
async def test_board_first_then_link_settle_annotates_one_event(db_session, monkeypatch, refreshed, no_aito):
    db_session.add(
        AitoPaymentLink(
            project_id=0,
            salesorder_id=SO,
            idempotency_key=f"order:{SO}:1",
            heimdall_id="h-1",
            reference="FA-26-0900",
            document_kind="invoice",
            amount=23000,
            expires_on="2026-12-11",
            status="pending",
            created_at=NOW,
        )
    )
    db_session.add(_board_event(NOW + timedelta(seconds=30)))
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view()

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    await links.reconcile_payment_links(db_session, now=NOW + timedelta(minutes=1))
    events = await _order_events(db_session)
    assert len(events) == 1 and events[0].detail["method"] == "link" and events[0].detail["amount"] == 23000


@pytest.mark.asyncio
async def test_paid_replay_with_failing_refresh_leaves_a_readable_row(db_session, monkeypatch, no_aito):
    async def fake_create(db, **kw):
        return _view()

    async def broken_refresh(db, salesorder_id):
        await db.execute(select(AitoPaymentLink.id))  # a transaction is open, so the rollback expires `row`
        raise RuntimeError("Books down")

    monkeypatch.setattr(heimdall_service, "create_link", fake_create)
    monkeypatch.setattr("backend.app.services.order_board_sync.refresh_order", broken_refresh)
    row = await links.create_order_invoice_link(
        db_session, SO, document=INVOICE, amount=23000, actor_name=None, now=NOW
    )
    assert row.status == "paid" and row.paid_at == NOW and row.salesorder_id == SO
    assert len(await _order_events(db_session)) == 1


@pytest.mark.asyncio
async def test_resolve_order_document_refuses_live_void_invoice_and_spent_retainer(db_session, monkeypatch):
    async def raw(db, invoice_id):
        return {"invoice_number": "FA-26-0900", "customer_id": "c1", "balance": 23000, "status": "void"}

    monkeypatch.setattr(zoho_service, "get_invoice_raw", raw)
    with pytest.raises(DocumentMismatch):
        await resolve_order_document(db_session, ORDER, "invoice", "inv-9")
    spent = {**ORDER, "_retainers": [{"id": "ret-1", "number": "RET-0001", "balance": 0, "status": "paid"}]}
    with pytest.raises(DocumentMismatch):
        await resolve_order_document(db_session, spent, "retainer", "ret-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [{"balance": 0, "status": "paid"}, {"balance": 4000, "status": "void"}])
async def test_resolve_order_document_refuses_a_retainer_paid_or_voided_since_the_sync(db_session, monkeypatch, live):
    async def retainer_raw(db, retainer_id):
        return {"retainerinvoice_number": "RET-0001", "customer_id": "c1", **live}

    monkeypatch.setattr(zoho_service, "get_retainer_raw", retainer_raw)
    with pytest.raises(DocumentMismatch):
        await resolve_order_document(db_session, ORDER, "retainer", "ret-1")  # stored balance 4000


@pytest.mark.asyncio
async def test_resolve_order_document_caps_a_retainer_at_its_live_balance(db_session, monkeypatch):
    async def retainer_raw(db, retainer_id):
        return {
            "retainerinvoice_number": "RET-0001",
            "customer_id": "c1",
            "balance": 1500.4,
            "status": "partially_paid",
        }

    monkeypatch.setattr(zoho_service, "get_retainer_raw", retainer_raw)
    ret = await resolve_order_document(db_session, ORDER, "retainer", "ret-1")
    assert ret.balance == 1500


@pytest.mark.asyncio
async def test_aito_id_routes_404_on_order_rows(async_client, db_session):
    from backend.app.api.routes import aito as aito_routes

    aito_routes._ai_rate_limit_calls.clear()
    r = await async_client.post(
        "/api/v1/aito/",
        json={"description": "d", "client_id": "c1", "client_name": "ACME", "client_phone": "+689 87 00 00 01"},
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    charge = _order_charge(project_id=pid)
    link = AitoPaymentLink(
        project_id=pid,
        salesorder_id=SO,
        idempotency_key=f"order:{SO}:1",
        heimdall_id="h-2",
        reference="FA-26-0900",
        document_kind="invoice",
        amount=1,
        expires_on="2026-12-11",
        status="pending",
    )
    db_session.add_all([charge, link])
    await db_session.commit()
    assert (await async_client.get(f"/api/v1/aito/{pid}/terminal-payment/{charge.id}")).status_code == 404
    assert (await async_client.post(f"/api/v1/aito/{pid}/payment-link/{link.id}/cancel")).status_code == 404


def test_scope_helpers_refuse_a_malformed_tuple():
    with pytest.raises(AssertionError):
        docs.scope_columns(("project", "1"))
    with pytest.raises(AssertionError):
        docs.scope_where(AitoTerminalPayment, ("order", 7))


# --- a terminal charge cancels the order's open link -----------------------------------------------------------


def _order_link(**over) -> AitoPaymentLink:
    base = {
        "project_id": 0,
        "salesorder_id": SO,
        "idempotency_key": f"order:{SO}:1",
        "heimdall_id": "h-link",
        "reference": "FA-26-0900",
        "document_kind": "invoice",
        "document_number": "FA-26-0900",
        "amount": 23000,
        "expires_on": "2026-12-11",
        "status": "pending",
        "created_at": NOW,
    }
    base.update(over)
    return AitoPaymentLink(**base)


@pytest.mark.asyncio
async def test_a_paid_terminal_charge_cancels_the_open_link(db_session, monkeypatch, refreshed, no_aito):
    db_session.add_all([_order_charge(), _order_link()])
    await db_session.commit()
    cancelled: list[str] = []

    async def fake_get(db, payment_id):
        return _view()

    async def fake_cancel(db, payment_id):
        cancelled.append(payment_id)
        return _view(id="h-link", status="cancelled", native_state="cancelled")

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    monkeypatch.setattr(heimdall_service, "cancel_link", fake_cancel)
    await tpe.poll_open_terminal_payments(db_session, now=NOW)
    link = (await db_session.execute(select(AitoPaymentLink))).scalar_one()
    assert cancelled == ["h-link"] and link.status == "cancelled"
    [event] = await _order_events(db_session, "payment_link.cancelled")
    assert event.actor_class == "system" and event.detail["reason"] == "paid_at_terminal"
    assert [e.detail for e in await _order_events(db_session)] == [{"amount": 23000, "method": "terminal"}]
    assert await _aito_events(db_session) == []


@pytest.mark.asyncio
async def test_a_failed_link_cancel_never_undoes_the_settle(db_session, monkeypatch, refreshed, no_aito):
    db_session.add_all([_order_charge(), _order_link()])
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view()

    async def fake_cancel(db, payment_id):
        raise HeimdallUnreachable("down")

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    monkeypatch.setattr(heimdall_service, "cancel_link", fake_cancel)
    await tpe.poll_open_terminal_payments(db_session, now=NOW)
    charge = (await db_session.execute(select(AitoTerminalPayment))).scalar_one()
    link = (await db_session.execute(select(AitoPaymentLink))).scalar_one()
    assert (charge.status, charge.effects_pending_at, link.status) == ("paid", None, "pending")
    assert len(await _order_events(db_session)) == 1 and refreshed == [SO]


@pytest.mark.asyncio
async def test_a_failed_terminal_charge_leaves_the_link_open(db_session, monkeypatch, refreshed, no_aito):
    db_session.add_all([_order_charge(), _order_link()])
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view(status="failed", native_state="declined", amount_confirmed=None)

    async def fake_cancel(db, payment_id):
        raise AssertionError("a failed charge cancelled the link")

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    monkeypatch.setattr(heimdall_service, "cancel_link", fake_cancel)
    await tpe.poll_open_terminal_payments(db_session, now=NOW)
    assert (await db_session.execute(select(AitoPaymentLink))).scalar_one().status == "pending"


def _t129_link(**over) -> AitoPaymentLink:
    base = {
        "project_id": 0,
        "salesorder_id": SO,
        "idempotency_key": f"order:{SO}:1",
        "heimdall_id": "h-1",
        "reference": "FA-26-0900",
        "document_kind": "invoice",
        "amount": 23000,
        "expires_on": "2026-12-11",
        "status": "pending",
        "created_at": NOW - timedelta(hours=1),
    }
    base.update(over)
    return AitoPaymentLink(**base)


@pytest.mark.asyncio
async def test_order_link_paid_record_failure_rolls_back_and_the_next_poll_credits_once(
    db_session, monkeypatch, refreshed, no_aito
):
    db_session.add(_t129_link())
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view()

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    real_record = links.record_order_payment

    async def broken(*args, **kwargs):
        raise RuntimeError("event write failed")

    monkeypatch.setattr(links, "record_order_payment", broken)
    row = (await db_session.execute(select(AitoPaymentLink))).scalar_one()
    with pytest.raises(RuntimeError, match="event write failed"):
        await links.poll_link(db_session, row, now=NOW)
    row = (await db_session.execute(select(AitoPaymentLink))).scalar_one()
    assert row.status == "pending" and row.paid_at is None
    assert await _order_events(db_session) == [] and refreshed == []

    monkeypatch.setattr(links, "record_order_payment", real_record)
    await links.reconcile_payment_links(db_session, now=NOW)
    row = (await db_session.execute(select(AitoPaymentLink))).scalar_one()
    assert row.status == "paid" and row.paid_at == NOW
    assert len(await _order_events(db_session)) == 1 and refreshed == [SO]


async def _race_lost_on_first_read(db_session, monkeypatch, winner_status):
    """A concurrent create already holds the key `_next_key` will pick, while this session's first read saw no open
    link: the INSERT collides, then the re-read finds the winner."""
    db_session.add(_t129_link(idempotency_key=f"order:{SO}:2", status=winner_status))
    await db_session.commit()
    real_current = links.current_link
    seen = []

    async def blind_once(db, scope, *, kind="quote"):
        seen.append(scope)
        return None if len(seen) == 1 else await real_current(db, scope, kind=kind)

    async def no_heimdall(*args, **kwargs):
        raise AssertionError("a losing create must not reach Heimdall")

    monkeypatch.setattr(links, "current_link", blind_once)
    monkeypatch.setattr(heimdall_service, "create_link", no_heimdall)


@pytest.mark.asyncio
async def test_concurrent_order_link_create_losing_to_a_pending_winner_is_link_exists(db_session, monkeypatch):
    await _race_lost_on_first_read(db_session, monkeypatch, "pending")
    with pytest.raises(links.InvoiceLinkExists):
        await links.create_order_invoice_link(db_session, SO, document=INVOICE, amount=23000, actor_name=None, now=NOW)


@pytest.mark.asyncio
async def test_concurrent_order_link_create_collision_without_a_pending_winner_reraises(db_session, monkeypatch):
    await _race_lost_on_first_read(db_session, monkeypatch, "paid")
    with pytest.raises(IntegrityError):
        await links.create_order_invoice_link(db_session, SO, document=INVOICE, amount=23000, actor_name=None, now=NOW)


@pytest.mark.asyncio
async def test_other_payment_during_link_is_not_labelled_link(db_session, monkeypatch, refreshed, no_aito):
    """A different payment reached the order while the link was open: both stay, each with its own amount."""
    db_session.add(
        AitoPaymentLink(
            project_id=0,
            salesorder_id=SO,
            idempotency_key=f"order:{SO}:2",
            heimdall_id="h-1",
            reference="FA-26-0900",
            document_kind="invoice",
            amount=23000,
            expires_on="2026-12-11",
            status="pending",
            created_at=NOW,
        )
    )
    db_session.add(_board_event(NOW + timedelta(seconds=30), amount=5000))
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view()

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    await links.reconcile_payment_links(db_session, now=NOW + timedelta(minutes=1))
    events = await _order_events(db_session)
    assert sorted((e.detail["amount"], e.detail.get("method")) for e in events) == [(5000, None), (23000, "link")]


@pytest.mark.asyncio
async def test_other_payment_during_terminal_is_not_labelled_terminal(db_session, monkeypatch, refreshed, no_aito):
    db_session.add(_order_charge())
    db_session.add(_board_event(NOW + timedelta(seconds=30), amount=5000))
    await db_session.commit()

    async def fake_get(db, payment_id):
        return _view(amount_confirmed=23000)

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    await tpe.poll_open_terminal_payments(db_session, now=NOW + timedelta(minutes=1))
    events = await _order_events(db_session)
    assert sorted((e.detail["amount"], e.detail.get("method")) for e in events) == [(5000, None), (23000, "terminal")]


async def _settle_terminal(db_session, monkeypatch):
    async def fake_get(db, payment_id):
        return _view(amount_confirmed=23000)

    monkeypatch.setattr(heimdall_service, "get_payment", fake_get)
    await tpe.poll_open_terminal_payments(db_session, now=NOW + timedelta(minutes=1))
    return await _order_events(db_session)


@pytest.mark.asyncio
async def test_summed_board_event_is_annotated_keeping_the_board_amount(db_session, monkeypatch, refreshed, no_aito):
    db_session.add(_order_charge())
    db_session.add(_board_event(NOW + timedelta(seconds=30), amount=28000))  # this payment plus another, one pass
    await db_session.commit()
    events = await _settle_terminal(db_session, monkeypatch)
    assert [(e.detail["amount"], e.detail.get("method")) for e in events] == [(28000, "terminal")]


@pytest.mark.asyncio
async def test_exact_match_older_than_a_newer_event_is_the_one_annotated(db_session, monkeypatch, refreshed, no_aito):
    db_session.add(_order_charge())
    db_session.add(_board_event(NOW + timedelta(seconds=30), amount=23000))
    db_session.add(_board_event(NOW + timedelta(seconds=40), amount=5000))
    await db_session.commit()
    events = await _settle_terminal(db_session, monkeypatch)
    assert sorted((e.detail["amount"], e.detail.get("method")) for e in events) == [(5000, None), (23000, "terminal")]
