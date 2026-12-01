"""Document-type detection: the first step of ingest, before any extraction profile runs.

Document TYPE is the genre of the whole file. It is not the page class
(born_digital / scanned / blank / broken_text_layer), which stays a per-page
label in verify_conversion.page_layer_signals and technical_manual.triage_page.

Each type is a declarative template in document_type_templates/ (index.json plus
one JSON file per type). A new type is added by adding a template; the detector
does not hard-code which signals belong to which type. Templates name:

  required_signals     signal names that can auto-accept the type
  required_match       "all" or "any"
  conflicting_signals  signal names that block auto-accept of this type
  auto_accept          false means a person must answer (never auto-accepted)
  profile              the extraction profile, or null if none exists yet

The detector returns a record, never a bare guess:

    {"type", "status", "profile", "signals", "conflicts", "reasons", "question"}

* status "accepted": exactly one type's required signals are satisfied and none
  of that type's conflicting signals are present.
* status "abstained": no type is satisfied, or a type is satisfied but a
  conflicting signal is present. type is None and "question" holds the question.
* status "human_set": a person answered. --profile is the primary human answer
  for a type that has a profile (no reviewer required). --document-type plus a
  named reviewer remains valid. The answer is used as given; detection does not
  run and nothing overrides it.

There is no numeric confidence and no numeric cutoff in this module.

Known signals (this list is the whole list; a new collector is a follow-up change
with its own tests):

  scholarly_heading  a line that is only "Abstract" or "References" (optionally
                     numbered, optional trailing "." or ":", any letter case)
  manual_identifier  "TM <n>-<n>..." or "TO <n>-<n>..." inside the header or
                     footer band (technical_manual.FOLIO_BAND_FRACTION)
  running_folio      the same non-empty text in the header band, or the same
                     non-empty text in the footer band, on more than one page.
                     A one-page header is not enough. Changing page numbers
                     alone are not a repeating folio.
  form_field         a PDF form field (a widget annotation) on some page

Types that have an extraction profile today: academic_paper -> "academic",
technical_manual -> "technical_manual". Every other type has none yet, so ingest
writes the visual HTML and holds structured extraction.
"""
from __future__ import annotations

import html
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pypdfium2.raw as pdfium_raw

try:
    from . import technical_manual as tm
    from . import verify_conversion as vc
except ImportError:
    import technical_manual as tm  # noqa: E402
    import verify_conversion as vc  # noqa: E402

TEMPLATES_DIR = Path(__file__).resolve().parent / "document_type_templates"
TEMPLATE_KEYS = ("type", "label", "profile", "auto_accept", "required_signals",
                 "required_match", "conflicting_signals")
REQUIRED_MATCH = ("all", "any")
KNOWN_SIGNALS = ("scholarly_heading", "manual_identifier", "running_folio", "form_field")

SCHOLARLY_HEADING = re.compile(r"^(?:\d+(?:\.\d+)*\.?\s+)?(Abstract|References)\s*[.:]?$", re.IGNORECASE)
# "TM 99-01", "TM 9-2320-366-10-1", "TO 1-1A-8": a prefix, a number, then hyphenated digit groups
# that may end in one capital letter.
MANUAL_IDENTIFIER = re.compile(r"\b(?:TM|TO) \d+(?:-\d+(?:[A-Z](?![a-z]))?)+")

QUESTION_HEAD = "What type of document is this PDF?"


class DocumentTypeError(Exception):
    """A detection failure or an invalid human answer. Ingest stops; nothing is guessed."""


# ---------------------------------------------------------------- templates

def load_templates(templates_dir=None) -> list:
    """Load and validate the document-type templates. Fails closed if they are missing or invalid."""
    templates_dir = Path(templates_dir) if templates_dir is not None else TEMPLATES_DIR
    if not templates_dir.is_dir():
        raise DocumentTypeError(f"templates directory is missing: {templates_dir}")
    index_path = templates_dir / "index.json"
    if not index_path.is_file():
        raise DocumentTypeError(f"templates index is missing: {index_path}")
    try:
        names = json.loads(index_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DocumentTypeError(f"templates index is not valid JSON: {index_path}") from exc
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and n for n in names):
        raise DocumentTypeError("templates index is empty or is not a list of type names")
    if len(names) != len(set(names)):
        raise DocumentTypeError("templates index lists a type more than once")
    listed = set(names)
    on_disk = {p.stem for p in templates_dir.glob("*.json") if p.name != "index.json"}
    if listed != on_disk:
        raise DocumentTypeError("templates index does not match the template files "
                                f"(index {sorted(listed)}, files {sorted(on_disk)})")
    templates = []
    for name in names:
        path = templates_dir / f"{name}.json"
        try:
            tmpl = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise DocumentTypeError(f"template is not valid JSON: {path}") from exc
        _validate_template(tmpl, name)
        templates.append(tmpl)
    return templates


def _validate_template(tmpl, expected_name):
    if not isinstance(tmpl, dict):
        raise DocumentTypeError(f"template {expected_name!r} is not an object")
    missing = [k for k in TEMPLATE_KEYS if k not in tmpl]
    if missing:
        raise DocumentTypeError(f"template {expected_name!r} is missing keys: {', '.join(missing)}")
    if tmpl["type"] != expected_name:
        raise DocumentTypeError(f"template file {expected_name}.json has type {tmpl['type']!r}")
    if tmpl["required_match"] not in REQUIRED_MATCH:
        raise DocumentTypeError(f"template {expected_name!r} has unknown required_match "
                                f"{tmpl['required_match']!r}")
    if not isinstance(tmpl["auto_accept"], bool):
        raise DocumentTypeError(f"template {expected_name!r} auto_accept must be a boolean")
    if tmpl["profile"] is not None and not isinstance(tmpl["profile"], str):
        raise DocumentTypeError(f"template {expected_name!r} profile must be a string or null")
    for key in ("required_signals", "conflicting_signals"):
        names = tmpl[key]
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise DocumentTypeError(f"template {expected_name!r} {key} must be a list of names")
        unknown = [n for n in names if n not in KNOWN_SIGNALS]
        if unknown:
            raise DocumentTypeError(f"template {expected_name!r} names unknown signal {unknown[0]!r}")
    if tmpl["auto_accept"] and not tmpl["required_signals"]:
        raise DocumentTypeError(f"template {expected_name!r} is auto_accept but has no required_signals")


def _profile_for(templates) -> dict:
    return {t["type"]: t["profile"] for t in templates}


def _types_of(templates) -> tuple:
    return tuple(t["type"] for t in templates)


def _type_for_profile(templates) -> dict:
    return {t["profile"]: t["type"] for t in templates if t["profile"]}


# Module-level names used by the CLI and by tests that read DOCUMENT_TYPES.
# Reloaded from the package templates at import; detect_document_type can also
# load a different directory without changing these.
DOCUMENT_TYPES = ()
PROFILE_FOR_TYPE = {}
TYPE_FOR_PROFILE = {}
TYPE_LABELS = {}


def refresh_from_templates(templates_dir=None):
    """Set the module-level type lists from the templates. Used at import and in tests."""
    global DOCUMENT_TYPES, PROFILE_FOR_TYPE, TYPE_FOR_PROFILE, TYPE_LABELS
    templates = load_templates(templates_dir)
    DOCUMENT_TYPES = _types_of(templates)
    PROFILE_FOR_TYPE = {t["type"]: t["profile"] for t in templates if t["profile"]}
    TYPE_FOR_PROFILE = _type_for_profile(templates)
    TYPE_LABELS = {t["type"]: t["label"] for t in templates}
    return templates


# ---------------------------------------------------------------- signals

def _scholarly_headings(pdf, page_no):
    found = []
    for line in pdf.page_text(page_no).splitlines():
        line = line.strip()
        if SCHOLARLY_HEADING.match(line):
            found.append({"page": page_no, "text": line})
    return found


def _band_text(pdf, page_no, band):
    height = pdf.height(page_no)
    chars = tm._chars(pdf, page_no)
    if band == "header":
        band_chars = tm._band_chars(chars, height * (1 - tm.FOLIO_BAND_FRACTION), height)
    else:
        band_chars = tm._band_chars(chars, 0.0, height * tm.FOLIO_BAND_FRACTION)
    return " ".join(tm._line_text(band_chars).split())


def _manual_identifiers(pdf, page_no):
    found = []
    for band in ("header", "footer"):
        text = _band_text(pdf, page_no, band)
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


def _running_folios(pdf):
    """The same header-band text, or the same footer-band text, on more than one page.

    Changing page numbers are different texts, so they do not count. A line on a
    single page is not repeating. This is not technical_manual.detect_folios, which
    treats a one-page header as confirmed and treats changing short footers as a
    running footer (that rule is for stripping folios during extraction, not for type).
    """
    headers, footers = {}, {}
    for page_no in range(1, len(pdf.doc) + 1):
        header, footer = _band_text(pdf, page_no, "header"), _band_text(pdf, page_no, "footer")
        if header:
            headers[page_no] = header
        if footer:
            footers[page_no] = footer
    found = []
    for band, hits in (("header", headers), ("footer", footers)):
        by_text = defaultdict(list)
        for page_no, text in hits.items():
            by_text[text].append(page_no)
        for text, pages in by_text.items():
            if len(pages) >= 2:
                found.extend({"page": page_no, "band": band, "text": text} for page_no in pages)
    return found


def collect_signals(pdf_path) -> dict:
    pdf = vc.Pdf(pdf_path)
    pages = len(pdf.doc)
    signals = {"pages": pages, "text_layer_pages": 0, "scholarly_headings": [],
               "manual_identifiers": [], "form_fields": [], "running_folios": []}
    for page_no in range(1, pages + 1):
        if pdf.page_text(page_no).strip():
            signals["text_layer_pages"] += 1
        signals["scholarly_headings"] += _scholarly_headings(pdf, page_no)
        signals["manual_identifiers"] += _manual_identifiers(pdf, page_no)
        signals["form_fields"] += _form_fields(pdf, page_no)
    signals["running_folios"] = _running_folios(pdf)
    return signals


def _signal_present(name, signals) -> bool:
    keys = {"scholarly_heading": "scholarly_headings", "manual_identifier": "manual_identifiers",
            "running_folio": "running_folios", "form_field": "form_fields"}
    if name not in keys:
        raise DocumentTypeError(f"unknown signal {name!r}")
    return bool(signals[keys[name]])


def _required_satisfied(tmpl, signals) -> bool:
    flags = [_signal_present(name, signals) for name in tmpl["required_signals"]]
    if tmpl["required_match"] == "all":
        return bool(flags) and all(flags)
    return any(flags)


def _has_conflict(tmpl, signals) -> bool:
    return any(_signal_present(name, signals) for name in tmpl["conflicting_signals"])


def _match_templates(templates, signals):
    matched, conflicts = [], []
    for tmpl in templates:
        if not tmpl["auto_accept"]:
            continue
        if not _required_satisfied(tmpl, signals):
            continue
        if _has_conflict(tmpl, signals):
            conflicts.append(tmpl["type"])
        else:
            matched.append(tmpl["type"])
    return matched, conflicts


# ---------------------------------------------------------------- question

def build_question(reasons, templates=None) -> str:
    templates = templates if templates is not None else load_templates()
    lines = [f"{QUESTION_HEAD} 3Pass will not guess.", "",
             "The primary human answer for a type that has a profile is --profile (no reviewer). "
             "--document-type remains valid and needs --reviewer.", ""]
    for tmpl in templates:
        if tmpl["profile"]:
            answer = (f"--profile {tmpl['profile']} "
                      f"(or --document-type {tmpl['type']} --reviewer NAME)")
        else:
            answer = f"--document-type {tmpl['type']} --reviewer NAME"
        lines.append(f"- {tmpl['label']}: {answer}")
    lines.append("- Hold for a named reviewer: do nothing; extraction stays held.")
    lines += ["", "Why 3Pass is unsure: " + "; ".join(reasons) + ".",
              "A reviewer name (--reviewer) is required with --document-type. Extraction waits."]
    return "\n".join(lines)


# ---------------------------------------------------------------- detection and answers

def detect_document_type(pdf_path, templates_dir=None) -> dict:
    try:
        templates = load_templates(templates_dir)
        signals = collect_signals(pdf_path)
    except DocumentTypeError:
        raise
    except Exception as exc:
        raise DocumentTypeError(f"document type detection failed: {exc}") from exc
    matched, conflicts = _match_templates(templates, signals)
    profiles = _profile_for(templates)
    if len(matched) == 1 and not conflicts:
        doc_type = matched[0]
        return {"type": doc_type, "status": "accepted", "profile": profiles.get(doc_type),
                "signals": signals, "conflicts": [], "reasons": [], "question": None}
    if matched and not conflicts:
        reasons = [f"required signals for more than one type are present: {', '.join(matched)}"]
        named = matched
    elif conflicts:
        named = list(dict.fromkeys(conflicts + matched))
        reasons = [f"required signals for more than one type are present: {', '.join(named)}"]
    else:
        named = []
        looked = []
        for tmpl in templates:
            if tmpl["auto_accept"]:
                looked.extend(tmpl["required_signals"])
        unique = list(dict.fromkeys(looked))
        reasons = ["no required signal for any document type was found "
                   "(looked for " + ", ".join(unique).replace("_", " ") + ")"]
        if signals["text_layer_pages"] == 0:
            reasons.append("no page has a text layer")
    return {"type": None, "status": "abstained", "profile": None, "signals": signals,
            "conflicts": named, "reasons": reasons, "question": build_question(reasons, templates)}


def _human_record(doc_type, reviewer, answered_with, templates=None) -> dict:
    templates = templates if templates is not None else load_templates()
    return {"type": doc_type, "status": "human_set", "profile": _profile_for(templates).get(doc_type),
            "signals": None, "conflicts": [], "reasons": [], "question": None,
            "answered_with": answered_with, "reviewer": reviewer,
            "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def resolve_document_type(pdf_path, profile=None, document_type=None, reviewer=None,
                          templates_dir=None) -> dict:
    """A human answer if one was given, else the detection record.

    --profile is the primary human answer for a type that has a profile; it does
    not need a reviewer. --document-type remains valid and requires a reviewer."""
    templates = load_templates(templates_dir)
    types = _types_of(templates)
    profiles = _type_for_profile(templates)
    reviewer = (reviewer or "").strip() or None
    if document_type is not None:
        if document_type not in types:
            raise DocumentTypeError(f"unknown document type {document_type!r}; choose one of "
                                    + ", ".join(types))
        if reviewer is None:
            raise DocumentTypeError("--document-type needs a named reviewer (--reviewer)")
        expected = _profile_for(templates).get(document_type)
        if profile is not None and expected != profile:
            raise DocumentTypeError(f"--profile {profile} conflicts with --document-type {document_type}")
        return _human_record(document_type, reviewer, "--document-type", templates)
    if profile is not None:
        if profile not in profiles:
            raise DocumentTypeError(f"unknown profile {profile!r}; choose one of " + ", ".join(profiles))
        return _human_record(profiles[profile], reviewer, "--profile", templates)
    return detect_document_type(pdf_path, templates_dir=templates_dir)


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


refresh_from_templates()
