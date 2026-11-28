import httpx
import pytest

from backend.app.services import aito_manual_payments as svc
from backend.app.services.aito_payment_documents import DocumentMismatch, PaymentDocument
from backend.app.services.zoho import ZohoUnreachable, ZohoUpstreamError, zoho_service

INVOICE = PaymentDocument(kind="invoice", id="inv-1", number="FA-26-0001", customer_id="c1", balance=23000)
QUOTE = PaymentDocument(kind="quote", id="est-1", number="DEV26-0001", customer_id="c1", balance=None)


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    from backend.app.api.routes import aito as aito_routes

    aito_routes._ai_rate_limit_calls.clear()
    svc._recent.clear()

    async def resolve(db, project, kind, document_id):
        if (kind, document_id) == ("invoice", "inv-1"):
            return INVOICE
        if (kind, document_id) == ("quote", "est-1"):
            return QUOTE
        raise DocumentMismatch("nope")

    monkeypatch.setattr("backend.app.api.routes.aito_payments.resolve_document", resolve)
    yield
    svc._recent.clear()
    aito_routes._ai_rate_limit_calls.clear()


async def _create(client, **overrides):
    payload = {
        "description": "Support GoPro",
        "client_id": "c1",
        "client_name": "ACME",
        "client_phone": "+689 87 00 00 01",
    }
    payload.update(overrides)
    r = await client.post("/api/v1/aito/", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.asyncio
async def test_records_and_returns_the_fresh_project(async_client, monkeypatch):
    calls = {}

    async def fake_record(db, project, **kw):
        calls.update(kw)
        return svc.ManualPaymentResult(zoho_payment_id="pay-1", retainer_number=None, mode_name="check")

    monkeypatch.setattr("backend.app.api.routes.aito_payments.record_manual_payment", fake_record)
    p = await _create(async_client)
    r = await async_client.post(
        f"/api/v1/aito/{p['id']}/manual-payment",
        json={
            "document_kind": "invoice",
            "document_id": "inv-1",
            "mode": "cheque",
            "amount": 23000,
            "reference": "0004521",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["id"] == p["id"] and calls["mode"] == "cheque" and calls["reference"] == "0004521"


@pytest.mark.asyncio
async def test_cheque_needs_a_reference(async_client):
    p = await _create(async_client)
    r = await async_client.post(
        f"/api/v1/aito/{p['id']}/manual-payment",
        json={"document_kind": "invoice", "document_id": "inv-1", "mode": "cheque", "amount": 1, "reference": "  "},
    )
    assert r.status_code == 422 and r.json()["detail"]["code"] == "reference_required"


@pytest.mark.asyncio
async def test_service_errors_map(async_client, monkeypatch):
    p = await _create(async_client)
    url = f"/api/v1/aito/{p['id']}/manual-payment"
    body = {"document_kind": "quote", "document_id": "est-1", "mode": "cash", "amount": 100, "reference": None}
    cases = [
        (svc.DuplicateManualPayment("dup"), 409, "duplicate"),
        (svc.AmountAboveBalance(23000), 422, "amount_above_balance"),
        (svc.ManualPaymentPartial("RET26-0001", ZohoUpstreamError("x")), 502, "manual_partial"),
        # Minor 11: Books has the money, Bambuddy's own record does not.
        (svc.ManualPaymentUnrecorded("pay-77", RuntimeError("database is locked")), 502, "manual_unrecorded"),
        (ZohoUpstreamError("zoho down"), 502, "upstream"),
    ]
    for exc, status, code in cases:

        async def boom(db, project, _exc=exc, **kw):
            raise _exc

        monkeypatch.setattr("backend.app.api.routes.aito_payments.record_manual_payment", boom)
        r = await async_client.post(url, json=body)
        assert r.status_code == status, (exc, r.text)
        assert r.json()["detail"]["code"] == code
        if code == "manual_partial":
            assert "RET26-0001" in r.json()["detail"]["message"]
        if code == "manual_unrecorded":
            message = r.json()["detail"]["message"]
            assert "pay-77" in message and "database is locked" in message


@pytest.mark.asyncio
async def test_outcome_unknown_maps_to_a_check_books_502(async_client, monkeypatch):
    p = await _create(async_client)
    url = f"/api/v1/aito/{p['id']}/manual-payment"
    body = {"document_kind": "quote", "document_id": "est-1", "mode": "cash", "amount": 100, "reference": None}
    cause = ZohoUnreachable("Zoho Books unreachable: ReadTimeout")
    for retainer in (None, "RET26-0001"):

        async def boom(db, project, _retainer=retainer, **kw):
            raise svc.ManualPaymentOutcomeUnknown(_retainer, cause)

        monkeypatch.setattr("backend.app.api.routes.aito_payments.record_manual_payment", boom)
        r = await async_client.post(url, json=body)
        assert r.status_code == 502, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "manual_outcome_unknown"
        assert "may already be in Books" in detail["message"] and "check before retrying" in detail["message"]
        assert "ReadTimeout" in detail["message"]
        assert "Record the payment" not in detail["message"]
        assert ("RET26-0001" in detail["message"]) == (retainer is not None)


@pytest.mark.asyncio
async def test_invoice_payment_timeout_end_to_end_then_retry_is_409(async_client, monkeypatch):
    """T-051 through the real service: Books times out on the payment, the
    operator sees the check-Books 502, and the identical retry inside the
    duplicate window is refused with 409 -- Books sees one payment only."""
    posts = []

    async def request(db, method, path, *, params=None, json=None):
        if (method, path) == ("POST", "/customerpayments"):
            posts.append(json)
            raise ZohoUnreachable("Zoho Books unreachable: ReadTimeout")
        return {}

    monkeypatch.setattr(zoho_service, "_request", request)
    p = await _create(async_client)
    url = f"/api/v1/aito/{p['id']}/manual-payment"
    body = {"document_kind": "invoice", "document_id": "inv-1", "mode": "cash", "amount": 100, "reference": "r"}
    r = await async_client.post(url, json=body)
    assert r.status_code == 502, r.text
    assert r.json()["detail"]["code"] == "manual_outcome_unknown"
    r = await async_client.post(url, json=body)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "duplicate"
    assert len(posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(lambda: httpx.Response(502, content=b"<html>502 Bad Gateway</html>"), id="502-html"),
        pytest.param(lambda: httpx.Response(503, json={"code": 1, "message": "busy"}), id="503-json"),
    ],
)
async def test_invoice_payment_books_5xx_end_to_end_then_retry_is_409(async_client, monkeypatch, answer):
    """T-078 through the real service and Books error mapping: a gateway
    error on the payment call answers `manual_outcome_unknown`, and the
    identical retry is refused with 409 -- Books sees one payment only."""
    posts = []

    async def send(db, method, path, *, params=None, json=None):
        if (method, path) == ("POST", "/customerpayments"):
            posts.append(json)
            return answer()
        return httpx.Response(200, json={})

    monkeypatch.setattr(zoho_service, "_send", send)
    p = await _create(async_client)
    url = f"/api/v1/aito/{p['id']}/manual-payment"
    body = {"document_kind": "invoice", "document_id": "inv-1", "mode": "cash", "amount": 100, "reference": "r"}
    r = await async_client.post(url, json=body)
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "manual_outcome_unknown"
    assert "check before retrying" in detail["message"]
    r = await async_client.post(url, json=body)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "duplicate"
    assert len(posts) == 1


@pytest.mark.asyncio
async def test_retainer_outcome_unknown_names_the_retainer_invoice(async_client, monkeypatch):
    """T-079: the third message variant -- the retainer creation itself went
    unanswered, so the operator is told a retainer may already exist."""
    p = await _create(async_client)
    url = f"/api/v1/aito/{p['id']}/manual-payment"
    body = {"document_kind": "quote", "document_id": "est-1", "mode": "cash", "amount": 100, "reference": None}
    cause = ZohoUnreachable("Zoho Books unreachable: ReadTimeout")

    async def boom(db, project, **kw):
        raise svc.ManualPaymentOutcomeUnknown(None, cause, stage="retainer")

    monkeypatch.setattr("backend.app.api.routes.aito_payments.record_manual_payment", boom)
    r = await async_client.post(url, json=body)
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "manual_outcome_unknown"
    assert detail["message"] == (
        "Zoho Books did not answer the retainer invoice creation (Zoho Books unreachable: ReadTimeout). "
        "A retainer invoice may already be in Books — check before retrying."
    )


@pytest.mark.asyncio
async def test_retainer_creation_timeout_end_to_end_then_retry_is_409(async_client, monkeypatch):
    """T-079 through the real service: Books times out creating the retainer
    invoice, the operator sees the check-Books 502, and the identical retry
    inside the window is refused with 409 -- Books sees one retainer POST."""
    posts = []

    async def request(db, method, path, *, params=None, json=None):
        if method == "POST":
            posts.append(path)
        if (method, path) == ("POST", "/retainerinvoices"):
            raise ZohoUnreachable("Zoho Books unreachable: ReadTimeout")
        return {}

    monkeypatch.setattr(zoho_service, "_request", request)
    p = await _create(async_client)
    url = f"/api/v1/aito/{p['id']}/manual-payment"
    body = {"document_kind": "quote", "document_id": "est-1", "mode": "cash", "amount": 100, "reference": None}
    r = await async_client.post(url, json=body)
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "manual_outcome_unknown"
    assert "retainer invoice may already be in Books" in detail["message"]
    r = await async_client.post(url, json=body)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "duplicate"
    assert posts == ["/retainerinvoices"]


@pytest.mark.asyncio
@pytest.mark.parametrize("link_status", ["pending", "processing"])
async def test_a_counter_payment_on_an_invoice_is_refused_while_its_link_is_live(
    async_client, db_session, monkeypatch, link_status
):
    """The client holds the link's URL: paying at the counter too would take the same money twice."""
    from backend.app.models.aito_payment_link import AitoPaymentLink

    async def never(db, project, **kw):
        raise AssertionError("must not record")

    monkeypatch.setattr("backend.app.api.routes.aito_payments.record_manual_payment", never)
    p = await _create(async_client)
    db_session.add(
        AitoPaymentLink(
            project_id=p["id"],
            idempotency_key="k-live",
            heimdall_id="h-live",
            reference="FA-26-0001",
            document_kind="invoice",
            amount=23000,
            expires_on="2026-12-31",
            status=link_status,
        )
    )
    await db_session.commit()

    body = {"document_kind": "invoice", "document_id": "inv-1", "mode": "cash", "amount": 23000}
    r = await async_client.post(f"/api/v1/aito/{p['id']}/manual-payment", json=body)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "link_exists"
    # The quote's deposit is not the invoice link's business.
    monkeypatch.setattr("backend.app.api.routes.aito_payments.record_manual_payment", _recorded)
    r = await async_client.post(
        f"/api/v1/aito/{p['id']}/manual-payment", json={**body, "document_kind": "quote", "document_id": "est-1"}
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_a_counter_payment_is_refused_while_a_terminal_charge_is_in_progress(
    async_client, db_session, monkeypatch
):
    """The terminal could still settle on top of the payment typed by hand."""
    from backend.app.models.aito_terminal_payment import AitoTerminalPayment

    async def never(db, project, **kw):
        raise AssertionError("must not record")

    monkeypatch.setattr("backend.app.api.routes.aito_payments.record_manual_payment", never)
    p = await _create(async_client)
    db_session.add(
        AitoTerminalPayment(
            project_id=p["id"],
            idempotency_key="t-live",
            heimdall_id="h-live",
            document_kind="invoice",
            document_id="inv-1",
            document_number="FA-26-0001",
            amount=23000,
            status="processing",
        )
    )
    await db_session.commit()
    body = {"document_kind": "invoice", "document_id": "inv-1", "mode": "cash", "amount": 23000}
    r = await async_client.post(f"/api/v1/aito/{p['id']}/manual-payment", json=body)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "terminal_in_progress"


async def _recorded(db, project, **kw):
    return svc.ManualPaymentResult(zoho_payment_id="pay-1", retainer_number=None, mode_name="cash")
