"""Local disk, database, or private S3-compatible object storage.

Only cropped PNGs are served publicly through the validated API route.
Source PDFs remain private, and the worker materialises them as temporary files.
"""

import hashlib
import tempfile
from contextlib import contextmanager
from functools import lru_cache
from typing import Iterator
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Document, DocumentAsset


def root() -> Path:
    path = Path(get_settings().storage_dir).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def public_dir() -> Path:
    path = root() / "public"
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_pdf(data: bytes) -> tuple[str, str]:
    digest = hashlib.sha256(data).hexdigest()
    path = root() / "pdfs" / f"{digest}.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(data)
    return str(path), digest



PDF_KEY = "source.pdf"
DATABASE_PDF = "database:source.pdf"
OBJECT_PDF = "s3:source.pdf"


def database_enabled() -> bool:
    return get_settings().storage_backend == "database"


def object_enabled() -> bool:
    return get_settings().storage_backend == "s3"


def durable_enabled() -> bool:
    return database_enabled() or object_enabled()


@lru_cache
def object_client():
    import boto3
    from botocore.config import Config

    settings = get_settings()
    if not all((settings.s3_endpoint_url, settings.s3_bucket,
                settings.s3_access_key_id, settings.s3_secret_access_key)):
        raise RuntimeError("S3-compatible storage credentials are not configured")
    return boto3.client(
        "s3", endpoint_url=settings.s3_endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                      request_checksum_calculation="when_required",
                      response_checksum_validation="when_required",
                      connect_timeout=10, read_timeout=60,
                      retries={"max_attempts": 3, "mode": "standard"}),
    )


def _object_key(document_id: int, key: str) -> str:
    return f"documents/{document_id}/{key}"


def _get_object(document_id: int, key: str) -> bytes | None:
    from botocore.exceptions import ClientError

    try:
        response = object_client().get_object(
            Bucket=get_settings().s3_bucket, Key=_object_key(document_id, key))
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound", "404"}:
            return None
        raise
    body = response["Body"]
    try:
        return body.read()
    finally:
        body.close()


def delete_objects(document_id: int) -> None:
    """Delete only this document's prefix, after its database delete commits."""
    if not object_enabled():
        return
    client = object_client()
    bucket = get_settings().s3_bucket
    prefix = f"documents/{document_id}/"
    # Gather keys before deleting so the listing pagination isn't disturbed.
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys = [item["Key"] for item in page.get("Contents", [])]
        for key in keys:
            client.delete_object(Bucket=bucket, Key=key)


def put_asset(db: Session, document_id: int, key: str, data: bytes) -> None:
    if object_enabled():
        object_client().put_object(
            Bucket=get_settings().s3_bucket, Key=_object_key(document_id, key),
            Body=data, ContentType="application/pdf" if key == PDF_KEY else "image/png",
        )
        return
    asset = db.get(DocumentAsset, (document_id, key))
    if asset is None:
        db.add(DocumentAsset(document_id=document_id, key=key, data=data))
    else:
        asset.data = data


def get_asset(db: Session, document_id: int, key: str) -> bytes | None:
    if object_enabled():
        data = _get_object(document_id, key)
        if data is not None:
            return data
    # Existing database-backed uploads remain readable if storage mode changes.
    asset = db.get(DocumentAsset, (document_id, key))
    return asset.data if asset is not None else None


@contextmanager
def pdf_source(db: Session, doc: Document) -> Iterator[str]:
    """Materialise a durable source PDF only for the duration of extraction or rendering."""
    if doc.file_path not in (DATABASE_PDF, OBJECT_PDF):
        yield doc.file_path
        return
    data = get_asset(db, doc.id, PDF_KEY)
    if data is None:
        raise FileNotFoundError(f"Source PDF for document {doc.id} is missing")
    with tempfile.TemporaryDirectory(prefix="examforge-pdf-") as directory:
        path = Path(directory) / "source.pdf"
        path.write_bytes(data)
        del data
        yield str(path)


@contextmanager
def figure_destination(rel: str) -> Iterator[Path]:
    """Use a temporary file for database-backed crops; keep local static files otherwise."""
    if durable_enabled():
        with tempfile.TemporaryDirectory(prefix="examforge-figure-") as directory:
            yield Path(directory) / "figure.png"
    else:
        yield public_dir() / rel
