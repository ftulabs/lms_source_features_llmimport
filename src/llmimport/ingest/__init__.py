"""Extensible file-format ingestion registry."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from ..config import Settings
from .common import PendingOCRPage, PreprocessedBundle, normalize_image_bytes
from .docx import process_docx
from .media import process_image, process_text
from .pdf import process_pdf

IngestHandler = Callable[[bytes, str, Settings], PreprocessedBundle]

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")
TEXT_EXTENSIONS = (".txt", ".md")

_HANDLERS: dict[str, IngestHandler] = {
    ".pdf": process_pdf,
    ".docx": process_docx,
    **{ext: process_image for ext in IMAGE_EXTENSIONS},
    **{ext: process_text for ext in TEXT_EXTENSIONS},
}


def register_handler(extension: str, handler: IngestHandler) -> None:
    ext = extension.lower() if extension.startswith(".") else f".{extension.lower()}"
    _HANDLERS[ext] = handler


def supported_extensions() -> list[str]:
    return sorted(_HANDLERS)


def preprocess_input(raw_bytes: bytes, filename: str, settings: Settings) -> PreprocessedBundle:
    ext = Path(filename).suffix.lower()
    handler = _HANDLERS.get(ext)
    if handler is None:
        raise ValueError(f"Unsupported file type '{ext}'. Supported: {', '.join(supported_extensions())}")
    return handler(raw_bytes, filename, settings)


__all__ = [
    "IMAGE_EXTENSIONS",
    "TEXT_EXTENSIONS",
    "IngestHandler",
    "PendingOCRPage",
    "PreprocessedBundle",
    "normalize_image_bytes",
    "preprocess_input",
    "process_docx",
    "process_image",
    "process_pdf",
    "process_text",
    "register_handler",
    "supported_extensions",
]
