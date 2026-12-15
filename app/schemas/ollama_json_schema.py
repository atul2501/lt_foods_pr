from app.schemas.invoice_schema import InvoiceExtraction

# Asked from the LLM only for Indian documents; every other invoice keeps the schema without them.
INDIA_FIELDS = {
    "InvoiceHeader": ("vendor_gstin", "buyer_gstin", "ship_to_gstin", "place_of_supply", "reverse_charge", "cgst_amount",
                      "sgst_amount", "igst_amount", "cess_amount", "tcs_amount", "round_off", "irn", "ack_no", "ack_date",
                      "vendor_ifsc"),
    "LineItem": ("hsn_code", "gst_rate", "cgst_rate", "cgst_amount", "sgst_rate", "sgst_amount", "igst_rate",
                 "igst_amount", "cess_rate", "cess_amount"),
    "TaxDetail": ("hsn_code",),
}


def get_invoice_json_schema(india: bool = False) -> dict:
    """Single source of truth for the Ollama `format` constraint.

    Generated from the same pydantic model the API responds with, so the LLM's
    forced-JSON output shape can never drift from the pydantic validation it is
    parsed into afterwards.
    """
    schema = InvoiceExtraction.model_json_schema()
    if not india:
        for model, fields in INDIA_FIELDS.items():
            for field in fields:
                del schema["$defs"][model]["properties"][field]
    return schema
