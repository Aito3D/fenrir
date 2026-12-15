"""The stock adjustment API: who may call it, what it accepts, and how a refusal reads."""

import pytest
import pytest_asyncio

from backend.app.models.group import Group
from backend.app.models.settings import Settings
from backend.app.models.user import User
from backend.app.services import order_board_sync as sync, stock_adjustment as stock
from backend.app.services.stock_adjustment import StockRefused
from backend.app.services.zoho import ZohoNotConfiguredError, ZohoRequestRejected, zoho_service
from backend.tests.unit.test_order_board_catalog import _goods, _seed, fresh_cache  # noqa: F401

URL = "/api/v1/stock-adjustment"
PRODUCTION = "66407000008724542"
SEND = {"reason_id": PRODUCTION, "lines": [{"item_id": "A", "mode": "delta", "value": -1, "expected_stock": 5}]}


@pytest.fixture(autouse=True)
def refreshes(monkeypatch):
    asked = []
    monkeypatch.setattr(sync, "request_catalog_refresh", asked.append)
    return asked


@pytest_asyncio.fixture
async def tokens(db_session):
    from backend.app.core.auth import create_access_token, get_password_hash

    db_session.add(Settings(key="auth_enabled", value="true"))
    principals = {"none": [], "read": ["stock_adjust:read"], "write": ["stock_adjust:read", "stock_adjust:write"]}
    for name, perms in principals.items():
        group = Group(name=f"stock-{name}", permissions=perms)
        db_session.add(
            User(username=f"stock-{name}", password_hash=get_password_hash("pw"), is_active=True, groups=[group])
        )
    await db_session.commit()
    return {n: {"Authorization": f"Bearer {create_access_token(data={'sub': f'stock-{n}'})}"} for n in principals}


@pytest.mark.asyncio
async def test_reading_needs_read_and_sending_needs_write(async_client, db_session, tokens, monkeypatch):
    await _seed(db_session, [])

    async def nothing(*a, **k):
        return None

    async def none(*a, **k):
        return []

    monkeypatch.setattr(stock, "todays_adjustment", nothing)
    monkeypatch.setattr(stock, "live_items", none)
    for path in ("", "/items?q=petg", "/items/live?ids=A", f"/today?reason_id={PRODUCTION}"):
        assert (await async_client.get(URL + path, headers=tokens["none"])).status_code == 403, path
        assert (await async_client.get(URL + path, headers=tokens["read"])).status_code == 200, path
    for who in ("none", "read"):
        assert (await async_client.post(f"{URL}/send", json=SEND, headers=tokens[who])).status_code == 403


@pytest.mark.asyncio
async def test_the_page_lists_the_reasons_and_asks_for_a_fresh_copy(async_client, db_session, refreshes):
    await _seed(db_session, [], loaded_at="2026-12-15T10:00:00+00:00")
    body = (await async_client.get(URL)).json()
    assert body["loaded_at"] == "2026-12-15T10:00:00+00:00"
    assert body["reasons"][0] == {"id": PRODUCTION, "label": "Mise en Production"}
    assert len(body["reasons"]) == 5
    assert refreshes == [600]


@pytest.mark.asyncio
async def test_search_is_local_and_3d_only(async_client, db_session, monkeypatch):
    async def never(*a, **k):
        raise AssertionError("the search must not call Books")

    monkeypatch.setattr(zoho_service, "_request", never)
    assert (await async_client.get(f"{URL}/items", params={"q": "bleu"})).json() == {"items": []}  # no copy yet
    await _seed(
        db_session,
        [
            _goods("boat", "Bout bleu", brand="Hobie", stock=3),
            _goods("pla", "PLA bleu 1.75mm", brand="eSUN", stock=3),
            _goods("untracked", "Colle bleu", brand="eSUN", stock=None),
        ],
    )
    items = (await async_client.get(f"{URL}/items", params={"q": "bleu"})).json()["items"]
    assert [(i["id"], i["stock_on_hand"], i["filament"]) for i in items] == [("pla", 3, True)]
    assert (await async_client.get(f"{URL}/items", params={"q": "3760123456789"})).json() == {"items": []}


@pytest.mark.asyncio
async def test_live_stock_leaves_out_what_the_page_does_not_cover(async_client, monkeypatch):
    async def by_ids(db, ids):
        rows = [_goods("A", "PLA", brand="eSUN", stock=4), _goods("boat", "Bout", brand="Hobie", stock=4)]
        return [r for r in rows if r["item_id"] in ids]

    monkeypatch.setattr(zoho_service, "list_items_by_ids", by_ids)
    items = (await async_client.get(f"{URL}/items/live", params={"ids": "A,boat,gone"})).json()["items"]
    assert [(i["id"], i["stock_on_hand"]) for i in items] == [("A", 4)]
    for bad in ("", "A B", ",".join(f"i{n}" for n in range(101))):
        assert (await async_client.get(f"{URL}/items/live", params={"ids": bad})).status_code == 422


@pytest.mark.asyncio
async def test_today_counts_the_documents_products(async_client, monkeypatch):
    async def today(db, reason):
        assert reason.label == "Mise en Production"
        return {"inventory_adjustment_id": "d1", "line_items": [{"item_id": "A"}, {"item_id": "B"}, {"item_id": "A"}]}

    monkeypatch.setattr(stock, "todays_adjustment", today)
    r = await async_client.get(f"{URL}/today", params={"reason_id": PRODUCTION})
    assert r.json() == {"adjustment": {"id": "d1", "items": 2}}
    assert (await async_client.get(f"{URL}/today", params={"reason_id": "nope"})).status_code == 422


def _line(**over):
    return {**SEND["lines"][0], **over}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {**SEND, "reason_id": "nope"},
        {**SEND, "lines": []},
        {**SEND, "lines": [_line(item_id=f"i{n}") for n in range(101)]},
        {**SEND, "lines": [_line(), _line(value=-2)]},
        {**SEND, "lines": [_line(value=0)]},
        {**SEND, "lines": [_line(value=-1.5)]},
        {**SEND, "lines": [_line(mode="count", value=-1)]},
        {**SEND, "lines": [_line(mode="other")]},
        {**SEND, "lines": [_line(item_id="A,B")]},
    ],
)
async def test_send_refuses_a_malformed_list(async_client, monkeypatch, body):
    async def never(*a, **k):
        raise AssertionError("nothing may be sent")

    monkeypatch.setattr(stock, "send", never)
    assert (await async_client.post(f"{URL}/send", json=body)).status_code == 422


@pytest.mark.asyncio
async def test_send_passes_the_list_and_the_operator(async_client, tokens, monkeypatch):
    seen = {}
    answer = {"adjustment_id": "d1", "created": True, "sent": 1, "skipped": 0}

    async def send(db, reason, lines, *, by):
        seen.update(reason=reason.label, lines=lines, by=by)
        return answer

    monkeypatch.setattr(stock, "send", send)
    r = await async_client.post(f"{URL}/send", json=SEND, headers=tokens["write"])
    assert (r.status_code, r.json()) == (200, answer)
    assert seen == {"reason": "Mise en Production", "lines": [stock.Line("A", "delta", -1, 5)], "by": "stock-write"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (StockRefused("stock_changed", [{"id": "A", "stock": 4}]), 409, "stock_changed"),
        (StockRefused("unclear"), 409, "unclear"),
        (ZohoRequestRejected("Document locked"), 502, "refused"),
        (sync.ZohoBusy("x"), 503, "zoho_busy"),
        (ZohoNotConfiguredError("x"), 503, "not_configured"),
    ],
)
async def test_a_failure_says_what_happened(async_client, monkeypatch, error, status, code):
    async def send(*a, **k):
        raise error

    monkeypatch.setattr(stock, "send", send)
    r = await async_client.post(f"{URL}/send", json=SEND)
    assert (r.status_code, r.json()["detail"]["code"]) == (status, code)
    if code == "stock_changed":
        assert r.json()["detail"]["items"] == [{"id": "A", "stock": 4}]
    if code == "refused":
        assert r.json()["detail"]["message"] == "Document locked"
