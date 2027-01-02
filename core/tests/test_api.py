from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from child_state import stop_child
from fastapi import WebSocket, status
from fastapi.testclient import TestClient
from PIL import Image
from starlette.websockets import WebSocketDisconnect
from websockets.sync.client import connect
from websockets.typing import Origin

from komadirector.api import API_VERSION, ApiConfig, CoreState, create_app, openapi_spec
from komadirector.project import store
from komadirector.project.model import ProjectSettings

TOKEN = "test-token"
ORIGIN = "app://komadirector"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CORE = Path(__file__).resolve().parents[1]


def bare(event: dict[str, Any]) -> dict[str, Any]:
    """An event without the opening tags (docs/design/project-opening.md), which tests here do not pin."""
    return {k: v for k, v in event.items() if k not in ("opening", "previousOpening")}


def make_client(**overrides: Any) -> TestClient:
    config = ApiConfig(
        token=TOKEN, allowed_origins=[ORIGIN], allowed_hosts=["127.0.0.1", "localhost", "testserver"]
    )
    for k, v in overrides.items():
        setattr(config, k, v)
    return TestClient(create_app(config))


@pytest.fixture
def client() -> Iterator[TestClient]:
    with make_client() as c:
        yield c


def png(path: Path, size: tuple[int, int] = (1200, 1800)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (90, 90, 90)).save(path, "PNG")
    return path


@pytest.fixture
def opened(client: TestClient, tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    r = client.post("/project/create", json={"folder": str(folder)}, headers=AUTH)
    assert r.status_code == 200, r.text
    files = [str(png(tmp_path / "in" / f"p{i}.png")) for i in (1, 2, 3)]
    r = client.post("/cuts/import", json={"files": files}, headers=AUTH)
    assert r.status_code == 200, r.text
    return folder


# ------------------------------------------------------------------ security


def test_health_requires_the_header_token(client: TestClient) -> None:
    assert client.get("/health").status_code == 401
    assert client.get("/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get(f"/health?token={TOKEN}").status_code == 401  # query token only for images
    r = client.get("/health", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "version": "0.1.0",
        "apiVersion": API_VERSION,
        "projectOpen": False,
        "opening": "none",
    }


def test_foreign_host_header_is_rejected(client: TestClient) -> None:
    r = client.get("/health", headers={**AUTH, "Host": "evil.example"})
    assert r.status_code == 400


def test_cors_allows_only_the_shell_origin(client: TestClient) -> None:
    preflight = {"Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"}
    ok = client.options("/health", headers={"Origin": ORIGIN, **preflight})
    assert ok.headers.get("access-control-allow-origin") == ORIGIN
    bad = client.options("/health", headers={"Origin": "https://evil.example", **preflight})
    assert "access-control-allow-origin" not in bad.headers


def test_cors_allows_the_ui_request_headers(client: TestClient) -> None:
    """The UI's scoped writes send these headers; a preflight that refuses one blocks the write."""
    headers = "authorization,content-type,x-project-session,x-project-revision,x-assistant-mode-revision"
    preflight = {
        "Origin": ORIGIN,
        "Access-Control-Request-Method": "PUT",
        "Access-Control-Request-Headers": headers,
    }
    r = client.options("/settings/values/assistant.mode", headers=preflight)
    assert r.status_code == 200, r.text
    allowed = r.headers.get("access-control-allow-headers", "").lower()
    assert all(h in allowed for h in headers.split(","))


def test_errors_have_one_shape(client: TestClient) -> None:
    r = client.get("/project", headers=AUTH)
    assert r.status_code == 409
    assert r.json() == {"error": {"type": "NoProjectOpenError", "message": "no project is open"}}


def test_framework_errors_have_the_same_shape(client: TestClient) -> None:
    """Auth, routing and validation errors answer `{"error"}` too, never FastAPI's `{"detail"}`."""
    unauthorized = client.get("/health").json()
    assert unauthorized == {"error": {"type": "UnauthorizedError", "message": "missing or wrong token"}}
    not_found = client.get("/no-such-route", headers=AUTH)
    assert not_found.status_code == 404
    assert not_found.json() == {"error": {"type": "NotFoundError", "message": "Not Found"}}
    wrong_method = client.delete("/health", headers=AUTH)
    assert wrong_method.status_code == 405
    assert wrong_method.json()["error"]["type"] == "MethodNotAllowedError"
    assert "GET" in wrong_method.headers["allow"]  # the exception's headers are kept
    invalid = client.get("/img/cut/c001?w=-5", headers=AUTH)
    assert invalid.status_code == 422
    error = invalid.json()["error"]
    assert error["type"] == "RequestValidationError"
    assert error["message"].startswith("query.w: ")
    assert set(invalid.json()) == {"error"}


def test_validation_errors_never_echo_the_input(client: TestClient) -> None:
    r = client.post("/assistant/ui", json={"command": "s3cret-value"}, headers=AUTH)
    assert r.status_code == 422
    assert r.json()["error"]["message"].startswith("body.command: ")
    assert "s3cret-value" not in r.text


def test_unhandled_errors_answer_500_with_cors_headers() -> None:
    hosts = ["127.0.0.1", "localhost", "testserver"]
    app = create_app(ApiConfig(token=TOKEN, allowed_origins=[ORIGIN], allowed_hosts=hosts))

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("C:/secret/path")

    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/boom", headers={**AUTH, "Origin": ORIGIN})
    assert r.status_code == 500
    message = "unexpected RuntimeError in the core; see the core log"
    assert r.json() == {"error": {"type": "InternalServerError", "message": message}}
    assert r.headers.get("access-control-allow-origin") == ORIGIN  # the renderer can read it


def test_openapi_declares_one_error_body() -> None:
    spec = openapi_spec(create_app(ApiConfig(token="-")))
    schemas = spec["components"]["schemas"]
    assert "HTTPValidationError" not in schemas
    for path in spec["paths"].values():
        for operation in path.values():
            for code, response in operation["responses"].items():
                if code.startswith(("4", "5")):
                    assert response["content"]["application/json"]["schema"] == {
                        "$ref": "#/components/schemas/ErrorResponse"
                    }


# ------------------------------------------------------------------ project and cuts


def test_build_timeline(client: TestClient, tmp_path: Path) -> None:
    folder = tmp_path / "timeline-project"
    body = {"folder": str(folder)}
    store.create(folder, ProjectSettings(fps=24))
    assert client.post("/timeline/build", json=body, headers=AUTH).status_code == 409
    assert client.post("/project/open", json=body, headers=AUTH).status_code == 200
    assert client.post("/timeline/build", json=body).status_code == 401
    assert client.post("/timeline/build", json=body, headers=AUTH).json()["project"]["timeline"] == []

    # Rotated EXIF dimensions still follow the aspect of the displayed cut.
    portrait = tmp_path / "portrait.jpg"
    orientation = Image.Exif()
    orientation[274] = 6
    Image.new("RGB", (40, 20)).save(portrait, exif=orientation)
    cuts = [png(tmp_path / "wide.png", (40, 20)), portrait, png(tmp_path / "square.png", (20, 20))]
    imported = client.post("/cuts/import", json={"files": list(map(str, cuts))}, headers=AUTH)
    assert imported.status_code == 200, imported.text
    wide, tall, square = [cut["id"] for cut in imported.json()["cuts"]]

    picks = [f"gaps/{name}.png" for name in ("second", "key", "first", "refined", "inactive")]
    for path in picks:
        png(folder / path, (20, 20))

    def choose(after: str, before: str, paths: list[str]) -> None:
        result = client.put(f"/gaps/{after}/{before}/chosen", json={"chosen": paths}, headers=AUTH)
        assert result.status_code == 200, result.text

    choose(wide, tall, picks[:3])
    accepted = client.post(f"/gaps/{wide}/{tall}/keys", json={"path": picks[1]}, headers=AUTH)
    assert accepted.status_code == 200, accepted.text
    key = accepted.json()["project"]["keys"][0]["id"]
    choose(wide, key, [picks[3]])
    choose(wide, square, [picks[4]])  # this pair is inactive in the project's cut order

    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "hello"
        response = client.post("/timeline/build", json=body, headers=AUTH)
        assert response.status_code == 200, response.text
        assert bare(ws.receive_json()) == {"type": "project.changed", "op": "timeline.build"}
    timeline = response.json()["project"]["timeline"]
    assert [
        (item["ref"], item["timeFrames"], item["durationFrames"], item["motion"], item["transition"])
        for item in timeline
    ] == [
        (wide, 0, 94, "pan_rtl", "cut"),
        (picks[0], 94, 12, "static", "cut"),
        (picks[3], 106, 12, "static", "cut"),
        (picks[1], 118, 12, "static", "cut"),
        (picks[2], 130, 12, "static", "cut"),
        (tall, 142, 92, "tilt_down", "cut"),
        (square, 234, 86, "zoom_in", "cut"),
    ]
    assert client.post("/project/close", headers=AUTH).status_code == 204
    assert client.post("/project/open", json=body, headers=AUTH).json()["project"]["timeline"] == timeline
    assert client.post("/timeline/build", json=body, headers=AUTH).json()["project"]["timeline"] == timeline

    (folder / picks[2]).unlink()
    snapshot = (folder / "project.json").read_bytes()
    failed = client.post("/timeline/build", json=body, headers=AUTH)
    assert failed.status_code == 400
    assert picks[2] in failed.json()["error"]["message"]
    assert (folder / "project.json").read_bytes() == snapshot
    assert client.get("/project", headers=AUTH).json()["project"]["timeline"] == timeline


def test_project_lifecycle(client: TestClient, tmp_path: Path) -> None:
    folder = tmp_path / "p"
    created = client.post("/project/create", json={"folder": str(folder)}, headers=AUTH).json()
    assert created["project"]["version"] == 11
    # A new project starts with one blank cut.
    assert [(c["id"], c["src"]) for c in created["project"]["cuts"]] == [("c000", "cuts/blank.png")]
    assert (folder / "cuts" / "blank.png").is_file()
    assert client.get("/health", headers=AUTH).json()["projectOpen"] is True
    assert client.post("/project/close", headers=AUTH).status_code == 204
    assert client.get("/project", headers=AUTH).status_code == 409
    reopened = client.post("/project/open", json={"folder": str(folder)}, headers=AUTH)
    assert reopened.status_code == 200
    missing = client.post("/project/open", json={"folder": str(tmp_path / "nope")}, headers=AUTH)
    assert missing.status_code == 404
    assert missing.json()["error"]["type"] == "ProjectNotFoundError"


def test_pair_notes_validate_adjacency_and_survive_reopen(client: TestClient, opened: Path) -> None:
    parent = "/gaps/c001/c002"
    path = "gaps/key.png"
    png(opened / path, (64, 96))
    folder = client.get("/project", headers=AUTH).json()["folder"]

    def note(pair: str, value: str | None, project_folder: str = folder) -> int:
        return client.put(
            f"{pair}/pair-note", json={"projectFolder": project_folder, "note": value}, headers=AUTH
        ).status_code

    assert note("/gaps/c001/c003", "ok") == 400
    assert note(parent, "unknown") == 422
    assert note(parent, "ok", "other-project") == 400
    assert note(parent, "ok") == 200
    assert client.put(f"{parent}/chosen", json={"chosen": [path]}, headers=AUTH).status_code == 200
    result = client.post(f"{parent}/keys", json={"path": path, "timeFrames": 8}, headers=AUTH)
    assert result.status_code == 200, result.text
    key = result.json()["project"]["keys"][0]["id"]
    left, right = f"/gaps/c001/{key}", f"/gaps/{key}/c002"
    assert note(parent, "drifts") == 400
    assert note(left, "boils") == 200
    assert note(right, "drifts") == 200

    assert client.post("/project/close", headers=AUTH).status_code == 204
    reopened = client.post("/project/open", json={"folder": folder}, headers=AUTH).json()
    root = reopened["project"]["gaps"][0]
    assert root["pairNote"] == "ok"
    assert [child["pairNote"] for child in root["children"]] == ["boils", "drifts"]
    assert note(left, None) == 200
    cleared = client.get("/project", headers=AUTH).json()["project"]["gaps"][0]["children"][0]
    assert cleared["pairNote"] is None
    reordered = client.put("/cuts/order", json={"order": ["c001", "c003", "c002"]}, headers=AUTH)
    assert reordered.status_code == 200
    assert note(right, "ok") == 400


def test_cut_operations(client: TestClient, opened: Path, tmp_path: Path) -> None:
    def order() -> list[str]:
        return [c["id"] for c in client.get("/project", headers=AUTH).json()["project"]["cuts"]]

    assert order() == ["c001", "c002", "c003"]
    assert (
        client.put("/cuts/order", json={"order": ["c003", "c001", "c002"]}, headers=AUTH).status_code == 200
    )
    assert order() == ["c003", "c001", "c002"]
    client.post("/cuts/move", json={"ids": ["c003"], "index": 3}, headers=AUTH)
    assert order() == ["c001", "c002", "c003"]
    dup = client.post("/cuts/duplicate", json={"ids": ["c001"]}, headers=AUTH).json()
    assert [c["id"] for c in dup["cuts"]] == ["c004"]
    client.post("/cuts/delete", json={"ids": ["c002"]}, headers=AUTH)
    assert order() == ["c001", "c004", "c003"]

    with zipfile.ZipFile(tmp_path / "more.zip", "w") as zf:
        zf.write(png(tmp_path / "z" / "a.png", (300, 300)), "a.png")
    r = client.post("/cuts/import", json={"zip": str(tmp_path / "more.zip"), "index": 0}, headers=AUTH)
    assert [c["name"] for c in r.json()["cuts"]] == ["a.png"]
    assert order()[0] == r.json()["cuts"][0]["id"]


def test_bad_requests(client: TestClient, opened: Path) -> None:
    both = client.post("/cuts/import", json={"files": [], "folder": "x"}, headers=AUTH)
    assert both.status_code == 400
    assert both.json()["error"]["type"] == "CutError"
    unknown = client.post("/cuts/delete", json={"ids": ["c999"]}, headers=AUTH)
    assert unknown.status_code == 400
    extra = client.post("/cuts/delete", json={"ids": ["c001"], "surprise": 1}, headers=AUTH)
    assert extra.status_code == 422


def test_project_view_is_camel_case_with_active_gaps(client: TestClient, opened: Path) -> None:
    view = client.get("/project", headers=AUTH).json()
    assert set(view) == {
        "folder",
        "undo",
        "redo",
        "project",
        "untitled",
        "hasContent",
        "activeGaps",
        "timelineOutOfDate",
        "cutSoftLimit",
        "opening",
        "session",
        "jobScope",
        "revision",
        "promptWrites",
        "cutWork",
    }
    assert view["untitled"] is False
    assert view["activeGaps"] == []
    assert view["cutSoftLimit"] == 500


def test_import_above_the_soft_limit_is_never_refused(
    client: TestClient, opened: Path, tmp_path: Path
) -> None:
    """500 cuts per project is a soft limit; an import that takes the project above it works."""
    from komadirector.project.cuts import CUT_SOFT_LIMIT, over_soft_limit

    assert (CUT_SOFT_LIMIT, over_soft_limit(500), over_soft_limit(501)) == (500, False, True)
    folder = tmp_path / "many"
    folder.mkdir()
    for i in range(CUT_SOFT_LIMIT - 3):  # with the 3 cuts of `opened`: exactly 500
        Image.new("RGB", (8, 8), (i % 256, 0, 0)).save(folder / f"m{i:03}.png")
    at_limit = client.post("/cuts/import", json={"folder": str(folder)}, headers=AUTH)
    assert at_limit.status_code == 200, at_limit.text
    count = len(at_limit.json()["project"]["project"]["cuts"])
    assert count == CUT_SOFT_LIMIT and not over_soft_limit(count)

    above = client.post("/cuts/import", json={"files": [str(folder / "m000.png")]}, headers=AUTH)
    assert above.status_code == 200, above.text
    view = above.json()["project"]
    assert len(view["project"]["cuts"]) == 501 > view["cutSoftLimit"]
    assert over_soft_limit(len(view["project"]["cuts"]))


def test_import_reports_skipped_files_and_undo_restores_the_blank_cut(
    client: TestClient, tmp_path: Path
) -> None:
    """a partial import lists what it left out; Undo takes it back while the project is unchanged."""
    client.post("/project/create", json={"folder": str(tmp_path / "p")}, headers=AUTH)
    folder = tmp_path / "ep01"
    png(folder / "c001.png", (8, 8))
    png(folder / "c002.png", (8, 8))
    (folder / "notes.txt").write_text("x")
    (folder / "c013.psd").write_bytes(b"8BPS")
    r = client.post("/cuts/import", json={"folder": str(folder)}, headers=AUTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [c["id"] for c in body["cuts"]] == ["c001", "c002"]
    assert body["replacedBlank"] is True
    assert body["skipped"] == [
        {"name": "c013.psd", "reason": "unsupported image format"},
        {"name": "notes.txt", "reason": "not an image"},
    ]
    revision = body["project"]["revision"]

    undo = {"ids": ["c001", "c002"], "restoreBlank": True}
    stale = client.post(
        "/cuts/import/undo", json=undo, headers={**AUTH, "X-Project-Revision": str(revision - 1)}
    )
    assert stale.status_code == 409, stale.text
    r = client.post("/cuts/import/undo", json=undo, headers={**AUTH, "X-Project-Revision": str(revision)})
    assert r.status_code == 200, r.text
    assert [c["id"] for c in r.json()["project"]["cuts"]] == ["c000"]
    assert r.json()["hasContent"] is False  # the blank cut is untouched again

    nothing = client.post("/cuts/import", json={"files": [str(folder / "notes.txt")]}, headers=AUTH)
    assert nothing.status_code == 400
    assert "notes.txt (not an image)" in nothing.json()["error"]["message"]


# ------------------------------------------------------------------ images


def test_images_with_query_token_and_etag(client: TestClient, opened: Path) -> None:
    assert client.get("/img/cut/c001?w=256").status_code == 401
    r = client.get(f"/img/cut/c001?w=256&token={TOKEN}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    etag = r.headers["etag"]
    again = client.get(f"/img/cut/c001?w=256&token={TOKEN}", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.content == b""
    original = client.get("/img/cut/c001", headers=AUTH)
    assert original.headers["content-type"] == "image/png"
    assert original.content == (opened / "cuts" / "c001.png").read_bytes()


def test_image_errors(client: TestClient, opened: Path) -> None:
    assert client.get("/img/cut/c999", headers=AUTH).status_code == 404
    assert client.get("/img/file/project.json", headers=AUTH).status_code == 400
    assert client.get("/img/cut/c001?w=-5", headers=AUTH).status_code == 422
    png(opened / "gaps" / "g1" / "r0_0.png", (800, 800))
    assert client.get("/img/file/gaps/g1/r0_0.png?w=128", headers=AUTH).status_code == 200


# ------------------------------------------------------------------ events


def test_events_subscriptions_are_released(client: TestClient, tmp_path: Path) -> None:
    # Clients that leave at once, mid-stream, or while events are still queued must all release
    # their subscription, and closing must never fail (a cancelled handler once escaped).
    bus = client.app.state.core.events  # type: ignore[attr-defined]
    for i in range(20):
        with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
            if i % 2:
                assert ws.receive_json()["type"] == "hello"
                client.post("/project/create", json={"folder": str(tmp_path / f"p{i}")}, headers=AUTH)
    deadline = time.monotonic() + 5
    while bus._subscriptions and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not bus._subscriptions


def test_events_websocket(client: TestClient, tmp_path: Path) -> None:
    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert bare(ws.receive_json()) == {"type": "hello", "apiVersion": API_VERSION}
        client.post("/project/create", json={"folder": str(tmp_path / "p")}, headers=AUTH)
        assert bare(ws.receive_json()) == {"type": "project.changed", "op": "project.create"}
        assert bare(ws.receive_json()) == {"type": "settings.changed"}  # recent projects
        # The new opening's empty, stopped assistant view, after the project event.
        assistant = ws.receive_json()
        assert assistant["type"] == "assistant.changed" and assistant["assistant"]["state"] == "stopped"
        client.post("/cuts/import", json={"files": [str(png(tmp_path / "a.png"))]}, headers=AUTH)
        assert bare(ws.receive_json()) == {"type": "project.changed", "op": "cuts.import"}


def test_import_batches_do_not_block_reads_and_refuse_concurrent_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    import uvicorn

    from komadirector.project import cuts as cut_ops

    state = CoreState()
    app = create_app(
        ApiConfig(token=TOKEN, allowed_origins=[ORIGIN], allowed_hosts=["127.0.0.1"]),
        state=state,
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base}/health", headers=AUTH, timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)

        r = httpx.post(
            f"{base}/project/create",
            json={"folder": str(tmp_path / "p")},
            headers=AUTH,
            timeout=5,
        )
        assert r.status_code == 200, r.text
        files = [str(png(tmp_path / "in" / f"p{i}.png", (64, 64))) for i in range(1, 5)]

        monkeypatch.setattr(cut_ops, "IMPORT_BATCH_FILES", 2)
        orig_stage = cut_ops._stage_one
        paused = threading.Event()
        release = threading.Event()
        seen = 0

        def slow_stage(*args: Any, **kwargs: Any) -> Any:
            nonlocal seen
            seen += 1
            if seen == 3:
                paused.set()
                assert release.wait(timeout=10), "timed out waiting to resume import"
            return orig_stage(*args, **kwargs)

        monkeypatch.setattr(cut_ops, "_stage_one", slow_stage)
        # import_batched uses IMPORT_BATCH_FILES as a default arg; pass it via wrapper.
        orig_batched = cut_ops.import_batched

        def small_batched(*args: Any, **kwargs: Any) -> Any:
            kwargs.setdefault("batch_files", 2)
            return orig_batched(*args, **kwargs)

        monkeypatch.setattr(cut_ops, "import_batched", small_batched)

        ws_url = f"ws://127.0.0.1:{port}/events?token={TOKEN}"
        events: list[dict[str, Any]] = []
        with connect(ws_url, origin=Origin(ORIGIN)) as ws:
            assert json.loads(ws.recv(timeout=5))["type"] == "hello"

            first_res: list[httpx.Response] = []

            def run_first() -> None:
                res = httpx.post(f"{base}/cuts/import", json={"files": files}, headers=AUTH, timeout=15)
                first_res.append(res)

            t = threading.Thread(target=run_first)
            t.start()
            try:
                assert paused.wait(timeout=10), "import never paused after first batch"
                # Reads must not block while batch 2 is copying outside the lock, and batch 1 is visible.
                mid = httpx.get(f"{base}/project", headers=AUTH, timeout=2)
                assert mid.status_code == 200
                assert len(mid.json()["project"]["cuts"]) == 2

                # A second concurrent import is refused immediately with 409 (never queued).
                second = httpx.post(f"{base}/cuts/import", json={"files": files}, headers=AUTH, timeout=2)
                assert second.status_code == 409
                assert second.json()["error"]["type"] == "ImportConflictError"
            finally:
                release.set()
                t.join(timeout=10)

            assert len(first_res) == 1 and first_res[0].status_code == 200, first_res
            assert len(first_res[0].json()["cuts"]) == 4

            # Drain events emitted during the two batches.
            for _ in range(4):
                events.append(json.loads(ws.recv(timeout=5)))
        progress_events = [e for e in events if e["type"] == "import.progress"]
        assert [(e["done"], e["total"], e["imported"]) for e in progress_events] == [(2, 4, 2), (4, 4, 4)]
    finally:
        server.should_exit = True
        srv_thread.join(timeout=10)


def test_import_stops_cleanly_if_project_switches_mid_import(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from komadirector.project import cuts as cut_ops

    p1 = tmp_path / "p1"
    p2 = tmp_path / "p2"
    assert client.post("/project/create", json={"folder": str(p1)}, headers=AUTH).status_code == 200
    files = [str(png(tmp_path / "in" / f"p{i}.png", (64, 64))) for i in range(1, 5)]

    orig_stage = cut_ops._stage_one
    seen = 0
    switched = False

    def switch_on_third(*args: Any, **kwargs: Any) -> Any:
        nonlocal seen, switched
        seen += 1
        if seen == 3 and not switched:
            switched = True
            r = client.post("/project/create", json={"folder": str(p2)}, headers=AUTH)
            assert r.status_code == 200
        return orig_stage(*args, **kwargs)

    orig_batched = cut_ops.import_batched

    def small_batched(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("batch_files", 2)
        return orig_batched(*args, **kwargs)

    monkeypatch.setattr(cut_ops, "_stage_one", switch_on_third)
    monkeypatch.setattr(cut_ops, "import_batched", small_batched)

    r = client.post("/cuts/import", json={"files": files}, headers=AUTH)
    assert r.status_code == 409
    assert r.json()["error"]["type"] == "ProjectChangedError"
    # New project was never modified by the aborted import, and no temp files remain in p1.
    cur = client.get("/project", headers=AUTH).json()
    assert Path(cur["folder"]).resolve() == p2.resolve()
    assert [c["id"] for c in cur["project"]["cuts"]] == ["c000"]
    assert not list((p1 / "cuts").glob(".importing-*"))


def test_events_overflow_closes_only_the_stalled_websocket(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = client.app.state.core.events  # type: ignore[attr-defined]
    url = f"/events?token={TOKEN}"
    headers = {"Origin": ORIGIN}
    hello = {"type": "hello", "apiVersion": API_VERSION}
    entered_send = threading.Event()
    send_json = WebSocket.send_json

    async def stall_send(ws: WebSocket, data: dict[str, Any], mode: str = "text") -> None:
        if ws.headers.get("X-Test-Stall") and data["type"] != "hello":
            entered_send.set()
            # Simulate a blocked transport. A timeout bounds the test if overflow never closes it.
            with anyio.fail_after(10):
                await anyio.sleep_forever()
        await send_json(ws, data, mode)

    monkeypatch.setattr(WebSocket, "send_json", stall_send)
    with client.websocket_connect(url, headers={**headers, "X-Test-Stall": "1"}) as stalled:
        assert bare(stalled.receive_json()) == hello
        bus.publish({"type": "settings.changed"})
        assert entered_send.wait(5)
        for _ in range(1000):
            bus.publish({"type": "settings.changed"})

        with client.websocket_connect(url, headers=headers) as healthy:
            assert bare(healthy.receive_json()) == hello
            assert len(bus._subscriptions) == 2  # a full queue can still recover until an event is missed
            event = {"type": "project.changed", "op": "project.create"}
            bus.publish(event)
            assert healthy.receive_json() == event
            with pytest.raises(WebSocketDisconnect) as closed:
                stalled.receive_json()
            assert closed.value.code == status.WS_1013_TRY_AGAIN_LATER
            assert len(bus._subscriptions) == 1

            with client.websocket_connect(url, headers=headers) as reconnected:
                assert bare(reconnected.receive_json()) == hello
                bus.publish(event)
                assert reconnected.receive_json() == healthy.receive_json() == event


def test_events_websocket_releases_a_closed_connection() -> None:
    # The handler must notice the client leaving; otherwise it waits on its queue forever (a leak,
    # and a server that never finishes a graceful shutdown). TestClient cancels handlers itself, so
    # this needs a real server.
    import socket

    import uvicorn

    state = CoreState()
    config = ApiConfig(token=TOKEN, allowed_origins=[ORIGIN], allowed_hosts=["127.0.0.1"])
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(create_app(config, state), log_level="warning", ws="websockets-sansio")
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        for _ in range(3):
            url = f"ws://127.0.0.1:{port}/events?token={TOKEN}"
            with connect(url, origin=Origin(ORIGIN)) as ws:
                assert json.loads(ws.recv(timeout=10))["type"] == "hello"
        deadline = time.monotonic() + 5
        while state.events._subscriptions and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not state.events._subscriptions
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert not thread.is_alive(), "graceful shutdown hung"


@pytest.mark.parametrize(
    ("query", "origin"),
    [("", ORIGIN), ("?token=wrong", ORIGIN), (f"?token={TOKEN}", "https://evil.example")],
)
def test_events_websocket_refuses(client: TestClient, query: str, origin: str) -> None:
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(f"/events{query}", headers={"Origin": origin}) as ws,
    ):
        ws.receive_json()


# ------------------------------------------------------------------ contract and launch


def test_committed_openapi_spec_is_up_to_date() -> None:
    committed = json.loads((CORE / "openapi.json").read_text(encoding="utf-8"))
    current = openapi_spec(create_app(ApiConfig(token="-")))
    assert committed == json.loads(json.dumps(current)), (
        "core/openapi.json is stale: run `uv run python -m komadirector openapi`"
    )


def test_serve_prints_a_ready_line_and_answers(tmp_path: Path) -> None:
    env = {**os.environ, "KOMADIRECTOR_TOKEN": TOKEN, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "komadirector", "serve", "--allow-origin", ORIGIN],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        line = json.loads(proc.stdout.readline())
        assert line["event"] == "ready"
        assert line["apiVersion"] == API_VERSION
        assert "token" not in line  # the shell's token is never echoed
        base = f"http://127.0.0.1:{line['port']}"
        assert httpx.get(f"{base}/health", headers=AUTH).status_code == 200
        assert httpx.get(f"{base}/health").status_code == 401
        ws_url = f"ws://127.0.0.1:{line['port']}/events?token={TOKEN}"
        with connect(ws_url, origin=Origin(ORIGIN)) as ws:
            assert bare(json.loads(ws.recv(timeout=10))) == {"type": "hello", "apiVersion": API_VERSION}
    finally:
        stop_child(proc)
