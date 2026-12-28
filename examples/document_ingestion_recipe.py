"""
Document Ingestion Recipe -- From a PDF to Searchable Chunks

Kirak's Vector module starts at text: upsert() embeds and stores it. Getting text out of
PDFs, Word files or HTML is left to your application, because the right parser and chunk
size depend on your documents. This recipe uses Unstructured; Docling, LlamaIndex readers
or LangChain document loaders fit the same slot.

    file --(Unstructured)--> text --(chunk_text)--> chunks --(kirak.vector.upsert)--> index

Prerequisites:
    pip install "unstructured[pdf]"   # plus system packages for some formats (poppler, tesseract)

Uses the index and providers from vector_rag.py (create the index there first). Then:

    POST /api/kb/ingest   (admin; multipart form with a "file" field)

Chunk size is a trade-off: small chunks retrieve precisely but lose context, large ones
cost more tokens per search. 1,000 characters with 200 of overlap is a common start.

On Amazon S3 Vectors, filterable metadata is size-limited: list "text" in the store's
non_filterable_metadata_keys so long chunks fit.
"""

import logging
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from fastapi import File, Request, UploadFile

from kirak import create_kirak_app
from kirak.core.context import set_request_context

logging.basicConfig(level=logging.INFO)

INDEX = "knowledge-base"
CHUNK_SIZE = 1000
CHUNK_OVERLAP = 200
UPSERT_BATCH = 100


def extract_text(path: Path) -> str:
    """Pull the plain text out of any file type Unstructured understands."""
    from unstructured.partition.auto import partition  # imported here: optional dependency

    return "\n\n".join(element.text for element in partition(filename=str(path)) if element.text)


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> List[str]:
    """Split text into overlapping windows of about `size` characters, breaking at whitespace."""
    chunks: List[str] = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            space = text.rfind(" ", start + size - overlap, end)
            if space > start:
                end = space
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return chunks


async def ingest(vector: Any, path: Path, source: str, index: str = INDEX) -> Dict[str, Any]:
    """Extract, chunk and upsert one file. Chunk ids are "<source>-<n>", so re-ingesting replaces them."""
    chunks = chunk_text(extract_text(path))
    for start in range(0, len(chunks), UPSERT_BATCH):
        batch = chunks[start:start + UPSERT_BATCH]
        await vector.upsert({
            "index": index,
            "vectors": [
                {"id": f"{source}-{start + i}", "text": chunk,
                 "metadata": {"source": source, "chunk": start + i, "text": chunk}}
                for i, chunk in enumerate(batch)
            ],
        })
    return {"source": source, "chunks": len(chunks)}


app = create_kirak_app(
    models_path="./models/",
)


@app.post("/api/kb/ingest")
async def ingest_file(request: Request, file: UploadFile = File(...)):
    """Ingest an uploaded document (admin or system caller)."""
    set_request_context(request)  # lets the Vector module identify the caller
    suffix = Path(file.filename or "upload").suffix
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"upload{suffix}"
        path.write_bytes(await file.read())
        return await ingest(app.get_kirak().vector, path, source=Path(file.filename or "upload").stem)


if __name__ == "__main__":
    import uvicorn

    print("Document Ingestion Recipe")
    print("Docs: http://localhost:8000/docs")
    print("pip install 'unstructured[pdf]', create the index with vector_rag.py, then POST a file to /api/kb/ingest")
    uvicorn.run("document_ingestion_recipe:app", host="0.0.0.0", port=8000, reload=True)
