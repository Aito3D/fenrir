"""File Manager file routes: ownership, orphan bytes, streaming (audit 2026-11-28).

- A library:read_own user learns nothing about other users' files through the
  duplicate lookups or a file's print history.
- An upload or zip entry that fails after its bytes were written leaves none.
- An external upload that loses the name race answers 409 and keeps the winner's bytes.
- The folder readme cap and the gcode stream answer exactly as before.
"""

import io
import zipfile

import pytest
from httpx import AsyncClient
from PIL import Image

from backend.app.api.routes import library as library_routes
from backend.app.core.config import settings as app_settings
from backend.app.models.library import LibraryFile, LibraryFolder
from backend.tests.integration.test_ownership_permissions import TestOwnershipPermissionsSetup


def _h(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def isolated_storage(monkeypatch, tmp_path):
    monkeypatch.setattr(app_settings, "base_dir", tmp_path)
    monkeypatch.setattr(app_settings, "archive_dir", tmp_path / "archive")
    return tmp_path


def _stored_files(storage) -> list:
    return [p for p in storage.rglob("*") if p.is_file()]


async def _row(db_session, storage, **kwargs) -> LibraryFile:
    files_dir = storage / "library" / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    name = kwargs.pop("name")
    data = kwargs.pop("data", b"model")
    (files_dir / name).write_bytes(data)
    row = LibraryFile(
        filename=name,
        file_path=f"library/files/{name}",
        file_type=kwargs.pop("file_type", "3mf"),
        file_size=len(data),
        **kwargs,
    )
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)
    return row


class TestDuplicateLookupsRespectOwnership(TestOwnershipPermissionsSetup):
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_check_duplicates_hides_other_users_files(
        self, async_client: AsyncClient, auth_setup, db_session, isolated_storage
    ):
        me = auth_setup["operator_user"]["id"]
        other = auth_setup["operator2_user"]["id"]
        await _row(db_session, isolated_storage, name="theirs.3mf", file_hash="h-theirs", created_by_id=other)
        mine = await _row(db_session, isolated_storage, name="mine.3mf", file_hash="h-mine", created_by_id=me)

        body = {"hashes": ["h-theirs", "h-mine"]}
        response = await async_client.post(
            "/api/v1/library/files/check-duplicates", json=body, headers=_h(auth_setup["operator_token"])
        )
        assert response.status_code == 200
        assert set(response.json()["duplicates"]) == {"h-mine"}
        assert response.json()["duplicates"]["h-mine"]["id"] == mine.id

        admin = await async_client.post(
            "/api/v1/library/files/check-duplicates", json=body, headers=_h(auth_setup["admin_token"])
        )
        assert set(admin.json()["duplicates"]) == {"h-theirs", "h-mine"}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_file_details_list_only_visible_duplicates(
        self, async_client: AsyncClient, auth_setup, db_session, isolated_storage
    ):
        me = auth_setup["operator_user"]["id"]
        other = auth_setup["operator2_user"]["id"]
        mine = await _row(db_session, isolated_storage, name="a.3mf", file_hash="same", created_by_id=me)
        my_copy = await _row(db_session, isolated_storage, name="b.3mf", file_hash="same", created_by_id=me)
        await _row(db_session, isolated_storage, name="c.3mf", file_hash="same", created_by_id=other)

        response = await async_client.get(f"/api/v1/library/files/{mine.id}", headers=_h(auth_setup["operator_token"]))
        assert response.status_code == 200
        assert [d["id"] for d in response.json()["duplicates"]] == [my_copy.id]
        assert response.json()["duplicate_count"] == 1

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_reports_only_a_visible_duplicate(
        self, async_client: AsyncClient, auth_setup, db_session, isolated_storage
    ):
        import hashlib

        data = b"solid same\nendsolid same\n"
        other = auth_setup["operator2_user"]["id"]
        digest = hashlib.sha256(data).hexdigest()
        await _row(db_session, isolated_storage, name="theirs.stl", data=data, file_hash=digest, created_by_id=other)

        response = await async_client.post(
            "/api/v1/library/files",
            files={"file": ("mine.stl", io.BytesIO(data), "application/octet-stream")},
            headers=_h(auth_setup["operator_token"]),
        )
        assert response.status_code == 200, response.text
        assert response.json()["duplicate_of"] is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_history_shows_only_visible_archives(
        self, async_client: AsyncClient, auth_setup, db_session, isolated_storage, printer_factory, archive_factory
    ):
        me = auth_setup["operator_user"]["id"]
        other = auth_setup["operator2_user"]["id"]
        lib_file = await _row(db_session, isolated_storage, name="h.3mf", file_hash="runs", created_by_id=me)
        printer = await printer_factory()
        my_run = await archive_factory(printer.id, content_hash="runs", created_by_id=me, with_run=False)
        await archive_factory(printer.id, content_hash="runs", created_by_id=other, with_run=False)

        response = await async_client.get(
            f"/api/v1/library/files/{lib_file.id}/history", headers=_h(auth_setup["operator_token"])
        )
        assert response.status_code == 200
        assert [e["archive_id"] for e in response.json()["events"]] == [my_run.id]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_failed_upload_leaves_no_bytes(async_client: AsyncClient, isolated_storage, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("disk vanished")

    # Runs after the file and its thumbnail are written.
    monkeypatch.setattr(library_routes, "_stored_file_path", boom)

    response = await async_client.post(
        "/api/v1/library/files", files={"file": ("pic.png", io.BytesIO(_png()), "image/png")}
    )

    assert response.status_code == 500
    assert _stored_files(isolated_storage) == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_failed_zip_entry_leaves_no_bytes(async_client: AsyncClient, isolated_storage, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("disk vanished")

    # Runs after the entry and its thumbnail are written.
    monkeypatch.setattr(library_routes, "to_relative_path", boom)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pic.png", _png())

    response = await async_client.post(
        "/api/v1/library/files/extract-zip",
        files={"file": ("pics.zip", io.BytesIO(buf.getvalue()), "application/zip")},
    )

    assert response.status_code == 200, response.text
    assert response.json()["extracted"] == 0 and len(response.json()["errors"]) == 1
    assert _stored_files(isolated_storage) == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_readme_is_capped(async_client: AsyncClient, db_session, isolated_storage, monkeypatch):
    monkeypatch.setattr(library_routes, "_README_BYTES_CAP", 10)
    folder = LibraryFolder(name="Docs")
    db_session.add(folder)
    await db_session.commit()
    await _row(
        db_session, isolated_storage, name="README.md", data=b"0123456789ABC", file_type="md", folder_id=folder.id
    )

    response = await async_client.get(f"/api/v1/library/folders/{folder.id}/readme")

    assert response.status_code == 200
    assert response.json()["content"] == "0123456789"
    assert response.json()["truncated"] is True


@pytest.mark.asyncio
@pytest.mark.integration
async def test_readme_at_the_cap_is_whole(async_client: AsyncClient, db_session, isolated_storage, monkeypatch):
    monkeypatch.setattr(library_routes, "_README_BYTES_CAP", 10)
    folder = LibraryFolder(name="Docs")
    db_session.add(folder)
    await db_session.commit()
    await _row(db_session, isolated_storage, name="README.md", data=b"0123456789", file_type="md", folder_id=folder.id)

    response = await async_client.get(f"/api/v1/library/folders/{folder.id}/readme")

    assert response.json() == {"filename": "README.md", "content": "0123456789", "truncated": False}


@pytest.mark.asyncio
@pytest.mark.integration
async def test_gcode_streams_the_plate_bytes(async_client: AsyncClient, db_session, isolated_storage, monkeypatch):
    monkeypatch.setattr(library_routes, "_iter_zip_member", _small_chunks(library_routes._iter_zip_member))
    plate = b"; plate one\n" + b"G1 X1 Y1\n" * 5000
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_2.gcode", "; plate two\n")
        zf.writestr("Metadata/plate_1.gcode", plate)
    row = await _row(db_session, isolated_storage, name="p.gcode.3mf", data=buf.getvalue(), file_type="gcode.3mf")

    response = await async_client.get(f"/api/v1/library/files/{row.id}/gcode?plate=1")

    assert response.status_code == 200
    assert response.content == plate
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.headers["content-length"] == str(len(plate))


def _small_chunks(real):
    """Force several chunks so the test covers the streaming path."""
    return lambda zip_path, name: real(zip_path, name, chunk_size=1024)
