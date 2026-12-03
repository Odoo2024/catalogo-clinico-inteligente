import os
import sqlite3
import threading
import time
from typing import Iterable, List, Optional

# IMPORTANTE: Usamos libsql_client (HTTP) en lugar de libsql (WebSockets)
try:
    import libsql_client  # type: ignore
except ImportError:
    libsql_client = None

from app.domain.interfaces import (
    CatalogReadRepository,
    CatalogWriteRepository,
    TextNormalizer,
    UsageTrackingRepository,
)
from app.domain.models import CodigoItem, TipoCatalogo

def _env_flag(name: str, default: bool = True) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "si", "sí")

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

        self.turso_url = (os.getenv("TURSO_DATABASE_URL") or "").strip()
        self.turso_token = (os.getenv("TURSO_AUTH_TOKEN") or "").strip()
        
        self._use_turso = bool(self.turso_url and self.turso_token and libsql_client is not None)

        self._counts_cache: Optional[dict] = None
        self._groups_cache: dict = {}
        self._cache_expires_at: float = 0.0

        self._turso_client = None
        if self._use_turso:
            url = self.turso_url.replace("libsql://", "https://")
            self._turso_client = libsql_client.create_client_sync(
                url=url, 
                auth_token=self.turso_token
            )

        self._ensure_parent_dir(self.db_path)
        self._init_db()

    def _ensure_parent_dir(self, path: str) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    def _execute(self, sql: str, params: list = None):
        """Ejecuta una consulta en Turso (HTTP) o SQLite local."""
        if self._use_turso:
            try:
                result = self._turso_client.execute(sql, params or [])
                return result.rows
            except Exception as e:
                print(f"Error en Turso: {e}")
                return []
        else:
            with sqlite3.connect(self.db_path, timeout=30.0) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute(sql, params or [])
                return cur.fetchall()

    def _init_db(self) -> None:
        self._execute("""
            CREATE TABLE IF NOT EXISTS codigos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tipo TEXT NOT NULL,
                codigo TEXT NOT NULL,
                descripcion TEXT NOT NULL,
                descripcion_normalizada TEXT NOT NULL,
                categoria TEXT DEFAULT '',
                usos INTEGER NOT NULL DEFAULT 0
            )
        """)
        self._execute("CREATE INDEX IF NOT EXISTS idx_codigos_tipo_codigo ON codigos(tipo, codigo)")
        self._execute("CREATE INDEX IF NOT EXISTS idx_codigos_categoria ON codigos(tipo, categoria)")
        self._execute("CREATE INDEX IF NOT EXISTS idx_codigos_desc_norm ON codigos(descripcion_normalizada)")

    def save_batch(
        self, items: Iterable[CodigoItem], tipo: TipoCatalogo, replace: bool = True
    ) -> int:
        items_list = list(items)
        with self._lock:
            if replace:
                self._execute("DELETE FROM codigos WHERE tipo = ?", [tipo])
            
            for i in items_list:
                self._execute("""
                    INSERT INTO codigos (tipo, codigo, descripcion, descripcion_normalizada, categoria, usos)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, [tipo, i.codigo, i.descripcion, i.descripcion_normalizada, i.categoria, 0])
            
            self._invalidate_cache()
        return len(items_list)

    def clear_by_type(self, tipo: TipoCatalogo) -> None:
        with self._lock:
            self._execute("DELETE FROM codigos WHERE tipo = ?", [tipo])
            self._invalidate_cache()

    def increment_usage(self, tipo: TipoCatalogo, codigo: str) -> int:
        clean_code = codigo.strip().upper()
        with self._lock:
            self._execute("UPDATE codigos SET usos = usos + 1 WHERE tipo = ? AND UPPER(codigo) = ?", [tipo, clean_code])
            rows = self._execute("SELECT usos FROM codigos WHERE tipo = ? AND UPPER(codigo) = ? LIMIT 1", [tipo, clean_code])
            if not rows:
                return 0
            return int(rows[0][0] if not hasattr(rows[0], 'keys') else rows[0]["usos"])

    def top_used(self, tipo: TipoCatalogo, limit: int = 15) -> List[dict]:
        rows = self._execute("""
            SELECT tipo, codigo, descripcion, categoria, usos
            FROM codigos WHERE tipo = ? AND usos > 0
            ORDER BY usos DESC, codigo ASC LIMIT ?
        """, [tipo, limit])
        
        result = []
        for r in rows:
            is_tuple = isinstance(r, (tuple, list))
            result.append({
                "tipo": r[0] if is_tuple else r["tipo"],
                "codigo": r[1] if is_tuple else r["codigo"],
                "descripcion": r[2] if is_tuple else r["descripcion"],
                "categoria": (r[3] if is_tuple else r["categoria"]) or "",
                "usos": int(r[4] if is_tuple else r["usos"]),
            })
        return result

    def list_groups(self, tipo: Optional[TipoCatalogo] = "CIE10") -> List[str]:
        now = time.monotonic()
        with self._lock:
            if now < self._cache_expires_at and self._groups_cache:
                return list(self._groups_cache.get(tipo, []))

            rows = self._execute(
                "SELECT DISTINCT categoria FROM codigos WHERE tipo = ? AND categoria IS NOT NULL AND categoria != '' ORDER BY categoria",
                [tipo]
            )
            
            groups = [(r[0] if isinstance(r, (tuple, list)) else r["categoria"]) for r in rows]
            self._groups_cache[tipo] = groups
            self._cache_expires_at = now + self.cache_ttl_seconds
            return groups

    def count_by_type(self) -> dict:
        now = time.monotonic()
        with self._lock:
            if now < self._cache_expires_at and self._counts_cache:
                return dict(self._counts_cache)

            rows = self._execute("SELECT tipo, COUNT(*) as c FROM codigos GROUP BY tipo")
            
            counts = {"CIE10": 0, "PROCEDIMIENTO": 0, "TOTAL": 0}
            for r in rows:
                t = r[0] if isinstance(r, (tuple, list)) else r["tipo"]
                c = r[1] if isinstance(r, (tuple, list)) else r["c"]
                if t in counts:
                    counts[t] = c
                counts["TOTAL"] += c
            
            self._counts_cache = counts
            self._cache_expires_at = now + self.cache_ttl_seconds
            return dict(counts)

    def _invalidate_cache(self) -> None:
        with self._lock:
            self._cache_expires_at = 0.0
            self._counts_cache = None
            self._groups_cache = {}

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

        rows = self._execute(sql, params)

        result = []
        for r in rows:
            is_tuple = isinstance(r, (tuple, list))
            result.append(
                CodigoItem(
                    tipo=str(r[0] if is_tuple else r["tipo"] or ""),
                    codigo=str(r[1] if is_tuple else r["codigo"] or ""),
                    descripcion=str(r[2] if is_tuple else r["descripcion"] or ""),
                    categoria=str((r[3] if is_tuple else r["categoria"]) or ""),
                )
            )
            
        return result