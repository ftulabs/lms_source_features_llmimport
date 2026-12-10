"""Shared ingestion dataclasses and image normalization utilities."""

from __future__ import annotations

from dataclasses import dataclass, field
import io

from PIL import Image, ImageOps

from ..models import ProcessedDocument


@dataclass
class PendingOCRPage:
    page_index: int
    image_bytes: bytes
    mime_type: str
    native_text_hint: str = ""
    figure_ids: list[str] = field(default_factory=list)
    route: str = "full_ocr"


@dataclass
class PreprocessedBundle:
    doc: ProcessedDocument
    ocr_queue: list[PendingOCRPage] = field(default_factory=list)


def normalize_image_bytes(raw: bytes, max_edge: int = 1600, prefer_png: bool = True) -> tuple[bytes, str, int, int]:
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            im = im.convert("RGBA")
        else:
            im = im.convert("RGB")
        w, h = im.size
        if max(w, h) > max_edge:
            scale = max_edge / float(max(w, h))
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            w, h = im.size
        buf = io.BytesIO()
        if prefer_png or im.mode == "RGBA":
            im.save(buf, format="PNG", optimize=True)
            return buf.getvalue(), "image/png", w, h
        im.save(buf, format="JPEG", quality=90)
        return buf.getvalue(), "image/jpeg", w, h
