"""OCR for images and scanned PDFs (Phase 2.1). Optional dependency: `pip install "proofledger[ocr]"`.

Pipeline: rasterise (pypdfium2) -> OCR (RapidOCR, local ONNX models, no network) -> text segments with
confidence and bounding boxes -> reading-order text where table cells are separated by " | " so the
normal pipe-table parser works. Per-segment confidence is kept so low-confidence money/quantity/GSTIN
values can be demoted to T0 and block payment (see extract.low_confidence_fields).

Limits: pixel cap, page cap, wall-clock timeout, no network access by this module. Rotated or skewed
scans are NOT corrected: heavily rotated input will OCR badly and fail grounding or confidence checks.
"""
from __future__ import annotations

import re
import statistics
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from io import BytesIO

MAX_PIXELS = 40_000_000
MAX_OCR_PAGES = 10
OCR_TIMEOUT_S = 120
RASTER_DPI = 200

_engine = None
_pool = ThreadPoolExecutor(max_workers=1)


class OcrError(ValueError):
    pass


def available() -> bool:
    try:
        import rapidocr_onnxruntime  # noqa: F401
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


def _get_engine():
    global _engine
    if _engine is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError:
            raise OcrError("OCR is not installed. Install it with: pip install 'proofledger[ocr]'")
        _engine = RapidOCR()
    return _engine


def _run(img, page: int) -> list[dict]:
    import numpy as np

    result, _ = _get_engine()(np.array(img.convert("RGB")))
    segs = []
    for box, text, conf in (result or []):
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        if str(text).strip():
            segs.append({"text": str(text).strip(), "conf": float(conf), "page": page,
                         "box": [min(xs), min(ys), max(xs), max(ys)]})
    return segs


def _with_timeout(fn, *a):
    fut = _pool.submit(fn, *a)
    try:
        return fut.result(timeout=OCR_TIMEOUT_S)
    except FutureTimeout:
        raise OcrError(f"OCR took longer than {OCR_TIMEOUT_S}s and was abandoned")


def ocr_image(data: bytes) -> list[dict]:
    try:
        from PIL import Image
    except ImportError:
        raise OcrError("Pillow is required for image OCR (pip install 'proofledger[ocr]')")
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        img = Image.open(BytesIO(data))
        if img.width * img.height > MAX_PIXELS:
            raise OcrError(f"image is larger than {MAX_PIXELS // 1_000_000} megapixels")
        img.load()
    except OcrError:
        raise
    except Exception as exc:  # corrupt image, decompression bomb
        raise OcrError(f"could not read image ({type(exc).__name__})")
    return _with_timeout(_run, img, 1)


def ocr_pdf(data: bytes, max_pages: int = MAX_OCR_PAGES) -> tuple[list[dict], int]:
    try:
        import pypdfium2 as pdfium
    except ImportError:
        raise OcrError("OCR of scanned PDFs needs pypdfium2 (pip install \x27proofledger[ocr]\x27)")
    try:
        pdf = pdfium.PdfDocument(data)
    except Exception as exc:
        raise OcrError(f"could not open PDF for OCR ({type(exc).__name__})")
    n = len(pdf)
    if n > max_pages:
        raise OcrError(f"scanned PDFs are limited to {max_pages} pages for OCR (this one has {n})")
    segs: list[dict] = []
    for i in range(n):
        page = pdf[i]
        w, h = page.get_size()
        scale = RASTER_DPI / 72
        if w * h * scale * scale > MAX_PIXELS:
            raise OcrError("page is too large to rasterise safely")
        img = page.render(scale=scale).to_pil()
        segs += _with_timeout(_run, img, i + 1)
    return segs, n


def segments_to_text(segs: list[dict]) -> str:
    """Reading-order text. Segments on one visual row are joined with ' | ' (table cells) unless the row
    starts with a 'Label:' segment, which keeps 'Label: value' lines intact for the label parser."""
    out: list[str] = []
    for page in sorted({s["page"] for s in segs}):
        ps = [s for s in segs if s["page"] == page]
        if not ps:
            continue
        hs = [s["box"][3] - s["box"][1] for s in ps]
        med = statistics.median(hs) or 10.0
        rows: list[list[dict]] = []
        for s in sorted(ps, key=lambda s: (s["box"][1] + s["box"][3]) / 2):
            yc = (s["box"][1] + s["box"][3]) / 2
            if rows and abs(yc - rows[-1][0]["_yc"]) < 0.6 * med:
                rows[-1].append({**s, "_yc": rows[-1][0]["_yc"]})
            else:
                rows.append([{**s, "_yc": yc}])
        for row in rows:
            row.sort(key=lambda s: s["box"][0])
            first = row[0]["text"]
            if len(row) == 1:
                out.append(first)
            elif ":" in first and "|" not in first:
                out.append(re.sub(r"\s+", " ", " ".join(s["text"] for s in row)))
            else:
                out.append(" | ".join(s["text"] for s in row))
    return "\n".join(out)
