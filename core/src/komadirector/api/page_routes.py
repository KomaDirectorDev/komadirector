"""Page import and split routes."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter

from ..jobs import JobNotFoundError
from ..project import pages as page_ops
from ..project.model import PageSplit
from .models import (
    PageImportRequest,
    PageResult,
    PageSplitsFromRunRequest,
    PageSplitsRequest,
    PageSplitsResult,
)
from .route_support import (
    Auth,
    project_changed,
    project_view,
)
from .state import (
    CoreState,
)


def create_router(state: CoreState) -> APIRouter:
    """The page import and split routes, each checked against the expected opening where it commits."""
    router = APIRouter()

    @router.post("/pages/import", dependencies=[Auth], tags=["pages"])
    @state.operation("pages.import_page")
    def import_page(body: PageImportRequest) -> PageResult:
        with state.project() as op:
            page = page_ops.import_page(op, Path(body.path))
            view = project_view(op)
        project_changed(state, "pages.import", opening=op.opening)
        return PageResult(page=page, project=view)

    @router.post("/pages/{page_id}/splits/from-run", dependencies=[Auth], tags=["pages"])
    @state.operation("pages.page_splits_from_run")
    def page_splits_from_run(page_id: str, body: PageSplitsFromRunRequest) -> PageSplitsResult:
        """Write the splits a segmentation run found to its page.

        Answers 409 `SplitsJobError` without writing anything while an unfinished job makes something
        for a cut or gap that would go away with a replaced cut.
        """
        with state.project() as op:
            record = state.runs().get(body.run_id)
            if record is None:
                raise JobNotFoundError(f"no run {body.run_id!r}")
            page, cuts = page_ops.apply_segment_run(
                op, page_id, record, apply=body.apply, filling=state.splits_being_blocked()
            )
            view = project_view(op)
        project_changed(state, "pages.splits", opening=op.opening)
        return PageSplitsResult(page=page, cuts=cuts, project=view)

    @router.put("/pages/{page_id}/splits", dependencies=[Auth], tags=["pages"])
    @state.operation("pages.set_page_splits")
    def set_page_splits(page_id: str, body: PageSplitsRequest) -> PageSplitsResult:
        """Apply edited split polygons to a page, optionally checking `was` against its saved splits.

        When `was` is provided and the page's saved splits differ from `was`, returns the existing
        cuts without writing if the page already holds the requested applied splits, or answers
        409 `SplitsConflictError` without writing anything. `cutsWas` does the same for the
        preprocessing steps and the order of the cuts, and `workWas` for the other work on removed
        cuts (409 `SplitsCutsConflictError`). While an
        unfinished job makes something for a cut or gap that would go away with a removed cut, the
        answer is 409 `SplitsJobError`.
        """
        with state.project() as op:
            before_rev = op.revision
            was = (
                [PageSplit(polygon=s.polygon, cut_id=s.cut_id) for s in body.was]
                if body.was is not None
                else None
            )
            cuts_was = (
                [
                    page_ops.CutSeen(c.id, [(s.plugin_id, s.settings, s.enabled) for s in c.preprocess])
                    for c in body.cuts_was
                ]
                if body.cuts_was is not None
                else None
            )
            page, cuts = page_ops.apply_splits(
                op,
                page_id,
                body.polygons,
                cut_ids=body.cut_ids,
                plugin=body.plugin,
                run_id=body.run_id,
                insert_index=body.insert_index,
                was=was,
                cuts_was=cuts_was,
                work_was=body.work_was,
                filling=state.splits_being_blocked(),
            )
            changed = op.revision != before_rev
            view = project_view(op)
        if changed:
            project_changed(state, "pages.splits", opening=op.opening)
        return PageSplitsResult(page=page, cuts=cuts, project=view)

    return router
