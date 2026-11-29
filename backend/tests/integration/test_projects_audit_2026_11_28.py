"""Project page audit 2026-11-28: import caps and cleanup, cover replace, delete cleanup, timeline gate."""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from backend.app.api.routes.library import get_library_files_dir
from backend.app.api.routes.projects import get_project_attachments_dir
from backend.app.core.auth import generate_api_key
from backend.app.core.config import settings
from backend.app.models.api_key import APIKey
from backend.app.models.project import Project
from backend.app.models.project_event import ProjectEvent
from backend.app.models.settings import Settings
from backend.app.services import project_storage
from backend.tests.project_fixtures import projects_root_fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

root = projects_root_fixture(autouse=True, library=True, make_archive=True)

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000d49444154789c63f80f00000100010000000000000049454e44ae42"
    "6082"
)


async def _import(client: AsyncClient, name: str, data: bytes):
    return await client.post(
        "/api/v1/projects/import/file", files={"file": (name, io.BytesIO(data), "application/zip")}
    )


async def test_an_import_over_the_extract_cap_is_refused_and_leaves_nothing(
    async_client: AsyncClient, db_session, monkeypatch
):
    monkeypatch.setattr(settings, "library_max_zip_extract_bytes", 1000)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("project.json", json.dumps({"name": "Bomb", "linked_folders": [{"name": "Parts"}]}))
        zf.writestr("files/Parts/a.stl", b"x" * 600)  # each under the cap, together over it
        zf.writestr("files/Parts/b.stl", b"x" * 600)
    files_dir = get_library_files_dir()
    before = set(files_dir.iterdir())

    response = await _import(async_client, "bomb.zip", buffer.getvalue())

    assert response.status_code == 413, response.text
    assert set(files_dir.iterdir()) == before
    assert (await db_session.execute(select(func.count()).select_from(Project))).scalar_one() == 0


@pytest.mark.parametrize(
    "body", [b"[1, 2]", b'{"name": "X", "bom_items": [5]}', b'{"name": "X", "target_count": "many"}']
)
async def test_a_malformed_import_json_is_a_400(async_client: AsyncClient, body):
    response = await _import(async_client, "p.json", body)
    assert response.status_code == 400, response.text


async def test_an_oversized_cover_is_refused_and_the_old_one_kept(async_client: AsyncClient, db_session, monkeypatch):
    from backend.app.api.routes import projects as projects_routes

    project = Project(name="Cover")
    db_session.add(project)
    await db_session.commit()
    url = f"/api/v1/projects/{project.id}/cover-image"
    first = await async_client.post(url, files={"file": ("a.png", PNG, "image/png")})
    assert first.status_code == 200, first.text

    monkeypatch.setattr(projects_routes, "COVER_IMAGE_MAX_BYTES", len(PNG))
    second = await async_client.post(url, files={"file": ("b.png", PNG + b"x", "image/png")})

    assert second.status_code == 413, second.text
    attachments = get_project_attachments_dir(project.id)
    assert [p.name for p in attachments.iterdir()] == [first.json()["filename"]]


async def test_deleting_a_project_removes_its_folders(async_client: AsyncClient):
    project = (await async_client.post("/api/v1/projects/", json={"name": "Gone"})).json()
    cover = await async_client.post(
        f"/api/v1/projects/{project['id']}/cover-image", files={"file": ("a.png", PNG, "image/png")}
    )
    assert cover.status_code == 200, cover.text
    stored = (await async_client.get(f"/api/v1/projects/{project['id']}")).json()
    assert stored["code"]
    # The storage dir as the file service names it, with something in its trash.
    from backend.app.core.database import async_session

    async with async_session() as db:
        row = await db.get(Project, project["id"])
        storage = project_storage.resolve_in_projects(row.storage_dir)
    (storage / project_storage.TRASH_DIRNAME).mkdir(parents=True)
    (storage / project_storage.TRASH_DIRNAME / "old.3mf").write_bytes(b"x")

    response = await async_client.delete(f"/api/v1/projects/{project['id']}")

    assert response.status_code == 200, response.text
    assert not storage.exists()
    assert not get_project_attachments_dir(project["id"]).parent.exists()


async def test_an_ownerless_api_key_does_not_see_order_events(async_client: AsyncClient, db_session):
    project = Project(name="Traced")
    db_session.add(project)
    await db_session.flush()
    db_session.add_all(
        [
            ProjectEvent(project_id=project.id, kind="task.project_linked", detail={"order_id": 7}),
            ProjectEvent(project_id=project.id, kind="project.revision_added", subject_label="Pièce R1"),
        ]
    )
    db_session.add(Settings(key="auth_enabled", value="true"))
    full_key, key_hash, key_prefix = generate_api_key()
    db_session.add(
        APIKey(name="no-owner", key_hash=key_hash, key_prefix=key_prefix, enabled=True, can_read_status=True)
    )
    await db_session.commit()

    response = await async_client.get(f"/api/v1/projects/{project.id}/timeline", headers={"X-API-Key": full_key})

    assert response.status_code == 200, response.text
    kinds = {event["event_type"] for event in response.json()}
    assert "project.revision_added" in kinds
    assert "task.project_linked" not in kinds
