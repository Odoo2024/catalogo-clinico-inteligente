import os
import sqlite3
import threading
from typing import Iterable, List, Optional

from app.domain.interfaces import (
    CatalogReadRepository,
    CatalogWriteRepository,
    TextNormalizer,
    UsageTrackingRepository,
)
from app.domain.models import CodigoItem, TipoCatalogo

try:
    import libsql  # type: ignore
except ImportError:  # pragma: no cover
    libsql = None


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
        self._use_turso = bool(self.turso_url and self.turso_token and libsql is not None)

        self._use_local_replica = _env_flag("TURSO_LOCAL_REPLICA", default=True)

        # Caché para los contadores y grupos (esos son ligeros)
        self._counts_cache: Optional[dict] = None
        self._groups_cache: dict = {}
        self._cache_expires_at: float = 0.0

        self._ensure_parent_dir(self.db_path)
        self._reset_local_replica_if_corrupt()
        self._init_db()

    # ------------------------------------------------------------------ helpers
    def _ensure_parent_dir(self, path: str) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    def _replica_path(self) -> str:
        return f"{self.db_path}.turso_replica"

    def _reset_local_replica_if_corrupt(self) -> None:
        if not (self._use_turso and self._use_local_replica):
            return
        replica = self._replica_path()
        info = f"{replica}-info"
        if os.path.exists(replica) and not os.path.exists(info):
            for suffix in ("", "-info", "-wal", "-shm"):
                p = replica + suffix
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except OSError:
                    pass

    def _connect(self):
        if self._use_turso:
            if self._use_local_replica:
                replica_path = self._replica_path()
                self._ensure_parent_dir(replica_path)
                return libsql.connect(
                    replica_path,
                    sync_url=self.turso_url,
                    auth_token=self.turso_token,
                )
            try:
                return libsql.connect(
                    database=self.turso_url,
                    auth_token=self.turso_token,
                )
            except TypeError:
                return libsql.connect(self.turso_url, auth_token=self.turso_token)
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _sync_if_needed(self, conn) -> None:
        if self._use_turso and self._use_local_replica and hasattr(conn, "sync"):
            try:
                conn.sync()
            except Exception:
                pass

    def _invalidate_cache(self) -> None:
        with self._lock:
            self._cache_expires_at = 0.0
            self._counts_cache = None
            self._groups_cache = {}

    def _init_db(self) -> None:
        with self._connect() as conn:
            self._sync_if_needed(conn)
            if not self._use_turso:
                conn.executescript(
                    """
                    PRAGMA journal_mode=WAL;
                    PRAGMA synchronous=NORMAL;
                    PRAGMA temp_store=MEMORY;
                    PRAGMA cache_size=-32000;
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
                "CREATE INDEX IF NOT EXISTS idx_codigos_usos ON codigos(tipo, usos DESC)"
            )

            if not self._use_turso:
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

            if hasattr(conn, "commit"):
                conn.commit()
            self._sync_if_needed(conn)

    def save_batch(
        self, items: Iterable[CodigoItem], tipo: TipoCatalogo, replace: bool = True
    ) -> int:
        items_list = list(items)
        with self._lock:
            with self._connect() as conn:
                self._sync_if_needed(conn)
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

                if hasattr(conn, "commit"):
                    conn.commit()
                self._sync_if_needed(conn)

            self._invalidate_cache()
        return len(items_list)

    def clear_by_type(self, tipo: TipoCatalogo) -> None:
        with self._lock:
            with self._connect() as conn:
                self._sync_if_needed(conn)
                conn.execute("DELETE FROM codigos WHERE tipo = ?", (tipo,))
                if hasattr(conn, "commit"):
                    conn.commit()
                self._sync_if_needed(conn)
            self._invalidate_cache()

    def increment_usage(self, tipo: TipoCatalogo, codigo: str) -> int:
        clean_code = codigo.strip().upper()
        with self._lock:
            with self._connect() as conn:
                self._sync_if_needed(conn)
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
                if hasattr(conn, "commit"):
                    conn.commit()
                self._sync_if_needed(conn)
        if not row:
            return 0
        return int(row["usos"] if isinstance(row, sqlite3.Row) else row[0])

    def top_used(self, tipo: TipoCatalogo, limit: int = 15) -> List[dict]:
        with self._lock:
            with self._connect() as conn:
                self._sync_if_needed(conn)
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
        import time
        now = time.monotonic()
        with self._lock:
            if now < self._cache_expires_at and self._groups_cache:
                return list(self._groups_cache.get(tipo, []))

            with self._connect() as conn:
                self._sync_if_needed(conn)
                # Traemos solo las categorías únicas, es rapidísimo
                rows = conn.execute(
                    "SELECT DISTINCT categoria FROM codigos WHERE tipo = ? AND categoria IS NOT NULL AND categoria != '' ORDER BY categoria",
                    (tipo,)
                ).fetchall()
                
                groups = [r[0] if not isinstance(r, sqlite3.Row) else r["categoria"] for r in rows]
                self._groups_cache[tipo] = groups
                self._cache_expires_at = now + self.cache_ttl_seconds
                return groups

    def count_by_type(self) -> dict:
        import time
        now = time.monotonic()
        with self._lock:
            if now < self._cache_expires_at and self._counts_cache:
                return dict(self._counts_cache)

            with self._connect() as conn:
                self._sync_if_needed(conn)
                # Contamos en la base de datos, no en memoria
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
            self._sync_if_needed(conn)
            
            # Construimos la consulta SQL dinámica
            sql = "SELECT tipo, codigo, descripcion, categoria FROM codigos WHERE 1=1"
            params = []
            
            if tipo:
                sql += " AND tipo = ?"
                params.append(tipo)
            if clean_group:
                sql += " AND categoria = ?"
                params.append(clean_group)
                
            if clean_q:
                # Búsqueda por texto: si coincide el código o alguna palabra de la descripción
                # Esto lo hace la base de datos (Turso), no Python.
                token_clauses = []
                for tok in tokens:
                    token_clauses.append("(UPPER(codigo) LIKE ? OR descripcion_normalizada LIKE ?)")
                    params.append(f"%{tok.upper()}%")
                    params.append(f"%{tok}%")
                
                sql += " AND (" + " AND ".join(token_clauses) + ")"
                
                # Ordenamiento inteligente (prioriza coincidencia exacta de código)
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
                # Si no hay query, solo traemos los primeros (paginación inicial)
                sql += " ORDER BY codigo ASC LIMIT ?"
                params.append(limit)

            rows = conn.execute(sql, params).fetchall()

        # Convertimos los resultados a objetos CodigoItem
        result = []
        for r in rows:
            is_row = isinstance(r, sqlite3.Row)
            result.append(
                CodigoItem(
                    tipo=r["tipo"] if is_row else r[0],
                    codigo=r["codigo"] if is_row else r[1],
                    descripcion=r["descripcion"] if is_row else r[2],
                    categoria=(r["categoria"] if is_row else r[3]) or "",
                )
            )
            
        return result