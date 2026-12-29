"""Serve `evaluate.example-contrast` over the remote plugin protocol (wire v1 and v2).

Run locally:
    MY_EVAL_TOKEN=secret python -m komadirector_example_contrast.server
"""

from __future__ import annotations

import os

import uvicorn
from fastapi import FastAPI
from komadirector.plugins.server import create_plugin_server

from komadirector_example_contrast import ExampleContrast


def build_app(*, token: str | None = None, token_env: str | None = "MY_EVAL_TOKEN") -> FastAPI:
    if token is not None:
        return create_plugin_server(ExampleContrast(), token=token)
    return create_plugin_server(ExampleContrast(), token_env=token_env)


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8710"))
    app = build_app()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
