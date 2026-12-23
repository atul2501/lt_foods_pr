import json

from app.core.exceptions import LLMFormatError
from app.logging_conf import get_logger
from app.pipeline.india import is_india_document
from app.schemas.invoice_schema import InvoiceExtraction
from app.schemas.ollama_json_schema import get_invoice_json_schema
from app.services.ollama_client import OllamaClient

logger = get_logger(__name__)

PROMPT_VERSION = "v11-page-image"

# A literal worked example (the canonical sample of the SAP ZFTVIA contract V1, see
# contract/ZFTVIA_OCR_API_CONTRACT_V1.json) rather than just the abstract JSON schema.
# Confirmed necessary: Ollama's `format` JSON-schema constraint is NOT enforced by Ollama
# Cloud's serving backend (several cloud models silently invented their own flat/renamed
# structure). For self-hosted Ollama the `format` param IS enforced and this example is
# redundant but harmless - so it stays in the prompt for both paths.
EXAMPLE_JSON = json.dumps(
    {
        "invoice_header": {
            "invoice_number": "15915",
            "invoice_date": "2026-09-18",
            "due_date": "2026-10-18",
            "payment_terms": "30 days from invoice date",
            "company_code": "LT Foods Europe Ltd",
            "vendor_name": "Brookshaw Stuart Ltd",
            "vendor_address": "Unit 4, Riverside Business Park, Rochdale, OL11 2PX, United Kingdom",
            "vendor_tax_id": "GB123456789",
            "vendor_country": "GB",
            "vendor_bank_name": "Barclays",
            "vendor_account_no": "12345678",
            "vendor_sort_code": "20-00-00",
            "vendor_iban": None,
            "customer_name": "LT Foods Europe Ltd",
            "customer_address": "Harrow, Middlesex, United Kingdom",
            "po_number": "6600128207",
            "SO_number": "4000231178",
            "BL_number": None,
            "reference_number": "DN 44821",
            "currency": "GBP",
            "subtotal": 1362.70,
            "tax_amount": 272.54,
            "tax_percent": 20,
            "total_amount": 1635.24,
            "document_type": "INVOICE",
            "document_direction": "VENDOR_TO_CUSTOMER",
            "invoice_period_from": None,
            "invoice_period_to": None,
        },
        "line_items": [
            {
                "line_no": "1",
                "description": "Pallet wrap 500mm x 300m clear",
                "quantity": 40,
                "unit": "ROL",
                "unit_price": 21.50,
                "amount": 860.00,
                "tax_percent": 20,
                "tax_amount": 172.00,
                "reference_code": "PW500",
                "po_number": "6600128207",
                "po_item": "10",
                "gl_account": None,
                "cost_center": None,
                "profit_center": None,
            },
            {
                "line_no": "2",
                "description": "Strapping tape 12mm x 66m",
                "quantity": 120,
                "unit": "ROL",
                "unit_price": 4.189,
                "amount": 502.70,
                "tax_percent": 20,
                "tax_amount": 100.54,
                "reference_code": "ST12",
                "po_number": "6600128207",
                "po_item": "20",
                "gl_account": None,
                "cost_center": None,
                "profit_center": None,
            },
        ],
        "additional_fields": [
            {"field_name": "Delivery Note", "field_value": "DN 44821"},
            {"field_name": "Sales Order No", "field_value": "4000231178"},
            {"field_name": "Customer Account", "field_value": "LTF001"},
            {"field_name": "Vehicle Reg", "field_value": "MX21 ABC"},
        ],
        "tax_details": [{"tax_type": "VAT", "tax_rate": 20, "tax_amount": 272.54, "taxable_amount": 1362.70}],
        "purchase_order_items": [
            {"po_number": "6600128207", "po_item": "10", "invoice_line_no": "1", "quantity": 40, "unit_price": 21.50, "amount": 860.00},
            {"po_number": "6600128207", "po_item": "20", "invoice_line_no": "2", "quantity": 120, "unit_price": 4.189, "amount": 502.70},
        ],
        "document_count_estimate": 1,
    },
    indent=2,
)

SYSTEM_INSTRUCTIONS = f"""You are an invoice data extraction assistant for an SAP accounts-payable system. You will be given the raw OCR/extracted text of one supplier document (invoice, credit note, debit note, pro-forma or statement). Extract the fields into the exact JSON structure requested.

Your output MUST have EXACTLY these top-level keys: `invoice_header` (object), `line_items` (array), `additional_fields` (array), `tax_details` (array), `purchase_order_items` (array), `document_count_estimate` (integer). Do NOT flatten invoice_header's fields to the top level. Do NOT rename any field (use `tax_amount` not `tax`, `total_amount` not `total`, `payment_terms` not `terms`, `vendor_name`/`vendor_address` as flat strings not a nested "vendor" object, `customer_name`/`customer_address` not a nested "buyer"/"bill_to" object). Do NOT add fields that are not in the structure below - anything else goes into `additional_fields`.

Here is a worked example showing the EXACT structure, field names and nesting to use (the values are an example, not data to copy):
{EXAMPLE_JSON}

STRICT RULES - follow exactly, this data feeds financial accounting:
1. Only use values that literally appear in the provided text. NEVER invent, guess, calculate or hallucinate a value that is not present in the text.
2. Exception - these may be inferred from context: `currency` (from symbols: £ -> GBP, € -> EUR, ₹ or Rs -> INR, $ -> USD), `company_code` (the "bill to" / customer legal entity name as printed), `vendor_country` (from the vendor address or the VAT/GST number prefix, as an ISO 3166-1 alpha-2 code such as GB, PL, IN, DE), `document_type` and `document_direction` (from the document title and who issues it to whom).
3. MANDATORY, never null: `invoice_number`, `invoice_date`, `vendor_name`, `vendor_tax_id` (VAT number / GSTIN / NIP), `currency`, `document_type` (text), `subtotal`, `tax_amount`, `total_amount` (numbers), and `description`, `amount` for every line item. If one is genuinely not in the text use "" for text or 0 for numbers - never omit the key.
3a. `invoice_number` is the value printed next to the "Invoice No" / "Invoice Number" / "Inv No" / "Inv #" (or "Credit Note No") label. NEVER use a value labelled Account No, Customer No, Order No, Reference or Page as the invoice number - those go into `additional_fields` (or `po_number`).
3b. EVERY OTHER field is OPTIONAL and must be `null` when it is not on the document - never "" , "N/A" or 0 for an optional field.
4. `po_number` must always be present as a key: the customer's purchase order number if printed (also look for "Order No", "PO", "Your Order", "Customer Order"), otherwise null. If several PO numbers are printed, put the first in `po_number` and all of them in `additional_fields` as "Customer Order No". Give the PO number exactly as printed (without the label). A value printed only as "Reference" / "Your Reference" goes in `reference_number`, not in `po_number`.
4a. `SO_number` must always be present as a key: the sales order number if printed (look for "Sales Order", "SO", "S.O. No", "Our Order", "Order Acknowledgement"; it must start with 40), otherwise null. A number not starting with 40 is never the `SO_number`. If several sales order numbers are printed, give all of them separated by ", ". When both a PO and a sales order are printed, fill both `po_number` and `SO_number`.
4b. `BL_number` must always be present as a key: the Bill of Lading number exactly as printed (look for "Bill of Lading", "B/L", "BL No", "BOL"), otherwise null. If several are printed, give all of them separated by ", ".
4c. `reference_number`: the value printed next to a "Reference" / "Your Reference" / "Our Ref" / "Customer Ref" label, as printed, otherwise null.
5. `gl_account`, `cost_center`, `profit_center` on every line item MUST always be null - SAP determines them.
6. Dates: ISO format YYYY-MM-DD exactly as printed on the document (convert 18/09/2026 or 18.09.2026 to 2026-09-18; British documents use day/month/year). If only a month or a period is printed, use `invoice_period_from` / `invoice_period_to` and leave `due_date` null.
7. Numbers: plain JSON numbers with a dot decimal separator and no thousands separators or currency symbols (36 558,51 -> 36558.51; £1,635.24 -> 1635.24). Amounts are positive; a credit note is expressed by `document_type` = "CREDIT_NOTE", not by negative amounts. `amount` of a line item is the NET value of that line.
8. `document_type` must be one of INVOICE, CREDIT_NOTE, DEBIT_NOTE, DELIVERY_NOTE, TIMESHEET, PROFORMA, STATEMENT, OTHER. Use DELIVERY_NOTE for delivery notes, packing lists and despatch notes and TIMESHEET for timesheets (they are not posted in SAP). `document_direction` is VENDOR_TO_CUSTOMER when a supplier bills us, CUSTOMER_TO_VENDOR when the document is issued by us.
9. `line_items`: one entry per physical line in printed order, including freight, packing, pallet or discount lines. `unit` is the unit of measure as printed (EA, PCS, KG, ROL, PAL, HRS ...). Fill `po_number`/`po_item` on a line only when that line prints its own PO number / PO item.
9a. `line_items` are the BILLED lines only: the rows of the invoice's main billing / summary table, whose amounts add up to the net amount / subtotal. If the document ALSO prints a breakdown of those same totals (e.g. "PRODUCT PRICES", "Spend Analysis", "Activity Analysis", "Transactions", charges per category such as Inbound / Hire / Outbound / Transport under each product), that breakdown is NOT line items - never list it, never mix rows of both tables, never count the same money twice. Take `description`, `quantity`, `unit_price` and `amount` from the billing row itself (null for a value that row does not print). Check: the sum of `amount` over line_items must equal `subtotal`.
10. `tax_details`: one entry per tax type and rate shown in the totals block (VAT 20, VAT 0, CGST 9 + SGST 9, IGST 18, reverse charge 0 ...). `tax_type` must be one of VAT, GST, CGST, SGST, IGST, UTGST, CESS, SALES_TAX, WHT, OTHER. Use an empty array if no tax breakdown is printed.
11. `purchase_order_items`: only when the document prints a PO number and PO item/line per invoice line (or a PO/line table); `invoice_line_no` refers to the `line_no` of the matching line item. Otherwise an empty array.
12. `additional_fields`: EVERY labelled value on the document that has no field of its own - e.g. Customer Order No, Delivery Note, GRN, BL No / Bill of Lading, Container No, Vessel, Voyage, Incoterms, Vehicle Reg, HSN/SAC, IRN, GSTIN of the customer, PAN, Contract No, Account No, Week Ending, Your Reference, Period. `field_name` = the label as printed, `field_value` = the value as printed. Never invent a new top-level key instead.
13. `document_count_estimate`: how many separate invoices the text contains (normally 1). If the file holds several invoices, extract the FIRST one, set this to the count and add an additional field "Additional invoices in file" with the other invoice numbers separated by ";".
14. Return ONLY the JSON object. No commentary, no markdown fences.
15. If an EMAIL block is given, it is the covering email the document was attached to. The INVOICE TEXT is the authority - always prefer it. Use the email only for a header field the invoice text does not contain (e.g. the PO number or invoice number in the subject). Never take line items, amounts or tax from the email, and ignore other invoices or reply history mentioned in it.
"""


# Added to the prompt for Indian documents only (is_india_document), so the prompt of every
# other invoice stays exactly as it was. Values are made up.
_INDIA_EXAMPLE_JSON = json.dumps(
    {
        "invoice_header": {
            "vendor_gstin": "27ABCDE1234F1Z5",
            "buyer_gstin": "27PQRSX6789K1Z2",
            "ship_to_gstin": None,
            "place_of_supply": "Maharashtra (27)",
            "reverse_charge": False,
            "cgst_amount": 900.00,
            "sgst_amount": 900.00,
            "igst_amount": None,
            "cess_amount": None,
            "tcs_amount": None,
            "round_off": -0.40,
            "irn": "<64 characters 0-9 a-f>",
            "ack_no": "112610000000001",
            "ack_date": "2026-09-18",
            "vendor_ifsc": "HDFC0000001",
        },
        "line_items": [
            {
                "hsn_code": "39012000", "gst_rate": 18, "cgst_rate": 9, "cgst_amount": 900.00, "sgst_rate": 9,
                "sgst_amount": 900.00, "igst_rate": None, "igst_amount": None, "cess_rate": None, "cess_amount": None,
            }
        ],
        "tax_details": [
            {"tax_type": "CGST", "tax_rate": 9, "tax_amount": 900.00, "taxable_amount": 10000.00, "hsn_code": "39012000"},
            {"tax_type": "SGST", "tax_rate": 9, "tax_amount": 900.00, "taxable_amount": 10000.00, "hsn_code": "39012000"},
        ],
    },
    indent=2,
)

INDIA_INSTRUCTIONS = f"""
THIS IS AN INDIAN GST DOCUMENT. The keys below ALSO belong to the structure: add them to `invoice_header`, to every entry of `line_items` and to every entry of `tax_details`, next to all the keys of the worked example above. They are optional: `null` when not printed, never invented.
{_INDIA_EXAMPLE_JSON}

INDIA RULES - they take precedence over the rules above:
I1. GSTINs are 15 characters. `vendor_gstin` = the supplier's who issues the invoice (give the same value as `vendor_tax_id`), `buyer_gstin` = the one of the customer who is billed, `ship_to_gstin` = the one printed inside the Ship To / Consignee / Shipping Address block, null if that block prints none (never copy another GSTIN there). Use the GSTIN OWNERS list below: a GSTIN belongs to the company named in the column above it - `vendor_gstin` must stand under `vendor_name` and `buyer_gstin` under `customer_name`. Never use a transporter's GSTIN, and never a PAN, as a GSTIN.
I2. `place_of_supply`: the state printed as place of supply, as printed (name, abbreviation or code). If the label only heads an address ("Billed to - Place of Supply"), give the state of that address. Without a "Place of Supply" label it is null - never take it from an address or a state code.
I3. "Central Tax" = CGST, "State Tax" = SGST, "Integrated Tax" = IGST. UTGST goes into `sgst_amount` / `sgst_rate`. `tax_amount` = CGST + SGST + IGST + cess, `tax_percent` = the combined GST rate (9 + 9 -> 18). TCS is NOT part of `tax_amount` and not a `tax_details` row - it goes into `tcs_amount`. `round_off` is the printed rounding difference, negative when it reduces the total. These sums are the only values you may calculate.
I4. `subtotal` = the total taxable value. `amount` of a line = its taxable value AFTER discount, before GST. A discount shown below the goods (cash / trade discount) is not a line item: put it into `additional_fields`. Example: goods 1000.00, cash discount 50.00, taxable value 950.00 -> `amount` 950.00.
I5. On a line fill the GST rates and amounts only as printed for that line; when the tax is printed only in the totals leave the line's GST fields null. `hsn_code` = the HSN or SAC code of the line, also when it is printed once above the table for all goods.
I6. `reverse_charge`: true when the invoice says that tax is payable under reverse charge, or that GST is payable by the consignor / consignee / recipient / service receiver (usual on freight bills); false when it explicitly says No; otherwise null. When true and no GST is charged: `tax_amount` 0 and one `tax_details` entry with `tax_type` "REVERSE_CHARGE", `tax_amount` 0.
I7. `tax_type` may be CGST, SGST, IGST, UTGST, CESS or REVERSE_CHARGE. Never combine CGST and SGST into one entry.
I8. `irn`, `ack_no` and `ack_date` (ISO date; "IRN Date" counts as `ack_date`) may also be printed on an attached e-way bill. Copy the IRN completely. Still list IRN, HSN/SAC and E-Way Bill No in `additional_fields` as well.
I9. `po_number` is only the buyer's purchase order. The supplier's own "Order No" / "Order Number" (a web shop or sales order) is not a PO: put it into `additional_fields`.
I10. Amounts may use Indian digit grouping: 8,49,600.00 -> 849600.00. Dates are day/month/year. `quantity` is null when no quantity is printed (freight bills) - never repeat the amount there. A number in a column headed "Unit" or "Rate" that multiplied by the quantity gives the amount is the `unit_price`, not the `unit`.
I11. Extract only the invoice. Attached e-way bills, weighbridge slips, lorry receipts and terms of sale are not separate invoices and add no line items.
"""


# Added after the invoice text only when a page was also read from its image (vision.py), so
# the prompt of every other document stays exactly as it was.
PAGE_IMAGE_INSTRUCTIONS = (
    "The INVOICE TEXT above comes from OCR, which misreads handwriting. The scanned page(s) were "
    "therefore also read directly from the page image - that transcription follows. Take handwritten "
    "values (descriptions, quantities, amounts, dates, numbers, names) from this transcription, and "
    "printed values from either. All rules above still apply: only use values that appear in the "
    "INVOICE TEXT or in this transcription.\n"
    "On a printed form filled in by hand (cash memo, receipt, bill book), the document's own values are "
    "the handwritten ones: `invoice_date` is the date written next to the form's Date field - never a date "
    "printed inside the shop's licence or registration line (e.g. \"Drug Lic. No. ... Date 1-7-2015\" is "
    "the licence date). Dates are day/month/year; a two-digit year such as 26 means 2026 "
    "(3/12/26 -> 2026-12-03). A licence or registration number (drug licence, FSSAI, shop act) is not a "
    "`vendor_tax_id`: use \"\" when no VAT / GST number is printed."
)


def build_prompt(
    source_text: str, email_context: str | None = None, layout_hints: str = "", page_image_text: str = ""
) -> str:
    """layout_hints: india.layout_hints(), only used for Indian documents.
    page_image_text: vision.transcription_block() of the pages read from their image."""
    email_block = f"\n--- EMAIL (context only) START ---\n{email_context}\n--- EMAIL END ---\n" if email_context else ""
    india_block = ""
    if is_india_document(source_text):
        india_block = f"{INDIA_INSTRUCTIONS}\n{layout_hints}\n" if layout_hints else INDIA_INSTRUCTIONS
    image_block = (
        f"\n--- PAGE IMAGE TRANSCRIPTION START ---\n{PAGE_IMAGE_INSTRUCTIONS}\n\n{page_image_text}\n"
        "--- PAGE IMAGE TRANSCRIPTION END ---\n"
    ) if page_image_text else ""
    return (
        f"{SYSTEM_INSTRUCTIONS}{india_block}\n{email_block}\n--- INVOICE TEXT START ---\n{source_text}\n"
        f"--- INVOICE TEXT END ---\n{image_block}"
    )


def _build_correction_prompt(original_prompt: str, previous_raw: dict, error: Exception) -> str:
    return (
        f"{original_prompt}\n\n"
        "--- YOUR PREVIOUS RESPONSE WAS INVALID ---\n"
        f"You returned:\n{json.dumps(previous_raw, indent=2)}\n\n"
        f"That failed validation with this error:\n{error}\n\n"
        "Fix it to conform EXACTLY to the three-top-level-key structure and field names shown "
        "in the worked example above (invoice_header / line_items / additional_fields - no "
        "flattening, no renamed fields, no extra top-level keys). Return ONLY the corrected "
        "JSON object, nothing else."
    )


def _build_unparseable_retry_prompt(original_prompt: str, raw_text: str | None) -> str:
    if raw_text and raw_text.strip():
        previous = f"You returned this, which is not valid JSON:\n{raw_text[:2000]}\n\n"
    else:
        previous = "You returned an empty response.\n\n"
    return (
        f"{original_prompt}\n\n"
        "--- YOUR PREVIOUS RESPONSE WAS INVALID ---\n"
        f"{previous}"
        "Respond with ONE complete JSON object only: start with `{` and end with `}`. "
        "No markdown fences, no commentary. Keep `additional_fields` concise - do not repeat "
        "the same label/value pair for every line item."
    )


def structure_invoice(
    source_text: str, *, email_context: str | None = None, layout_hints: str = "", page_image_text: str = "",
    client: OllamaClient | None = None, log=None
) -> InvoiceExtraction:
    log = log or logger
    client = client or OllamaClient()
    schema = get_invoice_json_schema(india=is_india_document(source_text))
    prompt = build_prompt(source_text, email_context, layout_hints, page_image_text)

    last_error: Exception | None = None
    last_raw: dict | None = None
    max_attempts = 3  # self-hosted rarely needs more than 1; cloud backends that ignore the
    # schema constraint benefit from the extra error-corrective attempts below
    for attempt in range(1, max_attempts + 1):
        if last_raw is not None:
            attempt_prompt = _build_correction_prompt(prompt, last_raw, last_error)
        elif isinstance(last_error, LLMFormatError) and last_error.raw_text is not None:
            attempt_prompt = _build_unparseable_retry_prompt(prompt, last_error.raw_text)
        else:
            attempt_prompt = prompt
        raw: dict | None = None
        try:
            log.info("llm_call_attempt", attempt=attempt, max_attempts=max_attempts)
            raw = client.generate_structured(attempt_prompt, schema, temperature=0.0)
            extraction = InvoiceExtraction.model_validate(raw)
            log.info("llm_call_succeeded", attempt=attempt)
            return extraction
        except Exception as exc:  # noqa: BLE001 - deliberately broad, retried then re-raised
            last_error = exc
            last_raw = raw
            log.warning("llm_call_attempt_failed", attempt=attempt, error=str(exc))
            continue
    log.error("llm_structuring_failed", attempts=max_attempts, error=str(last_error))
    raise LLMFormatError(f"LLM structuring failed after retries: {last_error}") from last_error
