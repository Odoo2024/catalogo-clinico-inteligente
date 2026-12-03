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

        # Caché para los contadores y grupos
        self._counts_cache: Optional[dict] = None
        self._groups_cache: dict = {}
        self._cache_expires_at: float = 0.0

        self._ensure_parent_dir(self.db_path)
        self._init_db()

    def _ensure_parent_dir(self, path: str) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    def _connect(self):
        # Conexión 100% local, sin Turso ni red. Ultrarrápido.
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _invalidate_cache(self) -> None:
        with self._lock:
            self._cache_expires_at = 0.0
            self._counts_cache = None
            self._groups_cache = {}

    def _init_db(self) -> None:
        with self._connect() as conn:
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
            conn.execute("CREATE INDEX IF NOT EXISTS idx_codigos_tipo_codigo ON codigos(tipo, codigo)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_codigos_categoria ON codigos(tipo, categoria)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_codigos_desc_norm ON codigos(descripcion_normalizada)")
            
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS codigos_fts USING fts5(
                    codigo,
                    descripcion_normalizada,
                    content='codigos',
                    content_rowid='id'
                );
                """
            )
            conn.commit()

    # ... (El resto de métodos save_batch, clear_by_type, increment_usage, 
    # top_used, list_groups, count_by_type y search se mantienen EXACTAMENTE IGUAL 
    # que en la versión anterior que tenías, usando self._connect()).
    # Solo asegúrate de que NO haya referencias a `libsql` ni `self._use_turso`.