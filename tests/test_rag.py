"""Testes unitários para o módulo de RAG (Chunker, VectorStore e RAGService)."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock
import numpy as np
from src.rag.chunker import TextChunker
from src.rag.service import RAGService
from src.rag.vector_store import VectorStore


class TestRAG(unittest.TestCase):
    def test_chunker_basic(self):
        chunker = TextChunker(chunk_size=100, chunk_overlap=20)
        # Texto pequeno -> 1 chunk
        c1 = chunker.chunk_text("Texto curto de teste.")
        self.assertEqual(len(c1), 1)

        # Texto longo com múltiplos parágrafos
        para1 = "Primeiro parágrafo longo com informações sobre copywriting e vendas no Instagram."
        para2 = "Segundo parágrafo detalhando técnicas de retenção nos primeiros 3 segundos."
        para3 = "Terceiro parágrafo sobre chamadas para ação verbais eficazes."
        full_text = f"{para1}\n\n{para2}\n\n{para3}"

        chunks = chunker.chunk_text(full_text)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), 200)

    def test_vector_store_crud_and_search(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test_store.db"
            store = VectorStore(db_path=db_path)

            dim = 64
            # Documento 1: 2 chunks
            chunks_d1 = [
                "Copywriting persuasivo para Reels: ganchos visuais e verbais.",
                "Estratégias de fechamento e chamadas para comentar na publicação.",
            ]
            # Cria vetores sintéticos normalizados
            v1 = np.random.rand(dim).astype(np.float32)
            v1 /= np.linalg.norm(v1)
            v2 = np.random.rand(dim).astype(np.float32)
            v2 /= np.linalg.norm(v2)

            meta = store.add_document(
                filename="copywriting.txt",
                content="conteúdo completo do doc 1",
                chunks=chunks_d1,
                embeddings=[v1.tolist(), v2.tolist()],
            )
            self.assertEqual(meta.filename, "copywriting.txt")
            self.assertEqual(meta.chunk_count, 2)
            self.assertEqual(store.count_chunks(), 2)

            # Lista documentos
            docs = store.list_documents()
            self.assertEqual(len(docs), 1)
            self.assertEqual(docs[0].filename, "copywriting.txt")

            # Busca similaridade: busca com vetor idêntico a v1 -> similaridade ~1.0
            results = store.search(query_embedding=v1.tolist(), top_k=2, min_similarity=0.5)
            self.assertGreaterEqual(len(results), 1)
            self.assertEqual(results[0].chunk.filename, "copywriting.txt")
            self.assertAlmostEqual(results[0].similarity, 1.0, places=3)

            # Deleta documento
            deleted = store.delete_document("copywriting.txt")
            self.assertTrue(deleted)
            self.assertEqual(store.count_chunks(), 0)
            self.assertEqual(len(store.list_documents()), 0)

    def test_rag_service_with_mock_embedder(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            base_dir = Path(tmp_dir)
            service = RAGService(base_dir=base_dir, api_key="fake_key")

            # Mock do embedder
            mock_embedder = MagicMock()
            mock_embedder.api_key = "fake_key"
            dim = 64
            mock_embedder.embed_documents.side_effect = lambda texts: [np.random.rand(dim).tolist() for _ in texts]
            mock_embedder.embed_query.return_value = np.random.rand(dim).tolist()
            service._embedder = mock_embedder
            service._get_embedder = MagicMock(return_value=mock_embedder)

            doc_text = "Princípio de Cialdini: Reciprocidade e Escassez aplicada ao Instagram.\n\nComo aumentar vendas com Reels."
            meta = service.ingest_txt("cialdini.txt", doc_text)

            self.assertEqual(meta.filename, "cialdini.txt")
            self.assertEqual(meta.chunk_count, 1)
            self.assertTrue((base_dir / "docs" / "cialdini.txt").exists())

            # Consulta com RAG
            chunks, formatted = service.retrieve_context("como vender no Instagram", top_k=2)
            self.assertIsInstance(chunks, list)
            # Se a similaridade passar o threshold, formatted terá o cabeçalho
            if chunks:
                self.assertIn("BASE DE CONHECIMENTO TÉCNICA", formatted)
                self.assertIn("cialdini.txt", formatted)

            # Estatísticas
            stats = service.get_stats()
            self.assertEqual(stats["total_documents"], 1)
            self.assertEqual(stats["total_chunks"], 1)


if __name__ == "__main__":
    unittest.main()
