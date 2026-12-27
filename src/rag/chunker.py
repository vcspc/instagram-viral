"""Divisor e fragmentador semântico de textos para RAG."""
import re


class TextChunker:
    """Fragmenta documentos de texto preservando a coesão semântica de parágrafos e frases."""

    def __init__(self, chunk_size: int = 800, chunk_overlap: int = 150):
        self.chunk_size = max(chunk_size, 200)
        self.chunk_overlap = max(chunk_overlap, 0)

    def chunk_text(self, text: str) -> list[str]:
        """Divide o texto em blocos de tamanho consistente com sobreposição entre eles."""
        cleaned = text.strip().replace("\r\n", "\n").replace("\r", "\n")
        if not cleaned:
            return []

        # Se o texto for menor que o tamanho máximo, retorna como um único chunk
        if len(cleaned) <= self.chunk_size:
            return [cleaned]

        # 1. Divide inicialmente por parágrafos
        raw_paragraphs = [p.strip() for p in re.split(r"\n\s*\n", cleaned) if p.strip()]

        chunks: list[str] = []
        current_chunk = ""

        for para in raw_paragraphs:
            # Se o próprio parágrafo for maior que o chunk_size, divide por frases
            if len(para) > self.chunk_size:
                sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", para) if s.strip()]
                for sentence in sentences:
                    if len(current_chunk) + len(sentence) + 1 <= self.chunk_size:
                        current_chunk = f"{current_chunk} {sentence}".strip()
                    else:
                        if current_chunk:
                            chunks.append(current_chunk)
                            overlap = current_chunk[-self.chunk_overlap :] if self.chunk_overlap > 0 else ""
                            current_chunk = f"{overlap} {sentence}".strip()
                        else:
                            # Caso extremo: frase única maior que chunk_size
                            chunks.append(sentence[: self.chunk_size])
                            current_chunk = sentence[self.chunk_size - self.chunk_overlap :]
            else:
                if len(current_chunk) + len(para) + 2 <= self.chunk_size:
                    current_chunk = f"{current_chunk}\n\n{para}".strip()
                else:
                    if current_chunk:
                        chunks.append(current_chunk)
                        overlap = current_chunk[-self.chunk_overlap :] if self.chunk_overlap > 0 else ""
                        current_chunk = f"{overlap}\n\n{para}".strip()
                    else:
                        current_chunk = para

        if current_chunk:
            chunks.append(current_chunk)

        return [c for c in chunks if c.strip()]
