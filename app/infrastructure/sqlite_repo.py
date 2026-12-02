import sqlite3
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
    def __init__(self, db_path: str, normalizer: TextNormalizer):
        self.db_path = db_path
        self.normalizer = normalizer
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;

                CREATE TABLE IF NOT EXISTS codigos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tipo TEXT NOT NULL CHECK(tipo IN ('CIE10', 'PROCEDIMIENTO')),
                    codigo TEXT NOT NULL,
                    descripcion TEXT NOT NULL,
                    descripcion_normalizada TEXT NOT NULL,
                    categoria TEXT DEFAULT '',
                    usos INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_codigos_tipo_codigo
                    ON codigos(tipo, codigo);

                CREATE INDEX IF NOT EXISTS idx_codigos_categoria
                    ON codigos(tipo, categoria);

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

            cols = [
                r["name"] for r in conn.execute("PRAGMA table_info(codigos)").fetchall()
            ]
            if "usos" not in cols:
                conn.execute(
                    "ALTER TABLE codigos ADD COLUMN usos INTEGER NOT NULL DEFAULT 0"
                )

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_codigos_usos
                    ON codigos(tipo, usos DESC)
                """
            )

    def save_batch(
        self, items: Iterable[CodigoItem], tipo: TipoCatalogo, replace: bool = True
    ) -> int:
        items_list = list(items)
        with self._connect() as conn:
            existing_uses = {
                r["codigo"]: r["usos"]
                for r in conn.execute(
                    "SELECT codigo, usos FROM codigos WHERE tipo = ? AND usos > 0",
                    (tipo,),
                ).fetchall()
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
            # Reconstruir FTS para asegurar sincronización total tras cargas masivas
            conn.execute("INSERT INTO codigos_fts(codigos_fts) VALUES('rebuild')")
        return len(items_list)

    def clear_by_type(self, tipo: TipoCatalogo) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM codigos WHERE tipo = ?", (tipo,))
            conn.execute("INSERT INTO codigos_fts(codigos_fts) VALUES('rebuild')")

    def increment_usage(self, tipo: TipoCatalogo, codigo: str) -> int:
        clean_code = codigo.strip().upper()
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
        return int(row["usos"]) if row else 0

    def top_used(self, tipo: TipoCatalogo, limit: int = 15) -> List[dict]:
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
        return [
            {
                "tipo": r["tipo"],
                "codigo": r["codigo"],
                "descripcion": r["descripcion"],
                "categoria": r["categoria"] or "",
                "usos": int(r["usos"]),
            }
            for r in rows
        ]

    def list_groups(self, tipo: Optional[TipoCatalogo] = "CIE10") -> List[str]:
        with self._connect() as conn:
            if tipo:
                rows = conn.execute(
                    """
                    SELECT DISTINCT categoria
                    FROM codigos
                    WHERE tipo = ? AND TRIM(categoria) != ''
                    ORDER BY categoria ASC
                    """,
                    (tipo,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT DISTINCT categoria
                    FROM codigos
                    WHERE TRIM(categoria) != ''
                    ORDER BY categoria ASC
                    """
                ).fetchall()
        return [r["categoria"] for r in rows]

    def count_by_type(self) -> dict:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT tipo, COUNT(*) as total FROM codigos GROUP BY tipo"
            ).fetchall()
        counts = {"CIE10": 0, "PROCEDIMIENTO": 0}
        for r in rows:
            counts[r["tipo"]] = r["total"]
        counts["TOTAL"] = counts["CIE10"] + counts["PROCEDIMIENTO"]
        return counts

    def _fallback_like_search(
        self,
        conn: sqlite3.Connection,
        clean_q: str,
        tipo: Optional[TipoCatalogo],
        grupo: Optional[str],
        limit: int,
    ) -> List[sqlite3.Row]:
        tokens = [t for t in clean_q.split(" ") if t]
        sql = """
            SELECT tipo, codigo, descripcion, categoria,
                   CASE
                       WHEN UPPER(codigo) = ? THEN 0
                       WHEN UPPER(codigo) LIKE ? THEN 1
                       ELSE 2
                   END AS prioridad
            FROM codigos
            WHERE 1=1
        """
        exact_code = clean_q.upper()
        params: list = [exact_code, f"{exact_code}%"]

        if tipo:
            sql += " AND tipo = ?"
            params.append(tipo)
        if grupo:
            sql += " AND categoria = ?"
            params.append(grupo)

        for tok in tokens:
            like_tok = f"%{tok}%"
            sql += " AND (UPPER(codigo) LIKE ? OR descripcion_normalizada LIKE ?)"
            params.extend([like_tok.upper(), like_tok])

        sql += " ORDER BY prioridad ASC, codigo ASC LIMIT ?"
        params.append(limit)
        return conn.execute(sql, params).fetchall()

    def search(
        self,
        query: str,
        tipo: Optional[TipoCatalogo] = None,
        grupo: Optional[str] = None,
        limit: int = 200,
    ) -> List[CodigoItem]:
        clean_q = self.normalizer.normalize(query)
        with self._connect() as conn:
            if not clean_q:
                sql = "SELECT tipo, codigo, descripcion, categoria FROM codigos WHERE 1=1"
                params: list = []
                if tipo:
                    sql += " AND tipo = ?"
                    params.append(tipo)
                if grupo:
                    sql += " AND categoria = ?"
                    params.append(grupo)
                sql += " ORDER BY codigo ASC LIMIT ?"
                params.append(limit)
                rows = conn.execute(sql, params).fetchall()
            else:
                tokens = [t for t in clean_q.split(" ") if t]
                fts_query = " AND ".join(f'"{t}"*' for t in tokens)
                exact_code = clean_q.upper()

                sql = """
                    SELECT c.tipo, c.codigo, c.descripcion, c.categoria,
                           CASE
                               WHEN UPPER(c.codigo) = ? THEN 0
                               WHEN UPPER(c.codigo) LIKE ? THEN 1
                               ELSE 2
                           END AS prioridad
                    FROM codigos_fts f
                    JOIN codigos c ON c.id = f.rowid
                    WHERE codigos_fts MATCH ?
                """
                params = [exact_code, f"{exact_code}%", fts_query]
                if tipo:
                    sql += " AND c.tipo = ?"
                    params.append(tipo)
                if grupo:
                    sql += " AND c.categoria = ?"
                    params.append(grupo)

                sql += " ORDER BY prioridad ASC, bm25(codigos_fts) ASC, c.codigo ASC LIMIT ?"
                params.append(limit)

                try:
                    rows = conn.execute(sql, params).fetchall()
                except sqlite3.OperationalError:
                    rows = []

                if not rows:
                    rows = self._fallback_like_search(
                        conn=conn,
                        clean_q=clean_q,
                        tipo=tipo,
                        grupo=grupo,
                        limit=limit,
                    )

        return [
            CodigoItem(
                tipo=r["tipo"],
                codigo=r["codigo"],
                descripcion=r["descripcion"],
                categoria=r["categoria"] or "",
            )
            for r in rows
        ]
