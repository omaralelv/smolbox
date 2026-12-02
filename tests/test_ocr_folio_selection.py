from datetime import date
from decimal import Decimal

import pytest

from app.services.textract_ocr import (
    TextractOcrService,
    _cfdi_uuid_from_text,
    _parse_analyze_expense_response,
    _parse_detect_document_text_response,
)

FISCAL_UUID = "F0DDEAEB-B537-45A7-8E05-688AAFD6147C"
OTHER_UUID = "86ED2CC8-3EBB-4451-8364-1FB45BF855D1"
INTERNAL_FOLIO = "6863202610200400199263000975000"


def _invoice_text(separator: str = "\u00ad") -> str:
    return (
        f"Folio Factura Interno:\nFWDM {INTERNAL_FOLIO}\n"
        f"Folio Fiscal:\n{FISCAL_UUID.lower().replace('-', separator)}\n"
        "Fecha: 20/10/2026\nTotal: $29.99"
    )


@pytest.mark.parametrize(
    "separator",
    [
        "-", "\u00ad", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015",
        "\u2212", "\ufe63", "\uff0d",
    ],
)
def test_fiscal_uuid_recognizes_pdf_hyphens(separator) -> None:
    assert _cfdi_uuid_from_text(_invoice_text(separator)) == FISCAL_UUID


@pytest.mark.parametrize(
    "value",
    [
        FISCAL_UUID,
        FISCAL_UUID.replace("-", ""),
        FISCAL_UUID.replace("-", " "),
        FISCAL_UUID.replace("-", "\u00a0"),
        FISCAL_UUID.replace("-", " - "),
        "F0DDEAEB-B537-45A7-\n8E05-688AAFD6147C",
        "F0DDEAEB\nB537\n45A7\n8E05\n688AAFD6147C",
        "F0DDEAEBB53745A7\n8E05688AAFD6147C",
    ],
)
def test_fiscal_label_supports_compact_spaced_and_wrapped_values(value) -> None:
    assert _cfdi_uuid_from_text(f"Folio Fiscal:\n{value}") == FISCAL_UUID


@pytest.mark.parametrize("label", ["Folio Fiscal", "UUID", "Id Documento", "Timbre Fiscal"])
def test_labeled_fiscal_uuid_takes_priority_over_other_identifiers(label) -> None:
    text = f"Referencia {OTHER_UUID}\n{label}: {FISCAL_UUID}"
    assert _cfdi_uuid_from_text(text) == FISCAL_UUID


@pytest.mark.parametrize("separator", [" ", "\n"])
def test_fiscal_value_is_not_confused_with_another_field_on_same_line(separator) -> None:
    text = f"Folio Fiscal:{separator}{FISCAL_UUID} Referencia: {OTHER_UUID}"
    assert _cfdi_uuid_from_text(text) == FISCAL_UUID


@pytest.mark.parametrize(
    "text",
    [
        f"Folio Factura Interno:\n{INTERNAL_FOLIO}\nFolio Fiscal:",
        f"Folio Factura Interno: {OTHER_UUID}",
        f"Folio Interno (SERIE/FOLIO)\n{OTHER_UUID}",
        f"Folio Factura Interno:\n{OTHER_UUID.replace('-', '')}",
        f"{INTERNAL_FOLIO}\nFecha: 20/10/2026",
        f"Folio Fiscal:\n{INTERNAL_FOLIO}\nFecha: 20/10/2026",
        "Folio Fiscal:\nF0DDEAEB-B537-45A7\nFecha: 20/10/2026\n8E05-688AAFD6147C",
        f"Referencia X{FISCAL_UUID}Y",
        f"Referencia 1{FISCAL_UUID.replace('-', '')}",
        "Folio Fiscal: F0DDEAEB-B537-45A7-8EO5-688AAFD6147C",
    ],
)
def test_folio_selection_does_not_invent_or_use_internal_identifiers(text) -> None:
    assert _cfdi_uuid_from_text(text) is None


@pytest.mark.parametrize("separator", ["-", "", " "])
def test_single_unlabeled_uuid_is_still_supported(separator) -> None:
    value = FISCAL_UUID.replace("-", separator)
    assert _cfdi_uuid_from_text(f"Factura\n{value}\nTotal: $29.99") == FISCAL_UUID


@pytest.mark.parametrize("label", ["", "Folio Fiscal: "])
def test_conflicting_candidates_require_recovery_instead_of_choosing_first(label) -> None:
    text = f"{label}{FISCAL_UUID}\n{label}{OTHER_UUID}"
    assert _cfdi_uuid_from_text(text) is None


def test_repeated_fiscal_uuid_is_not_ambiguous() -> None:
    text = f"Folio Fiscal: {FISCAL_UUID}\nCadena Original: ||1.0|{FISCAL_UUID}|"
    assert _cfdi_uuid_from_text(text) == FISCAL_UUID


@pytest.mark.parametrize("operation", ["expense", "text"])
def test_aws_parsers_select_fiscal_uuid_without_rewriting_original_text(operation) -> None:
    text = _invoice_text()
    blocks = [{"BlockType": "LINE", "Text": line} for line in text.splitlines()]
    if operation == "expense":
        result = _parse_analyze_expense_response(
            {"ExpenseDocuments": [{"Blocks": blocks, "SummaryFields": []}]},
            store_raw_response=True,
        )
    else:
        result = _parse_detect_document_text_response(
            {"Blocks": blocks}, store_raw_response=True,
        )
    assert result.suggested_cfdi_uuid == FISCAL_UUID
    assert result.raw_text == text
    assert result.raw_response is not None


def test_complete_digital_pdf_with_special_hyphens_does_not_call_aws(
    monkeypatch, test_settings,
) -> None:
    test_settings.textract_enabled = True
    text = _invoice_text()
    monkeypatch.setattr("app.services.textract_ocr._pdf_text_from_bytes", lambda content: text)
    service = TextractOcrService(test_settings)

    def unexpected_client():
        pytest.fail("Complete digital PDFs must not make an additional AWS call")

    monkeypatch.setattr(service, "_client", unexpected_client)
    result = service.extract_expense(
        b"pdf", content_type="application/pdf", filename="invoice.pdf", search_cfdi_uuid=True,
    )
    assert result.suggested_cfdi_uuid == FISCAL_UUID
    assert result.extracted_date == date(2026, 10, 20)
    assert result.extracted_total == Decimal("29.99")
    assert result.raw_text == text


@pytest.mark.parametrize("ambiguous", [False, True])
def test_rejected_local_candidate_uses_existing_textract_recovery(
    monkeypatch, test_settings, ambiguous,
) -> None:
    test_settings.textract_enabled = True
    text = (
        f"Folio Factura Interno:\n{INTERNAL_FOLIO}\nFolio Fiscal:\n"
        "Fecha: 20/10/2026\nTotal: $29.99"
    )
    if ambiguous:
        text += f"\nReferencia {FISCAL_UUID}\nReferencia {OTHER_UUID}"
    monkeypatch.setattr("app.services.textract_ocr._pdf_text_from_bytes", lambda content: text)
    calls = []

    class FakeClient:
        def analyze_expense(self, Document):
            calls.append(Document["Bytes"])
            lines = [f"Folio Fiscal: {FISCAL_UUID}", "Fecha: 20/10/2026", "Total: $29.99"]
            return {"ExpenseDocuments": [{
                "Blocks": [{"BlockType": "LINE", "Text": line} for line in lines],
                "SummaryFields": [],
            }]}

    service = TextractOcrService(test_settings)
    monkeypatch.setattr(service, "_client", lambda: FakeClient())
    result = service.extract_expense(
        b"pdf", content_type="application/pdf", filename="invoice.pdf", search_cfdi_uuid=True,
    )
    assert calls == [b"pdf"]
    assert result.suggested_cfdi_uuid == FISCAL_UUID
    assert result.extracted_date == date(2026, 10, 20)
    assert result.extracted_total == Decimal("29.99")
