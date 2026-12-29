"""Exercise token handling and approval propagation at the API boundary."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from komadirector.api import ApiConfig, create_app
from komadirector.api.security import new_token, require_token


def test_api_tokens_are_fresh_and_url_safe() -> None:
    first, second = new_token(), new_token()
    assert first != second
    assert len(first) >= 32 and first.replace("-", "").replace("_", "").isalnum()


def test_requests_without_route_or_assistant_context_are_denied() -> None:
    app = FastAPI()
    app.state.config = ApiConfig(token="main")
    request = Request({"type": "http", "headers": [], "app": app})
    with pytest.raises(HTTPException) as error:
        asyncio.run(require_token(request))
    assert error.value.status_code == 401


def test_malformed_approval_body_is_denied_and_read_needs_no_grant() -> None:
    config = ApiConfig(token="main", allowed_hosts=["testserver"])
    app = create_app(config)
    app.state.core.assistant._token = "assistant"
    headers = {"Authorization": "Bearer assistant", "X-KomaDirector-Grant": "unknown"}
    with TestClient(app) as client:
        response = client.put("/cuts/order", headers=headers, content="{")
        assert response.status_code == 403
        response = client.get("/project", headers=headers)
        assert response.status_code == 409


@pytest.mark.parametrize("headers", [{}, {"Origin": "https://allowed.example"}])
def test_events_accept_an_allowed_or_absent_origin(headers: dict[str, str]) -> None:
    config = ApiConfig(
        token="main",
        allowed_hosts=["testserver"],
        allowed_origins=["https://allowed.example"],
    )
    with (
        TestClient(create_app(config)) as client,
        client.websocket_connect("/events?token=main", headers=headers) as socket,
    ):
        assert socket.receive_json()["type"] == "hello"
