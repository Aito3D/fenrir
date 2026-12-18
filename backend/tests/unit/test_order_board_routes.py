"""The Order Board API: who may call what, and what the settings route accepts."""

import pytest

from backend.app.core.permissions import Permission
from backend.app.services import order_board_sync


@pytest.fixture
async def tokens(db_session):
    """Three persisted principals under auth-enabled: no orders permission,
    orders:read only, and both."""
    from backend.app.core.auth import create_access_token, get_password_hash
    from backend.app.models.group import Group
    from backend.app.models.settings import Settings
    from backend.app.models.user import User

    db_session.add(Settings(key="auth_enabled", value="true"))
    password_hash = get_password_hash("password")
    principals = {
        "none": [],
        "read": [Permission.ORDERS_READ.value],
        "both": [Permission.ORDERS_READ.value, Permission.ORDERS_UPDATE.value],
    }
    for name, perms in principals.items():
        group = Group(name=f"orders-{name}", permissions=perms, is_system=False)
        user = User(username=f"orders-{name}", password_hash=password_hash, is_active=True)
        user.groups.append(group)
        db_session.add_all([group, user])
    await db_session.commit()
    # Minted AFTER the commit: a token issued before its user's
    # password_changed_at is rejected as stale (401), and that stamp is set
    # when the row is saved. Minting first failed whenever a second ticked
    # over in between, which a loaded full-suite run made likely.
    return {
        name: {"Authorization": f"Bearer {create_access_token(data={'sub': f'orders-{name}'})}"} for name in principals
    }


SETTINGS = {"sync_enabled": True, "sync_minutes": 15, "max_age_days": 365, "core_brands": ["eSUN"]}


@pytest.mark.asyncio
async def test_read_needs_orders_read(async_client, tokens):
    assert (await async_client.get("/api/v1/order-board", headers=tokens["none"])).status_code == 403
    r = await async_client.get("/api/v1/order-board", headers=tokens["read"])
    assert r.status_code == 200
    assert set(r.json()) == {"rows", "computed_at", "stock_loaded_at", "scan", "sync"}
    assert set(r.json()["sync"]) == {
        "enabled",
        "configured",
        "running",
        "pending",
        "last_error",
        "last_error_at",
        "last_success_at",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("post", "/api/v1/order-board/refresh", None),
        ("get", "/api/v1/order-board/settings", None),
        ("put", "/api/v1/order-board/settings", SETTINGS),
    ],
)
async def test_refresh_and_settings_need_orders_update(async_client, tokens, method, url, body):
    kwargs = {"json": body} if body else {}
    for who in ("none", "read"):
        r = await getattr(async_client, method)(url, headers=tokens[who], **kwargs)
        assert r.status_code == 403, f"{method.upper()} {url} as {who}: {r.status_code}"


@pytest.mark.asyncio
async def test_refresh_runs_one_pass_and_returns_the_board(async_client, tokens, monkeypatch):
    calls = []

    async def fake_pass(db):
        calls.append(db)
        return True

    monkeypatch.setattr(order_board_sync, "run_pass", fake_pass)
    r = await async_client.post("/api/v1/order-board/refresh", headers=tokens["both"])
    assert r.status_code == 200
    assert len(calls) == 1
    assert r.json()["rows"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "patch",
    [
        {"sync_minutes": 7},
        {"max_age_days": -1},
        {"max_age_days": 3651},
        {"core_brands": [" eSUN ", ""]},
        {"core_brands": ["x" * 61]},
        {"core_brands": [f"brand {n}" for n in range(31)]},
    ],
)
async def test_put_settings_rejects_bad_values(async_client, tokens, patch):
    r = await async_client.put("/api/v1/order-board/settings", headers=tokens["both"], json={**SETTINGS, **patch})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_put_settings_cleans_persists_and_returns_the_values(async_client, tokens):
    body = {
        "sync_enabled": False,
        "sync_minutes": 60,
        "max_age_days": 0,
        "core_brands": [" eSUN ", "esun", "Marlow"],
        "scan_enabled": True,
    }
    r = await async_client.put("/api/v1/order-board/settings", headers=tokens["both"], json=body)
    assert r.status_code == 200
    expected = {**body, "core_brands": ["eSUN", "Marlow"]}
    assert r.json() == expected
    assert (await async_client.get("/api/v1/order-board/settings", headers=tokens["both"])).json() == expected
    assert (await async_client.get("/api/v1/order-board", headers=tokens["both"])).json()["scan"] is True


@pytest.mark.asyncio
async def test_settings_defaults(async_client, tokens):
    r = await async_client.get("/api/v1/order-board/settings", headers=tokens["both"])
    assert r.json() == {
        "sync_enabled": True,
        "sync_minutes": 15,
        "max_age_days": 365,
        "core_brands": ["Bambu Lab", "eSUN", "SUNLU", "Polymaker", "Inslogic", "Magigoo"],
        "scan_enabled": False,  # off until the items carry their barcodes in Zoho
    }


@pytest.mark.asyncio
async def test_finished_routes_need_orders_read(async_client, tokens):
    for url in ("/api/v1/order-board/finished", "/api/v1/order-board/finished/so1"):
        assert (await async_client.get(url, headers=tokens["none"])).status_code == 403
    r = await async_client.get("/api/v1/order-board/finished", headers=tokens["read"])
    assert r.status_code == 200 and r.json() == {"rows": []}
    # Allowed through, then unknown: 404, not 403.
    assert (await async_client.get("/api/v1/order-board/finished/so1", headers=tokens["read"])).status_code == 404


@pytest.mark.asyncio
async def test_finished_detail_maps_busy_to_503_and_unknown_to_404(async_client, tokens, monkeypatch):
    from backend.app.services.zoho import ZohoNotConfiguredError, ZohoUpstreamError

    url = "/api/v1/order-board/finished/so1"
    outcomes = {
        order_board_sync.OrderNotFinished: (404, None),
        order_board_sync.ZohoBusy: (503, "Zoho is busy, try again shortly."),
        ZohoNotConfiguredError: (503, "Zoho Books is not connected."),
        ZohoUpstreamError: (502, None),
    }
    for exc, (status, detail) in outcomes.items():

        async def fake(db, salesorder_id, exc=exc):
            raise exc("x")

        monkeypatch.setattr(order_board_sync, "read_finished_order", fake)
        r = await async_client.get(url, headers=tokens["read"])
        assert r.status_code == status, exc
        if detail:
            assert r.json()["detail"] == detail

    async def fine(db, salesorder_id):
        return {"id": salesorder_id}

    monkeypatch.setattr(order_board_sync, "read_finished_order", fine)
    assert (await async_client.get(url, headers=tokens["read"])).json() == {"id": "so1"}


BASE = "/api/v1/order-board"
PICK = {"lines": [{"line_id": "l1", "quantity": 2}]}
PARCEL = {**PICK, "picklist_id": "pl1"}
HAND = {"mode": "pickup", "apply_credit": False}
INVOICE = {"apply_credit": True}
LINES = {"version": "v1", "lines": [{"line_id": "l1", "quantity": 3}]}
NEW_ORDER = {
    "customer_id": "c1",
    "client_ref": "6f1c3f0e-7c4b-4b8e-9a51-2d1f0c9e8a11",
    "lines": [{"item_id": "A", "quantity": 1, "discount": "10%"}],
}
PARCEL_EDIT = {"version": "v1", "was": [{"line_id": "l1", "quantity": 2}], "lines": [{"line_id": "l1", "quantity": 1}]}
NEW_ROUTES = [
    ("post", f"{BASE}/orders/so1/prep-sheet", None, True),
    ("post", f"{BASE}/orders/so1/prep-sheet?picklist_id=pl1", None, True),
    ("post", f"{BASE}/prep-sheet/batch", {"ids": ["so1"]}, True),
    ("get", f"{BASE}/orders/so1/picklist", None, False),
    ("post", f"{BASE}/orders/so1/picklists", PICK, True),
    ("get", f"{BASE}/orders/so1/picklists/pl1", None, False),
    ("delete", f"{BASE}/orders/so1/picklists/pl1", None, True),
    ("post", f"{BASE}/orders/so1/packages", PARCEL, True),
    ("get", f"{BASE}/orders/so1/packages/p1/handover", None, False),
    ("post", f"{BASE}/orders/so1/packages/p1/handover", HAND, True),
    ("get", f"{BASE}/orders/so1/invoice", None, False),
    ("post", f"{BASE}/orders/so1/invoice", INVOICE, True),
    ("post", f"{BASE}/orders/so1/cancel", None, True),
    ("get", f"{BASE}/items?q=pla", None, False),
    ("put", f"{BASE}/orders/so1/lines", LINES, True),
    ("get", f"{BASE}/orders/so1/packages/p1", None, False),
    ("put", f"{BASE}/orders/so1/packages/p1", PARCEL_EDIT, True),
    ("get", f"{BASE}/invoices/inv1/pdf", None, False),
    ("get", f"{BASE}/invoices/inv1/email", None, False),
    ("post", f"{BASE}/invoices/inv1/email", {"to": "a@b.pf"}, True),
    ("post", f"{BASE}/orders", NEW_ORDER, True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "url", "body", "writes"), NEW_ROUTES)
async def test_new_routes_need_their_permission(async_client, tokens, method, url, body, writes):
    kwargs = {"json": body} if body else {}
    denied = ("none", "read") if writes else ("none",)
    for who in denied:
        r = await getattr(async_client, method)(url, headers=tokens[who], **kwargs)
        assert r.status_code == 403, f"{method.upper()} {url} as {who}: {r.status_code}"
    if not writes:  # allowed through for orders:read: nothing is stored, so the order or invoice is unknown
        r = await getattr(async_client, method)(url, headers=tokens["read"], **kwargs)
        expected = 503 if "/items" in url else 404  # item search names no order: it reaches Books, unconfigured here
        assert r.status_code == expected, f"{method.upper()} {url}: {r.status_code}"


@pytest.mark.asyncio
async def test_prep_sheet_is_a_pdf_and_stamps_with_the_username(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    seen = {}

    async def fake_stamp(db, salesorder_id, by, picklist=None):
        seen.update(id=salesorder_id, by=by)
        return {"number": "SO-1", "lines": [], "customer": "X"}

    monkeypatch.setattr(actions, "stamp_print", fake_stamp)
    monkeypatch.setattr("backend.app.api.routes.order_board.board.render_prep_sheet", lambda row, **kw: b"%PDF-fake")
    r = await async_client.post(f"{BASE}/orders/so1/prep-sheet", headers=tokens["both"])
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF-")
    assert (
        r.headers["content-disposition"].startswith("inline;")
        and "bon-de-preparation.pdf" in r.headers["content-disposition"]
    )
    assert r.headers["cache-control"] == "no-store"
    assert seen == {"id": "so1", "by": "orders-both"}


@pytest.mark.asyncio
async def test_prep_sheet_renders_a_real_pdf(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    async def fake_stamp(db, salesorder_id, by, picklist=None):
        return {"number": "SO-1", "customer": "X", "lines": [], "printed": None}

    monkeypatch.setattr(actions, "stamp_print", fake_stamp)
    r = await async_client.post(f"{BASE}/orders/so1/prep-sheet", headers=tokens["both"])
    assert r.status_code == 200 and r.content.startswith(b"%PDF-")


@pytest.mark.asyncio
async def test_create_parcel_returns_the_board_and_the_number(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    seen = {}

    async def fake(db, salesorder_id, picklist_id, quantities, by=None):
        seen["q"] = (picklist_id, quantities)
        return "PKG-7"

    monkeypatch.setattr(actions, "create_parcel", fake)
    r = await async_client.post(f"{BASE}/orders/so1/packages", headers=tokens["both"], json=PARCEL)
    assert r.status_code == 200
    assert r.json()["package_number"] == "PKG-7"
    assert "rows" in r.json()["board"]
    assert seen["q"] == ("pl1", {"l1": 2})


@pytest.mark.asyncio
async def test_picklist_routes_pass_the_choice_through(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    seen = {}

    async def fake_create(db, salesorder_id, quantities, force=frozenset(), by=None):
        seen["q"] = quantities
        seen["force"] = force
        return {"id": "pl1", "number": "PL-00013"}

    async def fake_preview(db, salesorder_id):
        return {"lines": [{"line_id": "l1", "quantity": 3}]}

    async def fake_content(db, salesorder_id, picklist_id, whole=False):
        return {"id": picklist_id, "number": "PL-00013", "status": "yet_to_start", "lines": PICK["lines"]}

    monkeypatch.setattr(actions, "create_picklist", fake_create)
    monkeypatch.setattr(actions, "picklist_preview", fake_preview)
    monkeypatch.setattr(actions, "picklist_content", fake_content)
    r = await async_client.post(f"{BASE}/orders/so1/picklists", headers=tokens["both"], json=PICK)
    assert r.status_code == 200
    assert r.json()["picklist"] == {"id": "pl1", "number": "PL-00013"} and "rows" in r.json()["board"]
    assert seen["q"] == {"l1": 2} and seen["force"] == frozenset()
    r = await async_client.post(f"{BASE}/orders/so1/picklists", headers=tokens["both"], json={**PICK, "force": ["l1"]})
    assert r.status_code == 200 and seen["force"] == frozenset({"l1"})
    r = await async_client.get(f"{BASE}/orders/so1/picklist", headers=tokens["read"])
    assert r.json() == {"lines": [{"line_id": "l1", "quantity": 3}]}
    r = await async_client.get(f"{BASE}/orders/so1/picklists/pl1", headers=tokens["read"])
    assert r.json()["number"] == "PL-00013"


@pytest.mark.asyncio
async def test_prep_sheet_of_a_picklist_prints_its_units_and_number(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    seen = {}

    async def fake_stamp(db, salesorder_id, by, picklist=None):
        return {"number": "SO-1", "lines": [], "customer": "X"}

    async def fake_content(db, salesorder_id, picklist_id, whole=False):
        return {"id": picklist_id, "number": "PL-00013", "status": "yet_to_start", "lines": PICK["lines"]}

    def fake_render(row, **kw):
        seen.update(kw)
        return b"%PDF-fake"

    monkeypatch.setattr(actions, "stamp_print", fake_stamp)
    monkeypatch.setattr(actions, "picklist_content", fake_content)
    monkeypatch.setattr("backend.app.api.routes.order_board.board.render_prep_sheet", fake_render)
    r = await async_client.post(f"{BASE}/orders/so1/prep-sheet?picklist_id=pl1", headers=tokens["both"])
    assert r.status_code == 200
    assert (seen["quantities"], seen["picklist_number"]) == ({"l1": 2}, "PL-00013")


@pytest.mark.asyncio
async def test_handover_and_invoice_return_board_and_outcome(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    calls = []

    async def fake_hand(db, so, pkg, *, mode, apply_credit, by=None):
        calls.append(("hand", so, pkg, mode, apply_credit))
        return {"invoice": "created"}

    async def fake_inv(db, so, *, apply_credit, scope, credit_cap=None, by=None):
        calls.append(("inv", so, apply_credit, scope, credit_cap))
        return {"invoice": "none"}

    async def fake_preview(db, so, pkg):
        return {"package": pkg}

    monkeypatch.setattr(actions, "hand_over", fake_hand)
    monkeypatch.setattr(actions, "invoice_shipped", fake_inv)
    monkeypatch.setattr(actions, "handover_preview", fake_preview)
    h = tokens["both"]
    r = await async_client.post(f"{BASE}/orders/so1/packages/p1/handover", headers=h, json=HAND)
    assert r.json()["outcome"] == {"invoice": "created"} and "rows" in r.json()["board"]
    r = await async_client.post(f"{BASE}/orders/so1/invoice", headers=h, json=INVOICE)
    assert r.json()["outcome"] == {"invoice": "none"} and "rows" in r.json()["board"]
    r = await async_client.post(
        f"{BASE}/orders/so1/invoice", headers=h, json={**INVOICE, "scope": "packed", "credit_cap": 4000}
    )
    r = await async_client.get(f"{BASE}/orders/so1/packages/p1/handover", headers=tokens["read"])
    assert r.json() == {"package": "p1"}
    assert calls == [
        ("hand", "so1", "p1", "pickup", False),
        ("inv", "so1", True, "shipped", None),
        ("inv", "so1", True, "packed", 4000),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("orders/so1/packages", PICK),  # no picklist: a parcel is always made from one
        ("orders/so1/packages", {"picklist_id": "", **PICK}),
        ("orders/so1/picklists", {"lines": []}),
        ("orders/so1/picklists", {"lines": [{"line_id": "l1", "quantity": 0}]}),
        ("orders/so1/picklists", {"lines": [{"line_id": "l1", "quantity": -1}]}),
        ("orders/so1/picklists", {"lines": [{"line_id": "l1", "quantity": 1}, {"line_id": "l1", "quantity": 2}]}),
        ("orders/so1/picklists", {"lines": [{"line_id": "l1", "quantity": 1}] * 201}),
        ("orders/so1/picklists", {"lines": [{"line_id": "l1", "quantity": "inf"}]}),
        ("orders/so1/picklists", {"lines": [{"line_id": "l1", "quantity": "nan"}]}),
        ("orders/so1/packages/p1/handover", {"mode": "teleport", "apply_credit": False}),
        ("orders/so1/packages/p1/handover", {"mode": "pickup"}),
        ("orders/so1/invoice", {}),
        ("orders/so1/invoice", {"apply_credit": True, "scope": "everything"}),
        ("orders/so1/invoice", {"apply_credit": True, "scope": "whole", "credit_cap": -1}),
        ("orders/so1/invoice", {"apply_credit": True, "scope": "whole", "credit_cap": "nan"}),
    ],
)
async def test_bodies_are_validated(async_client, tokens, url, body):
    r = await async_client.post(f"{BASE}/{url}", headers=tokens["both"], json=body)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_action_errors_map_to_statuses(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions
    from backend.app.services.zoho import ZohoNotConfiguredError, ZohoRequestRejected, ZohoUpstreamError

    cases = [
        (actions.OrderNotOnBoard("x"), 404, None),
        (order_board_sync.OrderNotStored("x"), 404, None),
        (actions.OrderActionRefused("too_many"), 400, "too_many"),
        (actions.OrderActionRefused("version"), 400, "version"),
        (actions.OrderActionRefused("package_changed"), 400, "package_changed"),
        (actions.OrderBusy("x"), 409, None),
        (order_board_sync.ZohoBusy("x"), 503, "Zoho is busy, try again shortly."),
        (ZohoNotConfiguredError("x"), 503, None),
        (ZohoRequestRejected("Books says no"), 502, "Books says no"),
        (ZohoUpstreamError("boom"), 502, "boom"),
    ]
    for exc, status, detail in cases:

        async def boom(*a, exc=exc, **k):
            raise exc

        for name in (
            "create_parcel",
            "hand_over",
            "invoice_shipped",
            "handover_preview",
            "invoice_preview",
            "stamp_print",
            "create_picklist",
            "picklist_preview",
            "picklist_content",
            "cancel_order",
            "search_items",
            "edit_lines",
            "package_content",
            "edit_parcel",
        ):
            monkeypatch.setattr(actions, name, boom)
        calls = [
            ("post", "orders/so1/picklists", PICK),
            ("get", "orders/so1/picklist", None),
            ("get", "orders/so1/picklists/pl1", None),
            ("post", "orders/so1/prep-sheet?picklist_id=pl1", None),
            ("post", "orders/so1/packages", PARCEL),
            ("post", "orders/so1/packages/p1/handover", HAND),
            ("post", "orders/so1/invoice", INVOICE),
            ("post", "orders/so1/cancel", None),
            ("get", "orders/so1/packages/p1/handover", None),
            ("get", "orders/so1/invoice", None),
            ("post", "orders/so1/prep-sheet", None),
            ("get", "items?q=pla", None),
            ("put", "orders/so1/lines", LINES),
            ("get", "orders/so1/packages/p1", None),
            ("put", "orders/so1/packages/p1", PARCEL_EDIT),
        ]
        for method, url, body in calls:
            kwargs = {"json": body} if body else {}
            r = await getattr(async_client, method)(f"{BASE}/{url}", headers=tokens["both"], **kwargs)
            assert r.status_code == status, (type(exc).__name__, url, r.status_code)
            if detail:
                assert r.json()["detail"] == detail


@pytest.mark.asyncio
async def test_invoice_pdf_only_for_an_invoice_of_a_stored_order(async_client, tokens, db_session, monkeypatch):
    from backend.app.models.order_board_doc import OrderBoardDoc
    from backend.app.services.zoho import zoho_service

    fetched = []

    async def fake_pdf(db, invoice_id):
        fetched.append(invoice_id)
        return b"%PDF-inv"

    monkeypatch.setattr(zoho_service, "get_invoice_pdf", fake_pdf)
    db_session.add(
        OrderBoardDoc(kind="salesorder", zoho_id="so1", header={}, detail={"invoices": [{"invoice_id": "inv1"}]})
    )
    db_session.add(OrderBoardDoc(kind="salesorder", zoho_id="so2", header={}, detail=None))
    await db_session.commit()
    r = await async_client.get(f"{BASE}/invoices/other/pdf", headers=tokens["read"])
    assert r.status_code == 404 and fetched == []
    r = await async_client.get(f"{BASE}/invoices/inv1/pdf", headers=tokens["read"])
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF-") and fetched == ["inv1"]
    assert r.headers["content-disposition"].startswith("inline;") and "facture.pdf" in r.headers["content-disposition"]
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_invoice_pdf_errors_map_to_statuses(async_client, tokens, db_session, monkeypatch):
    from backend.app.models.order_board_doc import OrderBoardDoc
    from backend.app.services.zoho import (
        ZohoNotConfiguredError,
        ZohoRateLimited,
        ZohoRequestRejected,
        ZohoUpstreamError,
        zoho_service,
    )

    db_session.add(
        OrderBoardDoc(kind="salesorder", zoho_id="so1", header={}, detail={"invoices": [{"invoice_id": "inv1"}]})
    )
    await db_session.commit()
    cases = [
        (order_board_sync.ZohoBusy("x"), 503, "Zoho is busy, try again shortly."),
        (ZohoNotConfiguredError("x"), 503, "Zoho Books is not connected."),
        (ZohoRequestRejected("Books says no"), 502, "Books says no"),
        (ZohoUpstreamError("x" * 500), 502, "x" * 300),
        (ZohoRateLimited("slow down"), 502, "slow down"),
    ]
    for exc, status, detail in cases:

        async def boom(db, invoice_id, exc=exc):
            raise exc

        monkeypatch.setattr(zoho_service, "get_invoice_pdf", boom)
        r = await async_client.get(f"{BASE}/invoices/inv1/pdf", headers=tokens["read"])
        assert (r.status_code, r.json()["detail"]) == (status, detail), type(exc).__name__


@pytest.mark.asyncio
async def test_a_rate_limited_write_is_a_502_with_the_reason(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions
    from backend.app.services.zoho import ZohoRateLimited

    async def boom(*a, **k):
        raise ZohoRateLimited("slow down")

    monkeypatch.setattr(actions, "create_parcel", boom)
    r = await async_client.post(f"{BASE}/orders/so1/packages", headers=tokens["both"], json=PARCEL)
    assert (r.status_code, r.json()["detail"]) == (502, "slow down")


@pytest.mark.asyncio
async def test_a_books_failure_is_logged_without_its_message(async_client, tokens, monkeypatch, caplog):
    import logging

    from backend.app.services import order_board_actions as actions
    from backend.app.services.zoho import ZohoRequestRejected

    async def hand_over(*a, **k):
        raise ZohoRequestRejected("Customer Jane Doe has no item Widget")

    monkeypatch.setattr(actions, "hand_over", hand_over)
    with caplog.at_level(logging.WARNING):
        r = await async_client.post(f"{BASE}/orders/so1/packages/p1/handover", headers=tokens["both"], json=HAND)
    assert (r.status_code, r.json()["detail"]) == (502, "Customer Jane Doe has no item Widget")
    assert "Jane" not in caplog.text
    assert "step=hand_over" in caplog.text and "ZohoRequestRejected" in caplog.text


@pytest.mark.asyncio
async def test_cancel_returns_the_board(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    calls = []

    async def fake_cancel(db, so, by=None):
        calls.append(so)

    monkeypatch.setattr(actions, "cancel_order", fake_cancel)
    r = await async_client.post(f"{BASE}/orders/so1/cancel", headers=tokens["both"])
    assert r.status_code == 200 and "rows" in r.json()["board"] and calls == ["so1"]


@pytest.mark.asyncio
async def test_cancel_and_line_edit_are_refused_while_a_payment_is_being_set_up(async_client, tokens, monkeypatch):
    from backend.app.api.routes.order_board.payment import _order_payment_lock
    from backend.app.services import order_board_actions as actions

    async def never(*a, **k):
        raise AssertionError("the action ran beside a payment")

    monkeypatch.setattr(actions, "cancel_order", never)
    monkeypatch.setattr(actions, "edit_lines", never)
    async with _order_payment_lock("so1", wait=True):
        r = await async_client.post(f"{BASE}/orders/so1/cancel", headers=tokens["both"])
        assert r.status_code == 400 and r.json()["detail"] == "payment_open"
        body = {"version": "v1", "lines": [{"line_id": "l1", "quantity": 1}]}
        r = await async_client.put(f"{BASE}/orders/so1/lines", json=body, headers=tokens["both"])
        assert r.status_code == 400 and r.json()["detail"] == "payment_open"


@pytest.mark.asyncio
async def test_a_line_edit_answers_what_became_of_the_payment_link(async_client, tokens, monkeypatch):
    from backend.app.api.routes.order_board import fulfilment
    from backend.app.services import order_board_actions as actions

    seen = {}

    async def edited(db, so, version, lines, by=None):
        return {"id": so, "_quote": "updated", "_invoice": "failed", "_stale": True}

    async def followed(db, so, left_before, user, *, stale=False):
        seen.update(left_before=left_before, stale=stale)
        return "cancelled"

    async def left(db, so):
        return 15000

    monkeypatch.setattr(actions, "edit_lines", edited)
    monkeypatch.setattr(fulfilment, "link_after_edit", followed)
    monkeypatch.setattr(fulfilment, "left_before_edit", left)
    body = {"version": "v1", "lines": [{"line_id": "l1", "quantity": 1}]}
    r = await async_client.put(f"{BASE}/orders/so1/lines", json=body, headers=tokens["both"])
    assert r.status_code == 200
    assert (r.json()["row"], r.json()["quote"], r.json()["link"]) == ({"id": "so1"}, "updated", "cancelled")
    assert r.json()["invoice"] == "failed"
    assert seen == {"left_before": 15000, "stale": True}


@pytest.fixture
def invoice_mail(monkeypatch):
    """A fake Books for the invoice email: what it offers, what it was asked to send, and the re-read."""
    from backend.app.api.routes import aito as aito_routes
    from backend.app.services.zoho import zoho_service

    aito_routes._reset_recent_emails()
    aito_routes._ai_rate_limit_calls.clear()
    book = {"sent": [], "refreshed": [], "error": None}

    async def content(db, invoice_id):
        return {
            "subject": "Facture FA-1",
            "body": "<p>Bonjour</p>",
            "recipients": [
                {"email": "compta@client.pf", "name": "Compta", "contact_person_id": "cp1"},
                {"email": "Moana@client.pf", "name": "Moana", "contact_person_id": "cp2"},
            ],
        }

    async def send(db, invoice_id, *, to_mail_ids):
        if book["error"]:
            raise book["error"]
        book["sent"].append((invoice_id, to_mail_ids))

    async def refresh(db, salesorder_id):
        book["refreshed"].append(salesorder_id)

    monkeypatch.setattr(zoho_service, "get_invoice_email_content", content)
    monkeypatch.setattr(zoho_service, "email_invoice", send)
    monkeypatch.setattr(order_board_sync, "refresh_order", refresh)
    yield book
    aito_routes._reset_recent_emails()
    aito_routes._ai_rate_limit_calls.clear()


async def _store_invoiced_order(db_session, contact_email="moana@client.pf"):
    from backend.app.models.order_board_doc import OrderBoardDoc

    detail = {
        "salesorder_number": "SO-1",
        "invoices": [{"invoice_id": "inv1", "invoice_number": "FA-1"}],
        "contact_person_details": [{"first_name": "Moana", "email": contact_email}],
    }
    db_session.add(OrderBoardDoc(kind="salesorder", zoho_id="so1", header={}, detail=detail))
    await db_session.commit()


@pytest.mark.asyncio
async def test_invoice_email_preview_preselects_the_order_contact(async_client, tokens, db_session, invoice_mail):
    await _store_invoiced_order(db_session)
    r = await async_client.get(f"{BASE}/invoices/other/email", headers=tokens["read"])
    assert r.status_code == 404
    r = await async_client.get(f"{BASE}/invoices/inv1/email", headers=tokens["read"])
    assert r.status_code == 200
    body = r.json()
    assert body["subject"] == "Facture FA-1" and body["body"] == "<p>Bonjour</p>"
    assert [x["email"] for x in body["recipients"]] == ["compta@client.pf", "Moana@client.pf"]
    # The order's contact, in the casing Books offers it: the select binds to the option values.
    assert body["default_email"] == "Moana@client.pf"
    assert (body["invoice_id"], body["invoice_number"]) == ("inv1", "FA-1")


@pytest.mark.asyncio
async def test_invoice_email_preview_falls_back_to_the_first_address(async_client, tokens, db_session, invoice_mail):
    await _store_invoiced_order(db_session, contact_email="")
    r = await async_client.get(f"{BASE}/invoices/inv1/email", headers=tokens["read"])
    assert r.json()["default_email"] == "compta@client.pf"


@pytest.mark.asyncio
async def test_send_invoice_email_goes_to_an_offered_address_once(async_client, tokens, db_session, invoice_mail):
    await _store_invoiced_order(db_session)
    url, h = f"{BASE}/invoices/inv1/email", tokens["both"]
    # Not an address Books offers for this invoice: refused before anything is sent (no open relay).
    r = await async_client.post(url, headers=h, json={"to": "someone@else.pf"})
    assert r.status_code == 422 and invoice_mail["sent"] == []
    r = await async_client.post(url, headers=h, json={"to": " moana@client.pf "})
    assert r.status_code == 200 and "rows" in r.json()["board"]
    assert invoice_mail["sent"] == [("inv1", ["moana@client.pf"])]
    assert invoice_mail["refreshed"] == ["so1"]  # Books marks a draft invoice sent
    # A second tap inside the minute mails nobody.
    r = await async_client.post(url, headers=h, json={"to": "Moana@client.pf"})
    assert r.status_code == 409 and len(invoice_mail["sent"]) == 1
    # Another address of the same invoice is a different send.
    r = await async_client.post(url, headers=h, json={"to": "compta@client.pf"})
    assert r.status_code == 200 and len(invoice_mail["sent"]) == 2


@pytest.mark.asyncio
async def test_a_refused_invoice_email_can_be_retried_but_a_lost_answer_cannot(
    async_client, tokens, db_session, invoice_mail
):
    from backend.app.services.zoho import ZohoRequestRejected, ZohoUnreachable

    await _store_invoiced_order(db_session)
    url, h, mail = f"{BASE}/invoices/inv1/email", tokens["both"], {"to": "moana@client.pf"}
    invoice_mail["error"] = ZohoRequestRejected("Books says no")
    r = await async_client.post(url, headers=h, json=mail)
    assert (r.status_code, r.json()["detail"]) == (502, "Books says no")
    assert invoice_mail["refreshed"] == []
    invoice_mail["error"] = None
    r = await async_client.post(url, headers=h, json=mail)  # a clean refusal released the guard
    assert r.status_code == 200 and len(invoice_mail["sent"]) == 1

    invoice_mail["error"] = ZohoUnreachable("timeout")
    r = await async_client.post(url, headers=h, json={"to": "compta@client.pf"})
    assert r.status_code == 502
    invoice_mail["error"] = None
    r = await async_client.post(url, headers=h, json={"to": "compta@client.pf"})  # Books may have sent it
    assert r.status_code == 409 and len(invoice_mail["sent"]) == 1


@pytest.mark.asyncio
async def test_invoice_email_waits_for_a_write_on_the_same_order(async_client, tokens, db_session, invoice_mail):
    from backend.app.services import order_board_actions as actions

    await _store_invoiced_order(db_session)
    with actions.writing("so1"):
        r = await async_client.post(
            f"{BASE}/invoices/inv1/email", headers=tokens["both"], json={"to": "moana@client.pf"}
        )
    assert r.status_code == 409 and invoice_mail["sent"] == []
    r = await async_client.post(f"{BASE}/invoices/inv1/email", headers=tokens["both"], json={"to": "moana@client.pf"})
    assert r.status_code == 200  # the busy refusal released the guard


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("put", "orders/so1/lines", {"version": "v", "lines": [{"line_id": "l1", "item_id": "B", "quantity": 1}]}),
        ("put", "orders/so1/lines", {"version": "v", "lines": [{"quantity": 1}]}),
        ("put", "orders/so1/lines", {"version": "v", "lines": [{"line_id": "l1", "quantity": 1}] * 2}),
        ("put", "orders/so1/lines", {"version": "v", "lines": []}),
        ("put", "orders/so1/lines", {"version": "v", "lines": [{"line_id": "l1", "quantity": 0}]}),
        ("put", "orders/so1/packages/p1", {"version": "v", "was": [], "lines": []}),
        (
            "put",
            "orders/so1/packages/p1",
            {"version": "v", "was": PICK["lines"], "lines": [{"line_id": "l1", "quantity": -1}]},
        ),
        (
            "put",
            "orders/so1/packages/p1",
            {
                "version": "v",
                "was": [{"line_id": "l1", "quantity": 1}] * 2,
                "lines": [{"line_id": "l1", "quantity": 1}],
            },
        ),
        (
            "put",
            "orders/so1/packages/p1",
            {
                "version": "v",
                "was": [{"line_id": "l1", "quantity": 1}],
                "lines": [{"line_id": "l1", "quantity": 2}] * 2,
            },
        ),
        ("get", "items?q=p", None),
    ],
)
async def test_edit_bodies_are_validated(async_client, tokens, method, url, body):
    kwargs = {"json": body} if body else {}
    r = await getattr(async_client, method)(f"{BASE}/{url}", headers=tokens["both"], **kwargs)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_edit_routes_pass_the_choice_through(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    seen = {}

    async def fake_edit(db, salesorder_id, version, lines, by=None):
        seen.update(v=version, lines=lines)
        return {"number": "SO-1"}

    async def fake_parcel(db, salesorder_id, package_id, version, was, lines, by=None):
        seen.update(p=package_id, was=was, plines=lines)
        return {"number": "SO-1"}

    monkeypatch.setattr(actions, "edit_lines", fake_edit)
    monkeypatch.setattr(actions, "edit_parcel", fake_parcel)
    body = {"version": "v1", "lines": [{"line_id": "l1", "quantity": 3}, {"item_id": "B", "quantity": 1}]}
    r = await async_client.put(f"{BASE}/orders/so1/lines", json=body, headers=tokens["both"])
    assert r.status_code == 200 and "board" in r.json() and r.json()["row"] == {"number": "SO-1"}
    assert seen["lines"] == [{"line_id": "l1", "quantity": 3}, {"item_id": "B", "quantity": 1}]
    body = {"version": "v1", "was": [{"line_id": "l1", "quantity": 2}], "lines": []}
    r = await async_client.put(f"{BASE}/orders/so1/packages/p1", json=body, headers=tokens["both"])
    assert r.status_code == 200 and seen["was"] == {"l1": 2} and seen["plines"] == {}


@pytest.mark.asyncio
async def test_create_order_route_returns_201_with_the_id(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    seen = {}

    async def fake_create(db, customer_id, lines, client_ref, *, by=None):
        seen.update(customer_id=customer_id, lines=lines, client_ref=client_ref, by=by)
        return "9"

    monkeypatch.setattr(actions, "create_counter_order", fake_create)
    r = await async_client.post(f"{BASE}/orders", json=NEW_ORDER, headers=tokens["both"])
    assert r.status_code == 201
    assert r.json()["salesorder_id"] == "9" and "board" in r.json() and r.json()["row"] is None
    assert seen == {
        "customer_id": "c1",
        "lines": [{"item_id": "A", "quantity": 1, "discount": "10%"}],
        "client_ref": NEW_ORDER["client_ref"],
        "by": "orders-both",
    }
    for bad in ({**NEW_ORDER, "lines": []}, {**NEW_ORDER, "customer_id": ""}, {**NEW_ORDER, "client_ref": "x"}):
        assert (await async_client.post(f"{BASE}/orders", json=bad, headers=tokens["both"])).status_code == 422


@pytest.mark.asyncio
async def test_edit_that_takes_the_order_off_the_board_still_answers_200(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    async def gone(*a, **k):
        return {}

    monkeypatch.setattr(actions, "edit_lines", gone)
    r = await async_client.put(f"{BASE}/orders/so1/lines", json=LINES, headers=tokens["both"])
    assert r.status_code == 200 and r.json()["row"] is None and "board" in r.json()


@pytest.mark.asyncio
async def test_batch_prep_sheet_stamps_each_preparable_order_once_and_returns_one_pdf(
    async_client, tokens, monkeypatch, db_session
):
    from backend.app.models.order_board_doc import OrderBoardDoc
    from backend.app.services import order_board_actions as actions

    def row(i, packable):
        return {"id": i, "number": i.upper(), "lines": [{"id": "l", "item_id": "A", "sku": "S", "packable": packable}]}

    rows = {"so1": row("so1", 2), "so2": row("so2", 0), "so3": row("so3", 0.5)}
    stamped, seen = [], {}

    async def fake_board(db):
        return {"rows": list(rows.values())}

    async def fake_stamp(db, salesorder_id, by, picklist=None):
        stamped.append((salesorder_id, by, picklist))
        return rows[salesorder_id]

    def fake_render(got, brands, **kw):
        seen.update(rows=[r["id"] for r in got], brands=brands)
        return b"%PDF-fake"

    db_session.add(OrderBoardDoc(kind="item", zoho_id="A", header={"brand": "eSUN"}))
    await db_session.commit()
    monkeypatch.setattr(order_board_sync, "read_board", fake_board)
    monkeypatch.setattr(actions, "stamp_print", fake_stamp)
    monkeypatch.setattr("backend.app.api.routes.order_board.board.render_batch_prep_sheet", fake_render)
    # so2 has nothing to pick, "gone" left the board, so3 is sent twice
    body = {"ids": ["so3", "so2", "gone", "so1", "so3"]}
    r = await async_client.post(f"{BASE}/prep-sheet/batch", json=body, headers=tokens["both"])
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content == b"%PDF-fake"
    assert "bons-de-preparation.pdf" in r.headers["content-disposition"]
    assert r.headers["cache-control"] == "no-store"
    assert stamped == [("so3", "orders-both", None), ("so1", "orders-both", None)]
    assert seen == {"rows": ["so3", "so1"], "brands": {"A": "eSUN"}}

    stamped.clear()
    r = await async_client.post(f"{BASE}/prep-sheet/batch", json={"ids": ["so2"]}, headers=tokens["both"])
    assert r.status_code == 404 and stamped == []


@pytest.mark.asyncio
@pytest.mark.parametrize("gone_error", ["not_on_board", "not_stored"])
async def test_batch_prep_sheet_skips_an_order_that_vanishes_mid_batch(async_client, tokens, monkeypatch, gone_error):
    from backend.app.services import order_board_actions as actions

    rows = {i: {"id": i, "number": i, "lines": [{"id": "l", "item_id": "A", "packable": 1}]} for i in ("a", "b", "c")}
    stamped, seen = [], {}
    error = actions.OrderNotOnBoard if gone_error == "not_on_board" else order_board_sync.OrderNotStored

    async def fake_board(db):
        return {"rows": list(rows.values())}

    async def fake_stamp(db, salesorder_id, by, picklist=None):
        if salesorder_id == "b":
            raise error("b")
        stamped.append(salesorder_id)
        return rows[salesorder_id]

    def fake_render(got, brands, **kw):
        seen.update(rows=[r["id"] for r in got], urls=sorted(kw["order_urls"]))
        return b"%PDF-fake"

    monkeypatch.setattr(order_board_sync, "read_board", fake_board)
    monkeypatch.setattr(actions, "stamp_print", fake_stamp)
    monkeypatch.setattr("backend.app.api.routes.order_board.board.render_batch_prep_sheet", fake_render)
    r = await async_client.post(f"{BASE}/prep-sheet/batch", json={"ids": ["a", "b", "c"]}, headers=tokens["both"])
    assert r.status_code == 200 and r.content == b"%PDF-fake"
    assert stamped == ["a", "c"] and seen["rows"] == ["a", "c"]

    async def all_gone(db, salesorder_id, by, picklist=None):
        raise error(salesorder_id)

    stamped.clear()
    monkeypatch.setattr(actions, "stamp_print", all_gone)
    r = await async_client.post(f"{BASE}/prep-sheet/batch", json={"ids": ["a", "b"]}, headers=tokens["both"])
    assert r.status_code == 404 and r.json()["detail"] == "Order not found."


@pytest.mark.asyncio
async def test_batch_prep_sheet_other_stamp_errors_still_propagate(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    row = {"id": "a", "number": "A", "lines": [{"id": "l", "item_id": "A", "packable": 1}]}

    async def fake_board(db):
        return {"rows": [row]}

    async def busy(db, salesorder_id, by, picklist=None):
        raise actions.OrderBusy("a")

    monkeypatch.setattr(order_board_sync, "read_board", fake_board)
    monkeypatch.setattr(actions, "stamp_print", busy)
    r = await async_client.post(f"{BASE}/prep-sheet/batch", json={"ids": ["a"]}, headers=tokens["both"])
    assert r.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [[], [f"so{i}" for i in range(31)], [""], ["x" * 65]])
async def test_batch_prep_sheet_refuses_no_ids_too_many_and_bad_ids(async_client, tokens, ids):
    r = await async_client.post(f"{BASE}/prep-sheet/batch", json={"ids": ids}, headers=tokens["both"])
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_batch_prep_sheet_renders_a_real_pdf(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    row = {
        "id": "so1",
        "number": "SO-1",
        "customer": "X",
        "lines": [{"id": "l", "sku": "S", "name": "N", "packable": 1}],
    }

    async def fake_board(db):
        return {"rows": [row]}

    async def fake_stamp(db, salesorder_id, by, picklist=None):
        return row

    monkeypatch.setattr(order_board_sync, "read_board", fake_board)
    monkeypatch.setattr(actions, "stamp_print", fake_stamp)
    r = await async_client.post(f"{BASE}/prep-sheet/batch", json={"ids": ["so1"]}, headers=tokens["both"])
    assert r.status_code == 200 and r.content.startswith(b"%PDF-")


@pytest.mark.asyncio
async def test_refresh_returns_the_board_with_the_error_when_the_pass_fails_for_a_non_zoho_reason(
    async_client, tokens, monkeypatch
):
    from backend.app.services.order_board_sync import _pass

    async def boom(db):
        raise ValueError("odd Books field")

    monkeypatch.setattr(_pass, "_sync", boom)
    r = await async_client.post("/api/v1/order-board/refresh", headers=tokens["both"])
    assert r.status_code == 200
    assert r.json()["sync"]["last_error"].startswith("ValueError")


async def _store_order(db_session, zoho_id="so1"):
    from backend.app.models.order_board_doc import OrderBoardDoc

    db_session.add(OrderBoardDoc(kind="salesorder", zoho_id=zoho_id, header={}, detail={}))
    await db_session.commit()


@pytest.mark.asyncio
async def test_watch_is_a_no_op_with_auth_disabled(async_client, db_session):
    from sqlalchemy import func, select

    from backend.app.models.notification_inbox import OrderWatch

    await _store_order(db_session)
    put = await async_client.put("/api/v1/order-board/orders/so1/watch")
    assert (put.status_code, put.json()) == (200, {"watching": False})
    got = await async_client.get("/api/v1/order-board/orders/so1/watch")
    assert (got.status_code, got.json()) == (200, {"watching": False})
    assert (await db_session.execute(select(func.count()).select_from(OrderWatch))).scalar_one() == 0


@pytest.mark.asyncio
async def test_a_concurrent_watch_is_recovered_not_a_500(async_client, tokens, db_session, monkeypatch):
    from sqlalchemy import func, select

    from backend.app.api.routes.order_board import board
    from backend.app.models.notification_inbox import OrderWatch
    from backend.app.models.user import User

    await _store_order(db_session)
    user = (await db_session.execute(select(User).where(User.username == "orders-read"))).scalar_one()
    db_session.add(OrderWatch(user_id=user.id, salesorder_id="so1"))
    await db_session.commit()

    real, calls = board._own_watch, []

    async def stale_first(db, salesorder_id, current_user):
        calls.append(1)
        return None if len(calls) == 1 else await real(db, salesorder_id, current_user)

    monkeypatch.setattr(board, "_own_watch", stale_first)
    r = await async_client.put("/api/v1/order-board/orders/so1/watch", headers=tokens["read"])
    assert (r.status_code, r.json()) == (200, {"watching": True})
    assert (await db_session.execute(select(func.count()).select_from(OrderWatch))).scalar_one() == 1


@pytest.mark.asyncio
async def test_an_invoice_email_with_an_ambiguous_answer_cannot_be_resent(
    async_client, tokens, db_session, invoice_mail
):
    from backend.app.services.zoho import ZohoAmbiguous

    await _store_invoiced_order(db_session)
    url, h, mail = f"{BASE}/invoices/inv1/email", tokens["both"], {"to": "moana@client.pf"}
    invoice_mail["error"] = ZohoAmbiguous("502 gateway page")
    r = await async_client.post(url, headers=h, json=mail)
    assert r.status_code == 502
    invoice_mail["error"] = None
    r = await async_client.post(url, headers=h, json=mail)  # Books may have sent it: the guard stays armed
    assert r.status_code == 409 and invoice_mail["sent"] == []


@pytest.mark.asyncio
async def test_invoice_email_refuses_an_address_a_contact_edit_just_set(async_client, tokens, db_session, invoice_mail):
    from backend.app.models.order_board_event import OrderBoardEvent
    from backend.app.services.aito_events import utc_now_naive

    await _store_invoiced_order(db_session)
    db_session.add(
        OrderBoardEvent(
            salesorder_id="so1",
            occurred_at=utc_now_naive(),
            kind="contact.edited",
            actor_class="user",
            detail={"email": "compta@client.pf"},
        )
    )
    await db_session.commit()
    url, h = f"{BASE}/invoices/inv1/email", tokens["both"]
    r = await async_client.post(url, headers=h, json={"to": "Compta@client.pf"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "recipient_recently_edited"
    assert invoice_mail["sent"] == []
    r = await async_client.post(url, headers=h, json={"to": "moana@client.pf"})  # another address: unchanged
    assert r.status_code == 200 and len(invoice_mail["sent"]) == 1


async def _client_edit_setup(db_session, edited_on="so1", customer_edited="c1"):
    """so1 and so2 belong to client c1 (each has an invoice); so3 belongs to c9. A fresh contact edit of
    compta@client.pf is recorded on `edited_on`, as edit_contact does."""
    from backend.app.models.order_board_doc import OrderBoardDoc
    from backend.app.models.order_board_event import OrderBoardEvent
    from backend.app.services.aito_events import utc_now_naive

    for so, customer in (("so1", "c1"), ("so2", "c1"), ("so3", "c9")):
        detail = {"customer_id": customer, "invoices": [{"invoice_id": f"inv-{so}", "invoice_number": "FA-1"}]}
        db_session.add(OrderBoardDoc(kind="salesorder", zoho_id=so, header={}, detail=detail))
    db_session.add(
        OrderBoardEvent(
            salesorder_id=edited_on,
            occurred_at=utc_now_naive(),
            kind="contact.edited",
            actor_class="user",
            detail={"email": "compta@client.pf", "customer_id": customer_edited},
        )
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_invoice_email_refuses_an_address_edited_from_another_order_of_the_client(
    async_client, tokens, db_session, invoice_mail
):
    await _client_edit_setup(db_session)
    h, mail = tokens["both"], {"to": "compta@client.pf"}
    r = await async_client.post(f"{BASE}/invoices/inv-so2/email", headers=h, json=mail)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "recipient_recently_edited"
    r = await async_client.post(f"{BASE}/invoices/inv-so3/email", headers=h, json=mail)  # another client
    assert r.status_code == 200 and len(invoice_mail["sent"]) == 1


@pytest.mark.asyncio
async def test_an_edit_logged_before_customer_ids_were_stored_still_guards_its_own_order(
    async_client, tokens, db_session, invoice_mail
):
    from sqlalchemy import update

    from backend.app.models.order_board_event import OrderBoardEvent

    await _client_edit_setup(db_session)
    await db_session.execute(update(OrderBoardEvent).values(detail={"email": "compta@client.pf"}))
    await db_session.commit()
    h, mail = tokens["both"], {"to": "compta@client.pf"}
    r = await async_client.post(f"{BASE}/invoices/inv-so1/email", headers=h, json=mail)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "recipient_recently_edited"
    r = await async_client.post(f"{BASE}/invoices/inv-so2/email", headers=h, json=mail)  # unknown client
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_the_client_wide_cooldown_ends_with_the_window(
    async_client, tokens, db_session, invoice_mail, monkeypatch
):
    from datetime import timedelta

    from backend.app.api.routes.order_board import _common

    await _client_edit_setup(db_session)
    later = _common.utc_now_naive() + _common._RECIPIENT_EDIT_COOLDOWN + timedelta(seconds=1)
    monkeypatch.setattr(_common, "utc_now_naive", lambda: later)
    r = await async_client.post(
        f"{BASE}/invoices/inv-so2/email", headers=tokens["both"], json={"to": "compta@client.pf"}
    )
    assert r.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", ["unreachable", "ambiguous"])
async def test_a_contact_edit_with_an_unknown_outcome_still_guards_the_address(
    unknown, async_client, tokens, db_session, invoice_mail, monkeypatch
):
    from sqlalchemy import select

    from backend.app.models.order_board_doc import OrderBoardDoc
    from backend.app.models.order_board_event import OrderBoardEvent
    from backend.app.services.zoho import ZohoAmbiguous, ZohoUnreachable, zoho_service

    await _store_invoiced_order(db_session)
    doc = (await db_session.execute(select(OrderBoardDoc))).scalar_one()
    doc.detail = {**doc.detail, "customer_id": "c1"}
    await db_session.commit()

    async def update(db, customer_id, **kw):
        raise (ZohoUnreachable if unknown == "unreachable" else ZohoAmbiguous)("timed out")

    monkeypatch.setattr(zoho_service, "update_contact_person", update)
    h = tokens["both"]
    r = await async_client.put(f"{BASE}/orders/so1/contact", headers=h, json={"email": "Compta@Client.pf"})
    assert r.status_code == 502
    events = (
        await db_session.execute(select(OrderBoardEvent).where(OrderBoardEvent.kind == "contact.edited"))
    ).scalars()
    assert [e.detail for e in events] == [{"email": "compta@client.pf", "customer_id": "c1"}]
    r = await async_client.post(f"{BASE}/invoices/inv1/email", headers=h, json={"to": "compta@client.pf"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "recipient_recently_edited"
    assert invoice_mail["sent"] == []


@pytest.mark.asyncio
async def test_a_refused_contact_edit_records_nothing(async_client, tokens, db_session, invoice_mail, monkeypatch):
    from sqlalchemy import select

    from backend.app.models.order_board_doc import OrderBoardDoc
    from backend.app.models.order_board_event import OrderBoardEvent
    from backend.app.services.zoho import ZohoRequestRejected, zoho_service

    await _store_invoiced_order(db_session)
    doc = (await db_session.execute(select(OrderBoardDoc))).scalar_one()
    doc.detail = {**doc.detail, "customer_id": "c1"}
    await db_session.commit()

    async def update(db, customer_id, **kw):
        raise ZohoRequestRejected("refused")

    monkeypatch.setattr(zoho_service, "update_contact_person", update)
    r = await async_client.put(f"{BASE}/orders/so1/contact", headers=tokens["both"], json={"email": "compta@client.pf"})
    assert r.status_code >= 400
    events = (
        await db_session.execute(select(OrderBoardEvent).where(OrderBoardEvent.kind == "contact.edited"))
    ).scalars()
    assert list(events) == []


@pytest.mark.asyncio
async def test_cancel_picklist_returns_the_board_and_stamps_the_user(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    seen = {}

    async def fake(db, salesorder_id, picklist_id, by=None):
        seen["args"] = (salesorder_id, picklist_id, by)

    monkeypatch.setattr(actions, "cancel_picklist", fake)
    r = await async_client.delete(f"{BASE}/orders/so1/picklists/pl1", headers=tokens["both"])
    assert r.status_code == 200
    assert list(r.json()) == ["board"] and "rows" in r.json()["board"]
    assert seen["args"][:2] == ("so1", "pl1") and seen["args"][2]


@pytest.mark.asyncio
async def test_cancel_picklist_refusal_maps_to_400(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    async def boom(*a, **k):
        raise actions.OrderActionRefused("picklist_packed")

    monkeypatch.setattr(actions, "cancel_picklist", boom)
    r = await async_client.delete(f"{BASE}/orders/so1/picklists/pl1", headers=tokens["both"])
    assert r.status_code == 400 and r.json()["detail"] == "picklist_packed"


@pytest.mark.asyncio
async def test_invoice_amend_retry_needs_orders_update(async_client, tokens):
    for who in ("none", "read"):
        r = await async_client.post(f"{BASE}/orders/so1/invoice/amend", headers=tokens[who])
        assert r.status_code == 403, who


@pytest.mark.asyncio
async def test_invoice_amend_retry_answers_the_result(async_client, tokens, monkeypatch):
    from backend.app.services import order_board_actions as actions

    async def retried(db, so, by=None):
        return "updated"

    monkeypatch.setattr(actions, "retry_invoice_amend", retried)
    r = await async_client.post(f"{BASE}/orders/so1/invoice/amend", headers=tokens["both"])
    assert r.status_code == 200 and r.json()["invoice"] == "updated" and "board" in r.json()
