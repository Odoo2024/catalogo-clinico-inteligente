import re
import unicodedata
from app.domain.interfaces import TextNormalizer


class SpanishTextNormalizer(TextNormalizer):
    def normalize(self, text: str) -> str:
        if not text:
            return ""
        text = text.strip().lower()
        # Quitar tildes y diéresis (ej. neumonía -> neumonia)
        text = "".join(
            c
            for c in unicodedata.normalize("NFD", text)
            if unicodedata.category(c) != "Mn"
        )
        # Conservar letras, números, puntos y guiones
        text = re.sub(r"[^a-z0-9.\-\s]", " ", text)
        return re.sub(r"\s+", " ", text).strip()
