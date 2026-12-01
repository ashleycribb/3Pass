"""Generate synthetic PDFs for the document-type detection tests (invented content only).

Call the `build_*` functions from tests and write into a temporary directory.
Do not commit the resulting PDFs.
"""
from __future__ import annotations

from pathlib import Path

import pymupdf

PORTRAIT = (612.0, 792.0)
LANDSCAPE = (792.0, 612.0)


def _save(doc, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    doc.close()
    return path


def build_letter(out_dir: Path) -> Path:
    """One plain page of prose: no scholarly heading, no manual identifier, no form fields."""
    doc = pymupdf.open()
    page = doc.new_page(width=PORTRAIT[0], height=PORTRAIT[1])
    page.insert_text((72, 100), "Dear neighbour,", fontsize=12, fontname="helv")
    page.insert_text((72, 130), "The meeting about the fence is on Thursday evening.", fontsize=12, fontname="helv")
    return _save(doc, Path(out_dir) / "letter.pdf")


def build_form(out_dir: Path) -> Path:
    """A page with a real PDF form field (a widget annotation)."""
    doc = pymupdf.open()
    page = doc.new_page(width=PORTRAIT[0], height=PORTRAIT[1])
    page.insert_text((72, 100), "Application for a library card", fontsize=14, fontname="helv")
    page.insert_text((72, 140), "Name:", fontsize=11, fontname="helv")
    widget = pymupdf.Widget()
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_name = "applicant_name"
    widget.rect = pymupdf.Rect(130, 128, 400, 146)
    widget.field_value = ""
    page.add_widget(widget)
    return _save(doc, Path(out_dir) / "form.pdf")


def build_form_lookalike(out_dir: Path) -> Path:
    """Label-and-box layout drawn as plain text and rectangles: no form field exists."""
    doc = pymupdf.open()
    page = doc.new_page(width=PORTRAIT[0], height=PORTRAIT[1])
    page.insert_text((72, 100), "Application for a library card", fontsize=14, fontname="helv")
    page.insert_text((72, 140), "Name:", fontsize=11, fontname="helv")
    page.draw_rect(pymupdf.Rect(130, 128, 400, 146), color=(0, 0, 0), width=0.5)
    return _save(doc, Path(out_dir) / "form_lookalike.pdf")


def build_slides(out_dir: Path) -> Path:
    """Three landscape pages with a title and bullets, like a slide deck."""
    doc = pymupdf.open()
    for n in range(1, 4):
        page = doc.new_page(width=LANDSCAPE[0], height=LANDSCAPE[1])
        page.insert_text((60, 90), f"Quarterly review slide {n}", fontsize=28, fontname="hebo")
        page.insert_text((80, 170), "- Invented bullet one", fontsize=18, fontname="helv")
        page.insert_text((80, 210), "- Invented bullet two", fontsize=18, fontname="helv")
    return _save(doc, Path(out_dir) / "slides.pdf")


def build_financial(out_dir: Path) -> Path:
    """A page of invented balance-sheet lines."""
    doc = pymupdf.open()
    page = doc.new_page(width=PORTRAIT[0], height=PORTRAIT[1])
    page.insert_text((72, 90), "Example Co. Balance Sheet", fontsize=14, fontname="hebo")
    rows = [("Cash", "1,000"), ("Receivables", "2,500"), ("Total assets", "3,500"),
            ("Payables", "900"), ("Total liabilities", "900")]
    y = 130
    for label, amount in rows:
        page.insert_text((72, y), label, fontsize=11, fontname="helv")
        page.insert_text((400, y), amount, fontsize=11, fontname="helv")
        y += 20
    return _save(doc, Path(out_dir) / "financial.pdf")


def build_scholarly_and_manual(out_dir: Path) -> Path:
    """Carries BOTH a scholarly heading and a running manual identifier in the header band."""
    doc = pymupdf.open()
    page = doc.new_page(width=PORTRAIT[0], height=PORTRAIT[1])
    page.insert_text((480, 40), "TM 99-01", fontsize=9, fontname="helv")
    page.insert_text((72, 100), "Abstract", fontsize=13, fontname="hebo")
    page.insert_text((72, 124), "An invented summary of an invented document.", fontsize=10, fontname="helv")
    page.insert_text((72, 200), "References", fontsize=13, fontname="hebo")
    return _save(doc, Path(out_dir) / "scholarly_and_manual.pdf")


def build_manual_id_mid_page_only(out_dir: Path) -> Path:
    """A manual identifier mentioned in body text, outside the header and footer bands."""
    doc = pymupdf.open()
    page = doc.new_page(width=PORTRAIT[0], height=PORTRAIT[1])
    page.insert_text((72, 300), "See TM 12-34 for the full procedure.", fontsize=11, fontname="helv")
    return _save(doc, Path(out_dir) / "id_mid_page.pdf")


def build_running_header_only(out_dir: Path) -> Path:
    """A repeating running header that is not a manual identifier, plus a scholarly heading."""
    doc = pymupdf.open()
    for n in range(1, 4):
        page = doc.new_page(width=PORTRAIT[0], height=PORTRAIT[1])
        page.insert_text((72, 40), "Journal of Invented Results", fontsize=9, fontname="helv")
        if n == 1:
            page.insert_text((72, 100), "Abstract", fontsize=13, fontname="hebo")
            page.insert_text((72, 124), "An invented summary.", fontsize=10, fontname="helv")
    return _save(doc, Path(out_dir) / "running_header_only.pdf")
