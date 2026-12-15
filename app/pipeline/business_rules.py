from dataclasses import dataclass

import re

from app.config import settings
from app.core.constants import CRITICAL_HEADER_STRING_FIELDS, WARNING_HEADER_FIELDS
from app.pipeline.grounding import parse_date
from app.pipeline.india import GSTIN_RE, IRN_RE, normalize_gstin, normalize_irn, resolve_state, swapped_gstins
from app.pipeline.qr import EInvoiceQr, qr_mismatches
from app.pipeline.to_response import normalize_country, normalize_document_type, normalize_tax_type
from app.schemas.invoice_schema import InvoiceExtraction

_ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_CURRENCY_SYMBOL_OK = {"£", "€", "$", "₹"}  # normalized to ISO in to_response.py


@dataclass
class RuleViolation:
    field: str
    reason: str
    severity: str  # "warning" | "critical"
    detail: str = ""


def check_mandatory_fields(extraction: InvoiceExtraction) -> list[RuleViolation]:
    violations: list[RuleViolation] = []
    header = extraction.invoice_header.model_dump()

    for field_name in CRITICAL_HEADER_STRING_FIELDS:
        if not header.get(field_name):
            violations.append(RuleViolation(f"invoice_header.{field_name}", "missing_mandatory", "critical"))

    for field_name in WARNING_HEADER_FIELDS:
        if field_name == "vendor_country" and normalize_country(header.get("vendor_country"), header.get("vendor_tax_id")):
            continue  # derived from the VAT/GST number in to_response.py
        if not header.get(field_name):
            violations.append(RuleViolation(f"invoice_header.{field_name}", "missing_should_have", "warning"))

    return violations


def check_contract_values(extraction: InvoiceExtraction) -> list[RuleViolation]:
    """Format rules of the SAP contract: ISO date, ISO currency, document_type enumeration,
    numeric po_number, tax_details consistency, document_count_estimate."""
    violations: list[RuleViolation] = []
    header = extraction.invoice_header

    if header.invoice_date and parse_date(header.invoice_date) is None:
        violations.append(RuleViolation("invoice_header.invoice_date", "unparseable_date", "critical", header.invoice_date))
    for name in ("due_date", "invoice_period_from", "invoice_period_to"):
        value = getattr(header, name)
        if value and parse_date(value) is None:
            violations.append(RuleViolation(f"invoice_header.{name}", "unparseable_date", "warning", value))

    cur = (header.currency or "").strip().upper()
    if cur and not _ISO_CURRENCY_RE.match(cur) and cur not in _CURRENCY_SYMBOL_OK:
        violations.append(RuleViolation("invoice_header.currency", "not_iso_currency", "warning", cur))

    if normalize_document_type(header.document_type, header.total_amount) == "OTHER":
        violations.append(RuleViolation("invoice_header.document_type", "unknown_document_type", "warning", header.document_type))

    if header.po_number and not re.search(r"\d{4,}", header.po_number):
        violations.append(RuleViolation("invoice_header.po_number", "po_number_format", "warning", header.po_number))

    if extraction.tax_details:
        # Tax under reverse charge is paid by us, it is not part of the invoice's tax_amount.
        tax_sum = sum(t.tax_amount or 0.0 for t in extraction.tax_details
                      if normalize_tax_type(t.tax_type) != "REVERSE_CHARGE")
        tolerance = max(settings.arithmetic_tolerance_abs, abs(header.tax_amount) * settings.arithmetic_tolerance_rel)
        if abs(tax_sum - header.tax_amount) > tolerance:
            violations.append(
                RuleViolation("tax_details", "tax_details_mismatch", "warning",
                              f"sum(tax_details.tax_amount)={tax_sum:.2f} != tax_amount({header.tax_amount})")
            )

    if (extraction.document_count_estimate or 1) > 1:
        violations.append(
            RuleViolation("_document", "multiple_invoices_in_file", "warning",
                          f"document_count_estimate={extraction.document_count_estimate}")
        )
    return violations


def check_arithmetic(extraction: InvoiceExtraction) -> list[RuleViolation]:
    header = extraction.invoice_header
    tcs, round_off = header.tcs_amount or 0.0, header.round_off or 0.0     # India only
    expected_total = header.subtotal + header.tax_amount + tcs + round_off
    tolerance = max(
        settings.arithmetic_tolerance_abs,
        abs(header.total_amount) * settings.arithmetic_tolerance_rel,
    )
    if abs(expected_total - header.total_amount) > tolerance:
        return [
            RuleViolation(
                "invoice_header.total_amount",
                "arithmetic_mismatch",
                "warning",
                detail=(
                    f"subtotal({header.subtotal}) + tax_amount({header.tax_amount}) "
                    + (f"+ tcs_amount({tcs}) " if tcs else "") + (f"+ round_off({round_off}) " if round_off else "")
                    + f"!= total_amount({header.total_amount})"
                ),
            )
        ]
    return []


def check_line_items(extraction: InvoiceExtraction) -> list[RuleViolation]:
    violations: list[RuleViolation] = []
    if not extraction.line_items:
        return [RuleViolation("line_items", "empty_line_items", "critical")]

    for idx, item in enumerate(extraction.line_items):
        if not item.description:
            violations.append(RuleViolation(f"line_items[{idx}].description", "missing_mandatory", "critical"))
        if item.amount is None:
            violations.append(RuleViolation(f"line_items[{idx}].amount", "missing_mandatory", "critical"))
    return violations


def check_line_total(extraction: InvoiceExtraction) -> list[RuleViolation]:
    """The line amounts SAP receives (always positive, see to_response.py) must add up to the
    subtotal. Catches the LLM listing a breakdown table as well as / instead of the billed
    lines (e.g. CHEP's per-charge "PRODUCT PRICES" pages next to the per-product SUMMARY), and
    credit/return rows whose sign the contract cannot carry."""
    header = extraction.invoice_header
    if not extraction.line_items or not header.subtotal:
        return []
    line_sum = sum(abs(item.amount or 0.0) for item in extraction.line_items)
    tolerance = max(settings.arithmetic_tolerance_abs, abs(header.subtotal) * settings.arithmetic_tolerance_rel)
    if abs(line_sum - abs(header.subtotal)) > tolerance:
        return [
            RuleViolation(
                "line_items",
                "line_total_mismatch",
                "critical",
                f"sum(line_items.amount)={line_sum:.2f} != subtotal({header.subtotal}) "
                f"over {len(extraction.line_items)} lines",
            )
        ]
    return []


def check_india_values(extraction: InvoiceExtraction, einvoice_qr: EInvoiceQr | None,
                       blocks: list[tuple[str, list[str]]]) -> list[RuleViolation]:
    """Formats of the India GST codes, and the printed invoice against its signed e-invoice QR
    code (a QR copied from another invoice, or a misread number / amount). blocks: where each
    GSTIN is printed (india.gstin_blocks), to catch the vendor's and the buyer's swapped."""
    violations: list[RuleViolation] = []
    header = extraction.invoice_header
    for name in ("vendor_gstin", "buyer_gstin", "ship_to_gstin"):
        value = normalize_gstin(getattr(header, name))
        if value and not GSTIN_RE.match(value):
            violations.append(RuleViolation(f"invoice_header.{name}", "gstin_format", "warning", value))
    swapped = swapped_gstins(header, blocks)
    if swapped:
        violations.append(
            RuleViolation("invoice_header.vendor_tax_id", "gstin_party_mismatch", "critical", "; ".join(swapped)))
    irn = normalize_irn(header.irn)
    if irn and not IRN_RE.match(irn) and einvoice_qr is None:      # with a QR its IRN is used
        violations.append(RuleViolation("invoice_header.irn", "irn_format", "warning", irn))
    if header.place_of_supply and resolve_state(header.place_of_supply)[0] is None:
        violations.append(
            RuleViolation("invoice_header.place_of_supply", "unknown_state", "warning", header.place_of_supply))
    if einvoice_qr is not None:
        mismatches = qr_mismatches(header, einvoice_qr)
        if mismatches:
            violations.append(
                RuleViolation("invoice_header.qr_payload", "einvoice_qr_mismatch", "critical", "; ".join(mismatches)))
    return violations


def run_business_rules(extraction: InvoiceExtraction, einvoice_qr: EInvoiceQr | None = None,
                       gstin_blocks: list[tuple[str, list[str]]] | None = None) -> list[RuleViolation]:
    return [
        *check_mandatory_fields(extraction),
        *check_contract_values(extraction),
        *check_arithmetic(extraction),
        *check_line_items(extraction),
        *check_line_total(extraction),
        *check_india_values(extraction, einvoice_qr, gstin_blocks or []),
    ]
