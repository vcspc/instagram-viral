"""Armazenamento vetorial persistente e busca por similaridade em SQLite com NumPy."""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import logging
from pathlib import Path
import sqlite3
import numpy as np
from src.rag.models import DocumentChunk, DocumentMeta, RetrievedChunk

logger = logging.getLogger(__name__)


class VectorStore:
    """Banco vetorial leve e persistente utilizando SQLite e álgebra vetorial NumPy."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connection(self):
        """Context manager que sempre fecha a conexão SQLite ao finalizar para evitar locks."""
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        """Cria as tabelas de documentos e chunks vetoriais caso não existam."""
        with self._connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT UNIQUE NOT NULL,
                    content_hash TEXT NOT NULL,
                    uploaded_at TEXT NOT NULL,
                    char_count INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    char_length INTEGER NOT NULL,
                    embedding BLOB NOT NULL,
                    FOREIGN KEY (doc_id) REFERENCES documents (id) ON DELETE CASCADE
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_doc_id ON chunks (doc_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_filename ON chunks (filename)")

    def add_document(
        self,
        filename: str,
        content: str,
        chunks: list[str],
        embeddings: list[list[float]],
    ) -> DocumentMeta:
        """Insere ou substitui um documento e seus chunks com vetores associados."""
        if len(chunks) != len(embeddings):
            raise ValueError("A quantidade de chunks e de embeddings deve ser idêntica.")

        clean_filename = Path(filename).name
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        uploaded_at = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

        with self._connection() as conn:
            # Remove versão anterior se o mesmo nome já existia
            cur = conn.cursor()
            cur.execute("SELECT id FROM documents WHERE filename = ?", (clean_filename,))
            row = cur.fetchone()
            if row:
                doc_id = row["id"]
                conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
                conn.execute(
                    """
                    UPDATE documents
                    SET content_hash = ?, uploaded_at = ?, char_count = ?, chunk_count = ?
                    WHERE id = ?
                    """,
                    (content_hash, uploaded_at, len(content), len(chunks), doc_id),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO documents (filename, content_hash, uploaded_at, char_count, chunk_count)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (clean_filename, content_hash, uploaded_at, len(content), len(chunks)),
                )
                doc_id = cur.lastrowid

            # Insere os chunks com os vetores serializados em bytes float32
            chunk_records = []
            for idx, (chunk_text, emb_values) in enumerate(zip(chunks, embeddings, strict=False)):
                vec_arr = np.array(emb_values, dtype=np.float32)
                chunk_records.append((
                    doc_id,
                    clean_filename,
                    idx,
                    chunk_text,
                    len(chunk_text),
                    vec_arr.tobytes(),
                ))

            conn.executemany(
                """
                INSERT INTO chunks (doc_id, filename, chunk_index, content, char_length, embedding)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                chunk_records,
            )

        logger.info(f"Documento '{clean_filename}' indexado com {len(chunks)} fragmentos.")
        return DocumentMeta(
            id=doc_id,
            filename=clean_filename,
            uploaded_at=uploaded_at,
            char_count=len(content),
            chunk_count=len(chunks),
        )

    def delete_document(self, filename: str) -> bool:
        """Exclui um documento e seus respectivos chunks do banco."""
        clean_filename = Path(filename).name
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM chunks WHERE filename = ?", (clean_filename,))
            cur.execute("DELETE FROM documents WHERE filename = ?", (clean_filename,))
            deleted = cur.rowcount > 0
            if deleted:
                logger.info(f"Documento '{clean_filename}' removido da base vetorial.")
            return deleted

    def list_documents(self) -> list[DocumentMeta]:
        """Retorna a lista de todos os documentos indexados na base de conhecimento."""
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, filename, uploaded_at, char_count, chunk_count FROM documents ORDER BY id DESC")
            rows = cur.fetchall()
            return [
                DocumentMeta(
                    id=row["id"],
                    filename=row["filename"],
                    uploaded_at=row["uploaded_at"],
                    char_count=row["char_count"],
                    chunk_count=row["chunk_count"],
                )
                for row in rows
            ]

    def count_chunks(self) -> int:
        """Retorna o total de chunks indexados no banco."""
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) as total FROM chunks")
            row = cur.fetchone()
            return row["total"] if row else 0

    def search(
        self,
        query_embedding: list[float],
        top_k: int = 4,
        min_similarity: float = 0.40,
    ) -> list[RetrievedChunk]:
        """Busca os fragmentos mais similares por similaridade de cosseno."""
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, doc_id, filename, chunk_index, content, char_length, embedding FROM chunks")
            rows = cur.fetchall()

        if not rows:
            return []

        q_vec = np.array(query_embedding, dtype=np.float32)
        q_norm = np.linalg.norm(q_vec)
        if q_norm == 0:
            return []
        q_unit = q_vec / q_norm

        # Monta matriz vetorial de todos os chunks
        vectors = []
        chunk_models = []
        for r in rows:
            vec = np.frombuffer(r["embedding"], dtype=np.float32)
            vectors.append(vec)
            chunk_models.append(
                DocumentChunk(
                    id=r["id"],
                    doc_id=r["doc_id"],
                    filename=r["filename"],
                    chunk_index=r["chunk_index"],
                    content=r["content"],
                    char_length=r["char_length"],
                )
            )

        matrix = np.vstack(vectors)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        # Evita divisão por zero
        norms[norms == 0] = 1e-10
        norm_matrix = matrix / norms

        # Similaridade de cosseno em operação vetorizada rápida
        similarities = np.dot(norm_matrix, q_unit)

        # Ordena por maior similaridade
        ranked_indices = np.argsort(similarities)[::-1]

        results: list[RetrievedChunk] = []
        for idx in ranked_indices:
            sim = float(similarities[idx])
            if sim < min_similarity:
                break
            results.append(
                RetrievedChunk(
                    chunk=chunk_models[idx],
                    similarity=round(sim, 4),
                )
            )
            if len(results) >= top_k:
                break

        return results
