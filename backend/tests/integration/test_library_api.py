"""Integration tests for Library API endpoints."""

import asyncio
import contextlib
import io
import tempfile
import threading
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.core.config import settings as app_settings
from backend.app.models.print_queue import PrintQueueItem


async def _read_queue_item(db_session, item_id: int) -> PrintQueueItem:
    """Re-read a queue row the route just committed through its own session."""
    db_session.expire_all()
    return (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()


class TestLibraryFoldersAPI:
    """Integration tests for library folders endpoints."""

    @pytest.fixture
    async def folder_factory(self, db_session):
        """Factory to create test folders."""
        _counter = [0]

        async def _create_folder(**kwargs):
            from backend.app.models.library import LibraryFolder

            _counter[0] += 1
            counter = _counter[0]

            defaults = {
                "name": f"Test Folder {counter}",
            }
            defaults.update(kwargs)

            folder = LibraryFolder(**defaults)
            db_session.add(folder)
            await db_session.commit()
            await db_session.refresh(folder)
            return folder

        return _create_folder

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_folders_empty(self, async_client: AsyncClient, db_session):
        """Verify empty folder list returns empty array."""
        response = await async_client.get("/api/v1/library/folders")
        assert response.status_code == 200
        assert response.json() == []

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_folder_tree_exposes_latest_activity_at_from_files(
        self, async_client: AsyncClient, folder_factory, db_session
    ):
        """#1770: folder list returns latest_activity_at = MAX(folder.updated_at,
        MAX(immediate-child file.updated_at)) so the frontend can sort by
        recent activity. Adding a file with a later updated_at must bubble it.
        """
        from datetime import datetime, timedelta

        from backend.app.models.library import LibraryFile

        folder = await folder_factory(name="Active Folder")
        # File whose updated_at is well after the folder's. Activity should
        # surface this timestamp, not the folder's stale one.
        future = datetime.utcnow() + timedelta(hours=24)
        db_session.add(
            LibraryFile(
                folder_id=folder.id,
                filename="model.3mf",
                file_path="library/model.3mf",
                file_type="3mf",
                file_size=123,
                updated_at=future,
            )
        )
        await db_session.commit()

        response = await async_client.get("/api/v1/library/folders")
        assert response.status_code == 200
        items = response.json()
        assert len(items) == 1
        item = items[0]
        assert item["id"] == folder.id
        assert item["latest_activity_at"] is not None
        # latest_activity_at should be at least the future stamp we set.
        assert item["latest_activity_at"] >= future.isoformat()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_folder_tree_latest_activity_at_falls_back_to_folder_updated_at(
        self, async_client: AsyncClient, folder_factory, db_session
    ):
        """#1770: a folder with no files reports its own updated_at, not null —
        otherwise the activity sort would dump every empty folder to one end."""
        await folder_factory(name="Empty Folder")
        response = await async_client.get("/api/v1/library/folders")
        assert response.status_code == 200
        items = response.json()
        assert len(items) == 1
        item = items[0]
        # latest_activity_at == folder.updated_at when there are no files
        assert item["latest_activity_at"] is not None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_folder(self, async_client: AsyncClient, db_session):
        """Verify folder can be created."""
        data = {"name": "New Folder"}
        response = await async_client.post("/api/v1/library/folders", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["name"] == "New Folder"
        assert result["id"] is not None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_nested_folder(self, async_client: AsyncClient, folder_factory, db_session):
        """Verify nested folder can be created."""
        parent = await folder_factory(name="Parent")
        data = {"name": "Child", "parent_id": parent.id}
        response = await async_client.post("/api/v1/library/folders", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["name"] == "Child"
        assert result["parent_id"] == parent.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_folder(self, async_client: AsyncClient, folder_factory, db_session):
        """Verify single folder can be retrieved."""
        folder = await folder_factory(name="Test Folder")
        response = await async_client.get(f"/api/v1/library/folders/{folder.id}")
        assert response.status_code == 200
        result = response.json()
        assert result["id"] == folder.id
        assert result["name"] == "Test Folder"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_folder_not_found(self, async_client: AsyncClient, db_session):
        """Verify 404 for non-existent folder."""
        response = await async_client.get("/api/v1/library/folders/9999")
        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_update_folder(self, async_client: AsyncClient, folder_factory, db_session):
        """Verify folder can be updated."""
        folder = await folder_factory(name="Old Name")
        data = {"name": "New Name"}
        response = await async_client.put(f"/api/v1/library/folders/{folder.id}", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["name"] == "New Name"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_move_folder_into_another_folder(self, async_client: AsyncClient, folder_factory, db_session):
        """A folder moves under another folder with parent_id (#3305)."""
        projects = await folder_factory(name="Projects")
        archive = await folder_factory(name="Archive")
        response = await async_client.put(f"/api/v1/library/folders/{archive.id}", json={"parent_id": projects.id})
        assert response.status_code == 200
        assert response.json()["parent_id"] == projects.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_move_folder_to_root(self, async_client: AsyncClient, folder_factory, db_session):
        """parent_id 0 lifts a nested folder to the top level (#3305)."""
        projects = await folder_factory(name="Projects")
        nested = await folder_factory(name="Nested", parent_id=projects.id)
        response = await async_client.put(f"/api/v1/library/folders/{nested.id}", json={"parent_id": 0})
        assert response.status_code == 200
        assert response.json()["parent_id"] is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_move_folder_into_missing_parent_is_404(self, async_client: AsyncClient, folder_factory, db_session):
        """A parent_id that does not exist is refused before anything changes (#3305)."""
        folder = await folder_factory(name="Projects")
        response = await async_client.put(f"/api/v1/library/folders/{folder.id}", json={"parent_id": 9999})
        assert response.status_code == 404
        assert response.json()["detail"] == "Parent folder not found"
        await db_session.refresh(folder)
        assert folder.parent_id is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_move_external_folder_is_refused(self, async_client: AsyncClient, folder_factory, db_session):
        """An external folder mirrors a path on disk and cannot be moved (#3305)."""
        target = await folder_factory(name="Projects")
        external = await folder_factory(name="Mount", is_external=True, external_path="/data/mount")
        for parent_id in (target.id, 0):
            response = await async_client.put(f"/api/v1/library/folders/{external.id}", json={"parent_id": parent_id})
            if parent_id == 0:
                # Already at the root: not a move, so it goes through.
                assert response.status_code == 200
            else:
                assert response.status_code == 400
                assert response.json()["detail"] == "External folders cannot be moved"
        await db_session.refresh(external)
        assert external.parent_id is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_move_folder_into_external_folder_is_refused(
        self, async_client: AsyncClient, folder_factory, db_session
    ):
        """Nothing can be moved into an external folder (#3305)."""
        external = await folder_factory(name="Mount", is_external=True, external_path="/data/mount")
        folder = await folder_factory(name="Projects")
        response = await async_client.put(f"/api/v1/library/folders/{folder.id}", json={"parent_id": external.id})
        assert response.status_code == 400
        assert response.json()["detail"] == "Cannot move a folder into an external folder"
        await db_session.refresh(folder)
        assert folder.parent_id is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_folder(self, async_client: AsyncClient, folder_factory, db_session):
        """Verify folder can be deleted."""
        folder = await folder_factory()
        response = await async_client.delete(f"/api/v1/library/folders/{folder.id}")
        assert response.status_code == 200
        result = response.json()
        assert result.get("message") or result.get("success", True)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_folder_removes_managed_files_from_disk(
        self, async_client: AsyncClient, folder_factory, db_session, monkeypatch, tmp_path
    ):
        """#T-142: delete_folder() must resolve the DB-stored, base_dir-relative
        file_path/thumbnail_path to an absolute path before unlinking, exactly
        like delete_file()/the trash sweeper do. Managed files are stored
        relative to settings.base_dir (see _stored_file_path), which is NOT
        necessarily the same as the process CWD -- os.path.exists()/os.remove()
        on the raw relative path would silently no-op against the wrong
        directory, leaking the bytes forever. Pin base_dir to an isolated
        tmp_path (distinct from the pytest-invocation CWD) so the test always
        creates the CWD-differs condition needed to catch that regression,
        rather than relying on whatever directory the suite happened to be
        launched from.
        """
        import os

        from sqlalchemy import select

        from backend.app.core.config import settings as app_settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(app_settings, "base_dir", tmp_path)
        assert os.getcwd() != str(app_settings.base_dir), (
            "test relies on CWD differing from base_dir to catch relative-path bugs"
        )

        folder = await folder_factory()

        rel_file_path = "archive/library/files/t142_managed.3mf"
        rel_thumb_path = "archive/library/thumbnails/t142_managed.png"
        abs_file_path = Path(app_settings.base_dir) / rel_file_path
        abs_thumb_path = Path(app_settings.base_dir) / rel_thumb_path
        abs_file_path.parent.mkdir(parents=True, exist_ok=True)
        abs_thumb_path.parent.mkdir(parents=True, exist_ok=True)
        abs_file_path.write_bytes(b"fake3mf")
        abs_thumb_path.write_bytes(b"fakepng")

        lib_file = LibraryFile(
            filename="t142_managed.3mf",
            file_path=rel_file_path,
            thumbnail_path=rel_thumb_path,
            file_type="3mf",
            file_size=7,
            folder_id=folder.id,
        )
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)

        response = await async_client.delete(f"/api/v1/library/folders/{folder.id}")
        assert response.status_code == 200

        # The bug: without resolving to an absolute path, both files (and the
        # DB row, via cascade) were "deleted" but the bytes stayed on disk.
        assert not abs_file_path.exists()
        assert not abs_thumb_path.exists()

        result = await db_session.execute(select(LibraryFile).where(LibraryFile.id == lib_file.id))
        assert result.scalar_one_or_none() is None


class TestLibraryFilesAPI:
    """Integration tests for library files endpoints."""

    @pytest.fixture
    async def folder_factory(self, db_session):
        """Factory to create test folders."""
        _counter = [0]

        async def _create_folder(**kwargs):
            from backend.app.models.library import LibraryFolder

            _counter[0] += 1
            counter = _counter[0]

            defaults = {"name": f"Test Folder {counter}"}
            defaults.update(kwargs)

            folder = LibraryFolder(**defaults)
            db_session.add(folder)
            await db_session.commit()
            await db_session.refresh(folder)
            return folder

        return _create_folder

    @pytest.fixture
    async def file_factory(self, db_session):
        """Factory to create test files."""
        _counter = [0]

        async def _create_file(**kwargs):
            from backend.app.models.library import LibraryFile

            _counter[0] += 1
            counter = _counter[0]

            defaults = {
                "filename": f"test_file_{counter}.3mf",
                "file_path": f"/test/path/test_file_{counter}.3mf",
                "file_size": 1024,
                "file_type": "3mf",
            }
            defaults.update(kwargs)

            lib_file = LibraryFile(**defaults)
            db_session.add(lib_file)
            await db_session.commit()
            await db_session.refresh(lib_file)
            return lib_file

        return _create_file

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_empty(self, async_client: AsyncClient, db_session):
        """Verify empty file list returns empty array."""
        response = await async_client.get("/api/v1/library/files")
        assert response.status_code == 200
        assert response.json() == []

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_in_folder(self, async_client: AsyncClient, folder_factory, file_factory, db_session):
        """Verify files can be filtered by folder."""
        folder = await folder_factory()
        file1 = await file_factory(folder_id=folder.id)
        await file_factory()  # File in root (no folder)

        response = await async_client.get(f"/api/v1/library/files?folder_id={folder.id}")
        assert response.status_code == 200
        result = response.json()
        assert len(result) == 1
        assert result[0]["id"] == file1.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_by_project_id(self, async_client: AsyncClient, folder_factory, file_factory, db_session):
        """#932: project_id filter returns files across all folders linked to the project.

        Replaces the prior N+1 pattern where the frontend fired one request per
        linked folder. A single JOIN query must return every file in folders whose
        project_id matches, while excluding files from unlinked folders.
        """
        from backend.app.models.project import Project

        project = Project(name="Test Project for Files", color="#00ff00")
        db_session.add(project)
        await db_session.commit()
        await db_session.refresh(project)

        folder_a = await folder_factory(name="Folder A", project_id=project.id)
        folder_b = await folder_factory(name="Folder B", project_id=project.id)
        other_folder = await folder_factory(name="Unlinked")

        linked_a = await file_factory(folder_id=folder_a.id, filename="a.3mf")
        linked_b = await file_factory(folder_id=folder_b.id, filename="b.3mf")
        await file_factory(folder_id=other_folder.id, filename="unlinked.3mf")
        await file_factory(filename="root.3mf")  # no folder → not part of any project

        response = await async_client.get(f"/api/v1/library/files?project_id={project.id}")
        assert response.status_code == 200
        result = response.json()
        ids = {f["id"] for f in result}
        assert ids == {linked_a.id, linked_b.id}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_folder_id_takes_precedence_over_project_id(
        self, async_client: AsyncClient, folder_factory, file_factory, db_session
    ):
        """When both folder_id and project_id are passed, folder_id wins.

        Documented precedence in list_files(): folder_id > project_id > include_root.
        This guards the behavior so a future refactor can't silently flip it.
        """
        from backend.app.models.project import Project

        project = Project(name="Precedence Project")
        db_session.add(project)
        await db_session.commit()
        await db_session.refresh(project)

        folder_linked = await folder_factory(name="Linked", project_id=project.id)
        folder_other = await folder_factory(name="Other")

        await file_factory(folder_id=folder_linked.id, filename="linked.3mf")
        other_file = await file_factory(folder_id=folder_other.id, filename="other.3mf")

        # folder_id points at a folder that is NOT in the project — must return
        # that folder's contents and ignore project_id entirely.
        response = await async_client.get(f"/api/v1/library/files?folder_id={folder_other.id}&project_id={project.id}")
        assert response.status_code == 200
        result = response.json()
        assert len(result) == 1
        assert result[0]["id"] == other_file.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize("direction", ["into", "out of"])
    async def test_an_edit_does_not_move_a_file_across_the_external_boundary(
        self, async_client: AsyncClient, folder_factory, file_factory, db_session, direction
    ):
        """F8: the edit route only changed folder_id -- no byte move, no
        read-only check -- so the file showed in a folder its bytes are not
        in. Such a move goes through POST /library/files/move."""
        internal = await folder_factory(name="Mine")
        nas = await folder_factory(name="NAS", is_external=True, external_path="/mnt/nas")
        if direction == "into":
            file = await file_factory(folder_id=internal.id, filename="a.3mf", is_external=False)
            target = nas.id
        else:
            file = await file_factory(folder_id=nas.id, filename="a.3mf", is_external=True)
            target = internal.id

        response = await async_client.put(f"/api/v1/library/files/{file.id}", json={"folder_id": target})

        assert response.status_code == 400
        assert "/library/files/move" in response.json()["detail"]
        await db_session.refresh(file)
        assert file.folder_id != target

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_an_external_file_sent_with_its_own_folder_is_no_move(
        self, async_client: AsyncClient, folder_factory, file_factory
    ):
        nas = await folder_factory(name="NAS", is_external=True, external_path="/mnt/nas")
        file = await file_factory(folder_id=nas.id, filename="a.3mf", is_external=True)

        response = await async_client.put(
            f"/api/v1/library/files/{file.id}", json={"folder_id": nas.id, "notes": "kept"}
        )

        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_an_edit_still_moves_a_file_between_its_own_folders(
        self, async_client: AsyncClient, folder_factory, file_factory, db_session
    ):
        first = await folder_factory(name="One")
        second = await folder_factory(name="Two")
        file = await file_factory(folder_id=first.id, filename="a.3mf", is_external=False)

        response = await async_client.put(f"/api/v1/library/files/{file.id}", json={"folder_id": second.id})

        assert response.status_code == 200
        await db_session.refresh(file)
        assert file.folder_id == second.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_internal_only(self, async_client: AsyncClient, folder_factory, file_factory, db_session):
        """#1621: `internal_only=true` restricts the listing to files in managed
        storage (`is_external=False`) so a linked NAS with hundreds of files
        doesn't drown the user's own uploads in the "All Files" sidebar view."""
        internal_folder = await folder_factory(name="My uploads")
        external_folder = await folder_factory(name="NAS", is_external=True, external_path="/mnt/nas")

        internal_file = await file_factory(folder_id=internal_folder.id, filename="mine.3mf", is_external=False)
        await file_factory(folder_id=external_folder.id, filename="nas.3mf", is_external=True)
        root_file = await file_factory(filename="root.3mf", is_external=False)  # Root-uploaded is always internal.

        response = await async_client.get("/api/v1/library/files?include_root=false&internal_only=true")
        assert response.status_code == 200
        ids = {f["id"] for f in response.json()}
        assert ids == {internal_file.id, root_file.id}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_external_only(self, async_client: AsyncClient, folder_factory, file_factory, db_session):
        """#1621 symmetric: `external_only=true` returns the combined view
        across every linked external folder so users with several mounts can
        see all external content in one place without clicking each folder."""
        internal_folder = await folder_factory(name="My uploads")
        nas_a = await folder_factory(name="NAS A", is_external=True, external_path="/mnt/a")
        nas_b = await folder_factory(name="NAS B", is_external=True, external_path="/mnt/b")

        await file_factory(folder_id=internal_folder.id, filename="mine.3mf", is_external=False)
        ext_a = await file_factory(folder_id=nas_a.id, filename="a.3mf", is_external=True)
        ext_b = await file_factory(folder_id=nas_b.id, filename="b.3mf", is_external=True)

        response = await async_client.get("/api/v1/library/files?include_root=false&external_only=true")
        assert response.status_code == 200
        ids = {f["id"] for f in response.json()}
        assert ids == {ext_a.id, ext_b.id}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_internal_and_external_mutually_exclusive(self, async_client: AsyncClient, db_session):
        """Both flags together is a caller bug — fail loud (400) rather than
        silently picking one, so a frontend regression is caught immediately."""
        response = await async_client.get("/api/v1/library/files?internal_only=true&external_only=true")
        assert response.status_code == 400
        assert "mutually exclusive" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_file(self, async_client: AsyncClient, file_factory, db_session):
        """Verify single file can be retrieved."""
        lib_file = await file_factory(filename="test.3mf")
        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}")
        assert response.status_code == 200
        result = response.json()
        assert result["id"] == lib_file.id
        assert result["filename"] == "test.3mf"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_file_not_found(self, async_client: AsyncClient, db_session):
        """Verify 404 for non-existent file."""
        response = await async_client.get("/api/v1/library/files/9999")
        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_file(self, async_client: AsyncClient, file_factory, db_session):
        """Verify file can be deleted."""
        lib_file = await file_factory()
        response = await async_client.delete(f"/api/v1/library/files/{lib_file.id}")
        assert response.status_code == 200
        result = response.json()
        assert result.get("message") or result.get("success", True)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_rename_file(self, async_client: AsyncClient, file_factory, db_session):
        """Verify file can be renamed."""
        lib_file = await file_factory(filename="old_name.3mf")
        data = {"filename": "new_name.3mf"}
        response = await async_client.put(f"/api/v1/library/files/{lib_file.id}", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["filename"] == "new_name.3mf"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_rename_file_invalid_path_separator(self, async_client: AsyncClient, file_factory, db_session):
        """Verify file rename fails with a forward slash (FAT32-illegal, #1540)."""
        lib_file = await file_factory(filename="test.3mf")
        data = {"filename": "path/to/file.3mf"}
        response = await async_client.put(f"/api/v1/library/files/{lib_file.id}", json=data)
        assert response.status_code == 400
        assert "invalid character" in response.json()["detail"].lower()
        assert "/" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_rename_file_invalid_backslash(self, async_client: AsyncClient, file_factory, db_session):
        """Verify file rename fails with a backslash (FAT32-illegal, #1540)."""
        lib_file = await file_factory(filename="test.3mf")
        data = {"filename": "path\\to\\file.3mf"}
        response = await async_client.put(f"/api/v1/library/files/{lib_file.id}", json=data)
        assert response.status_code == 400
        assert "invalid character" in response.json()["detail"].lower()
        assert "\\" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_stats(self, async_client: AsyncClient, folder_factory, file_factory, db_session):
        """Verify library stats endpoint returns counts."""
        await folder_factory()
        await folder_factory()
        await file_factory()

        response = await async_client.get("/api/v1/library/stats")
        assert response.status_code == 200
        result = response.json()
        assert result["total_folders"] == 2
        assert result["total_files"] == 1

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_file_list_includes_user_tracking_fields(self, async_client: AsyncClient, file_factory, db_session):
        """Verify file list response includes user tracking fields (Issue #206)."""
        lib_file = await file_factory(filename="test.3mf")
        response = await async_client.get("/api/v1/library/files?include_root=false")
        assert response.status_code == 200
        result = response.json()
        assert len(result) >= 1
        # Find our test file
        test_file = next((f for f in result if f["id"] == lib_file.id), None)
        assert test_file is not None
        # User tracking fields should be present (even if null)
        assert "created_by_id" in test_file
        assert "created_by_username" in test_file

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_file_detail_includes_user_tracking_fields(self, async_client: AsyncClient, file_factory, db_session):
        """Verify file detail response includes user tracking fields (Issue #206)."""
        lib_file = await file_factory(filename="test_detail.3mf")
        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}")
        assert response.status_code == 200
        result = response.json()
        # User tracking fields should be present (even if null)
        assert "created_by_id" in result
        assert "created_by_username" in result

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_file_with_user_tracking(self, async_client: AsyncClient, db_session):
        """Verify file created with user shows username in response (Issue #206)."""
        from backend.app.models.library import LibraryFile
        from backend.app.models.user import User

        # Create a test user
        user = User(username="testuploader", password_hash="fakehash", role="user")
        db_session.add(user)
        await db_session.flush()

        # Create a file with created_by_id set
        lib_file = LibraryFile(
            filename="user_uploaded.3mf",
            file_path="/test/user_uploaded.3mf",
            file_size=2048,
            file_type="3mf",
            created_by_id=user.id,
        )
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)

        # Verify file detail shows username
        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}")
        assert response.status_code == 200
        result = response.json()
        assert result["created_by_id"] == user.id
        assert result["created_by_username"] == "testuploader"

        # Verify file list also shows username
        response = await async_client.get("/api/v1/library/files?include_root=false")
        assert response.status_code == 200
        files = response.json()
        test_file = next((f for f in files if f["id"] == lib_file.id), None)
        assert test_file is not None
        assert test_file["created_by_id"] == user.id
        assert test_file["created_by_username"] == "testuploader"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_recursive_includes_subfolders(
        self, async_client: AsyncClient, folder_factory, file_factory
    ):
        """#1268: ?recursive=true with folder_id must include every descendant.

        Tree:
            toys/             ← f_toys, direct file "robot_top.3mf"
              cars/           ← child of toys, file "robot_car.3mf"
                race/         ← grandchild, file "robot_race.3mf"
            other/            ← unrelated, file "robot_other.3mf" (must NOT appear)
        """
        toys = await folder_factory(name="toys")
        cars = await folder_factory(name="cars", parent_id=toys.id)
        race = await folder_factory(name="race", parent_id=cars.id)
        other = await folder_factory(name="other")

        top = await file_factory(folder_id=toys.id, filename="robot_top.3mf")
        mid = await file_factory(folder_id=cars.id, filename="robot_car.3mf")
        deep = await file_factory(folder_id=race.id, filename="robot_race.3mf")
        await file_factory(folder_id=other.id, filename="robot_other.3mf")

        # Non-recursive: only the file directly under toys.
        r = await async_client.get(f"/api/v1/library/files?folder_id={toys.id}")
        assert r.status_code == 200
        assert {f["id"] for f in r.json()} == {top.id}

        # Recursive: toys + cars + race files, but NOT other/.
        r = await async_client.get(f"/api/v1/library/files?folder_id={toys.id}&recursive=true")
        assert r.status_code == 200
        assert {f["id"] for f in r.json()} == {top.id, mid.id, deep.id}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_recursive_without_folder_id_is_noop(
        self, async_client: AsyncClient, folder_factory, file_factory
    ):
        """recursive=true is meaningful only with folder_id — without it the
        existing include_root branch handles scoping. Just confirming the new
        param doesn't shadow that path."""
        folder = await folder_factory()
        f_in = await file_factory(folder_id=folder.id)
        f_root = await file_factory()

        r = await async_client.get("/api/v1/library/files?include_root=false&recursive=true")
        assert r.status_code == 200
        assert {f["id"] for f in r.json()} == {f_in.id, f_root.id}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_pagination_limit_offset_and_total_count(self, async_client: AsyncClient, file_factory):
        """T-150: limit/offset page through the listing; X-Total-Count reports
        the full matching count regardless of the page size."""
        files = [await file_factory(filename=f"page_{i:02d}.3mf") for i in range(7)]
        expected_order = sorted((f.id for f in files), key=lambda fid: next(f.filename for f in files if f.id == fid))

        first_page = await async_client.get("/api/v1/library/files?limit=3&offset=0")
        assert first_page.status_code == 200
        assert first_page.headers["X-Total-Count"] == "7"
        first_ids = [f["id"] for f in first_page.json()]
        assert first_ids == expected_order[:3]

        last_page = await async_client.get("/api/v1/library/files?limit=3&offset=6")
        assert last_page.status_code == 200
        assert last_page.headers["X-Total-Count"] == "7"
        last_ids = [f["id"] for f in last_page.json()]
        assert last_ids == expected_order[6:7]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_pagination_filters_still_apply_to_total_count(
        self, async_client: AsyncClient, folder_factory, file_factory
    ):
        """X-Total-Count reflects the same folder scoping as the paged body,
        not the whole unfiltered table."""
        folder = await folder_factory()
        in_folder = [await file_factory(folder_id=folder.id, filename=f"f_{i}.3mf") for i in range(4)]
        await file_factory(filename="root.3mf")  # outside the folder — must not count

        response = await async_client.get(f"/api/v1/library/files?folder_id={folder.id}&limit=2&offset=0")
        assert response.status_code == 200
        assert response.headers["X-Total-Count"] == str(len(in_folder))
        assert len(response.json()) == 2

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_limit_out_of_range_rejected(self, async_client: AsyncClient):
        """limit=0 and limit over the 2000 cap are both invalid (422)."""
        too_low = await async_client.get("/api/v1/library/files?limit=0")
        assert too_low.status_code == 422

        too_high = await async_client.get("/api/v1/library/files?limit=5000")
        assert too_high.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_folder_readme_returns_first_markdown(
        self, async_client: AsyncClient, folder_factory, file_factory
    ):
        """#1268: /folders/{id}/readme reads on-disk content of the first .md."""
        folder = await folder_factory()
        with tempfile.NamedTemporaryFile(suffix=".md", delete=False, mode="w", encoding="utf-8") as f:
            f.write("# Robot\n\nA cute little robot.")
            md_path = f.name
        try:
            await file_factory(
                folder_id=folder.id,
                filename="README.md",
                file_path=md_path,
                file_type="md",
                file_size=Path(md_path).stat().st_size,
            )
            r = await async_client.get(f"/api/v1/library/folders/{folder.id}/readme")
            assert r.status_code == 200
            body = r.json()
            assert body["filename"] == "README.md"
            assert body["content"] == "# Robot\n\nA cute little robot."
            assert body["truncated"] is False
        finally:
            import os

            os.unlink(md_path)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_folder_readme_prefers_readme_over_other_md(
        self, async_client: AsyncClient, folder_factory, file_factory
    ):
        """When the folder has multiple .md files, README.md / description.md
        wins regardless of insertion order or filename case."""
        folder = await folder_factory()
        with tempfile.NamedTemporaryFile(suffix=".md", delete=False, mode="w", encoding="utf-8") as f:
            f.write("notes notes notes")
            notes_path = f.name
        with tempfile.NamedTemporaryFile(suffix=".md", delete=False, mode="w", encoding="utf-8") as f:
            f.write("the real one")
            readme_path = f.name
        try:
            # notes.md inserted FIRST — naive ordering would pick this one.
            await file_factory(
                folder_id=folder.id,
                filename="notes.md",
                file_path=notes_path,
                file_type="md",
            )
            await file_factory(
                folder_id=folder.id,
                filename="readme.md",  # lowercase to confirm case-insensitive match
                file_path=readme_path,
                file_type="md",
            )
            r = await async_client.get(f"/api/v1/library/folders/{folder.id}/readme")
            assert r.status_code == 200
            assert r.json()["filename"] == "readme.md"
            assert r.json()["content"] == "the real one"
        finally:
            import os

            os.unlink(notes_path)
            os.unlink(readme_path)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_folder_readme_404_when_no_markdown(
        self, async_client: AsyncClient, folder_factory, file_factory
    ):
        """No .md in the folder → 404 so the FE can hide the side panel."""
        folder = await folder_factory()
        await file_factory(folder_id=folder.id, filename="model.3mf", file_type="3mf")
        r = await async_client.get(f"/api/v1/library/folders/{folder.id}/readme")
        assert r.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_folder_readme_404_when_folder_missing(self, async_client: AsyncClient):
        r = await async_client.get("/api/v1/library/folders/999999/readme")
        assert r.status_code == 404


class TestLibraryAddToQueueAPI:
    """Integration tests for /api/v1/library/files/add-to-queue endpoint."""

    @pytest.fixture
    async def printer_factory(self, db_session):
        """Factory to create test printers."""
        _counter = [0]

        async def _create_printer(**kwargs):
            from backend.app.models.printer import Printer

            _counter[0] += 1
            counter = _counter[0]

            defaults = {
                "name": f"Test Printer {counter}",
                "ip_address": f"192.168.1.{100 + counter}",
                "serial_number": f"TESTSERIAL{counter:04d}",
                "access_code": "12345678",
                "model": "X1C",
            }
            defaults.update(kwargs)

            printer = Printer(**defaults)
            db_session.add(printer)
            await db_session.commit()
            await db_session.refresh(printer)
            return printer

        return _create_printer

    @pytest.fixture
    async def library_file_factory(self, db_session):
        """Factory to create test library files."""
        _counter = [0]

        async def _create_library_file(**kwargs):
            from backend.app.models.library import LibraryFile

            _counter[0] += 1
            counter = _counter[0]

            defaults = {
                "filename": f"test_file_{counter}.gcode.3mf",
                "file_path": f"/test/path/test_file_{counter}.gcode.3mf",
                "file_size": 1024,
                "file_type": "3mf",
            }
            defaults.update(kwargs)

            lib_file = LibraryFile(**defaults)
            db_session.add(lib_file)
            await db_session.commit()
            await db_session.refresh(lib_file)
            return lib_file

        return _create_library_file

    @pytest.fixture
    async def on_disk_file_factory(self, library_file_factory):
        """A library file whose bytes exist, so the route gets past its disk check."""
        written: list[Path] = []

        async def _create(**kwargs):
            # A unique name: this is the checkout's real library folder, shared by
            # every xdist worker, and a sibling's teardown deleted a same-named
            # probe this test still needed ("File not found on disk").
            rel_path = kwargs.pop("file_path", f"archive/library/files/queue_probe_{uuid4().hex}.gcode.3mf")
            abs_path = Path(app_settings.base_dir) / rel_path
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            abs_path.write_bytes(b"probe")
            written.append(abs_path)
            kwargs.setdefault("filename", Path(rel_path).name)
            return await library_file_factory(file_path=rel_path, **kwargs)

        yield _create

        for path in written:
            path.unlink(missing_ok=True)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_add_to_queue_file_not_found(self, async_client: AsyncClient, printer_factory, db_session):
        """Nothing queued is not a success (#3112).

        This used to assert 200: the caller got an OK for a call that created
        nothing, with the reason in a body it had no cause to read. The reason
        is still reported, now where a failed call puts it.
        """
        await printer_factory()

        data = {"file_ids": [9999]}
        response = await async_client.post("/api/v1/library/files/add-to-queue", json=data)
        assert response.status_code == 400
        errors = response.json()["detail"]["errors"]
        assert len(errors) == 1
        assert errors[0]["file_id"] == 9999

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_add_non_sliced_file_to_queue_fails(
        self, async_client: AsyncClient, printer_factory, library_file_factory, db_session
    ):
        """Verify non-sliced file cannot be added to queue."""
        await printer_factory()
        lib_file = await library_file_factory(
            filename="model.stl",
            file_path="/test/path/model.stl",
            file_type="stl",
        )

        data = {"file_ids": [lib_file.id]}
        response = await async_client.post("/api/v1/library/files/add-to-queue", json=data)
        assert response.status_code == 400
        errors = response.json()["detail"]["errors"]
        assert len(errors) == 1
        assert "sliced" in errors[0]["error"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_partial_success_still_returns_200(
        self, async_client: AsyncClient, printer_factory, library_file_factory, on_disk_file_factory, db_session
    ):
        """Items really were created, so the call succeeded (#3112).

        The per-file errors ride along with them, which is the whole point of a
        bulk endpoint. Only a call that produced nothing is a failed call.
        """
        await printer_factory()
        good = await on_disk_file_factory()
        bad = await library_file_factory(filename="model.stl", file_path="/test/path/model.stl", file_type="stl")

        response = await async_client.post("/api/v1/library/files/add-to-queue", json={"file_ids": [good.id, bad.id]})
        assert response.status_code == 200
        result = response.json()
        assert [a["file_id"] for a in result["added"]] == [good.id]
        assert [e["file_id"] for e in result["errors"]] == [bad.id]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_target_model_is_inferred_so_the_item_can_be_dispatched(
        self, async_client: AsyncClient, printer_factory, on_disk_file_factory, db_session
    ):
        """#3112: an item with no printer and no target model is inert.

        The scheduler dispatches on `item.printer_id` or on
        `item.target_model or item.variants`; a row with neither matches no
        branch and waits forever. With an active X1C present, a file that says
        it was sliced for one is aimed at it.
        """
        await printer_factory(model="X1C")
        lib_file = await on_disk_file_factory(file_metadata={"sliced_for_model": "X1C"})

        response = await async_client.post("/api/v1/library/files/add-to-queue", json={"file_ids": [lib_file.id]})
        assert response.status_code == 200
        item = await _read_queue_item(db_session, response.json()["added"][0]["queue_item_id"])
        assert item.printer_id is None
        assert item.target_model == "X1C"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_no_printer_of_that_model_leaves_the_item_unassigned(
        self, async_client: AsyncClient, printer_factory, on_disk_file_factory, db_session
    ):
        """Aiming an item at hardware nobody owns would only look like progress.

        Having no H2D is the user's situation, not their mistake, so the file
        is still queued -- as the unassigned row it has always been.
        """
        await printer_factory(model="X1C")
        lib_file = await on_disk_file_factory(file_metadata={"sliced_for_model": "H2D"})

        response = await async_client.post("/api/v1/library/files/add-to-queue", json={"file_ids": [lib_file.id]})
        assert response.status_code == 200
        item = await _read_queue_item(db_session, response.json()["added"][0]["queue_item_id"])
        assert item.printer_id is None
        assert item.target_model is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_explicit_printer_wins_over_the_files_own_model(
        self, async_client: AsyncClient, printer_factory, on_disk_file_factory, db_session
    ):
        printer = await printer_factory(model="X1C")
        # Read before the queue row is re-read: that expires the session, and
        # a lazy refresh of this row would then happen outside the greenlet.
        printer_id = printer.id
        lib_file = await on_disk_file_factory(file_metadata={"sliced_for_model": "X1C"})

        response = await async_client.post(
            "/api/v1/library/files/add-to-queue",
            json={"file_ids": [lib_file.id], "printer_id": printer_id},
        )
        assert response.status_code == 200
        item = await _read_queue_item(db_session, response.json()["added"][0]["queue_item_id"])
        assert item.printer_id == printer_id
        assert item.target_model is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_incompatible_target_model_is_refused_per_file(
        self, async_client: AsyncClient, printer_factory, on_disk_file_factory, db_session
    ):
        """The same cross-model gate POST /queue/ applies (#2578).

        The scheduler hands model-based items to hardware with no human in the
        loop, so a file sliced for one model must not be aimed at another.
        """
        await printer_factory(model="A1")
        lib_file = await on_disk_file_factory(file_metadata={"sliced_for_model": "X1C"})

        response = await async_client.post(
            "/api/v1/library/files/add-to-queue",
            json={"file_ids": [lib_file.id], "target_model": "A1"},
        )
        assert response.status_code == 400
        assert "cannot be dispatched" in response.json()["detail"]["errors"][0]["error"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_target_model_without_an_active_printer_is_refused(
        self, async_client: AsyncClient, printer_factory, on_disk_file_factory, db_session
    ):
        await printer_factory(model="X1C")
        lib_file = await on_disk_file_factory(file_metadata={"sliced_for_model": "H2D"})

        response = await async_client.post(
            "/api/v1/library/files/add-to-queue",
            json={"file_ids": [lib_file.id], "target_model": "H2D"},
        )
        assert response.status_code == 400
        assert "No active printers" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_printer_and_target_model_together_are_refused(
        self, async_client: AsyncClient, printer_factory, on_disk_file_factory, db_session
    ):
        printer = await printer_factory(model="X1C")
        lib_file = await on_disk_file_factory()

        response = await async_client.post(
            "/api/v1/library/files/add-to-queue",
            json={"file_ids": [lib_file.id], "printer_id": printer.id, "target_model": "X1C"},
        )
        assert response.status_code == 400
        assert "both" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_unknown_printer_is_refused(
        self, async_client: AsyncClient, printer_factory, on_disk_file_factory, db_session
    ):
        await printer_factory(model="X1C")
        lib_file = await on_disk_file_factory()

        response = await async_client.post(
            "/api/v1/library/files/add-to-queue",
            json={"file_ids": [lib_file.id], "printer_id": 999999},
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "Printer not found"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_filename_the_printer_cannot_store_is_refused(
        self, async_client: AsyncClient, printer_factory, on_disk_file_factory, db_session
    ):
        """The Bambu SD card is FAT32; an illegal character 553s at upload.

        POST /queue/ has rejected these at queue time since #1540. This route
        did not, so the mistake surfaced as a print that failed later.
        """
        await printer_factory(model="X1C")
        lib_file = await on_disk_file_factory(filename="bad:name?.gcode.3mf")

        response = await async_client.post("/api/v1/library/files/add-to-queue", json={"file_ids": [lib_file.id]})
        assert response.status_code == 400
        assert response.json()["detail"]["errors"][0]["file_id"] == lib_file.id


class TestLibraryZipExtractAPI:
    """Integration tests for ZIP extraction endpoint."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_extract_zip_invalid_file_type(self, async_client: AsyncClient, db_session):
        """Verify non-ZIP files are rejected."""
        # Create a fake file that's not a ZIP
        files = {"file": ("test.txt", b"This is not a zip file", "text/plain")}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files)
        assert response.status_code == 400
        assert "ZIP" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_extract_zip_basic(self, async_client: AsyncClient, db_session):
        """Verify basic ZIP extraction works.

        Also pins the per-file hash/size (T-155): extraction now streams
        each entry to disk in bounded chunks instead of decompressing it
        fully into memory first, and this must produce byte-identical
        hashes/sizes to the pre-streaming behaviour.
        """
        import hashlib
        import io

        from sqlalchemy import select

        from backend.app.models.library import LibraryFile

        content1 = b"Content of file 1"
        content2 = b"Content of file 2"

        # Create a simple ZIP file in memory
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("test1.txt", content1)
            zf.writestr("test2.txt", content2)
        zip_buffer.seek(0)

        files = {"file": ("test.zip", zip_buffer.read(), "application/zip")}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files)
        assert response.status_code == 200
        result = response.json()
        assert result["extracted"] == 2
        assert len(result["files"]) == 2
        assert len(result["errors"]) == 0

        expected = {"test1.txt": content1, "test2.txt": content2}
        for entry in result["files"]:
            row = (await db_session.execute(select(LibraryFile).where(LibraryFile.id == entry["file_id"]))).scalar_one()
            content = expected[entry["filename"]]
            assert row.file_size == len(content)
            assert row.file_hash == hashlib.sha256(content).hexdigest()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_extract_zip_with_folders(self, async_client: AsyncClient, db_session):
        """Verify ZIP extraction preserves folder structure."""
        import io

        # Create a ZIP file with folder structure
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("folder1/file1.txt", "Content 1")
            zf.writestr("folder1/subfolder/file2.txt", "Content 2")
            zf.writestr("folder2/file3.txt", "Content 3")
        zip_buffer.seek(0)

        files = {"file": ("test.zip", zip_buffer.read(), "application/zip")}
        params = {"preserve_structure": "true"}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files, params=params)
        assert response.status_code == 200
        result = response.json()
        assert result["extracted"] == 3
        assert result["folders_created"] >= 3  # folder1, folder1/subfolder, folder2

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_extract_zip_flat(self, async_client: AsyncClient, db_session):
        """Verify ZIP extraction can extract flat (no folders)."""
        import io

        # Create a ZIP file with folder structure
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("folder/file1.txt", "Content 1")
            zf.writestr("folder/file2.txt", "Content 2")
        zip_buffer.seek(0)

        files = {"file": ("test.zip", zip_buffer.read(), "application/zip")}
        params = {"preserve_structure": "false"}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files, params=params)
        assert response.status_code == 200
        result = response.json()
        assert result["extracted"] == 2
        assert result["folders_created"] == 0  # No folders created when flat

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_extract_zip_skips_macos_files(self, async_client: AsyncClient, db_session):
        """Verify ZIP extraction skips __MACOSX and hidden files."""
        import io

        # Create a ZIP file with macOS junk files
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("real_file.txt", "Real content")
            zf.writestr("__MACOSX/._real_file.txt", "macOS metadata")
            zf.writestr(".hidden_file", "Hidden content")
        zip_buffer.seek(0)

        files = {"file": ("test.zip", zip_buffer.read(), "application/zip")}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files)
        assert response.status_code == 200
        result = response.json()
        assert result["extracted"] == 1  # Only real_file.txt
        assert result["files"][0]["filename"] == "real_file.txt"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_extract_zip_create_folder_from_zip(self, async_client: AsyncClient, db_session):
        """Verify ZIP extraction creates a folder from the ZIP filename."""
        import io

        # Create a ZIP file with some files
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("file1.txt", "Content 1")
            zf.writestr("file2.txt", "Content 2")
        zip_buffer.seek(0)

        files = {"file": ("MyProject.zip", zip_buffer.read(), "application/zip")}
        params = {"create_folder_from_zip": "true", "preserve_structure": "false"}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files, params=params)
        assert response.status_code == 200
        result = response.json()
        assert result["extracted"] == 2
        assert result["folders_created"] == 1  # MyProject folder created

        # Verify the files are in a folder
        assert result["files"][0]["folder_id"] is not None
        assert result["files"][1]["folder_id"] is not None
        # Both files should be in the same folder
        assert result["files"][0]["folder_id"] == result["files"][1]["folder_id"]

        # Verify the folder was created with the right name
        folder_response = await async_client.get(f"/api/v1/library/folders/{result['files'][0]['folder_id']}")
        assert folder_response.status_code == 200
        folder = folder_response.json()
        assert folder["name"] == "MyProject"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_extract_zip_rejects_archive_name_with_control_character(self, async_client: AsyncClient, db_session):
        """T-157: an archive name carrying a raw control character (here an
        ANSI escape byte, a real log/terminal-injection vector — \\r and
        \\n themselves get percent-encoded by well-behaved HTTP clients
        before they'd ever reach the server, unlike other C0 controls)
        must be rejected the same way ``upload_file`` rejects a bad
        filename (#1540) — with a 400 and that helper's own detail message
        — before anything is extracted. Nothing is even streamed to a temp
        file for this request: the check runs before the ZIP body is
        saved."""
        from sqlalchemy import select

        from backend.app.models.library import LibraryFile

        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("file1.txt", "Content 1")
        zip_buffer.seek(0)

        files = {"file": ("evil\x1bBAD.zip", zip_buffer.read(), "application/zip")}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files)
        assert response.status_code == 400
        assert "control character" in response.json()["detail"]

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == [], "nothing should be extracted when the archive name itself is rejected"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_extract_zip_skips_entry_with_control_character_in_name(
        self, async_client: AsyncClient, db_session, caplog
    ):
        """T-157: an entry whose basename carries a control character is
        skipped (not fatal) and reported through the existing per-entry
        ``errors`` list — the rest of the archive still extracts — and the
        warning logged for the skip never carries the raw control
        character, which would otherwise forge/corrupt a log line the same
        way an unvalidated archive name would."""
        import logging

        from sqlalchemy import select

        from backend.app.models.library import LibraryFile

        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("good.txt", "Good content")
            zf.writestr("bad\x1bInjected.txt", "Bad content")
        zip_buffer.seek(0)

        files = {"file": ("test.zip", zip_buffer.read(), "application/zip")}
        with caplog.at_level(logging.WARNING, logger="backend.app.api.routes.library"):
            response = await async_client.post("/api/v1/library/files/extract-zip", files=files)
        assert response.status_code == 200
        result = response.json()
        assert result["extracted"] == 1
        assert result["files"][0]["filename"] == "good.txt"
        assert len(result["errors"]) == 1
        assert "control character" in result["errors"][0]["error"]

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert len(rows) == 1
        assert rows[0].filename == "good.txt"

        assert "\x1b" not in caplog.text, "the raw entry name must never reach the log"


class TestLibraryStlThumbnailAPI:
    """Integration tests for STL thumbnail generation endpoints."""

    @pytest.fixture
    async def file_factory(self, db_session):
        """Factory to create test files."""
        _counter = [0]

        async def _create_file(**kwargs):
            from backend.app.models.library import LibraryFile

            _counter[0] += 1
            counter = _counter[0]

            defaults = {
                "filename": f"test_model_{counter}.stl",
                "file_path": f"/test/path/test_model_{counter}.stl",
                "file_size": 1024,
                "file_type": "stl",
            }
            defaults.update(kwargs)

            lib_file = LibraryFile(**defaults)
            db_session.add(lib_file)
            await db_session.commit()
            await db_session.refresh(lib_file)
            return lib_file

        return _create_file

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_empty(self, async_client: AsyncClient, db_session):
        """Verify batch thumbnail generation with no files."""
        data = {"all_missing": True}
        response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["processed"] == 0
        assert result["succeeded"] == 0
        assert result["failed"] == 0
        assert result["results"] == []
        assert result["remaining"] == 0

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_no_criteria(self, async_client: AsyncClient, db_session):
        """Verify batch thumbnail generation with no criteria returns empty."""
        data = {}
        response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["processed"] == 0

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_file_not_on_disk(
        self, async_client: AsyncClient, file_factory, db_session
    ):
        """Verify batch thumbnail generation handles missing files gracefully."""
        # Create a file in DB but not on disk
        stl_file = await file_factory(
            filename="missing.stl",
            file_path="/nonexistent/path/missing.stl",
            thumbnail_path=None,
        )

        data = {"file_ids": [stl_file.id]}
        response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["processed"] == 1
        assert result["succeeded"] == 0
        assert result["failed"] == 1
        assert result["results"][0]["success"] is False
        assert "not found" in result["results"][0]["error"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_with_real_stl(self, async_client: AsyncClient, db_session):
        """Verify batch thumbnail generation with a real STL file."""
        from backend.app.models.library import LibraryFile

        # Create a simple ASCII STL cube
        stl_content = """solid cube
facet normal 0 0 -1
  outer loop
    vertex 0 0 0
    vertex 1 0 0
    vertex 1 1 0
  endloop
endfacet
facet normal 0 0 1
  outer loop
    vertex 0 0 1
    vertex 1 1 1
    vertex 1 0 1
  endloop
endfacet
endsolid cube"""

        with tempfile.NamedTemporaryFile(suffix=".stl", delete=False, mode="w") as f:
            f.write(stl_content)
            stl_path = f.name

        try:
            # Create file in DB pointing to real STL
            lib_file = LibraryFile(
                filename="test_cube.stl",
                file_path=stl_path,
                file_size=len(stl_content),
                file_type="stl",
                thumbnail_path=None,
            )
            db_session.add(lib_file)
            await db_session.commit()
            await db_session.refresh(lib_file)

            data = {"file_ids": [lib_file.id]}
            response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
            assert response.status_code == 200
            result = response.json()
            assert result["processed"] == 1
            # Result depends on whether trimesh/matplotlib are installed
            # Either succeeds or fails gracefully
            assert result["succeeded"] + result["failed"] == 1
        finally:
            import os

            if os.path.exists(stl_path):
                os.unlink(stl_path)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_file_with_stl_thumbnail_param(self, async_client: AsyncClient, db_session):
        """Verify file upload accepts generate_stl_thumbnails parameter."""
        # Create a simple STL file
        stl_content = b"solid test\nendsolid test"

        files = {"file": ("test.stl", stl_content, "application/octet-stream")}
        params = {"generate_stl_thumbnails": "false"}
        response = await async_client.post("/api/v1/library/files", files=files, params=params)
        assert response.status_code == 200
        result = response.json()
        assert result["filename"] == "test.stl"
        assert result["file_type"] == "stl"
        # No thumbnail should be generated when disabled
        assert result["thumbnail_path"] is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_image_stores_a_thumbnail(self, async_client: AsyncClient, db_session):
        """An uploaded image gets its own grid thumbnail, so PNGs are not blank cards (#2976)."""
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (640, 480), (0, 174, 66)).save(buffer, format="PNG")

        files = {"file": ("photo.png", buffer.getvalue(), "image/png")}
        response = await async_client.post("/api/v1/library/files", files=files)

        assert response.status_code == 200
        result = response.json()
        assert result["file_type"] == "png"
        assert result["thumbnail_path"]

        from backend.app.api.routes.library import to_absolute_path

        thumb = to_absolute_path(result["thumbnail_path"])
        assert thumb is not None and thumb.exists()
        with Image.open(thumb) as thumbnail:
            assert thumbnail.format == "PNG"
            assert max(thumbnail.size) <= 256

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_extract_zip_with_stl_thumbnail_param(self, async_client: AsyncClient, db_session):
        """Verify ZIP extraction accepts generate_stl_thumbnails parameter."""
        # Create a ZIP file containing an STL
        stl_content = b"solid test\nendsolid test"
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("model.stl", stl_content)
        zip_buffer.seek(0)

        files = {"file": ("test.zip", zip_buffer.read(), "application/zip")}
        params = {"generate_stl_thumbnails": "false"}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files, params=params)
        assert response.status_code == 200
        result = response.json()
        assert result["extracted"] == 1
        assert result["files"][0]["filename"] == "model.stl"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_by_folder(self, async_client: AsyncClient, file_factory, db_session):
        """Verify batch thumbnail generation can filter by folder."""
        from backend.app.models.library import LibraryFolder

        # Create a folder
        folder = LibraryFolder(name="STL Folder")
        db_session.add(folder)
        await db_session.commit()
        await db_session.refresh(folder)

        # Create STL file in folder (no thumbnail)
        stl_in_folder = await file_factory(
            filename="in_folder.stl",
            folder_id=folder.id,
            thumbnail_path=None,
        )

        # Create STL file at root (no thumbnail)
        _stl_at_root = await file_factory(
            filename="at_root.stl",
            folder_id=None,
            thumbnail_path=None,
        )

        # Request thumbnails only for files in folder
        data = {"folder_id": folder.id, "all_missing": True}
        response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
        assert response.status_code == 200
        result = response.json()
        # Should only process the file in the folder
        assert result["processed"] == 1
        assert result["results"][0]["file_id"] == stl_in_folder.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_all_missing(self, async_client: AsyncClient, file_factory, db_session):
        """Verify batch thumbnail generation finds all STL files missing thumbnails."""
        # Create files with and without thumbnails
        _stl_with_thumb = await file_factory(
            filename="with_thumb.stl",
            thumbnail_path="/some/path/thumb.png",
        )
        stl_without_thumb1 = await file_factory(
            filename="without_thumb1.stl",
            thumbnail_path=None,
        )
        stl_without_thumb2 = await file_factory(
            filename="without_thumb2.stl",
            thumbnail_path=None,
        )

        data = {"all_missing": True}
        response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
        assert response.status_code == 200
        result = response.json()
        # Should only process files without thumbnails
        assert result["processed"] == 2
        file_ids = {r["file_id"] for r in result["results"]}
        assert stl_without_thumb1.id in file_ids
        assert stl_without_thumb2.id in file_ids
        # Batch was well under the cap, so nothing is left over
        assert result["remaining"] == 0

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_runs_off_the_event_loop(
        self, async_client: AsyncClient, file_factory, db_session, monkeypatch
    ):
        """Verify the render is dispatched via asyncio.to_thread instead of blocking the event loop."""
        import os

        with tempfile.NamedTemporaryFile(suffix=".stl", delete=False, mode="w") as f:
            f.write("solid test\nendsolid test")
            stl_path = f.name

        thread_is_not_main: list[bool] = []

        def fake_generate(file_path, thumbnails_dir):
            thread_is_not_main.append(threading.current_thread() is not threading.main_thread())
            return thumbnails_dir / "thread_check.png"

        monkeypatch.setattr("backend.app.api.routes.library.generate_stl_thumbnail", fake_generate)

        try:
            stl_file = await file_factory(
                filename="thread_check.stl",
                file_path=stl_path,
                thumbnail_path=None,
            )

            data = {"file_ids": [stl_file.id]}
            response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
            assert response.status_code == 200
            result = response.json()
            assert result["processed"] == 1
            assert result["succeeded"] == 1
            # generate_stl_thumbnail must have run off the event-loop thread
            assert thread_is_not_main == [True]
        finally:
            if os.path.exists(stl_path):
                os.unlink(stl_path)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_batch_limit_and_remaining(
        self, async_client: AsyncClient, file_factory, db_session, monkeypatch
    ):
        """Verify the batch is capped and `remaining` reports the leftover; a follow-up call finishes the rest."""
        import os

        monkeypatch.setattr("backend.app.api.routes.library.STL_THUMBNAIL_BATCH_LIMIT", 2)
        monkeypatch.setattr(
            "backend.app.api.routes.library.generate_stl_thumbnail",
            lambda file_path, thumbnails_dir: thumbnails_dir / "generated.png",
        )

        stl_paths = []
        try:
            for i in range(3):
                with tempfile.NamedTemporaryFile(suffix=".stl", delete=False, mode="w") as f:
                    f.write("solid test\nendsolid test")
                    stl_path = f.name
                stl_paths.append(stl_path)
                await file_factory(
                    filename=f"batch_limit_{i}.stl",
                    file_path=stl_path,
                    thumbnail_path=None,
                )

            data = {"all_missing": True}
            response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
            assert response.status_code == 200
            result = response.json()
            assert result["processed"] == 2
            assert result["succeeded"] == 2
            assert result["remaining"] == 1

            # A follow-up call with the same criteria picks up the rest.
            response2 = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
            assert response2.status_code == 200
            result2 = response2.json()
            assert result2["processed"] == 1
            assert result2["succeeded"] == 1
            assert result2["remaining"] == 0
        finally:
            for p in stl_paths:
                if os.path.exists(p):
                    os.unlink(p)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_remaining_reports_true_leftover_count(
        self, async_client: AsyncClient, file_factory, db_session, monkeypatch
    ):
        """T-158: `remaining` must report the real leftover count, not saturate at 1.

        With 5 matching files and a batch limit of 2, the old `+1` over-fetch trick
        could never distinguish "1 left" from "3 left" because the query itself was
        capped at limit+1 rows. `remaining` must be computed from a real total count.
        """
        import os

        monkeypatch.setattr("backend.app.api.routes.library.STL_THUMBNAIL_BATCH_LIMIT", 2)
        monkeypatch.setattr(
            "backend.app.api.routes.library.generate_stl_thumbnail",
            lambda file_path, thumbnails_dir: thumbnails_dir / "generated.png",
        )

        stl_paths = []
        try:
            for i in range(5):
                with tempfile.NamedTemporaryFile(suffix=".stl", delete=False, mode="w") as f:
                    f.write("solid test\nendsolid test")
                    stl_path = f.name
                stl_paths.append(stl_path)
                await file_factory(
                    filename=f"remaining_count_{i}.stl",
                    file_path=stl_path,
                    thumbnail_path=None,
                )

            data = {"all_missing": True}

            # First call: 5 matching, 2 processed -> 3 must remain (not saturate at 1).
            response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
            assert response.status_code == 200
            result = response.json()
            assert result["processed"] == 2
            assert result["remaining"] == 3

            # Second call: 3 matching, 2 processed -> 1 remains.
            response2 = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
            assert response2.status_code == 200
            result2 = response2.json()
            assert result2["processed"] == 2
            assert result2["remaining"] == 1

            # Third call: 1 matching, 1 processed -> 0 remain, batch complete.
            response3 = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
            assert response3.status_code == 200
            result3 = response3.json()
            assert result3["processed"] == 1
            assert result3["remaining"] == 0
        finally:
            for p in stl_paths:
                if os.path.exists(p):
                    os.unlink(p)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_remaining_under_limit_is_zero(
        self, async_client: AsyncClient, file_factory, db_session
    ):
        """When fewer matching files exist than the batch limit, remaining is 0
        and the rest of the response shape is unaffected."""
        stl_without_thumb1 = await file_factory(filename="under_limit_1.stl", thumbnail_path=None)
        stl_without_thumb2 = await file_factory(filename="under_limit_2.stl", thumbnail_path=None)

        data = {"all_missing": True}
        response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["processed"] == 2
        assert result["remaining"] == 0
        file_ids = {r["file_id"] for r in result["results"]}
        assert stl_without_thumb1.id in file_ids
        assert stl_without_thumb2.id in file_ids

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_remaining_respects_folder_filter(
        self, async_client: AsyncClient, file_factory, db_session, monkeypatch
    ):
        """`remaining` must be computed over the same filtered query as the page,
        not over every matching STL in the library."""
        import os

        from backend.app.models.library import LibraryFolder

        monkeypatch.setattr("backend.app.api.routes.library.STL_THUMBNAIL_BATCH_LIMIT", 2)
        monkeypatch.setattr(
            "backend.app.api.routes.library.generate_stl_thumbnail",
            lambda file_path, thumbnails_dir: thumbnails_dir / "generated.png",
        )

        folder = LibraryFolder(name="Filtered Remaining Folder")
        db_session.add(folder)
        await db_session.commit()
        await db_session.refresh(folder)

        stl_paths = []
        try:
            # 5 files in the target folder, 3 files elsewhere (at root).
            for i in range(5):
                with tempfile.NamedTemporaryFile(suffix=".stl", delete=False, mode="w") as f:
                    f.write("solid test\nendsolid test")
                    stl_path = f.name
                stl_paths.append(stl_path)
                await file_factory(
                    filename=f"in_folder_{i}.stl",
                    file_path=stl_path,
                    folder_id=folder.id,
                    thumbnail_path=None,
                )
            for i in range(3):
                await file_factory(
                    filename=f"at_root_{i}.stl",
                    folder_id=None,
                    thumbnail_path=None,
                )

            data = {"folder_id": folder.id, "all_missing": True}
            response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
            assert response.status_code == 200
            result = response.json()
            # Only the 5 in-folder files match; 2 processed leaves 3, not the
            # 8-2=6 it would be if the count ignored the folder_id filter.
            assert result["processed"] == 2
            assert result["remaining"] == 3
        finally:
            for p in stl_paths:
                if os.path.exists(p):
                    os.unlink(p)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_batch_generate_thumbnails_remaining_respects_file_ids_filter(
        self, async_client: AsyncClient, file_factory, db_session, monkeypatch
    ):
        """`remaining` for a file_ids request must only count the requested files,
        not every matching STL in the library."""
        monkeypatch.setattr("backend.app.api.routes.library.STL_THUMBNAIL_BATCH_LIMIT", 2)
        monkeypatch.setattr(
            "backend.app.api.routes.library.generate_stl_thumbnail",
            lambda file_path, thumbnails_dir: thumbnails_dir / "generated.png",
        )

        selected_ids = []
        for i in range(4):
            f = await file_factory(filename=f"selected_{i}.stl", thumbnail_path=None)
            selected_ids.append(f.id)
        # Extra files not in the request must not count towards `remaining`.
        for i in range(3):
            await file_factory(filename=f"not_selected_{i}.stl", thumbnail_path=None)

        data = {"file_ids": selected_ids}
        response = await async_client.post("/api/v1/library/generate-stl-thumbnails", json=data)
        assert response.status_code == 200
        result = response.json()
        # 4 requested files, 2 processed -> 2 remain (not 7-2=5).
        assert result["processed"] == 2
        assert result["remaining"] == 2

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_backfill_external_thumbnails_runs_off_the_event_loop(
        self, test_engine, db_session, file_factory, monkeypatch
    ):
        """T-145: the external-folder backfill task must render off the event
        loop, exactly like the batch route (T-144), instead of blocking it for
        the whole scan."""
        import os

        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

        from backend.app.api.routes.library import _backfill_external_thumbnails
        from backend.app.models.library import LibraryFolder

        with tempfile.NamedTemporaryFile(suffix=".stl", delete=False, mode="w") as f:
            f.write("solid test\n" + ("x" * 200) + "\nendsolid test")
            stl_path = f.name

        thread_is_not_main: list[bool] = []

        def fake_generate(file_path, thumbnails_dir):
            thread_is_not_main.append(threading.current_thread() is not threading.main_thread())
            return thumbnails_dir / "backfill_thread_check.png"

        monkeypatch.setattr("backend.app.api.routes.library.generate_stl_thumbnail", fake_generate)
        # The task opens its own session via the module-level `async_session`
        # (the request session is long gone by the time it runs); point that
        # at the test engine so the query/commit land where the fixture can see them.
        test_session_maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
        monkeypatch.setattr("backend.app.api.routes.library.async_session", test_session_maker)

        try:
            # folder_id must be a real value, not NULL: `IN (NULL)` never
            # matches NULL rows in SQL, so the backfill query would find
            # nothing if the file were left folder-less.
            folder = LibraryFolder(name="backfill-thread-check")
            db_session.add(folder)
            await db_session.commit()
            await db_session.refresh(folder)

            stl_file = await file_factory(
                filename="backfill_thread_check.stl",
                file_path=stl_path,
                thumbnail_path=None,
                folder_id=folder.id,
            )

            await _backfill_external_thumbnails([stl_file.folder_id])

            await db_session.refresh(stl_file)
            assert stl_file.thumbnail_path is not None
            # generate_stl_thumbnail must have run off the event-loop thread
            assert thread_is_not_main == [True]
        finally:
            if os.path.exists(stl_path):
                os.unlink(stl_path)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_concurrent_backfills_never_render_two_stls_at_once(
        self, test_engine, db_session, file_factory, monkeypatch
    ):
        """T-145: generate_stl_thumbnail() drives matplotlib's process-global
        pyplot state, so two renders dispatched to worker threads at the same
        time could corrupt each other's output. The shared `_stl_render_lock`
        must keep two concurrent backfill calls from ever rendering at once,
        even though each render now runs in a thread instead of blocking the
        loop."""
        import asyncio
        import os
        import time

        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

        from backend.app.api.routes.library import _backfill_external_thumbnails
        from backend.app.models.library import LibraryFolder

        active = 0
        max_active = 0
        entries = 0
        state_lock = threading.Lock()

        def fake_generate(file_path, thumbnails_dir):
            nonlocal active, max_active, entries
            with state_lock:
                active += 1
                entries += 1
                max_active = max(max_active, active)
            time.sleep(0.15)
            with state_lock:
                active -= 1
            return thumbnails_dir / "concurrent_check.png"

        monkeypatch.setattr("backend.app.api.routes.library.generate_stl_thumbnail", fake_generate)
        test_session_maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
        monkeypatch.setattr("backend.app.api.routes.library.async_session", test_session_maker)

        stl_paths = []
        try:
            for _ in range(2):
                with tempfile.NamedTemporaryFile(suffix=".stl", delete=False, mode="w") as f:
                    f.write("solid test\n" + ("x" * 200) + "\nendsolid test")
                    stl_paths.append(f.name)

            folder_a = LibraryFolder(name="concurrent-backfill-a")
            folder_b = LibraryFolder(name="concurrent-backfill-b")
            db_session.add_all([folder_a, folder_b])
            await db_session.commit()
            await db_session.refresh(folder_a)
            await db_session.refresh(folder_b)

            file_a = await file_factory(
                filename="concurrent_a.stl",
                file_path=stl_paths[0],
                thumbnail_path=None,
                folder_id=folder_a.id,
            )
            file_b = await file_factory(
                filename="concurrent_b.stl",
                file_path=stl_paths[1],
                thumbnail_path=None,
                folder_id=folder_b.id,
            )

            await asyncio.gather(
                _backfill_external_thumbnails([file_a.folder_id]),
                _backfill_external_thumbnails([file_b.folder_id]),
            )

            assert entries == 2
            assert max_active == 1, "renders overlapped despite the shared _stl_render_lock"
        finally:
            for p in stl_paths:
                if os.path.exists(p):
                    os.unlink(p)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_stl_thumbnail_runs_off_the_event_loop(
        self, async_client: AsyncClient, db_session, monkeypatch
    ):
        """T-160: upload_file must render off the event-loop thread, exactly
        like the batch route (T-144) and the backfill task (T-145), instead
        of calling generate_stl_thumbnail() synchronously inline."""
        thread_is_not_main: list[bool] = []

        def fake_generate(file_path, thumbnails_dir):
            thread_is_not_main.append(threading.current_thread() is not threading.main_thread())
            return thumbnails_dir / "upload_thread_check.png"

        monkeypatch.setattr("backend.app.api.routes.library.generate_stl_thumbnail", fake_generate)

        # Padded well past MIN_USABLE_STL_BYTES (200) so the STL branch runs.
        stl_content = ("solid test\n" + ("x" * 200) + "\nendsolid test").encode()
        files = {"file": ("thread_check.stl", stl_content, "application/octet-stream")}
        response = await async_client.post("/api/v1/library/files", files=files)
        assert response.status_code == 200
        result = response.json()
        assert result["thumbnail_path"] is not None
        # generate_stl_thumbnail must have run off the event-loop thread
        assert thread_is_not_main == [True]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_extract_zip_stl_entry_runs_off_the_event_loop(
        self, async_client: AsyncClient, db_session, monkeypatch
    ):
        """T-160: extract_zip_file's per-entry STL render must also run off
        the event-loop thread instead of calling generate_stl_thumbnail()
        synchronously inline."""
        thread_is_not_main: list[bool] = []

        def fake_generate(file_path, thumbnails_dir):
            thread_is_not_main.append(threading.current_thread() is not threading.main_thread())
            return thumbnails_dir / "zip_thread_check.png"

        monkeypatch.setattr("backend.app.api.routes.library.generate_stl_thumbnail", fake_generate)

        # Padded well past MIN_USABLE_STL_BYTES (200) so the STL branch runs.
        stl_content = ("solid test\n" + ("x" * 200) + "\nendsolid test").encode()
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("model.stl", stl_content)
        zip_buffer.seek(0)

        files = {"file": ("test.zip", zip_buffer.read(), "application/zip")}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files)
        assert response.status_code == 200
        result = response.json()
        assert result["extracted"] == 1
        # generate_stl_thumbnail must have run off the event-loop thread
        assert thread_is_not_main == [True]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_and_batch_render_never_overlap(self, test_engine, file_factory, db_session, monkeypatch):
        """T-160: an upload's render and a batch-generation render must be
        serialised by the same `_stl_render_lock`, not just the
        backfill-vs-backfill case covered by T-145. Calls upload_file() and
        batch_generate_stl_thumbnails() directly (mirroring how T-145 calls
        _backfill_external_stl_thumbnails() directly) so each gets its own
        session, same as two independent requests would. The fake render
        records whether it was ever entered while another invocation was
        still active, so any overlap fails the test immediately instead of
        relying on timing to be observed."""
        import asyncio
        import io
        import os
        import time

        from fastapi import UploadFile
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

        from backend.app.api.routes.library import (
            batch_generate_stl_thumbnails,
            upload_file,
        )
        from backend.app.schemas.library import BatchThumbnailRequest

        active = False
        overlap_detected = False
        state_lock = threading.Lock()

        def fake_generate(file_path, thumbnails_dir):
            nonlocal active, overlap_detected
            with state_lock:
                if active:
                    overlap_detected = True
                active = True
            time.sleep(0.15)
            with state_lock:
                active = False
            return thumbnails_dir / "overlap_check.png"

        monkeypatch.setattr("backend.app.api.routes.library.generate_stl_thumbnail", fake_generate)
        # A fresh Lock avoids inheriting an asyncio-loop binding from another
        # test's contention on the shared module-level lock earlier in this
        # session (asyncio.Lock binds to whichever loop first contends on
        # it, and each test function runs on its own loop here) — this test
        # still exercises the real `_stl_render_lock` object the routes use,
        # just reset so contention within this test binds it fresh.
        monkeypatch.setattr("backend.app.api.routes.library._stl_render_lock", asyncio.Lock())

        test_session_maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

        with tempfile.NamedTemporaryFile(suffix=".stl", delete=False, mode="w") as f:
            f.write("solid test\n" + ("x" * 200) + "\nendsolid test")
            batch_stl_path = f.name

        try:
            stl_file = await file_factory(
                filename="overlap_batch.stl",
                file_path=batch_stl_path,
                thumbnail_path=None,
            )

            stl_content = ("solid test\n" + ("x" * 200) + "\nendsolid test").encode()
            upload = UploadFile(file=io.BytesIO(stl_content), filename="overlap_upload.stl")

            async def _drive_upload():
                async with test_session_maker() as session:
                    await upload_file(
                        file=upload,
                        folder_id=None,
                        generate_stl_thumbnails=True,
                        clears_plate=False,
                        db=session,
                        current_user=None,
                        actor=None,  # upstream #3201: ownership actor, None with auth off
                    )

            async def _drive_batch():
                async with test_session_maker() as session:
                    await batch_generate_stl_thumbnails(
                        request=BatchThumbnailRequest(file_ids=[stl_file.id]),
                        db=session,
                        auth_result=(None, True),
                    )

            await asyncio.gather(_drive_upload(), _drive_batch())

            assert not overlap_detected, "upload render and batch render overlapped despite _stl_render_lock"
        finally:
            if os.path.exists(batch_stl_path):
                os.unlink(batch_stl_path)


class TestLibraryPathHelpers:
    """Tests for path handling utilities used for backup portability."""

    def test_to_relative_path_converts_absolute(self):
        """Verify absolute paths are converted to relative paths."""
        from backend.app.api.routes.library import to_relative_path
        from backend.app.core.config import settings

        base_dir = str(settings.base_dir)
        abs_path = f"{base_dir}/archive/library/files/test.3mf"
        rel_path = to_relative_path(abs_path)

        assert not rel_path.startswith("/")
        assert rel_path == "archive/library/files/test.3mf"

    def test_to_relative_path_handles_path_object(self):
        """Verify Path objects are handled correctly."""
        from pathlib import Path

        from backend.app.api.routes.library import to_relative_path
        from backend.app.core.config import settings

        abs_path = Path(settings.base_dir) / "archive" / "test.3mf"
        rel_path = to_relative_path(abs_path)

        assert not rel_path.startswith("/")
        assert rel_path == "archive/test.3mf"

    def test_to_relative_path_returns_empty_for_empty_input(self):
        """Verify empty input returns empty string."""
        from backend.app.api.routes.library import to_relative_path

        assert to_relative_path("") == ""
        assert to_relative_path(None) == ""

    def test_to_absolute_path_converts_relative(self):
        """Verify relative paths are converted to absolute paths."""
        from backend.app.api.routes.library import to_absolute_path
        from backend.app.core.config import settings

        rel_path = "archive/library/files/test.3mf"
        abs_path = to_absolute_path(rel_path)

        assert abs_path is not None
        assert abs_path.is_absolute()
        # Resolved: macOS temp dirs sit behind the /var -> /private/var symlink.
        assert abs_path == (Path(settings.base_dir).resolve() / "archive/library/files/test.3mf")

    def test_to_absolute_path_handles_already_absolute(self):
        """Verify already absolute paths are returned as-is (for backwards compatibility)."""
        from backend.app.api.routes.library import to_absolute_path

        abs_path_str = "/data/archive/test.3mf"
        result = to_absolute_path(abs_path_str)

        assert result is not None
        assert str(result) == abs_path_str

    def test_to_absolute_path_returns_none_for_empty(self):
        """Verify None/empty input returns None."""
        from backend.app.api.routes.library import to_absolute_path

        assert to_absolute_path(None) is None
        assert to_absolute_path("") is None


class TestLibraryPermissions:
    """Tests for library permission enforcement."""

    @pytest.fixture
    async def auth_setup(self, db_session):
        """Set up auth with users of different permission levels."""
        from backend.app.core.auth import create_access_token, get_password_hash
        from backend.app.models.group import Group
        from backend.app.models.settings import Settings
        from backend.app.models.user import User

        # Enable auth
        settings = Settings(key="auth_enabled", value="true")
        db_session.add(settings)
        await db_session.commit()

        # Groups are auto-seeded during db init, but we need to commit them
        await db_session.commit()

        # Get groups
        from sqlalchemy import select

        admin_group = (await db_session.execute(select(Group).where(Group.name == "Administrators"))).scalar_one()
        operator_group = (await db_session.execute(select(Group).where(Group.name == "Operators"))).scalar_one()
        viewer_group = (await db_session.execute(select(Group).where(Group.name == "Viewers"))).scalar_one()

        password_hash = get_password_hash("password")

        # Create users
        admin_user = User(username="admin_lib", password_hash=password_hash, role="admin", is_active=True)
        admin_user.groups.append(admin_group)

        operator_user = User(username="operator_lib", password_hash=password_hash, is_active=True)
        operator_user.groups.append(operator_group)

        viewer_user = User(username="viewer_lib", password_hash=password_hash, is_active=True)
        viewer_user.groups.append(viewer_group)

        db_session.add_all([admin_user, operator_user, viewer_user])
        await db_session.commit()

        # Create tokens
        admin_token = create_access_token(data={"sub": admin_user.username})
        operator_token = create_access_token(data={"sub": operator_user.username})
        viewer_token = create_access_token(data={"sub": viewer_user.username})

        return {
            "admin_user": admin_user,
            "operator_user": operator_user,
            "viewer_user": viewer_user,
            "admin_token": admin_token,
            "operator_token": operator_token,
            "viewer_token": viewer_token,
        }

    @pytest.fixture
    async def test_file(self, db_session, auth_setup):
        """Create a test file owned by the operator user."""
        from backend.app.models.library import LibraryFile

        operator_user = auth_setup["operator_user"]
        lib_file = LibraryFile(
            filename="test.txt",
            file_path="data/archive/library/files/test.txt",
            file_type="txt",
            file_size=100,
            created_by_id=operator_user.id,
        )
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)
        return lib_file

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_requires_library_read(self, async_client: AsyncClient, db_session, auth_setup):
        """Verify list_files requires library:read permission."""
        viewer_token = auth_setup["viewer_token"]

        # Viewers have library:read, should succeed
        response = await async_client.get("/api/v1/library/files", headers={"Authorization": f"Bearer {viewer_token}"})
        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_files_denied_without_permission(self, async_client: AsyncClient, db_session):
        """Verify list_files denied without auth when auth is enabled."""
        from backend.app.models.settings import Settings

        # Enable auth
        settings = Settings(key="auth_enabled", value="true")
        db_session.add(settings)
        await db_session.commit()

        # Request without token should fail
        response = await async_client.get("/api/v1/library/files")
        assert response.status_code == 401

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_file_own_by_owner(self, async_client: AsyncClient, db_session, auth_setup, test_file):
        """Verify operator can delete their own files."""
        from pathlib import Path

        # Create actual file on disk so delete doesn't fail
        from backend.app.core.config import settings as app_settings

        file_path = Path(app_settings.base_dir) / test_file.file_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("test content")

        operator_token = auth_setup["operator_token"]

        response = await async_client.delete(
            f"/api/v1/library/files/{test_file.id}", headers={"Authorization": f"Bearer {operator_token}"}
        )
        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_file_own_denied_for_others_file(self, async_client: AsyncClient, db_session, auth_setup):
        """Verify operator cannot delete files owned by others."""
        # Create another operator user with a file
        from sqlalchemy import select

        from backend.app.core.auth import create_access_token
        from backend.app.models.group import Group
        from backend.app.models.library import LibraryFile
        from backend.app.models.user import User

        operator_group = (await db_session.execute(select(Group).where(Group.name == "Operators"))).scalar_one()

        from backend.app.core.auth import get_password_hash as get_pw_hash

        other_user = User(username="other_op", password_hash=get_pw_hash("password"), is_active=True)
        other_user.groups.append(operator_group)
        db_session.add(other_user)
        await db_session.commit()
        await db_session.refresh(other_user)

        # Create file owned by other user
        other_file = LibraryFile(
            filename="other.txt",
            file_path="data/archive/library/files/other.txt",
            file_type="txt",
            file_size=100,
            created_by_id=other_user.id,
        )
        db_session.add(other_file)
        await db_session.commit()
        await db_session.refresh(other_file)

        # Original operator should not be able to delete it
        operator_token = auth_setup["operator_token"]
        response = await async_client.delete(
            f"/api/v1/library/files/{other_file.id}", headers={"Authorization": f"Bearer {operator_token}"}
        )
        assert response.status_code == 403
        assert "your own files" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_file_admin_can_delete_any(self, async_client: AsyncClient, db_session, auth_setup):
        """Verify admin can delete any file."""
        from pathlib import Path

        from backend.app.core.config import settings as app_settings
        from backend.app.models.library import LibraryFile

        # Create file owned by operator
        operator_user = auth_setup["operator_user"]
        lib_file = LibraryFile(
            filename="admin_can_delete.txt",
            file_path="data/archive/library/files/admin_can_delete.txt",
            file_type="txt",
            file_size=100,
            created_by_id=operator_user.id,
        )
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)

        # Create actual file on disk
        file_path = Path(app_settings.base_dir) / lib_file.file_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("test content")

        # Admin should be able to delete it
        admin_token = auth_setup["admin_token"]
        response = await async_client.delete(
            f"/api/v1/library/files/{lib_file.id}", headers={"Authorization": f"Bearer {admin_token}"}
        )
        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_viewer_cannot_delete_files(self, async_client: AsyncClient, db_session, auth_setup, test_file):
        """Verify viewer cannot delete any files."""
        viewer_token = auth_setup["viewer_token"]

        response = await async_client.delete(
            f"/api/v1/library/files/{test_file.id}", headers={"Authorization": f"Bearer {viewer_token}"}
        )
        # Viewers don't have delete_own or delete_all permissions
        assert response.status_code == 403

    # ---------- #1832: API-key curation under can_manage_library ----------
    #
    # require_ownership_permission gates API keys on `all_perm`, but the
    # library deliberately split UPDATE_OWN/DELETE_OWN (allowed under
    # can_manage_library) from UPDATE_ALL/DELETE_ALL (previously denied).
    # That made the entire curation surface (DELETE, PUT rename, POST move)
    # unreachable for API keys, including for files the key's owner uploaded.
    # The fix folds UPDATE_ALL/DELETE_ALL into can_manage_library so the
    # checker passes; LIBRARY_PURGE stays admin-only.

    @pytest.fixture
    async def manage_library_key(self, db_session, auth_setup):
        """Mint an API key owned by the admin user with can_manage_library."""
        from backend.app.core.auth import generate_api_key
        from backend.app.models.api_key import APIKey

        admin = auth_setup["admin_user"]
        full_key, key_hash, key_prefix = generate_api_key()
        row = APIKey(
            name="lib-curation",
            key_hash=key_hash,
            key_prefix=key_prefix,
            user_id=admin.id,
            can_manage_library=True,
        )
        db_session.add(row)
        await db_session.commit()
        return full_key

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_apikey_with_manage_library_can_delete_file(
        self, async_client: AsyncClient, db_session, auth_setup, test_file, manage_library_key
    ):
        """Pre-#1832 this 403'd with "administrative operations" because
        LIBRARY_DELETE_ALL wasn't in _APIKEY_SCOPE_BY_PERMISSION."""
        from pathlib import Path

        from backend.app.core.config import settings as app_settings

        # Materialise the file on disk so the delete handler doesn't 500 on
        # the path it tries to unlink.
        file_path = Path(app_settings.base_dir) / test_file.file_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("test content")

        response = await async_client.delete(
            f"/api/v1/library/files/{test_file.id}",
            headers={"X-API-Key": manage_library_key},
        )
        assert response.status_code == 200, response.text

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_apikey_with_manage_library_can_rename_file(
        self, async_client: AsyncClient, db_session, auth_setup, test_file, manage_library_key
    ):
        """PUT /library/files/{id} is gated on LIBRARY_UPDATE_ALL/OWN. Same
        #1832 path as delete."""
        response = await async_client.put(
            f"/api/v1/library/files/{test_file.id}",
            headers={"X-API-Key": manage_library_key},
            json={"filename": "renamed.txt"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["filename"] == "renamed.txt"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_apikey_with_manage_library_can_move_file(
        self, async_client: AsyncClient, db_session, auth_setup, test_file, manage_library_key
    ):
        """POST /library/files/move (bulk) is gated on LIBRARY_UPDATE_ALL/OWN
        — same checker, same #1832 path."""
        # Create a target folder the move can land in.
        from backend.app.models.library import LibraryFolder

        folder = LibraryFolder(name="target")
        db_session.add(folder)
        await db_session.commit()
        await db_session.refresh(folder)

        response = await async_client.post(
            "/api/v1/library/files/move",
            headers={"X-API-Key": manage_library_key},
            json={"file_ids": [test_file.id], "folder_id": folder.id},
        )
        assert response.status_code == 200, response.text

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_apikey_without_manage_library_still_blocked(
        self, async_client: AsyncClient, db_session, auth_setup, test_file
    ):
        """Regression guard: a key WITHOUT can_manage_library must still get
        403 — the fix widens the allowed-permission set, it doesn't bypass
        the per-key scope check."""
        from backend.app.core.auth import generate_api_key
        from backend.app.models.api_key import APIKey

        admin = auth_setup["admin_user"]
        full_key, key_hash, key_prefix = generate_api_key()
        row = APIKey(
            name="read-only",
            key_hash=key_hash,
            key_prefix=key_prefix,
            user_id=admin.id,
            can_read_status=True,
            can_manage_library=False,
        )
        db_session.add(row)
        await db_session.commit()

        response = await async_client.delete(
            f"/api/v1/library/files/{test_file.id}",
            headers={"X-API-Key": full_key},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_apikey_with_manage_library_still_cannot_purge(
        self, async_client: AsyncClient, db_session, auth_setup, manage_library_key
    ):
        """LIBRARY_PURGE deliberately stays in _APIKEY_DENIED_PERMISSIONS as
        a genuinely destructive op that bypasses the soft-delete window.
        can_manage_library does NOT grant it."""
        response = await async_client.post(
            "/api/v1/library/purge",
            headers={"X-API-Key": manage_library_key},
            json={"days_in_trash": 30},
        )
        assert response.status_code == 403


class TestPrintFileUploadValidation:
    """#1401: pre-flight rejection of unprintable uploads at the library +
    archive routes. Smoke tests the shared ``validate_print_file_upload``
    helper through both surfaces a user can reach with a drag-drop."""

    def _valid_3mf_bytes(self, name: str = "Metadata/plate_1.gcode") -> bytes:
        """Build a minimal-but-real zip with the gcode-3mf magic in it so
        the validator's ``startswith(b"PK\\x03\\x04")`` check passes."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(name, "; G-code\nG28\n")
        return buf.getvalue()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_rejects_raw_gcode_upload(self, async_client: AsyncClient, db_session):
        """``Foo.gcode`` direct uploads are blocked at the library route —
        the dispatcher would otherwise append ``.3mf`` and ship raw gcode
        to the printer as a fake 3MF."""
        files = {"file": ("plate_1.gcode", b"; raw gcode\nG28\n", "application/octet-stream")}
        response = await async_client.post("/api/v1/library/files", files=files)
        assert response.status_code == 400
        # Error message must name the actual remedy, not just say "invalid".
        assert "gcode.3mf" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_rejects_non_zip_3mf_upload(self, async_client: AsyncClient, db_session):
        """A ``.3mf`` upload whose body isn't a zip is rejected — covers
        raw gcode renamed to .3mf, corrupted downloads, etc."""
        files = {"file": ("model.3mf", b"; raw gcode\nG28\n", "application/octet-stream")}
        response = await async_client.post("/api/v1/library/files", files=files)
        assert response.status_code == 400
        assert "ZIP container" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_rejects_non_zip_gcode_3mf_upload(self, async_client: AsyncClient, db_session):
        """The compound-extension ``.gcode.3mf`` case is gated by the same
        zip-magic check — splitext returns just ``.3mf``, but the suffix
        match covers both."""
        files = {"file": ("plate_1.gcode.3mf", b"; raw gcode\nG28\n", "application/octet-stream")}
        response = await async_client.post("/api/v1/library/files", files=files)
        assert response.status_code == 400
        assert "ZIP container" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_accepts_valid_gcode_3mf_upload(self, async_client: AsyncClient, db_session):
        """A real ``.gcode.3mf`` zip uploads successfully — the existing
        happy path is not regressed by the new validation.

        T-147 follow-up: also pins the response/DB ``file_size`` and
        ``file_hash`` to the pre-streaming values (``len(content)`` and a
        whole-content ``sha256``) now that the route streams the upload to
        disk and hashes it incrementally instead of reading it fully into
        memory first.
        """
        import hashlib

        from sqlalchemy import select

        from backend.app.models.library import LibraryFile

        content = self._valid_3mf_bytes()
        files = {
            "file": (
                "plate_1.gcode.3mf",
                content,
                "application/zip",
            )
        }
        response = await async_client.post("/api/v1/library/files", files=files)
        assert response.status_code == 200
        result = response.json()
        assert result["filename"] == "plate_1.gcode.3mf"
        assert result["file_size"] == len(content)

        row = (await db_session.execute(select(LibraryFile).where(LibraryFile.id == result["id"]))).scalar_one()
        assert row.file_hash == hashlib.sha256(content).hexdigest()
        assert row.file_size == len(content)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_upload_classifies_gcode_3mf_as_compound(self, async_client: AsyncClient, db_session):
        """#1600 follow-up: upload path used to strip to the trailing
        extension and store ``file_type='3mf'`` for sliced outputs, while
        the external-folder scan stored ``file_type='gcode.3mf'``. Now
        every ingest path goes through ``classify_file_type`` and
        produces the canonical compound name."""
        files = {
            "file": (
                "sliced.gcode.3mf",
                self._valid_3mf_bytes(),
                "application/zip",
            )
        }
        response = await async_client.post("/api/v1/library/files", files=files)
        assert response.status_code == 200
        assert response.json()["file_type"] == "gcode.3mf"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_get_gcode_endpoint_accepts_compound_file_type(self, async_client: AsyncClient, db_session):
        """#1600 follow-up: pre-fix, ``GET /files/{id}/gcode`` only handled
        ``file_type`` of ``gcode`` or ``3mf`` and 400'd on a row whose
        ``file_type`` was ``gcode.3mf`` — exactly the rows the external-
        folder scan was creating. The gate now treats both as 3MF and
        unzips the embedded gcode the same way."""
        from backend.app.models.library import LibraryFile

        # Persist a real `.gcode.3mf` zip under file_type='gcode.3mf' so
        # the endpoint hits the new branch.
        with tempfile.NamedTemporaryFile(suffix=".gcode.3mf", delete=False) as tmp:
            tmp.write(self._valid_3mf_bytes(name="Metadata/plate_1.gcode"))
            tmp_path = tmp.name

        lib_file = LibraryFile(
            filename="sliced.gcode.3mf",
            file_path=tmp_path,
            file_type="gcode.3mf",
            file_size=Path(tmp_path).stat().st_size,
        )
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)

        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/gcode")
        assert response.status_code == 200
        assert b"G28" in response.content

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_get_gcode_recovers_legacy_gcode_type_for_3mf(self, async_client: AsyncClient, db_session):
        """#1709 regression guard. Before the fix, ``slice_and_persist``
        wrote a `.gcode.3mf` ZIP container to disk but stored the row with
        ``file_type='gcode'`` — the preview endpoint then streamed the
        ZIP body as ``text/plain`` and the embedded G-code viewer saw
        ``PK\\x03\\x04...`` instead of the toolpath. New sliced rows now
        store ``file_type='gcode.3mf'``; rows already written under the
        bug self-heal because the endpoint also detects the ZIP via the
        ``.gcode.3mf`` filename suffix when the column is still legacy."""
        from backend.app.models.library import LibraryFile

        with tempfile.NamedTemporaryFile(suffix=".gcode.3mf", delete=False) as tmp:
            tmp.write(self._valid_3mf_bytes(name="Metadata/plate_1.gcode"))
            tmp_path = tmp.name

        lib_file = LibraryFile(
            filename="legacy-sliced.gcode.3mf",
            file_path=tmp_path,
            file_type="gcode",
            file_size=Path(tmp_path).stat().st_size,
        )
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)

        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/gcode")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert b"G28" in response.content
        # The whole point of #1709: must NOT be ZIP bytes shoved at the viewer.
        assert not response.content.startswith(b"PK")

    async def _multi_plate_file(self, db_session):
        """A two-plate `.gcode.3mf` written plate 2 first, as Bambu Studio does.

        The member order is copied from the file this was reported on — taking
        the first `.gcode` in the zip opened plate 2.
        """
        from backend.app.models.library import LibraryFile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Metadata/plate_2.gcode", "; plate two\nG28\n")
            zf.writestr("Metadata/plate_1.gcode", "; plate one\nG28\n")
        with tempfile.NamedTemporaryFile(suffix=".gcode.3mf", delete=False) as tmp:
            tmp.write(buf.getvalue())
            tmp_path = tmp.name

        lib_file = LibraryFile(
            filename="two-plates.gcode.3mf",
            file_path=tmp_path,
            file_type="gcode.3mf",
            file_size=Path(tmp_path).stat().st_size,
        )
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)
        return lib_file

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_gcode_serves_the_requested_plate(self, async_client: AsyncClient, db_session):
        """The viewer has always sent ``?plate=``; this route took no such
        parameter, and FastAPI drops unknown query parameters without a word —
        so picking a plate did nothing at all."""
        lib_file = await self._multi_plate_file(db_session)

        first = await async_client.get(f"/api/v1/library/files/{lib_file.id}/gcode?plate=1")
        second = await async_client.get(f"/api/v1/library/files/{lib_file.id}/gcode?plate=2")

        assert first.status_code == 200
        assert b"plate one" in first.content
        assert second.status_code == 200
        assert b"plate two" in second.content

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_gcode_without_a_plate_serves_the_first_plate(self, async_client: AsyncClient, db_session):
        """Not the first member in the zip — that is plate 2 in this file, and
        opening a multi-plate file from the File Manager passes no plate."""
        lib_file = await self._multi_plate_file(db_session)

        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/gcode")

        assert response.status_code == 200
        assert b"plate one" in response.content

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_gcode_rejects_a_plate_the_file_does_not_hold(self, async_client: AsyncClient, db_session):
        """404 rather than quietly rendering some other plate."""
        lib_file = await self._multi_plate_file(db_session)

        missing = await async_client.get(f"/api/v1/library/files/{lib_file.id}/gcode?plate=3")
        zeroth = await async_client.get(f"/api/v1/library/files/{lib_file.id}/gcode?plate=0")

        assert missing.status_code == 404
        assert zeroth.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_still_accepts_non_print_extensions(self, async_client: AsyncClient, db_session):
        """STL / image / other non-print uploads bypass the validator
        entirely — Fenrir is also a library, not just a print dispatcher."""
        files = {"file": ("model.stl", b"solid test\nendsolid test", "application/octet-stream")}
        response = await async_client.post(
            "/api/v1/library/files", files=files, params={"generate_stl_thumbnails": "false"}
        )
        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_archive_upload_rejects_non_zip(self, async_client: AsyncClient, db_session):
        """``POST /archives/upload`` shares the same validator — covers the
        manual archive-upload entry point too."""
        files = {"file": ("model.3mf", b"; raw gcode\nG28\n", "application/octet-stream")}
        response = await async_client.post("/api/v1/archives/upload", files=files)
        assert response.status_code == 400
        assert "ZIP container" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_archive_bulk_upload_collects_per_file_errors(self, async_client: AsyncClient, db_session):
        """The bulk-archive route reports validation failures per file and
        continues processing the remaining items — one bad upload in a
        10-file drag-drop must not abort the whole batch."""
        good = self._valid_3mf_bytes()
        bad = b"; raw gcode\nG28\n"
        # httpx multipart with a list-of-tuples preserves order + same field name.
        files = [
            ("files", ("good.3mf", good, "application/zip")),
            ("files", ("bad.3mf", bad, "application/octet-stream")),
        ]
        response = await async_client.post("/api/v1/archives/upload-bulk", files=files)
        assert response.status_code == 200
        body = response.json()
        # The bulk route's archive_print may still reject the "good" file
        # downstream (no printer match, etc.) — we don't care about that
        # here; what matters is the bad file lands in `errors` with the
        # validator's message and the route didn't 500.
        assert body["failed"] >= 1
        bad_errors = [e for e in body["errors"] if e["filename"] == "bad.3mf"]
        assert bad_errors, body
        assert "ZIP container" in bad_errors[0]["error"]


def _isolate_library_files_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Patch the route's file-storage directory to a per-test ``tmp_path``.

    ``get_library_files_dir()`` resolves through ``app_settings.archive_dir``,
    which is fixed at process-import time from ``DATA_DIR`` and never
    re-read — so every test in a pytest process (and every xdist worker
    sharing the repo) otherwise shares one real, on-disk directory. Any
    other test that legitimately writes a file there between a snapshot and
    its assertion makes the size-cap tests below flaky (T-161). Patching the
    route's module-level reference instead gives each test its own
    directory that only *that* test's request can touch.
    """
    isolated_dir = tmp_path / "library_files"
    isolated_dir.mkdir()
    monkeypatch.setattr("backend.app.api.routes.library.get_library_files_dir", lambda: isolated_dir)
    return isolated_dir


@contextlib.contextmanager
def _assert_directory_unchanged(directory: Path, message: str):
    """Snapshot ``directory`` on entry and assert it is unchanged on exit.

    Factors out the repeated ``before = set(files_dir.iterdir())`` /
    ``assert set(files_dir.iterdir()) == before`` pattern shared by the
    size-cap rejection tests below.
    """
    before = set(directory.iterdir())
    yield
    assert set(directory.iterdir()) == before, message


@pytest.mark.asyncio
@pytest.mark.integration
class TestLibraryUploadSizeCap:
    """T-147: ``POST /library/files`` streams the upload to disk in bounded
    chunks and rejects it with 413 once it crosses
    ``settings.library_max_upload_bytes``, instead of reading the whole body
    into memory with no cap at all."""

    async def test_upload_over_declared_size_cap_is_rejected(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """A body whose real (and therefore reported ``file.size``) length
        exceeds a small test cap is rejected before any file or DB row is
        created."""
        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)
        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        with _assert_directory_unchanged(files_dir, "no file should reach disk when the declared size exceeds the cap"):
            files = {"file": ("big.stl", b"x" * 500, "application/octet-stream")}
            response = await async_client.post("/api/v1/library/files", files=files)

            assert response.status_code == 413
            assert "100" in response.json()["detail"]

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == []

    async def test_upload_exceeding_cap_mid_stream_is_rejected_and_cleaned_up(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """When the declared size can't be trusted (a misdeclared or
        unknown-length body), the running byte count accumulated while
        streaming to disk must still catch an oversized upload and delete
        the partial file — the whole point of streaming instead of trusting
        ``file.size`` alone."""
        from sqlalchemy import select
        from starlette.datastructures import UploadFile as StarletteUploadFile

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)

        # Simulate a misdeclared/unknown-length upload: starlette normally
        # accumulates the real size into `UploadFile.size` as it parses the
        # multipart body, so patch `write` to forget it happened, leaving
        # `size` at its initial (too-small) value.
        original_write = StarletteUploadFile.write

        async def _write_then_forget_size(self, data: bytes) -> None:
            await original_write(self, data)
            self.size = 0

        monkeypatch.setattr(StarletteUploadFile, "write", _write_then_forget_size)

        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        with _assert_directory_unchanged(
            files_dir, "the partial file must be removed once the streamed cap is crossed"
        ):
            files = {"file": ("big.stl", b"x" * 500, "application/octet-stream")}
            response = await async_client.post("/api/v1/library/files", files=files)

            assert response.status_code == 413
            assert "100" in response.json()["detail"]

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == []

    async def test_upload_setting_honoured_when_raised(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """Raising the cap above the payload size lets the upload succeed —
        confirms the cap is actually read from settings at request time, not
        hardcoded.

        Also proves the isolation helper used by the rejection tests above
        actually redirects this route's writes: if patching
        ``get_library_files_dir`` did nothing, the file below would land in
        the real library directory instead of ``files_dir``, and this
        assertion would fail — so a regression that broke the patch would be
        caught here rather than silently making the rejection tests vacuous.
        """
        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_upload_bytes", 10_000)
        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        payload = b"solid test\nendsolid test"
        files = {"file": ("test.stl", payload, "application/octet-stream")}
        response = await async_client.post("/api/v1/library/files", files=files)

        assert response.status_code == 200
        assert response.json()["file_size"] == len(payload)

        row = (
            await db_session.execute(select(LibraryFile).where(LibraryFile.id == response.json()["id"]))
        ).scalar_one()
        assert Path(row.file_path).parent == files_dir, "the upload should have been written into the patched dir"

    async def test_upload_empty_file_still_runs_content_validator_once(self, async_client: AsyncClient, db_session):
        """A zero-byte upload never enters the ``while chunk := ...`` loop —
        the content-sniffing validator (#1401) must still run once against
        an empty payload afterwards, matching the pre-streaming behaviour
        where ``content`` was simply ``b""``."""
        files = {"file": ("empty.stl", b"", "application/octet-stream")}
        response = await async_client.post("/api/v1/library/files", files=files)

        assert response.status_code == 200
        assert response.json()["file_size"] == 0

    async def test_upload_larger_than_one_chunk_hashes_across_chunk_boundary(
        self, async_client: AsyncClient, db_session
    ):
        """A body bigger than the 1 MiB read chunk exercises the loop's
        second iteration — the magic-byte validator must not re-run (it
        already validated the first chunk), and hashing/byte-counting must
        stay correct across the chunk boundary."""
        import hashlib

        from sqlalchemy import select

        from backend.app.models.library import LibraryFile

        payload = b"a" * (1 << 20) + b"b" * 1024  # bigger than one 1 MiB chunk
        files = {"file": ("big.stl", payload, "application/octet-stream")}
        response = await async_client.post("/api/v1/library/files", files=files)

        assert response.status_code == 200
        result = response.json()
        assert result["file_size"] == len(payload)

        row = (await db_session.execute(select(LibraryFile).where(LibraryFile.id == result["id"]))).scalar_one()
        assert row.file_hash == hashlib.sha256(payload).hexdigest()
        assert row.file_size == len(payload)


@pytest.mark.asyncio
@pytest.mark.integration
class TestLibraryUploadContentLengthGate:
    """T-166: ``POST /library/files`` and ``POST /library/files/extract-zip``
    reject a body whose declared ``Content-Length`` already exceeds
    ``library_max_upload_bytes`` (plus a small multipart-overhead margin)
    before Starlette spools it to disk — but only *after* the caller has
    been authenticated and authorized exactly as the route's own dependency
    would, so an unauthenticated or unauthorized caller learns nothing about
    the cap (user-approved 2026-09-14).

    A first attempt at this (dropped, commit c4035908e) put the size check
    ahead of authentication and was rejected by the verifier for exactly
    that reason — ``test_over_cap_content_length_with_bogus_api_key_is_still_401_not_413``
    below is that regression test; it fails against the dropped patch.
    """

    @pytest.fixture
    async def upload_auth_setup(self, db_session):
        """A caller with LIBRARY_UPLOAD (admin) and one without it (viewer),
        with the ``auth_enabled`` setting turned on in the DB — the same
        shape ``TestLibraryPermissions.auth_setup`` uses elsewhere in this
        file."""
        from sqlalchemy import select

        from backend.app.core.auth import create_access_token, get_password_hash
        from backend.app.models.group import Group
        from backend.app.models.settings import Settings
        from backend.app.models.user import User

        db_session.add(Settings(key="auth_enabled", value="true"))
        await db_session.commit()

        admin_group = (await db_session.execute(select(Group).where(Group.name == "Administrators"))).scalar_one()
        viewer_group = (await db_session.execute(select(Group).where(Group.name == "Viewers"))).scalar_one()

        password_hash = get_password_hash("password")
        admin_user = User(username="admin_cl_gate", password_hash=password_hash, role="admin", is_active=True)
        admin_user.groups.append(admin_group)
        viewer_user = User(username="viewer_cl_gate", password_hash=password_hash, is_active=True)
        viewer_user.groups.append(viewer_group)

        db_session.add_all([admin_user, viewer_user])
        await db_session.commit()

        return {
            "admin_token": create_access_token(data={"sub": admin_user.username}),
            "viewer_token": create_access_token(data={"sub": viewer_user.username}),
        }

    async def test_over_cap_content_length_rejected_before_body_is_spooled_for_authorized_caller(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path, upload_auth_setup
    ):
        """A Content-Length far above the cap must be rejected without ever
        calling ``_stream_upload_to_path`` — i.e. before a single byte of
        the upload reaches disk — once the caller has already been
        authenticated and authorized to upload."""
        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)

        def _fail_if_called(*_args, **_kwargs):
            raise AssertionError("_stream_upload_to_path must not run when the Content-Length gate rejects the body")

        monkeypatch.setattr("backend.app.api.routes.library._stream_upload_to_path", _fail_if_called)
        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        with _assert_directory_unchanged(files_dir, "the body must never be spooled once the gate rejects it"):
            files = {"file": ("big.stl", b"x" * 20_000, "application/octet-stream")}
            response = await async_client.post(
                "/api/v1/library/files",
                files=files,
                headers={"Authorization": f"Bearer {upload_auth_setup['admin_token']}"},
            )

            assert response.status_code == 413
            assert response.json()["detail"] == "Upload exceeds the maximum size of 100 bytes"

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == []

    async def test_over_cap_content_length_with_bogus_api_key_is_still_401_not_413(
        self, async_client: AsyncClient, monkeypatch, tmp_path, upload_auth_setup
    ):
        """Regression test for the dropped first attempt (commit
        c4035908e): with auth enabled, a bogus API key must still get the
        same 401 it gets today — the same response
        ``require_permission_if_auth_enabled`` produces for any other
        route — never the 413 that would leak the configured cap to a
        caller who has not even authenticated yet. This is the exact
        request shape the verifier used to fail the dropped patch (it
        turned into a 413 echoing the cap there); it must fail if run
        against that patch."""
        from backend.app.core.config import settings

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)
        _isolate_library_files_dir(monkeypatch, tmp_path)

        files = {"file": ("big.stl", b"x" * 20_000, "application/octet-stream")}
        response = await async_client.post("/api/v1/library/files", files=files, headers={"X-API-Key": "bb_bogus"})

        assert response.status_code == 401
        assert response.json()["detail"] == "Authentication required"

    async def test_over_cap_content_length_with_caller_lacking_permission_is_still_403_not_413(
        self, async_client: AsyncClient, monkeypatch, tmp_path, upload_auth_setup
    ):
        """A caller who is authenticated but lacks ``library:upload`` (a
        Viewer) must still get the same 403 the in-route dependency
        produces today, not the 413 from the Content-Length gate."""
        from backend.app.core.config import settings

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)
        _isolate_library_files_dir(monkeypatch, tmp_path)

        files = {"file": ("big.stl", b"x" * 20_000, "application/octet-stream")}
        response = await async_client.post(
            "/api/v1/library/files",
            files=files,
            headers={"Authorization": f"Bearer {upload_auth_setup['viewer_token']}"},
        )

        assert response.status_code == 403
        assert response.json()["detail"] == "Missing required permissions: library:upload"

    async def test_over_cap_content_length_rejected_before_zip_body_is_spooled(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """Same gate, same proof, for the ``extract-zip`` route's ZIP-body
        upload step (auth disabled — the default in this test suite — so
        this exercises the size gate itself, not the auth ordering, which
        is covered above)."""
        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)

        def _fail_if_called(*_args, **_kwargs):
            raise AssertionError("_stream_upload_to_path must not run when the Content-Length gate rejects the body")

        monkeypatch.setattr("backend.app.api.routes.library._stream_upload_to_path", _fail_if_called)
        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        with _assert_directory_unchanged(files_dir, "the body must never be spooled once the gate rejects it"):
            files = {"file": ("test.zip", b"x" * 20_000, "application/zip")}
            response = await async_client.post("/api/v1/library/files/extract-zip", files=files)

            assert response.status_code == 413
            assert response.json()["detail"] == "Upload exceeds the maximum size of 100 bytes"

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == []

    async def test_content_length_just_under_cap_still_succeeds(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """A file just under the cap has a whole-request Content-Length
        slightly *above* the raw cap once multipart boundary/header overhead
        is counted — the gate's overhead margin must not treat that as an
        over-cap body, or every upload near the cap would start failing."""
        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_upload_bytes", 5000)
        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        payload = b"x" * 4950  # under the 5000-byte cap, but the multipart
        # envelope around it (boundary + headers) pushes the request's own
        # Content-Length a little past 5000.
        files = {"file": ("test.stl", payload, "application/octet-stream")}
        response = await async_client.post("/api/v1/library/files", files=files)

        assert response.status_code == 200
        assert response.json()["file_size"] == len(payload)

        row = (
            await db_session.execute(select(LibraryFile).where(LibraryFile.id == response.json()["id"]))
        ).scalar_one()
        assert Path(row.file_path).parent == files_dir

    async def test_over_cap_total_body_rejects_even_when_file_part_itself_is_under_cap(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """The gate has no way to see where the ``file`` part ends before the
        body is parsed, so it measures the WHOLE request's declared
        ``Content-Length`` against the cap plus the overhead allowance, not
        just the ``file`` part's size the in-route check measures. A request
        whose ``file`` part is itself comfortably under the cap, but which
        also carries an additional multipart part large enough to push the
        total body past cap + the allowance, is rejected here even though
        the in-route check would have accepted it (it silently discards any
        part beyond ``file``, which is the only body field either upload
        route declares). No shipped client ever sends more than that one
        ``file`` part, so this is a real but unreachable-by-contract
        difference — see BASELINE-CHANGELOG.md."""
        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)
        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        with _assert_directory_unchanged(files_dir, "the body must never be spooled once the gate rejects it"):
            files = {
                "file": ("small.stl", b"solid test\nendsolid test", "application/octet-stream"),
                "extra_part_no_route_declares": ("junk.bin", b"y" * 20_000, "application/octet-stream"),
            }
            response = await async_client.post("/api/v1/library/files", files=files)

            assert response.status_code == 413
            assert response.json()["detail"] == "Upload exceeds the maximum size of 100 bytes"

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == []

    async def test_missing_content_length_still_rejected_by_in_route_check_when_oversized(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """No ``Content-Length`` header (e.g. a chunked/unknown-length
        request) skips the new gate entirely and falls through to today's
        behaviour: the in-route check in ``_stream_upload_to_path`` still
        catches an oversized upload, with the same status and detail as
        before this change."""
        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)
        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        with _assert_directory_unchanged(files_dir, "no file should reach disk when the streamed size exceeds the cap"):
            files = {"file": ("big.stl", b"x" * 500, "application/octet-stream")}
            response = await _post_multipart_without_content_length(async_client, "/api/v1/library/files", files)

            assert response.status_code == 413
            assert response.json()["detail"] == "Upload exceeds the maximum size of 100 bytes"

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == []

    async def test_missing_content_length_still_succeeds_when_under_cap(
        self, async_client: AsyncClient, db_session, tmp_path, monkeypatch
    ):
        """No ``Content-Length`` header and a body under the cap must behave
        exactly as a normal upload."""
        from sqlalchemy import select

        from backend.app.models.library import LibraryFile

        payload = b"solid test\nendsolid test"
        files = {"file": ("test.stl", payload, "application/octet-stream")}
        response = await _post_multipart_without_content_length(async_client, "/api/v1/library/files", files)

        assert response.status_code == 200
        assert response.json()["file_size"] == len(payload)

        row = (
            await db_session.execute(select(LibraryFile).where(LibraryFile.id == response.json()["id"]))
        ).scalar_one()
        assert row.file_size == len(payload)

    # --- The four remaining shapes the verifier used against the dropped
    # first attempt. These document what this fix can and cannot preserve:
    # body-dependent validation (file type, folder existence, filename,
    # missing field) all need the parsed body, which this gate exists to
    # avoid touching, so when a request is BOTH over-cap AND malformed, the
    # 413 still wins — this is the "remaining ordering change" called out
    # in BASELINE-CHANGELOG.md, not a bug in this fix.

    async def test_over_cap_non_zip_file_to_extract_zip_gets_413_not_400(
        self, async_client: AsyncClient, monkeypatch, tmp_path
    ):
        """Before T-166 this was 400 "Only ZIP files are supported" (the
        in-route check runs on the parsed body); it is now 413 because the
        Content-Length gate runs first and never reaches that check."""
        from backend.app.core.config import settings

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)
        _isolate_library_files_dir(monkeypatch, tmp_path)

        files = {"file": ("not-a-zip.txt", b"x" * 20_000, "text/plain")}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files)

        assert response.status_code == 413
        assert response.json()["detail"] == "Upload exceeds the maximum size of 100 bytes"

    async def test_over_cap_missing_folder_gets_413_not_404(self, async_client: AsyncClient, monkeypatch, tmp_path):
        """Before T-166 this was 404 "Target folder not found" (the
        in-route check needs the parsed ``folder_id`` query param, which
        FastAPI still resolves from the parsed body/query before this
        error — but the Content-Length gate now runs first and short-
        circuits before any of that)."""
        from backend.app.core.config import settings

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)
        _isolate_library_files_dir(monkeypatch, tmp_path)

        files = {"file": ("test.zip", b"x" * 20_000, "application/zip")}
        response = await async_client.post(
            "/api/v1/library/files/extract-zip", files=files, params={"folder_id": 999999}
        )

        assert response.status_code == 413
        assert response.json()["detail"] == "Upload exceeds the maximum size of 100 bytes"

    async def test_over_cap_empty_filename_gets_413_not_400(self, async_client: AsyncClient, monkeypatch, tmp_path):
        """Before T-166 an empty filename was rejected in-route (400/422);
        it is now 413 for the same reason as the other shapes above."""
        from backend.app.core.config import settings

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)
        _isolate_library_files_dir(monkeypatch, tmp_path)

        files = {"file": ("", b"x" * 20_000, "application/octet-stream")}
        response = await async_client.post("/api/v1/library/files", files=files)

        assert response.status_code == 413
        assert response.json()["detail"] == "Upload exceeds the maximum size of 100 bytes"

    async def test_over_cap_missing_file_field_gets_413_not_422(self, async_client: AsyncClient, monkeypatch, tmp_path):
        """Before T-166 a request with no ``file`` field at all was a 422
        (FastAPI's own required-field validation); with a Content-Length
        over the cap it is now 413, for the same reason as the other shapes
        above — the gate runs before the body (and therefore the missing
        field) is ever parsed."""
        from backend.app.core.config import settings

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)
        _isolate_library_files_dir(monkeypatch, tmp_path)

        # No "file" field at all — just enough other multipart data to make
        # the request's own Content-Length exceed the cap.
        files = {"not_file": ("notes.txt", b"x" * 20_000, "text/plain")}
        response = await async_client.post("/api/v1/library/files", files=files)

        assert response.status_code == 413
        assert response.json()["detail"] == "Upload exceeds the maximum size of 100 bytes"


async def _post_multipart_without_content_length(async_client: AsyncClient, url: str, files: dict):
    """Send ``files`` to ``url`` the same way ``async_client.post(url,
    files=files)`` would, except with the ``Content-Length`` header
    stripped: build the request normally (so the multipart body/boundary are
    byte-identical to a real upload), then replay its already-materialised
    body through an async generator, which httpx never assigns a
    Content-Length to (T-166: proves the new gate falls through unchanged
    when the header is absent, e.g. a chunked/unknown-length request)."""
    built = async_client.build_request("POST", url, files=files)
    body_bytes = await built.aread()
    headers = dict(built.headers)
    headers.pop("content-length", None)

    async def _body():
        yield body_bytes

    return await async_client.post(url, content=_body(), headers=headers)


@pytest.mark.asyncio
@pytest.mark.integration
class TestLibraryZipExtractSizeCap:
    """T-155: ``POST /library/files/extract-zip`` streams the ZIP body and
    every entry it extracts instead of decompressing everything fully into
    memory, and rejects archives whose (declared or actual) uncompressed
    size crosses ``settings.library_max_zip_extract_bytes`` with 413."""

    def _make_zip_bytes(self, entries: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, content in entries.items():
                zf.writestr(name, content)
        return buf.getvalue()

    def _patch_mkstemp_capture(self, monkeypatch) -> list[str]:
        """Record every path handed out by ``tempfile.mkstemp`` during the
        request so a test can assert the temp ZIP file was cleaned up."""
        captured: list[str] = []
        original_mkstemp = tempfile.mkstemp

        def _capturing_mkstemp(*args, **kwargs):
            fd, path = original_mkstemp(*args, **kwargs)
            captured.append(path)
            return fd, path

        monkeypatch.setattr(tempfile, "mkstemp", _capturing_mkstemp)
        return captured

    async def test_declared_total_above_cap_is_rejected_before_extraction(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """A ZIP whose entries honestly declare a total bigger than a small
        test cap is rejected up front — nothing is extracted and the
        uploaded ZIP's temp file is removed."""
        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_zip_extract_bytes", 10)
        captured_tmp_paths = self._patch_mkstemp_capture(monkeypatch)
        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        with _assert_directory_unchanged(files_dir, "nothing should be extracted above the declared-size cap"):
            zip_bytes = self._make_zip_bytes({"big.txt": b"x" * 500})
            files = {"file": ("test.zip", zip_bytes, "application/zip")}
            response = await async_client.post("/api/v1/library/files/extract-zip", files=files)

            assert response.status_code == 413
            assert "10" in response.json()["detail"]

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == []
        assert captured_tmp_paths, "the route should have created a temp file for the uploaded ZIP"
        for captured_path in captured_tmp_paths:
            assert not Path(captured_path).exists(), "the temp ZIP file must be cleaned up"

    async def test_lying_header_is_caught_mid_stream_and_rolled_back(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """A ZIP entry whose ``ZipInfo.file_size`` understates its real size
        must still be caught once the actual streamed bytes cross the cap —
        including undoing an earlier entry in the same archive that had
        already been extracted and committed."""
        import zipfile as zipfile_module

        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_zip_extract_bytes", 1000)

        # The route trusts ZipInfo.file_size (from infolist()) only for the
        # upfront declared-size check; extraction itself streams via
        # zf.open(name), which looks the entry up by name and is unaffected
        # by tampering with the *list* infolist() returns. So patching
        # infolist() to report a tiny size while leaving the real per-name
        # lookup untouched reproduces a lying/understated header without
        # corrupting the actual decompression the route relies on.
        class _TinyInfo:
            def __init__(self, filename: str) -> None:
                self.filename = filename
                self.file_size = 1

        original_infolist = zipfile_module.ZipFile.infolist

        def _lying_infolist(self):
            # Fresh, disconnected stand-ins — the real ZipInfo objects that
            # zf.open()/zf.getinfo() look up by name are never mutated, so
            # actual decompression still sees the true size.
            return [_TinyInfo(info.filename) for info in original_infolist(self)]

        monkeypatch.setattr(zipfile_module.ZipFile, "infolist", _lying_infolist)

        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        with _assert_directory_unchanged(
            files_dir,
            "the mid-stream cap breach must roll back every file extracted this request, "
            "including the earlier one already committed",
        ):
            zip_bytes = self._make_zip_bytes(
                {
                    "first.txt": b"a" * 200,  # extracted+committed before the lie is caught
                    "second.txt": b"b" * 5000,  # real size blows past the cap once streamed
                }
            )
            files = {"file": ("test.zip", zip_bytes, "application/zip")}
            response = await async_client.post("/api/v1/library/files/extract-zip", files=files)

            assert response.status_code == 413

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == []

    async def test_lying_header_caught_on_the_very_first_entry(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """Same lying-header scenario as above, but the cap is blown on the
        first entry with nothing extracted yet — the cleanup path must be a
        no-op rather than erroring on an empty ``extracted_this_request``."""
        import zipfile as zipfile_module

        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_zip_extract_bytes", 100)

        class _TinyInfo:
            def __init__(self, filename: str) -> None:
                self.filename = filename
                self.file_size = 1

        original_infolist = zipfile_module.ZipFile.infolist

        def _lying_infolist(self):
            return [_TinyInfo(info.filename) for info in original_infolist(self)]

        monkeypatch.setattr(zipfile_module.ZipFile, "infolist", _lying_infolist)

        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        with _assert_directory_unchanged(files_dir, "nothing should be left behind by a first-entry cap breach"):
            zip_bytes = self._make_zip_bytes({"only.txt": b"z" * 5000})
            files = {"file": ("test.zip", zip_bytes, "application/zip")}
            response = await async_client.post("/api/v1/library/files/extract-zip", files=files)

            assert response.status_code == 413

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == []

    async def test_zip_upload_body_above_upload_cap_is_rejected_before_extraction(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """The ZIP body itself is streamed to disk with the same
        ``library_max_upload_bytes`` cap as the plain upload route (T-147) —
        a body above that cap is rejected before the archive is even
        opened."""
        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_upload_bytes", 100)
        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        with _assert_directory_unchanged(
            files_dir, "nothing should be extracted when the ZIP body itself is oversized"
        ):
            zip_bytes = self._make_zip_bytes({"small.txt": b"hello"}) + b"\x00" * 500
            files = {"file": ("test.zip", zip_bytes, "application/zip")}
            response = await async_client.post("/api/v1/library/files/extract-zip", files=files)

            assert response.status_code == 413
            assert "100" in response.json()["detail"]

        rows = (await db_session.execute(select(LibraryFile))).scalars().all()
        assert rows == []

    async def test_zip_extract_cap_setting_honoured_when_raised(
        self, async_client: AsyncClient, db_session, monkeypatch, tmp_path
    ):
        """Raising ``library_max_zip_extract_bytes`` above the archive's real
        uncompressed size lets extraction succeed — confirms the cap is read
        from settings at request time, not hardcoded.

        Also proves the isolation helper used by the rejection tests above
        actually redirects this route's writes into ``files_dir``, so a
        regression that broke the patch wouldn't leave those tests silently
        vacuous.
        """
        from sqlalchemy import select

        from backend.app.core.config import settings
        from backend.app.models.library import LibraryFile

        monkeypatch.setattr(settings, "library_max_zip_extract_bytes", 10_000)
        files_dir = _isolate_library_files_dir(monkeypatch, tmp_path)

        zip_bytes = self._make_zip_bytes({"ok.txt": b"y" * 2000})
        files = {"file": ("test.zip", zip_bytes, "application/zip")}
        response = await async_client.post("/api/v1/library/files/extract-zip", files=files)

        assert response.status_code == 200
        result = response.json()
        assert result["extracted"] == 1
        assert len(result["errors"]) == 0

        row = (await db_session.execute(select(LibraryFile))).scalar_one()
        assert Path(row.file_path).parent == files_dir, "the extracted entry should have landed in the patched dir"


@pytest.mark.asyncio
@pytest.mark.integration
class TestStreamUploadToPathAbortCleanup:
    """T-179: ``_stream_upload_to_path`` (shared by ``upload_file`` and
    ``extract_zip_file``, T-147/T-155) must remove ``dest_path`` on *any*
    abort while streaming — not only the 413 raised by ``_too_large()`` —
    so a client disconnect, a task cancellation, or a full-disk ``OSError``
    can never leave a truncated file behind. These call the helper directly
    (rather than through the HTTP endpoints used by the size-cap tests
    above) so each test can assert on its own ``tmp_path``-scoped
    ``dest_path`` instead of diffing the whole shared library-files
    directory."""

    @staticmethod
    def _make_upload(chunks: list[bytes], failure: BaseException | None = None):
        """A minimal stand-in for ``fastapi.UploadFile``: yields ``chunks``
        in order, then raises ``failure`` (if given) instead of returning
        ``b""`` to signal end-of-stream."""

        class _FakeUpload:
            size = None

            def __init__(self) -> None:
                self._chunks = list(chunks)

            async def read(self, _n: int) -> bytes:
                if self._chunks:
                    return self._chunks.pop(0)
                if failure is not None:
                    raise failure
                return b""

        return _FakeUpload()

    async def test_client_disconnect_mid_stream_leaves_no_file(self, tmp_path):
        from starlette.requests import ClientDisconnect

        from backend.app.api.routes.library import _stream_upload_to_path

        dest_path = tmp_path / "partial.3mf"
        upload = self._make_upload([b"first-chunk"], failure=ClientDisconnect())

        with pytest.raises(ClientDisconnect):
            await _stream_upload_to_path(upload, dest_path, max_bytes=10_000)

        assert not dest_path.exists(), "a client disconnect mid-stream must not leave a partial file"

    async def test_cancelled_error_mid_stream_leaves_no_file_and_is_not_swallowed(self, tmp_path):
        from backend.app.api.routes.library import _stream_upload_to_path

        dest_path = tmp_path / "partial.3mf"
        upload = self._make_upload([b"first-chunk"], failure=asyncio.CancelledError())

        # CancelledError is a BaseException (not Exception) since Python 3.8;
        # it must propagate unchanged, never converted or swallowed.
        with pytest.raises(asyncio.CancelledError):
            await _stream_upload_to_path(upload, dest_path, max_bytes=10_000)

        assert not dest_path.exists(), "a cancellation mid-stream must not leave a partial file"

    async def test_oserror_from_write_leaves_no_file(self, tmp_path, monkeypatch):
        from backend.app.api.routes.library import _stream_upload_to_path

        dest_path = tmp_path / "partial.3mf"
        upload = self._make_upload([b"first-chunk", b"second-chunk"])

        real_open = open

        def _open_with_failing_write(path, mode="r", *args, **kwargs):
            handle = real_open(path, mode, *args, **kwargs)
            if Path(path) == dest_path and mode == "wb":
                original_write = handle.write

                def _failing_write(data):
                    original_write(data)
                    raise OSError("No space left on device")

                handle.write = _failing_write
            return handle

        monkeypatch.setattr("backend.app.api.routes.library.open", _open_with_failing_write, raising=False)

        with pytest.raises(OSError):
            await _stream_upload_to_path(upload, dest_path, max_bytes=10_000)

        assert not dest_path.exists(), "a write failure (e.g. a full disk) must not leave a partial file"

    async def test_successful_stream_leaves_exactly_its_own_file(self, tmp_path):
        import hashlib

        from backend.app.api.routes.library import _stream_upload_to_path

        dest_path = tmp_path / "ok.3mf"
        payload = b"hello world" * 10
        upload = self._make_upload([payload])
        upload.size = len(payload)

        total_bytes, digest = await _stream_upload_to_path(upload, dest_path, max_bytes=10_000)

        assert total_bytes == len(payload)
        assert digest == hashlib.sha256(payload).hexdigest()
        assert dest_path.read_bytes() == payload
        assert list(tmp_path.iterdir()) == [dest_path]
