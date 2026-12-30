"""Document loading and chunking.

Source documents are Markdown files with YAML front-matter carrying the
metadata used for filtering and access control:

    ---
    id: INC-2025-007
    title: Card authorisation outage
    department: payments
    document_type: incident
    access_level: internal
    created_date: 2025-03-04
    ---

Chunks follow the document's own section structure (`## heading`) because
sections are the unit people cite ("see the Root Cause section"). Long
sections are split further on paragraph boundaries. Every chunk carries its
document metadata plus `section`, so citations can point at a section.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml

MAX_CHUNK_CHARS = 1200


@dataclass
class Chunk:
    chunk_id: str               # "<doc_id>#<n>" - also the citation key
    doc_id: str
    text: str
    metadata: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        return self.metadata.get("title", self.doc_id)


@dataclass
class Document:
    doc_id: str
    title: str
    body: str
    metadata: dict


def _date_to_int(value) -> int:
    if isinstance(value, date):
        return int(value.strftime("%Y%m%d"))
    return int(str(value).replace("-", "")[:8])


def parse_document(path: Path) -> Document:
    raw = path.read_text(encoding="utf-8")
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", raw, flags=re.DOTALL)
    if not match:
        raise ValueError(f"{path.name}: missing front-matter")
    meta = yaml.safe_load(match.group(1)) or {}
    for required in ("id", "title", "department", "document_type", "access_level", "created_date"):
        if required not in meta:
            raise ValueError(f"{path.name}: front-matter missing '{required}'")
    created = meta["created_date"]
    metadata = {
        "doc_id": str(meta["id"]),
        "title": str(meta["title"]),
        "department": str(meta["department"]),
        "document_type": str(meta["document_type"]),
        "access_level": str(meta["access_level"]),
        "created_date": created.isoformat() if isinstance(created, date) else str(created),
        "created_ts": _date_to_int(created),
        "tags": [str(t) for t in meta.get("tags", [])],
        "source": path.name,
    }
    return Document(metadata["doc_id"], metadata["title"], match.group(2).strip(), metadata)


def _split_long(text: str) -> list[str]:
    if len(text) <= MAX_CHUNK_CHARS:
        return [text]
    parts, current = [], ""
    for paragraph in re.split(r"\n\s*\n", text):
        if current and len(current) + len(paragraph) > MAX_CHUNK_CHARS:
            parts.append(current.strip())
            current = ""
        current += paragraph + "\n\n"
    if current.strip():
        parts.append(current.strip())
    return parts


def chunk_document(doc: Document) -> list[Chunk]:
    sections = re.split(r"(?m)^(?=## )", doc.body)
    chunks: list[Chunk] = []
    for section in sections:
        section = section.strip()
        if not section:
            continue
        heading_match = re.match(r"## (.+)", section)
        heading = heading_match.group(1).strip() if heading_match else "Overview"
        for piece in _split_long(section):
            n = len(chunks)
            # Prefix the title so each chunk is self-describing for both BM25 and embeddings.
            text = f"{doc.title} - {heading}\n{piece}"
            chunks.append(Chunk(f"{doc.doc_id}#{n}", doc.doc_id, text, {**doc.metadata, "section": heading, "chunk_index": n}))
    return chunks


def load_corpus(docs_dir: Path) -> tuple[list[Document], list[Chunk]]:
    documents = [parse_document(p) for p in sorted(docs_dir.glob("*.md"))]
    chunks = [c for d in documents for c in chunk_document(d)]
    return documents, chunks
