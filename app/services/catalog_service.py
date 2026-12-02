from typing import Dict, List, Optional, Tuple
from app.domain.interfaces import CatalogWriteRepository, FileParser
from app.domain.models import CodigoItem, TipoCatalogo


class CatalogManagementService:
    def __init__(
        self, repository: CatalogWriteRepository, parsers: List[FileParser]
    ):
        self.repository = repository
        self.parsers = parsers

    def _parse_single(
        self, filename: str, file_bytes: bytes, tipo: TipoCatalogo
    ) -> List[CodigoItem]:
        parser = next((p for p in self.parsers if p.supports(filename)), None)
        if not parser:
            raise ValueError(
                f"Formato no soportado en '{filename}'. Usa .CSV, .XLSX o .XLSM."
            )
        items = parser.parse(file_bytes, tipo)
        if not items:
            raise ValueError(
                f"El archivo '{filename}' ({tipo}) no contiene registros válidos de Código y Descripción."
            )
        return items

    def publish_catalogs(
        self,
        cie10_file: Optional[Tuple[str, bytes]] = None,
        cpms_file: Optional[Tuple[str, bytes]] = None,
    ) -> Dict[str, int]:
        """Valida los archivos enviados y reemplaza por completo cada catálogo recibido."""
        if not cie10_file and not cpms_file:
            raise ValueError(
                "Selecciona al menos un archivo (CIE-10 o CPMS) antes de publicar."
            )

        parsed_batches: List[Tuple[TipoCatalogo, List[CodigoItem]]] = []

        if cie10_file and cie10_file[0]:
            items_cie = self._parse_single(cie10_file[0], cie10_file[1], "CIE10")
            parsed_batches.append(("CIE10", items_cie))

        if cpms_file and cpms_file[0]:
            items_cpms = self._parse_single(cpms_file[0], cpms_file[1], "PROCEDIMIENTO")
            parsed_batches.append(("PROCEDIMIENTO", items_cpms))

        # Reemplazo total por cada catálogo enviado
        summary: Dict[str, int] = {}
        for tipo, items in parsed_batches:
            saved = self.repository.save_batch(items, tipo=tipo, replace=True)
            summary[tipo] = saved

        return summary

    def clear_catalog(self, tipo: TipoCatalogo) -> None:
        self.repository.clear_by_type(tipo)
