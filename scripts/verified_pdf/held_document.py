"""Output for a file whose structured extraction is held.

Written when the document type is unresolved (detection abstained) or is a recognised type
that has no extraction profile yet. A person can still see every page: this writes the visual
HTML, a manifest that records the document type, and a review page that shows the type (or the
question). It runs no converter, no GROBID and no verification, and builds no verified view.
"""
from __future__ import annotations

import hashlib
import html
import json
from pathlib import Path

import pypdfium2 as pdfium

try:
    from . import document_type as dt
    from . import verify_conversion as vc
    from . import visual_html
except ImportError:
    import document_type as dt  # noqa: E402
    import verify_conversion as vc  # noqa: E402
    import visual_html  # noqa: E402

# Render scale of the visual pages. The same documented value as the default of
# pdf_to_md_html.convert() and parallel.run_shards() (that module needs Docling, so it is not imported).
HELD_RENDER_SCALE = 2.0


def write_held_outputs(pdf, out_root, record) -> dict:
    pdf = Path(pdf)
    out = Path(out_root) / pdf.stem
    out.mkdir(parents=True, exist_ok=True)
    visual_path = visual_html.write_visual_html(pdf, out, HELD_RENDER_SCALE, document_type=record)
    review_path = _write_review(out, pdf, record)
    document = pdfium.PdfDocument(str(pdf))
    try:
        pages = len(document)
    finally:
        document.close()
    state = dt.extraction_state(record)
    reason = ("document type unresolved; waiting for a person" if state == "needs_type"
              else f"no extraction profile exists yet for document type {record['type']!r}")
    manifest = {
        "source_pdf": pdf.name,
        "source_sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
        "pages": pages,
        "image_scale": HELD_RENDER_SCALE,
        "document_type": record,
        "structured_extraction": "held",
        "structured_extraction_held_reason": reason,
        "outputs": sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    result = {"pdf": pdf.name,
              "status": "NEEDS_DOCUMENT_TYPE" if state == "needs_type" else "STRUCTURED_EXTRACTION_HELD",
              "document_type": record, "reason": reason,
              "visual_html": str(visual_path), "review_page": str(review_path),
              "manifest": str(out / "manifest.json")}
    if state == "needs_type":
        result["question"] = record["question"]
    return result


def _write_review(out: Path, pdf: Path, record) -> Path:
    (out / "review").mkdir(exist_ok=True)
    path = out / "review" / "review.html"
    path.write_text(f"""<!doctype html><meta charset="utf-8">
<title>Review: {html.escape(pdf.name)}</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem;color:#222}}
pre{{white-space:pre-wrap;background:#f6f6f6;padding:.3rem}}</style>
<h1>Conversion review: {html.escape(pdf.name)}</h1>
<p>Structured extraction is held. No converter ran and no verified view was built.</p>
{dt.banner_html(record)}
{vc.visual_pages_panel(out)}""", encoding="utf-8")
    return path
