import base64
import io
from dataclasses import dataclass
from pathlib import Path

from app.core.config import settings
from app.core.errors import AppError


TEXT_EXTENSIONS = {
	".txt", ".md", ".json", ".csv", ".log", ".html", ".css", ".scss", ".sass", ".less",
	".js", ".jsx", ".ts", ".tsx", ".xml", ".yaml", ".yml", ".toml", ".ini", ".env",
	".py", ".rb", ".php", ".java", ".kt", ".kts", ".swift", ".go", ".rs", ".c", ".h",
	".cpp", ".hpp", ".cs", ".sql", ".sh", ".bash", ".zsh", ".vue", ".svelte",
}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif"}
SUPPORTED_EXTENSIONS = TEXT_EXTENSIONS | IMAGE_EXTENSIONS | {".pdf", ".docx"}


@dataclass(frozen=True)
class ExtractedFile:
	text: str
	status: str
	data_url: str | None = None


def is_image_file(file_name: str, content_type: str) -> bool:
	return Path(file_name).suffix.lower() in IMAGE_EXTENSIONS or content_type.startswith("image/")


def _load_image(content: bytes):
	from PIL import Image

	image = Image.open(io.BytesIO(content))
	if (image.width * image.height > settings.max_image_pixels or max(image.size) > settings.max_image_dimension):
		raise AppError(413, "IMAGE_TOO_LARGE", "Разрешение изображения превышает безопасный лимит")
	if getattr(image, "n_frames", 1) > 1:
		raise AppError(422, "IMAGE_FRAMES_UNSUPPORTED", "Разделите многостраничное или анимированное изображение на отдельные файлы")
	image.load()
	return image


def image_to_data_url(content: bytes) -> str:
	from PIL import Image

	image = _load_image(content)
	if image.mode != "RGB":
		background = Image.new("RGB", image.size, "white")
		if "A" in image.getbands():
			background.paste(image, mask=image.getchannel("A"))
		else:
			background.paste(image.convert("RGB"))
		image = background
	image.thumbnail((2048, 2048))
	buffer = io.BytesIO()
	for quality in (82, 70, 55):
		buffer.seek(0)
		buffer.truncate(0)
		image.save(buffer, format="JPEG", quality=quality, optimize=True)
		if buffer.tell() <= 2_800_000:
			break
	if buffer.tell() > 2_800_000:
		image.thumbnail((1400, 1400))
		buffer.seek(0)
		buffer.truncate(0)
		image.save(buffer, format="JPEG", quality=55, optimize=True)
	encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
	return f"data:image/jpeg;base64,{encoded}"


def validate_file_name(file_name: str) -> str:
	name = Path(file_name or "Без имени").name[:255]
	extension = Path(name).suffix.lower()
	if extension not in SUPPORTED_EXTENSIONS:
		raise AppError(415, "UNSUPPORTED_FILE_TYPE", f"Формат {extension or 'без расширения'} не поддерживается")
	return name


def _extract_text(file_name: str, content_type: str, content: bytes) -> ExtractedFile:
	extension = Path(file_name).suffix.lower()

	if extension in TEXT_EXTENSIONS:
		return ExtractedFile(content.decode("utf-8", errors="replace"), "ready")

	if extension == ".pdf":
		from pypdf import PdfReader

		reader = PdfReader(io.BytesIO(content))
		if len(reader.pages) > settings.max_pdf_pages:
			raise AppError(413, "PDF_PAGE_LIMIT_EXCEEDED", "Превышено допустимое число страниц PDF")
		parts, size = [], 0
		for page in reader.pages:
			part = (page.extract_text() or "").strip()
			size += len(part) + 2
			_check_text_size(size)
			parts.append(part)
		text = "\n\n".join(parts).strip()
		return ExtractedFile(text, "ready" if text else "empty")

	if extension == ".docx":
		from docx import Document

		_validate_docx(content)
		document = Document(io.BytesIO(content))
		text = "\n".join(paragraph.text for paragraph in document.paragraphs if paragraph.text.strip())
		return ExtractedFile(text, "ready" if text else "empty")

	if is_image_file(file_name, content_type):
		import pytesseract

		image = _load_image(content)
		try:
			text = pytesseract.image_to_string(image, lang=settings.ocr_languages, timeout=settings.ocr_timeout_seconds).strip()
		except pytesseract.TesseractNotFoundError:
			return ExtractedFile("", "ocr_unavailable")
		except pytesseract.TesseractError:
			try:
				text = pytesseract.image_to_string(image, lang="eng", timeout=settings.ocr_timeout_seconds).strip()
			except (pytesseract.TesseractError, pytesseract.TesseractNotFoundError):
				return ExtractedFile("", "ocr_unavailable")
		return ExtractedFile(text, "ready" if text else "empty")

	return ExtractedFile("", "unsupported")


def _check_text_size(size: int) -> None:
	if size > settings.max_extracted_text_chars:
		raise AppError(413, "EXTRACTED_TEXT_LIMIT_EXCEEDED", "Извлечённый текст превышает допустимый объём; разделите документ")


def _validate_docx(content: bytes) -> None:
	from zipfile import ZipFile
	with ZipFile(io.BytesIO(content)) as archive:
		entries = archive.infolist()
		if (len(entries) > settings.max_docx_entries
			or sum(item.file_size for item in entries) > settings.max_docx_unpacked_bytes
			or any(item.file_size > settings.max_docx_entry_bytes or item.flag_bits & 1 for item in entries)):
			raise AppError(413, "DOCX_COMPLEXITY_LIMIT_EXCEEDED", "Превышен лимит сложности DOCX-архива")
		# Verify decompressed size and CRC before python-docx expands the archive.
		total = 0
		for item in entries:
			with archive.open(item) as source:
				size = 0
				while chunk := source.read(65536):
					size += len(chunk)
					total += len(chunk)
					if size > settings.max_docx_entry_bytes or total > settings.max_docx_unpacked_bytes:
						raise AppError(413, "DOCX_COMPLEXITY_LIMIT_EXCEEDED", "Превышен лимит распакованного DOCX")


def extract_text(file_name: str, content_type: str, content: bytes) -> ExtractedFile:
	validate_file_name(file_name)
	try:
		result = _extract_text(file_name, content_type, content)
		_check_text_size(len(result.text))
		return result
	except AppError:
		raise
	except RuntimeError as error:
		if "Tesseract process timeout" in str(error):
			raise AppError(504, "OCR_TIMEOUT", "Превышено время OCR; разделите или уменьшите изображение") from None
		raise AppError(422, "FILE_PROCESSING_FAILED", "Документ повреждён или не может быть обработан") from None
	except Exception:
		raise AppError(422, "FILE_PROCESSING_FAILED", "Документ повреждён или не может быть обработан") from None
