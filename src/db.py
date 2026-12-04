import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet


class GuruDB:
    """Multi-tenant, thread-scoped SQLite WAL store with Fernet BYOK keys, FTS5 search, and SM-2."""

    def __init__(self, db_path: str | Path, fernet_key: str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.fernet = Fernet(fernet_key.encode() if isinstance(fernet_key, str) else fernet_key)
        self._init_schema()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS tenants (
                    tenant_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    encrypted_key TEXT NOT NULL,
                    model TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    page_count INTEGER NOT NULL DEFAULT 0,
                    roadmap_json TEXT NOT NULL DEFAULT '[]',
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                    tenant_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL DEFAULT '',
                    page_num INTEGER NOT NULL,
                    content TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    content,
                    tenant_id UNINDEXED,
                    doc_id UNINDEXED,
                    page_num UNINDEXED,
                    content='chunks',
                    content_rowid='id'
                );
                CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
                    INSERT INTO chunks_fts(rowid, content, tenant_id, doc_id, page_num)
                    VALUES (new.id, new.content, new.tenant_id, new.doc_id, new.page_num);
                END;
                CREATE TABLE IF NOT EXISTS quiz_cards (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                    tenant_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL DEFAULT '',
                    concept TEXT NOT NULL,
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    page_num INTEGER NOT NULL DEFAULT 1,
                    repetitions INTEGER NOT NULL DEFAULT 0,
                    interval_days INTEGER NOT NULL DEFAULT 1,
                    ease_factor REAL NOT NULL DEFAULT 2.5,
                    next_review_at INTEGER NOT NULL DEFAULT 0,
                    last_shown_at INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            for tbl, col in [("documents", "thread_id"), ("chunks", "thread_id"), ("quiz_cards", "thread_id")]:
                cols = {r["name"] for r in c.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if col not in cols:
                    c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            card_cols = {r["name"] for r in c.execute("PRAGMA table_info(quiz_cards)").fetchall()}
            if "last_shown_at" not in card_cols:
                c.execute("ALTER TABLE quiz_cards ADD COLUMN last_shown_at INTEGER NOT NULL DEFAULT 0")

    def save_key(self, tenant_id: str, provider: str, raw_key: str, model: str) -> None:
        token = self.fernet.encrypt(raw_key.strip().encode()).decode()
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO tenants (tenant_id, provider, encrypted_key, model, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id) DO UPDATE SET
                    provider=excluded.provider,
                    encrypted_key=excluded.encrypted_key,
                    model=excluded.model,
                    updated_at=excluded.updated_at
                """,
                (tenant_id, provider.lower(), token, model, int(time.time())),
            )

    def get_key(self, tenant_id: str) -> Optional[dict]:
        with self._conn() as c:
            row = c.execute("SELECT provider, encrypted_key, model FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()
            if not row:
                return None
            return {
                "provider": row["provider"],
                "api_key": self.fernet.decrypt(row["encrypted_key"].encode()).decode(),
                "model": row["model"],
            }

    def add_document(
        self, tenant_id: str, title: str, pages: list[tuple[int, str]], roadmap_json: str, thread_id: str = ""
    ) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO documents (tenant_id, thread_id, title, page_count, roadmap_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (tenant_id, thread_id, title, len(pages), roadmap_json, int(time.time())),
            )
            doc_id = cur.lastrowid
            for page_num, text in pages:
                for chunk in _chunk_text(text, max_chars=1200):
                    c.execute(
                        "INSERT INTO chunks (doc_id, tenant_id, thread_id, page_num, content) VALUES (?, ?, ?, ?, ?)",
                        (doc_id, tenant_id, thread_id, page_num, chunk),
                    )
            return int(doc_id)

    def get_thread_docs(self, tenant_id: str, thread_id: Optional[str] = None) -> list[dict]:
        with self._conn() as c:
            if thread_id:
                rows = c.execute(
                    "SELECT id, title, page_count, roadmap_json FROM documents WHERE tenant_id = ? AND thread_id = ? ORDER BY id ASC",
                    (tenant_id, thread_id),
                ).fetchall()
                return [dict(r) for r in rows]
            row = c.execute(
                "SELECT id, title, page_count, roadmap_json FROM documents WHERE tenant_id = ? ORDER BY id DESC LIMIT 1",
                (tenant_id,),
            ).fetchone()
            return [dict(row)] if row else []

    def search_chunks(
        self, tenant_id: str, query: str, doc_ids: Optional[list[int]] = None, limit: int = 5
    ) -> list[dict]:
        terms = [t for t in "".join(ch if ch.isalnum() else " " for ch in query).split() if len(t) > 1]
        with self._conn() as c:
            if doc_ids:
                placeholders = ",".join("?" for _ in doc_ids)
                if terms:
                    fts_q = " OR ".join(terms[:8])
                    rows = c.execute(
                        f"""
                        SELECT c.page_num, c.content, d.title FROM chunks_fts f
                        JOIN chunks c ON c.id = f.rowid
                        JOIN documents d ON d.id = c.doc_id
                        WHERE chunks_fts MATCH ? AND c.tenant_id = ? AND c.doc_id IN ({placeholders})
                        ORDER BY rank LIMIT ?
                        """,
                        (fts_q, tenant_id, *doc_ids, limit),
                    ).fetchall()
                    if rows:
                        return [dict(r) for r in rows]
                rows = c.execute(
                    f"""
                    SELECT c.page_num, c.content, d.title FROM chunks c
                    JOIN documents d ON d.id = c.doc_id
                    WHERE c.tenant_id = ? AND c.doc_id IN ({placeholders})
                    ORDER BY c.id ASC LIMIT ?
                    """,
                    (tenant_id, *doc_ids, limit),
                ).fetchall()
                return [dict(r) for r in rows]
            return []

    def add_quiz_cards(self, tenant_id: str, doc_id: int, cards: list[dict], thread_id: str = "") -> None:
        now = int(time.time())
        with self._conn() as c:
            for card in cards:
                c.execute(
                    """
                    INSERT INTO quiz_cards (doc_id, tenant_id, thread_id, concept, question, answer, page_num, next_review_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc_id,
                        tenant_id,
                        thread_id,
                        card["concept"],
                        card["question"],
                        card["answer"],
                        int(card.get("page_num", 1)),
                        now,
                    ),
                )

    def get_due_card(self, tenant_id: str, thread_id: Optional[str] = None) -> Optional[dict]:
        now = int(time.time())
        with self._conn() as c:
            where = ["tenant_id = ?"]
            params: list = [tenant_id]
            if thread_id:
                where.append("thread_id = ?")
                params.append(thread_id)
            sql = (
                f"SELECT * FROM quiz_cards WHERE {' AND '.join(where)} "
                "ORDER BY (next_review_at <= ?) DESC, last_shown_at ASC, next_review_at ASC, id ASC LIMIT 1"
            )
            row = c.execute(sql, [*params, now]).fetchone()
            if not row:
                return None
            c.execute("UPDATE quiz_cards SET last_shown_at = ? WHERE id = ?", (now, row["id"]))
            return dict(row)

    def review_card_sm2(self, card_id: int, quality: int) -> dict:
        """Apply SM-2 spaced repetition algorithm (quality: 0..5). Returns updated interval_days."""
        with self._conn() as c:
            row = c.execute("SELECT repetitions, interval_days, ease_factor FROM quiz_cards WHERE id = ?", (card_id,)).fetchone()
            if not row:
                return {"interval_days": 1}
            reps, interval, ef = row["repetitions"], row["interval_days"], row["ease_factor"]
            if quality < 3:
                reps = 0
                interval = 1
            else:
                if reps == 0:
                    interval = 1
                elif reps == 1:
                    interval = 6
                else:
                    interval = round(interval * ef)
                reps += 1
            ef = max(1.3, ef + (0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02)))
            next_due = int(time.time()) + interval * 86400
            c.execute(
                "UPDATE quiz_cards SET repetitions=?, interval_days=?, ease_factor=?, next_review_at=? WHERE id=?",
                (reps, interval, ef, next_due, card_id),
            )
            return {"interval_days": interval, "repetitions": reps, "ease_factor": round(ef, 2)}


def _chunk_text(text: str, max_chars: int = 1200) -> list[str]:
    clean = " ".join(text.split())
    if not clean:
        return []
    return [clean[i : i + max_chars] for i in range(0, len(clean), max_chars)]
