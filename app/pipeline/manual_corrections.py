"""Manual corrections: header values a person has checked on one known document that
extraction can't read - e.g. the decorative printed "2" of a cash memo number, which neither
OCR nor the image model sees.

They live in settings.manual_corrections_file (JSON, read on every run, so an edit needs no
restart):

    [
      {
        "note": "why - shown in the result's flag",
        "match": {"vendor_name": "RAMDEV MEDICAL", "invoice_number": "469", "invoice_date": "2026-12-03"},
        "set": {"invoice_number": "2469"}
      }
    ]

`match` holds invoice_header values as extracted (text compared ignoring case and spaces,
numbers within 0.005) and/or "pdf_sha256" (that exact file); every key must match. `set` holds
the invoice_header values to use instead. A corrected value is never hidden: it gets the info
flag `manual_correction` (old -> new value, and the note) and grounding match_type "manual".
"""
import json
import re
from pathlib import Path

from app.config import settings
from app.logging_conf import get_logger
from app.pipeline.business_rules import RuleViolation
from app.pipeline.grounding import FieldGroundingResult
from app.schemas.invoice_schema import InvoiceExtraction, InvoiceHeader

logger = get_logger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _corrections_path() -> Path | None:
    if not settings.manual_corrections_file:
        return None
    path = Path(settings.manual_corrections_file)
    return path if path.is_absolute() else PROJECT_ROOT / path


def load_corrections() -> list[dict]:
    path = _corrections_path()
    if path is None or not path.is_file():
        return []
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.error("manual_corrections_unreadable", path=str(path), error=str(exc))
        return []
    if not isinstance(entries, list):
        logger.error("manual_corrections_unreadable", path=str(path), error="expected a JSON list")
        return []
    return [e for e in entries if isinstance(e, dict) and isinstance(e.get("match"), dict) and isinstance(e.get("set"), dict)]


def _same(expected, actual) -> bool:
    if actual is None:
        return expected is None
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        try:
            return abs(float(actual) - float(expected)) <= 0.005
        except (TypeError, ValueError):
            return False
    return re.sub(r"\s+", "", str(expected)).lower() == re.sub(r"\s+", "", str(actual)).lower()


def _matches(match: dict, header: InvoiceHeader, pdf_sha256: str) -> bool:
    if not match:
        return False   # an empty match would correct every document
    for key, expected in match.items():
        if key == "pdf_sha256":
            if str(expected).lower() != pdf_sha256.lower():
                return False
        elif key not in InvoiceHeader.model_fields or not _same(expected, getattr(header, key)):
            return False
    return True


def apply_corrections(
    extraction: InvoiceExtraction, pdf_sha256: str, grounding_results: list[FieldGroundingResult], log=None
) -> list[RuleViolation]:
    """Changes `extraction` and `grounding_results` in place; returns the info flags."""
    log = log or logger
    header = extraction.invoice_header
    flags: list[RuleViolation] = []
    for entry in load_corrections():
        if not _matches(entry["match"], header, pdf_sha256):
            continue
        note = str(entry.get("note") or "").strip()
        for name, value in entry["set"].items():
            if name not in InvoiceHeader.model_fields:
                log.warning("manual_correction_unknown_field", field=name)
                continue
            old = getattr(header, name)
            setattr(header, name, value)
            path = f"invoice_header.{name}"
            grounding_results[:] = [r for r in grounding_results if r.field_path != path]
            grounding_results.append(FieldGroundingResult(path, value, True, "manual", 100.0))
            detail = f"{old!r} -> {value!r}" + (f": {note}" if note else "")
            flags.append(RuleViolation(path, "manual_correction", "info", detail))
            log.info("manual_correction_applied", field=path, old=old, new=value)
    return flags
