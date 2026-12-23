import re
from dataclasses import dataclass
from datetime import datetime
from rapidfuzz import fuzz
from app.config import settings
from app.core.constants import INFERRED_FIELDS, SAP_MANAGED_LINE_FIELDS
from app.pipeline.india import GST_KINDS, compact
from app.schemas.invoice_schema import InvoiceExtraction

NUMERIC_FIELDS = {"subtotal", "tax_amount", "tax_percent", "total_amount", "quantity", "unit_price", "amount",
                  "tax_rate", "taxable_amount",
                  # India GST
                  "cgst_amount", "sgst_amount", "igst_amount", "cess_amount", "tcs_amount", "round_off",
                  "gst_rate", "cgst_rate", "sgst_rate", "igst_rate", "cess_rate"}
DATE_FIELDS = {"invoice_date", "due_date", "invoice_period_from", "invoice_period_to", "ack_date"}
# Codes that must be on the document character by character - no fuzzy match (one wrong
# character is another company) - but whose printed / OCR'd spacing doesn't matter.
CODE_FIELDS = {"vendor_gstin", "buyer_gstin", "ship_to_gstin", "hsn_code", "ack_no", "vendor_ifsc"}
# Line-item / PO-item fields that are references to other parts of the same output, not text
# that must appear verbatim on the document.
_STRUCTURAL_FIELDS = {"invoice_line_no", "unit"}

_DATE_FORMATS = [
    "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%m/%d/%Y", "%Y/%m/%d", "%Y.%m.%d",
    "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%d-%b-%Y", "%d-%b-%y", "%d/%m/%y", "%d.%m.%y",
    "%d %b %y", "%d%b%Y", "%Y%m%d",
]
_NULL_TEXTS = {"null", "none", "n/a", "na", "-", "--", "nil", "not available", "not applicable"}
_NUMBER_TOKEN_RE = re.compile(r"[-+]?\d[\d,\.]*\d|\d")
_NUMBER_CLEAN_RE = re.compile(r"[^0-9.\-]")


@dataclass
class FieldGroundingResult:
    field_path: str
    value: object
    grounded: bool
    match_type: str  # "exact" | "fuzzy" | "numeric" | "date" | "derived" | "inferred" | "skipped" | "ungrounded" | "unexpected_sap_field"
    score: float


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip().lower())


def _normalize_number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _extract_number_candidates(source_text: str) -> set[str]:
    candidates: set[str] = set()
    for match in _NUMBER_TOKEN_RE.findall(source_text):
        cleaned = _NUMBER_CLEAN_RE.sub("", match.replace(",", ""))
        if not cleaned or cleaned == "-":
            continue
        try:
            candidates.add(_normalize_number(float(cleaned)))
        except ValueError:
            continue
    return candidates


def _check_numeric_field(value: float, number_candidates: set[str]) -> bool:
    return _normalize_number(value) in number_candidates


def parse_date(value: str) -> datetime | None:
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value.strip(), fmt)
        except ValueError:
            continue
    return None


def _check_date_field(value: str, source_text_normalized: str) -> tuple[bool, str, float]:
    parsed = parse_date(value)
    if parsed is None:
        return _check_text_field(value, source_text_normalized)
    candidates = {
        parsed.strftime("%Y-%m-%d"), parsed.strftime("%d/%m/%Y"), parsed.strftime("%d-%m-%Y"),
        parsed.strftime("%d.%m.%Y"), parsed.strftime("%m/%d/%Y"),
        parsed.strftime("%d %b %Y"), parsed.strftime("%d %B %Y"),
        # two-digit years as printed by e.g. DHL ("06-07-26")
        parsed.strftime("%d-%m-%y"), parsed.strftime("%d/%m/%y"), parsed.strftime("%d.%m.%y"),
        parsed.strftime("%d %b %y"),
    }
    for candidate in candidates:
        if candidate.lower() in source_text_normalized:
            return True, "date", 100.0
    # Day and month without leading zeros, as written by hand or printed on Indian forms
    # ("3/12/26", "1-7-2015"). Matched as whole numbers, so 3/12/26 is not found in 13/12/26.
    for separator in "/-.":
        for year in (str(parsed.year), parsed.strftime("%y")):
            unpadded = f"{parsed.day}{separator}{parsed.month}{separator}{year}"
            if re.search(rf"(?<!\d){re.escape(unpadded)}(?!\d)", source_text_normalized):
                return True, "date", 100.0
    return False, "ungrounded", 0.0


def _check_text_field(value: str, source_text_normalized: str) -> tuple[bool, str, float]:
    normalized_value = _normalize_text(value)
    if not normalized_value:
        return True, "skipped", 1.0
    if normalized_value in source_text_normalized:
        return True, "exact", 100.0
    score = fuzz.partial_ratio(normalized_value, source_text_normalized)
    if score >= settings.grounding_fuzzy_threshold:
        return True, "fuzzy", score
    return False, "ungrounded", score


def _ground_field(
    field_name: str, value: object, source_text_normalized: str, number_candidates: set[str]
) -> tuple[bool, str, float] | None:
    if value in (None, "") or (isinstance(value, str) and value.strip().lower() in _NULL_TEXTS):
        return None
    if field_name in INFERRED_FIELDS:
        return True, "inferred", 0.0
    if field_name in NUMERIC_FIELDS:
        grounded = _check_numeric_field(float(value), number_candidates)  # type: ignore[arg-type]
        if not grounded and field_name == "round_off":      # printed "(-) 0.40" / "0.40-"
            grounded = _check_numeric_field(abs(float(value)), number_candidates)  # type: ignore[arg-type]
        return grounded, "numeric", 100.0 if grounded else 0.0
    if field_name in DATE_FIELDS:
        return _check_date_field(str(value), source_text_normalized)
    if field_name in CODE_FIELDS:
        found = compact(str(value)).lower() in compact(source_text_normalized)
        return found, "exact" if found else "ungrounded", 100.0 if found else 0.0
    return _check_text_field(str(value), source_text_normalized)


def _accept_gst_sums(extraction: InvoiceExtraction, results: list[FieldGroundingResult]) -> None:
    """Indian invoices print CGST 9% + SGST 9% but often neither the 18% nor the total tax. Such a
    value counts as grounded ("derived") when it is the sum of parts that are on the document;
    so does the 0 tax of a reverse-charge invoice, where no tax is printed at all."""
    by_path = {r.field_path: r for r in results}

    def verified(path: str, value: float | None) -> float:
        result = by_path.get(path)
        return value if value and result is not None and result.grounded else 0.0

    def accept(path: str, *sums: float) -> None:
        result = by_path.get(path)
        if result is None or result.grounded:
            return
        value = float(result.value)  # type: ignore[arg-type]
        if any(total and abs(total - value) <= 0.02 for total in sums) or (value == 0 and header.reverse_charge):
            result.grounded, result.match_type, result.score = True, "derived", 100.0

    header = extraction.invoice_header
    header_tax = sum(verified(f"invoice_header.{k}_amount", getattr(header, f"{k}_amount")) for k in GST_KINDS)
    # One combined rate only: with several GST rates on the invoice there is no single one.
    rates: dict[str, set[float]] = {}
    for idx, tax in enumerate(extraction.tax_details):
        if tax.tax_type.strip().upper() in ("CGST", "SGST", "UTGST", "IGST"):
            rates.setdefault(tax.tax_type.strip().upper(), set()).add(verified(f"tax_details[{idx}].tax_rate", tax.tax_rate))
    header_rate = sum(min(r) for r in rates.values()) if rates and all(len(r) == 1 for r in rates.values()) else 0.0

    accept("invoice_header.tax_amount", header_tax)
    accept("invoice_header.tax_percent", header_rate)
    for idx, tax in enumerate(extraction.tax_details):
        if tax.tax_type.strip().upper() == "REVERSE_CHARGE":
            accept(f"tax_details[{idx}].tax_rate")
            accept(f"tax_details[{idx}].tax_amount")
    only_line = len(extraction.line_items) == 1
    for idx, item in enumerate(extraction.line_items):
        path = f"line_items[{idx}]."
        line_rate = sum(verified(f"{path}{k}_rate", getattr(item, f"{k}_rate")) for k in ("cgst", "sgst", "igst"))
        line_tax = sum(verified(f"{path}{k}_amount", getattr(item, f"{k}_amount")) for k in GST_KINDS)
        for name in ("gst_rate", "tax_percent"):
            accept(path + name, line_rate, header_rate)
        accept(path + "tax_amount", line_tax, header_tax if only_line else 0.0)


def ground_extraction(extraction: InvoiceExtraction, source_text: str) -> list[FieldGroundingResult]:
    """Core anti-hallucination check: every field the LLM populated is re-verified against
    the actual OCR'd/digital source text. Nothing the LLM asserts is trusted just because
    it parsed as valid JSON."""
    results: list[FieldGroundingResult] = []
    source_text_normalized = _normalize_text(source_text)
    number_candidates = _extract_number_candidates(source_text)

    for field_name, value in extraction.invoice_header.model_dump().items():
        outcome = _ground_field(field_name, value, source_text_normalized, number_candidates)
        if outcome is None:
            continue
        grounded, match_type, score = outcome
        results.append(FieldGroundingResult(f"invoice_header.{field_name}", value, grounded, match_type, score))

    for idx, item in enumerate(extraction.line_items):
        for field_name, value in item.model_dump().items():
            path = f"line_items[{idx}].{field_name}"
            if field_name in SAP_MANAGED_LINE_FIELDS:
                if value is not None:
                    # The LLM was explicitly told these must always be null - a non-null
                    # value here is itself a strong hallucination/instruction-following signal.
                    results.append(FieldGroundingResult(path, value, False, "unexpected_sap_field", 0.0))
                continue
            if field_name in _STRUCTURAL_FIELDS:
                continue
            outcome = _ground_field(field_name, value, source_text_normalized, number_candidates)
            if outcome is None:
                continue
            grounded, match_type, score = outcome
            results.append(FieldGroundingResult(path, value, grounded, match_type, score))

    # tax_details[] and purchase_order_items[] (SAP contract): amounts and PO numbers must
    # also be visible on the document.
    for idx, tax in enumerate(extraction.tax_details):
        for field_name in ("tax_rate", "tax_amount", "taxable_amount"):
            value = getattr(tax, field_name)
            outcome = _ground_field(field_name, value, source_text_normalized, number_candidates)
            if outcome is None:
                continue
            grounded, match_type, score = outcome
            results.append(FieldGroundingResult(f"tax_details[{idx}].{field_name}", value, grounded, match_type, score))
    for idx, po in enumerate(extraction.purchase_order_items):
        for field_name in ("po_number", "po_item", "amount"):
            value = getattr(po, field_name)
            if field_name in _STRUCTURAL_FIELDS:
                continue
            outcome = _ground_field(field_name, value, source_text_normalized, number_candidates)
            if outcome is None:
                continue
            grounded, match_type, score = outcome
            results.append(FieldGroundingResult(f"purchase_order_items[{idx}].{field_name}", value, grounded, match_type, score))

    _accept_gst_sums(extraction, results)
    return results
