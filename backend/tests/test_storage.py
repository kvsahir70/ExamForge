"""Regression test for persistence on diskless hosts."""
import pymupdf
import pytest

from app import storage
from app.db import SessionLocal
from app.models import Document, DocumentAsset


@pytest.mark.skipif(not storage.durable_enabled(), reason="Run with STORAGE_BACKEND=database or s3")
def test_durable_pdf_and_figure_survive_without_files(client, admin_headers, sample_pdf):
    uploaded = client.post(
        "/api/documents",
        data={"title": "Storage regression", "kind": "pyq"},
        files={"file": ("sample.pdf", sample_pdf.read_bytes(), "application/pdf")},
        headers=admin_headers,
    )
    assert uploaded.status_code == 200, uploaded.text
    doc_id = uploaded.json()["id"]
    with SessionLocal() as db:
        doc = db.get(Document, doc_id)
        assert doc.file_path == (storage.OBJECT_PDF if storage.object_enabled() else storage.DATABASE_PDF)
        if storage.object_enabled():
            assert db.get(DocumentAsset, (doc_id, storage.PDF_KEY)) is None
        assert storage.get_asset(db, doc_id, storage.PDF_KEY) == sample_pdf.read_bytes()
        with storage.pdf_source(db, doc) as path, pymupdf.open(path) as pdf:
            image = pdf[0].get_pixmap(dpi=20).tobytes("png")
        key = f"figures/doc_{doc_id}/q0000_0.png"
        storage.put_asset(db, doc_id, key, image)
        db.commit()

    assert client.get(f"/api/documents/{doc_id}/pages/1.png", headers=admin_headers).status_code == 200
    assert client.get("/files/" + key).content == image
    assert client.get(f"/files/figures/doc_{doc_id}/source.pdf").status_code == 404

    assert client.delete(f"/api/documents/{doc_id}", headers=admin_headers).status_code == 204
    with SessionLocal() as db:
        assert db.get(DocumentAsset, (doc_id, storage.PDF_KEY)) is None
        assert db.get(DocumentAsset, (doc_id, key)) is None
    if storage.object_enabled():
        assert storage._get_object(doc_id, storage.PDF_KEY) is None
        assert storage._get_object(doc_id, key) is None
