import sqlite3
import os
from typing import Optional, Tuple, List, Dict, Union


class MappingStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._init()

    def _conn(self):
        return sqlite3.connect(self.db_path)

    def _init(self):
        with self._conn() as c:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS mapping (
                    entity_type TEXT NOT NULL,
                    tally_guid TEXT NOT NULL,
                    odoo_model TEXT NOT NULL,
                    odoo_id INTEGER NOT NULL,
                    tally_master_id TEXT,
                    tally_record_id TEXT,
                    PRIMARY KEY (entity_type, tally_guid)
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS checkpoints (
                    entity_type TEXT PRIMARY KEY,
                    last_sync_at TEXT
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS dead_letter (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_type TEXT NOT NULL,
                    source_id TEXT,
                    error TEXT NOT NULL,
                    payload TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            # Ensure optional columns exist on older databases
            columns = {row[1] for row in c.execute("PRAGMA table_info(mapping)")}
            if "tally_master_id" not in columns:
                c.execute("ALTER TABLE mapping ADD COLUMN tally_master_id TEXT")
            if "tally_record_id" not in columns:
                c.execute("ALTER TABLE mapping ADD COLUMN tally_record_id TEXT")
            if "tally_alter_id" not in columns:
                c.execute("ALTER TABLE mapping ADD COLUMN tally_alter_id TEXT")

    def get(self, entity_type: str, tally_guid: str) -> Optional[Tuple[str, int]]:
        with self._conn() as c:
            cur = c.execute(
                "SELECT odoo_model, odoo_id FROM mapping WHERE entity_type=? AND tally_guid=?",
                (entity_type, tally_guid),
            )
            row = cur.fetchone()
            return (row[0], row[1]) if row else None

    def resolve(
        self,
        entity_type: str,
        tally_guid: Optional[str] = None,
        tally_master_id: Optional[str] = None,
        tally_record_ids: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Optional[Union[str, int]]]]:
        checks = []
        if tally_guid:
            checks.append(("tally_guid", tally_guid))
        if tally_master_id:
            checks.append(("tally_master_id", tally_master_id))
        if tally_record_ids:
            for rec_id in {rid for rid in tally_record_ids if rid}:
                checks.append(("tally_record_id", rec_id))
        if not checks:
            return None
        where_clause = " OR ".join(f"{col}=?" for col, _ in checks)
        params = [entity_type] + [val for _, val in checks]
        with self._conn() as c:
            cur = c.execute(
                f"""
                SELECT odoo_model, odoo_id, tally_guid, tally_master_id, tally_record_id, tally_alter_id
                FROM mapping
                WHERE entity_type=? AND ({where_clause})
                ORDER BY rowid DESC
                LIMIT 1
                """,
                params,
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "odoo_model": row[0],
                "odoo_id": row[1],
                "tally_guid": row[2],
                "tally_master_id": row[3],
                "tally_record_id": row[4],
                "tally_alter_id": row[5] if len(row) > 5 else None,
            }

    def upsert(
        self,
        entity_type: str,
        tally_guid: str,
        odoo_model: str,
        odoo_id: int,
        tally_master_id: Optional[str] = None,
        tally_record_id: Optional[str] = None,
        tally_alter_id: Optional[str] = None,
    ) -> None:
        if not tally_guid:
            raise ValueError("tally_guid is required for mapping upsert")
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO mapping(entity_type, tally_guid, odoo_model, odoo_id, tally_master_id, tally_record_id, tally_alter_id)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(entity_type, tally_guid) DO UPDATE SET
                    odoo_model=excluded.odoo_model,
                    odoo_id=excluded.odoo_id,
                    tally_master_id=COALESCE(excluded.tally_master_id, tally_master_id),
                    tally_record_id=COALESCE(excluded.tally_record_id, tally_record_id),
                    tally_alter_id=COALESCE(excluded.tally_alter_id, tally_alter_id)
                """,
                (entity_type, tally_guid, odoo_model, odoo_id, tally_master_id, tally_record_id, tally_alter_id),
            )

    def dead_letter(self, entity_type: str | None, source_id: str | None, error: str, payload: str | None = None) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO dead_letter(entity_type, source_id, error, payload) VALUES(?,?,?,?)",
                (entity_type or "", source_id or "", error[:1000], (payload or "")[:5000]),
            )

    def list_dead_letters(self, entity_type: str | None = None, limit: int = 100):
        with self._conn() as c:
            if entity_type:
                cur = c.execute(
                    "SELECT id, entity_type, source_id, error, created_at FROM dead_letter WHERE entity_type=? ORDER BY id DESC LIMIT ?",
                    (entity_type, limit),
                )
            else:
                cur = c.execute(
                    "SELECT id, entity_type, source_id, error, created_at FROM dead_letter ORDER BY id DESC LIMIT ?",
                    (limit,),
                )
            return [dict(zip([c[0] for c in cur.description], row)) for row in cur.fetchall()]
