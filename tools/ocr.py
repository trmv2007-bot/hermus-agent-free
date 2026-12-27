"""OCR tool - extract real text from images and screenshots with Tesseract.

Uses the local Tesseract engine through `pytesseract` (free, offline). The
binary is discovered from `ROVER_TESSERACT_CMD`, PATH, or the standard
Windows install locations, so the tool works even when the installer did not
add Tesseract to PATH.
"""

from __future__ import annotations

import io
import os
import shutil
from pathlib import Path

DEFAULT_LANG = "eng"
MAX_OCR_CHARS = 50_000

_TESSERACT_CANDIDATES = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
)


def tesseract_cmd() -> str | None:
    """Locate the Tesseract binary, or None when it is not installed."""
    env = (os.getenv("ROVER_TESSERACT_CMD") or "").strip().strip('"')
    if env and Path(env).is_file():
        return env
    found = shutil.which("tesseract")
    if found:
        return found
    for candidate in _TESSERACT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    local = os.getenv("LOCALAPPDATA")
    if local:
        for candidate in (
            Path(local) / "Programs" / "Tesseract-OCR" / "tesseract.exe",
            Path(local) / "Tesseract-OCR" / "tesseract.exe",
        ):
            if candidate.is_file():
                return str(candidate)
    return None


def _load_pytesseract():
    try:
        import pytesseract  # type: ignore
    except Exception as exc:  # pragma: no cover - depends on install
        raise RuntimeError(f"pytesseract is not installed ({exc}); run: pip install pytesseract") from exc
    cmd = tesseract_cmd()
    if not cmd:
        raise RuntimeError("Tesseract OCR binary not found; install Tesseract or set ROVER_TESSERACT_CMD")
    pytesseract.pytesseract.tesseract_cmd = cmd
    return pytesseract


def ocr_pil_image(image, *, lang: str = DEFAULT_LANG, max_chars: int = MAX_OCR_CHARS) -> str:
    """Run OCR on an already-open PIL image and return the text."""
    pytesseract = _load_pytesseract()
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    text = pytesseract.image_to_string(image, lang=(lang or DEFAULT_LANG).strip() or DEFAULT_LANG)
    text = (text or "").strip()
    if max_chars and len(text) > max_chars:
        text = text[:max_chars] + "\n...(truncated)"
    return text


def ocr_bytes(data: bytes, *, lang: str = DEFAULT_LANG, max_chars: int = MAX_OCR_CHARS) -> dict:
    """OCR raw image bytes. Never raises; returns success/error dict."""
    if not data:
        return {"success": False, "error": "empty image data", "text": "", "chars": 0}
    try:
        from PIL import Image  # type: ignore
    except Exception as exc:
        return {"success": False, "error": f"Pillow is not installed ({exc})", "text": "", "chars": 0}
    try:
        with Image.open(io.BytesIO(data)) as img:
            text = ocr_pil_image(img, lang=lang, max_chars=max_chars)
        return {
            "success": True,
            "text": text,
            "chars": len(text),
            "lang": (lang or DEFAULT_LANG).strip() or DEFAULT_LANG,
            "engine": "tesseract",
        }
    except Exception as exc:
        return {"success": False, "error": str(exc), "text": "", "chars": 0}


def ocr_image(image_path: str, lang: str = DEFAULT_LANG, max_chars: int = MAX_OCR_CHARS) -> dict:
    """Extract text from an image file (screenshot, photo, scan) using Tesseract OCR."""
    raw = str(image_path or "").strip().strip('"')
    if not raw:
        return {"success": False, "error": "image_path is required"}
    path = Path(raw).expanduser()
    if not path.is_file():
        return {"success": False, "error": f"image not found: {raw}"}
    try:
        from PIL import Image  # type: ignore
    except Exception as exc:
        return {"success": False, "error": f"Pillow is not installed ({exc})"}
    try:
        with Image.open(path) as img:
            text = ocr_pil_image(img, lang=lang, max_chars=int(max_chars or MAX_OCR_CHARS))
    except Exception as exc:
        return {"success": False, "error": str(exc), "path": str(path)}
    return {
        "success": True,
        "text": text,
        "chars": len(text),
        "lang": (lang or DEFAULT_LANG).strip() or DEFAULT_LANG,
        "engine": "tesseract",
        "path": str(path),
    }


def ocr_status() -> dict:
    """Report whether OCR is usable on this machine."""
    cmd = tesseract_cmd()
    try:
        _load_pytesseract()
        pytesseract_ok = True
    except Exception as exc:
        pytesseract_ok = False
        detail = str(exc)
    else:
        detail = ""
    return {
        "success": True,
        "available": bool(cmd and pytesseract_ok),
        "engine": "tesseract",
        "tesseract_cmd": cmd,
        "pytesseract": pytesseract_ok,
        "lang": DEFAULT_LANG,
        "detail": detail,
    }


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "ocr_image",
            "description": (
                "OCR: extract readable text from an image file or screenshot (png/jpg/bmp/webp/tiff) "
                "using the local Tesseract engine - offline, free. Use for reading text out of "
                "screenshots, scanned documents, or photos."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "image_path": {"type": "string", "description": "Path to the image file"},
                    "lang": {
                        "type": "string",
                        "description": "Tesseract language code (default eng)",
                        "default": DEFAULT_LANG,
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum characters to return (default 50000)",
                        "default": MAX_OCR_CHARS,
                    },
                },
                "required": ["image_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ocr_status",
            "description": "Report whether local OCR (Tesseract) is installed and ready.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]

TOOL_MAP = {
    "ocr_image": ocr_image,
    "ocr_status": ocr_status,
}
