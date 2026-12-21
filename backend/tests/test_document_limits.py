import io
from dataclasses import replace
from zipfile import ZipFile, ZIP_DEFLATED
import pytest
from PIL import Image
from pypdf import PdfWriter
from docx import Document
from app.documents import file_processing as processing
from app.core.config import settings
from app.core.errors import AppError


def configured(monkeypatch, **values):
    monkeypatch.setattr(processing, 'settings', replace(settings, **values))


def test_pdf_page_limit_before_text_extraction(monkeypatch):
    configured(monkeypatch, max_pdf_pages=2)
    pdf = PdfWriter()
    for _ in range(3): pdf.add_blank_page(10, 10)
    output = io.BytesIO(); pdf.write(output)
    with pytest.raises(AppError) as error: processing.extract_text('many.pdf', 'application/pdf', output.getvalue())
    assert error.value.code == 'PDF_PAGE_LIMIT_EXCEEDED'


@pytest.mark.parametrize('limit', ['max_docx_entries', 'max_docx_unpacked_bytes', 'max_docx_entry_bytes'])
def test_docx_archive_limits(monkeypatch, limit):
    configured(monkeypatch, **{limit: 2})
    buffer = io.BytesIO()
    with ZipFile(buffer, 'w', ZIP_DEFLATED) as archive:
        for i in range(3): archive.writestr(f'part-{i}.xml', 'content' * 100)
    with pytest.raises(AppError) as error: processing.extract_text('large.docx', '', buffer.getvalue())
    assert error.value.code == 'DOCX_COMPLEXITY_LIMIT_EXCEEDED'


def test_text_is_rejected_without_truncation(monkeypatch):
    configured(monkeypatch, max_extracted_text_chars=5)
    with pytest.raises(AppError) as error: processing.extract_text('notes.txt', 'text/plain', b'123456')
    assert error.value.code == 'EXTRACTED_TEXT_LIMIT_EXCEEDED'


def test_image_dimension_limit(monkeypatch):
    configured(monkeypatch, max_image_dimension=10)
    buffer = io.BytesIO(); Image.new('RGB', (11, 1)).save(buffer, format='PNG')
    with pytest.raises(AppError) as error: processing.extract_text('image.png', 'image/png', buffer.getvalue())
    assert error.value.code == 'IMAGE_TOO_LARGE'


@pytest.mark.parametrize('name', ['broken.pdf', 'broken.docx', 'broken.png', 'unknown.exe'])
def test_corrupt_and_unsupported_documents_are_controlled_errors(name):
    with pytest.raises(AppError) as error: processing.extract_text(name, '', b'not a document')
    assert error.value.status_code in (415, 422)


def test_docx_text_remains_complete():
    doc = Document(); doc.add_paragraph('Hello'); doc.add_paragraph('World')
    buffer = io.BytesIO(); doc.save(buffer)
    assert processing.extract_text('ok.docx', '', buffer.getvalue()).text == 'Hello\nWorld'


def test_ocr_passes_timeout_and_does_not_retry_timed_out_work(monkeypatch):
    import pytesseract
    configured(monkeypatch, ocr_timeout_seconds=3)
    buffer = io.BytesIO(); Image.new('RGB', (1, 1)).save(buffer, format='PNG')
    def timeout(image, *, lang, timeout):
        assert timeout == 3
        raise RuntimeError('Tesseract process timeout')
    monkeypatch.setattr(pytesseract, 'image_to_string', timeout)
    with pytest.raises(AppError) as error: processing.extract_text('image.png', 'image/png', buffer.getvalue())
    assert error.value.code == 'OCR_TIMEOUT'


def test_multiple_image_frames_are_rejected_instead_of_silently_discarded():
    first, second = Image.new('RGB', (1, 1)), Image.new('RGB', (1, 1))
    buffer = io.BytesIO(); first.save(buffer, format='TIFF', save_all=True, append_images=[second])
    with pytest.raises(AppError) as error: processing.extract_text('frames.tiff', 'image/tiff', buffer.getvalue())
    assert error.value.code == 'IMAGE_FRAMES_UNSUPPORTED'


@pytest.mark.parametrize(('field', 'value'), [('max_pdf_pages', 0), ('file_processing_concurrency', -1),
    ('file_processing_timeout_seconds', float('nan')), ('s3_read_timeout_seconds', float('inf')),
    ('s3_total_max_attempts', 0), ('database_connect_timeout_seconds', 0),
    ('database_pool_timeout_seconds', 0), ('file_database_statement_timeout_ms', -1)])
def test_invalid_file_and_io_configuration_fails_closed(field, value):
    with pytest.raises(RuntimeError): replace(settings, **{field: value}).validate_file_limits()
