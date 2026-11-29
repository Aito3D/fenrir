"""Project files: sections → items → revisions (spec §1.3–§1.5, §2).

Files are normal ``library_files`` rows (so thumbnails, 3D preview and later
printing reuse the library) whose bytes live in the projects space under
``{storage_dir}/{Section}/{Item}/R{n}/``. Filesystem and database move
together: every function that touches the disk commits its own transaction
and undoes the disk change when the commit fails.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import logging
import os
import re
import shutil
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from fastapi import UploadFile
from sqlalchemy import Select, String, cast, delete, func, select, union, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import set_committed_value

from backend.app.api.routes.library import (
    IMAGE_EXTENSIONS,
    _clean_3mf_metadata,
    _stl_render_lock,
    _stream_upload_to_path,
    _without_print_name,
    classify_file_type,
    create_image_thumbnail,
    extract_gcode_thumbnail,
    get_library_thumbnails_dir,
    to_absolute_path,
    to_relative_path,
)
from backend.app.core.config import settings
from backend.app.models.aito_project import AitoProject
from backend.app.models.aito_task import AitoTask
from backend.app.models.aito_task_delivery import AitoTaskDelivery
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile, LibraryFileTag
from backend.app.models.pipeline_run import PipelineRun
from backend.app.models.print_batch import PrintBatch
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.project import Project
from backend.app.models.project_item import REVISION_STATUSES, SECTIONS, SLICE_SLICING, ProjectItem, ProjectRevision
from backend.app.models.project_pin import ProjectRevisionPin
from backend.app.models.user import User
from backend.app.schemas.project_files import (
    DuplicateWarning,
    LineageDelivery,
    LineagePrint,
    ProjectFileOut,
    ProjectItemOut,
    ProjectRevisionOut,
    ProjectSectionOut,
    ProjectTreeResponse,
    RevisionLineage,
    RevisionRef,
)
from backend.app.services import project_storage
from backend.app.services.http_status_error import HttpStatusError
from backend.app.services.pdf_thumbnail import generate_pdf_thumbnail
from backend.app.services.print_file_facts import display_facts
from backend.app.services.project_print_trace import revision_print_counts
from backend.app.services.project_revisions import (
    find_revision_bundle,
    lock_revision_rows,
    revision_label as revision_label,  # re-exported
)
from backend.app.services.project_snapshot import PrintSnapshot, is_3mf, read_print_snapshot
from backend.app.services.project_storage import (
    ENABLED_SECTIONS,
    claim_unique_file_path,
    item_dir,
    move_to_trash,
    revision_dir,
    revision_folder_name,
    sanitize_component,
)
from backend.app.services.stl_thumbnail import MIN_USABLE_STL_BYTES, generate_stl_thumbnail
from backend.app.utils.local_time import utcnow_naive
from backend.app.utils.safe_path import safe_join_under
from backend.app.utils.threemf_tools import classify_3mf

logger = logging.getLogger(__name__)


# Thin wrappers over the filesystem calls whose failure paths are tested: tests patch these module names
# instead of the process-wide os / shutil / Path functions (rename, replace, copystat, move, unlink, rmdir, os.open).
def _replace(src: Path, dest: Path) -> None:
    os.replace(src, dest)


def _rename(src: Path, dest: Path) -> None:
    src.rename(dest)


def _samefile(a: Path, b: Path) -> bool:
    return os.path.samefile(a, b)


def _copystat(src: Path, dest: Path, **kwargs) -> None:
    shutil.copystat(src, dest, **kwargs)


def _move(src: str, dest: str) -> None:
    shutil.move(src, dest)


def _unlink(path: Path, *, missing_ok: bool = False) -> None:
    path.unlink(missing_ok=missing_ok)


def _rmdir(path: Path) -> None:
    path.rmdir()


def _os_open(path: str | Path, flags: int) -> int:
    return os.open(path, flags)


# Meshes above this get a type icon instead of a rendered thumbnail (spec §2.3).
STL_THUMBNAIL_MAX_BYTES = 200 * 1024 * 1024


class ProjectFilesError(HttpStatusError):
    # Declared, not defaulted: only drop_files_on_task sets it (the groups it had already
    # stored when this was raised); the drop route reads it with getattr and still
    # broadcasts when it is non-zero.
    stored_count: int


# One lock per item, held across every operation that writes into or moves the
# item's folder (uploads hold it from the first streamed byte to the commit), so
# a rename, delete or fork never runs under a half-written upload. The app runs
# in a single process; entries vanish once no coroutine holds or awaits them.
_item_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()


def _item_lock(item_id: int) -> asyncio.Lock:
    lock = _item_locks.get(item_id)
    if lock is None:
        lock = asyncio.Lock()
        _item_locks[item_id] = lock
    return lock


async def _claim_storage_dir(db: AsyncSession, project: Project) -> None:
    """Fix the folder name of a project that has none, once, and adopt the stored one.

    A project created before phase 1 may still reach here with no
    ``storage_dir`` (the startup migration fills them, a restored database may
    not have run it yet). The name is claimed with a conditional UPDATE, so
    two uploads that saw different titles cannot each write their own: the
    loser's UPDATE matches no row and the name read back is the winner's. A
    project with a folder name runs no statement.
    """
    if project.storage_dir:
        return
    name = project_storage.storage_dir_name(project.code or f"P-{project.id}", project.name)
    await db.execute(
        update(Project)
        .where(Project.id == project.id, (Project.storage_dir.is_(None)) | (Project.storage_dir == ""))
        .values(storage_dir=name)
        .execution_options(synchronize_session=False, autoflush=False)
    )
    stored = (
        await db.execute(select(Project.storage_dir).where(Project.id == project.id).execution_options(autoflush=False))
    ).scalar_one_or_none()
    if stored:  # a project deleted meanwhile falls through to ensure_project_dir, as before
        set_committed_value(project, "storage_dir", stored)


async def fresh_item(db: AsyncSession, item_id: int) -> ProjectItem:
    """The item as committed now (the caller's copy may predate a rename made while it waited for the lock)."""
    item = (
        await db.execute(select(ProjectItem).where(ProjectItem.id == item_id).execution_options(populate_existing=True))
    ).scalar_one_or_none()
    if item is None:
        raise ProjectFilesError(404, "Item not found")
    return item


async def _fresh_revision(db: AsyncSession, revision_id: int, item_id: int) -> ProjectRevision:
    revision = (
        await db.execute(
            select(ProjectRevision)
            .where(ProjectRevision.id == revision_id, ProjectRevision.item_id == item_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if revision is None:
        raise ProjectFilesError(404, "Revision not found")
    return revision


async def _require_item_unchanged(db: AsyncSession, item_id: int, section: str, name: str) -> None:
    """Right before an upload's DB step: the folder it streamed into must still be the item's."""
    row = (await db.execute(select(ProjectItem.section, ProjectItem.name).where(ProjectItem.id == item_id))).first()
    if row is None or (row.section, row.name) != (section, name):
        raise ProjectFilesError(409, "This item was renamed or deleted during the upload; try again")


def name_key(name: str) -> str:
    """Uniqueness key = what the folder name will be (NFC, forbidden chars and dots stripped), case-folded."""
    return sanitize_component(name.strip(), fallback="").casefold()


def clean_item_name(name: str) -> tuple[str, str]:
    clean = name.strip()[:255]
    key = name_key(clean)
    if not key:
        raise ProjectFilesError(400, "Item name must not be blank")
    return clean, key


_ITEM_NAME_TAKEN = "An item with this name already exists in this section"


def _is_item_name_conflict(exc: IntegrityError) -> bool:
    """``exc`` is the ``uq_project_items_section_name`` violation (PostgreSQL names it, SQLite lists its columns)."""
    return "uq_project_items_section_name" in str(exc) or "project_items.name_key" in str(exc)


async def _require_item_name_free(
    db: AsyncSession, project: Project, section: str, key: str, exclude_id: int | None = None
) -> None:
    query = select(ProjectItem.id).where(
        ProjectItem.project_id == project.id, ProjectItem.section == section, ProjectItem.name_key == key
    )
    if exclude_id is not None:
        query = query.where(ProjectItem.id != exclude_id)
    if (await db.execute(query)).first():
        raise ProjectFilesError(409, _ITEM_NAME_TAKEN)


def require_enabled_section(section: str) -> None:
    """400 unless ``section`` takes new items/files today (``ENABLED_SECTIONS``).
    Items already in a disabled section keep working (rename, delete, fork…)."""
    if section not in ENABLED_SECTIONS:
        raise ProjectFilesError(400, f"Section {section!r} does not accept files for now")


def upload_basename(upload: UploadFile) -> str:
    """The upload's file name without any client-side folder (``/`` or ``\\`` separated); ``""`` when unnamed."""
    return (upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1]


_ONLY_SOURCE = (
    "Only Bambu Studio project files (.3mf) can be added. Sliced files (.gcode.3mf, .gcode) are made by the server."
)
ONE_FILE = "A revision holds one .3mf. Upload each part as its own item."
_SOURCE_REFUSALS = {
    "sliced": "{name} is already sliced. Upload the original .3mf project instead.",
    "no_settings": (
        "{name} has no printer setup. Open it in Bambu Studio, choose the printer, and save it as a project."
    ),
    "unreadable": _ONLY_SOURCE,
}


def require_source_names(uploads: list[UploadFile]) -> None:
    """400 unless every upload is a ``.3mf`` not named ``.gcode.3mf`` (nothing written yet).

    The content check (``classify_3mf``) runs once the file is on disk, in ``_stream_files``."""
    names = [upload_basename(upload).strip().lower() for upload in uploads]
    if any(not name.endswith(".3mf") or name.endswith(".gcode.3mf") for name in names):
        raise ProjectFilesError(400, _ONLY_SOURCE)


def require_one_file(uploads: list[UploadFile]) -> None:
    """400 ``ONE_FILE`` unless ``uploads`` (the files of ONE new revision) is exactly one file."""
    if len(uploads) != 1:
        raise ProjectFilesError(400, ONE_FILE)


def require_source_uploads(uploads: list[UploadFile]) -> None:
    """Name check on every upload, then exactly one file: the rule for one revision's upload."""
    require_source_names(uploads)
    require_one_file(uploads)


def _require_source_content(path: Path, name: str) -> None:
    """400 when the stored ``path`` is not an editable Bambu Studio project (sliced, no printer setup, not a zip)."""
    kind = classify_3mf(path)
    if kind != "source":
        raise ProjectFilesError(400, _SOURCE_REFUSALS[kind].format(name=name))


async def get_item_for_project(db: AsyncSession, item_id: int) -> tuple[ProjectItem, Project]:
    row = (
        await db.execute(
            select(ProjectItem, Project)
            .join(Project, Project.id == ProjectItem.project_id)
            .where(ProjectItem.id == item_id)
        )
    ).first()
    if row is None:
        raise ProjectFilesError(404, "Item not found")
    return row[0], row[1]


async def get_revision_bundle(db: AsyncSession, revision_id: int) -> tuple[ProjectRevision, ProjectItem, Project]:
    bundle = await find_revision_bundle(db, revision_id)
    if bundle is None:
        raise ProjectFilesError(404, "Revision not found")
    return bundle


async def create_item(
    db: AsyncSession, project: Project, *, section: str, name: str, user_id: int | None
) -> ProjectItem:
    if section not in SECTIONS:
        raise ProjectFilesError(400, f"Unknown section: {section}")
    clean, key = clean_item_name(name)
    await _require_item_name_free(db, project, section, key)
    item = ProjectItem(project_id=project.id, section=section, name=clean, name_key=key, created_by_id=user_id)
    db.add(item)
    try:
        await db.flush()
    except IntegrityError as exc:
        # a concurrent create of the same name committed after the check above
        if not _is_item_name_conflict(exc):
            raise
        await db.rollback()
        raise ProjectFilesError(409, _ITEM_NAME_TAKEN) from exc
    # The flush holds the write lock: a project deleted since it was read would
    # strand this item (no FK enforcement), so refuse it and undo the insert.
    if (await db.execute(select(Project.id).where(Project.id == project.id))).first() is None:
        await db.rollback()
        raise ProjectFilesError(404, "Project not found")
    return item


@dataclass
class RevisionSource:
    """A file on disk to copy into a new revision (``add_revision_from_sources``).

    ``reuse_row`` is a managed library row to re-point at the copy (it keeps its
    id, so queue items, archives and photos follow); ``None`` makes a new row.
    ``row`` is filled in with the stored row once the revision is committed.
    ``nofollow`` opens ``path`` refusing a symlink leaf (``OSError``/ELOOP): set
    for an external mount file, vetted just before, so a leaf swapped since
    cannot redirect the copy."""

    path: Path
    filename: str
    reuse_row: LibraryFile | None = None
    nofollow: bool = False
    row: LibraryFile | None = field(default=None, init=False, compare=False, repr=False)


@dataclass
class _WrittenFile:
    path: Path
    size: int
    digest: str
    thumbnail_rel: str | None = None
    thumbnail_abs: Path | None = None
    metadata: dict | None = None
    snapshot: PrintSnapshot | None = None
    source: RevisionSource | None = None
    # file_path the reused row had when its copy started; the DB step refuses a row that moved meanwhile
    reuse_file_path: str | None = None
    # fork copies: the source revision's row, whose type, size, hash and metadata the new row repeats
    copied_from: LibraryFile | None = None
    # LibraryFile.file_type, classified by _post_process so the DB step never opens the file
    file_type: str = ""


def _write_thumbnail(thumbnails_dir: Path, name: str, data: bytes) -> Path:
    thumb_path = safe_join_under(thumbnails_dir, name, http=False)
    thumb_path.write_bytes(data)
    return thumb_path


async def _make_thumbnail(path: Path) -> tuple[Path | None, dict | None]:
    """Thumbnail (absolute path) and 3MF metadata, the way the library upload makes them."""
    thumbnails_dir = get_library_thumbnails_dir()
    lower = path.name.lower()
    thumb: Path | None = None
    metadata: dict | None = None
    try:
        if lower.endswith(".3mf"):
            from backend.app.services.archive import ThreeMFParser

            raw = await asyncio.to_thread(lambda: ThreeMFParser(str(path)).parse())
            data = raw.get("_thumbnail_data")
            if data:
                thumb = await asyncio.to_thread(
                    _write_thumbnail, thumbnails_dir, f"{uuid.uuid4().hex}{raw.get('_thumbnail_ext', '.png')}", data
                )
            metadata = _without_print_name(_clean_3mf_metadata(raw))
        elif lower.endswith(".gcode"):
            data = await asyncio.to_thread(extract_gcode_thumbnail, path)
            if data:
                thumb = await asyncio.to_thread(_write_thumbnail, thumbnails_dir, f"{uuid.uuid4().hex}.png", data)
        elif path.suffix.lower() in IMAGE_EXTENSIONS:
            made = await asyncio.to_thread(create_image_thumbnail, path, thumbnails_dir)
            thumb = Path(made) if made else None
        elif lower.endswith(".pdf"):
            made = await asyncio.to_thread(generate_pdf_thumbnail, path, thumbnails_dir)
            thumb = Path(made) if made else None
        elif lower.endswith(".stl") and MIN_USABLE_STL_BYTES <= path.stat().st_size <= STL_THUMBNAIL_MAX_BYTES:
            async with _stl_render_lock:
                made = await asyncio.to_thread(generate_stl_thumbnail, path, thumbnails_dir)
            thumb = Path(made) if made else None
    except Exception:  # a thumbnail is a nicety; never fail the upload for it
        logger.warning("Thumbnail generation failed for %s", path.name, exc_info=True)
    return thumb, metadata


def _unlink_quietly(path: Path) -> None:
    """``path.unlink(missing_ok=True)``; an OSError is logged and swallowed so a cleanup carries on."""
    try:
        _unlink(path, missing_ok=True)
    except OSError:
        logger.warning("Could not remove %s during cleanup", path, exc_info=True)


# A ``.{uuid}.part`` older than this is the leftover of an upload whose process died; a younger one may belong
# to an upload still streaming into the same folder and is never touched.
PART_GRACE_SECONDS = 24 * 3600
_PART_NAME = re.compile(r"\.[0-9a-f]{32}\.part")


def _sweep_stale_parts(folder: Path) -> None:
    """Remove ``.{uuid}.part`` files in ``folder`` last modified more than ``PART_GRACE_SECONDS`` ago.

    Best effort: a folder that cannot be listed or a file that cannot be stat'ed or removed is logged and skipped."""
    cutoff = time.time() - PART_GRACE_SECONDS
    try:
        names = [name for name in os.listdir(folder) if _PART_NAME.fullmatch(name)]
    except OSError:
        logger.warning("Could not list %s for stale upload parts", folder, exc_info=True)
        return
    for name in names:
        path = folder / name
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_mtime >= cutoff:
                continue
        except OSError:
            logger.warning("Could not inspect %s for staleness", path, exc_info=True)
            continue
        logger.info("Removing stale upload part %s", path)
        _unlink_quietly(path)


def _cleanup_written(written: list[_WrittenFile]) -> None:
    for item in written:
        _unlink_quietly(item.path)
        if item.thumbnail_abs is not None:
            _unlink_quietly(item.thumbnail_abs)


async def _stream_files(folder: Path, uploads: list[UploadFile]) -> list[_WrittenFile]:
    """Stream every upload into ``folder``, make thumbnails and read the 3MF snapshot.

    Touches no database. Each upload streams to its own ``.{uuid}.part`` and the
    final name is claimed atomically, so overlapping uploads of one filename
    never share a file. On any failure everything written by THIS call (files,
    ``.part`` files, thumbnails) is removed before the exception propagates. Before streaming, ``.part`` files
    left in ``folder`` by a process that died mid-upload (older than ``PART_GRACE_SECONDS``) are swept."""
    await asyncio.to_thread(_sweep_stale_parts, folder)
    written: list[_WrittenFile] = []
    part: Path | None = None
    try:
        for upload in uploads:
            part = safe_join_under(folder, f".{uuid.uuid4().hex}.part", http=False)
            size, digest = await _stream_upload_to_path(upload, part, settings.library_max_upload_bytes)
            dest = claim_unique_file_path(folder, upload.filename or "fichier")
            try:
                _replace(part, dest)
            except BaseException:
                _unlink_quietly(dest)
                raise
            part = None
            entry = _WrittenFile(path=dest, size=size, digest=digest)
            written.append(entry)
            await asyncio.to_thread(_require_source_content, dest, upload_basename(upload))
            await _post_process(entry)
    except BaseException:
        if part is not None:
            _unlink_quietly(part)
        _cleanup_written(written)
        raise
    return written


async def _post_process(entry: _WrittenFile, *, thumbnail: bool = True) -> None:
    """Thumbnail + 3MF metadata (unless ``thumbnail`` is False), the 3MF print snapshot and the file type of a
    stored file."""
    if thumbnail:
        thumb, entry.metadata = await _make_thumbnail(entry.path)
        if thumb is not None:
            entry.thumbnail_abs = thumb
            entry.thumbnail_rel = to_relative_path(thumb)
    if is_3mf(entry.path.name):
        entry.snapshot = await asyncio.to_thread(read_print_snapshot, entry.path)
    entry.file_type = (await asyncio.to_thread(classify_file_type, entry.path.name, entry.path))[:10]


def _open_claimed(dest: Path):
    """Reopen a placeholder made by ``claim_unique_file_path`` for writing, refusing to follow a
    symlink swapped in at ``dest`` since the claim (``OSError``/ELOOP instead)."""
    fd = _os_open(dest, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        return os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise


def _copy_claimed(src: Path, dest: Path) -> None:
    """``shutil.copy2(src, dest)`` for a claimed placeholder, written through an O_NOFOLLOW descriptor."""
    with open(src, "rb") as reader, _open_claimed(dest) as writer:
        shutil.copyfileobj(reader, writer)
    _copystat(src, dest, follow_symlinks=False)


def _open_nofollow(path: str, flags: int) -> int:
    """``open()`` opener refusing a symlink at the leaf of ``path``."""
    return _os_open(path, flags | os.O_NOFOLLOW)


def _copy_hashing(src: Path, dest: Path, *, nofollow: bool = False) -> tuple[int, str]:
    """Copy ``src`` over ``dest`` in bounded chunks; returns (size, SHA-256 hex) of what was written.

    ``nofollow`` refuses a ``src`` whose leaf is a symlink."""
    digest = hashlib.sha256()
    size = 0
    with open(src, "rb", opener=_open_nofollow if nofollow else None) as reader, _open_claimed(dest) as writer:
        while chunk := reader.read(1 << 20):
            writer.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    with contextlib.suppress(OSError):  # timestamps are a nicety
        _copystat(src, dest)
    return size, digest.hexdigest()


async def _copy_sources(folder: Path, sources: list[RevisionSource]) -> list[_WrittenFile]:
    """Copy every source into ``folder`` (hashing while copying) and post-process it like an upload.

    Touches no database. A reused row that already has a thumbnail keeps it
    (and its metadata) instead of getting a second one. On any failure every
    copy and thumbnail made by THIS call is removed; the sources are never touched."""
    written: list[_WrittenFile] = []
    try:
        for source in sources:
            reuse = source.reuse_row
            dest = claim_unique_file_path(folder, source.filename)
            entry = _WrittenFile(
                path=dest,
                size=0,
                digest="",
                source=source,
                reuse_file_path=reuse.file_path if reuse is not None else None,
            )
            written.append(entry)  # before the copy, so cleanup also removes the claimed placeholder
            copy = functools.partial(_copy_hashing, nofollow=True) if source.nofollow else _copy_hashing
            entry.size, entry.digest = await asyncio.to_thread(copy, source.path, dest)
            await _post_process(entry, thumbnail=reuse is None or not reuse.thumbnail_path)
    except BaseException:
        _cleanup_written(written)
        raise
    return written


async def _require_reuse_rows_unchanged(db: AsyncSession, written: list[_WrittenFile]) -> None:
    """Each reused row must still be the live, unfiled file whose bytes were copied."""
    expected = {
        entry.source.reuse_row.id: entry.reuse_file_path
        for entry in written
        if entry.source is not None and entry.source.reuse_row is not None
    }
    if not expected:
        return
    current = {
        row.id: row
        for row in (
            await db.execute(
                select(LibraryFile.id, LibraryFile.file_path, LibraryFile.revision_id, LibraryFile.deleted_at).where(
                    LibraryFile.id.in_(expected)
                )
            )
        ).all()
    }
    for file_id, file_path in expected.items():
        row = current.get(file_id)
        if row is None or row.file_path != file_path or row.revision_id is not None or row.deleted_at is not None:
            raise ProjectFilesError(409, "A file changed while it was being moved; try again")


@dataclass(frozen=True)
class _RowOwner:
    """Where a new library row belongs and who made it: its project, revision and creator."""

    project_id: int
    revision_id: int
    created_by_id: int | None


def _new_library_row(
    owner: _RowOwner,
    path: Path,
    *,
    file_type: str,
    file_size: int,
    file_hash: str | None,
    thumbnail_path: str | None,
    file_metadata: dict | None,
) -> LibraryFile:
    """A new (unadded) project-revision library row for the file stored at ``path``."""
    return LibraryFile(
        project_id=owner.project_id,
        revision_id=owner.revision_id,
        folder_id=None,
        is_external=False,
        filename=path.name,
        file_path=to_relative_path(path),
        file_type=file_type,
        file_size=file_size,
        file_hash=file_hash,
        thumbnail_path=thumbnail_path,
        file_metadata=file_metadata,
        created_by_id=owner.created_by_id,
    )


def _point_row_at(row: LibraryFile, project_id: int, revision_id: int, entry: _WrittenFile, file_type: str) -> None:
    """Re-point a reused library row at ``entry``'s copy: out of its folder and variant group.

    Its creator is left alone, and its thumbnail and metadata are only replaced
    when the copy produced new ones."""
    row.project_id = project_id
    row.revision_id = revision_id
    row.folder_id = None
    row.is_external = False
    row.variant_group_id = None
    row.variant_position = 0
    row.filename = entry.path.name
    row.file_path = to_relative_path(entry.path)
    row.file_type = file_type
    row.file_size = entry.size
    row.file_hash = entry.digest
    if entry.thumbnail_rel is not None:
        row.thumbnail_path = entry.thumbnail_rel
    if entry.metadata is not None:
        row.file_metadata = entry.metadata


def _apply_snapshot(
    revision: ProjectRevision,
    *,
    config: dict | None,
    config_hash: str | None,
    slicer_name: str | None,
    slicer_version: str | None,
    print_profile: dict | None,
) -> None:
    """Write the five slicer-snapshot columns of ``revision``."""
    revision.config_snapshot = config
    revision.config_hash = config_hash
    revision.slicer_name = slicer_name
    revision.slicer_version = slicer_version
    revision.print_profile = print_profile


async def _add_file_rows(
    db: AsyncSession, project: Project, revision: ProjectRevision, written: list[_WrittenFile], user_id: int | None
) -> list[LibraryFile]:
    """Library rows for ``written`` (flushed); the first 3MF snapshot fills a revision that has none.

    An entry whose source carries a ``reuse_row`` re-points that row at the copy
    (same id; out of its File Manager folder and variant group) instead of
    adding a new one."""
    await _require_reuse_rows_unchanged(db, written)
    rows: list[LibraryFile] = []
    for entry in written:
        file_type = entry.file_type
        reuse = entry.source.reuse_row if entry.source is not None else None
        if reuse is None:
            row = _new_library_row(
                _RowOwner(project.id, revision.id, user_id),
                entry.path,
                file_type=file_type,
                file_size=entry.size,
                file_hash=entry.digest,
                thumbnail_path=entry.thumbnail_rel,
                file_metadata=entry.metadata,
            )
            db.add(row)
        else:
            row = reuse
            _point_row_at(row, project.id, revision.id, entry, file_type)
        if entry.source is not None:
            entry.source.row = row
        rows.append(row)
        snap = entry.snapshot
        if snap is not None and revision.config_snapshot is None and revision.print_profile is None:
            _apply_snapshot(
                revision,
                config=snap.config,
                config_hash=snap.config_hash,
                slicer_name=snap.slicer_name,
                slicer_version=snap.slicer_version,
                print_profile=snap.print_profile,
            )
    await db.flush()
    return rows


async def _duplicate_warnings(db: AsyncSession, item: ProjectItem, revision: ProjectRevision, rows: list[LibraryFile]):
    hashes = {row.file_hash for row in rows if row.file_hash}
    if not hashes:
        return []
    matches = (
        await db.execute(
            select(LibraryFile.file_hash, ProjectRevision.number)
            .join(ProjectRevision, ProjectRevision.id == LibraryFile.revision_id)
            .where(
                ProjectRevision.item_id == item.id,
                ProjectRevision.id != revision.id,
                LibraryFile.file_hash.in_(hashes),
            )
            .order_by(ProjectRevision.number)
        )
    ).all()
    first_seen: dict[str, int] = {}
    for digest, number in matches:
        first_seen.setdefault(digest, number)
    return [
        DuplicateWarning(filename=row.filename, same_as=revision_folder_name(first_seen[row.file_hash]))
        for row in rows
        if row.file_hash in first_seen
    ]


async def _check_derived_from(db: AsyncSession, project: Project, revision_id: int | None, target_id: int) -> None:
    """Target must be another revision of the same project and must not lead back to ``revision_id``."""
    if revision_id is not None and target_id == revision_id:
        raise ProjectFilesError(400, "A revision cannot derive from itself")
    row = (
        await db.execute(
            select(ProjectRevision.id, ProjectItem.project_id)
            .join(ProjectItem, ProjectItem.id == ProjectRevision.item_id)
            .where(ProjectRevision.id == target_id)
        )
    ).first()
    if row is None or row.project_id != project.id:
        raise ProjectFilesError(400, "Derived-from revision must belong to the same project")
    if revision_id is None:
        return
    seen: set[int] = set()
    current: int | None = target_id
    while current is not None and current not in seen:
        if current == revision_id:
            raise ProjectFilesError(400, "This link would create a cycle")
        seen.add(current)
        current = (
            await db.execute(select(ProjectRevision.derived_from_id).where(ProjectRevision.id == current))
        ).scalar_one_or_none()


async def _recheck_derived_from(db: AsyncSession, project: Project, revision_id: int, target_id: int) -> None:
    """Run after the flush (write lock held): the target may have been deleted since the first check.

    SQLite may even have handed the deleted target's id to ``revision_id``
    itself; that counts as a missing target too.
    """
    if target_id == revision_id:
        raise ProjectFilesError(400, "Derived-from revision must belong to the same project")
    await _check_derived_from(db, project, None, target_id)


async def add_revision(
    db: AsyncSession,
    project: Project,
    item: ProjectItem,
    uploads: list[UploadFile],
    *,
    note: str | None,
    derived_from_id: int | None,
    user_id: int | None,
) -> tuple[ProjectRevision, list[DuplicateWarning]]:
    """New R{n} for ``item`` from ``uploads`` (≥ 1). Commits.

    Files are streamed before any row is written so the database write lock is
    held only for the final flush and commit. On failure the caller's WHOLE
    session is rolled back and its instances expire, so commit prior work
    (e.g. ``create_item``) first."""
    if not uploads:
        raise ProjectFilesError(400, "A revision needs at least one file")
    require_one_file(uploads)
    async with _item_lock(item.id):
        return await _add_revision_locked(
            db,
            project,
            await fresh_item(db, item.id),
            lambda folder: _stream_files(folder, uploads),
            _RevisionMeta(note=note, derived_from_id=derived_from_id, user_id=user_id),
        )


async def add_revision_from_sources(
    db: AsyncSession,
    project: Project,
    item: ProjectItem,
    sources: list[RevisionSource],
    *,
    note: str | None,
    user_id: int | None,
    derived_from_id: int | None = None,
    pipeline_id: int | None = None,
    pipeline_name: str | None = None,
) -> ProjectRevision:
    """New R{n} for ``item`` from files already on disk (≥ 1). Commits.

    Each source is copied into the revision folder (size and SHA-256 computed
    while copying) and post-processed like an upload before any row is written;
    then one short DB step creates the revision and updates each ``reuse_row``
    or adds a new row. The sources themselves are never modified or removed —
    unlinking a moved file's old bytes after the commit is the caller's job. On
    failure the copies are deleted and the caller's WHOLE session is rolled back
    (see ``add_revision``). Each source's ``row`` is set on success.

    ``derived_from_id`` is checked like an upload's; the pipeline fields are set by Re-trancher."""
    if not sources:
        raise ProjectFilesError(400, "A revision needs at least one file")
    async with _item_lock(item.id):
        revision, _warnings = await _add_revision_locked(
            db,
            project,
            await fresh_item(db, item.id),
            lambda folder: _copy_sources(folder, sources),
            _RevisionMeta(
                note=note,
                derived_from_id=derived_from_id,
                user_id=user_id,
                pipeline_id=pipeline_id,
                pipeline_name=pipeline_name,
            ),
        )
        return revision


# How long a cancelled request waits for its in-flight commit before giving up on it
# (a COMMIT on a stalled connection never resolves, and the caller holds the item lock).
_COMMIT_CANCEL_WAIT_S = 30.0


class _CommitOutcome:
    """Whether ``_commit_through_cancel`` saw its commit reach the database, or could not rule it out.

    ``label`` names the operation in the log line of a commit given up on."""

    __slots__ = ("label", "may_have_landed")

    def __init__(self, label: str = "commit") -> None:
        self.label = label
        self.may_have_landed = False


class _CommitTask(asyncio.Task):
    """The commit's own task; remembers being cancelled from outside (event-loop shutdown cancels every task)."""

    cancel_requested = False

    def cancel(self, *args, **kwargs) -> bool:
        requested = super().cancel(*args, **kwargs)
        if requested:
            self.cancel_requested = True
        return requested


async def _commit_through_cancel(db: AsyncSession, outcome: _CommitOutcome) -> None:
    """``await db.commit()``, but a cancellation cannot hide a commit that lands.

    aiosqlite runs COMMIT in its worker thread, so cancelling the awaiting
    coroutine (BaseHTTPMiddleware does on client disconnect) does not stop the
    COMMIT. The commit runs as its own shielded task; when a CancelledError
    arrives first, this waits for that task to finish (further cancellations
    included, so the caller never touches the session while the commit is in
    flight), sets ``outcome.may_have_landed`` if it committed, and re-raises
    the original CancelledError either way: a cancellation is never swallowed,
    and a commit that failed after it is undone exactly as a cancelled one was.
    The wait is bounded by ``_COMMIT_CANCEL_WAIT_S`` from the first
    cancellation: a commit still pending then (a stalled connection) is left
    running, logged as an error, counted as ``may_have_landed`` (files stay
    in place) and the CancelledError re-raised, so the item lock is freed.
    When the commit task itself was cancelled from outside (``asyncio.run``
    cancels every remaining task on shutdown), the worker thread may still
    have run the COMMIT, so the outcome is unknown and ``may_have_landed`` is
    set too: leaving the files in place is the safe side. ``_CommitGuard``
    skips its rollback and filesystem undo when
    ``outcome.may_have_landed`` is set, so disk never loses what the database
    may hold. A commit that fails on its own raises its own exception,
    unchanged.
    """
    task = _CommitTask(db.commit())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _COMMIT_CANCEL_WAIT_S
        while not task.done() and (remaining := deadline - loop.time()) > 0:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task}, timeout=remaining)
        if not task.done():
            outcome.may_have_landed = True
            logger.error(
                "Commit of %s still pending %.1f s after its request was cancelled; "
                "giving up on it and leaving its files in place",
                outcome.label,
                _COMMIT_CANCEL_WAIT_S,
            )
            raise
        if task.cancelled():
            outcome.may_have_landed = task.cancel_requested
        else:
            outcome.may_have_landed = task.exception() is None
        raise


class _CommitGuard:
    """``async with _CommitGuard(db, undo) as commit:`` whose body ends with ``await commit()``.

    ``commit`` is ``_commit_through_cancel``. When the body raises anything
    (cancellation included), ``undo`` runs unless the commit may have landed,
    then the same exception propagates; ``translate`` may swap it, after the
    undo, for an exception raised ``from`` it. An ``Exception`` raised by
    ``undo`` is logged and does not replace it.
    """

    def __init__(
        self,
        db: AsyncSession,
        undo: Callable[[], Awaitable[None]],
        *,
        translate: Callable[[BaseException], Exception | None] | None = None,
        label: str = "commit",
    ) -> None:
        self._db = db
        self._undo = undo
        self._translate = translate
        self._label = label
        self._outcome = _CommitOutcome(label)

    async def _commit(self) -> None:
        await _commit_through_cancel(self._db, self._outcome)

    async def __aenter__(self) -> Callable[[], Awaitable[None]]:
        return self._commit

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if exc is None or self._outcome.may_have_landed:
            return False
        try:
            await self._undo()
        except Exception:
            # the original (or translated) error is the one the caller needs, not a failed cleanup step
            logger.warning("Undo after the failed %s raised; keeping the original error", self._label, exc_info=True)
        if self._translate is not None:
            replacement = self._translate(exc)
            if replacement is not None:
                raise replacement from exc
        return False


@dataclass(frozen=True)
class _RevisionMeta:
    """What a new revision records besides its files: note, lineage, author and Re-trancher pipeline."""

    note: str | None
    derived_from_id: int | None
    user_id: int | None
    pipeline_id: int | None = None
    pipeline_name: str | None = None


async def _add_revision_locked(
    db: AsyncSession,
    project: Project,
    item: ProjectItem,
    write: Callable[[Path], Awaitable[list[_WrittenFile]]],
    meta: _RevisionMeta,
) -> tuple[ProjectRevision, list[DuplicateWarning]]:
    note, derived_from_id, user_id = meta.note, meta.derived_from_id, meta.user_id
    if derived_from_id is not None:
        await _check_derived_from(db, project, None, derived_from_id)
    item_id, section, name = item.id, item.section, item.name
    number = item.last_revision_number + 1
    await _claim_storage_dir(db, project)
    folder = revision_dir(project, section, name, number)
    created_folder = not any(folder.iterdir())
    written: list[_WrittenFile] = []

    async def undo() -> None:
        # files first: a failing rollback must not leave them on disk with no row
        try:
            _cleanup_written(written)
            if created_folder:
                _remove_empty(folder)
        finally:
            await db.rollback()

    def translate(exc: BaseException) -> Exception | None:
        if isinstance(exc, IntegrityError) and (
            "uq_project_revisions_item_number" in str(exc) or "project_revisions.number" in str(exc)
        ):
            return ProjectFilesError(409, "Another upload just created this revision number; try again")
        return None

    async with _CommitGuard(db, undo, translate=translate, label=f"new revision of item {item_id}") as commit:
        written = await write(folder)
        await _require_item_unchanged(db, item_id, section, name)
        revision = ProjectRevision(
            item_id=item.id,
            number=number,
            status="wip",
            note=(note or "").strip() or None,
            derived_from_id=derived_from_id,
            pipeline_id=meta.pipeline_id,
            pipeline_name=meta.pipeline_name,
            created_by_id=user_id,
        )
        db.add(revision)
        item.last_revision_number = number
        await db.flush()
        if derived_from_id is not None:
            await _recheck_derived_from(db, project, revision.id, derived_from_id)
        rows = await _add_file_rows(db, project, revision, written, user_id)
        warnings = await _duplicate_warnings(db, item, revision, rows)
        await commit()
    return revision, warnings


# Every reference that makes a file "used" (printed, queued, batched, sliced).
# Files of delivered revisions (aito_task_deliveries) count too, see used_file_ids.
_USAGE_COLUMNS = (
    PrintQueueItem.library_file_id,
    PrintArchive.library_file_id,
    PrintBatch.library_file_id,
    PrintQueueVariant.library_file_id,
    PipelineRun.source_library_file_id,
    PipelineRun.sliced_library_file_id,
)


def _usage_selects(file_ids: Select | list[int]) -> list[Select]:
    """One ``file_id`` select per ``_USAGE_COLUMNS`` column, restricted to ``file_ids``."""
    return [select(column.label("file_id")).where(column.in_(file_ids)) for column in _USAGE_COLUMNS]


async def used_file_ids(db: AsyncSession, file_ids: Select) -> set[int]:
    """Which of ``file_ids`` (a select of library file ids) are used, in one query."""
    delivered = select(LibraryFile.id.label("file_id")).where(
        LibraryFile.id.in_(file_ids), LibraryFile.revision_id.in_(select(AitoTaskDelivery.revision_id))
    )
    query = union(*_usage_selects(file_ids), delivered)
    return set((await db.execute(query)).scalars().all())


async def revision_is_used(db: AsyncSession, revision_id: int) -> bool:
    """A file of the revision is used (see ``_USAGE_COLUMNS``)."""
    return bool(await used_file_ids(db, select(LibraryFile.id).where(LibraryFile.revision_id == revision_id)))


async def _hold_sqlite_write_lock(db: AsyncSession, revision_id: int) -> None:
    """Take the SQLite write lock before the rows are deleted.

    A use committed since the pre-check is then seen by a re-check here. The
    post-delete checks below no longer see everything: core/sqlite_fk applies
    the ON DELETE rules at flush, so a queue job or archive of a deleted file
    loses its reference before ``_deleted_revision_is_used`` looks. A
    same-value UPDATE of the revision row: one statement, nothing changes.
    PostgreSQL holds the rows from ``lock_revision_rows`` already.
    """
    await db.execute(
        update(ProjectRevision)
        .where(ProjectRevision.id == revision_id)
        .values(number=ProjectRevision.number)
        .execution_options(synchronize_session=False)
    )


async def _deleted_revision_is_used(db: AsyncSession, revision_id: int, file_ids: list[int]) -> bool:
    """``revision_is_used`` for a revision whose file rows this transaction already deleted.

    Usage references and deliveries outlive those rows, so they are matched by
    the remembered ``file_ids``. Run after the delete is flushed (the SQLite
    write lock is held then), it sees a use committed since the pre-check.
    """
    if not file_ids:
        return False
    if (
        await db.execute(
            select(AitoTaskDelivery.revision_id).where(AitoTaskDelivery.revision_id == revision_id).limit(1)
        )
    ).first() is not None:
        return True
    query = union(*_usage_selects(file_ids))
    return (await db.execute(query)).first() is not None


async def update_revision(
    db: AsyncSession, project: Project, revision: ProjectRevision, *, fields: dict, user_id: int | None
) -> ProjectRevision:
    if "status" in fields:
        status = fields["status"]
        if status not in REVISION_STATUSES:
            raise ProjectFilesError(400, f"Unknown status: {status}")
        if status != revision.status:
            revision.status = status
            revision.status_changed_by_id = user_id
            revision.status_changed_at = utcnow_naive()
    if "note" in fields:
        revision.note = (fields["note"] or "").strip() or None
    if "derived_from_id" in fields:
        target = fields["derived_from_id"]
        if target is not None:
            await _check_derived_from(db, project, revision.id, target)
        revision.derived_from_id = target
    await db.flush()
    if fields.get("derived_from_id") is not None:
        await _recheck_derived_from(db, project, revision.id, fields["derived_from_id"])
    return revision


async def _revision_files(db: AsyncSession, revision_id: int) -> list[LibraryFile]:
    return list(
        (
            await db.execute(
                select(LibraryFile)
                .where(LibraryFile.revision_id == revision_id, LibraryFile.derived_slice.is_(False))
                .order_by(LibraryFile.id)
            )
        )
        .scalars()
        .all()
    )


_NOT_EDITABLE = "Only an in-progress revision can change its files"
_USED_NOT_EDITABLE = "This revision was printed or delivered; make a new revision instead"


async def _require_editable_files(db: AsyncSession, revision: ProjectRevision) -> None:
    if revision.status != "wip":
        raise ProjectFilesError(409, _NOT_EDITABLE)
    if await revision_is_used(db, revision.id):
        raise ProjectFilesError(409, _USED_NOT_EDITABLE)


async def _require_files_still_editable(db: AsyncSession, revision_id: int, file_ids: list[int]) -> None:
    """``_require_editable_files`` re-run after this transaction deleted some of ``file_ids``' rows.

    The status is re-read from the database and uses are matched by the
    remembered ids (``_deleted_revision_is_used``). Run after the delete is
    flushed (the SQLite write lock is held then), it sees a validation, print
    or delivery committed since the pre-check.
    """
    status = (
        await db.execute(select(ProjectRevision.status).where(ProjectRevision.id == revision_id))
    ).scalar_one_or_none()
    if status != "wip":
        raise ProjectFilesError(409, _NOT_EDITABLE)
    if await _deleted_revision_is_used(db, revision_id, file_ids):
        raise ProjectFilesError(409, _USED_NOT_EDITABLE)


async def _delete_file_rows(
    db: AsyncSession, *, file_ids: list[int] | None = None, revision_ids: list[int] | None = None
) -> list[int]:
    """Delete library rows (and their tag links: SQLite runs without FK enforcement); returns their ids.

    Their thumbnails no other row uses are queued on the session for ``_TrashGuard.commit`` to unlink."""
    if file_ids is None:
        file_ids = list(
            (await db.execute(select(LibraryFile.id).where(LibraryFile.revision_id.in_(revision_ids or []))))
            .scalars()
            .all()
        )
    if not file_ids:
        return file_ids
    thumbs = set(
        (
            await db.execute(
                select(LibraryFile.thumbnail_path).where(
                    LibraryFile.id.in_(file_ids), LibraryFile.thumbnail_path.is_not(None)
                )
            )
        ).scalars()
    )
    if thumbs:
        shared = (
            await db.execute(
                select(LibraryFile.thumbnail_path).where(
                    LibraryFile.thumbnail_path.in_(thumbs), LibraryFile.id.not_in(file_ids)
                )
            )
        ).scalars()
        db.info.setdefault(_THUMBS_TO_UNLINK, set()).update(thumbs.difference(shared))
    await db.execute(delete(LibraryFileTag).where(LibraryFileTag.file_id.in_(file_ids)))
    await db.execute(delete(LibraryFile).where(LibraryFile.id.in_(file_ids)))
    return file_ids


_THUMBS_TO_UNLINK = "project_files.thumbs_to_unlink"


def _unlink_thumbs_after_commit(db: AsyncSession) -> None:
    for rel in db.info.pop(_THUMBS_TO_UNLINK, ()):
        try:
            path = to_absolute_path(rel)
        except ValueError:  # a symlink leading out of the data dir: leave it
            continue
        if path is not None:
            _unlink_quietly(path)


async def _restore_and_rollback(db: AsyncSession, moved: Path | None, original: Path | None) -> None:
    try:
        if moved is not None and original is not None:
            _move(str(moved), str(original))
    except Exception:
        # keep the guarded (commit) error as the one that propagates; the rollback still runs below
        logger.warning("Could not restore %s from the trash (%s)", original, moved, exc_info=True)
    finally:
        await db.rollback()


class _TrashGuard(_CommitGuard):
    """``_CommitGuard`` whose undo puts back what ``trash()`` moved, then rolls back.

    ``async with _TrashGuard(db, project, path) as guard:`` whose body
    calls ``guard.trash()`` (moves ``path`` to the project trash; a no-op when
    ``path`` is None) and ends with ``await guard.commit()``. The undo is
    ``_restore_and_rollback(db, moved, path)``, ``moved`` being None until
    ``trash()`` ran; it first puts back what ``trash_also()`` moved.
    """

    def __init__(self, db: AsyncSession, project: Project, path: Path | None, *, label: str = "commit") -> None:
        super().__init__(db, self._restore, label=label)
        self._project = project
        self._path = path
        self._moved: Path | None = None
        self._also_moved: list[tuple[Path, Path]] = []

    async def _restore(self) -> None:
        self._db.info.pop(_THUMBS_TO_UNLINK, None)  # their rows are rolled back
        try:
            for moved, original in reversed(self._also_moved):
                try:
                    _move(str(moved), str(original))
                except Exception:
                    logger.warning("Could not restore %s from the trash (%s)", original, moved, exc_info=True)
        finally:
            await _restore_and_rollback(self._db, self._moved, self._path)

    def trash(self) -> None:
        self._moved = move_to_trash(self._project, self._path) if self._path is not None else None

    def trash_also(self, path: Path) -> None:
        """Move one more ``path`` of the project to the trash; the undo puts it back too."""
        moved = move_to_trash(self._project, path)
        if moved is not None:
            self._also_moved.append((moved, path))

    async def commit(self) -> None:
        await self._commit()
        # Housekeeping once the deletion is saved; neither step raises.
        _unlink_thumbs_after_commit(self._db)
        project_storage.purge_trash(self._project)

    async def __aenter__(self) -> _TrashGuard:
        return self


async def remove_file_from_revision(
    db: AsyncSession, project: Project, item: ProjectItem, revision: ProjectRevision, file_id: int
) -> None:
    async with _item_lock(item.id):
        item = await fresh_item(db, item.id)
        await _remove_file_locked(db, project, await _fresh_revision(db, revision.id, item.id), file_id)


async def _remove_file_locked(db: AsyncSession, project: Project, revision: ProjectRevision, file_id: int) -> None:
    await lock_revision_rows(db, [revision.id])  # as in _delete_revision_locked
    await _require_editable_files(db, revision)
    files = await _revision_files(db, revision.id)
    target = next((f for f in files if f.id == file_id), None)
    if target is None:
        raise ProjectFilesError(404, "File not found in this revision")
    if len(files) == 1:
        raise ProjectFilesError(409, "A revision keeps at least one file; delete the revision instead")

    revision_id, file_ids = revision.id, [f.id for f in files]
    path = to_absolute_path(target.file_path)
    removes_source = await _is_slice_source(db, revision_id, target.id)
    await _claim_storage_dir(db, project)
    async with _TrashGuard(db, project, path, label=f"removal of file {target.id}") as guard:
        # the revision may have been validated, printed or delivered since the pre-check
        await _hold_sqlite_write_lock(db, revision_id)
        await _require_files_still_editable(db, revision_id, file_ids)
        await _delete_file_rows(db, file_ids=[target.id])
        derived = await _drop_slice_of_removed_source(db, revision) if removes_source else None
        await db.flush()
        await _require_files_still_editable(db, revision_id, file_ids + ([derived.id] if derived else []))
        guard.trash()
        if derived is not None and derived.path is not None:
            guard.trash_also(derived.path)
        await guard.commit()


async def _is_slice_source(db: AsyncSession, revision_id: int, file_id: int) -> bool:
    """``file_id`` is the revision's source ``.3mf``, the one its server slice is made from."""
    from backend.app.services.project_slice import source_file_of  # it imports this module

    source = await source_file_of(db, revision_id)
    return source is not None and source.id == file_id


@dataclass(frozen=True)
class _DroppedSlice:
    id: int
    path: Path | None


async def _drop_slice_of_removed_source(db: AsyncSession, revision: ProjectRevision) -> _DroppedSlice | None:
    """The revision's source is being removed: its slice is that file's G-code, so the revision goes
    back to unsliced (status, error and sliced file cleared) and the derived slice row is deleted;
    returns that row's id and path (None when it had none). The next print slices the new source.

    A slice in flight (``slicing``) is left alone. Does not commit."""
    await db.refresh(revision)
    if revision.slice_status == SLICE_SLICING:
        return None
    derived_id = revision.sliced_file_id
    revision.slice_status = None
    revision.slice_error = None
    revision.sliced_file_id = None
    if derived_id is None:
        return None
    derived = await db.get(LibraryFile, derived_id)
    derived_path = revision_file_path(derived.file_path) if derived is not None else None
    await _delete_file_rows(db, file_ids=[derived_id])
    return _DroppedSlice(derived_id, derived_path)


async def _clear_links_to(db: AsyncSession, revision_ids: list[int]) -> None:
    await db.execute(
        update(ProjectRevision).where(ProjectRevision.derived_from_id.in_(revision_ids)).values(derived_from_id=None)
    )
    await db.execute(
        update(ProjectItem)
        .where(ProjectItem.forked_from_revision_id.in_(revision_ids))
        .values(forked_from_revision_id=None)
    )


async def _delete_pins(db: AsyncSession, revision_ids: list[int]) -> None:
    # SQLite runs without foreign keys: a freed revision id would hand its pins to the next revision
    await db.execute(delete(ProjectRevisionPin).where(ProjectRevisionPin.revision_id.in_(revision_ids)))


async def delete_revision(db: AsyncSession, project: Project, item: ProjectItem, revision: ProjectRevision) -> None:
    async with _item_lock(item.id):
        item = await fresh_item(db, item.id)
        await _delete_revision_locked(db, project, item, await _fresh_revision(db, revision.id, item.id))


async def _delete_revision_locked(
    db: AsyncSession, project: Project, item: ProjectItem, revision: ProjectRevision
) -> None:
    await lock_revision_rows(db, [revision.id])  # PostgreSQL: a concurrent queue/delivery waits, or is waited for
    if await revision_is_used(db, revision.id):
        raise ProjectFilesError(409, _REVISION_USED)
    await _claim_storage_dir(db, project)
    folder = item_dir(project, item.section, item.name).joinpath(
        revision_folder_name(revision.number)
    )  # SEC-PATH-OK: fixed "R{int}" under a resolved item dir
    async with _TrashGuard(db, project, folder, label=f"deletion of revision {revision.id}") as guard:
        # a print or delivery may have landed since the pre-check; the write lock is held now
        await _hold_sqlite_write_lock(db, revision.id)
        if await revision_is_used(db, revision.id):
            raise ProjectFilesError(409, "This revision was printed or delivered and cannot be deleted")
        file_ids = await _delete_file_rows(db, revision_ids=[revision.id])
        await _clear_links_to(db, [revision.id])
        await _delete_pins(db, [revision.id])
        await db.delete(revision)
        await db.flush()
        if await _deleted_revision_is_used(db, revision.id, file_ids):
            raise ProjectFilesError(409, _REVISION_USED)
        guard.trash()
        await guard.commit()


async def _item_revision_ids(db: AsyncSession, item_id: int) -> list[int]:
    return list(
        (await db.execute(select(ProjectRevision.id).where(ProjectRevision.item_id == item_id))).scalars().all()
    )


async def rename_item(db: AsyncSession, project: Project, item: ProjectItem, new_name: str) -> ProjectItem:
    async with _item_lock(item.id):
        return await _rename_item_locked(db, project, await fresh_item(db, item.id), new_name)


def _move_item_folder(old_dir: Path, new_dir: Path) -> bool:
    """Rename an item's folder on disk; ``True`` when it moved, ``False`` when there was nothing to move."""
    if old_dir == new_dir or not old_dir.exists():
        return False
    if new_dir.exists():
        if not _samefile(old_dir, new_dir):
            raise ProjectFilesError(409, "A folder with this name already exists")
        # case-only rename on a case-insensitive filesystem: go through a temporary name
        temp = old_dir.with_name(f".rename-{uuid.uuid4().hex}")
        _rename(old_dir, temp)
        try:
            _rename(temp, new_dir)
        except BaseException:
            try:
                _rename(temp, old_dir)
            except Exception:
                logger.warning("Could not move %s back to %s after a failed rename", temp, old_dir, exc_info=True)
            raise
    else:
        _rename(old_dir, new_dir)
    return True


async def _repoint_file_paths(db: AsyncSession, item_id: int, old_dir: Path, new_dir: Path) -> None:
    """Rewrite the stored path of every file under the item's revisions from ``old_dir`` to ``new_dir``."""
    files = (
        (
            await db.execute(
                select(LibraryFile).where(LibraryFile.revision_id.in_(await _item_revision_ids(db, item_id)))
            )
        )
        .scalars()
        .all()
    )
    for row in files:
        current = to_absolute_path(row.file_path)
        if current is not None and old_dir in current.parents:
            row.file_path = to_relative_path(
                new_dir.joinpath(current.relative_to(old_dir))
            )  # SEC-PATH-OK: relative part of a path already under old_dir


async def _rename_item_locked(db: AsyncSession, project: Project, item: ProjectItem, new_name: str) -> ProjectItem:
    clean, key = clean_item_name(new_name)
    if key != item.name_key:
        await _require_item_name_free(db, project, item.section, key, exclude_id=item.id)
    await _claim_storage_dir(db, project)
    old_dir = item_dir(project, item.section, item.name)
    new_dir = item_dir(project, item.section, clean)
    moved = _move_item_folder(old_dir, new_dir)

    async def undo() -> None:
        try:
            if moved:
                _rename(new_dir, old_dir)
        except OSError:
            logger.warning("Could not move %s back to %s after a failed rename", new_dir, old_dir, exc_info=True)
        finally:
            await db.rollback()

    def translate(exc: BaseException) -> Exception | None:
        if isinstance(exc, IntegrityError) and _is_item_name_conflict(exc):
            return ProjectFilesError(409, _ITEM_NAME_TAKEN)
        return None

    async with _CommitGuard(db, undo, translate=translate, label=f"rename of item {item.id}") as commit:
        if moved:
            await _repoint_file_paths(db, item.id, old_dir, new_dir)
        item.name = clean
        item.name_key = key
        await commit()
    return item


async def delete_item(db: AsyncSession, project: Project, item: ProjectItem) -> None:
    async with _item_lock(item.id):
        await _delete_item_locked(db, project, await fresh_item(db, item.id))


async def _discard_empty_item(db: AsyncSession, project_id: int, item_id: int) -> None:
    """Delete an item that holds no revision (and its empty folder): the item a drop created for a file the
    upload then refused. Under the item lock, so an upload that reached the item first keeps it. Commits."""
    async with _item_lock(item_id):
        item = await db.get(ProjectItem, item_id, populate_existing=True)
        project = await db.get(Project, project_id, populate_existing=True)
        if item is None or project is None or item.last_revision_number or await _item_revision_ids(db, item_id):
            return
        # no folder name claimed yet (a legacy project): the refused upload's claim was rolled back with it
        folder = item_dir(project, item.section, item.name) if project.storage_dir else None
        await db.delete(item)
        await db.commit()
    if folder is not None:
        _remove_empty(folder)


_REVISION_USED = "This revision was printed or delivered and cannot be deleted"
_ITEM_USED = "A revision of this item was printed or delivered; the item cannot be deleted"


async def _delete_item_locked(db: AsyncSession, project: Project, item: ProjectItem) -> None:
    revision_ids = await _item_revision_ids(db, item.id)
    await lock_revision_rows(db, revision_ids)  # as in _delete_revision_locked
    for revision_id in revision_ids:
        if await revision_is_used(db, revision_id):
            raise ProjectFilesError(409, _ITEM_USED)
    await _claim_storage_dir(db, project)
    folder = item_dir(project, item.section, item.name)
    async with _TrashGuard(db, project, folder, label=f"deletion of item {item.id}") as guard:
        deleted_file_ids: dict[int, list[int]] = {}
        if revision_ids:
            # a print or delivery may have landed since the pre-check; the write lock is held now
            await _hold_sqlite_write_lock(db, revision_ids[0])
            for revision_id in revision_ids:
                if await revision_is_used(db, revision_id):
                    raise ProjectFilesError(409, _ITEM_USED)
            for revision_id in revision_ids:
                deleted_file_ids[revision_id] = await _delete_file_rows(db, revision_ids=[revision_id])
            await _clear_links_to(db, revision_ids)
            await _delete_pins(db, revision_ids)
            await db.execute(delete(ProjectRevision).where(ProjectRevision.id.in_(revision_ids)))
        await db.delete(item)
        await db.flush()
        # a print or delivery may have landed since the pre-check; the write lock is held now
        for revision_id, file_ids in deleted_file_ids.items():
            if await _deleted_revision_is_used(db, revision_id, file_ids):
                raise ProjectFilesError(409, _ITEM_USED)
        guard.trash()
        await guard.commit()


def revision_file_path(file_path: str | None) -> Path | None:
    """Absolute path of a revision file, or ``None`` when it must not be read.

    The projects tree is browsed from the share, so a file there may have been
    swapped for a symlink to ``.jwt_secret`` or the database. ``None`` (read it
    as "missing") unless the resolved path sits under the projects root and no
    component below that root is a symlink. The root itself may be one."""
    try:
        path = to_absolute_path(file_path)
    except ValueError:  # a symlink on the share leads out of the data dir
        return None
    if path is None:
        return None
    root = project_storage.projects_root().resolve()
    if not path.is_relative_to(root):
        return None
    parts = Path(os.path.normpath(file_path)).parts
    for depth in range(1, len(parts) + 1):
        try:
            reached = to_absolute_path(str(Path(*parts[:depth])))
        except ValueError:
            continue
        if reached == root:
            below = parts[depth:]
            break
    else:
        return None  # reached the root only through a symlink outside it
    current = root
    for part in below:
        current = current / part
        if current.is_symlink():
            return None
    return path


def _is_symlink(file_path: str) -> bool:
    """Whether the stored file itself (its folders resolved, the leaf not followed) is a symlink."""
    stored = Path(os.path.normpath(file_path))
    return (to_absolute_path(str(stored.parent)) / stored.name).is_symlink()


def _copy_thumbnail(source_thumbnail: str | None) -> tuple[str | None, Path | None]:
    """Own copy of a thumbnail (relative path, absolute path), so deleting one file never blanks the other."""
    src = to_absolute_path(source_thumbnail)
    if src is None or _is_symlink(source_thumbnail) or not src.is_file():
        return None, None
    dest = safe_join_under(get_library_thumbnails_dir(), f"{uuid.uuid4().hex}{src.suffix}", http=False)
    shutil.copy2(src, dest)
    return to_relative_path(dest), dest


def _remove_empty(*folders: Path) -> None:
    for folder in folders:
        with contextlib.suppress(OSError):
            _rmdir(folder)


class _RevisionGone(Exception):
    """Raised inside ``store_derived_file``'s commit guard to undo the write of a revision deleted meanwhile."""


def _write_claimed(dest: Path, content: bytes) -> None:
    with _open_claimed(dest) as writer:
        writer.write(content)


_Prepared = TypeVar("_Prepared")


async def store_derived_file(
    db: AsyncSession,
    revision_id: int,
    filename: str,
    content: bytes,
    *,
    file_type: str,
    file_metadata: dict,
    user_id: int | None,
    label: str,
    skip: Callable[[ProjectRevision], bool],
    prepare: Callable[[LibraryFile], Awaitable[_Prepared]],
    land: Callable[[ProjectRevision, LibraryFile, _Prepared], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Write a server-made file into the revision folder as a hidden (``derived_slice``) library row. Commits.

    Under the item lock, like every write into an item folder, so a rename, delete or fork
    never runs under it. A revision deleted meanwhile (or during this step) gets nothing: no
    row, no file, ``{}``; so does one ``skip`` refuses, read fresh under the lock.
    ``prepare(row)`` runs before the row is added (the flush takes the write lock);
    ``land(revision, row, prepared)`` makes the caller's own writes once the revision is known
    to still exist and returns the result. A failed commit removes the file, then rolls back;
    ``label`` names the write in the log."""
    bundle = await find_revision_bundle(db, revision_id)
    if bundle is None:
        return {}
    item_id = bundle[1].id
    async with _item_lock(item_id):
        bundle = await find_revision_bundle(db, revision_id)
        if bundle is None:
            return {}
        revision, item, project = bundle
        await db.refresh(revision)
        await db.refresh(item)
        if skip(revision):
            return {}
        await _claim_storage_dir(db, project)
        folder = revision_dir(project, item.section, item.name, revision.number)
        dest = await asyncio.to_thread(claim_unique_file_path, folder, filename)
        result: dict[str, Any] = {}

        async def undo() -> None:
            # file first: a failing rollback must not leave it on disk with no row
            try:
                _unlink_quietly(dest)
            finally:
                await db.rollback()

        try:
            async with _CommitGuard(db, undo, label=label) as commit:
                await asyncio.to_thread(_write_claimed, dest, content)
                row = _new_library_row(
                    _RowOwner(project.id, revision.id, user_id),
                    dest,
                    file_type=file_type,
                    file_size=len(content),
                    file_hash=hashlib.sha256(content).hexdigest(),
                    thumbnail_path=None,
                    file_metadata=file_metadata,
                )
                row.derived_slice = True
                prepared = await prepare(row)
                db.add(row)
                await db.flush()
                # The flush holds SQLite's write lock (PostgreSQL: the row lock below): a revision
                # deleted since it was read would strand this row and file, so undo them instead.
                still = await lock_revision_rows(db, [revision_id], share=True)
                exists = (
                    await db.execute(select(ProjectRevision.id).where(ProjectRevision.id == revision_id))
                ).first() is not None
                if not exists or (still is not None and revision_id not in still):
                    raise _RevisionGone
                result = await land(revision, row, prepared)
                await commit()
        except _RevisionGone:
            _remove_empty(folder)  # revision_dir re-created it
            return {}
    return result


async def fork_revision(
    db: AsyncSession, project: Project, item: ProjectItem, revision: ProjectRevision, new_name: str, user_id: int | None
) -> ProjectItem:
    """New item in the same section whose R1 is a copy of ``revision`` (spec §2.4).

    Files are copied BEFORE any row is written so the database write lock is
    held only for the final flush and commit. The source item stays locked
    while its files are read."""
    async with _item_lock(item.id):
        item = await fresh_item(db, item.id)
        revision = await _fresh_revision(db, revision.id, item.id)
        return await _fork_revision_locked(db, project, item, revision, new_name, user_id)


async def _fork_revision_locked(
    db: AsyncSession, project: Project, item: ProjectItem, revision: ProjectRevision, new_name: str, user_id: int | None
) -> ProjectItem:
    section = item.section
    clean, key = clean_item_name(new_name)
    await _require_item_name_free(db, project, section, key)
    await _claim_storage_dir(db, project)
    new_item_dir = item_dir(project, section, clean)
    if new_item_dir.exists():
        raise ProjectFilesError(409, "A folder with this name already exists")
    sources = [(f, revision_file_path(f.file_path)) for f in await _revision_files(db, revision.id)]
    snapshot = {
        "config": revision.config_snapshot,
        "config_hash": revision.config_hash,
        "slicer_name": revision.slicer_name,
        "slicer_version": revision.slicer_version,
        "print_profile": revision.print_profile,
    }
    revision_id = revision.id
    folder = revision_dir(project, section, clean, 1)
    copies: list[_WrittenFile] = []

    async def undo() -> None:
        # files first: a failing rollback must not leave the new item folder behind
        try:
            _cleanup_written(copies)
            _remove_empty(folder, new_item_dir)
        finally:
            await db.rollback()

    def translate(exc: BaseException) -> Exception | None:
        if isinstance(exc, IntegrityError):
            return ProjectFilesError(409, _ITEM_NAME_TAKEN)
        return None

    async with _CommitGuard(db, undo, translate=translate, label=f"fork of revision {revision_id}") as commit:
        await _copy_fork_files(folder, sources, copies)
        if not copies:
            raise ProjectFilesError(409, "No file of this revision could be copied")
        forked = ProjectItem(
            project_id=project.id,
            section=section,
            name=clean,
            name_key=key,
            created_by_id=user_id,
            forked_from_revision_id=revision_id,
            last_revision_number=1,
        )
        db.add(forked)
        await db.flush()
        r1 = ProjectRevision(
            item_id=forked.id, number=1, status="wip", derived_from_id=revision_id, created_by_id=user_id
        )
        _apply_snapshot(r1, **snapshot)
        db.add(r1)
        await db.flush()
        _add_fork_rows(db, project.id, r1.id, copies, user_id)
        await commit()
    return forked


async def _copy_fork_files(
    folder: Path, sources: list[tuple[LibraryFile, Path | None]], copies: list[_WrittenFile]
) -> None:
    """Copy each readable source file and its thumbnail into ``folder``, appending to ``copies``
    as it goes (so the caller's cleanup also removes a copy cut short). Touches no database."""
    for source, src in sources:
        if src is None or not src.exists():
            continue
        dest = claim_unique_file_path(folder, source.filename)
        entry = _WrittenFile(path=dest, size=0, digest="", copied_from=source)
        copies.append(entry)  # before the copy, so cleanup also removes the claimed placeholder
        await asyncio.to_thread(_copy_claimed, src, dest)
        entry.thumbnail_rel, entry.thumbnail_abs = await asyncio.to_thread(_copy_thumbnail, source.thumbnail_path)


def _add_fork_rows(
    db: AsyncSession, project_id: int, revision_id: int, copies: list[_WrittenFile], user_id: int | None
) -> None:
    """A new library row per fork copy, repeating its source row's type, size, hash and metadata."""
    for entry in copies:
        source = entry.copied_from  # always set on a fork copy
        db.add(
            _new_library_row(
                _RowOwner(project_id, revision_id, user_id),
                entry.path,
                file_type=source.file_type,
                file_size=source.file_size,
                file_hash=source.file_hash,
                thumbnail_path=entry.thumbnail_rel,
                file_metadata=source.file_metadata,
            )
        )


def revision_ref(revision: ProjectRevision, item: ProjectItem) -> RevisionRef:
    return RevisionRef(
        id=revision.id,
        item_id=item.id,
        item_name=item.name,
        section=item.section,
        number=revision.number,
        status=revision.status,
    )


async def revision_lineage(
    db: AsyncSession,
    revision: ProjectRevision,
    item: ProjectItem,
    *,
    archive_clauses: list | None,
    with_deliveries: bool,
) -> RevisionLineage:
    """Up (derived-from chain, nearest first), down (direct derivations), the
    archives printed from the revision (those matching ``archive_clauses``; None
    for none) and, ``with_deliveries``, the tasks of live orders that delivered it."""
    up: list[RevisionRef] = []
    seen, source_id = {revision.id}, revision.derived_from_id
    while source_id is not None and source_id not in seen:  # derived_from_id is user-editable: stop on a loop
        seen.add(source_id)
        bundle = await find_revision_bundle(db, source_id)
        if bundle is None:
            break
        up.append(revision_ref(bundle[0], bundle[1]))
        source_id = bundle[0].derived_from_id
    derived = await db.execute(
        select(ProjectRevision, ProjectItem)
        .join(ProjectItem, ProjectItem.id == ProjectRevision.item_id)
        .where(ProjectRevision.derived_from_id == revision.id)
        .order_by(ProjectItem.name, ProjectRevision.number)
    )
    prints: list[LineagePrint] = []
    if archive_clauses is not None:
        archives = await db.execute(
            select(PrintArchive)
            .where(PrintArchive.revision_id == revision.id, PrintArchive.deleted_at.is_(None), *archive_clauses)
            .order_by(PrintArchive.created_at.desc(), PrintArchive.id.desc())
        )
        prints = [
            LineagePrint(
                archive_id=a.id,
                print_name=a.print_name or a.filename,
                status=a.status,
                printer_id=a.printer_id,
                aito_task_id=a.aito_task_id,
                created_at=a.created_at,
                completed_at=a.completed_at,
            )
            for a in archives.scalars()
        ]
    deliveries: list[LineageDelivery] = []
    if with_deliveries:
        tasks = await db.execute(
            select(AitoTask.id, AitoTask.title, AitoProject.id, AitoProject.client_name)
            .join(AitoTaskDelivery, AitoTaskDelivery.task_id == AitoTask.id)
            .join(AitoProject, AitoProject.id == AitoTask.project_id)
            .where(AitoTaskDelivery.revision_id == revision.id, AitoProject.status != "deleted")
            .order_by(AitoProject.id.desc(), AitoTask.id)
        )
        deliveries = [
            LineageDelivery(task_id=task_id, task_title=title, order_id=order_id, client_name=client)
            for task_id, title, order_id, client in tasks
        ]
    return RevisionLineage(
        revision=revision_ref(revision, item),
        up=up,
        down=[revision_ref(rev, rev_item) for rev, rev_item in derived],
        prints=prints,
        deliveries=deliveries,
    )


@dataclass
class _TreeRows:
    """Everything ``load_tree`` reads, keyed for the pure assembly helpers below."""

    items: list[ProjectItem]
    items_by_id: dict[int, ProjectItem]
    revisions: list[ProjectRevision]
    revisions_by_id: dict[int, ProjectRevision]
    revisions_by_item: dict[int, list[ProjectRevision]]
    files_by_revision: dict[int, list[LibraryFile]]
    derived_by_id: dict[int, LibraryFile]
    used: set[int]
    users: dict[int, str]
    print_counts: dict[int, int]
    tag_ids: dict[int, list[int]]
    with_snapshot: set[int]


# ``config_snapshot is not None`` in SQL, without loading the (large) snapshot. A Python None is stored as
# JSON 'null' (the column is not none_as_null), so SQL NULL alone would miss it.
_HAS_SNAPSHOT = func.coalesce(cast(ProjectRevision.config_snapshot, String), "null") != "null"


async def _load_tree_rows(db: AsyncSession, project: Project) -> _TreeRows:
    """One query per table + grouped usage checks."""
    items = list(
        (
            await db.execute(
                select(ProjectItem)
                .where(ProjectItem.project_id == project.id)
                .order_by(ProjectItem.position, ProjectItem.name_key)
            )
        )
        .scalars()
        .all()
    )
    items_by_id = {item.id: item for item in items}
    revision_rows = (
        (
            await db.execute(
                select(ProjectRevision, _HAS_SNAPSHOT)
                .options(defer(ProjectRevision.config_snapshot))
                .where(ProjectRevision.item_id.in_(items_by_id))
            )
        ).all()
        if items_by_id
        else []
    )
    revisions = [rev for rev, _has in revision_rows]
    with_snapshot = {rev.id for rev, has in revision_rows if has}
    revisions_by_id = {rev.id: rev for rev in revisions}
    revisions_by_item: dict[int, list[ProjectRevision]] = {}
    for rev in revisions:
        revisions_by_item.setdefault(rev.item_id, []).append(rev)
    files = (
        list(
            (
                await db.execute(
                    select(LibraryFile).where(LibraryFile.revision_id.in_(revisions_by_id)).order_by(LibraryFile.id)
                )
            )
            .scalars()
            .all()
        )
        if revisions_by_id
        else []
    )
    files_by_revision: dict[int, list[LibraryFile]] = {}
    derived_by_id: dict[int, LibraryFile] = {}
    for row in files:
        if row.derived_slice:
            derived_by_id[row.id] = row
        elif row.revision_id is not None:
            files_by_revision.setdefault(row.revision_id, []).append(row)
    used = (
        await used_file_ids(
            db, select(LibraryFile.id).where(LibraryFile.project_id == project.id, LibraryFile.revision_id.isnot(None))
        )
        if files
        else set()
    )
    user_ids = {rev.created_by_id for rev in revisions if rev.created_by_id}
    users = (
        dict((await db.execute(select(User.id, User.username).where(User.id.in_(user_ids)))).all()) if user_ids else {}
    )
    print_counts = await revision_print_counts(db, list(revisions_by_id))
    tag_ids: dict[int, list[int]] = {}
    if files:
        tag_rows = await db.execute(
            select(LibraryFileTag.file_id, LibraryFileTag.tag_id)
            .where(LibraryFileTag.file_id.in_([f.id for f in files]))
            .order_by(LibraryFileTag.tag_id)
        )
        for file_id, tag_id in tag_rows:
            tag_ids.setdefault(file_id, []).append(tag_id)
    return _TreeRows(
        items=items,
        items_by_id=items_by_id,
        revisions=revisions,
        revisions_by_id=revisions_by_id,
        revisions_by_item=revisions_by_item,
        files_by_revision=files_by_revision,
        derived_by_id=derived_by_id,
        used=used,
        users=users,
        print_counts=print_counts,
        tag_ids=tag_ids,
        with_snapshot=with_snapshot,
    )


def _newest_valide(revisions: list[ProjectRevision]) -> dict[int, ProjectRevision]:
    """item id -> its highest-numbered ``valide`` revision."""
    newest_valide: dict[int, ProjectRevision] = {}
    for rev in revisions:
        if rev.status == "valide" and (
            rev.item_id not in newest_valide or rev.number > newest_valide[rev.item_id].number
        ):
            newest_valide[rev.item_id] = rev
    return newest_valide


def _outdated_by(
    item: ProjectItem,
    source: ProjectRevision | None,
    source_item: ProjectItem | None,
    newest_valide: dict[int, ProjectRevision],
) -> RevisionRef | None:
    """§12.1: an Impression revision derived from another item's revision is outdated once that item
    has a ``valide`` revision numbered above the source."""
    if (
        item.section == "impression"
        and source is not None
        and source_item is not None
        and source.item_id != item.id  # a re-slice of its own item is never outdated (§12.1)
    ):
        newer = newest_valide.get(source.item_id)
        if newer is not None and newer.number > source.number:
            return revision_ref(newer, source_item)
    return None


def _file_out(f: LibraryFile, tag_ids: list[int] | None = None) -> ProjectFileOut:
    return ProjectFileOut(
        id=f.id,
        filename=f.filename,
        file_type=f.file_type,
        file_size=f.file_size,
        file_hash=f.file_hash,
        has_thumbnail=bool(f.thumbnail_path),
        created_at=f.created_at,
        print_count=f.print_count or 0,
        tag_ids=tag_ids or [],
        **display_facts(f.file_metadata),
    )


def _revision_out(
    rev: ProjectRevision, item: ProjectItem, rows: _TreeRows, newest_valide: dict[int, ProjectRevision]
) -> ProjectRevisionOut:
    source = rows.revisions_by_id.get(rev.derived_from_id) if rev.derived_from_id else None
    source_item = rows.items_by_id.get(source.item_id) if source else None
    rev_files = rows.files_by_revision.get(rev.id, [])
    sliced = rows.derived_by_id.get(rev.sliced_file_id) if rev.sliced_file_id else None
    return ProjectRevisionOut(
        id=rev.id,
        number=rev.number,
        status=rev.status,
        note=rev.note,
        derived_from=revision_ref(source, source_item) if source and source_item else None,
        outdated_by=_outdated_by(item, source, source_item, newest_valide),
        pipeline_name=rev.pipeline_name,
        print_profile=rev.print_profile,
        slicer_name=rev.slicer_name,
        slicer_version=rev.slicer_version,
        has_snapshot=rev.id in rows.with_snapshot,
        used=any(f.id in rows.used for f in rev_files) or (sliced is not None and sliced.id in rows.used),
        files=[_file_out(f, rows.tag_ids.get(f.id)) for f in rev_files],
        slice_status=rev.slice_status,
        slice_error=rev.slice_error,
        slice_job_id=rev.slice_job_id,
        sliced_file=_file_out(sliced, rows.tag_ids.get(sliced.id)) if sliced is not None else None,
        created_by=rows.users.get(rev.created_by_id),
        created_at=rev.created_at,
        status_changed_at=rev.status_changed_at,
        print_count=rows.print_counts.get(rev.id, 0),
    )


def _sections(rows: _TreeRows) -> list[ProjectSectionOut]:
    """Every section in ``SECTIONS`` order; items as loaded, revisions newest first."""
    newest_valide = _newest_valide(rows.revisions)
    by_section: dict[str, list[ProjectItemOut]] = {section: [] for section in SECTIONS}
    for item in rows.items:
        item_revisions = sorted(rows.revisions_by_item.get(item.id, []), key=lambda r: r.number, reverse=True)
        fork_source = rows.revisions_by_id.get(item.forked_from_revision_id) if item.forked_from_revision_id else None
        fork_item = rows.items_by_id.get(fork_source.item_id) if fork_source else None
        by_section.setdefault(item.section, []).append(
            ProjectItemOut(
                id=item.id,
                section=item.section,
                name=item.name,
                name_key=item.name_key,
                forked_from=revision_ref(fork_source, fork_item) if fork_source and fork_item else None,
                revisions=[_revision_out(rev, item, rows, newest_valide) for rev in item_revisions],
            )
        )
    return [ProjectSectionOut(section=section, items=by_section[section]) for section in SECTIONS]


async def load_tree(db: AsyncSession, project: Project) -> ProjectTreeResponse:
    """The whole Fichiers view in one payload: one query per table + grouped usage checks."""
    rows = await _load_tree_rows(db, project)
    return ProjectTreeResponse(
        project_id=project.id,
        code=project.code,
        sections=_sections(rows),
    )


def find_item(tree: ProjectTreeResponse, item_id: int) -> ProjectItemOut | None:
    """The first item of ``tree`` with id ``item_id`` (sections in order), else None."""
    for section in tree.sections:
        for item in section.items:
            if item.id == item_id:
                return item
    return None


def find_revision(tree: ProjectTreeResponse, revision_id: int) -> ProjectRevisionOut | None:
    """The first revision of ``tree`` with id ``revision_id`` (sections, items in order), else None."""
    for section in tree.sections:
        for item in section.items:
            for rev in item.revisions:
                if rev.id == revision_id:
                    return rev
    return None
