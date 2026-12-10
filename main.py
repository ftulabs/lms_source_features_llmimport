"""ASGI entrypoint exposing the FastAPI application at repository root."""

from __future__ import annotations

from pathlib import Path
import sys

_SRC = str(Path(__file__).resolve().parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from llmimport.server import app

__all__ = ["app"]
