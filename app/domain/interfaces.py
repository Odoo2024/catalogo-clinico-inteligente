from abc import ABC, abstractmethod
from typing import Iterable, List, Optional
from app.domain.models import CodigoItem, TipoCatalogo


class TextNormalizer(ABC):
    @abstractmethod
    def normalize(self, text: str) -> str:
        pass


class FileParser(ABC):
    """Permite agregar nuevos formatos (CSV, XLSX, JSON) sin tocar el servicio (Open/Closed)."""

    @abstractmethod
    def supports(self, filename: str) -> bool:
        pass

    @abstractmethod
    def parse(self, file_bytes: bytes, tipo: TipoCatalogo) -> List[CodigoItem]:
        pass


class CatalogReadRepository(ABC):
    """Interfaz exclusiva de lectura para el panel público."""

    @abstractmethod
    def search(
        self,
        query: str,
        tipo: Optional[TipoCatalogo] = None,
        grupo: Optional[str] = None,
        limit: int = 60,
    ) -> List[CodigoItem]:
        pass

    @abstractmethod
    def list_groups(self, tipo: Optional[TipoCatalogo] = "CIE10") -> List[str]:
        pass

    @abstractmethod
    def count_by_type(self) -> dict:
        pass


class UsageTrackingRepository(ABC):
    """Interfaz para registrar y consultar los códigos más usados."""

    @abstractmethod
    def increment_usage(self, tipo: TipoCatalogo, codigo: str) -> int:
        pass

    @abstractmethod
    def top_used(self, tipo: TipoCatalogo, limit: int = 8) -> List[dict]:
        pass


class CatalogWriteRepository(ABC):
    """Interfaz exclusiva de escritura para el panel administrativo."""

    @abstractmethod
    def save_batch(
        self, items: Iterable[CodigoItem], tipo: TipoCatalogo, replace: bool = True
    ) -> int:
        pass

    @abstractmethod
    def clear_by_type(self, tipo: TipoCatalogo) -> None:
        pass
