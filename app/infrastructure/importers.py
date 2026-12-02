import csv
import io
import re
from typing import Dict, List, Optional, Set, Tuple
import openpyxl
from app.domain.interfaces import FileParser, TextNormalizer
from app.domain.models import CodigoItem, TipoCatalogo

# Coincide con grupos tipo "(A00 - A09) ENFERMEDADES INFECCIOSAS INTESTINALES"
CIE10_GROUP_PATTERN = re.compile(
    r"^\s*\(([A-Z]\d{2})\s*[-–—]\s*([A-Z]\d{2})\)\s*(.+?)\s*$", re.IGNORECASE
)

# Coincide con códigos CIE-10 como "A000", "A0090" o con letra final como "J00X"
CIE10_INLINE_PATTERN = re.compile(
    r"^\s*([A-Z]\d{2}[A-Z0-9]{0,3}(?:\.\d+)?)\s*[-–—:]\s*(.+?)\s*$", re.IGNORECASE
)


class RowMapper:
    """Extrae códigos válidos, asocia su grupo CIE-10 y excluye categorías padre con hijos."""

    CODE_TOKENS = {
        "codigo",
        "code",
        "cod",
        "cie10",
        "cie",
        "cpms",
        "cpt",
        "clave",
        "id",
        "codigo de procedimiento",
    }
    DESC_TOKENS = {
        "descripcion",
        "description",
        "nombre",
        "denominacion",
        "diagnostico",
        "procedimiento",
        "detalle",
        "glosa",
        "concepto",
        "denominacion de procedimiento",
    }
    CAT_TOKENS = {
        "categoria",
        "grupo",
        "capitulo",
        "seccion",
        "subcategoria",
        "nombre del grupo",
        "nombre de seccion",
        "nombre de subseccion",
    }

    def __init__(self, normalizer: TextNormalizer):
        self.normalizer = normalizer

    def _score_header_row(self, headers: List[str]) -> Tuple[int, int, int, int]:
        norm_headers = [self.normalizer.normalize(h) for h in headers]
        code_idx, desc_idx, cat_idx = -1, -1, -1
        score = 0

        for idx, h in enumerate(norm_headers):
            if not h:
                continue
            words = set(h.replace("_", " ").replace("-", " ").split())

            if "codigo de procedimiento" in h or "cod procedimiento" in h:
                code_idx = idx
                score += 10
            elif "denominacion de procedimiento" in h or "denominacion procedimiento" in h:
                desc_idx = idx
                score += 10
            elif code_idx == -1 and (
                h in self.CODE_TOKENS
                or bool(words & {"codigo", "code", "cod", "cie10", "cie", "cpms", "cpt"})
            ):
                code_idx = idx
                score += 3
            elif desc_idx == -1 and (
                h in self.DESC_TOKENS
                or bool(
                    words
                    & {
                        "descripcion",
                        "description",
                        "nombre",
                        "denominacion",
                        "diagnostico",
                        "procedimiento",
                        "detalle",
                    }
                )
            ):
                desc_idx = idx
                score += 3
            elif cat_idx == -1 and (
                h in self.CAT_TOKENS
                or bool(words & {"categoria", "grupo", "capitulo", "seccion", "subseccion"})
            ):
                cat_idx = idx
                score += 1

        return score, code_idx, desc_idx, cat_idx

    def find_header_and_indices(
        self, rows: List[List[str]]
    ) -> Tuple[int, Tuple[int, int, int]]:
        best_score = -1
        best_header_row = 0
        best_indices = (0, 1, -1)

        search_limit = min(len(rows), 25)
        for r_idx in range(search_limit):
            non_empty = [c for c in rows[r_idx] if str(c or "").strip()]
            if len(non_empty) < 2:
                continue
            score, c_idx, d_idx, cat_idx = self._score_header_row(rows[r_idx])
            if c_idx != -1 and d_idx != -1 and score > best_score:
                best_score = score
                best_header_row = r_idx
                best_indices = (c_idx, d_idx, cat_idx)

        if best_score >= 6:
            return best_header_row, best_indices

        for r_idx, row in enumerate(rows):
            non_empty_indices = [
                i for i, val in enumerate(row) if str(val or "").strip()
            ]
            if len(non_empty_indices) >= 2:
                c_idx = non_empty_indices[0]
                d_idx = non_empty_indices[1]
                cat_idx = non_empty_indices[2] if len(non_empty_indices) >= 3 else -1
                return r_idx - 1, (c_idx, d_idx, cat_idx)

        return -1, (0, 1, -1)

    def _filter_parent_categories(
        self, items: List[CodigoItem], tipo: TipoCatalogo
    ) -> List[CodigoItem]:
        """Excluye cabeceras/categorías de 3 caracteres que tienen subcódigos hijos (ej. A00 si existe A000)."""
        if tipo != "CIE10":
            return items

        all_codes: Set[str] = {item.codigo for item in items}
        filtered: List[CodigoItem] = []

        for item in items:
            code_clean = item.codigo.replace(".", "")
            if len(code_clean) == 3:
                has_children = any(
                    other.replace(".", "").startswith(code_clean)
                    and len(other.replace(".", "")) > 3
                    for other in all_codes
                )
                if has_children:
                    continue
            filtered.append(item)

        return filtered

    def _parse_single_column_item(
        self, text: str, tipo: TipoCatalogo, grupo_actual: str
    ) -> Optional[CodigoItem]:
        limpio = " ".join(text.strip().split())
        if not limpio:
            return None

        match = CIE10_INLINE_PATTERN.match(limpio)
        if match:
            codigo = match.group(1).strip().upper()
            descripcion = match.group(2).strip()
            if codigo and descripcion:
                categoria_item = grupo_actual if tipo == "CIE10" else ""
                return CodigoItem(
                    tipo=tipo,
                    codigo=codigo,
                    descripcion=descripcion,
                    descripcion_normalizada=self.normalizer.normalize(
                        f"{codigo} {descripcion} {categoria_item}"
                    ),
                    categoria=categoria_item,
                )
        return None

    def extract_items_from_rows(
        self, rows: List[List[str]], tipo: TipoCatalogo
    ) -> List[CodigoItem]:
        if not rows:
            return []

        header_idx, indices = self.find_header_and_indices(rows)
        code_idx, desc_idx, cat_idx = indices
        items: Dict[str, CodigoItem] = {}
        grupo_actual = ""

        has_two_cols_somewhere = any(
            len([c for c in r if str(c or "").strip()]) >= 2 for r in rows
        )

        if has_two_cols_somewhere:
            for r_idx, row in enumerate(rows):
                if r_idx == header_idx:
                    continue
                if len(row) <= max(code_idx, desc_idx):
                    continue

                if (
                    tipo == "CIE10"
                    and cat_idx != -1
                    and len(row) > cat_idx
                    and row[cat_idx].strip()
                ):
                    grupo_actual = " ".join(row[cat_idx].strip().split())

                codigo = " ".join(str(row[code_idx] or "").strip().upper().split())
                descripcion = " ".join(str(row[desc_idx] or "").strip().split())

                if not codigo or not descripcion:
                    continue

                norm_code = self.normalizer.normalize(codigo)
                norm_desc = self.normalizer.normalize(descripcion)
                if norm_code in self.CODE_TOKENS or norm_desc in self.DESC_TOKENS:
                    continue
                if codigo in {"TOTAL", "TOTALES", "RESUMEN", "FUENTE", "NOTA", "N°", "N"}:
                    continue

                categoria_item = grupo_actual if tipo == "CIE10" else ""
                item = CodigoItem(
                    tipo=tipo,
                    codigo=codigo,
                    descripcion=descripcion,
                    descripcion_normalizada=self.normalizer.normalize(
                        f"{codigo} {descripcion} {categoria_item}"
                    ),
                    categoria=categoria_item,
                )
                items[item.codigo] = item
        else:
            for row in rows:
                celda = next((str(c).strip() for c in row if str(c or "").strip()), "")
                if not celda:
                    continue
                limpio = " ".join(celda.split())

                if tipo == "CIE10" and CIE10_GROUP_PATTERN.match(limpio):
                    grupo_actual = limpio.upper()
                    continue

                if limpio.upper().startswith(("CAPITULO", "CIE-10")):
                    continue

                item = self._parse_single_column_item(limpio, tipo, grupo_actual)
                if item:
                    items[item.codigo] = item

        return self._filter_parent_categories(list(items.values()), tipo)


class CsvFileParser(FileParser):
    def __init__(self, normalizer: TextNormalizer):
        self.mapper = RowMapper(normalizer)

    def supports(self, filename: str) -> bool:
        return filename.lower().endswith(".csv")

    def parse(self, file_bytes: bytes, tipo: TipoCatalogo) -> List[CodigoItem]:
        if not file_bytes:
            raise ValueError("El archivo CSV está vacío.")

        text: Optional[str] = None
        for encoding in ("utf-8-sig", "utf-8", "latin-1", "cp1252"):
            try:
                text = file_bytes.decode(encoding)
                break
            except UnicodeDecodeError:
                continue

        if text is None:
            raise ValueError("No se pudo leer la codificación del archivo CSV.")

        sample = text[:4096]
        counts = {
            ";": sample.count(";"),
            ",": sample.count(","),
            "\t": sample.count("\t"),
            "|": sample.count("|"),
        }
        delimiter = max(counts, key=counts.get)
        if counts[delimiter] == 0:
            delimiter = ","

        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        rows = [list(r) for r in reader if any(str(c or "").strip() for c in r)]
        return self.mapper.extract_items_from_rows(rows, tipo)


class ExcelFileParser(FileParser):
    def __init__(self, normalizer: TextNormalizer):
        self.mapper = RowMapper(normalizer)

    def supports(self, filename: str) -> bool:
        return filename.lower().endswith((".xlsx", ".xlsm"))

    def parse(self, file_bytes: bytes, tipo: TipoCatalogo) -> List[CodigoItem]:
        if not file_bytes:
            raise ValueError("El archivo Excel está vacío.")

        wb = openpyxl.load_workbook(
            io.BytesIO(file_bytes), read_only=True, data_only=True
        )

        selected_sheet = None
        fallback_rows: List[List[str]] = []

        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            sheet_rows: List[List[str]] = []
            for row_tuple in ws.iter_rows(values_only=True):
                row = [
                    str(cell).strip() if cell is not None else "" for cell in row_tuple
                ]
                if any(row):
                    sheet_rows.append(row)

            if sheet_rows and not fallback_rows:
                fallback_rows = sheet_rows

            multi_col_rows = sum(
                1 for r in sheet_rows if len([c for c in r if c]) >= 2
            )
            if multi_col_rows >= 3:
                selected_sheet = sheet_rows
                break

        wb.close()

        rows = selected_sheet if selected_sheet is not None else fallback_rows
        return self.mapper.extract_items_from_rows(rows, tipo)
