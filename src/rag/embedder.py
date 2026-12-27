"""Gerador de Embeddings vetoriais utilizando a API oficial do Google Gemini."""
import logging
from google import genai
from google.genai import types

logger = logging.getLogger(__name__)


class GeminiEmbedder:
    """Gera representações vetoriais de textos utilizando modelos de embedding do Gemini."""

    def __init__(
        self,
        api_key: str,
        model_name: str = "gemini-embedding-001",
        output_dimensionality: int = 768,
    ):
        if not api_key:
            raise ValueError("GEMINI_API_KEY é necessária para inicializar o GeminiEmbedder.")
        self.api_key = api_key
        self.model_name = model_name
        self.output_dimensionality = output_dimensionality
        self.client = genai.Client(api_key=self.api_key)

    def embed_documents(self, texts: list[str], batch_size: int = 30) -> list[list[float]]:
        """Gera embeddings para uma lista de fragmentos de documentos (task_type=RETRIEVAL_DOCUMENT)."""
        if not texts:
            return []

        embeddings_list: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            logger.debug(f"Gerando embeddings para lote {i+1} a {min(i+len(batch), len(texts))} com {self.model_name}...")
            try:
                config = types.EmbedContentConfig(
                    task_type="RETRIEVAL_DOCUMENT",
                    output_dimensionality=self.output_dimensionality,
                )
                response = self.client.models.embed_content(
                    model=self.model_name,
                    contents=batch,
                    config=config,
                )
                for item in response.embeddings:
                    embeddings_list.append(list(item.values))
            except Exception as exc:
                logger.error(f"Erro ao gerar embeddings com {self.model_name}: {exc}")
                # Fallback para gemini-embedding-2 se gemini-embedding-001 falhar
                if self.model_name != "gemini-embedding-2":
                    logger.info("Tentando fallback para o modelo 'gemini-embedding-2'...")
                    fallback_config = types.EmbedContentConfig(
                        task_type="RETRIEVAL_DOCUMENT",
                        output_dimensionality=self.output_dimensionality,
                    )
                    resp_fallback = self.client.models.embed_content(
                        model="gemini-embedding-2",
                        contents=batch,
                        config=fallback_config,
                    )
                    for item in resp_fallback.embeddings:
                        embeddings_list.append(list(item.values))
                else:
                    raise

        return embeddings_list

    def embed_query(self, query: str) -> list[float]:
        """Gera embedding para uma consulta de pesquisa (task_type=RETRIEVAL_QUERY)."""
        clean_q = query.strip()
        if not clean_q:
            raise ValueError("A consulta não pode ser vazia.")

        logger.debug(f"Gerando embedding para consulta com {self.model_name}: '{clean_q[:60]}'...")
        try:
            config = types.EmbedContentConfig(
                task_type="RETRIEVAL_QUERY",
                output_dimensionality=self.output_dimensionality,
            )
            response = self.client.models.embed_content(
                model=self.model_name,
                contents=[clean_q],
                config=config,
            )
            return list(response.embeddings[0].values)
        except Exception as exc:
            logger.error(f"Erro ao gerar embedding de query com {self.model_name}: {exc}")
            # Fallback
            config_fallback = types.EmbedContentConfig(
                task_type="RETRIEVAL_QUERY",
                output_dimensionality=self.output_dimensionality,
            )
            resp = self.client.models.embed_content(
                model="gemini-embedding-2",
                contents=[clean_q],
                config=config_fallback,
            )
            return list(resp.embeddings[0].values)
