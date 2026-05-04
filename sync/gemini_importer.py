"""
Gemini ログインポーター（Level 1: JSONファイル監視）
AI Chat Exporter拡張でエクスポートしたJSONを読み込む
"""
import json
import sqlite3
from pathlib import Path
from db.database import upsert_conversation


def _parse_gemini_json(data: dict, filename: str) -> dict | None:
    """
    AI Chat Exporter が出力するGemini JSONを正規化
    フォーマット: {title, messages: [{role, content, timestamp}]}
    """
    try:
        messages_raw = data.get("messages", [])
        messages = []
        for i, m in enumerate(messages_raw):
            role = m.get("role", "").lower()
            if role not in ("user", "assistant", "model"):
                continue
            content = m.get("content") or m.get("text") or ""
            if not content:
                continue
            messages.append({
                "id": f"gemini_{filename}_{i}",
                "role": "assistant" if role == "model" else role,
                "content": content,
                "created_at": m.get("timestamp") or m.get("created_at"),
                "model": data.get("model"),
            })

        return {
            "id": data.get("id") or f"gemini_{filename}",
            "title": data.get("title") or filename,
            "created_at": data.get("created_at") or data.get("timestamp") or "",
            "updated_at": data.get("updated_at") or data.get("timestamp") or "",
            "messages": messages,
        }
    except Exception as e:
        print(f"[Gemini] parse error {filename}: {e}")
        return None


def import_file(conn: sqlite3.Connection, filepath: Path) -> bool:
    """JSONファイル1件をインポート。成功したらTrue"""
    try:
        with open(filepath, encoding="utf-8") as f:
            data = json.load(f)

        parsed = _parse_gemini_json(data, filepath.stem)
        if not parsed:
            return False

        updated = upsert_conversation(
            conn=conn,
            provider="gemini",
            conv_id=parsed["id"],
            title=parsed["title"],
            created_at=parsed["created_at"],
            updated_at=parsed["updated_at"],
            messages=parsed["messages"],
            raw_json=data,
        )
        conn.commit()
        return True
    except Exception as e:
        print(f"[Gemini] import_file error {filepath}: {e}")
        return False


def import_directory(conn: sqlite3.Connection, dirpath: Path) -> dict:
    """ディレクトリ内の全JSONをインポート"""
    stats = {"total": 0, "imported": 0, "errors": 0}
    for f in dirpath.glob("*.json"):
        stats["total"] += 1
        if import_file(conn, f):
            stats["imported"] += 1
        else:
            stats["errors"] += 1
    return stats
