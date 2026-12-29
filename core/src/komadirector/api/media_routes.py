"""Image and video file routes."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, BinaryIO

import anyio
from fastapi import APIRouter, Query, Request, status
from fastapi.responses import FileResponse, Response
from starlette.types import Receive, Scope, Send

from ..images import ImageService, PinnedImage, ServedImage
from .route_support import QueryAuth
from .state import (
    CoreState,
)

log = logging.getLogger(__name__)

Width = Annotated[
    int, Query(ge=0, description="Width the image will be drawn at, in device pixels; 0 = original")
]


class PinnedFileResponse(FileResponse):
    """Sends a file opened under the request's read check, and closes it afterwards.

    `FileResponse` opens its path only when the answer is sent, after the check; a reopen of the same
    folder or a replaced file could change the bytes by then. This one sends
    the bytes of the handle it was given and otherwise keeps `FileResponse`'s behaviour: ETag and
    Last-Modified, `If-Range` (a range only for the validator it names, else the whole file), single
    and multiple byte ranges, 416 for an unsatisfiable range.
    """

    def __init__(
        self, handle: BinaryIO, path: str | os.PathLike[str], media_type: str, headers: dict[str, str]
    ) -> None:
        self.handle = handle
        super().__init__(path, media_type=media_type, headers=headers, stat_result=os.fstat(handle.fileno()))

    @asynccontextmanager
    async def _open_file(self) -> AsyncIterator[anyio.AsyncFile[bytes]]:
        """The pinned handle instead of the path; closed by `__call__` however the answer ends."""
        file = anyio.wrap_file(self.handle)
        await file.seek(0)
        yield file

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the pinned bytes; never by path (`pathsend`), and close the file at the end."""
        extensions = {k: v for k, v in scope.get("extensions", {}).items() if k != "http.response.pathsend"}
        try:
            await super().__call__({**scope, "extensions": extensions}, receive, send)
        finally:
            self.handle.close()


def _answer(served: ServedImage, request: Request) -> Response:
    headers = {"ETag": served.etag, "Cache-Control": "private, no-cache"}
    if request.headers.get("if-none-match") == served.etag:
        served.close()
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    if served.content is not None:
        log.debug("media: a resize sent from memory (not cached)")
        return Response(served.content, media_type=served.media_type, headers=headers)
    if served.handle is None:  # not reached by the routes, which always pin
        return FileResponse(served.path, media_type=served.media_type, headers=headers)
    log.debug("media: a pinned file sent")
    return PinnedFileResponse(served.handle, served.path, served.media_type, headers)


def create_router(state: CoreState) -> APIRouter:
    """The media routes: a cut, a project image and a motion clip, each pinned under the read check."""
    router = APIRouter()

    def image(pick: Callable[[ImageService], PinnedImage], width: int, request: Request) -> Response:
        """Pin the file under the request's opening check, then fingerprint, resize and send it."""
        with state.image_service() as svc:
            pinned = pick(svc)
        return _answer(svc.serve(pinned, width), request)

    @router.get(
        "/img/cut/{cut_id}",
        dependencies=[QueryAuth],
        tags=["images"],
        response_class=FileResponse,
        responses={304: {"description": "Not modified"}},
    )
    def cut_image(cut_id: str, request: Request, w: Width = 0, derived: bool = False) -> Response:
        return image(lambda svc: svc.pin_cut(cut_id, derived=derived), w, request)

    @router.get(
        "/img/file/{rel:path}",
        dependencies=[QueryAuth],
        tags=["images"],
        response_class=FileResponse,
        responses={304: {"description": "Not modified"}},
    )
    def file_image(rel: str, request: Request, w: Width = 0) -> Response:
        return image(lambda svc: svc.pin(rel), w, request)

    @router.get(
        "/clip/file/{rel:path}",
        dependencies=[QueryAuth],
        tags=["images"],
        response_class=FileResponse,
        responses={304: {"description": "Not modified"}},
    )
    def clip_file(rel: str, request: Request) -> Response:
        """A motion clip under runs/ or gaps/ (GIF, WebP, MP4, WebM), sent as it is."""
        with state.image_service() as svc:
            served = svc.pin_clip(rel)
        return _answer(served, request)

    return router
