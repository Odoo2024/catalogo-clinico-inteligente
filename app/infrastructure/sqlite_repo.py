import os
import sqlite3
import threading
import time
from typing import Iterable, List, Optional

from app.domain.interfaces import (
    CatalogReadRepository,
    CatalogWriteRepository,
    TextNormalizer,
    UsageTrackingRepository,
)
from app.domain.models import CodigoItem, TipoCatalogo


class SqliteCatalogRepository(
    CatalogReadRepository, CatalogWriteRepository, UsageTrackingRepository
):
    def __init__(
        self,
        db_path: str,
        normalizer: TextNormalizer,
        cache_ttl_seconds: float = 120.0,
    ):
        self.db_path = db_path
        self.normalizer = normalizer
        self.cache_ttl_seconds = cache_ttl_seconds
        self._lock = threading.RLock()

        self._counts_cache: Optional[dict] = None
        self._groups_cache: dict = {}
        self._cache_expires_at: float = 0.0

        self._ensure_parent_dir(self.db_path)
        
        # PROTECCIÓN: Si _init_db falla, no colgamos Render.
        try:
            self._init_db()
        except Exception as e:
            print(f"⚠️ ALERTA: No se pudo inicializar la DB al arrancar: {e}")
            print("La app arrancará en modo lectura/vacío.")

    def _ensure_parent_dir(self, path: str) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    def _connect(self):
        # Añadimos timeout de 5 segundos para evitar bloqueos infinitos
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _invalidate_cache(self) -> None:
        with self._lock:
            self._cache_expires_at = 0.0
            self._counts_cache = None
            self._groups_cache = {}

    def _init_db(self) -> None:
        with self._connect() as conn:
            # Desactivamos el WAL temporalmente al inicio para evitar el cuelgue
            conn.executescript(
                """
                PRAGMA journal_mode=DELETE;
                PRAGMA synchronous=OFF;
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS codigos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tipo TEXT NOT NULL CHECK(tipo IN ('CIE10', 'PROCEDIMIENTO')),
                    codigo TEXT NOT NULL,
                    descripcion TEXT NOT NULL,
                    descripcion_normalizada TEXT NOT NULL,
                    categoria TEXT DEFAULT '',
                    usos INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_codigos_tipo_codigo ON codigos(tipo, codigo)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_codigos_categoria ON codigos(tipo, categoria)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_codigos_desc_norm ON codigos(descripcion_normalizada)"
            )
            
            # La tabla virtual FTS5 puede ser la causante del cuelgue. La creamos con protección.
            try:
                conn.executescript(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS codigos_fts USING fts5(
                        codigo,
                        descripcion_normalizada,
                        content='codigos',
                        content_rowid='id'
                    );
                    """
                )
            except Exception as fts_err:
                print(f"Advertencia FTS5: {fts_err}")
                
            conn.commit()

    def save_batch(
        self, items: Iterable[CodigoItem], tipo: TipoCatalogo, replace: bool = True
    ) -> int:
        items_list = list(items)
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT codigo, usos FROM codigos WHERE tipo = ? AND usos > 0",
                    (tipo,),
                ).fetchall()
                existing_uses = {
                    (r["codigo"] if isinstance(r, sqlite3.Row) else r[0]): (
                        r["usos"] if isinstance(r, sqlite3.Row) else r[1]
                    )
                    for r in rows
                }

                if replace:
                    conn.execute("DELETE FROM codigos WHERE tipo = ?", (tipo,))
                else:
                    codes = [(tipo, i.codigo) for i in items_list]
                    conn.executemany(
                        "DELETE FROM codigos WHERE tipo = ? AND codigo = ?", codes
                    )

                conn.executemany(
                    """
                    INSERT INTO codigos (tipo, codigo, descripcion, descripcion_normalizada, categoria, usos)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            tipo,
                            i.codigo,
                            i.descripcion,
                            i.descripcion_normalizada,
                            i.categoria,
                            existing_uses.get(i.codigo, 0),
                        )
                        for i in items_list
                    ],
                )
                try:
                    conn.execute("INSERT INTO codigos_fts(codigos_fts) VALUES('rebuild')")
                except Exception:
                    pass
                conn.commit()

            self._invalidate_cache()
        return len(items_list)

    def clear_by_type(self, tipo: TipoCatalogo) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute("DELETE FROM codigos WHERE tipo = ?", (tipo,))
                try:
                    conn.execute("INSERT INTO codigos_fts(codigos_fts) VALUES('rebuild')")
                except Exception:
                    pass
                conn.commit()
            self._invalidate_cache()

    def increment_usage(self, tipo: TipoCatalogo, codigo: str) -> int:
        clean_code = codigo.strip().upper()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE codigos
                    SET usos = usos + 1
                    WHERE tipo = ? AND UPPER(codigo) = ?
                    """,
                    (tipo, clean_code),
                )
                row = conn.execute(
                    """
                    SELECT usos FROM codigos
                    WHERE tipo = ? AND UPPER(codigo) = ?
                    LIMIT 1
                    """,
                    (tipo, clean_code),
                ).fetchone()
                conn.commit()
        if not row:
            return 0
        return int(row["usos"] if isinstance(row, sqlite3.Row) else row[0])

    def top_used(self, tipo: TipoCatalogo, limit: int = 15) -> List[dict]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT tipo, codigo, descripcion, categoria, usos
                    FROM codigos
                    WHERE tipo = ? AND usos > 0
                    ORDER BY usos DESC, codigo ASC
                    LIMIT ?
                    """,
                    (tipo, limit),
                ).fetchall()
        result = []
        for r in rows:
            is_row = isinstance(r, sqlite3.Row)
            result.append(
                {
                    "tipo": r["tipo"] if is_row else r[0],
                    "codigo": r["codigo"] if is_row else r[1],
                    "descripcion": r["descripcion"] if is_row else r[2],
                    "categoria": ((r["categoria"] if is_row else r[3]) or ""),
                    "usos": int(r["usos"] if is_row else r[4]),
                }
            )
        return result

    def list_groups(self, tipo: Optional[TipoCatalogo] = "CIE10") -> List[str]:
        now = time.monotonic()
        with self._lock:
            if now < self._cache_expires_at and self._groups_cache:
                return list(self._groups_cache.get(tipo, []))

            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT categoria FROM codigos WHERE tipo = ? AND categoria IS NOT NULL AND categoria != '' ORDER BY categoria",
                    (tipo,)
                ).fetchall()
                
                groups = [r[0] if not isinstance(r, sqlite3.Row) else r["categoria"] for r in rows]
                self._groups_cache[tipo] = groups
                self._cache_expires_at = now + self.cache_ttl_seconds
                return groups

    def count_by_type(self) -> dict:
        now = time.monotonic()
        with self._lock:
            if now < self._cache_expires_at and self._counts_cache:
                return dict(self._counts_cache)

            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT tipo, COUNT(*) as c FROM codigos GROUP BY tipo"
                ).fetchall()
                
                counts = {"CIE10": 0, "PROCEDIMIENTO": 0, "TOTAL": 0}
                for r in rows:
                    t = r[0] if not isinstance(r, sqlite3.Row) else r["tipo"]
                    c = r[1] if not isinstance(r, sqlite3.Row) else r["c"]
                    if t in counts:
                        counts[t] = c
                    counts["TOTAL"] += c
                
                self._counts_cache = counts
                self._cache_expires_at = now + self.cache_ttl_seconds
                return dict(counts)

    def search(
        self,
        query: str,
        tipo: Optional[TipoCatalogo] = None,
        grupo: Optional[str] = None,
        limit: int = 200,
    ) -> List[CodigoItem]:
        clean_q = self.normalizer.normalize(query or "").strip()
        clean_group = (grupo or "").strip()
        exact_code = clean_q.upper()
        tokens = [t for t in clean_q.split(" ") if t]
        
        with self._connect() as conn:
            sql = "SELECT tipo, codigo, descripcion, categoria FROM codigos WHERE 1=1"
            params = []
            
            if tipo:
                sql += " AND tipo = ?"
                params.append(tipo)
            if clean_group:
                sql += " AND categoria = ?"
                params.append(clean_group)
                
            if clean_q:
                token_clauses = []
                for tok in tokens:
                    token_clauses.append("(UPPER(codigo) LIKE ? OR descripcion_normalizada LIKE ?)")
                    params.append(f"%{tok.upper()}%")
                    params.append(f"%{tok}%")
                
                sql += " AND (" + " AND ".join(token_clauses) + ")"
                
                sql += """
                ORDER BY 
                    CASE 
                        WHEN UPPER(codigo) = ? THEN 0
                        WHEN UPPER(codigo) LIKE ? THEN 1
                        WHEN descripcion_normalizada LIKE ? THEN 2
                        ELSE 3 
                    END,
                    codigo ASC
                LIMIT ?
                """
                params.extend([exact_code, f"{exact_code}%", f"{clean_q}%", limit])
            else:
                sql += " ORDER BY codigo ASC LIMIT ?"
                params.append(limit)

            rows = conn.execute(sql, params).fetchall()

        result = []
        for r in rows:
            is_row = isinstance(r, sqlite3.Row)
            result.append(
                CodigoItem(
                    tipo=str(r["tipo"] if is_row else r[0] or ""),
                    codigo=str(r["codigo"] if is_row else r[1] or ""),
                    descripcion=str(r["descripcion"] if is_row else r[2] or ""),
                    categoria=str((r["categoria"] if is_row else r[3]) or ""),
                )
            )
            
        return result