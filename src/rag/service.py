"""Serviço principal de orquestração do RAG (Ingestão, Recuperação e Contexto)."""
import logging
from pathlib import Path
from src.config.settings import settings
from src.rag.chunker import TextChunker
from src.rag.embedder import GeminiEmbedder
from src.rag.models import DocumentMeta, RetrievedChunk
from src.rag.vector_store import VectorStore

logger = logging.getLogger(__name__)


class RAGService:
    """Orquestrador da Base de Conhecimento RAG de documentos de marketing."""

    def __init__(
        self,
        base_dir: Path | None = None,
        api_key: str | None = None,
        embedding_model: str | None = None,
    ):
        self.base_dir = Path(base_dir or settings.knowledge_base_dir)
        self.docs_dir = self.base_dir / "docs"
        self.db_path = self.base_dir / "vector_store.db"

        self.docs_dir.mkdir(parents=True, exist_ok=True)
        self.vector_store = VectorStore(db_path=self.db_path)
        self.chunker = TextChunker(chunk_size=800, chunk_overlap=150)

        self.api_key = api_key or settings.gemini_api_key
        self.embedding_model = embedding_model or getattr(settings, "gemini_embedding_model", "gemini-embedding-001")
        self._embedder: GeminiEmbedder | None = None

    def _get_embedder(self) -> GeminiEmbedder:
        """Inicializa o embedder sob demanda com a chave atual."""
        key = self.api_key or settings.gemini_api_key
        if not key:
            raise ValueError("GEMINI_API_KEY é necessária para gerar embeddings vetoriais.")
        if self._embedder is None or self._embedder.api_key != key:
            self._embedder = GeminiEmbedder(
                api_key=key,
                model_name=self.embedding_model,
                output_dimensionality=768,
            )
        return self._embedder

    def ingest_txt(self, filename: str, content: str) -> DocumentMeta:
        """Processa um arquivo .txt: salva no disco, fragmenta, gera embeddings e indexa."""
        clean_name = Path(filename).name
        if not clean_name.lower().endswith(".txt"):
            clean_name = f"{clean_name}.txt"

        clean_content = content.strip()
        if not clean_content:
            raise ValueError(f"O documento '{clean_name}' está vazio.")

        # 1. Salva arquivo no diretório da base de conhecimento
        file_path = self.docs_dir / clean_name
        file_path.write_text(clean_content, encoding="utf-8")

        # 2. Divide em fragmentos com sobreposição
        chunks = self.chunker.chunk_text(clean_content)
        if not chunks:
            raise ValueError(f"Não foi possível fragmentar o texto de '{clean_name}'.")

        logger.info(f"Gerando embeddings do Gemini para {len(chunks)} chunks de '{clean_name}'...")

        # 3. Gera embeddings via Gemini API
        embedder = self._get_embedder()
        embeddings = embedder.embed_documents(chunks)

        # 4. Grava no banco de dados vetorial SQLite
        meta = self.vector_store.add_document(
            filename=clean_name,
            content=clean_content,
            chunks=chunks,
            embeddings=embeddings,
        )
        return meta

    def list_documents(self) -> list[DocumentMeta]:
        """Retorna todos os documentos indexados."""
        return self.vector_store.list_documents()

    def delete_document(self, filename: str) -> bool:
        """Remove o documento do disco e do banco vetorial."""
        clean_name = Path(filename).name
        file_path = self.docs_dir / clean_name
        if file_path.exists():
            file_path.unlink(missing_ok=True)

        return self.vector_store.delete_document(clean_name)

    def get_stats(self) -> dict:
        """Retorna estatísticas da base de conhecimento RAG."""
        docs = self.vector_store.list_documents()
        total_chars = sum(d.char_count for d in docs)
        total_chunks = self.vector_store.count_chunks()
        db_size = self.db_path.stat().st_size if self.db_path.exists() else 0

        return {
            "total_documents": len(docs),
            "total_chunks": total_chunks,
            "total_characters": total_chars,
            "db_size_kb": round(db_size / 1024, 1),
            "embedding_model": self.embedding_model,
        }

    def retrieve_context(self, query: str, top_k: int = 4) -> tuple[list[RetrievedChunk], str]:
        """Recupera fragmentos relevantes e gera o bloco contextual para injeção no prompt do Gemini."""
        # Se não há nenhum documento cadastrado, retorna vazio sem gastar quota
        if self.vector_store.count_chunks() == 0:
            return [], ""

        key = self.api_key or settings.gemini_api_key
        if not key:
            return [], ""

        try:
            embedder = self._get_embedder()
            q_emb = embedder.embed_query(query)
            retrieved = self.vector_store.search(q_emb, top_k=top_k, min_similarity=0.45)
        except Exception as exc:
            logger.warning(f"Aviso ao consultar base RAG: {exc}")
            return [], ""

        if not retrieved:
            return [], ""

        context_lines = [
            "=== BASE DE CONHECIMENTO TÉCNICA DE MARKETING CONSULTADA VIA RAG ===",
            "Abaixo estão os trechos mais relevantes extraídos dos documentos técnicos de marketing enviados pelo usuário.",
            "Utilize estes frameworks, teorias de persuasão e metodologias para fundamentar sua análise:\n",
        ]

        for i, item in enumerate(retrieved, 1):
            c = item.chunk
            context_lines.append(
                f"[Referência #{i} | Fonte: {c.filename} (Trecho #{c.chunk_index+1}) | Relevância: {item.similarity*100:.1f}%]"
            )
            context_lines.append(f"\"{c.content}\"\n")

        context_lines.append("=====================================================================")

        return retrieved, "\n".join(context_lines)
