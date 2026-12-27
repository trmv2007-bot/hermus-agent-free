"""OCR tool registration, error handling, and real Tesseract extraction."""

from __future__ import annotations

import io
import shutil

import pytest


def test_ocr_tools_registered_and_allowed():
    from core.permissions import DEFAULT_POLICY, Decision, Risk
    from core.tool_registry import tool_registry

    names = tool_registry.list_tools().get("tools") or []
    assert "ocr_image" in names
    assert "ocr_status" in names
    for name in ("ocr_image", "ocr_status"):
        risk, decision, _caps = DEFAULT_POLICY[name]
        assert risk is Risk.READ
        assert decision is Decision.ALLOW


def test_ocr_image_rejects_missing_path(tmp_path):
    from tools.ocr import ocr_image

    result = ocr_image(str(tmp_path / "nope.png"))
    assert result["success"] is False
    assert "not found" in result["error"]


def test_ocr_bytes_rejects_garbage():
    from tools.ocr import ocr_bytes

    result = ocr_bytes(b"not-an-image")
    assert result["success"] is False
    assert result["text"] == ""


def _tesseract_ready() -> bool:
    if not shutil.which("tesseract") and not __import__("os").path.isfile(
        "C:/Program Files/Tesseract-OCR/tesseract.exe"
    ):
        return False
    try:
        from tools.ocr import ocr_status

        return bool(ocr_status().get("available"))
    except Exception:
        return False


def _text_image(path, text="HELLO ROVER 12345"):
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (900, 220), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 64)
    except Exception:
        font = ImageFont.load_default()
    draw.text((30, 60), text, fill="black", font=font)
    img.save(path)
    return img


@pytest.mark.skipif(not _tesseract_ready(), reason="Tesseract binary not installed")
def test_ocr_image_reads_real_text(tmp_path):
    from tools.ocr import ocr_image

    image = tmp_path / "probe.png"
    _text_image(image)
    result = ocr_image(str(image))
    assert result["success"] is True
    assert "HELLO ROVER 12345" in result["text"]


@pytest.mark.skipif(not _tesseract_ready(), reason="Tesseract binary not installed")
def test_document_ingest_ocrs_image_attachment(tmp_path):
    from core.document_ingest import extract_document

    image = tmp_path / "shot.png"
    _text_image(image)
    doc = extract_document("shot.png", image.read_bytes())
    assert doc.text and "HELLO ROVER 12345" in doc.text
    assert doc.method == "image"
    assert "OCR" in (doc.note or "")


@pytest.mark.skipif(not _tesseract_ready(), reason="Tesseract OCR not ready")
def test_document_ingest_ocrs_scanned_pdf(tmp_path):
    pytest.importorskip("pypdfium2")
    from core.document_ingest import extract_document

    image = tmp_path / "scan.png"
    img = _text_image(image)
    buf = io.BytesIO()
    img.save(buf, format="PDF")
    doc = extract_document("scan.pdf", buf.getvalue())
    assert doc.text and "HELLO ROVER 12345" in doc.text
    assert doc.method == "pdf+ocr"
