import asyncio
import io
import re
import subprocess
from urllib.parse import urlsplit

import httpx

from .analysis import Fragment
from .config import AnalysisConfig
from .web import ATTACHMENT, AccessDenied, WebClient

MAX_PAGE_PIXELS = 10_000_000


def text_from_image(data: bytes, config: AnalysisConfig) -> str:
    if not config.ocr_enabled:
        return ""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.height * image.width > MAX_PAGE_PIXELS:
                return ""
            image = ImageOps.grayscale(image)
            image.thumbnail((2500, 2500))
            prepared = io.BytesIO()
            image.save(prepared, "PNG")
        result = subprocess.run(
            [config.tesseract, "stdin", "stdout", "-l", "rus+eng", "--psm", "6"],
            input=prepared.getvalue(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=35,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout.decode("utf-8", errors="replace")[:20000]
    except (OSError, subprocess.SubprocessError, UnidentifiedImageError, Image.DecompressionBombError):
        return ""


def extract(url: str, data: bytes, kind: str, config: AnalysisConfig) -> list[Fragment]:
    if kind == "application/pdf" or data.startswith(b"%PDF-"):
        if not data.startswith(b"%PDF-"):
            return []
        import pymupdf

        fragments = []
        with pymupdf.open(stream=data, filetype="pdf") as document:
            if document.needs_pass:
                return []
            for index in range(min(len(document), 12)):
                page = document[index]
                text = page.get_text()
                if len(text.strip()) < 40 and config.ocr_enabled and page.rect.get_area() < MAX_PAGE_PIXELS / 4:
                    image = page.get_pixmap(matrix=pymupdf.Matrix(2, 2))
                    text = text_from_image(image.tobytes("png"), config) or text
                if text.strip():
                    fragments.append(Fragment(f"pdf-{index + 1}", text[:15000], url, index + 1))
        return fragments
    if kind in {"image/png", "image/jpeg", "image/webp"}:
        text = text_from_image(data, config)
        return [Fragment("image", text, url)] if text else []
    return []


async def enrich(post, web: WebClient, config: AnalysisConfig) -> None:
    origin = urlsplit(post.url).hostname
    targets = list(dict.fromkeys(
        target for label, target in post.links
        if urlsplit(target).hostname == origin and ATTACHMENT.search(label + " " + target)
    ))[:3]
    for target in targets:
        try:
            url, data, kind = await web.fetch(target)
            post.fragments.extend(await asyncio.to_thread(extract, url, data, kind, config))
        except (httpx.HTTPError, AccessDenied, ImportError, OSError, ValueError, TimeoutError, RuntimeError):
            continue
