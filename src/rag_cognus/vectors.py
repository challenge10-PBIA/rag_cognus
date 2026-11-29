"""Spec 041 §4: embeddings da Gold no pgvector (`ml.gold_chunks`), com sync incremental.

Só re-embute trecho novo, com texto alterado ou com outro modelo de embedding; trecho que
sumiu do snapshot fica `active = false` (nunca é apagado). Busca exata por cosseno: com
poucos milhares de linhas é rápida e o filtro de nicho nunca perde resultado (sem HNSW).
"""

from __future__ import annotations

import hashlib
import json

from langchain_core.documents import Document

from rag_cognus import db

BATCH = 16  # o tokenizer do servidor local pode falhar em requisições muito grandes


def content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_dimensions(vectors: list[list[float]]) -> None:
    for vector in vectors:
        if len(vector) != db.EMBED_DIM:
            raise ValueError(
                f"O modelo de embedding devolveu {len(vector)} dimensões; a coluna "
                f"ml.gold_chunks.embedding tem {db.EMBED_DIM}. Use embeddinggemma ou crie "
                "uma migração para a nova dimensão."
            )


def _nichos(metadata: dict) -> list[str]:
    return list(json.loads(metadata.get("nichos_json", "[]")))


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class PgVectorIndex:
    def __init__(self, url: str, embedder, embed_model: str):
        from pgvector.psycopg import register_vector

        with db.connect(url, autocommit=True) as conn:
            db.migrate(conn, components=("ml",))
        self.embedder = embedder
        self.embed_model = embed_model
        self._pool = db.open_pool(url, max_size=2, configure=register_vector)

    def close(self) -> None:
        self._pool.close()

    def count(self) -> int:
        with self._pool.connection() as conn:
            return conn.execute("SELECT count(*) FROM ml.gold_chunks").fetchone()[0]

    def sync(
        self,
        documents: list[Document],
        *,
        snapshot_sha256: str | None = None,
        deactivate_missing: bool = False,
    ) -> dict:
        from pgvector import Vector
        from psycopg.types.json import Json

        with self._pool.connection() as conn:
            existing = {
                row[0]: row[1:]
                for row in conn.execute(
                    "SELECT chunk_id, content_sha256, embed_model, active, metadata "
                    "FROM ml.gold_chunks"
                )
            }
        stats = dict.fromkeys(("novos", "alterados", "metadados", "iguais", "inativados"), 0)
        to_embed, to_touch = [], []
        for doc in documents:
            cid = doc.metadata["chunk_id"]
            digest = content_sha256(doc.page_content)
            old = existing.get(cid)
            if old is None:
                stats["novos"] += 1
                to_embed.append((doc, digest))
            elif old[0] != digest or old[1] != self.embed_model:
                stats["alterados"] += 1
                to_embed.append((doc, digest))
            elif not old[2] or _canonical(old[3]) != _canonical(doc.metadata):
                stats["metadados"] += 1
                to_touch.append(doc)
            else:
                stats["iguais"] += 1
        # Embute tudo antes de gravar: dimensão errada falha sem escrever nada (AC-10).
        vectors = []
        for start in range(0, len(to_embed), BATCH):
            batch = [doc.page_content for doc, _ in to_embed[start : start + BATCH]]
            vectors += self.embedder.embed_documents(batch)
        check_dimensions(vectors)
        keep = {doc.metadata["chunk_id"] for doc in documents}
        missing = [cid for cid, old in existing.items() if old[2] and cid not in keep]
        with self._pool.connection() as conn, conn.transaction():
            for (doc, digest), vector in zip(to_embed, vectors, strict=True):
                m = doc.metadata
                conn.execute(
                    "INSERT INTO ml.gold_chunks (chunk_id, doc_id, doc_version, title, "
                    "source_url, page_content, metadata, nichos, content_sha256, "
                    "snapshot_sha256, active, embed_model, embedding) VALUES "
                    "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, true, %s, %s) "
                    "ON CONFLICT (chunk_id) DO UPDATE SET doc_id = excluded.doc_id, "
                    "doc_version = excluded.doc_version, title = excluded.title, "
                    "source_url = excluded.source_url, page_content = excluded.page_content, "
                    "metadata = excluded.metadata, nichos = excluded.nichos, "
                    "content_sha256 = excluded.content_sha256, "
                    "snapshot_sha256 = excluded.snapshot_sha256, active = true, "
                    "embed_model = excluded.embed_model, embedding = excluded.embedding, "
                    "embedded_at = now(), updated_at = now()",
                    (
                        m["chunk_id"],
                        m.get("doc_id"),
                        m.get("doc_version"),
                        m.get("title"),
                        m.get("source_url"),
                        doc.page_content,
                        Json(m),
                        _nichos(m),
                        digest,
                        snapshot_sha256,
                        self.embed_model,
                        Vector(vector),
                    ),
                )
            for doc in to_touch:
                m = doc.metadata
                conn.execute(
                    "UPDATE ml.gold_chunks SET metadata = %s, nichos = %s, title = %s, "
                    "source_url = %s, doc_id = %s, doc_version = %s, active = true, "
                    "snapshot_sha256 = COALESCE(%s, snapshot_sha256), updated_at = now() "
                    "WHERE chunk_id = %s",
                    (
                        Json(m),
                        _nichos(m),
                        m.get("title"),
                        m.get("source_url"),
                        m.get("doc_id"),
                        m.get("doc_version"),
                        snapshot_sha256,
                        m["chunk_id"],
                    ),
                )
            if deactivate_missing and missing:
                conn.execute(
                    "UPDATE ml.gold_chunks SET active = false, updated_at = now() "
                    "WHERE chunk_id = ANY(%s)",
                    (missing,),
                )
                stats["inativados"] = len(missing)
        return stats

    def search(
        self, query: str, ids: list[str], niche: str | None, k: int
    ) -> list[tuple[str, float]]:
        """(chunk_id, similaridade cosseno) dos trechos ativos entre `ids`, melhor primeiro."""
        from pgvector import Vector

        vector = self.embedder.embed_query(query)
        check_dimensions([vector])
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT chunk_id, 1 - (embedding <=> %(q)s) AS score FROM ml.gold_chunks "
                "WHERE active AND embed_model = %(model)s AND chunk_id = ANY(%(ids)s) "
                "AND (%(niche)s::text IS NULL OR nichos @> ARRAY[%(niche)s::text]) "
                "ORDER BY embedding <=> %(q)s, chunk_id LIMIT %(k)s",
                {
                    "q": Vector(vector),
                    "model": self.embed_model,
                    "ids": ids,
                    "niche": niche,
                    "k": k,
                },
            ).fetchall()
        return [(cid, float(score)) for cid, score in rows]
