"""Handwriting: scanned pages OCR is unsure of are also read from their image (vision.py)."""
import base64
import json

import httpx
import pytest

from app.config import settings
from app.core.exceptions import LLMFormatError
from app.logging_conf import get_logger
from app.pipeline import run as run_module
from app.pipeline.grounding import _check_date_field
from app.pipeline.llm_structurer import build_prompt
from app.pipeline.text_extract import ExtractedLine
from app.pipeline.vision import needs_transcription, transcription_block
from app.services import ollama_client
from app.services.ollama_client import OllamaClient


def _lines(*confidences: float) -> list[ExtractedLine]:
    return [ExtractedLine(page=0, text=f"line {i}", bbox=(0, i, 10, i + 1), confidence=c)
            for i, c in enumerate(confidences)]


# The handwritten cash memo this was built for: 7 of PaddleOCR's 36 lines below 0.80.
CASH_MEMO = _lines(*([0.95] * 29 + [0.76, 0.75, 0.63, 0.52, 0.67, 0.70, 0.61]))
PRINTED_SCAN = _lines(*([0.97] * 35 + [0.72]))


@pytest.fixture
def mode(monkeypatch):
    def set_mode(value: str):
        monkeypatch.setattr(settings, "vision_transcribe", value)
    return set_mode


def test_auto_picks_a_handwritten_page_not_a_printed_scan(mode):
    mode("auto")
    assert needs_transcription(CASH_MEMO)
    assert not needs_transcription(PRINTED_SCAN)
    assert not needs_transcription([])


def test_off_and_always(mode):
    mode("off")
    assert not needs_transcription(CASH_MEMO)
    mode("always")
    assert needs_transcription(PRINTED_SCAN)


def test_transcription_block_numbers_pages_from_one_and_skips_empty_ones():
    assert transcription_block({1: "second", 0: "first", 2: ""}) == "=== page 1 ===\nfirst\n=== page 2 ===\nsecond"
    assert transcription_block({}) == ""


def test_prompt_gets_the_transcription_only_when_there_is_one():
    assert "PAGE IMAGE TRANSCRIPTION" not in build_prompt("INVOICE BODY")
    prompt = build_prompt("INVOICE BODY", page_image_text="=== page 1 ===\nSinarest   135.88")
    assert prompt.index("--- INVOICE TEXT END ---") < prompt.index("--- PAGE IMAGE TRANSCRIPTION START ---")
    assert "Sinarest   135.88" in prompt


@pytest.mark.parametrize("value, text, grounded", [
    ("2026-12-03", "pt's name date 3/12/26", True),        # handwritten, two-digit year
    ("2015-07-01", "21 tz(1)123267 date 1-7-2015", True),  # printed without leading zeros
    ("2026-12-03", "date 13/12/26", False),                # not a part of another date
    ("2026-12-03", "date 3/12/267", False),
    ("2026-12-03", "date 03/12/26", True),                 # padded forms still match
])
def test_dates_without_leading_zeros_are_grounded(value, text, grounded):
    assert _check_date_field(value, text)[0] is grounded


@pytest.fixture
def ollama_requests(monkeypatch):
    """Captures the JSON body of every Ollama request; answers with `reply`."""
    seen: list[dict] = []
    reply = {"response": "ok"}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=reply)

    real_client = httpx.Client
    monkeypatch.setattr(ollama_client.httpx, "Client",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    return seen, reply


def test_generate_text_sends_the_image_and_no_schema(ollama_requests):
    seen, reply = ollama_requests
    reply["response"] = "Sinarest 135.88"
    text = OllamaClient(hosts=["http://ollama.test"], model="m", api_key="").generate_text("read", images=[b"jpeg"])
    assert text == "Sinarest 135.88"
    assert seen[0]["images"] == [base64.b64encode(b"jpeg").decode()]
    assert "format" not in seen[0]


def test_generate_structured_is_unchanged(ollama_requests):
    seen, reply = ollama_requests
    reply["response"] = '{"a": 1}'
    schema = {"type": "object"}
    result = OllamaClient(hosts=["http://ollama.test"], model="m", api_key="").generate_structured("p", schema)
    assert result == {"a": 1}
    assert seen[0]["format"] == schema
    assert "images" not in seen[0]


def test_a_failed_transcription_keeps_the_page_and_is_reported(monkeypatch, mode):
    mode("auto")

    def transcribe(pdf_bytes, page):
        if page == 1:
            raise LLMFormatError("model does not accept images")
        return f"page {page} text"

    monkeypatch.setattr(run_module, "transcribe_page", transcribe)
    texts, failed = run_module._read_pages_from_image(
        b"%PDF", {0: CASH_MEMO, 1: CASH_MEMO, 2: PRINTED_SCAN}, get_logger("test"))
    assert texts == {0: "page 0 text"}
    assert failed == [1]
