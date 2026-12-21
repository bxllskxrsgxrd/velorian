import asyncio
from abc import ABC, abstractmethod
from pathlib import Path, PurePosixPath
from uuid import uuid4

from app.core.config import settings
from app.core.errors import AppError
from app.documents.io_tasks import run_blocking


def build_storage_key(user_id: str, category: str, *parts: str) -> str:
	segments = ("users", user_id, category, *parts, str(uuid4()))
	if any(not segment or segment in {".", ".."} or "/" in segment or "\\" in segment for segment in segments):
		raise ValueError("Unsafe storage key segment")
	return str(PurePosixPath(*segments))


class FileStorage(ABC):
	@abstractmethod
	async def save(self, key: str, content: bytes, content_type: str) -> None: ...

	@abstractmethod
	async def get(self, key: str) -> bytes: ...

	@abstractmethod
	async def delete(self, key: str) -> None: ...


class LocalFileStorage(FileStorage):
	def __init__(self, root: Path):
		self.root = root.resolve()

	def _path(self, key: str) -> Path:
		path = (self.root / PurePosixPath(key)).resolve()
		if not path.is_relative_to(self.root):
			raise ValueError("Storage key escapes configured root")
		return path

	async def save(self, key: str, content: bytes, content_type: str) -> None:
		del content_type
		path = self._path(key)
		await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
		await asyncio.to_thread(path.write_bytes, content)

	async def get(self, key: str) -> bytes:
		return await asyncio.to_thread(self._path(key).read_bytes)

	async def delete(self, key: str) -> None:
		await asyncio.to_thread(self._path(key).unlink, missing_ok=True)


class S3FileStorage(FileStorage):
	def __init__(self):
		import boto3
		from botocore.config import Config

		self.bucket = settings.s3_bucket or ""
		self.client = boto3.client(
			"s3",
			config=Config(connect_timeout=settings.s3_connect_timeout_seconds,
				read_timeout=settings.s3_read_timeout_seconds,
				retries={"mode": "standard", "total_max_attempts": settings.s3_total_max_attempts}),
			endpoint_url=settings.s3_endpoint or None,
			region_name=settings.s3_region,
			aws_access_key_id=settings.s3_access_key,
			aws_secret_access_key=settings.s3_secret_key,
		)

	async def save(self, key: str, content: bytes, content_type: str) -> None:
		await self._run(lambda: self.client.put_object(Bucket=self.bucket, Key=key, Body=content, ContentType=content_type))

	async def get(self, key: str) -> bytes:
		def read():
			response = self.client.get_object(Bucket=self.bucket, Key=key)
			body = response["Body"]
			try:
				if response.get("ContentLength", 0) > settings.s3_max_object_bytes:
					raise AppError(413, "STORAGE_OBJECT_TOO_LARGE", "Объект хранилища превышает допустимый размер")
				content = body.read(settings.s3_max_object_bytes + 1)
				if len(content) > settings.s3_max_object_bytes:
					raise AppError(413, "STORAGE_OBJECT_TOO_LARGE", "Объект хранилища превышает допустимый размер")
				return content
			finally:
				body.close()
		return await self._run(read)

	async def delete(self, key: str) -> None:
		await self._run(lambda: self.client.delete_object(Bucket=self.bucket, Key=key))

	async def _run(self, call):
		from botocore.exceptions import ConnectTimeoutError, ReadTimeoutError, EndpointConnectionError, ClientError
		try:
			return await run_blocking(call)
		except ClientError as error:
			if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) >= 500 or error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 429:
				raise AppError(503, "FILE_STORAGE_UNAVAILABLE", "Хранилище файлов недоступно; повторите позже") from None
			raise
		except (ConnectTimeoutError, ReadTimeoutError, EndpointConnectionError):
			raise AppError(503, "FILE_STORAGE_UNAVAILABLE", "Хранилище файлов недоступно; повторите позже") from None


_storage: FileStorage | None = None


def get_file_storage() -> FileStorage:
	global _storage
	if _storage is None:
		if settings.file_storage_driver == "local":
			_storage = LocalFileStorage(settings.upload_dir)
		elif settings.file_storage_driver == "s3":
			if not settings.s3_bucket or not settings.s3_access_key or not settings.s3_secret_key:
				raise RuntimeError("S3 storage requires S3_BUCKET, S3_ACCESS_KEY and S3_SECRET_KEY")
			_storage = S3FileStorage()
		else:
			raise RuntimeError(f"Unsupported FILE_STORAGE_DRIVER: {settings.file_storage_driver}")
	return _storage
