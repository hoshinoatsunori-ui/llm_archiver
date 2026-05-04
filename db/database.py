"""
SQLite + FTS5 データベース管理
原本blob（gzip圧縮）と正規化テーブルの2層構造
"""
import sqlite3
import gzip
import hashlib
import json
import os
from pathlib import Path

DB_PATH = Path(__file__).parent.parent / "archive.db"
BLOB_DIR = Path(__file__).parent.parent / "blobs"
BLOB_DIR.mkdir(exist_ok=True)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    conn = get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS conversations (
            id          TEXT PRIMARY KEY,   -- provider内UUID
            provider    TEXT NOT NULL,      -- 'claude'|'chatgpt'|'gemini'
            title       TEXT,
            blob_sha256 TEXT,               -- 原本blobのSHA-256
            created_at  TEXT,               -- ISO8601
            updated_at  TEXT,               -- 差分検出に使用
            imported_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS messages (
            id              TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL REFERENCES conversations(id),
            role            TEXT NOT NULL,   -- 'user'|'assistant'|'system'
            content         TEXT NOT NULL,
            created_at      TEXT,
            model           TEXT
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            content,
            content='messages',
            content_rowid='rowid',
            tokenize='unicode61'
        );

        CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, content) VALUES (new.rowid, new.content);
        END;

        CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, content) VALUES('delete', old.rowid, old.content);
            INSERT INTO messages_fts(rowid, content) VALUES (new.rowid, new.content);
        END;

        CREATE INDEX IF NOT EXISTS idx_conv_provider ON conversations(provider);
        CREATE INDEX IF NOT EXISTS idx_conv_updated  ON conversations(updated_at DESC);
        CREATE INDEX IF NOT EXISTS idx_msg_conv      ON messages(conversation_id);
    """)
    conn.commit()
    conn.close()


def save_blob(raw_json: dict) -> str:
    """原本JSONをgzip圧縮してSHA-256ハッシュ名で保存。ハッシュを返す"""
    data = json.dumps(raw_json, ensure_ascii=False).encode("utf-8")
    sha = hashlib.sha256(data).hexdigest()
    path = BLOB_DIR / f"{sha}.json.gz"
    if not path.exists():
        with gzip.open(path, "wb") as f:
            f.write(data)
    return sha


def load_blob(sha256: str) -> dict:
    """blobを読み込んでdictで返す"""
    path = BLOB_DIR / f"{sha256}.json.gz"
    with gzip.open(path, "rb") as f:
        return json.loads(f.read().decode("utf-8"))


def upsert_conversation(conn: sqlite3.Connection, provider: str,
                        conv_id: str, title: str,
                        created_at: str, updated_at: str,
                        messages: list[dict], raw_json: dict):
    """会話と全メッセージをupsert。差分がなければスキップ"""
    # updated_at で差分チェック
    row = conn.execute(
        "SELECT updated_at FROM conversations WHERE id=?", (conv_id,)
    ).fetchone()
    if row and row["updated_at"] >= updated_at:
        return False  # 変化なし

    sha = save_blob(raw_json)

    conn.execute("""
        INSERT INTO conversations(id, provider, title, blob_sha256, created_at, updated_at)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            title=excluded.title,
            blob_sha256=excluded.blob_sha256,
            updated_at=excluded.updated_at,
            imported_at=datetime('now')
    """, (conv_id, provider, title, sha, created_at, updated_at))

    # メッセージは全削除→再挿入（FTS再構築）
    conn.execute("DELETE FROM messages WHERE conversation_id=?", (conv_id,))
    for msg in messages:
        conn.execute("""
            INSERT OR IGNORE INTO messages(id, conversation_id, role, content, created_at, model)
            VALUES (?,?,?,?,?,?)
        """, (
            msg["id"],
            conv_id,
            msg["role"],
            msg["content"],
            msg.get("created_at"),
            msg.get("model"),
        ))
    return True  # 更新あり


def get_setting(key: str, default=None):
    conn = get_conn()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_setting(key: str, value: str):
    conn = get_conn()
    conn.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value)
    )
    conn.commit()
    conn.close()
