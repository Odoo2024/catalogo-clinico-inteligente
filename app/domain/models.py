from dataclasses import dataclass
from typing import Literal

TipoCatalogo = Literal["CIE10", "PROCEDIMIENTO"]


@dataclass(frozen=True)
class CodigoItem:
    tipo: TipoCatalogo
    codigo: str
    descripcion: str
    descripcion_normalizada: str = ""
    categoria: str = ""
