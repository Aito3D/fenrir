"""File Manager delete paths keep rows and bytes consistent (audit 2026-11-28).

- A folder delete unlinks bytes only after its commit, so a failure leaves both.
- Bulk-deleting a folder removes the subtree's bytes, not just its rows.
- A zip entry that rolls back does not leave its new folder in the cache.
- Trashing a file keeps its tags, so a restore gets them back.
"""

import io
import zipfile

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.api.routes import library as library_routes
from backend.app.core.config import settings as app_settings
from backend.app.models.library import LibraryFile, LibraryFileTag, LibraryFolder, LibraryTag


@pytest.fixture
def isolated_storage(monkeypatch, tmp_path):
    monkeypatch.setattr(app_settings, "base_dir", tmp_path)
    monkeypatch.setattr(app_settings, "archive_dir", tmp_path / "archive")
    return tmp_path


async def _file_with_bytes(db_session, storage, name: str, folder_id: int | None) -> LibraryFile:
    files_dir = storage / "library" / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    (files_dir / f"{name}.3mf").write_bytes(b"model")
    (files_dir / f"{name}.png").write_bytes(b"thumb")
    row = LibraryFile(
        filename=f"{name}.3mf",
        file_path=f"library/files/{name}.3mf",
        thumbnail_path=f"library/files/{name}.png",
        file_type="3mf",
        file_size=5,
        folder_id=folder_id,
    )
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)
    return row


async def _folder(async_client: AsyncClient, name: str, parent_id: int | None = None) -> int:
    response = await async_client.post("/api/v1/library/folders", json={"name": name, "parent_id": parent_id})
    assert response.status_code == 200
    return response.json()["id"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_bulk_delete_of_a_folder_removes_the_subtree_bytes(
    async_client: AsyncClient, db_session, isolated_storage
):
    parent_id = await _folder(async_client, "Jigs")
    child_id = await _folder(async_client, "V2", parent_id)
    top = await _file_with_bytes(db_session, isolated_storage, "top", parent_id)
    nested = await _file_with_bytes(db_session, isolated_storage, "nested", child_id)

    response = await async_client.post("/api/v1/library/bulk-delete", json={"file_ids": [], "folder_ids": [parent_id]})

    assert response.status_code == 200
    for row in (top, nested):
        assert not (isolated_storage / row.file_path).exists()
        assert not (isolated_storage / row.thumbnail_path).exists()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_folder_delete_that_fails_before_commit_keeps_the_bytes(
    async_client: AsyncClient, db_session, isolated_storage, monkeypatch
):
    folder_id = await _folder(async_client, "Keep")
    row = await _file_with_bytes(db_session, isolated_storage, "kept", folder_id)

    async def boom(_db):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(library_routes, "prune_empty_library_tags", boom)
    try:
        response = await async_client.delete(f"/api/v1/library/folders/{folder_id}")
        assert response.status_code >= 500
    except RuntimeError:
        pass  # the test client may re-raise app errors

    assert (isolated_storage / row.file_path).exists()
    assert (isolated_storage / row.thumbnail_path).exists()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_zip_entry_rollback_does_not_reuse_its_discarded_folder(async_client: AsyncClient, db_session):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Models/bad?name.stl", "solid a")
        zf.writestr("Models/ok.stl", "solid b")

    response = await async_client.post(
        "/api/v1/library/files/extract-zip",
        files={"file": ("m.zip", buf.getvalue(), "application/zip")},
        params={"preserve_structure": "true"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["extracted"] == 1
    assert body["folders_created"] == 1
    folder_id = body["files"][0]["folder_id"]
    folder = (await db_session.execute(select(LibraryFolder).where(LibraryFolder.id == folder_id))).scalar_one()
    assert folder.name == "Models"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_trash_and_restore_keeps_the_file_tags(async_client: AsyncClient, db_session):
    row = LibraryFile(filename="tagged.3mf", file_path="library/files/tagged.3mf", file_type="3mf", file_size=1)
    db_session.add(row)
    await db_session.commit()
    file_id = row.id
    tag = await async_client.post("/api/v1/library/tags", json={"name": "client-x"})
    assert tag.status_code == 201
    tag_id = tag.json()["id"]
    assign = await async_client.post(
        "/api/v1/library/tags/bulk-assign", json={"file_ids": [file_id], "tag_ids": [tag_id], "action": "add"}
    )
    assert assign.status_code == 200

    assert (await async_client.delete(f"/api/v1/library/files/{file_id}")).status_code == 200
    assert (await async_client.post(f"/api/v1/library/trash/{file_id}/restore")).status_code == 200

    db_session.expire_all()
    assert (await db_session.execute(select(LibraryTag).where(LibraryTag.id == tag_id))).scalar_one_or_none()
    links = (await db_session.execute(select(LibraryFileTag).where(LibraryFileTag.file_id == file_id))).scalars().all()
    assert [link.tag_id for link in links] == [tag_id]
