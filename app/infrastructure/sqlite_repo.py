import os
import sqlite3
import threading
import time
from typing import Iterable, List, Optional, Tuple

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

        # TURSO_LOCAL_REPLICA=0 -> conexión remota directa (recomendado en Render Free).
        # TURSO_LOCAL_REPLICA=1 (default) -> réplica local + sync (requiere disco persistente).
        self._use_local_replica = _env_flag("TURSO_LOCAL_REPLICA", default=True)

        self._cache_expires_at: float = 0.0
        self._indexed_items: List[Tuple[str, str, str, str, str, str]] = []
        self._groups_cache: dict = {}
        self._counts_cache: Optional[dict] = None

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
        """
        Evita: 'invalid local state: db file exists but metadata file does not'.
        Si existe el .turso_replica pero falta su -info, borramos todos los
        archivos hermanos para forzar un bootstrap limpio desde Turso.
        """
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
            # Conexión remota directa, sin réplica local en disco.
            try:
                return libsql.connect(
                    database=self.turso_url,
                    auth_token=self.turso_token,
                )
            except TypeError:
                # Compatibilidad con firmas antiguas de libsql-client.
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
            self._indexed_items = []
            self._groups_cache = {}
            self._counts_cache = None

    def _refresh_cache_if_needed(self) -> None:
        now = time.monotonic()
        with self._lock:
            if now < self._cache_expires_at and self._indexed_items:
                return

            with self._connect() as conn:
                self._sync_if_needed(conn)
                rows = conn.execute(
                    """
                    SELECT tipo, codigo, descripcion, descripcion_normalizada, categoria
                    FROM codigos
                    ORDER BY codigo ASC
                    """
                ).fetchall()

            indexed: List[Tuple[str, str, str, str, str, str]] = []
            counts = {"CIE10": 0, "PROCEDIMIENTO": 0}
            groups_cie10 = set()
            groups_proc = set()
            groups_all = set()

            for r in rows:
                is_row = isinstance(r, sqlite3.Row)
                tipo = r["tipo"] if is_row else r[0]
                codigo = r["codigo"] if is_row else r[1]
                desc = r["descripcion"] if is_row else r[2]
                raw_norm = r["descripcion_normalizada"] if is_row else r[3]
                raw_cat = r["categoria"] if is_row else r[4]

                desc_str = desc or ""
                desc_norm = raw_norm or self.normalizer.normalize(desc_str)
                cat = (raw_cat or "").strip()

                code_str = (codigo or "").strip()
                code_upper = code_str.upper()

                indexed.append((tipo, code_str, code_upper, desc_str, cat, desc_norm))

                if tipo in counts:
                    counts[tipo] += 1
                if cat:
                    groups_all.add(cat)
                    if tipo == "CIE10":
                        groups_cie10.add(cat)
                    elif tipo == "PROCEDIMIENTO":
                        groups_proc.add(cat)

            counts["TOTAL"] = counts["CIE10"] + counts["PROCEDIMIENTO"]

            self._indexed_items = indexed
            self._counts_cache = counts
            self._groups_cache = {
                None: sorted(groups_all),
                "CIE10": sorted(groups_cie10),
                "PROCEDIMIENTO": sorted(groups_proc),
            }
            self._cache_expires_at = now + self.cache_ttl_seconds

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

            try:
                cols_info = conn.execute("PRAGMA table_info(codigos)").fetchall()
                cols = [
                    c["name"] if isinstance(c, sqlite3.Row) else c[1]
                    for c in cols_info
                ]
                if "usos" not in cols:
                    conn.execute(
                        "ALTER TABLE codigos ADD COLUMN usos INTEGER NOT NULL DEFAULT 0"
                    )
            except Exception:
                pass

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

                    CREATE TRIGGER IF NOT EXISTS codigos_ai AFTER INSERT ON codigos BEGIN
                        INSERT INTO codigos_fts(rowid, codigo, descripcion_normalizada)
                        VALUES (new.id, new.codigo, new.descripcion_normalizada);
                    END;

                    CREATE TRIGGER IF NOT EXISTS codigos_ad AFTER DELETE ON codigos BEGIN
                        INSERT INTO codigos_fts(codigos_fts, rowid, codigo, descripcion_normalizada)
                        VALUES ('delete', old.id, old.codigo, old.descripcion_normalizada);
                    END;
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

                if not self._use_turso:
                    conn.execute("INSERT INTO codigos_fts(codigos_fts) VALUES('rebuild')")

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
                if not self._use_turso:
                    conn.execute("INSERT INTO codigos_fts(codigos_fts) VALUES('rebuild')")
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
        self._refresh_cache_if_needed()
        with self._lock:
            return list(self._groups_cache.get(tipo, []))

    def count_by_type(self) -> dict:
        self._refresh_cache_if_needed()
        with self._lock:
            return dict(self._counts_cache or {"CIE10": 0, "PROCEDIMIENTO": 0, "TOTAL": 0})

    def search(
        self,
        query: str,
        tipo: Optional[TipoCatalogo] = None,
        grupo: Optional[str] = None,
        limit: int = 200,
    ) -> List[CodigoItem]:
        self._refresh_cache_if_needed()
        clean_q = self.normalizer.normalize(query or "").strip()
        clean_group = (grupo or "").strip()
        exact_code = clean_q.upper()
        tokens = [t for t in clean_q.split(" ") if t]
        tokens_upper = [t.upper() for t in tokens]

        ranked: List[Tuple[int, str, CodigoItem]] = []

        with self._lock:
            items = self._indexed_items
            for item_tipo, code, code_upper, desc, cat, desc_norm in items:
                if tipo and item_tipo != tipo:
                    continue
                if clean_group and cat != clean_group:
                    continue

                if not clean_q:
                    ranked.append(
                        (
                            0,
                            code,
                            CodigoItem(
                                tipo=item_tipo,
                                codigo=code,
                                descripcion=desc,
                                categoria=cat,
                            ),
                        )
                    )
                    if len(ranked) >= limit:
                        break
                    continue

                matched = True
                for tok, tok_up in zip(tokens, tokens_upper):
                    if (tok_up not in code_upper) and (tok not in desc_norm):
                        matched = False
                        break
                if not matched:
                    continue

                if code_upper == exact_code:
                    prio = 0
                elif code_upper.startswith(exact_code):
                    prio = 1
                elif desc_norm.startswith(clean_q):
                    prio = 2
                else:
                    prio = 3

                ranked.append(
                    (
                        prio,
                        code,
                        CodigoItem(
                            tipo=item_tipo,
                            codigo=code,
                            descripcion=desc,
                            categoria=cat,
                        ),
                    )
                )

        if clean_q:
            ranked.sort(key=lambda x: (x[0], x[1]))

        return [item for _, _, item in ranked[:limit]]