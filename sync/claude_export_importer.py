"""
Claude公式エクスポートZIPインポーター
claude.ai Settings → Export Data で取得した ZIP の conversations.json を対象とする

ZIPの構造:
  conversations.json   ← メイン（89件程度）
  users.json
  projects/*.json
  memories.json
  design_chats/*.json

chat_messages[].text フィールドに本文が入っている（contentは構造化配列）
"""
import json
import sqlite3
import zipfile
from pathlib import Path

from db.database import upsert_conversation


def _parse_messages(raw_msgs: list[dict], default_model: str | None = None) -> list[dict]:
    """chat_messages配列を正規化されたmessagesリストに変換"""
    messages = []
    for m in raw_msgs:
        sender = m.get("sender", "")
        role = "user" if sender == "human" else "assistant"

        # textフィールド優先、なければcontent配列からテキストを結合
        text = m.get("text", "").strip()
        if not text:
            content_arr = m.get("content", [])
            if isinstance(content_arr, list):
                text = " ".join(
                    c.get("text", "") for c in content_arr
                    if isinstance(c, dict) and c.get("type") == "text"
                ).strip()

        if not text:
            continue

        messages.append({
            "id":         m["uuid"],
            "role":       role,
            "content":    text,
            "created_at": m.get("created_at"),
            "model":      default_model,
        })
    return messages


def import_zip(conn: sqlite3.Connection, zip_path: Path) -> dict:
    """
    Claude公式エクスポートZIPをインポート
    returns: {"total": n, "imported": n, "skipped": n, "errors": n}
    """
    stats = {"total": 0, "imported": 0, "skipped": 0, "errors": 0}

    with zipfile.ZipFile(zip_path, "r") as zf:
        # conversations.json を探す
        names = zf.namelist()
        conv_file = next((n for n in names if n.endswith("conversations.json")), None)
        if not conv_file:
            raise FileNotFoundError("conversations.json が ZIP内に見つかりません")

        with zf.open(conv_file) as f:
            data = json.load(f)

    if not isinstance(data, list):
        raise ValueError("conversations.json の形式が予期しない構造です")

    stats["total"] = len(data)

    for conv in data:
        try:
            conv_id    = conv["uuid"]
            title      = conv.get("name") or "(無題)"
            created_at = conv.get("created_at", "")
            updated_at = conv.get("updated_at", "")
            raw_msgs   = conv.get("chat_messages", [])

            if not raw_msgs:
                stats["skipped"] += 1
                continue

            messages = _parse_messages(raw_msgs)
            if not messages:
                stats["skipped"] += 1
                continue

            updated = upsert_conversation(
                conn=conn,
                provider="claude",
                conv_id=conv_id,
                title=title,
                created_at=created_at,
                updated_at=updated_at,
                messages=messages,
                raw_json=conv,
            )
            if updated:
                stats["imported"] += 1
            else:
                stats["skipped"] += 1

        except Exception as e:
            stats["errors"] += 1
            print(f"[ClaudeImport] conv {conv.get('uuid','?')} error: {e}")

    conn.commit()
    return stats


def import_json(conn: sqlite3.Connection, json_path: Path) -> dict:
    """解凍済みのconversations.jsonを直接インポート"""
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        raise ValueError("conversations.json の形式が予期しない構造です")

    stats = {"total": len(data), "imported": 0, "skipped": 0, "errors": 0}

    for conv in data:
        try:
            conv_id    = conv["uuid"]
            title      = conv.get("name") or "(無題)"
            created_at = conv.get("created_at", "")
            updated_at = conv.get("updated_at", "")
            raw_msgs   = conv.get("chat_messages", [])

            if not raw_msgs:
                stats["skipped"] += 1
                continue

            messages = _parse_messages(raw_msgs)
            if not messages:
                stats["skipped"] += 1
                continue

            updated = upsert_conversation(
                conn=conn,
                provider="claude",
                conv_id=conv_id,
                title=title,
                created_at=created_at,
                updated_at=updated_at,
                messages=messages,
                raw_json=conv,
            )
            if updated:
                stats["imported"] += 1
            else:
                stats["skipped"] += 1

        except Exception as e:
            stats["errors"] += 1
            print(f"[ClaudeImport] conv {conv.get('uuid','?')} error: {e}")

    conn.commit()
    return stats