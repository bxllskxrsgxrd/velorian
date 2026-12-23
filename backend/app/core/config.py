import os
import math
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(BASE_DIR / ".env")


def _as_bool(value: str | None, default: bool = False) -> bool:
	if value is None:
		return default
	return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_origins(value: str | None) -> tuple[str, ...]:
	if not value:
		return (
			"http://localhost:5173",
			"http://127.0.0.1:5173",
			"http://localhost:5174",
			"http://127.0.0.1:5174",
		)
	return tuple(origin.strip() for origin in value.split(",") if origin.strip())


@dataclass(frozen=True)
class Settings:
	app_env: str = os.getenv("APP_ENV", "development")
	app_name: str = "Velorian API"
	api_prefix: str = "/api"
	groq_api_key: str | None = os.getenv("GROQ_API_KEY")
	groq_model: str = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
	groq_qwen_model: str = os.getenv("GROQ_QWEN_MODEL", "qwen/qwen3.8-27b")
	groq_vision_model: str = os.getenv("GROQ_VISION_MODEL", "qwen/qwen3.8-27b")
	groq_debug_errors: bool = _as_bool(os.getenv("GROQ_DEBUG_ERRORS"), False)
	summary_debug_metrics: bool = _as_bool(os.getenv("SUMMARY_DEBUG_METRICS"), False)
	ai_recovery_hold_path: Path = Path(os.getenv("AI_RECOVERY_HOLD_PATH", str(BASE_DIR / "recovery" / "ai.hold")))
	ai_paid_calls_enabled: bool = _as_bool(os.getenv("AI_PAID_CALLS_ENABLED"), os.getenv("APP_ENV") != "production")
	ai_user_daily_budget_usd: str | None = os.getenv("AI_USER_DAILY_BUDGET_USD")
	ai_app_daily_budget_usd: str | None = os.getenv("AI_APP_DAILY_BUDGET_USD")
	max_active_generations_per_user: int = int(os.getenv("MAX_ACTIVE_GENERATIONS_PER_USER", "1"))
	max_active_generations: int = int(os.getenv("MAX_ACTIVE_GENERATIONS", "2"))
	ai_pricing_json: str = os.getenv("AI_PRICING_JSON", "{}")
	observability_log_path: Path = Path(os.getenv(
		"OBSERVABILITY_LOG_PATH",
		str(BASE_DIR / "data" / "logs" / "observability.jsonl"),
	))
	observability_log_max_bytes: int = int(os.getenv("OBSERVABILITY_LOG_MAX_BYTES", str(50 * 1024 * 1024)))
	observability_log_backup_count: int = int(os.getenv("OBSERVABILITY_LOG_BACKUP_COUNT", "40"))
	observability_user_retention_days: int = int(os.getenv('OBSERVABILITY_USER_RETENTION_DAYS','90'))
	observability_agent_retention_days: int = int(os.getenv('OBSERVABILITY_AGENT_RETENTION_DAYS','30'))
	observability_security_retention_days: int = int(os.getenv('OBSERVABILITY_SECURITY_RETENTION_DAYS','180'))
	observability_jsonl_retention_days: int = int(os.getenv('OBSERVABILITY_JSONL_RETENTION_DAYS','14'))
	observability_error_retention_days: int = int(os.getenv('OBSERVABILITY_ERROR_RETENTION_DAYS','30'))
	observability_ai_usage_retention_days: int = int(os.getenv('OBSERVABILITY_AI_USAGE_RETENTION_DAYS','365'))
	observability_cleanup_batch_size: int = int(os.getenv('OBSERVABILITY_CLEANUP_BATCH_SIZE','100'))
	observability_cleanup_max_batches: int = int(os.getenv('OBSERVABILITY_CLEANUP_MAX_BATCHES','6'))
	observability_maintenance_interval_seconds: float = float(os.getenv('OBSERVABILITY_MAINTENANCE_INTERVAL_SECONDS','300'))
	observability_log_rotation_seconds: float = float(os.getenv('OBSERVABILITY_LOG_ROTATION_SECONDS','86400'))
	observability_log_quota_bytes: int = int(os.getenv('OBSERVABILITY_LOG_QUOTA_BYTES',str(2 * 1024**3)))
	observability_log_warning_fraction: float = float(os.getenv('OBSERVABILITY_LOG_WARNING_FRACTION','.75'))
	observability_log_critical_fraction: float = float(os.getenv('OBSERVABILITY_LOG_CRITICAL_FRACTION','.90'))
	observability_file_maintenance_operations: int = int(os.getenv('OBSERVABILITY_FILE_MAINTENANCE_OPERATIONS','32'))
	observability_compression_timeout_seconds: float = float(os.getenv('OBSERVABILITY_COMPRESSION_TIMEOUT_SECONDS','5'))
	observability_sql_queue_capacity: int = int(os.getenv("OBSERVABILITY_SQL_QUEUE_CAPACITY", "1024"))
	observability_jsonl_queue_capacity: int = int(os.getenv("OBSERVABILITY_JSONL_QUEUE_CAPACITY", "2048"))
	observability_sql_batch_size: int = int(os.getenv("OBSERVABILITY_SQL_BATCH_SIZE", "50"))
	observability_sql_flush_interval_seconds: float = float(os.getenv("OBSERVABILITY_SQL_FLUSH_INTERVAL_SECONDS", ".25"))
	observability_shutdown_timeout_seconds: float = float(os.getenv("OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS", "3"))
	gemini_api_key: str | None = os.getenv("GEMINI_API_KEY")
	gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
	default_chat_model: str = os.getenv("DEFAULT_CHAT_MODEL", "gpt-oss-120b")
	enable_vision: bool = _as_bool(os.getenv("ENABLE_VISION"), True)
	database_url: str = os.getenv("DATABASE_URL", f"sqlite:///{BASE_DIR / 'data' / 'velorian.db'}")
	auth_secret: str = os.getenv("AUTH_SECRET", "velorian-development-secret-change-me")
	cookie_secure: bool = _as_bool(os.getenv("COOKIE_SECURE"), os.getenv("APP_ENV") == "production")
	allow_registration: bool = _as_bool(os.getenv("ALLOW_REGISTRATION"), os.getenv("APP_ENV", "development") != "production")
	cors_origins: tuple[str, ...] = _as_origins(os.getenv("CORS_ORIGINS"))
	upload_dir: Path = Path(os.getenv("UPLOAD_DIR", str(BASE_DIR / "data" / "uploads")))
	max_files: int = int(os.getenv("MAX_FILES", "10"))
	max_file_size: int = int(os.getenv("MAX_FILE_SIZE", str(10 * 1024 * 1024)))
	max_total_file_size: int = int(os.getenv("MAX_TOTAL_FILE_SIZE", str(25 * 1024 * 1024)))
	max_pdf_pages: int = int(os.getenv("MAX_PDF_PAGES", "100"))
	max_docx_entries: int = int(os.getenv("MAX_DOCX_ENTRIES", "1000"))
	max_docx_unpacked_bytes: int = int(os.getenv("MAX_DOCX_UNPACKED_BYTES", "33554432"))
	max_docx_entry_bytes: int = int(os.getenv("MAX_DOCX_ENTRY_BYTES", "8388608"))
	max_extracted_text_chars: int = int(os.getenv("MAX_EXTRACTED_TEXT_CHARS", "500000"))
	max_image_pixels: int = int(os.getenv("MAX_IMAGE_PIXELS", "40000000"))
	max_image_dimension: int = int(os.getenv("MAX_IMAGE_DIMENSION", "10000"))
	ocr_timeout_seconds: float = float(os.getenv("OCR_TIMEOUT_SECONDS", "15"))
	file_processing_timeout_seconds: float = float(os.getenv("FILE_PROCESSING_TIMEOUT_SECONDS", "30"))
	file_processing_concurrency: int = int(os.getenv("FILE_PROCESSING_CONCURRENCY", "1"))
	file_worker_memory_mb: int = int(os.getenv("FILE_WORKER_MEMORY_MB", "768"))
	s3_connect_timeout_seconds: float = float(os.getenv("S3_CONNECT_TIMEOUT_SECONDS", "3"))
	s3_read_timeout_seconds: float = float(os.getenv("S3_READ_TIMEOUT_SECONDS", "10"))
	s3_total_max_attempts: int = int(os.getenv("S3_TOTAL_MAX_ATTEMPTS", "2"))
	s3_max_object_bytes: int = int(os.getenv("S3_MAX_OBJECT_BYTES", "26214400"))
	database_connect_timeout_seconds: int = int(os.getenv("DATABASE_CONNECT_TIMEOUT_SECONDS", "5"))
	database_pool_timeout_seconds: float = float(os.getenv("DATABASE_POOL_TIMEOUT_SECONDS", "5"))
	file_database_statement_timeout_ms: int = int(os.getenv("FILE_DATABASE_STATEMENT_TIMEOUT_MS", "15000"))
	file_database_lock_timeout_ms: int = int(os.getenv("FILE_DATABASE_LOCK_TIMEOUT_MS", "3000"))
	user_message_inline_char_limit: int = int(os.getenv("USER_MESSAGE_INLINE_CHAR_LIMIT", "12000"))
	max_input_tokens: int = int(os.getenv("MAX_INPUT_TOKENS", "100000"))
	chat_context_budget: int = int(os.getenv("CHAT_CONTEXT_BUDGET", "100000"))
	history_token_budget: int = int(os.getenv("HISTORY_TOKEN_BUDGET", "72000"))
	max_output_tokens: int = int(os.getenv("MAX_OUTPUT_TOKENS", "4096"))
	ai_provider_max_retries: int = int(os.getenv("AI_PROVIDER_MAX_RETRIES", "2"))
	generation_total_timeout_seconds: float = float(os.getenv("GENERATION_TOTAL_TIMEOUT_SECONDS", "600"))
	generation_first_chunk_timeout_seconds: float = float(os.getenv("GENERATION_FIRST_CHUNK_TIMEOUT_SECONDS", "180"))
	generation_idle_timeout_seconds: float = float(os.getenv("GENERATION_IDLE_TIMEOUT_SECONDS", "120"))
	branch_summary_max_output_tokens: int = int(os.getenv("BRANCH_SUMMARY_MAX_OUTPUT_TOKENS", "1024"))
	branch_summary_request_token_budget: int = int(os.getenv("BRANCH_SUMMARY_REQUEST_TOKEN_BUDGET", "8000"))
	rate_limit_requests: int = int(os.getenv("RATE_LIMIT_REQUESTS", "60"))
	rate_limit_window_seconds: int = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
	ocr_languages: str = os.getenv("OCR_LANGUAGES", "rus+eng")
	knowledge_rating_threshold: int = int(os.getenv("KNOWLEDGE_RATING_THRESHOLD", "4"))
	knowledge_search_driver: str = os.getenv("KNOWLEDGE_SEARCH_DRIVER", "text").strip().lower()
	file_storage_driver: str = os.getenv("FILE_STORAGE_DRIVER", "local").strip().lower()
	s3_endpoint: str | None = os.getenv("S3_ENDPOINT")
	s3_region: str = os.getenv("S3_REGION", "us-east-1")
	s3_bucket: str | None = os.getenv("S3_BUCKET")
	s3_access_key: str | None = os.getenv("S3_ACCESS_KEY")
	s3_secret_key: str | None = os.getenv("S3_SECRET_KEY")
	database_pool_size: int = int(os.getenv("DATABASE_POOL_SIZE", "10"))
	database_max_overflow: int = int(os.getenv("DATABASE_MAX_OVERFLOW", "20"))

	@property
	def is_production(self) -> bool:
		return self.app_env == "production"

	def validate_observability(self) -> None:
		from app.core.telemetry_retention import validate_settings
		validate_settings(self)
		for value in (self.observability_sql_queue_capacity, self.observability_jsonl_queue_capacity):
			if type(value) is not int or not 1 <= value <= 16384:
				raise ValueError("Invalid observability queue capacity")
		if type(self.observability_sql_batch_size) is not int or not 1 <= self.observability_sql_batch_size <= min(500, self.observability_sql_queue_capacity):
			raise ValueError("Invalid observability batch size")
		for value, maximum in ((self.observability_sql_flush_interval_seconds, 10), (self.observability_shutdown_timeout_seconds, 30)):
			if type(value) not in (int, float) or not math.isfinite(value) or not .01 <= value <= maximum:
				raise ValueError("Invalid observability timeout")

	@property
	def recovery_hold_active(self) -> bool:
		try:
			self.ai_recovery_hold_path.lstat()
		except FileNotFoundError:
			return False
		except OSError:
			return True
		return True

	def validate_file_limits(self) -> None:
		import math
		values = [
			self.max_pdf_pages,
			self.max_docx_entries,
			self.max_docx_unpacked_bytes,
			self.max_docx_entry_bytes,
			self.max_extracted_text_chars,
			self.max_image_pixels,
			self.max_image_dimension,
			self.ocr_timeout_seconds,
			self.file_processing_timeout_seconds,
			self.file_processing_concurrency,
			self.file_worker_memory_mb,
			self.s3_connect_timeout_seconds,
			self.s3_read_timeout_seconds,
			self.s3_total_max_attempts,
			self.s3_max_object_bytes,
			self.database_connect_timeout_seconds,
			self.database_pool_timeout_seconds,
			self.file_database_statement_timeout_ms,
			self.file_database_lock_timeout_ms,
		]
		if any(not math.isfinite(value) or value <= 0 for value in values):
			raise RuntimeError("File processing and external IO limits must be finite and positive")

	def validate_ai_controls(self) -> None:
		from decimal import Decimal, InvalidOperation
		if self.max_active_generations_per_user < 1 or self.max_active_generations < 1:
			raise RuntimeError("Generation concurrency limits must be positive")
		values = (self.ai_user_daily_budget_usd, self.ai_app_daily_budget_usd)
		if not self.is_production and all(value is None for value in values):
			return
		for value in values:
			try:
				amount = Decimal(str(value))
				valid = amount.is_finite() and amount > 0 and amount <= Decimal("90000000000") and amount * 100000000 == (amount * 100000000).to_integral_value()
			except (InvalidOperation, ValueError):
				valid = False
			if not valid:
				raise RuntimeError("Explicit positive AI_USER_DAILY_BUDGET_USD and AI_APP_DAILY_BUDGET_USD are required (at most 8 decimal places)")

	def validate_generation_timeouts(self) -> None:
		values = {
			"GENERATION_TOTAL_TIMEOUT_SECONDS": self.generation_total_timeout_seconds,
			"GENERATION_FIRST_CHUNK_TIMEOUT_SECONDS": self.generation_first_chunk_timeout_seconds,
			"GENERATION_IDLE_TIMEOUT_SECONDS": self.generation_idle_timeout_seconds,
		}
		invalid = [name for name, value in values.items() if value <= 0]
		if invalid:
			raise RuntimeError(f"Generation timeouts must be positive: {', '.join(invalid)}")
		if self.ai_provider_max_retries < 0:
			raise RuntimeError("AI_PROVIDER_MAX_RETRIES must not be negative")

	def validate_production(self) -> None:
		if not self.is_production:
			return
		if self.database_url.startswith("sqlite"):
			raise RuntimeError("Production requires PostgreSQL DATABASE_URL; SQLite is allowed only for development and tests")
		if not self.database_url.startswith(("postgresql://", "postgresql+psycopg://")):
			raise RuntimeError("Production DATABASE_URL must use PostgreSQL")
		if self.file_storage_driver != "s3":
			raise RuntimeError("Production requires FILE_STORAGE_DRIVER=s3")
		missing = [name for name, value in {
			"S3_BUCKET": self.s3_bucket,
			"S3_ACCESS_KEY": self.s3_access_key,
			"S3_SECRET_KEY": self.s3_secret_key,
		}.items() if not value]
		if missing:
			raise RuntimeError(f"Missing production object storage settings: {', '.join(missing)}")
		if not self.cookie_secure:
			raise RuntimeError("Production requires COOKIE_SECURE=true and HTTPS")
		if len(self.auth_secret.strip()) < 32 or self.auth_secret == "velorian-development-secret-change-me":
			raise RuntimeError("Production AUTH_SECRET must be changed and contain at least 32 characters")
		if not self.cors_origins:
			raise RuntimeError("Production requires explicit HTTPS CORS_ORIGINS")
		for origin in self.cors_origins:
			try:
				url = urlsplit(origin)
				port = url.port
				valid = (url.scheme == "https" and url.hostname and not url.username
					and not url.password and not url.path and not url.query and not url.fragment
					and "*" not in origin and not any(char.isspace() for char in origin)
					and (port is None or port > 0))
			except ValueError:
				valid = False
			if not valid:
				raise RuntimeError("Production CORS_ORIGINS must contain only exact HTTPS origins")


settings = Settings()
