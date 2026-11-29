"""Retrieval against real PostgreSQL + pgvector (deterministic hash embedder; no network)."""

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from app.database import migrate
from app.settings import Settings
from investigation.rag import (
    CHUNKER_VERSION,
    Document,
    Retriever,
    chunk,
    evaluate,
    index_id,
    ingest,
    load_corpus,
)
from investigation.settings import InvestigationSettings

pytestmark = pytest.mark.integration


@pytest.fixture
def rag():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    migrate(Settings(database_url=url, merchant_api_keys={"rag": "rag-test-key-at-least-24-chars"}, _env_file=None))
    settings = InvestigationSettings(database_url=url, _env_file=None)
    connection = psycopg.connect(url, autocommit=True, row_factory=psycopg.rows.dict_row)
    created = []
    yield settings, connection, created
    for doc_id in created:
        connection.execute("DELETE FROM rag_embeddings WHERE chunk_id IN (SELECT chunk_id FROM rag_chunks WHERE doc_id=%s)",
                           (doc_id,))
        connection.execute("DELETE FROM rag_chunks WHERE doc_id=%s", (doc_id,))
        connection.execute("DELETE FROM rag_documents WHERE doc_id=%s", (doc_id,))
    connection.execute("DELETE FROM rag_embeddings WHERE index_id LIKE 'hash:feature-hash-v1:16:%'")
    connection.execute("DELETE FROM rag_indexes WHERE index_id LIKE 'hash:feature-hash-v1:16:%'")
    connection.close()


def test_corpus_is_labeled_synthetic_with_provenance():
    documents = load_corpus(Path("rag/corpus"))
    assert len(documents) == 6
    assert all(d.synthetic and d.license == "CC0-1.0" and "Synthetic" in d.source for d in documents)
    assert len({d.doc_id for d in documents}) == 6


def test_ingestion_is_repeatable_and_versioned(rag):
    settings, connection, _ = rag
    corpus = load_corpus(Path("rag/corpus"))
    ingest(settings, connection, corpus)  # may already exist from earlier runs
    again = ingest(settings, connection, corpus)
    assert (again["documents_new"], again["chunks_new"], again["embeddings_new"]) == (0, 0, 0)
    assert again["documents_unchanged"] == 6
    changed = Document(**{**corpus[0].__dict__, "body": corpus[0].body + "\nEdited.\n"})
    with pytest.raises(ValueError, match="increase its version"):
        ingest(settings, connection, [changed])
    ids = [r["chunk_id"] for r in connection.execute(
        "SELECT chunk_id FROM rag_chunks WHERE doc_id=%s ORDER BY ordinal", (corpus[0].doc_id,)).fetchall()]
    assert ids == [f"{corpus[0].doc_id}@v1#{CHUNKER_VERSION}:{n}" for n in range(len(chunk(corpus[0])))]


def test_new_version_supersedes_old_in_retrieval(rag):
    settings, connection, created = rag
    doc_id = f"test-doc-{uuid4().hex[:8]}"
    created.append(doc_id)
    base = {"doc_id": doc_id, "title": "Zebra procedure", "source": "test", "license": "CC0-1.0", "synthetic": True}
    ingest(settings, connection, [Document(version=1, body="## Zebra\nzebra quokka version one\n", **base)])
    ingest(settings, connection, [Document(version=2, body="## Zebra\nzebra quokka version two\n", **base)])
    results = Retriever(settings).search(connection, "zebra quokka", 5)
    mine = [r for r in results if r["doc_id"] == doc_id]
    assert [r["version"] for r in mine] == [2]


def test_indexes_never_mix_embedding_dimensions(rag):
    settings, connection, _ = rag
    small = InvestigationSettings(database_url=settings.database_url, embedding_dimensions=16, _env_file=None)
    corpus = load_corpus(Path("rag/corpus"))[:1]
    ingest(small, connection, corpus)
    assert index_id(small) != index_id(settings)
    rows = connection.execute("SELECT DISTINCT dimensions FROM rag_embeddings WHERE index_id=%s",
                              (index_id(small),)).fetchall()
    assert [r["dimensions"] for r in rows] == [16]
    chunk_id = connection.execute(  # a chunk not yet embedded in the small index
        "SELECT chunk_id FROM rag_chunks c WHERE NOT EXISTS (SELECT 1 FROM rag_embeddings e WHERE e.index_id=%s "
        "AND e.chunk_id=c.chunk_id) LIMIT 1", (index_id(small),)).fetchone()["chunk_id"]
    with pytest.raises(psycopg.errors.CheckViolation):  # a 3-dimension vector in a 16-dimension index
        connection.execute("INSERT INTO rag_embeddings (index_id, chunk_id, dimensions, embedding) "
                           "VALUES (%s, %s, 16, '[1,2,3]'::vector)", (index_id(small), chunk_id))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):  # dimensions must match the index definition
        connection.execute("INSERT INTO rag_embeddings (index_id, chunk_id, dimensions, embedding) "
                           "VALUES (%s, %s, 3, '[1,2,3]'::vector)", (index_id(small), chunk_id))
    connection.execute("DELETE FROM rag_embeddings WHERE index_id=%s", (index_id(small),))


def test_unknown_index_is_an_error(rag):
    settings, connection, _ = rag
    other = InvestigationSettings(database_url=settings.database_url, embedding_dimensions=24, _env_file=None)
    with pytest.raises(LookupError, match="has not been ingested"):
        Retriever(other).search(connection, "anything", 3)


def test_retrieval_evaluation_reports_actual_scores(rag):
    settings, connection, _ = rag
    ingest(settings, connection, load_corpus(Path("rag/corpus")))
    report = evaluate(settings, connection, Path("rag/eval_queries.json"), k=3)
    assert report["queries"] == 14
    # Recorded, not tuned: the lexical hash baseline must find most labeled documents.
    assert report["recall_at_3"] >= 0.7, report
