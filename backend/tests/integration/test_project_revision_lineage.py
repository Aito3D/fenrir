"""GET /projects/revisions/{id}/lineage (spec §8): up, down, prints, deliveries."""

from functools import partial

import pytest
from httpx import AsyncClient

from backend.app.models.archive import PrintArchive
from backend.tests.project_fixtures import api_project, make_order, make_task, projects_root_fixture, threemf_bytes

root = projects_root_fixture(autouse=True)

_order = partial(make_order, commit=True)
_task = partial(make_task, commit=True)


async def _revision(client, project_id, name, derived_from_id=None):
    item = (
        await client.post(f"/api/v1/projects/{project_id}/items", json={"section": "impression", "name": name})
    ).json()
    response = await client.post(
        f"/api/v1/projects/items/{item['id']}/revisions",
        files=[("files", ("p.3mf", threemf_bytes(), "application/octet-stream"))],
    )
    assert response.status_code == 201, response.text
    revision_id = response.json()["revision"]["id"]
    if derived_from_id is not None:
        patched = await client.patch(
            f"/api/v1/projects/revisions/{revision_id}", json={"derived_from_id": derived_from_id}
        )
        assert patched.status_code == 200, patched.text
    return revision_id


@pytest.mark.asyncio
@pytest.mark.integration
async def test_lineage_up_down_prints_and_deliveries(async_client: AsyncClient, db_session):
    project = await api_project(async_client, check=False)
    root_id = await _revision(async_client, project["id"], "Scan")
    middle_id = await _revision(async_client, project["id"], "Modèle", root_id)
    leaf_id = await _revision(async_client, project["id"], "Plaque", middle_id)
    order = await _order(db_session)
    task = await _task(db_session, order)
    await async_client.put(f"/api/v1/aito/tasks/{task.id}/project", json={"project_id": project["id"]})
    await async_client.put(f"/api/v1/aito/tasks/{task.id}/deliveries", json={"revision_ids": [middle_id]})
    db_session.add_all(
        [
            PrintArchive(filename="a.3mf", file_path="a.3mf", file_size=1, status="completed", revision_id=middle_id),
            PrintArchive(filename="b.3mf", file_path="b.3mf", file_size=1, status="failed", revision_id=leaf_id),
        ]
    )
    await db_session.commit()

    lineage = (await async_client.get(f"/api/v1/projects/revisions/{middle_id}/lineage")).json()

    assert lineage["revision"]["id"] == middle_id
    assert [r["id"] for r in lineage["up"]] == [root_id]
    assert [r["id"] for r in lineage["down"]] == [leaf_id]
    assert [(p["print_name"], p["status"]) for p in lineage["prints"]] == [("a.3mf", "completed")]
    assert lineage["deliveries"] == [
        {"task_id": task.id, "task_title": task.title, "order_id": order.id, "client_name": order.client_name}
    ]

    leaf = (await async_client.get(f"/api/v1/projects/revisions/{leaf_id}/lineage")).json()
    assert [r["id"] for r in leaf["up"]] == [middle_id, root_id]
    assert leaf["down"] == [] and leaf["deliveries"] == []

    assert (await async_client.get("/api/v1/projects/revisions/987654/lineage")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.integration
async def test_lineage_hides_deliveries_from_an_ownerless_api_key(async_client: AsyncClient, db_session):
    """aito:read is API-key-denied: a key (here ownerless, every scope) sees prints but never deliveries."""
    from backend.app.core.auth import generate_api_key
    from backend.app.models.api_key import APIKey
    from backend.app.models.settings import Settings

    project = await api_project(async_client, check=False)
    revision_id = await _revision(async_client, project["id"], "Modèle")
    order = await _order(db_session)
    task = await _task(db_session, order)
    await async_client.put(f"/api/v1/aito/tasks/{task.id}/project", json={"project_id": project["id"]})
    await async_client.put(f"/api/v1/aito/tasks/{task.id}/deliveries", json={"revision_ids": [revision_id]})
    assert (await async_client.get(f"/api/v1/projects/revisions/{revision_id}/lineage")).json()["deliveries"]

    full_key, key_hash, key_prefix = generate_api_key()
    scopes = {c.name: True for c in APIKey.__table__.columns if c.name.startswith("can_")}
    db_session.add(APIKey(name="lineage", key_hash=key_hash, key_prefix=key_prefix, enabled=True, **scopes))
    db_session.add(Settings(key="auth_enabled", value="true"))
    await db_session.commit()

    response = await async_client.get(
        f"/api/v1/projects/revisions/{revision_id}/lineage", headers={"X-API-Key": full_key}
    )
    assert response.status_code == 200, response.text
    assert response.json()["deliveries"] == []
