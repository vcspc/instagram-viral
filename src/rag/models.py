"""Modelos de dados para o sistema de RAG e Base de Conhecimento."""
from pydantic import BaseModel, Field


class DocumentMeta(BaseModel):
    id: int = Field(default=0, description="ID único do documento no banco de dados")
    filename: str = Field(description="Nome original do arquivo .txt")
    uploaded_at: str = Field(description="Data e hora do upload no formato ISO/formatado")
    char_count: int = Field(default=0, description="Total de caracteres do documento")
    chunk_count: int = Field(default=0, description="Quantidade de fragmentos indexados")


class DocumentChunk(BaseModel):
    id: int = Field(default=0, description="ID único do chunk")
    doc_id: int = Field(description="ID do documento pai")
    filename: str = Field(description="Nome do arquivo de origem")
    chunk_index: int = Field(description="Índice sequencial do chunk no documento")
    content: str = Field(description="Texto do fragmento")
    char_length: int = Field(default=0, description="Quantidade de caracteres")


class RetrievedChunk(BaseModel):
    chunk: DocumentChunk = Field(description="Fragmento de documento recuperado")
    similarity: float = Field(description="Similaridade de cosseno com a consulta (0.0 a 1.0)")
