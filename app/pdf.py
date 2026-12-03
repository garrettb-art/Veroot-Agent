"""Combine ID photos into one PDF (Veroot's document upload takes a single file)."""
from __future__ import annotations

import io

from PIL import Image


def images_to_pdf(images: list[bytes], out_path: str) -> str:
    pages = []
    for data in images:
        img = Image.open(io.BytesIO(data)).convert("RGB")
        if max(img.size) > 2400:
            img.thumbnail((2400, 2400))
        pages.append(img)
    if not pages:
        raise ValueError("no images")
    pages[0].save(out_path, "PDF", save_all=True, append_images=pages[1:], resolution=200)
    return out_path


def is_pdf(data: bytes) -> bool:
    return data[:5] == b"%PDF-"
