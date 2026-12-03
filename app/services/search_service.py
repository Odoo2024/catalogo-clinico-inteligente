from typing import Dict, List, Optional
from app.domain.interfaces import CatalogReadRepository, UsageTrackingRepository
from app.domain.models import CodigoItem, TipoCatalogo

class SearchService:
    def __init__(
        self,
        repository: CatalogReadRepository,
        usage_repository: Optional[UsageTrackingRepository] = None,
    ):
        self.repository = repository
        self.usage_repository = usage_repository

    async def find(
        self,
        query: str = "",
        tipo: Optional[str] = None,
        grupo: Optional[str] = None,
        limit: int = 60,
    ) -> List[CodigoItem]:
        valid_tipo: Optional[TipoCatalogo] = (
            tipo if tipo in ("CIE10", "PROCEDIMIENTO") else None
        )
        valid_grupo: Optional[str] = grupo.strip() if grupo and grupo.strip() else None
        return await self.repository.search(
            query=query, tipo=valid_tipo, grupo=valid_grupo, limit=limit
        )

    async def get_groups(self, tipo: Optional[str] = "CIE10") -> List[str]:
        valid_tipo: Optional[TipoCatalogo] = (
            tipo if tipo in ("CIE10", "PROCEDIMIENTO") else None
        )
        return await self.repository.list_groups(tipo=valid_tipo)

    async def get_stats(self) -> dict:
        return await self.repository.count_by_type()

    async def register_usage(self, tipo: str, codigo: str) -> int:
        if not self.usage_repository: return 0
        if tipo not in ("CIE10", "PROCEDIMIENTO"): return 0
        return await self.usage_repository.increment_usage(tipo=tipo, codigo=codigo)

    async def get_top_used(self, limit: int = 8) -> Dict[str, List[dict]]:
        if not self.usage_repository: return {"CIE10": [], "PROCEDIMIENTO": []}
        return {
            "CIE10": await self.usage_repository.top_used("CIE10", limit=limit),
            "PROCEDIMIENTO": await self.usage_repository.top_used("PROCEDIMIENTO", limit=limit),
        }