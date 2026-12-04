import asyncio
import json
import logging
import os
import shutil
import tempfile
import uuid
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, fields
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse
from pydantic import ValidationError
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.api.routes.library import (
    _stream_upload_to_path,
    classify_file_type,
    get_library_dir,
    get_library_files_dir,
    to_absolute_path,
    to_relative_path,
)
from backend.app.api.routes.project_files import _build_zip, _TempFileResponse, content_length_capped_route
from backend.app.core.auth import (
    ApiKeyActor,
    RequestActor,
    RequestPrinterScope,
    RequirePermissionIfAuthEnabled,
    probe_permissions_if_auth_enabled,
    require_media_token_permission,
)
from backend.app.core.config import settings
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import PrinterScope
from backend.app.core.row_visibility import visible_row_clauses
from backend.app.models.aito_project import AitoProject  # Fenrir: only active orders' links block deletion
from backend.app.models.aito_task import AitoTask  # Fenrir: Aito tasks linked to a project block its deletion
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile, LibraryFolder
from backend.app.models.print_log import PrintLogEntry
from backend.app.models.print_queue import SLICE_WAIT_STATUSES, PrintQueueItem, PrintQueueVariant
from backend.app.models.project import PROJECT_PRIORITIES, PROJECT_STATUSES, Project
from backend.app.models.project_bom import ProjectBOMItem
from backend.app.models.project_event import ProjectEvent
from backend.app.models.project_item import (  # Fenrir: PDM items go with their project; revisions label archives
    ProjectItem,
    ProjectRevision,
)
from backend.app.models.project_tag import ProjectTag
from backend.app.models.user import User
from backend.app.schemas.project import (
    ArchivePreview,
    BatchAddArchives,
    BatchAddQueueItems,
    BOMItemCreate,
    BOMItemResponse,
    BOMItemUpdate,
    ProjectChildPreview,
    ProjectCreate,
    ProjectFileProgress,
    ProjectImport,
    ProjectListResponse,
    ProjectResponse,
    ProjectStats,
    ProjectUpdate,
    TimelineEvent,
)
from backend.app.services import (
    project_files as project_files_svc,  # Fenrir: a project delete takes its items
    project_storage,
)
from backend.app.services.library_folder_access import load_folder_index, visible_folder_ids
from backend.app.services.project_files import revision_label
from backend.app.services.project_tags import (
    UnknownTagError,
    apply_project_tag_input,
    project_tag_refs,
    sync_project_tags_from_string,
)
from backend.app.utils.http import build_content_disposition
from backend.app.utils.safe_path import PathTraversalError, safe_join_under

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["projects"])

# Serialises sub-project moves so the cycle check and the commit see no other move in between
# (as project_catalog._FOLDER_TREE_LOCK). shortcut: one process only; a second worker needs a DB lock.
_PARENT_TREE_LOCK = asyncio.Lock()


def _capped_post(path: str, permission: Permission, **kwargs):
    """``router.post`` on a route class that refuses an over-cap body before it is spooled."""
    route_class = content_length_capped_route(permission)

    def register(endpoint):
        router.add_api_route(path, endpoint, methods=["POST"], route_class_override=route_class, **kwargs)
        return endpoint

    return register


_RESPONSE_FIELDS = (
    "id",
    "code",
    "name",
    "description",
    "color",
    "status",
    "target_count",
    "target_parts_count",
    "target_sets",
    "notes",
    "attachments",
    "url",
    "cover_image_filename",
    "tags",
    "due_date",
    "priority",
    "budget",
    "is_template",
    "template_source_id",
    "parent_id",
    "created_at",
    "updated_at",
)


async def _project_response(
    db: AsyncSession, project: Project, *, parent_name: str | None = None, subtree: "_SubtreeReport | None" = None
) -> ProjectResponse:
    """The detail payload: own stats, tags and, given ``subtree``, the sub-project roll-up."""
    stats = await compute_project_stats(db, project.id, project.target_count, project.target_parts_count)
    return ProjectResponse(
        **{name: getattr(project, name) for name in _RESPONSE_FIELDS},
        tag_list=await _tag_list(db, project.id),
        parent_name=parent_name,
        children=subtree.child_previews if subtree else [],
        descendant_count=subtree.descendant_count if subtree else 0,
        rollup_stats=subtree.rollup if subtree else None,
        stats=stats,
    )


async def _parent_name(db: AsyncSession, project: Project) -> str | None:
    if not project.parent_id:
        return None
    return (await db.execute(select(Project.name).where(Project.id == project.parent_id))).scalar()


def _imported_priority(value: object) -> str:
    """An imported project's priority: one the editor accepts, else "normal"."""
    return value if isinstance(value, str) and value in PROJECT_PRIORITIES else "normal"


def _imported_status(value: object) -> str:
    """An imported project's status: one the editor accepts, else "active"."""
    return value if isinstance(value, str) and value in PROJECT_STATUSES else "active"


_FAILURE_STATUSES = ("failed", "aborted", "cancelled", "stopped")

# A completed run whose user verdict is 'reject' (#1898) finished on the
# machine but produced scrap — everywhere a project counts good parts, that
# run must not contribute. NULL verdict (never asked / not answered) counts
# as good, matching behaviour before the feature existed.
_NOT_REJECTED = or_(PrintLogEntry.user_verdict.is_(None), PrintLogEntry.user_verdict != "reject")
COMPLETED_PARTS_RUN = and_(PrintLogEntry.status == "completed", _NOT_REJECTED)
# The other half of the completed runs: finished on the machine, rejected by the user.
REJECTED_RUN = and_(PrintLogEntry.status == "completed", PrintLogEntry.user_verdict == "reject")

# Soft-deleted archives (#1343) keep their row — and therefore their
# ``project_id`` — after their files have been removed from disk, so that global
# Quick Stats can still count their filament / time / cost. Nothing in this
# module filtered on that, which left deleted prints listed on the project with
# thumbnails pointing at files that no longer exist, and no way to unassign them
# (the only unassign UI lives on the Archives page, which correctly hides them)
# — #2731.
#
# Every project-scoped query filters them out, counts included: a project that
# lists 11 prints must not claim 12. That is a deliberate divergence from the
# global Quick Stats behaviour, where the whole point of the soft delete is that
# the contribution survives. A project is a piece of work with a definite
# membership, not a lifetime total, so a print the user deleted has left it.
_LIVE_ARCHIVE = PrintArchive.deleted_at.is_(None)


@dataclass
class _ProjectTotals:
    """Raw per-project aggregates, before targets turn them into percentages.

    Kept addable so a master project's numbers are the plain sum of its own
    and every descendant's (#1264) — no second set of SQL that could drift
    from the single-project path.
    """

    total_runs: int = 0
    total_items: int = 0
    completed_items: int = 0
    failed_runs: int = 0
    total_time_seconds: float = 0.0
    total_filament_grams: float = 0.0
    filament_cost: float = 0.0
    energy_kwh: float = 0.0
    energy_cost: float = 0.0
    wear_cost: float = 0.0
    queued_prints: int = 0
    in_progress_prints: int = 0
    bom_total_items: int = 0
    bom_completed_items: int = 0
    bom_cost: float = 0.0

    def __add__(self, other: "_ProjectTotals") -> "_ProjectTotals":
        return _ProjectTotals(
            **{f.name: getattr(self, f.name) + getattr(other, f.name) for f in fields(_ProjectTotals)}
        )


async def _load_totals(db: AsyncSession, project_ids: Sequence[int]) -> dict[int, _ProjectTotals]:
    """Aggregate prints, queue and BOM for several projects at once.

    Grouped rather than one round trip per project because a master project
    has to aggregate its whole subtree, and the sub-project list shows each
    branch's own roll-up alongside it (#1264).

    Aggregates from ``print_log_entries`` joined to ``print_archives`` so
    every actual run contributes — pre-fix this counted ``print_archives``
    (one row per file), which under-reported every reprint by collapsing
    runs back into the source file (#1593). The Archive Print Log view
    already drives off the same source (``archives.py::list_archives_slim``),
    so project stats now stay aligned with the per-archive numbers.

    Orphan log entries (``archive_id IS NULL`` after archive deletion via
    ``ON DELETE SET NULL``) are excluded by the inner join — they can't
    be attributed to a project.

    Projects with nothing recorded are absent from every grouped result, so
    the caller gets a zeroed ``_ProjectTotals`` for them rather than a KeyError.
    """
    totals: dict[int, _ProjectTotals] = {pid: _ProjectTotals() for pid in project_ids}
    if not totals:
        return totals

    # Per-run aggregates. Each run's duration, filament, cost, and energy come
    # from the log row, not the source archive — so multi-plate 3MFs and
    # reprints both count correctly. The total/completed/failed splits are all
    # per-run too: quantity is summed per run, while failures are counted as
    # runs rather than parts.
    log_rows = await db.execute(
        select(
            PrintArchive.project_id.label("project_id"),
            func.count(PrintLogEntry.id).label("total_runs"),
            func.coalesce(func.sum(PrintLogEntry.duration_seconds), 0).label("total_time"),
            func.coalesce(func.sum(PrintLogEntry.filament_used_grams), 0).label("total_filament"),
            func.coalesce(func.sum(PrintLogEntry.cost), 0).label("total_filament_cost"),
            func.coalesce(func.sum(PrintLogEntry.energy_kwh), 0).label("total_energy"),
            func.coalesce(func.sum(PrintLogEntry.energy_cost), 0).label("total_energy_cost"),
            func.coalesce(func.sum(PrintLogEntry.wear_cost), 0).label("total_wear_cost"),
            func.coalesce(func.sum(PrintArchive.quantity), 0).label("total_items"),
            # A completed run the user marked as reject (#1898) produced no
            # usable parts — keep it out of the good-parts count.
            func.coalesce(
                func.sum(case((COMPLETED_PARTS_RUN, PrintArchive.quantity), else_=0)),
                0,
            ).label("completed_items"),
            func.coalesce(
                func.sum(case((PrintLogEntry.status.in_(_FAILURE_STATUSES), 1), else_=0)),
                0,
            ).label("failed_runs"),
        )
        .join(PrintArchive, PrintArchive.id == PrintLogEntry.archive_id)
        .where(PrintArchive.project_id.in_(list(totals)), _LIVE_ARCHIVE)
        .group_by(PrintArchive.project_id)
    )
    for row in log_rows:
        entry = totals[row.project_id]
        entry.total_runs = int(row.total_runs or 0)
        entry.total_time_seconds = float(row.total_time or 0)
        entry.total_filament_grams = float(row.total_filament or 0)
        entry.filament_cost = float(row.total_filament_cost or 0)
        entry.energy_kwh = float(row.total_energy or 0)
        entry.energy_cost = float(row.total_energy_cost or 0)
        entry.wear_cost = float(row.total_wear_cost or 0)
        entry.total_items = int(row.total_items or 0)
        entry.completed_items = int(row.completed_items or 0)
        entry.failed_runs = int(row.failed_runs or 0)

    queue_rows = await db.execute(
        select(
            PrintQueueItem.project_id.label("project_id"),
            func.coalesce(
                func.sum(case((PrintQueueItem.status.in_(("pending", *SLICE_WAIT_STATUSES)), 1), else_=0)), 0
            ).label("queued"),
            func.coalesce(func.sum(case((PrintQueueItem.status == "printing", 1), else_=0)), 0).label("in_progress"),
        )
        .where(PrintQueueItem.project_id.in_(list(totals)))
        .group_by(PrintQueueItem.project_id)
    )
    for row in queue_rows:
        entry = totals[row.project_id]
        entry.queued_prints = int(row.queued or 0)
        entry.in_progress_prints = int(row.in_progress or 0)

    bom_rows = await db.execute(
        select(
            ProjectBOMItem.project_id.label("project_id"),
            func.count(ProjectBOMItem.id).label("total"),
            func.sum(case((ProjectBOMItem.quantity_acquired >= ProjectBOMItem.quantity_needed, 1), else_=0)).label(
                "completed"
            ),
            func.coalesce(func.sum(ProjectBOMItem.unit_price * ProjectBOMItem.quantity_needed), 0).label("bom_cost"),
        )
        .where(ProjectBOMItem.project_id.in_(list(totals)))
        .group_by(ProjectBOMItem.project_id)
    )
    for row in bom_rows:
        entry = totals[row.project_id]
        entry.bom_total_items = int(row.total or 0)
        entry.bom_completed_items = int(row.completed or 0)
        entry.bom_cost = float(row.bom_cost or 0)

    return totals


def _stats_from_totals(
    totals: _ProjectTotals, target_count: int | None = None, target_parts_count: int | None = None
) -> ProjectStats:
    """Turn raw aggregates into the response shape, applying the targets."""
    # Calculate progress for plates (target_count vs total_archives)
    progress_percent = None
    remaining_prints = None
    if target_count and target_count > 0:
        progress_percent = round((totals.total_runs / target_count) * 100, 1)
        remaining_prints = max(0, target_count - totals.total_runs)

    # Calculate progress for parts (target_parts_count vs completed_items)
    parts_progress_percent = None
    remaining_parts = None
    if target_parts_count and target_parts_count > 0:
        parts_progress_percent = round((totals.completed_items / target_parts_count) * 100, 1)
        remaining_parts = max(0, target_parts_count - totals.completed_items)

    return ProjectStats(
        total_archives=totals.total_runs,
        total_items=totals.total_items,
        completed_prints=totals.completed_items,  # Sum of quantities for completed prints
        failed_prints=totals.failed_runs,
        queued_prints=totals.queued_prints,
        in_progress_prints=totals.in_progress_prints,
        total_print_time_hours=round(totals.total_time_seconds / 3600, 2),
        total_filament_grams=round(totals.total_filament_grams, 2),
        progress_percent=progress_percent,
        parts_progress_percent=parts_progress_percent,
        estimated_cost=round(totals.filament_cost, 2),
        total_energy_kwh=round(totals.energy_kwh, 3),
        total_energy_cost=round(totals.energy_cost, 3),
        total_wear_cost=round(totals.wear_cost, 3),
        remaining_prints=remaining_prints,
        remaining_parts=remaining_parts,
        bom_total_items=totals.bom_total_items,
        bom_completed_items=totals.bom_completed_items,
        bom_cost=round(totals.bom_cost, 2),
    )


async def compute_project_stats(
    db: AsyncSession, project_id: int, target_count: int | None = None, target_parts_count: int | None = None
) -> ProjectStats:
    """Compute statistics for a single project, excluding any sub-projects.

    Sub-project roll-ups go through ``compute_subtree_stats`` instead. This
    stays own-prints-only on purpose: it is what every existing caller means
    by "this project's numbers", and widening it would silently restate the
    figures of anyone who had already nested projects over the API.
    """
    totals = (await _load_totals(db, [project_id]))[project_id]
    return _stats_from_totals(totals, target_count, target_parts_count)


def _descendants_of(children: dict[int, list[int]], root_id: int) -> list[int]:
    """Every project nested under ``root_id``, at any depth, root excluded.

    Walked in Python off one already-fetched parent map rather than a recursive
    CTE, so SQLite and PostgreSQL stay on identical code paths.

    ``seen`` is not belt-and-braces. ``update_project`` only ever rejected a
    project as its own *direct* parent, so any database written before that
    guard was widened can hold A -> B -> A, and an unguarded walk over one
    would never terminate.
    """
    found: list[int] = []
    seen = {root_id}
    stack = [root_id]
    while stack:
        for child in children.get(stack.pop(), ()):
            if child in seen:
                continue
            seen.add(child)
            found.append(child)
            stack.append(child)
    return found


async def _project_descendants(db: AsyncSession, root_id: int) -> list[int]:
    """``_descendants_of`` for callers that only need the ids, not the totals."""
    rows = (await db.execute(select(Project.id, Project.parent_id).where(Project.parent_id.is_not(None)))).all()
    children: dict[int, list[int]] = {}
    for pid, parent_id in rows:
        children.setdefault(parent_id, []).append(pid)
    return _descendants_of(children, root_id)


@dataclass
class _SubtreeReport:
    """What the detail endpoint needs to describe a project and its tree."""

    descendant_count: int
    # None when the project has no sub-projects: the roll-up would be identical
    # to the project's own stats, and the UI uses its absence to stay quiet
    # rather than showing a second, equal set of numbers.
    rollup: ProjectStats | None
    child_previews: list[ProjectChildPreview]


async def compute_subtree_stats(db: AsyncSession, root_id: int) -> _SubtreeReport:
    """Roll a project's own numbers up with every sub-project beneath it (#1264).

    Four queries regardless of tree size or depth: one for the parent map, then
    the three grouped aggregates in ``_load_totals`` covering the whole subtree
    at once. Each direct child's preview carries *its* branch's roll-up, so the
    listed rows add up to the master's total minus the master's own prints.
    """
    rows = (
        await db.execute(
            select(
                Project.id,
                Project.parent_id,
                Project.name,
                Project.color,
                Project.status,
                Project.target_count,
                Project.target_parts_count,
            )
        )
    ).all()
    by_id = {row.id: row for row in rows}
    children: dict[int, list[int]] = {}
    for row in rows:
        if row.parent_id is not None:
            children.setdefault(row.parent_id, []).append(row.id)

    descendants = _descendants_of(children, root_id)
    if not descendants:
        return _SubtreeReport(descendant_count=0, rollup=None, child_previews=[])

    totals = await _load_totals(db, [root_id, *descendants])

    def branch(node_id: int) -> tuple[_ProjectTotals, list[int]]:
        """Totals for ``node_id`` plus everything under it, and that id list."""
        ids = [node_id, *_descendants_of(children, node_id)]
        summed = _ProjectTotals()
        for pid in ids:
            summed = summed + totals[pid]
        return summed, ids

    def summed_target(ids: Sequence[int], attr: str) -> int | None:
        """Targets add up across the tree; all-unset stays unset, not zero."""
        total = sum(getattr(by_id[pid], attr) or 0 for pid in ids)
        return total or None

    subtree_ids = [root_id, *descendants]
    root_totals, _ = branch(root_id)
    rollup = _stats_from_totals(
        root_totals,
        summed_target(subtree_ids, "target_count"),
        summed_target(subtree_ids, "target_parts_count"),
    )

    previews: list[ProjectChildPreview] = []
    for child_id in sorted(children.get(root_id, ()), key=lambda cid: by_id[cid].name):
        child = by_id[child_id]
        child_totals, child_ids = branch(child_id)
        # Progress here is runs-against-plate-target, matching what the child's
        # own page reports. It used to be completed *quantities* against the
        # same target, so a row's percentage disagreed with the page it linked
        # to.
        child_stats = _stats_from_totals(child_totals, summed_target(child_ids, "target_count"))
        previews.append(
            ProjectChildPreview(
                id=child.id,
                name=child.name,
                color=child.color,
                status=child.status,
                progress_percent=child_stats.progress_percent,
                descendant_count=len(child_ids) - 1,
                total_archives=child_stats.total_archives,
                completed_prints=child_stats.completed_prints,
                total_print_time_hours=child_stats.total_print_time_hours,
                total_filament_grams=child_stats.total_filament_grams,
                total_cost=round(
                    child_stats.estimated_cost
                    + child_stats.total_energy_cost
                    + child_stats.total_wear_cost
                    + child_stats.bom_cost,
                    2,
                ),
            )
        )

    return _SubtreeReport(descendant_count=len(descendants), rollup=rollup, child_previews=previews)


async def _write_project_tags(db: AsyncSession, project: Project, data, *, legacy_sent: bool) -> None:
    """Apply tag input from a create/update payload. ``tag_ids``/``new_tag_names``
    win; otherwise a legacy ``tags`` string (old clients, the edit modal) is
    converted into rows."""
    try:
        if data.tag_ids is not None or data.new_tag_names:
            tag_ids = data.tag_ids
            if tag_ids is None:
                # new names only: add to the current set instead of replacing it
                tag_ids = [ref.id for ref in await _tag_list(db, project.id)]
            await apply_project_tag_input(db, project, tag_ids=tag_ids, new_tag_names=data.new_tag_names or [])
        elif legacy_sent:
            await sync_project_tags_from_string(db, project)
    except UnknownTagError as exc:
        raise HTTPException(status_code=400, detail=f"Unknown tag ids: {exc.tag_ids}") from exc


async def _tag_list(db: AsyncSession, project_id: int):
    return (await project_tag_refs(db, [project_id]))[project_id]


@router.get("", response_model=list[ProjectListResponse])
@router.get("/", response_model=list[ProjectListResponse])
async def list_projects(
    status: str | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_READ),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """List all projects with basic stats."""
    # Archive previews show only archives on the caller's printers, each as
    # its latest print left it (the project's archive list also shows those
    # printed on one of theirs, as they see them); the counts and totals
    # cover every print.
    preview_scope = visible_row_clauses(
        PrintArchive, printer_scope, actor, Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN
    )
    query = select(Project)
    if status:
        query = query.where(Project.status == status)
    query = query.order_by(Project.updated_at.desc())

    result = await db.execute(query)
    projects = result.scalars().all()

    # Direct sub-project counts for every project in one pass (#1264). Counted
    # across all projects rather than the filtered page: a sub-project hidden
    # by the status filter is still a sub-project, and a parent that claimed
    # none would invite deleting it as if nothing hung off it.
    child_counts = dict(
        (
            await db.execute(
                select(Project.parent_id, func.count(Project.id))
                .where(Project.parent_id.is_not(None))
                .group_by(Project.parent_id)
            )
        ).all()
    )

    # Quick stats from the same grouped per-run aggregation as
    # ``compute_project_stats`` (#1593): quick stats and the full stats
    # endpoint must agree. Queue count = queued + printing.
    ids = [project.id for project in projects]
    totals = await _load_totals(db, ids)

    # Up to 6 most recent archive previews per project, in one windowed query.
    previews: dict[int | None, list[PrintArchive]] = {}
    if preview_scope is not None and ids:
        ranked = (
            select(
                PrintArchive.id.label("id"),
                func.row_number()
                .over(
                    partition_by=PrintArchive.project_id,
                    order_by=(PrintArchive.created_at.desc(), PrintArchive.id.desc()),
                )
                .label("rn"),
            )
            .where(PrintArchive.project_id.in_(ids), _LIVE_ARCHIVE, *preview_scope)
            .subquery()
        )
        rows = await db.execute(
            select(PrintArchive)
            .join(ranked, ranked.c.id == PrintArchive.id)
            .where(ranked.c.rn <= 6)
            .order_by(PrintArchive.created_at.desc(), PrintArchive.id.desc())
        )
        for archive in rows.scalars():
            previews.setdefault(archive.project_id, []).append(archive)

    response = []
    for project in projects:
        quick = totals[project.id]
        archive_count = quick.total_runs

        # Plates progress: archive_count / target_count
        progress_percent = None
        if project.target_count and project.target_count > 0:
            progress_percent = round((archive_count / project.target_count) * 100, 1)

        archives = previews.get(project.id, [])
        archive_previews = [
            ArchivePreview(
                id=a.id,
                print_name=a.print_name,
                thumbnail_path=a.thumbnail_path,
                status=a.status,
                filament_type=a.filament_type,
                filament_color=a.filament_color,
            )
            for a in archives
        ]

        response.append(
            ProjectListResponse(
                id=project.id,
                code=project.code,
                name=project.name,
                description=project.description,
                color=project.color,
                status=project.status,
                target_count=project.target_count,
                target_parts_count=project.target_parts_count,
                target_sets=project.target_sets,
                budget=project.budget,
                tags=project.tags,
                due_date=project.due_date,
                priority=project.priority,
                created_at=project.created_at,
                archive_count=archive_count,
                total_items=quick.total_items,
                completed_count=quick.completed_items,
                failed_count=quick.failed_runs,
                queue_count=quick.queued_prints + quick.in_progress_prints,
                progress_percent=progress_percent,
                parent_id=project.parent_id,
                child_count=child_counts.get(project.id, 0),
                archives=archive_previews,
                url=project.url,
                cover_image_filename=project.cover_image_filename,
            )
        )

    return response


@router.post("/", response_model=ProjectResponse)
async def create_project(
    data: ProjectCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_CREATE),
):
    """Create a new project."""
    if data.priority not in PROJECT_PRIORITIES:
        raise HTTPException(status_code=400, detail="Invalid priority")
    # Verify parent exists if specified; 0 is no parent, as on update
    data.parent_id = data.parent_id or None
    parent_name = None
    if data.parent_id:
        parent_result = await db.execute(select(Project).where(Project.id == data.parent_id))
        parent = parent_result.scalar_one_or_none()
        if not parent:
            raise HTTPException(status_code=400, detail="Parent project not found")
        parent_name = parent.name

    project = Project(
        name=data.name,
        description=data.description,
        color=data.color,
        target_count=data.target_count,
        target_parts_count=data.target_parts_count,
        target_sets=data.target_sets,
        notes=data.notes,
        tags=data.tags,
        due_date=data.due_date,
        priority=data.priority,
        budget=data.budget,
        parent_id=data.parent_id,
        url=data.url,
    )
    db.add(project)
    await db.flush()
    await _write_project_tags(db, project, data, legacy_sent=bool(data.tags))
    await db.refresh(project)
    return await _project_response(db, project, parent_name=parent_name)


# ============ Phase 8: Template Endpoints (Static routes BEFORE dynamic {project_id}) ============


@router.get("/templates", response_model=list[ProjectListResponse])
async def list_templates(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_READ),
):
    """List all project templates."""
    result = await db.execute(select(Project).where(Project.is_template.is_(True)).order_by(Project.name))
    templates = result.scalars().all()

    archive_counts: dict[int | None, int] = {}
    if templates:
        archive_counts = dict(
            (
                await db.execute(
                    select(PrintArchive.project_id, func.count(PrintArchive.id))
                    .where(PrintArchive.project_id.in_([t.id for t in templates]), _LIVE_ARCHIVE)
                    .group_by(PrintArchive.project_id)
                )
            ).all()
        )

    response = []
    for project in templates:
        archive_count = archive_counts.get(project.id, 0)

        response.append(
            ProjectListResponse(
                id=project.id,
                code=project.code,
                name=project.name,
                description=project.description,
                color=project.color,
                status=project.status,
                target_count=project.target_count,
                target_parts_count=project.target_parts_count,
                target_sets=project.target_sets,
                budget=project.budget,
                tags=project.tags,
                due_date=project.due_date,
                priority=project.priority,
                created_at=project.created_at,
                archive_count=archive_count,
                queue_count=0,
                progress_percent=None,
                archives=[],
                url=project.url,
                cover_image_filename=project.cover_image_filename,
            )
        )

    return response


@router.post("/from-template/{template_id}", response_model=ProjectResponse)
async def create_project_from_template(
    template_id: int,
    name: str = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_CREATE),
):
    """Create a new project from a template."""
    result = await db.execute(select(Project).where(Project.id == template_id))
    template = result.scalar_one_or_none()

    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    if not template.is_template:
        raise HTTPException(status_code=400, detail="Project is not a template")

    # Create new project
    project = Project(
        name=name or template.name.replace(" (Template)", ""),
        description=template.description,
        color=template.color,
        target_count=template.target_count,
        target_parts_count=template.target_parts_count,
        target_sets=template.target_sets,
        notes=template.notes,
        tags=template.tags,
        priority=template.priority,
        budget=template.budget,
        is_template=False,
        template_source_id=template.id,
        url=template.url,
    )
    db.add(project)
    await db.flush()
    await sync_project_tags_from_string(db, project)

    # Copy BOM items
    bom_result = await db.execute(select(ProjectBOMItem).where(ProjectBOMItem.project_id == template_id))
    bom_items = bom_result.scalars().all()

    for item in bom_items:
        new_item = ProjectBOMItem(
            project_id=project.id,
            name=item.name,
            quantity_needed=item.quantity_needed,
            quantity_acquired=0,
            unit_price=item.unit_price,
            sourcing_url=item.sourcing_url,
            stl_filename=item.stl_filename,
            remarks=item.remarks,
            sort_order=item.sort_order,
        )
        db.add(new_item)

    await db.flush()
    await db.refresh(project)
    return await _project_response(db, project)


# ============ Dynamic {project_id} Routes ============


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_READ),
):
    """Get a project by ID with detailed stats."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return await _project_response(
        db, project, parent_name=await _parent_name(db, project), subtree=await compute_subtree_stats(db, project.id)
    )


@router.patch("/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: int,
    data: ProjectUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_UPDATE),
):
    """Update a project."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # Update fields if provided
    if data.name is not None:
        project.name = data.name
    if data.description is not None:
        project.description = data.description
    if data.color is not None:
        project.color = data.color
    if data.status is not None:
        if data.status not in PROJECT_STATUSES:
            raise HTTPException(status_code=400, detail="Invalid status")
        project.status = data.status
    if data.target_count is not None:
        project.target_count = data.target_count
    if data.target_parts_count is not None:
        project.target_parts_count = data.target_parts_count
    # Sent-but-null clears the copies-per-file target (#1897); omitted leaves it
    # alone (same #2536 semantics as tags/due_date below).
    if "target_sets" in data.model_fields_set:
        project.target_sets = data.target_sets
    if data.notes is not None:
        project.notes = data.notes
    # Sent-but-null clears the field; omitted leaves it alone. Guarding on
    # ``is not None`` would make an emptied tags field or a removed due date
    # silently revert to the stored value (#2536).
    if "tags" in data.model_fields_set:
        project.tags = data.tags
    if "tag_ids" in data.model_fields_set or data.new_tag_names or "tags" in data.model_fields_set:
        await _write_project_tags(db, project, data, legacy_sent="tags" in data.model_fields_set)
    if "due_date" in data.model_fields_set:
        project.due_date = data.due_date
    if data.priority is not None:
        if data.priority not in PROJECT_PRIORITIES:
            raise HTTPException(status_code=400, detail="Invalid priority")
        project.priority = data.priority
    if "budget" in data.model_fields_set:
        project.budget = data.budget
    if "url" in data.model_fields_set:
        # Pydantic validator already guarantees http(s) prefix or None.
        project.url = data.url
    if data.parent_id is not None:
        # Verify parent exists and prevent circular reference
        if data.parent_id == project_id:
            raise HTTPException(status_code=400, detail="Project cannot be its own parent")
        if data.parent_id != 0:  # 0 means remove parent
            parent_result = await db.execute(select(Project).where(Project.id == data.parent_id))
            if not parent_result.scalar_one_or_none():
                raise HTTPException(status_code=400, detail="Parent project not found")
            # Refusing only the project itself left A -> B -> A reachable in two
            # calls, and a cycle has no root to roll figures up to — the walk in
            # ``_descendants_of`` would revisit forever without its seen-set
            # (#1264). Check and commit under one lock: two concurrent moves
            # A -> B and B -> A would each pass a check the other then breaks.
            async with _PARENT_TREE_LOCK:
                if data.parent_id in await _project_descendants(db, project_id):
                    raise HTTPException(
                        status_code=400, detail="Project cannot be moved under one of its own sub-projects"
                    )
                project.parent_id = data.parent_id
                await db.commit()
        else:
            project.parent_id = None

    await db.flush()
    await db.refresh(project)

    return await _project_response(
        db, project, parent_name=await _parent_name(db, project), subtree=await compute_subtree_stats(db, project.id)
    )


_LINKED_DETAIL = "This project is linked to Aito tasks; unlink them first"
_USED_DETAIL = "A file of this project was printed or delivered; the project cannot be deleted"


async def _refuse_if_in_use(db: AsyncSession, project_id: int, live_link) -> None:
    """409 when the project still owns PDM items, then when a live Aito task links it."""
    if (await db.execute(select(ProjectItem.id).where(ProjectItem.project_id == project_id).limit(1))).first():
        raise HTTPException(status_code=409, detail="This project has files; delete or move its items first")
    if (await db.execute(live_link.limit(1))).first():
        raise HTTPException(status_code=409, detail=_LINKED_DETAIL)


async def _delete_project_items(db: AsyncSession, project: Project) -> None:
    """Delete every PDM item of the project (rows, files to the trash), each committing on its own.

    Every revision is checked for a print or delivery first, so a used file refuses
    the project before any item goes. shortcut: an item used between that check and
    its own delete is refused alone, after earlier items were deleted; a retry finishes."""
    items = (await db.execute(select(ProjectItem).where(ProjectItem.project_id == project.id))).scalars().all()
    if not items:
        return
    revision_ids = (
        (await db.execute(select(ProjectRevision.id).where(ProjectRevision.item_id.in_([i.id for i in items]))))
        .scalars()
        .all()
    )
    for revision_id in revision_ids:
        if await project_files_svc.revision_is_used(db, revision_id):
            raise HTTPException(status_code=409, detail=_USED_DETAIL)
    for item in items:
        try:
            await project_files_svc.delete_item(db, project, item)
        except project_files_svc.ProjectFilesError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.delete("/{project_id}")
async def delete_project(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_DELETE),
):
    """Delete a project. Archives and queue items will have project_id set to NULL."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # Fenrir: a project linked from Aito tasks of a live order is still in use
    # (PDM §8). A trashed order's tasks cannot be unlinked (their routes 404),
    # so they don't block; their links are cleared so the id is never reused.
    live_orders = select(AitoProject.id).where(AitoProject.status != "deleted")
    live_link = select(AitoTask.id).where(
        AitoTask.linked_project_id == project_id, AitoTask.project_id.in_(live_orders)
    )
    if (await db.execute(live_link.limit(1))).first():
        raise HTTPException(status_code=409, detail=_LINKED_DETAIL)
    # Its PDM items go with it, files to the trash, through the same delete as
    # the item route; a printed or delivered file refuses the whole project.
    await _delete_project_items(db, project)
    project = await db.get(Project, project_id, populate_existing=True)  # item deletes committed
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    await _refuse_if_in_use(db, project_id, live_link)
    # Only links the check above let through are cleared: tasks outside a live
    # order. With no concurrent writer that is every link left (the check just
    # found no live one), so this clears the same rows an unrestricted UPDATE
    # would; a live link committed since is left alone for the re-check below.
    await db.execute(
        update(AitoTask)
        .where(AitoTask.linked_project_id == project_id, AitoTask.project_id.not_in(live_orders))
        .values(linked_project_id=None)
    )

    # Sub-projects move up to the deleted project's own parent rather than
    # being cut loose at the top level, so deleting a middle layer collapses
    # the tree by one instead of scattering a branch (#1264). Left to the ORM
    # this would null their parent_id instead, which loses the grandparent.
    await db.execute(update(Project).where(Project.parent_id == project_id).values(parent_id=project.parent_id))

    await db.execute(delete(ProjectTag).where(ProjectTag.project_id == project_id))
    await db.execute(delete(ProjectEvent).where(ProjectEvent.project_id == project_id))
    storage_dir = project.storage_dir
    await db.delete(project)

    # Fenrir: the check above ran before this request held the write lock, so a
    # drop or auto-filing could have committed an item since. The writes above
    # hold it now: re-check, and the 409 rolls the whole delete back (get_db).
    await db.flush()
    # Same for a task link made on a live order since the link check.
    await _refuse_if_in_use(db, project_id, live_link)
    await db.commit()

    # Only once the rows are gone: the project folder (its _trash included) and the cover image.
    await asyncio.to_thread(_remove_project_dirs, project_id, storage_dir)

    return {"message": "Project deleted"}


def _remove_project_dirs(project_id: int, storage_dir: str | None) -> None:
    """Best-effort removal of a deleted project's folders; a failure is logged, not raised."""
    dirs = [get_project_attachments_dir(project_id).parent]
    if storage_dir:
        try:
            path = project_storage.resolve_in_projects(storage_dir)
            if path != project_storage.projects_root().resolve():  # never the root holding every project
                dirs.append(path)
        except PathTraversalError:
            logger.warning("Project %s storage dir %r escapes the projects root; left alone", project_id, storage_dir)
    for path in dirs:
        if not path.exists():
            continue
        try:
            shutil.rmtree(path)
        except OSError as exc:
            logger.warning("Failed to remove %s of deleted project %s: %s", path, project_id, exc)


async def _archive_trace_labels(db: AsyncSession, archives: Sequence[PrintArchive]) -> dict[int, dict]:
    """Fenrir: revision label ("Item R3"), Aito task and its order per archive id, in two grouped queries."""
    revision_ids = {a.revision_id for a in archives if a.revision_id is not None}
    task_ids = {a.aito_task_id for a in archives if a.aito_task_id is not None}
    labels: dict[int, str] = {}
    if revision_ids:
        rows = await db.execute(
            select(ProjectRevision.id, ProjectRevision.number, ProjectItem.name)
            .join(ProjectItem, ProjectItem.id == ProjectRevision.item_id)
            .where(ProjectRevision.id.in_(revision_ids))
        )
        labels = {rid: revision_label(name, number) for rid, number, name in rows}
    orders: dict[int, int] = {}
    if task_ids:
        orders = dict(
            (await db.execute(select(AitoTask.id, AitoTask.project_id).where(AitoTask.id.in_(task_ids)))).all()
        )
    return {
        a.id: {
            "revision_label": labels.get(a.revision_id) if a.revision_id is not None else None,
            "aito_task_id": a.aito_task_id,
            "order_id": orders.get(a.aito_task_id) if a.aito_task_id is not None else None,
        }
        for a in archives
    }


@router.get("/{project_id}/archives")
async def list_project_archives(
    project_id: int,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_READ),
    can_read_aito: bool = Depends(probe_permissions_if_auth_enabled(Permission.AITO_READ)),  # Fenrir
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """List the archives of a project the caller may see in the archives."""
    # Verify project exists
    result = await db.execute(select(Project).where(Project.id == project_id))
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Project not found")

    # Get archives with both ``project`` and ``created_by`` eagerly loaded.
    # ``archive_to_response`` accesses ``archive.created_by.username`` to
    # surface the creator on the archive card; without selectinload that's
    # a lazy attribute access on a closed async session, which throws
    # ``MissingGreenlet`` and produces a 500. ``ArchiveService.list_archives``
    # already loads both — this route just got out of step.
    query = (
        select(PrintArchive)
        .options(selectinload(PrintArchive.project), selectinload(PrintArchive.created_by))
        .where(PrintArchive.project_id == project_id, _LIVE_ARCHIVE)
        .order_by(PrintArchive.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    visible = visible_row_clauses(
        PrintArchive, printer_scope, actor, Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN, by_runs=True
    )
    if visible is None:
        return []
    result = await db.execute(query.where(*visible))
    archives = result.scalars().all()

    # Import the response converter from archives module
    from backend.app.api.routes.archives import _load_run_aggregates, _scoped, archive_to_response
    from backend.app.services.archive_scope import scoped_views

    # Load run aggregates so the time/accuracy badge reads each archive's
    # latest print, as the main archives list does (#3375).
    run_aggregates = await _load_run_aggregates(db, [a.id for a in archives], printer_scope)
    # As the archives list shows them to a caller limited to some printers.
    views = await scoped_views(db, archives, printer_scope)

    # Fenrir: show which project revision / Aito task each print came from (one grouped lookup per page).
    labels = await _archive_trace_labels(db, archives)
    out = []
    for a in archives:
        data = _scoped(archive_to_response(a, run_aggregate=run_aggregates.get(a.id)), views.get(a.id))
        data.update(labels[a.id])
        if not can_read_aito:  # Fenrir: the Aito order behind a print is aito:read data
            data.update(aito_task_id=None, order_id=None)
        out.append(data)
    return out


@router.get("/{project_id}/queue")
async def list_project_queue(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_READ),
    can_read_aito: bool = Depends(probe_permissions_if_auth_enabled(Permission.AITO_READ)),  # Fenrir
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """List the queue items of a project the caller may see in the queue."""
    # Verify project exists
    result = await db.execute(select(Project).where(Project.id == project_id))
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Project not found")

    # Get queue items
    visible = visible_row_clauses(
        PrintQueueItem, printer_scope, actor, Permission.QUEUE_READ_ALL, Permission.QUEUE_READ_OWN
    )
    if visible is None:
        return []
    query = (
        select(PrintQueueItem)
        .where(PrintQueueItem.project_id == project_id, *visible)
        .order_by(PrintQueueItem.position)
    )
    result = await db.execute(query)
    items = result.scalars().all()

    if not can_read_aito:  # Fenrir: the Aito task behind a queued print is aito:read data
        out = []
        for item in items:
            data = jsonable_encoder(item)
            data["aito_task_id"] = None
            out.append(data)
        return out
    return items


@router.get("/{project_id}/file-progress", response_model=list[ProjectFileProgress])
async def get_project_file_progress(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_READ),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Per-file print status inside a project (#1897).

    For each of the project's library files — the files living in folders
    linked to the project, the same set the project detail page renders —
    reports:

    - ``completed_count`` / ``failed_count`` / ``rejected_count``:
      ``PrintLogEntry`` runs (same source as the aggregate project stats) of
      archives attributed to this project. Completed excludes runs the user
      rejected (#1898), which are counted on their own: a rejected run finished
      on the machine, so it is not a failure. Failed counts
      ``_FAILURE_STATUSES``, as the project's ``failed_prints`` does. Not
      scoped to the caller, like the project stats.
    - ``queued_count`` / ``printing_count``: ``pending`` / ``printing`` queue
      items that belong to the project or print one of its files, limited to
      the items the caller may see in the project queue. Every queue item is
      one print, like every run: a multi-plate 3MF queued plate by plate counts
      once per plate.

    A run or queue item is attributed to exactly one file, by the strongest
    available match:
    1. ``library_file_id`` (the queue item's own, then its archive's — stamped
       at queue dispatch since #1897),
    2. content hash (covers historical rows),
    3. filename (covers hash drift, e.g. re-sliced uploads of the same name).
    Files with every counter at zero are omitted — the frontend treats absence
    as 0.
    """
    result = await db.execute(select(Project.id).where(Project.id == project_id))
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Project not found")

    project_files = (
        select(LibraryFile.id)
        .join(LibraryFolder, LibraryFile.folder_id == LibraryFolder.id)
        .where(
            LibraryFolder.project_id == project_id,
            LibraryFile.deleted_at.is_(None),
            # Fenrir: project revision files are not File Manager files (PDM §6.1).
            LibraryFile.revision_id.is_(None),
        )
    )
    files_result = await db.execute(
        select(LibraryFile.id, LibraryFile.file_hash, LibraryFile.filename).where(LibraryFile.id.in_(project_files))
    )
    file_rows = files_result.all()
    if not file_rows:
        return []

    # First match wins within each tier, so iteration order (file id) is stable
    # when duplicates share a hash or filename.
    by_id = {fid for fid, _, _ in file_rows}
    by_hash: dict[str, int] = {}
    by_name: dict[str, int] = {}
    for fid, fhash, fname in sorted(file_rows):
        if fhash and fhash not in by_hash:
            by_hash[fhash] = fid
        if fname not in by_name:
            by_name[fname] = fid

    def resolve(file_ids: Sequence[int | None], hashes: Sequence[str | None], filename: str | None) -> int | None:
        for candidate in file_ids:
            if candidate in by_id:
                return candidate
        for content_hash in hashes:
            if content_hash and content_hash in by_hash:
                return by_hash[content_hash]
        if filename in by_name:
            return by_name[filename]
        return None

    counts: dict[int, dict[str, int]] = {}

    def add(fid: int | None, **deltas: int) -> None:
        if fid is None:
            return
        entry = counts.setdefault(
            fid,
            {"completed_count": 0, "failed_count": 0, "rejected_count": 0, "queued_count": 0, "printing_count": 0},
        )
        for key, value in deltas.items():
            entry[key] += value

    runs_result = await db.execute(
        select(
            PrintArchive.library_file_id,
            PrintArchive.content_hash,
            PrintArchive.filename,
            func.coalesce(func.sum(case((COMPLETED_PARTS_RUN, 1), else_=0)), 0),
            func.coalesce(func.sum(case((PrintLogEntry.status.in_(_FAILURE_STATUSES), 1), else_=0)), 0),
            func.coalesce(func.sum(case((REJECTED_RUN, 1), else_=0)), 0),
        )
        .join(PrintArchive, PrintArchive.id == PrintLogEntry.archive_id)
        .where(
            PrintArchive.project_id == project_id,
            or_(PrintLogEntry.status == "completed", PrintLogEntry.status.in_(_FAILURE_STATUSES)),
            _LIVE_ARCHIVE,
        )
        .group_by(PrintArchive.library_file_id, PrintArchive.content_hash, PrintArchive.filename)
    )
    for lib_file_id, content_hash, filename, completed, failed, rejected in runs_result.all():
        add(
            resolve([lib_file_id], [content_hash], filename),
            completed_count=int(completed),
            failed_count=int(failed),
            rejected_count=int(rejected),
        )

    # The project's queue as list_project_queue shows it to the caller, plus
    # jobs of the project's files queued without the project.
    visible = visible_row_clauses(
        PrintQueueItem, printer_scope, actor, Permission.QUEUE_READ_ALL, Permission.QUEUE_READ_OWN
    )
    if visible is not None:
        queue_result = await db.execute(
            select(
                PrintQueueItem.library_file_id,
                LibraryFile.file_hash,
                LibraryFile.filename,
                PrintArchive.library_file_id,
                PrintArchive.content_hash,
                PrintArchive.filename,
                func.coalesce(func.sum(case((PrintQueueItem.status == "pending", 1), else_=0)), 0),
                func.coalesce(func.sum(case((PrintQueueItem.status == "printing", 1), else_=0)), 0),
            )
            .outerjoin(LibraryFile, LibraryFile.id == PrintQueueItem.library_file_id)
            .outerjoin(PrintArchive, PrintArchive.id == PrintQueueItem.archive_id)
            .where(
                PrintQueueItem.status.in_(("pending", "printing")),
                or_(PrintQueueItem.project_id == project_id, PrintQueueItem.library_file_id.in_(project_files)),
                *visible,
            )
            .group_by(
                PrintQueueItem.library_file_id,
                LibraryFile.file_hash,
                LibraryFile.filename,
                PrintArchive.library_file_id,
                PrintArchive.content_hash,
                PrintArchive.filename,
            )
        )
        for (
            item_file_id,
            item_file_hash,
            item_filename,
            archive_file_id,
            archive_hash,
            archive_filename,
            queued,
            printing,
        ) in queue_result.all():
            add(
                resolve(
                    [item_file_id, archive_file_id], [item_file_hash, archive_hash], item_filename or archive_filename
                ),
                queued_count=int(queued),
                printing_count=int(printing),
            )

    return [ProjectFileProgress(file_id=fid, **entry) for fid, entry in sorted(counts.items()) if any(entry.values())]


def _editable_rows(
    model: type[PrintArchive] | type[PrintQueueItem],
    ids: list[int],
    printer_scope: PrinterScope,
    actor: User | ApiKeyActor | None,
    all_permission: Permission,
    own_permission: Permission,
):
    """Select the rows of ``ids`` the caller may relink, or None for none of them.

    The same rows the caller could change through the archive or queue edit.
    Rows outside are skipped like missing ones, so the count names no hidden
    id. An API key changes what its owner could.
    """
    clauses = visible_row_clauses(model, printer_scope, actor, all_permission, own_permission)
    if clauses is None:
        return None
    return select(model).where(model.id.in_(ids), *clauses)


@router.post("/{project_id}/add-archives")
async def add_archives_to_project(
    project_id: int,
    data: BatchAddArchives,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Batch add archives to a project."""
    # Verify project exists
    result = await db.execute(select(Project).where(Project.id == project_id))
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Project not found")

    query = _editable_rows(
        PrintArchive,
        data.archive_ids,
        printer_scope,
        actor,
        Permission.ARCHIVES_UPDATE_ALL,
        Permission.ARCHIVES_UPDATE_OWN,
    )
    archives = (await db.execute(query)).scalars().all() if query is not None else []
    for archive in archives:
        archive.project_id = project_id

    return {"message": f"Added {len(archives)} archives to project", "count": len(archives)}


@router.post("/{project_id}/add-queue")
async def add_queue_items_to_project(
    project_id: int,
    data: BatchAddQueueItems,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Batch add queue items to a project."""
    # Verify project exists
    result = await db.execute(select(Project).where(Project.id == project_id))
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Project not found")

    query = _editable_rows(
        PrintQueueItem,
        data.queue_item_ids,
        printer_scope,
        actor,
        Permission.QUEUE_UPDATE_ALL,
        Permission.QUEUE_UPDATE_OWN,
    )
    items = (await db.execute(query)).scalars().all() if query is not None else []
    for item in items:
        item.project_id = project_id

    return {"message": f"Added {len(items)} queue items to project", "count": len(items)}


@router.post("/{project_id}/remove-archives")
async def remove_archives_from_project(
    project_id: int,
    data: BatchAddArchives,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Remove archives from a project (sets project_id to NULL)."""
    query = _editable_rows(
        PrintArchive,
        data.archive_ids,
        printer_scope,
        actor,
        Permission.ARCHIVES_UPDATE_ALL,
        Permission.ARCHIVES_UPDATE_OWN,
    )
    archives = (
        (await db.execute(query.where(PrintArchive.project_id == project_id))).scalars().all()
        if query is not None
        else []
    )
    for archive in archives:
        archive.project_id = None

    return {"message": f"Removed {len(archives)} archives from project", "count": len(archives)}


def get_project_attachments_dir(project_id: int) -> Path:
    """Directory holding a project's cover image (named for the file
    attachments it once held as well)."""
    base_dir = Path(settings.archive_dir)
    return base_dir / "projects" / str(project_id) / "attachments"


# Cover-image upload accepts only common web-renderable image types (#1155);
# .svg/.ico don't render well as a card thumbnail.
COVER_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
COVER_IMAGE_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
COVER_IMAGE_MAX_BYTES = 20 * 1024 * 1024


@_capped_post("/{project_id}/cover-image", Permission.PROJECTS_UPDATE)
async def upload_project_cover_image(
    project_id: int,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_UPDATE),
):
    """Upload (or replace) the project's cover image (#1155).

    Stored alongside other attachments but tracked via Project.cover_image_filename
    so swap/delete operations don't touch the attachments list. Replaces any
    existing cover image — the prior file is deleted once the new one is saved
    and recorded, so a failed upload keeps the old cover.
    """
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    original_name = file.filename or "cover"
    ext = os.path.splitext(original_name)[1].lower()
    if ext not in COVER_IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Cover image must be one of {sorted(COVER_IMAGE_EXTENSIONS)}",
        )

    attachments_dir = get_project_attachments_dir(project_id)
    attachments_dir.mkdir(parents=True, exist_ok=True)

    unique_filename = f"cover_{uuid.uuid4().hex}{ext}"
    file_path = attachments_dir / unique_filename  # SEC-PATH-OK: unique_filename = f"cover_{uuid.uuid4().hex}{ext}"
    try:
        size, _digest = await _stream_upload_to_path(file, file_path, COVER_IMAGE_MAX_BYTES)
    except OSError as e:
        logger.error("Failed to save cover image: %s", e)
        raise HTTPException(status_code=500, detail="Failed to save cover image")

    old_filename = project.cover_image_filename
    project.cover_image_filename = unique_filename
    try:
        await db.commit()
    except BaseException:
        file_path.unlink(missing_ok=True)
        raise

    # Best-effort: a missing/locked old file shouldn't fail a saved replacement.
    if old_filename:
        try:
            safe_join_under(attachments_dir, old_filename, http=False).unlink(missing_ok=True)
        except (OSError, PathTraversalError) as e:
            logger.warning("Failed to delete old cover image %s: %s", old_filename, e)

    return {
        "status": "success",
        "filename": unique_filename,
        "size": size,
    }


@router.get("/{project_id}/cover-image")
async def get_project_cover_image(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = Depends(require_media_token_permission(Permission.PROJECTS_READ)),
):
    """Stream the project's cover image (#1155).

    Browsers can't attach `Authorization: Bearer ...` to `<img src>` requests,
    so this route accepts a `?token=` media credential, the same one
    /archives/{id}/thumbnail takes. The frontend wraps URLs with `withMediaToken`.

    Gated on ``projects:read`` like every other project route. It used to take
    the camera-stream token, which required ``camera:view`` instead -- an
    unrelated permission that a user could hold without any project access, and
    that a project reader could easily lack (#3025). Projects carry no
    ``created_by_id``, so there is no per-row owner to check beyond that."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not project.cover_image_filename:
        raise HTTPException(status_code=404, detail="No cover image set")

    file_path = get_project_attachments_dir(project_id) / project.cover_image_filename
    if not file_path.exists():
        # DB references a file that vanished from disk — clear the dangling
        # reference so future GETs get a clean 404 instead of repeatedly
        # touching the filesystem.
        logger.warning("Cover image file missing for project %s: %s", project_id, file_path)
        project.cover_image_filename = None
        await db.commit()
        raise HTTPException(status_code=404, detail="Cover image file not found")

    ext = os.path.splitext(project.cover_image_filename)[1].lower()
    media_type = COVER_IMAGE_CONTENT_TYPES.get(ext, "application/octet-stream")
    return FileResponse(file_path, media_type=media_type)


@router.delete("/{project_id}/cover-image")
async def delete_project_cover_image(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_UPDATE),
):
    """Remove the project's cover image (#1155)."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    if project.cover_image_filename:
        file_path = get_project_attachments_dir(project_id) / project.cover_image_filename
        if file_path.exists():
            try:
                os.remove(file_path)
            except OSError as e:
                logger.warning("Failed to delete cover image file %s: %s", file_path, e)
        project.cover_image_filename = None
        db.add(project)
        await db.flush()
        await db.commit()

    return {"status": "success"}


# ============ Phase 7: BOM Endpoints ============


async def _visible_archive_names(
    db: AsyncSession, archive_ids, printer_scope: PrinterScope, actor: User | ApiKeyActor | None
) -> dict[int, str | None]:
    """Print names of the archives among ``archive_ids`` the caller can see.

    As the project's archive list: live archives the caller sees there. An
    archive missing from the result reads as missing.
    """
    ids = {i for i in archive_ids if i}
    visible = visible_row_clauses(
        PrintArchive, printer_scope, actor, Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN
    )
    if not ids or visible is None:
        return {}
    query = select(PrintArchive.id, PrintArchive.print_name).where(PrintArchive.id.in_(ids), _LIVE_ARCHIVE, *visible)
    return dict((await db.execute(query)).all())


async def _ensure_linkable_archive(
    db: AsyncSession, archive_id: int, printer_scope: PrinterScope, actor: User | ApiKeyActor | None
) -> None:
    """Refuse a link to an archive the caller cannot see; hidden reads as missing."""
    if archive_id not in await _visible_archive_names(db, [archive_id], printer_scope, actor):
        raise HTTPException(status_code=400, detail="Archive not found")


def _bom_response(item: ProjectBOMItem, visible_names: dict[int, str | None]) -> BOMItemResponse:
    archive_id = item.archive_id if item.archive_id in visible_names else None
    return BOMItemResponse(
        id=item.id,
        project_id=item.project_id,
        name=item.name,
        quantity_needed=item.quantity_needed,
        quantity_acquired=item.quantity_acquired,
        unit_price=item.unit_price,
        sourcing_url=item.sourcing_url,
        archive_id=archive_id,
        archive_name=visible_names[archive_id] if archive_id is not None else None,
        stl_filename=item.stl_filename,
        remarks=item.remarks,
        sort_order=item.sort_order,
        is_complete=item.quantity_acquired >= item.quantity_needed,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


@router.get("/{project_id}/bom", response_model=list[BOMItemResponse])
async def list_bom_items(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_READ),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """List all BOM items for a project."""
    # Verify project exists
    result = await db.execute(select(Project).where(Project.id == project_id))
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Project not found")

    # Get BOM items
    result = await db.execute(
        select(ProjectBOMItem)
        .where(ProjectBOMItem.project_id == project_id)
        .order_by(ProjectBOMItem.sort_order, ProjectBOMItem.id)
    )
    items = result.scalars().all()

    names = await _visible_archive_names(db, [item.archive_id for item in items], printer_scope, actor)
    return [_bom_response(item, names) for item in items]


@router.post("/{project_id}/bom", response_model=BOMItemResponse)
async def create_bom_item(
    project_id: int,
    data: BOMItemCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Add a BOM item to a project."""
    # Verify project exists
    result = await db.execute(select(Project).where(Project.id == project_id))
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Project not found")

    # 0 means no archive, as on update.
    archive_id = data.archive_id or None
    if archive_id is not None:
        await _ensure_linkable_archive(db, archive_id, printer_scope, actor)

    # Get max sort order
    max_order_result = await db.execute(
        select(func.max(ProjectBOMItem.sort_order)).where(ProjectBOMItem.project_id == project_id)
    )
    max_order = max_order_result.scalar() or 0

    item = ProjectBOMItem(
        project_id=project_id,
        name=data.name,
        quantity_needed=data.quantity_needed,
        unit_price=data.unit_price,
        sourcing_url=data.sourcing_url,
        archive_id=archive_id,
        stl_filename=data.stl_filename,
        remarks=data.remarks,
        sort_order=max_order + 1,
    )
    db.add(item)
    await db.flush()
    await db.refresh(item)

    return _bom_response(item, await _visible_archive_names(db, [item.archive_id], printer_scope, actor))


@router.patch("/{project_id}/bom/{item_id}", response_model=BOMItemResponse)
async def update_bom_item(
    project_id: int,
    item_id: int,
    data: BOMItemUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Update a BOM item."""
    result = await db.execute(
        select(ProjectBOMItem).where(
            ProjectBOMItem.id == item_id,
            ProjectBOMItem.project_id == project_id,
        )
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="BOM item not found")

    if data.name is not None:
        item.name = data.name
    if data.quantity_needed is not None:
        item.quantity_needed = data.quantity_needed
    if data.quantity_acquired is not None:
        item.quantity_acquired = data.quantity_acquired
    if data.unit_price is not None:
        item.unit_price = data.unit_price if data.unit_price != 0 else None
    if data.sourcing_url is not None:
        item.sourcing_url = data.sourcing_url if data.sourcing_url else None
    if data.archive_id is not None:
        # Also when unchanged: a hidden current link must answer as a missing one,
        # or resending its id would confirm it.
        if data.archive_id != 0:
            await _ensure_linkable_archive(db, data.archive_id, printer_scope, actor)
        item.archive_id = data.archive_id if data.archive_id != 0 else None
    if data.stl_filename is not None:
        item.stl_filename = data.stl_filename if data.stl_filename else None
    if data.remarks is not None:
        item.remarks = data.remarks if data.remarks else None

    await db.flush()
    await db.refresh(item)

    return _bom_response(item, await _visible_archive_names(db, [item.archive_id], printer_scope, actor))


@router.delete("/{project_id}/bom/{item_id}")
async def delete_bom_item(
    project_id: int,
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_UPDATE),
):
    """Delete a BOM item."""
    result = await db.execute(
        select(ProjectBOMItem).where(
            ProjectBOMItem.id == item_id,
            ProjectBOMItem.project_id == project_id,
        )
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="BOM item not found")

    await db.delete(item)

    return {"status": "success", "message": "BOM item deleted"}


@router.post("/{project_id}/create-template", response_model=ProjectResponse)
async def create_template_from_project(
    project_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_CREATE),
):
    """Create a template from an existing project."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    source = result.scalar_one_or_none()

    if not source:
        raise HTTPException(status_code=404, detail="Project not found")

    # Create template
    template = Project(
        name=f"{source.name} (Template)",
        description=source.description,
        color=source.color,
        target_count=source.target_count,
        target_parts_count=source.target_parts_count,
        target_sets=source.target_sets,
        notes=source.notes,
        tags=source.tags,
        priority=source.priority,
        budget=source.budget,
        is_template=True,
        template_source_id=source.id,
        url=source.url,
    )
    db.add(template)
    await db.flush()
    await sync_project_tags_from_string(db, template)

    # Copy BOM items
    bom_result = await db.execute(select(ProjectBOMItem).where(ProjectBOMItem.project_id == project_id))
    bom_items = bom_result.scalars().all()

    for item in bom_items:
        new_item = ProjectBOMItem(
            project_id=template.id,
            name=item.name,
            quantity_needed=item.quantity_needed,
            quantity_acquired=0,
            unit_price=item.unit_price,
            sourcing_url=item.sourcing_url,
            stl_filename=item.stl_filename,
            remarks=item.remarks,
            sort_order=item.sort_order,
        )
        db.add(new_item)

    await db.flush()
    await db.refresh(template)
    return await _project_response(db, template)


# ============ Phase 9: Timeline Endpoint ============


def _queue_item_name(item: PrintQueueItem) -> str | None:
    """The name a queued job goes by, from its archive or library file.

    Same sources as the queue page: the archive's print name or file name, but
    not from a deleted archive, then the library file's print name or file name,
    then for a job for any of several models (#671) its first candidate's file.
    """
    if item.archive is not None and item.archive.deleted_at is None:
        name = item.archive.print_name or item.archive.filename
        if name:
            return name
    if item.library_file is not None:
        metadata = item.library_file.file_metadata or {}
        return metadata.get("print_name") or item.library_file.filename
    if item.variants and item.variants[0].library_file is not None:
        return item.variants[0].library_file.filename
    return None


# Fenrir: the stored project events (spec §4.4) the timeline shows, by kind.
_PROJECT_EVENT_TITLES = {
    "project.revision_added": "Revision added",
    "project.revision_status_changed": "Revision status changed",
    "task.project_linked": "Linked to an order",
    "task.project_unlinked": "Unlinked from an order",
    "task.deliveries_changed": "Delivered files changed",
}


def _project_event_description(event: ProjectEvent) -> str | None:
    """The line under a stored event's title: the revision (and its status
    change), or the order (and the revisions it gained or lost)."""
    detail = event.detail or {}
    if not event.kind.startswith("task."):
        if event.kind == "project.revision_status_changed" and event.subject_label:
            return f"{event.subject_label}: {detail.get('from')} → {detail.get('to')}"
        return event.subject_label
    parts = [f"#{detail.get('order_id')}", detail.get("client_name"), event.subject_label]
    changes = [f"+{label}" for label in detail.get("added", [])] + [f"−{label}" for label in detail.get("removed", [])]
    return " · ".join(part for part in parts if part) + (": " + ", ".join(changes) if changes else "")


@router.get("/{project_id}/timeline", response_model=list[TimelineEvent])
async def get_project_timeline(
    project_id: int,
    limit: int = Query(default=50, ge=1, le=500),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_READ),
    can_read_aito: bool = Depends(probe_permissions_if_auth_enabled(Permission.AITO_READ)),  # Fenrir
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Get timeline of events for a project, from the archives and queue items
    the caller may see there."""
    # Verify project exists
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    events = []

    # Project creation event
    events.append(
        TimelineEvent(
            event_type="project_created",
            timestamp=project.created_at,
            title="Project created",
            description=f"Project '{project.name}' was created",
        )
    )

    # One event per print run (#3673). An archive collects every print of its
    # file as runs, and its own status and times follow the latest one, so one
    # event per archive went quiet while a project kept printing the same file.
    # Runs the user rejected are left out, as the project stats leave them out
    # of the good parts. The limit counts runs, so a long series still shows its
    # latest prints.
    visible_runs = visible_row_clauses(
        PrintArchive, printer_scope, actor, Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN, by_runs=True
    )
    if visible_runs is not None:
        run_query = (
            select(PrintLogEntry, PrintArchive.print_name)
            .join(PrintArchive, PrintArchive.id == PrintLogEntry.archive_id)
            .where(
                PrintArchive.project_id == project_id,
                _LIVE_ARCHIVE,
                *visible_runs,
                PrintLogEntry.status.in_(("completed", "failed")),
                _NOT_REJECTED,
            )
            .order_by(
                func.coalesce(PrintLogEntry.completed_at, PrintLogEntry.created_at).desc(), PrintLogEntry.id.desc()
            )
            .limit(limit)
        )
        # Only the runs printed on the caller's printers, of the archives they see
        run_scope = printer_scope.where(PrintLogEntry.printer_id)
        if run_scope is not None:
            run_query = run_query.where(run_scope)
        for run, archive_name in (await db.execute(run_query)).all():
            name = run.print_name or archive_name
            if run.status == "completed":
                events.append(
                    TimelineEvent(
                        event_type="print_completed",
                        timestamp=run.completed_at or run.created_at,
                        title="Print completed",
                        description=name,
                        metadata={
                            "archive_id": run.archive_id,
                            "print_time_hours": round((run.duration_seconds or 0) / 3600, 2),
                            "filament_grams": round(run.filament_used_grams or 0, 1),
                        },
                    )
                )
            else:
                events.append(
                    TimelineEvent(
                        event_type="print_failed",
                        timestamp=run.completed_at or run.created_at,
                        title="Print failed",
                        description=name,
                        metadata={"archive_id": run.archive_id},
                    )
                )

    # Archives from before the print log have no runs: they keep one event,
    # the ones the project's archive list shows
    visible_archives = visible_row_clauses(
        PrintArchive, printer_scope, actor, Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN
    )
    archives = []
    if visible_archives is not None:
        archive_query = (
            select(PrintArchive)
            .where(
                PrintArchive.project_id == project_id,
                _LIVE_ARCHIVE,
                *visible_archives,
                ~select(PrintLogEntry.id).where(PrintLogEntry.archive_id == PrintArchive.id).exists(),
            )
            .order_by(PrintArchive.created_at.desc())
            .limit(limit)
        )
        archives = (await db.execute(archive_query)).scalars().all()

    for archive in archives:
        if archive.status == "completed":
            events.append(
                TimelineEvent(
                    event_type="print_completed",
                    timestamp=archive.completed_at or archive.created_at,
                    title="Print completed",
                    description=archive.print_name,
                    metadata={
                        "archive_id": archive.id,
                        "print_time_hours": round((archive.print_time_seconds or 0) / 3600, 2),
                        "filament_grams": round(archive.filament_used_grams or 0, 1),
                    },
                )
            )
        elif archive.status == "failed":
            events.append(
                TimelineEvent(
                    event_type="print_failed",
                    timestamp=archive.completed_at or archive.created_at,
                    title="Print failed",
                    description=archive.print_name,
                    metadata={"archive_id": archive.id},
                )
            )

    # Get queue items, the ones the project's queue list shows
    visible_items = visible_row_clauses(
        PrintQueueItem, printer_scope, actor, Permission.QUEUE_READ_ALL, Permission.QUEUE_READ_OWN
    )
    queue_items = []
    if visible_items is not None:
        queue_query = (
            select(PrintQueueItem)
            .where(PrintQueueItem.project_id == project_id, *visible_items)
            .options(
                selectinload(PrintQueueItem.archive),
                selectinload(PrintQueueItem.library_file),
                selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file),
            )
            .order_by(PrintQueueItem.created_at.desc())
            .limit(limit)
        )
        queue_items = (await db.execute(queue_query)).scalars().all()

    for item in queue_items:
        if item.status == "printing":
            events.append(
                TimelineEvent(
                    event_type="print_started",
                    timestamp=item.started_at or item.created_at,
                    title="Print started",
                    description=_queue_item_name(item),
                    metadata={"queue_item_id": item.id},
                )
            )
        elif item.status in ("pending", *SLICE_WAIT_STATUSES):
            events.append(
                TimelineEvent(
                    event_type="queued",
                    timestamp=item.created_at,
                    title="Added to queue",
                    description=_queue_item_name(item),
                    metadata={"queue_item_id": item.id},
                )
            )

    # Fenrir: the project's own event log (spec §4.4). Events naming an order
    # only for callers who may read Aito, like GET /aito/projects/{id}/orders
    # (an API key never may: aito:read is API-key-denied).
    kinds = [kind for kind in _PROJECT_EVENT_TITLES if can_read_aito or not kind.startswith("task.")]
    stored = await db.execute(
        select(ProjectEvent)
        .where(ProjectEvent.project_id == project_id, ProjectEvent.kind.in_(kinds))
        .order_by(ProjectEvent.occurred_at.desc(), ProjectEvent.id.desc())
        .limit(limit)
    )
    for row in stored.scalars():
        events.append(
            TimelineEvent(
                event_type=row.kind,
                timestamp=row.occurred_at,
                title=_PROJECT_EVENT_TITLES[row.kind],
                description=_project_event_description(row),
                metadata={**(row.detail or {}), "actor": row.actor},
            )
        )

    # Sort by timestamp descending
    events.sort(key=lambda e: e.timestamp, reverse=True)

    return events[:limit]


# ============ Phase 10: Import/Export Endpoints ============


def _stored_library_path(stored: str | None) -> Path | None:
    """Where a library file's stored path points.

    Paths are relative to the data directory, except those of files imported
    by older versions, which are relative to the library directory.
    """
    try:
        path = to_absolute_path(stored)
    except ValueError:
        return None
    if path is not None and not path.exists() and stored and not Path(stored).is_absolute():
        try:
            legacy = safe_join_under(get_library_dir(), *Path(stored).parts, http=False)
        except PathTraversalError:
            return path
        if legacy.exists():
            return legacy
    return path


@router.get("/{project_id}/export")
async def export_project(
    project_id: int,
    format: str = "zip",  # "zip" (with files) or "json" (metadata only)
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_READ),
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Export a project. Use format=zip (default) for full export with files, or format=json for metadata only."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # Get BOM items
    bom_result = await db.execute(
        select(ProjectBOMItem).where(ProjectBOMItem.project_id == project_id).order_by(ProjectBOMItem.sort_order)
    )
    bom_items = bom_result.scalars().all()

    bom_export = [
        {
            "name": item.name,
            "quantity_needed": item.quantity_needed,
            "quantity_acquired": item.quantity_acquired,
            "unit_price": item.unit_price,
            "sourcing_url": item.sourcing_url,
            "stl_filename": item.stl_filename,
            "remarks": item.remarks,
        }
        for item in bom_items
    ]

    # Get linked folders and their files
    folders_result = await db.execute(
        select(LibraryFolder).where(LibraryFolder.project_id == project_id).order_by(LibraryFolder.name)
    )
    linked_folders = folders_result.scalars().all()

    # The folders and files the caller could open in the library, and no more.
    reads_all_files = actor is None or actor.has_permission(Permission.LIBRARY_READ_ALL.value)
    if actor is not None and not reads_all_files:
        if actor.has_permission(Permission.LIBRARY_READ_OWN.value):
            visible = visible_folder_ids(await load_folder_index(db), actor)
            linked_folders = [f for f in linked_folders if visible is None or f.id in visible]
        else:
            linked_folders = []

    folders_export = []
    files_to_include = []  # (archive_path, zip_path)

    for folder in linked_folders:
        # Get files in this folder
        own_files = [] if actor is None or reads_all_files else [LibraryFile.created_by_id == actor.id]
        files_result = await db.execute(
            LibraryFile.active()
            .where(
                LibraryFile.folder_id == folder.id,
                *own_files,
                # Fenrir: project revision files are not File Manager files (PDM §6.1).
                LibraryFile.revision_id.is_(None),
            )
            .order_by(LibraryFile.filename)
        )
        files = files_result.scalars().all()

        folder_files = []
        for f in files:
            folder_files.append(
                {
                    "filename": f.filename,
                    "file_type": f.file_type,
                    "notes": f.notes,
                }
            )
            # Add file to include in ZIP
            file_path = _stored_library_path(f.file_path)
            if file_path is not None and file_path.exists():
                zip_path = f"files/{folder.name}/{f.filename}"
                files_to_include.append((file_path, zip_path))
                # Also include thumbnail if exists
                if f.thumbnail_path:
                    thumb_path = _stored_library_path(f.thumbnail_path)
                    if thumb_path is not None and thumb_path.exists():
                        thumb_zip_path = f"files/{folder.name}/.thumbnails/{f.filename}.png"
                        files_to_include.append((thumb_path, thumb_zip_path))

        folders_export.append(
            {
                "name": folder.name,
                "files": folder_files,
            }
        )

    # Build project JSON
    project_data = {
        "name": project.name,
        "description": project.description,
        "color": project.color,
        "status": project.status,
        "target_count": project.target_count,
        "target_parts_count": project.target_parts_count,
        "target_sets": project.target_sets,
        "notes": project.notes,
        "tags": project.tags,
        "due_date": project.due_date.isoformat() if project.due_date else None,
        "priority": project.priority,
        "budget": project.budget,
        "bom_items": bom_export,
        "linked_folders": folders_export,
    }

    # Return JSON if requested (for bulk export)
    if format == "json":
        return project_data

    # Built off the event loop into a temp file the response deletes once sent.
    fd, archive_name = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    archive = Path(archive_name)
    try:
        await asyncio.to_thread(_build_export_zip, files_to_include, json.dumps(project_data, indent=2), archive)
    except BaseException:
        archive.unlink(missing_ok=True)
        raise

    # Generate filename
    safe_name = "".join(c if c.isalnum() or c in "-_ " else "_" for c in project.name)
    filename = f"{safe_name}_{datetime.now().strftime('%Y-%m-%d')}.zip"

    return _TempFileResponse(
        str(archive),
        media_type="application/zip",
        headers={"Content-Disposition": build_content_disposition(filename)},
    )


def _build_export_zip(files: list[tuple[Path, str]], project_json: str, archive: Path) -> None:
    """Blocking: the project's files, then ``project.json`` appended to the same archive."""
    _build_zip(files, archive)
    with zipfile.ZipFile(archive, "a", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        zf.writestr("project.json", project_json)


async def _import_folder(
    db: AsyncSession, name: str, project_id: int, actor: User | ApiKeyActor | None
) -> LibraryFolder:
    """The top-level folder an imported project links, by name.

    An existing one is taken only when the caller could link it themselves,
    which takes library:update_all. Otherwise a new folder of that name is
    made, shared like every project folder (#3201).
    """
    candidates = (
        await db.execute(
            select(LibraryFolder)
            .where(
                LibraryFolder.name == name,
                LibraryFolder.parent_id.is_(None),
                LibraryFolder.is_external.is_(False),
            )
            .order_by(LibraryFolder.id)
        )
    ).scalars()
    for folder in candidates:
        if actor is None or actor.has_permission(Permission.LIBRARY_UPDATE_ALL.value):
            folder.project_id = project_id
            return folder
    folder = LibraryFolder(
        name=name,
        project_id=project_id,
        is_external=False,
        external_readonly=False,
        external_show_hidden=False,
        created_by_id=actor.id if actor else None,
        shared=True,
    )
    db.add(folder)
    await db.flush()
    return folder


async def _create_imported_project(
    db: AsyncSession, data: ProjectImport, actor: User | ApiKeyActor | None
) -> tuple[Project, list[tuple[str, LibraryFolder]]]:
    """The project, its BOM and a linked library folder per ``linked_folders`` entry (name, folder)."""
    project = Project(
        name=data.name,
        description=data.description,
        color=data.color,
        status=_imported_status(data.status),
        target_count=data.target_count,
        target_parts_count=data.target_parts_count,
        target_sets=data.target_sets,
        notes=data.notes,
        tags=data.tags,
        due_date=data.due_date,
        priority=_imported_priority(data.priority),
        budget=data.budget,
    )
    db.add(project)
    await db.flush()
    await sync_project_tags_from_string(db, project)

    for idx, bom_data in enumerate(data.bom_items):
        db.add(
            ProjectBOMItem(
                project_id=project.id,
                name=bom_data.name,
                quantity_needed=bom_data.quantity_needed,
                quantity_acquired=bom_data.quantity_acquired,
                unit_price=bom_data.unit_price,
                sourcing_url=bom_data.sourcing_url,
                stl_filename=bom_data.stl_filename,
                remarks=bom_data.remarks,
                sort_order=idx,
            )
        )

    folders = []
    for folder_data in data.linked_folders:
        folders.append((folder_data.name, await _import_folder(db, folder_data.name, project.id, actor)))
    await db.flush()
    return project, folders


@router.post("/import", response_model=ProjectResponse)
async def import_project(
    data: ProjectImport,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Import a project with optional BOM items and linked folders."""
    project, _folders = await _create_imported_project(db, data, actor)
    await db.refresh(project)
    return await _project_response(db, project)


# project.json is metadata only; anything bigger is not one this app wrote.
_MAX_PROJECT_JSON_BYTES = 10 * 1024 * 1024
_BOM_IMPORT_DEFAULTS = {
    "name": "Unnamed",
    "quantity_needed": 1,
    "quantity_acquired": 0,
    "unit_price": None,
    "sourcing_url": None,
    "stl_filename": None,
    "remarks": None,
}


def _parse_import_json(raw: bytes) -> ProjectImport:
    """A ``project.json`` as the import schema, with the defaults older exports relied on; 400 when malformed."""
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not an object")
        data = {**data, "name": data.get("name") or "Imported Project", "due_date": data.get("due_date") or None}
        data["status"] = _imported_status(data.get("status"))
        data["priority"] = _imported_priority(data.get("priority"))
        data["bom_items"] = [{**_BOM_IMPORT_DEFAULTS, **item} for item in data.get("bom_items") or []]
        # A folder entry without a name was always skipped.
        data["linked_folders"] = [f for f in data.get("linked_folders") or [] if f.get("name")]
        return ProjectImport.model_validate(data)
    except (ValueError, TypeError, AttributeError, ValidationError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON file") from exc


def _extract_import_files(
    zf: zipfile.ZipFile, entries: list[tuple[zipfile.ZipInfo, str]], cap: int, written: list[Path]
) -> list[tuple[str, Path, int, str]]:
    """Blocking: copy each (entry, filename) to a name of its own in the library (run in a thread).

    Streamed, with a running decompressed total refused (413) past ``cap``, so a zip bomb
    never sits in memory or fills the disk. Every path is put on ``written`` before a byte
    lands, so the caller can remove them all. Returns (filename, path, size, file_type)."""
    files_dir = get_library_files_dir()
    total = 0
    out = []
    for info, relative_path in entries:
        # Stored under a name of its own, as an upload is: another folder
        # of the same name must not share (and overwrite) its files.
        lower = relative_path.lower()
        suffix = ".gcode.3mf" if lower.endswith(".gcode.3mf") else Path(relative_path).suffix.lower()
        dest = files_dir / f"{uuid.uuid4().hex}{suffix}"
        written.append(dest)
        size = 0
        with zf.open(info) as src, open(dest, "wb") as dst:
            while chunk := src.read(1 << 20):
                size += len(chunk)
                total += len(chunk)
                if total > cap:
                    raise HTTPException(
                        status_code=413, detail=f"ZIP contents exceed the maximum of {cap // (1024 * 1024)} MB"
                    )
                dst.write(chunk)
        out.append((relative_path, dest, size, classify_file_type(relative_path, dest)))
    return out


def _unlink_all(paths: list[Path]) -> None:
    for path in paths:
        path.unlink(missing_ok=True)


def _folder_entries(zf: zipfile.ZipFile, folder_name: str) -> list[tuple[zipfile.ZipInfo, str]]:
    """The files a linked folder imports: ``files/{folder}/…``, thumbnails and directories left out."""
    library_dir = get_library_dir()
    prefix = f"files/{folder_name}/"
    entries = []
    for info in zf.infolist():
        name = info.filename
        if not name.startswith(prefix) or "/.thumbnails/" in name or info.is_dir():
            continue  # Skip thumbnails, we'll regenerate them
        relative_path = name[len(prefix) :]
        if not relative_path:
            continue
        # Containment check on the per-entry relative path. ZIP names
        # can carry ``..`` segments by spec; without resolve + parent
        # containment, ``files/<folder>/../../../etc/x`` escapes
        # ``library_dir`` entirely. ``relative_path`` is split into
        # parts because ``safe_join_under`` rejects parts that start
        # with ``/``, and a single combined string would hide an
        # embedded ``..`` segment behind a forward slash.
        safe_join_under(library_dir, folder_name, *Path(relative_path).parts)
        entries.append((info, relative_path))
    return entries


@_capped_post("/import/file", Permission.PROJECTS_CREATE, response_model=ProjectResponse)
async def import_project_file(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PROJECTS_CREATE),
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Import a project from a ZIP or JSON file."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")

    filename_lower = file.filename.lower()
    if filename_lower.endswith(".json"):
        raw = await file.read(_MAX_PROJECT_JSON_BYTES + 1)
        if len(raw) > _MAX_PROJECT_JSON_BYTES:
            raise HTTPException(status_code=413, detail="project.json is too large")
        project, _folders = await _create_imported_project(db, _parse_import_json(raw), actor)
        await db.refresh(project)
        return await _project_response(db, project)
    if not filename_lower.endswith(".zip"):
        raise HTTPException(status_code=400, detail="File must be .zip or .json")

    # The upload stays in its spooled temp file; entries are read one at a time.
    try:
        zf = await asyncio.to_thread(zipfile.ZipFile, file.file)
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="Invalid ZIP file")
    written: list[Path] = []
    try:
        with zf:
            try:
                info = zf.getinfo("project.json")
            except KeyError:
                raise HTTPException(status_code=400, detail="ZIP must contain project.json")
            if info.file_size > _MAX_PROJECT_JSON_BYTES:
                raise HTTPException(status_code=413, detail="project.json is too large")
            data = _parse_import_json(await asyncio.to_thread(zf.read, info))

            # Containment check on the folder name — refuses absolute paths and
            # ``..`` traversal in ``project.json[linked_folders[*].name]``.
            library_dir = get_library_dir()
            for folder_data in data.linked_folders:
                safe_join_under(library_dir, folder_data.name)

            project, folders = await _create_imported_project(db, data, actor)
            cap = settings.library_max_zip_extract_bytes
            for folder_name, folder in folders:
                extracted = await asyncio.to_thread(
                    _extract_import_files, zf, _folder_entries(zf, folder_name), cap, written
                )
                for relative_path, disk_path, size, file_type in extracted:
                    cap -= size
                    db.add(
                        LibraryFile(
                            folder_id=folder.id,
                            filename=relative_path,
                            file_path=to_relative_path(disk_path),
                            file_type=file_type,
                            file_size=size,
                            is_external=False,
                            created_by_id=actor.id if actor else None,
                        )
                    )
        # Committed here so a failure removes the files no row will point at.
        await db.commit()
    except zipfile.BadZipFile as exc:
        await asyncio.to_thread(_unlink_all, written)
        raise HTTPException(status_code=400, detail="Invalid ZIP file") from exc
    except BaseException:
        await asyncio.to_thread(_unlink_all, written)
        raise

    await db.refresh(project)
    return await _project_response(db, project)
