"""Spec 041 AC-8..AC-10: embeddings da Gold no pgvector, incrementais, e o retriever pgvector."""

import dataclasses
import hashlib
import math
import re

import pytest

from rag_cognus.config import Settings
from rag_cognus.db import EMBED_DIM
from rag_cognus.vectors import PgVectorIndex, check_dimensions


class FakeEmbeddings:
    """Saco de palavras com hash em 768 dimensões; conta as chamadas (nada de Ollama)."""

    def __init__(self, dim=EMBED_DIM):
        self.dim, self.documents, self.queries = dim, 0, 0

    def _vector(self, text):
        values = [0.0] * self.dim
        for word in re.findall(r"\w+", text.casefold()):
            values[int(hashlib.md5(word.encode()).hexdigest(), 16) % self.dim] += 1.0
        norm = math.sqrt(sum(v * v for v in values)) or 1.0
        return [v / norm for v in values]

    def embed_documents(self, texts):
        self.documents += len(texts)
        return [self._vector(t) for t in texts]

    def embed_query(self, text):
        self.queries += 1
        return self._vector(text)


def test_check_dimensions_rejects_wrong_size():  # AC-10
    check_dimensions([[0.0] * EMBED_DIM])
    with pytest.raises(ValueError, match="768"):
        check_dimensions([[0.0] * EMBED_DIM, [0.0] * 512])


@pytest.mark.postgres
def test_sync_is_incremental(documents, pg_url):  # AC-8
    fake = FakeEmbeddings()
    index = PgVectorIndex(pg_url, fake, "fake-embed")
    assert index.sync(documents) == {
        "novos": 3,
        "alterados": 0,
        "metadados": 0,
        "iguais": 0,
        "inativados": 0,
    }
    assert fake.documents == 3
    assert index.sync(documents)["iguais"] == 3
    assert fake.documents == 3  # nada novo: nenhuma chamada ao embedder
    changed = [documents[0].model_copy(update={"page_content": "Outro texto sobre pausas."})]
    meta = documents[1].model_copy(deep=True)
    meta.metadata["title"] = "novo título"
    stats = index.sync(changed + [meta], deactivate_missing=True)
    assert stats == {"novos": 0, "alterados": 1, "metadados": 1, "iguais": 0, "inativados": 1}
    assert fake.documents == 4
    # Trocar o modelo de embedding re-embute tudo.
    other = PgVectorIndex(pg_url, fake, "outro-modelo")
    assert other.sync(documents)["alterados"] == 3
    index.close()
    other.close()


@pytest.mark.postgres
def test_wrong_dimension_fails_before_writing(documents, pg_url):  # AC-10
    index = PgVectorIndex(pg_url, FakeEmbeddings(dim=512), "fake-embed")
    with pytest.raises(ValueError, match="768"):
        index.sync(documents)
    assert index.count() == 0
    index.close()


@pytest.mark.postgres
def test_pgvector_retriever_matches_dense_contract(documents, pg_url):  # AC-9
    from rag_cognus.retrieval import GoldRetriever

    settings = dataclasses.replace(
        Settings(), backend="pgvector", database_url=pg_url, dense_min_score=0.0
    )
    retriever = GoldRetriever(documents, settings, embeddings=FakeEmbeddings())
    hits = retriever.search("storytelling oratória apresentação", k=2)
    assert hits[0].id == "a" and len(hits) == 2
    assert hits[0].metadata == documents[0].metadata
    only = retriever.search("storytelling saúde", niche="voz_saude_vocal")
    assert [d.id for d in only] == ["b"]
    strict = dataclasses.replace(settings, dense_min_score=0.99)
    picky = GoldRetriever(documents, strict, embeddings=FakeEmbeddings())
    assert picky.search("storytelling oratória") == []
    with pytest.raises(ValueError, match="Nicho"):
        retriever.search("x", niche="inexistente")
    traced = retriever.retrieve("rouquidão saúde vocal")
    assert traced[0].metadata["doc_uri"] == "https://example.org/b"
    # Trecho fora dos documentos deste retriever não aparece (snapshot novo sem ele).
    smaller = GoldRetriever(documents[1:], settings, embeddings=FakeEmbeddings())
    assert "a" not in {d.id for d in smaller.search("storytelling oratória apresentação")}


@pytest.mark.postgres
def test_retriever_start_does_not_reembed(documents, pg_url):  # AC-8
    from rag_cognus.retrieval import GoldRetriever

    settings = dataclasses.replace(Settings(), backend="pgvector", database_url=pg_url)
    GoldRetriever(documents, settings, embeddings=FakeEmbeddings())
    fake = FakeEmbeddings()
    GoldRetriever(documents, settings, embeddings=fake)
    assert fake.documents == 0
