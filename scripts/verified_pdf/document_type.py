"""Document-type detection: the first step of ingest, before any extraction profile runs.

Document TYPE is the genre of the whole file. It is not the page class
(born_digital / scanned / blank / broken_text_layer), which stays a per-page
label in verify_conversion.page_layer_signals and technical_manual.triage_page.

The detector returns a record, never a bare guess:

    {"type", "status", "profile", "signals", "conflicts", "reasons", "question"}

* status "accepted": exactly one type's required signals are all present and no
  other type's required signals are present.
* status "abstained": no required signals, or two types' required signals are
  present. type is None and "question" holds the question for a person.
* status "human_set": a person answered with --profile or with --document-type
  plus a named reviewer. The answer is used as given; detection does not run and
  nothing overrides it.

There is no numeric confidence and no numeric cutoff in this module.

Required signals to auto-accept (this list is the whole list; a new pattern is a
follow-up change with its own tests):

  academic_paper     a line that is only "Abstract" or "References" (optionally
                     numbered, optional trailing "." or ":", any letter case) in a
                     page's text layer.
  technical_manual   a manual identifier, "TM <n>-<n>..." or "TO <n>-<n>...", inside
                     the header or footer band of a page (the same band as
                     technical_manual.FOLIO_BAND_FRACTION). Repeating header text
                     alone is NOT a signal: any journal or report repeats a header.
  form               a PDF form field (a widget annotation) on some page. A layout
                     of labels and boxes without a field is not enough.
  slide_deck, financial_statement, other
                     never auto-accepted. A person answers.

Types that have an extraction profile: academic_paper -> "academic",
technical_manual -> "technical_manual". Every other type has none yet, so ingest
writes the visual HTML and holds structured extraction.
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pypdfium2.raw as pdfium_raw

try:
    from . import technical_manual as tm
    from . import verify_conversion as vc
except ImportError:
    import technical_manual as tm  # noqa: E402
    import verify_conversion as vc  # noqa: E402

DOCUMENT_TYPES = ("academic_paper", "technical_manual", "form", "slide_deck", "financial_statement", "other")
PROFILE_FOR_TYPE = {"academic_paper": "academic", "technical_manual": "technical_manual"}
TYPE_FOR_PROFILE = {profile: doc_type for doc_type, profile in PROFILE_FOR_TYPE.items()}
# Types whose required signals can be detected. The rest are human answers only.
AUTO_TYPES = ("academic_paper", "technical_manual", "form")

TYPE_LABELS = {
    "academic_paper": "Academic paper",
    "technical_manual": "Technical or military manual",
    "form": "Form",
    "slide_deck": "Slide deck",
    "financial_statement": "Financial statement",
    "other": "Other",
}

SCHOLARLY_HEADING = re.compile(r"^(?:\d+(?:\.\d+)*\.?\s+)?(Abstract|References)\s*[.:]?$", re.IGNORECASE)
# "TM 99-01", "TM 9-2320-366-10-1", "TO 1-1A-8": a prefix, a number, then hyphenated digit groups
# that may end in one capital letter.
MANUAL_IDENTIFIER = re.compile(r"\b(?:TM|TO) \d+(?:-\d+(?:[A-Z](?![a-z]))?)+")

QUESTION_HEAD = "What type of document is this PDF?"


class DocumentTypeError(Exception):
    """A detection failure or an invalid human answer. Ingest stops; nothing is guessed."""


# ---------------------------------------------------------------- signals

def _scholarly_headings(pdf, page_no):
    found = []
    for line in pdf.page_text(page_no).splitlines():
        line = line.strip()
        if SCHOLARLY_HEADING.match(line):
            found.append({"page": page_no, "text": line})
    return found


def _manual_identifiers(pdf, page_no):
    height = pdf.height(page_no)
    chars = tm._chars(pdf, page_no)
    bands = (("header", tm._band_chars(chars, height * (1 - tm.FOLIO_BAND_FRACTION), height)),
             ("footer", tm._band_chars(chars, 0.0, height * tm.FOLIO_BAND_FRACTION)))
    found = []
    for band, band_chars in bands:
        text = " ".join(tm._line_text(band_chars).split())
        for match in MANUAL_IDENTIFIER.finditer(text):
            found.append({"page": page_no, "band": band, "text": match.group(0)})
    return found


def _form_fields(pdf, page_no):
    page = pdf.doc[page_no - 1]
    count = 0
    for index in range(pdfium_raw.FPDFPage_GetAnnotCount(page.raw)):
        annot = pdfium_raw.FPDFPage_GetAnnot(page.raw, index)
        try:
            if pdfium_raw.FPDFAnnot_GetSubtype(annot) == pdfium_raw.FPDF_ANNOT_WIDGET:
                count += 1
        finally:
            pdfium_raw.FPDFPage_CloseAnnot(annot)
    return [{"page": page_no, "count": count}] if count else []


def collect_signals(pdf_path) -> dict:
    pdf = vc.Pdf(pdf_path)
    pages = len(pdf.doc)
    signals = {"pages": pages, "text_layer_pages": 0, "scholarly_headings": [],
               "manual_identifiers": [], "form_fields": []}
    for page_no in range(1, pages + 1):
        if pdf.page_text(page_no).strip():
            signals["text_layer_pages"] += 1
        signals["scholarly_headings"] += _scholarly_headings(pdf, page_no)
        signals["manual_identifiers"] += _manual_identifiers(pdf, page_no)
        signals["form_fields"] += _form_fields(pdf, page_no)
    return signals


def _matched_types(signals) -> list:
    present = {"academic_paper": signals["scholarly_headings"],
               "technical_manual": signals["manual_identifiers"],
               "form": signals["form_fields"]}
    return [doc_type for doc_type in AUTO_TYPES if present[doc_type]]


# ---------------------------------------------------------------- question

def build_question(reasons) -> str:
    lines = [f"{QUESTION_HEAD} 3Pass will not guess.", ""]
    for doc_type in DOCUMENT_TYPES:
        profile = PROFILE_FOR_TYPE.get(doc_type)
        also = f" (or --profile {profile})" if profile else ""
        lines.append(f"- {TYPE_LABELS[doc_type]}: --document-type {doc_type}{also}")
    lines.append("- Hold for a named reviewer: do nothing; extraction stays held.")
    lines += ["", "Why 3Pass is unsure: " + "; ".join(reasons) + ".",
              "A reviewer name (--reviewer) is required with --document-type. Extraction waits."]
    return "\n".join(lines)


# ---------------------------------------------------------------- detection and answers

def detect_document_type(pdf_path) -> dict:
    try:
        signals = collect_signals(pdf_path)
    except Exception as exc:
        raise DocumentTypeError(f"document type detection failed: {exc}") from exc
    matched = _matched_types(signals)
    if len(matched) == 1:
        doc_type = matched[0]
        return {"type": doc_type, "status": "accepted", "profile": PROFILE_FOR_TYPE.get(doc_type),
                "signals": signals, "conflicts": [], "reasons": [], "question": None}
    if matched:
        reasons = [f"required signals for more than one type are present: {', '.join(matched)}"]
    else:
        reasons = ["no required signal for any document type was found "
                   "(looked for a scholarly heading, a manual identifier in the header or footer band, "
                   "and a PDF form field)"]
        if signals["text_layer_pages"] == 0:
            reasons.append("no page has a text layer")
    return {"type": None, "status": "abstained", "profile": None, "signals": signals,
            "conflicts": matched, "reasons": reasons, "question": build_question(reasons)}


def _human_record(doc_type, reviewer, answered_with) -> dict:
    return {"type": doc_type, "status": "human_set", "profile": PROFILE_FOR_TYPE.get(doc_type),
            "signals": None, "conflicts": [], "reasons": [], "question": None,
            "answered_with": answered_with, "reviewer": reviewer,
            "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def resolve_document_type(pdf_path, profile=None, document_type=None, reviewer=None) -> dict:
    """A human answer if one was given, else the detection record."""
    reviewer = (reviewer or "").strip() or None
    if document_type is not None:
        if document_type not in DOCUMENT_TYPES:
            raise DocumentTypeError(f"unknown document type {document_type!r}; choose one of "
                                    + ", ".join(DOCUMENT_TYPES))
        if reviewer is None:
            raise DocumentTypeError("--document-type needs a named reviewer (--reviewer)")
        if profile is not None and PROFILE_FOR_TYPE.get(document_type) != profile:
            raise DocumentTypeError(f"--profile {profile} conflicts with --document-type {document_type}")
        return _human_record(document_type, reviewer, "--document-type")
    if profile is not None:
        if profile not in TYPE_FOR_PROFILE:
            raise DocumentTypeError(f"unknown profile {profile!r}; choose one of " + ", ".join(TYPE_FOR_PROFILE))
        return _human_record(TYPE_FOR_PROFILE[profile], reviewer, "--profile")
    return detect_document_type(pdf_path)


def extraction_state(record) -> str:
    """"profile": a profile runs. "needs_type": ask the person. "held": a type with no profile yet."""
    if record["status"] == "abstained":
        return "needs_type"
    return "profile" if record["profile"] else "held"


def resolve_rebuild_profile(conv_dir, profile=None):
    """The profile for `rebuild`: an explicit --profile, else the one recorded at ingest.

    A conversion made before document types were recorded has no record; for that legacy output
    only, the profile stays None, exactly as `rebuild` behaved before."""
    if profile is not None:
        return profile
    manifest = Path(conv_dir) / "manifest.json"
    if not manifest.is_file():
        return None
    record = json.loads(manifest.read_text(encoding="utf-8")).get("document_type")
    if record is None:
        return None
    if record["status"] == "abstained" or record["type"] is None:
        raise DocumentTypeError("this conversion has no document type (detection abstained); "
                                "answer with --profile")
    if record["profile"] is None:
        raise DocumentTypeError(f"structured extraction is held for document type {record['type']!r}: "
                                "it has no extraction profile yet")
    return record["profile"]


# ---------------------------------------------------------------- views

def attributes(record) -> str:
    """The data-* attributes shared by the visual HTML <body> and the review banner."""
    doc_type = record["type"] if record and record["type"] else "unresolved"
    status = record["status"] if record else "unresolved"
    return f'data-document-type="{html.escape(doc_type)}" data-detection-status="{html.escape(status)}"'


def banner_html(record) -> str:
    """The document-type banner for the review page."""
    state = extraction_state(record)
    if record["status"] == "abstained":
        detail = (f"<p><b>3Pass does not know the type of this document.</b> Structured extraction waits "
                  f"for a person.</p><pre>{html.escape(record['question'])}</pre>")
        label = "unresolved"
    else:
        label = record["type"]
        who = ""
        if record["status"] == "human_set":
            who = f", set by {html.escape(record['reviewer'])}" if record["reviewer"] else ", set with --profile"
        detail = f"<p>Status: {html.escape(record['status'])}{who}.</p>"
        if state == "held":
            detail += (f"<p>No extraction profile exists yet for this type: structured extraction is held. "
                       f"The visual pages below are still written.</p>")
    return (f'<section id="document-type" class="document-type" {attributes(record)}>'
            f"<h2>Document type: {html.escape(label)}</h2>{detail}</section>")
