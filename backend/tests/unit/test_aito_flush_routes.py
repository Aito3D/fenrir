"""Every route that reads a document from Books or bills a card pushes the
card's pending changes first (``ensure_pushed``), before anything else that
could answer differently."""

import pytest
from fastapi import HTTPException

from backend.app.api.routes import aito as aito_routes
from backend.app.models.aito_project import AitoProject
from backend.app.services.zoho import zoho_service
from backend.tests.unit.test_aito_permissions import aito_tokens  # noqa: F401

# (method, path, body, strict). Strict routes lead to something that cannot be
# undone — an invoice raised, a quote emailed — so they also refuse when the
# push was attempted and failed; the PDF routes only read.
ROUTES = [
    ("GET", "/api/v1/aito/{id}/quote.pdf", None, False),
    ("GET", "/api/v1/aito/{id}/quote-email", None, True),
    ("POST", "/api/v1/aito/{id}/quote-email", {"to": "client@example.com"}, True),
    ("GET", "/api/v1/aito/{id}/invoice.pdf", None, False),
    ("GET", "/api/v1/aito/{id}/retainer.pdf?retainer_id=R1", None, False),
    ("GET", "/api/v1/aito/{id}/invoice-preview", None, True),
    ("POST", "/api/v1/aito/{id}/invoice", None, True),
]


async def _pending_card(db, **fields) -> AitoProject:
    project = AitoProject(
        description="Support",
        board_column="finish",
        position=0,
        client_id="C1",
        client_name="Client",
        quote_sync_state="pending",
        **fields,
    )
    db.add(project)
    await db.commit()
    return project


def _refusing(seen: list, strictness: list | None = None):
    async def refuse(db, project, strict=False):
        seen.append(project.id)
        if strictness is not None:
            strictness.append(strict)
        raise HTTPException(status_code=503, detail=aito_routes.SYNC_PENDING_DETAIL)

    return refuse


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body", "strict"), ROUTES)
async def test_the_route_pushes_a_pending_card_before_touching_books(
    async_client, db_session, monkeypatch, method, path, body, strict
):
    project = await _pending_card(db_session, quote_id="E1", quote_number="DEV26-1")
    seen: list[int] = []
    strictness: list[bool] = []
    monkeypatch.setattr(aito_routes, "ensure_pushed", _refusing(seen, strictness))

    response = await async_client.request(method, path.format(id=project.id), json=body)

    assert seen == [project.id]
    assert strictness == [strict]
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "sync_pending"


@pytest.mark.asyncio
async def test_the_quote_pdf_waits_for_a_quote_that_is_still_being_created(async_client, db_session, monkeypatch):
    """No quote_id yet: the wait comes BEFORE the "no Zoho quote" 404, so
    Print on a brand-new card gets the quote once it exists."""
    project = await _pending_card(db_session)
    seen: list[int] = []
    monkeypatch.setattr(aito_routes, "ensure_pushed", _refusing(seen))

    response = await async_client.get(f"/api/v1/aito/{project.id}/quote.pdf")

    assert seen == [project.id]
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_a_missing_card_is_a_404_not_a_wait(async_client, monkeypatch):
    seen: list[int] = []
    monkeypatch.setattr(aito_routes, "ensure_pushed", _refusing(seen))

    response = await async_client.get("/api/v1/aito/999999/quote.pdf")

    assert response.status_code == 404
    assert seen == []


async def _no_worker(db, project, strict=False):
    """`ensure_pushed` with no sync worker serving: it returns at once and the
    card is left pending."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/v1/aito/{id}/quote-email", None),
        ("POST", "/api/v1/aito/{id}/quote-email", {"to": "client@example.com"}),
    ],
)
async def test_the_quote_email_refuses_a_card_still_pending_when_no_worker_pushes_it(
    async_client, db_session, monkeypatch, method, path, body
):
    """Same 409 as `_project_ready_to_invoice`: neither the preview nor the
    send may read the quote from Books while the card's latest edit has not
    reached it, or the client is emailed the old prices."""
    project = await _pending_card(db_session, quote_id="E1", quote_number="DEV26-1")
    loaded: list[int] = []

    async def load(db, project, project_id, **_kwargs):
        loaded.append(project_id)
        raise AssertionError("Books must not be read for a pending card")

    monkeypatch.setattr(aito_routes, "ensure_pushed", _no_worker)
    monkeypatch.setattr(aito_routes, "_load_quote_email_content", load)

    response = await async_client.request(method, path.format(id=project.id), json=body)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "This quote has changes still syncing to Zoho"
    assert loaded == []
    await db_session.refresh(project)
    assert project.board_column == "finish"
    assert project.quote_sync_state == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "body"),
    [("GET", None), ("POST", {"to": "client@example.com"})],
)
async def test_a_pending_card_with_no_quote_yet_still_gets_the_no_quote_404(
    async_client, db_session, monkeypatch, method, body
):
    project = await _pending_card(db_session)
    monkeypatch.setattr(aito_routes, "ensure_pushed", _no_worker)

    response = await async_client.request(method, f"/api/v1/aito/{project.id}/quote-email", json=body)

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "This project has no Zoho quote"


@pytest.mark.asyncio
async def test_a_read_only_caller_gets_the_pdf_without_pushing_the_card(
    async_client,
    db_session,
    monkeypatch,
    aito_tokens,  # noqa: F811
):
    """aito:read alone must not push a colleague's half-made edit: the PDF is served as last pushed."""
    project = await _pending_card(db_session, quote_id="E1", quote_number="DEV26-1")
    seen: list[int] = []
    monkeypatch.setattr(aito_routes, "ensure_pushed", _refusing(seen))

    async def pdf(db, estimate_id):
        return b"%PDF"

    monkeypatch.setattr(zoho_service, "get_estimate_pdf", pdf)

    response = await async_client.get(
        f"/api/v1/aito/{project.id}/quote.pdf", headers={"Authorization": f"Bearer {aito_tokens['read_only']}"}
    )

    assert response.status_code == 200, response.text
    assert seen == []
