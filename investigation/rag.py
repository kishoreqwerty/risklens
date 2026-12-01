"""Playbook ingestion and retrieval with PostgreSQL + pgvector.

    python -m investigation.rag ingest     # repeatable; refuses changed content under an existing version
    python -m investigation.rag eval       # recall@k / MRR on rag/eval_queries.json
    python -m investigation.rag status

Identity and versioning:
- Document: (doc_id, version) from front matter; content_sha256 must stay identical for a version.
- Chunk: {doc_id}@v{version}#{CHUNKER_VERSION}:{ordinal}; deterministic heading-based chunking.
- Index: {provider}:{model}:{dimensions}:{CHUNKER_VERSION}. Retrieval only compares vectors of
  the configured index, and only the latest ingested version of each document is searched.
"""

import argparse
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from investigation.embeddings import make_embedder, vector_literal
from investigation.settings import InvestigationSettings
from observability import tracing

CHUNKER_VERSION = "headings-v1"
MAX_CHUNK_CHARS = 1200
REQUIRED = ("doc_id", "version", "title", "source", "license", "synthetic")


@dataclass(frozen=True)
class Document:
    doc_id: str
    version: int
    title: str
    source: str
    license: str
    synthetic: bool
    body: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body.encode()).hexdigest()


def parse_document(text: str) -> Document:
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.DOTALL)
    if not match:
        raise ValueError("Missing front matter")
    meta = dict(line.split(":", 1) for line in match.group(1).splitlines() if line.strip())
    meta = {k.strip(): v.strip() for k, v in meta.items()}
    missing = [k for k in REQUIRED if k not in meta]
    if missing:
        raise ValueError(f"Front matter missing {missing}")
    if not re.fullmatch(r"[a-z0-9-]+", meta["doc_id"]):
        raise ValueError("doc_id must be lowercase letters, digits and dashes")
    return Document(meta["doc_id"], int(meta["version"]), meta["title"], meta["source"], meta["license"],
                    meta["synthetic"].lower() == "true", match.group(2).strip() + "\n")


def chunk(document: Document) -> list[tuple[str, str]]:
    """(heading, text) chunks: one per '## ' section, split further at paragraphs if long."""
    chunks = []
    for section in re.split(r"\n(?=## )", document.body):
        lines = section.strip().splitlines()
        if not lines:
            continue
        heading = lines[0].lstrip("# ").strip()
        paragraphs = [p.strip() for p in "\n".join(lines[1:]).split("\n\n") if p.strip()]
        if not paragraphs:
            continue
        current = ""
        for paragraph in paragraphs:
            if current and len(current) + len(paragraph) + 2 > MAX_CHUNK_CHARS:
                chunks.append((heading, current))
                current = paragraph
            else:
                current = f"{current}\n\n{paragraph}" if current else paragraph
        chunks.append((heading, current))
    return chunks


def index_id(settings) -> str:
    return f"{settings.embedding_provider}:{settings.embedding_model}:{settings.embedding_dimensions}:{CHUNKER_VERSION}"


def connect(settings):
    return psycopg.connect(settings.database_url, row_factory=dict_row, connect_timeout=settings.db_connect_timeout)


def ingest(settings, connection, documents: list[Document]) -> dict:
    embedder = make_embedder(settings)
    current = index_id(settings)
    counts = {"documents_new": 0, "documents_unchanged": 0, "chunks_new": 0, "embeddings_new": 0}
    with connection.transaction():
        connection.execute(
            "INSERT INTO rag_indexes (index_id, embedding_provider, embedding_model, dimensions, chunker_version) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (index_id) DO NOTHING",
            (current, embedder.provider, embedder.model, embedder.dimensions, CHUNKER_VERSION))
        for document in documents:
            existing = connection.execute("SELECT content_sha256 FROM rag_documents WHERE doc_id=%s AND version=%s",
                                          (document.doc_id, document.version)).fetchone()
            if existing and existing["content_sha256"] != document.sha256:
                raise ValueError(f"{document.doc_id} v{document.version} changed; increase its version")
            if existing:
                counts["documents_unchanged"] += 1
            else:
                connection.execute(
                    "INSERT INTO rag_documents (doc_id, version, title, source, license, synthetic, content_sha256) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (document.doc_id, document.version, document.title, document.source, document.license,
                     document.synthetic, document.sha256))
                counts["documents_new"] += 1
            pieces = chunk(document)
            ids = [f"{document.doc_id}@v{document.version}#{CHUNKER_VERSION}:{n}" for n in range(len(pieces))]
            for chunk_id, ordinal, (heading, text) in zip(ids, range(len(pieces)), pieces, strict=True):
                inserted = connection.execute(
                    "INSERT INTO rag_chunks (chunk_id, doc_id, version, chunker_version, ordinal, heading, text, "
                    "text_sha256) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (chunk_id) DO NOTHING RETURNING chunk_id",
                    (chunk_id, document.doc_id, document.version, CHUNKER_VERSION, ordinal, heading, text,
                     hashlib.sha256(text.encode()).hexdigest())).fetchone()
                counts["chunks_new"] += inserted is not None
            missing = [row["chunk_id"] for row in connection.execute(
                "SELECT c.chunk_id FROM rag_chunks c WHERE c.chunk_id = ANY(%s) AND NOT EXISTS "
                "(SELECT 1 FROM rag_embeddings e WHERE e.index_id=%s AND e.chunk_id=c.chunk_id)",
                (ids, current)).fetchall()]
            if missing:
                texts = {r["chunk_id"]: f"{document.title}. {r['heading']}. {r['text']}" for r in connection.execute(
                    "SELECT chunk_id, heading, text FROM rag_chunks WHERE chunk_id = ANY(%s)", (missing,)).fetchall()}
                vectors = embedder.embed([texts[c] for c in missing])
                for chunk_id, vector in zip(missing, vectors, strict=True):
                    connection.execute(
                        "INSERT INTO rag_embeddings (index_id, chunk_id, dimensions, embedding) "
                        "VALUES (%s,%s,%s,%s::vector)", (current, chunk_id, embedder.dimensions, vector_literal(vector)))
                counts["embeddings_new"] += len(missing)
    return {"index_id": current, **counts}


def load_corpus(directory: Path) -> list[Document]:
    return [parse_document(path.read_text()) for path in sorted(Path(directory).glob("*.md"))]


class Retriever:
    """Searches the configured index. Raises if that index has not been ingested."""

    def __init__(self, settings, embedder=None):
        self.settings = settings
        self.embedder = embedder or make_embedder(settings)
        self.index_id = index_id(settings)

    def corpus_versions(self, connection) -> list[dict]:
        return connection.execute(
            "SELECT d.doc_id, max(d.version) AS version FROM rag_documents d JOIN rag_chunks c "
            "ON c.doc_id=d.doc_id AND c.version=d.version JOIN rag_embeddings e ON e.chunk_id=c.chunk_id "
            "WHERE e.index_id=%s GROUP BY d.doc_id ORDER BY d.doc_id", (self.index_id,)).fetchall()

    def search(self, connection, query: str, k: int) -> list[dict]:
        # The query text is never put on the span (it can contain the analyst's question).
        with tracing.span("retrieval.search", {"retrieval.k": k, "retrieval.index": self.index_id}) as current:
            results = self._search(connection, query, k)
            tracing.set_attributes(current, {"retrieval.results": len(results)})
            return results

    def _search(self, connection, query: str, k: int) -> list[dict]:
        index = connection.execute("SELECT dimensions FROM rag_indexes WHERE index_id=%s",
                                   (self.index_id,)).fetchone()
        if index is None:
            raise LookupError(f"Retrieval index {self.index_id} has not been ingested")
        vector = self.embedder.embed([query])[0]
        if len(vector) != index["dimensions"]:
            raise ValueError("Query embedding dimensions do not match the index")
        literal = vector_literal(vector)
        return connection.execute(
            "WITH latest AS (SELECT c.doc_id, max(c.version) AS version FROM rag_chunks c JOIN rag_embeddings e "
            "ON e.chunk_id = c.chunk_id AND e.index_id = %s GROUP BY c.doc_id) "
            "SELECT c.chunk_id, c.doc_id, c.version, c.heading, c.text, d.title, d.source, d.license, d.synthetic, "
            "1 - (e.embedding <=> %s::vector) AS score FROM rag_embeddings e "
            "JOIN rag_chunks c ON c.chunk_id = e.chunk_id "
            "JOIN latest l ON l.doc_id = c.doc_id AND l.version = c.version "
            "JOIN rag_documents d ON d.doc_id = c.doc_id AND d.version = c.version "
            "WHERE e.index_id = %s ORDER BY e.embedding <=> %s::vector, c.chunk_id LIMIT %s",
            (self.index_id, literal, self.index_id, literal, k)).fetchall()


def evaluate(settings, connection, path: Path, k: int = 3) -> dict:
    queries = json.loads(path.read_text())["queries"]
    retriever = Retriever(settings)
    hits, reciprocal = 0, 0.0
    misses = []
    for item in queries:
        results = retriever.search(connection, item["query"], k)
        docs = [r["doc_id"] for r in results]
        rank = next((i + 1 for i, d in enumerate(docs) if d in item["relevant"]), None)
        hits += rank is not None
        reciprocal += 1 / rank if rank else 0.0
        if rank is None:
            misses.append({"query": item["query"], "relevant": item["relevant"], "retrieved": docs})
    return {"index_id": retriever.index_id, "queries": len(queries), "k": k,
            f"recall_at_{k}": hits / len(queries), "mrr": reciprocal / len(queries), "misses": misses}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["ingest", "eval", "status"])
    parser.add_argument("--k", type=int, default=3)
    args = parser.parse_args()
    settings = InvestigationSettings()
    with connect(settings) as connection:
        if args.command == "ingest":
            result = ingest(settings, connection, load_corpus(Path(settings.rag_corpus_dir)))
        elif args.command == "eval":
            result = evaluate(settings, connection, Path("rag/eval_queries.json"), args.k)
        else:
            result = {"index_id": index_id(settings),
                      "corpus": [dict(r) for r in Retriever(settings).corpus_versions(connection)]}
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
