"""Local disk or database-backed document storage.

Uploaded PDFs live in `<storage_dir>/pdfs` (private). Cropped figures live in
`<storage_dir>/public` and are served at `/files/...`. Swap these helpers for an
database storage backend on hosts with ephemeral local disks.
"""

import hashlib
import tempfile
from contextlib import contextmanager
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


def database_enabled() -> bool:
    return get_settings().storage_backend == "database"


def put_asset(db: Session, document_id: int, key: str, data: bytes) -> None:
    asset = db.get(DocumentAsset, (document_id, key))
    if asset is None:
        db.add(DocumentAsset(document_id=document_id, key=key, data=data))
    else:
        asset.data = data


def get_asset(db: Session, document_id: int, key: str) -> bytes | None:
    asset = db.get(DocumentAsset, (document_id, key))
    return asset.data if asset is not None else None


@contextmanager
def pdf_source(db: Session, doc: Document) -> Iterator[str]:
    """Materialise a durable source PDF only for the duration of extraction or rendering."""
    if doc.file_path != DATABASE_PDF:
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
    if database_enabled():
        with tempfile.TemporaryDirectory(prefix="examforge-figure-") as directory:
            yield Path(directory) / "figure.png"
    else:
        yield public_dir() / rel
