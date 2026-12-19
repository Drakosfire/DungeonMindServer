"""Edition-bound passages for Buddy's own writer. No generation or saved state."""
import hashlib
import json
import re

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from typing import Annotated


class EvidenceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    book: str = Field(pattern=r"^[A-Za-z0-9_-]{1,96}$")
    edition: str = Field(pattern=r"^[0-9a-f]{64}$")
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=800)]


def digest(parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def edition_id(book, data):
    return digest([book, data["metadata_sha256"], data["mpnet_index_sha256"]])


def catalog(manifest):
    return [{
        "book": book, "title": data["title"],
        "edition": edition_id(book, data),
    } for book, data in manifest.books.items() if re.fullmatch(r"[A-Za-z0-9_-]{1,96}", book)]


def passages(loader, query):
    hits = {}
    for result in loader.retrieve_relevant_resources(query.question, 12):
        chunk = result["chunk"]
        text = chunk.get("content")
        if not isinstance(text, str) or not text.strip() or len(text) > 8192:
            continue
        page = chunk.get("printed_page") or chunk.get("page")
        section = chunk.get("section") or chunk.get("sections") or ""
        passage = {"page": str(page)[:32] if page else None,
                   "section": str(section)[:500], "text": text}
        key = digest([query.edition, passage])
        hits[key] = {"id": key, **passage}
    return {"edition": query.edition, "passages": list(hits.values())}
