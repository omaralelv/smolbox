from __future__ import annotations

import logging
import re
import unicodedata
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any

from app.core.config import Settings
from app.services.ocr_folio import FolioRegion, locate_folio_region
from app.services.ocr_receiver import assess_invoice_receiver
from app.services.pdf_ocr import (
    INVOICE_HEADER_HEIGHT_RATIO,
    PdfOcrRenderError,
    render_invoice_header,
    render_pdf_pages,
)

logger = logging.getLogger(__name__)

SUPPORTED_TEXTRACT_CONTENT_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/png",
}
SPANISH_MONTH_NUMBERS = {
    "ENE": 1,
    "ENERO": 1,
    "FEB": 2,
    "FEBRERO": 2,
    "MAR": 3,
    "MARZO": 3,
    "ABR": 4,
    "ABRIL": 4,
    "MAY": 5,
    "MAYO": 5,
    "JUN": 6,
    "JUNIO": 6,
    "JUL": 7,
    "JULIO": 7,
    "AGO": 8,
    "AGOSTO": 8,
    "SEP": 9,
    "SEPT": 9,
    "SEPTIEMBRE": 9,
    "SET": 9,
    "SETIEMBRE": 9,
    "OCT": 10,
    "OCTUBRE": 10,
    "NOV": 11,
    "NOVIEMBRE": 11,
    "DIC": 12,
    "DICIEMBRE": 12,
}
SPANISH_MONTH_PATTERN = "|".join(
    sorted((re.escape(month) for month in SPANISH_MONTH_NUMBERS), key=len, reverse=True)
)
DATE_CONTEXT_HINTS = (
    "FECHADEEMISION",
    "FECHAEMISION",
    "FECHADEEXPEDICION",
    "FECHAEXPEDICION",
    "FECHAFACTURA",
    "EXPEDIDO",
    "EMISION",
    "FECHA",
)
DEPRIORITIZED_DATE_CONTEXT_HINTS = (
    "CERTIFICACION",
    "TIMBRADO",
    "VENCIMIENTO",
    "PAGO",
    "PAGADO",
    "CERTIFICADO",
)

OCR_UNREADABLE_DOCUMENT_MESSAGE = (
    "No se pudo leer el documento con OCR.\n"
    "El archivo cargado no tiene un formato compatible o no puede ser procesado.\n"
    "Por favor, carga nuevamente el archivo en formato PDF válido."
)
OCR_RECEIVER_MISMATCH_CODE = "OCR_RECEIVER_MISMATCH"
UUID_TEXT_PATTERN = re.compile(
    r"(?<![0-9A-Z])(?:"
    r"[0-9A-F]{8}(?:[^\S\r\n]*-[^\S\r\n]*|[^\S\r\n]+)"
    r"[0-9A-F]{4}(?:[^\S\r\n]*-[^\S\r\n]*|[^\S\r\n]+)"
    r"[0-9A-F]{4}(?:[^\S\r\n]*-[^\S\r\n]*|[^\S\r\n]+)"
    r"[0-9A-F]{4}(?:[^\S\r\n]*-[^\S\r\n]*|[^\S\r\n]+)"
    r"[0-9A-F]{12}|[0-9A-F]{32})(?![0-9A-Z])",
    flags=re.IGNORECASE,
)
UUID_FIELD_LABEL_PATTERN = re.compile(
    r"\b(?:folio\s*fiscal|uuid|id\s*documento|timbre\s*fiscal(?:\s*digital)?)\b",
    flags=re.IGNORECASE,
)
INTERNAL_FOLIO_LABEL_PATTERN = re.compile(r"\bfolio\b.*\binterno\b", flags=re.IGNORECASE)


class TextractOcrError(RuntimeError):
    def __init__(self, message: str, *, result: TextractOcrResult | None = None) -> None:
        super().__init__(message)
        self.result = result


@dataclass(frozen=True)
class TextractOcrResult:
    raw_text: str
    extracted_total: Decimal | None
    extracted_date: date | None
    extracted_supplier: str | None
    suggested_cfdi_uuid: str | None
    confidence: Decimal | None
    raw_response: dict[str, Any] | None
    receiver_validation: dict[str, Any] | None = None
    folio_region: FolioRegion | None = None
    geometry_blocks: tuple[dict[str, Any], ...] = ()


class TextractOcrService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def is_enabled(self) -> bool:
        return self.settings.textract_enabled

    def supports_content_type(self, content_type: str) -> bool:
        return content_type.lower().split(";", maxsplit=1)[0] in SUPPORTED_TEXTRACT_CONTENT_TYPES

    def extract_expense(
        self,
        content: bytes,
        *,
        content_type: str,
        filename: str,
        search_cfdi_uuid: bool = False,
    ) -> TextractOcrResult | None:
        """Retry missing invoice UUIDs when requested, retaining readable partial results."""
        if not self.is_enabled or not self.supports_content_type(content_type):
            return None

        pdf_text_result = _extract_text_pdf_expense(content, content_type=content_type)
        if _ocr_result_is_sufficient(pdf_text_result, search_cfdi_uuid=search_cfdi_uuid):
            return pdf_text_result

        try:
            client = self._client()
        except Exception as exc:
            self._log_error(exc, operation="create_client", filename=filename)
            if _ocr_result_is_sufficient(pdf_text_result):
                return pdf_text_result
            raise TextractOcrError(f"Textract failed for {filename}: {exc}") from exc

        is_pdf = content_type.lower().split(";", maxsplit=1)[0] == "application/pdf"
        search_missing_uuid = search_cfdi_uuid and (
            pdf_text_result is None or pdf_text_result.suggested_cfdi_uuid is None
        )
        try:
            result = self._extract_document(
                client,
                content,
                filename=filename,
                is_pdf=is_pdf,
                search_cfdi_uuid=search_missing_uuid,
            )
        except TextractOcrError as exc:
            if not is_pdf or not _is_textract_document_read_error(exc):
                if _ocr_result_is_sufficient(pdf_text_result):
                    return pdf_text_result
                raise
            try:
                result = self._extract_rendered_pdf(
                    client, content, filename=filename, search_cfdi_uuid=search_missing_uuid
                )
            except PdfOcrRenderError as render_exc:
                self._log_error(render_exc, operation="render_pdf", filename=filename)
                if pdf_text_result is not None:
                    return pdf_text_result
                raise TextractOcrError(
                    f"Textract PDF recovery failed for {filename}: {render_exc}"
                ) from render_exc
            except TextractOcrError:
                if _ocr_result_is_sufficient(pdf_text_result):
                    return pdf_text_result
                raise

        if pdf_text_result is not None:
            if _ocr_result_is_sufficient(pdf_text_result):
                result = _merge_ocr_results(pdf_text_result, result)
            else:
                result = _merge_ocr_results(result, pdf_text_result)
        if not result.raw_text.strip():
            error = TextractOcrError(
                f"Textract returned no readable text for {filename}.", result=result,
            )
            self._log_error(error, operation="extract_expense", filename=filename)
            raise error
        return result

    def _extract_document(
        self,
        client,
        content: bytes,
        *,
        filename: str,
        is_pdf: bool = False,
        page_number: int | None = None,
        search_cfdi_uuid: bool = False,
    ) -> TextractOcrResult:
        try:
            response = self._call_textract(
                client, "analyze_expense", content, filename=filename, page_number=page_number
            )
        except TextractOcrError as exc:
            if is_pdf or not _is_textract_document_read_error(exc):
                raise
            result = self._detect_text(client, content, filename=filename, page_number=page_number)
            if search_cfdi_uuid and result.suggested_cfdi_uuid is None:
                result = self._recover_invoice_header_uuid(
                    client,
                    content,
                    result,
                    filename=filename,
                    is_pdf=is_pdf,
                    page_number=page_number,
                )
            return result

        result = _parse_analyze_expense_response(
            response, store_raw_response=self.settings.textract_store_raw_response, page_number=page_number
        )
        if _ocr_result_is_sufficient(result, search_cfdi_uuid=search_cfdi_uuid):
            return result
        try:
            detected = self._detect_text(
                client, content, filename=filename, page_number=page_number
            )
        except TextractOcrError as exc:
            # A successful partial read still allows the existing manual-entry flow.
            if result.raw_text.strip():
                return result
            exc.result = result
            raise
        result = _merge_ocr_results(result, detected)
        if search_cfdi_uuid and result.suggested_cfdi_uuid is None:
            result = self._recover_invoice_header_uuid(
                client,
                content,
                result,
                filename=filename,
                is_pdf=is_pdf,
                page_number=page_number,
            )
        return result

    def _detect_text(
        self,
        client,
        content: bytes,
        *,
        filename: str,
        page_number: int | None,
    ) -> TextractOcrResult:
        response = self._call_textract(
            client, "detect_document_text", content, filename=filename, page_number=page_number
        )
        return _parse_detect_document_text_response(
            response, store_raw_response=self.settings.textract_store_raw_response, page_number=page_number
        )

    def _recover_invoice_header_uuid(
        self,
        client,
        content: bytes,
        result: TextractOcrResult,
        *,
        filename: str,
        is_pdf: bool,
        page_number: int | None,
    ) -> TextractOcrResult:
        try:
            header = render_invoice_header(content, is_pdf=is_pdf)
        except PdfOcrRenderError as exc:
            self._log_error(
                exc, operation="render_invoice_header", filename=filename, page_number=page_number
            )
            return result
        try:
            detected = self._detect_text(client, header, filename=filename, page_number=page_number)
        except TextractOcrError:
            return result
        # Cropped text is only evidence for the UUID, not a new invoice total or date.
        region = detected.folio_region
        if region is not None:
            region = replace(
                region,
                page=page_number or (1 if is_pdf else region.page),
                top=region.top * INVOICE_HEADER_HEIGHT_RATIO,
                height=region.height * INVOICE_HEADER_HEIGHT_RATIO,
            )
        detected = replace(
            detected, extracted_total=None, extracted_date=None,
            extracted_supplier=None, folio_region=region, geometry_blocks=(),
        )
        return _merge_ocr_results(result, detected)

    def _extract_rendered_pdf(
        self, client, content: bytes, *, filename: str, search_cfdi_uuid: bool = False
    ) -> TextractOcrResult:
        results: list[TextractOcrResult] = []
        with closing(render_pdf_pages(content)) as pages:
            for page_number, page_content in enumerate(pages, start=1):
                results.append(
                    self._extract_document(
                        client,
                        page_content,
                        filename=filename,
                        page_number=page_number,
                        search_cfdi_uuid=search_cfdi_uuid,
                    )
                )
                if results[-1].suggested_cfdi_uuid is not None:
                    search_cfdi_uuid = False
        logger.info("Textract PDF recovery completed: filename=%r pages=%s", filename, len(results))
        return _combine_page_results(results)

    def _call_textract(
        self,
        client,
        operation: str,
        content: bytes,
        *,
        filename: str,
        page_number: int | None,
    ) -> dict[str, Any]:
        try:
            return getattr(client, operation)(Document={"Bytes": content})
        except Exception as exc:
            self._log_error(exc, operation=operation, filename=filename, page_number=page_number)
            raise TextractOcrError(f"Textract {operation} failed for {filename}: {exc}") from exc

    def _log_error(
        self,
        exc: Exception,
        *,
        operation: str,
        filename: str,
        page_number: int | None = None,
    ) -> None:
        response = getattr(exc, "response", None)
        response = response if isinstance(response, dict) else {}
        logger.warning(
            "OCR failure: operation=%s filename=%r region=%s page=%s "
            "error_code=%s request_id=%s error=%s",
            operation,
            filename,
            self.settings.aws_region,
            page_number,
            (response.get("Error") or {}).get("Code", type(exc).__name__),
            (response.get("ResponseMetadata") or {}).get("RequestId", "unknown"),
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )

    def _client(self):
        try:
            import boto3
        except ImportError as exc:  # pragma: no cover - only happens without dependency installed
            raise TextractOcrError(
                "boto3 is not installed. Install project dependencies before enabling Textract."
            ) from exc

        session_kwargs: dict[str, str] = {"region_name": self.settings.aws_region}
        if self.settings.aws_access_key_id and self.settings.aws_secret_access_key:
            session_kwargs["aws_access_key_id"] = self.settings.aws_access_key_id
            session_kwargs["aws_secret_access_key"] = self.settings.aws_secret_access_key
        if self.settings.aws_session_token:
            session_kwargs["aws_session_token"] = self.settings.aws_session_token

        return boto3.Session(**session_kwargs).client("textract")


def validate_expected_invoice_receiver(
    raw_text: str | None,
    *,
    expected_name: str | None,
    expected_rfc: str | None,
) -> list[str]:
    result = assess_invoice_receiver(
        raw_text, expected_name=expected_name, expected_rfc=expected_rfc,
    )
    return [] if result["accepted"] else result["missing_fields"]


def expected_invoice_receiver_message(
    missing_fields: list[str],
    *,
    expected_name: str | None,
    expected_rfc: str | None,
) -> str:
    missing_labels = {
        "razon_social": "Razón Social",
        "rfc": "RFC",
    }
    missing_text = ", ".join(missing_labels[field] for field in missing_fields)
    expected_values = [
        f"Razón Social: {expected_name}" if expected_name else "",
        f"RFC: {expected_rfc}" if expected_rfc else "",
    ]
    return "\n".join(
        [
            "La factura PDF no corresponde al receptor esperado.",
            f"Corroborar: {missing_text}.",
            f"Debe incluir {' y '.join(value for value in expected_values if value)}.",
        ]
    )


def _parse_analyze_expense_response(
    response: dict[str, Any],
    *,
    store_raw_response: bool,
    page_number: int | None = None,
) -> TextractOcrResult:
    expense_documents = response.get("ExpenseDocuments") or []
    first_document = expense_documents[0] if expense_documents else {}
    summary_fields = first_document.get("SummaryFields") or []

    values_by_type = _summary_values_by_type(summary_fields)
    raw_text = _raw_text_from_response(response)

    total = _money_from_text(
        _first_summary_value(values_by_type, "TOTAL", "AMOUNT_DUE", "GRAND_TOTAL")
    )
    if total is None:
        total = _total_from_ocr_text(raw_text)
    supplier = _first_summary_value(values_by_type, "VENDOR_NAME", "NAME")
    extracted_date = _date_from_summary_or_text(values_by_type, raw_text)
    suggested_cfdi_uuid = _cfdi_uuid_from_text(raw_text)
    confidence = _average_confidence(summary_fields)
    blocks = []
    for document in expense_documents:
        blocks.extend(document.get("Blocks") or [])
        for field in document.get("SummaryFields") or []:
            value = field.get("ValueDetection") or {}
            blocks.append({"BlockType": "LINE", "Text": value.get("Text"),
                           "Geometry": value.get("Geometry"), "Page": field.get("PageNumber"),
                           "FieldType": (field.get("Type") or {}).get("Text")})

    return TextractOcrResult(
        raw_text=raw_text,
        extracted_total=total,
        extracted_date=extracted_date,
        extracted_supplier=supplier,
        suggested_cfdi_uuid=suggested_cfdi_uuid,
        confidence=confidence,
        raw_response=response if store_raw_response else None,
        folio_region=locate_folio_region(blocks, suggested_cfdi_uuid, page_number=page_number),
        geometry_blocks=_preview_geometry_blocks(blocks, page_number),
    )


def _parse_detect_document_text_response(
    response: dict[str, Any], *, store_raw_response: bool, page_number: int | None = None
) -> TextractOcrResult:
    blocks = response.get("Blocks") or []
    lines = [block for block in blocks if block.get("BlockType") == "LINE"]
    raw_text = "\n".join(str(block["Text"]) for block in lines if block.get("Text"))
    confidences = [
        {"ValueDetection": {"Confidence": block["Confidence"]}}
        for block in lines
        if block.get("Confidence") is not None
    ]
    return TextractOcrResult(
        raw_text=raw_text,
        extracted_total=_total_from_ocr_text(raw_text),
        extracted_date=_date_from_summary_or_text({}, raw_text),
        extracted_supplier=None,
        suggested_cfdi_uuid=_cfdi_uuid_from_text(raw_text),
        confidence=_average_confidence(confidences),
        raw_response=response if store_raw_response else None,
        folio_region=locate_folio_region(blocks, _cfdi_uuid_from_text(raw_text), page_number=page_number),
        geometry_blocks=_preview_geometry_blocks(blocks, page_number),
    )


def _merge_ocr_results(
    primary: TextractOcrResult, fallback: TextractOcrResult
) -> TextractOcrResult:
    raw_response = primary.raw_response or fallback.raw_response
    if primary.raw_response is not None and fallback.raw_response is not None:
        raw_response = {"sources": [primary.raw_response, fallback.raw_response]}
    folio = primary.suggested_cfdi_uuid or fallback.suggested_cfdi_uuid
    region = next((item.folio_region for item in (primary, fallback)
                   if item.suggested_cfdi_uuid == folio and item.folio_region is not None), None)
    return replace(
        primary,
        raw_text=_join_ocr_text([primary, fallback]),
        extracted_total=primary.extracted_total
        if primary.extracted_total is not None
        else fallback.extracted_total,
        extracted_date=primary.extracted_date or fallback.extracted_date,
        extracted_supplier=primary.extracted_supplier or fallback.extracted_supplier,
        suggested_cfdi_uuid=primary.suggested_cfdi_uuid or fallback.suggested_cfdi_uuid,
        confidence=primary.confidence if primary.confidence is not None else fallback.confidence,
        raw_response=raw_response,
        folio_region=region,
        geometry_blocks=(primary.geometry_blocks + fallback.geometry_blocks)[:20_000],
    )


def _combine_page_results(results: list[TextractOcrResult]) -> TextractOcrResult:
    raw_text = _join_ocr_text(results)
    totals = [result.extracted_total for result in results if result.extracted_total is not None]
    dates = [result.extracted_date for result in results if result.extracted_date is not None]
    suppliers = [result.extracted_supplier for result in results if result.extracted_supplier]
    uuids = [result.suggested_cfdi_uuid for result in results if result.suggested_cfdi_uuid]
    confidences = [result.confidence for result in results if result.confidence is not None]
    raw_responses = [result.raw_response for result in results if result.raw_response is not None]
    folio = uuids[0] if uuids else _cfdi_uuid_from_text(raw_text)
    return TextractOcrResult(
        raw_text=raw_text,
        # Invoice totals repeated on multiple pages are not separate expenses to sum.
        extracted_total=totals[-1] if totals else _total_from_ocr_text(raw_text),
        extracted_date=dates[0] if dates else _date_from_summary_or_text({}, raw_text),
        extracted_supplier=suppliers[0] if suppliers else None,
        suggested_cfdi_uuid=folio,
        folio_region=next((item.folio_region for item in results
                           if item.suggested_cfdi_uuid == folio and item.folio_region is not None), None),
        geometry_blocks=tuple(block for item in results for block in item.geometry_blocks)[:20_000],
        confidence=(sum(confidences) / Decimal(len(confidences))).quantize(Decimal("0.01"))
        if confidences
        else None,
        raw_response={"source": "rendered_pdf_pages", "pages": raw_responses}
        if raw_responses
        else None,
    )


def _join_ocr_text(results: list[TextractOcrResult]) -> str:
    return "\n".join(
        dict.fromkeys(line for result in results for line in result.raw_text.splitlines() if line)
    )


def _preview_geometry_blocks(blocks: list[dict], page_number: int | None) -> tuple[dict, ...]:
    # Transient positions survive even when storing the raw AWS response is disabled.
    return tuple(
        {"Text": block["Text"][:2000], "Geometry": block["Geometry"],
         "Page": page_number if page_number is not None else block.get("Page"),
         "FieldType": block.get("FieldType")}
        for block in blocks[:20_000]
        if block.get("BlockType") == "LINE" and isinstance(block.get("Text"), str)
        and isinstance(block.get("Geometry"), dict)
    )


def _compact_search_text(value: str | None) -> str:
    if not value:
        return ""
    without_accents = "".join(
        character
        for character in unicodedata.normalize("NFKD", value)
        if not unicodedata.combining(character)
    )
    return re.sub(r"[^A-Z0-9]", "", without_accents.upper())


def _summary_values_by_type(summary_fields: list[dict[str, Any]]) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for field in summary_fields:
        field_type = str((field.get("Type") or {}).get("Text") or "").upper().strip()
        value = str((field.get("ValueDetection") or {}).get("Text") or "").strip()
        if field_type and value:
            values.setdefault(field_type, []).append(value)
    return values


def _first_summary_value(values_by_type: dict[str, list[str]], *field_types: str) -> str | None:
    for field_type in field_types:
        values = values_by_type.get(field_type)
        if values:
            return values[0]
    return None


def _raw_text_from_response(response: dict[str, Any]) -> str:
    text_parts: list[str] = []
    for document in response.get("ExpenseDocuments") or []:
        for block in document.get("Blocks") or []:
            if block.get("BlockType") == "LINE" and block.get("Text"):
                text_parts.append(str(block["Text"]))
        for field in document.get("SummaryFields") or []:
            value = (field.get("ValueDetection") or {}).get("Text")
            if value:
                text_parts.append(str(value))
    return "\n".join(dict.fromkeys(text_parts))


def _extract_text_pdf_expense(
    content: bytes,
    *,
    content_type: str,
) -> TextractOcrResult | None:
    if content_type.lower().split(";", maxsplit=1)[0] != "application/pdf":
        return None

    raw_text = _pdf_text_from_bytes(content)
    if not raw_text:
        return None

    return TextractOcrResult(
        raw_text=raw_text,
        extracted_total=_total_from_ocr_text(raw_text),
        extracted_date=_date_from_summary_or_text({}, raw_text),
        extracted_supplier=None,
        suggested_cfdi_uuid=_cfdi_uuid_from_text(raw_text),
        confidence=None,
        raw_response=None,
    )


def _ocr_result_is_sufficient(
    result: TextractOcrResult | None, *, search_cfdi_uuid: bool = False
) -> bool:
    if result is None:
        return False
    return (
        result.extracted_date is not None
        and result.extracted_total is not None
        and (not search_cfdi_uuid or result.suggested_cfdi_uuid is not None)
    )


def _pdf_text_from_bytes(content: bytes) -> str | None:
    try:
        from pypdf import PdfReader
    except ImportError:  # pragma: no cover - dependency is installed in packaged app
        return None

    try:
        reader = PdfReader(BytesIO(content))
        if reader.is_encrypted:
            return None

        text_parts = [
            text for page in reader.pages if (text := (page.extract_text() or "").strip())
        ]
    except Exception:  # noqa: BLE001
        return None

    raw_text = "\n".join(text_parts).strip()
    return raw_text or None


def _money_from_text(value: str | None) -> Decimal | None:
    if not value:
        return None
    values = _money_values_from_text(value)
    if not values:
        return None
    return values[0]


def _total_from_ocr_text(raw_text: str | None) -> Decimal | None:
    if not raw_text:
        return None

    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if not _is_total_label_line(line):
            continue

        line_values = _money_values_from_text(line)
        if line_values:
            return line_values[-1]

        for nearby_line in lines[index + 1 : index + 12]:
            if _looks_like_new_section_after_total(nearby_line):
                break
            if re.fullmatch(
                r"(?:MXN|M\.?N\.?|PESOS|\$)?\s*-?\d[\d,]*(?:\.\d{1,2})?"
                r"\s*(?:MXN|M\.?N\.?|PESOS)?",
                nearby_line,
                flags=re.IGNORECASE,
            ):
                return _money_from_text(nearby_line)

    return None


def _money_values_from_text(value: str) -> list[Decimal]:
    matches = re.finditer(r"-?\$?\s*\d[\d,]*(?:\.\d{1,2})?", value)
    values: list[Decimal] = []
    for match in matches:
        normalized = match.group(0).replace("$", "").replace(",", "").replace(" ", "")
        try:
            values.append(Decimal(normalized).quantize(Decimal("0.01")))
        except InvalidOperation:
            continue
    return values


def _is_total_label_line(value: str) -> bool:
    compact = _compact_search_text(value)
    if compact.startswith("LACANTIDADDE"):
        return True
    return "TOTAL" in compact and not any(
        excluded in compact for excluded in ("SUBTOTAL", "IMPUESTO", "RETENCION", "TRASLADO")
    )


def _looks_like_new_section_after_total(value: str) -> bool:
    compact = _compact_search_text(value)
    return compact.startswith(
        (
            "PAGINA",
            "SELLO",
            "CADENAORIGINAL",
        )
    )


def _is_textract_document_read_error(exc: Exception) -> bool:
    cause: BaseException | None = exc
    while cause is not None:
        response = getattr(cause, "response", None)
        if isinstance(response, dict) and (response.get("Error") or {}).get("Code"):
            return response["Error"]["Code"] in {
                "UnsupportedDocumentException",
                "BadDocumentException",
            }
        cause = cause.__cause__
    error_text = f"{exc.__class__.__name__} {exc}".lower()
    return (
        "unsupported document" in error_text
        or "unsupporteddocument" in error_text
        or "bad document" in error_text
        or "baddocument" in error_text
    )


def _date_from_summary_or_text(
    values_by_type: dict[str, list[str]],
    raw_text: str,
) -> date | None:
    for field_type in ("INVOICE_RECEIPT_DATE", "DATE"):
        for value in values_by_type.get(field_type, []):
            parsed = _date_from_text(value)
            if parsed is not None:
                return parsed

    return _date_from_ocr_text(raw_text)


def _date_from_ocr_text(raw_text: str | None) -> date | None:
    if not raw_text:
        return None

    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    candidates: list[tuple[int, int, date]] = []

    for index, line in enumerate(lines):
        parsed = _date_from_text(line)
        if parsed is not None:
            candidates.append((_date_context_rank(line), index, parsed))

        if index + 1 < len(lines) and _has_date_context(line):
            parsed_next = _date_from_text(f"{line} {lines[index + 1]}")
            if parsed_next is not None:
                candidates.append((_date_context_rank(line), index, parsed_next))

    if not candidates:
        return None

    return min(candidates, key=lambda candidate: (candidate[0], candidate[1]))[2]


def _date_from_text(value: str | None) -> date | None:
    if not value:
        return None

    normalized = re.sub(r"\s+", " ", value.strip())
    normalized_without_accents = _text_without_accents(normalized).upper()

    month_match = re.search(
        rf"\b(\d{{1,2}})(?:\s+|[-/])(?:DE\s+)?({SPANISH_MONTH_PATTERN})(?:\s+|[-/])(?:DE\s+)?(\d{{2,4}})\b",
        normalized_without_accents,
    )
    if month_match:
        day = int(month_match.group(1))
        month = SPANISH_MONTH_NUMBERS[month_match.group(2)]
        year = _normalize_year(int(month_match.group(3)))
        return _safe_date(year, month, day)

    iso_match = re.search(
        r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T\s]\d{1,2}:\d{2}(?::\d{2})?)?\b",
        normalized,
    )
    if iso_match:
        year, month, day = (int(part) for part in iso_match.groups())
        return _safe_date(year, month, day)

    short_match = re.search(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b", normalized)
    if not short_match:
        return None

    first, second, year = (int(part) for part in short_match.groups())
    year = _normalize_year(year)
    return _safe_date(year, second, first) or _safe_date(year, first, second)


def _date_context_rank(value: str) -> int:
    compact = _compact_search_text(value)
    has_positive_context = any(hint in compact for hint in DATE_CONTEXT_HINTS)
    has_deprioritized_context = any(hint in compact for hint in DEPRIORITIZED_DATE_CONTEXT_HINTS)

    if has_positive_context and not has_deprioritized_context:
        return 0
    if not has_deprioritized_context:
        return 1
    return 2


def _has_date_context(value: str) -> bool:
    compact = _compact_search_text(value)
    return any(hint in compact for hint in DATE_CONTEXT_HINTS)


def _text_without_accents(value: str) -> str:
    return "".join(
        character
        for character in unicodedata.normalize("NFKD", value)
        if not unicodedata.combining(character)
    )


def _normalize_year(year: int) -> int:
    if year < 100:
        return 2000 + year if year < 70 else 1900 + year
    return year


def _cfdi_uuid_from_text(value: str | None) -> str | None:
    if not value:
        return None

    normalized = value.translate(str.maketrans({
        character: "-" for character in "\u00ad\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe63\uff0d"
    }))
    lines = [line.strip() for line in normalized.splitlines() if line.strip()]
    labeled_candidates: set[str] = set()
    for index, line in enumerate(lines):
        if INTERNAL_FOLIO_LABEL_PATTERN.search(line):
            continue
        for label in UUID_FIELD_LABEL_PATTERN.finditer(line):
            remainder = line[label.end():].lstrip(" :\t#=()[]")
            # Only join adjacent hex-only lines directly attached to a fiscal label.
            fragments: list[str] = []
            for fragment in [remainder, *lines[index + 1:index + 6]]:
                if not fragment:
                    continue
                match = UUID_TEXT_PATTERN.match(fragment) if not fragments else None
                if match:
                    labeled_candidates.add(
                        _format_compact_uuid(re.sub(r"[^0-9a-fA-F]", "", match.group(0)))
                    )
                    break
                if re.fullmatch(r"[0-9a-fA-F\s-]+", fragment) is None:
                    break
                fragments.append(fragment)
                candidate = _uuid_from_text_with_separators("\n".join(fragments))
                if candidate:
                    labeled_candidates.add(candidate)
                    break
                if len(re.sub(r"[^0-9a-fA-F]", "", "".join(fragments))) >= 32:
                    break
    if labeled_candidates:
        return next(iter(labeled_candidates)) if len(labeled_candidates) == 1 else None

    candidates: set[str] = set()
    for index, line in enumerate(lines):
        if INTERNAL_FOLIO_LABEL_PATTERN.search(line) or (
            index > 0 and INTERNAL_FOLIO_LABEL_PATTERN.search(lines[index - 1])
        ):
            continue
        candidates.update(
            _format_compact_uuid(re.sub(r"[^0-9a-fA-F]", "", match.group(0)))
            for match in UUID_TEXT_PATTERN.finditer(line)
        )
    return next(iter(candidates)) if len(candidates) == 1 else None


def _uuid_from_text_with_separators(value: str) -> str | None:
    if re.fullmatch(r"[0-9a-fA-F\s-]+", value) is None:
        return None

    compact = re.sub(r"[^0-9a-fA-F]", "", value)
    if len(compact) != 32:
        return None

    return _format_compact_uuid(compact)


def _format_compact_uuid(value: str) -> str:
    compact = value.upper()
    return "-".join(
        (
            compact[:8],
            compact[8:12],
            compact[12:16],
            compact[16:20],
            compact[20:],
        )
    )


def _safe_date(year: int, month: int, day: int) -> date | None:
    if year < 1900 or year > 2100:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _average_confidence(summary_fields: list[dict[str, Any]]) -> Decimal | None:
    confidences: list[Decimal] = []
    for field in summary_fields:
        confidence = (field.get("ValueDetection") or {}).get("Confidence")
        if confidence is None:
            continue
        try:
            confidences.append(Decimal(str(confidence)))
        except InvalidOperation:
            continue

    if not confidences:
        return None

    return (sum(confidences) / Decimal(len(confidences))).quantize(Decimal("0.01"))
