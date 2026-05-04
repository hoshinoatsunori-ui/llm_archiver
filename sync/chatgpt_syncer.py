"""
ChatGPT (chatgpt.com) 差分同期
conversations.jsonのmappingツリーをフラットな会話に変換
"""
import httpx
import sqlite3
from db.database import upsert_conversation


def _extract_linear_messages(mapping: dict) -> list[dict]:
    """
    ChatGPTのmappingツリー（DAG）から現在のブランチのみ線形抽出
    rootから leaf まで children[0] を辿る
    """
    # rootノードを探す（parentがNoneのもの）
    root_id = None
    for nid, node in mapping.items():
        if node.get("parent") is None:
            root_id = nid
            break
    if root_id is None:
        return []

    messages = []
    current_id = root_id
    visited = set()

    while current_id and current_id not in visited:
        visited.add(current_id)
        node = mapping.get(current_id, {})
        msg = node.get("message")

        if msg:
            role = msg.get("author", {}).get("role", "")
            content_obj = msg.get("content", {})
            parts = content_obj.get("parts", [])
            content = " ".join(p for p in parts if isinstance(p, str)).strip()

            if role in ("user", "assistant") and content:
                messages.append({
                    "id": msg["id"],
                    "role": role,
                    "content": content,
                    "created_at": _ts_to_iso(msg.get("create_time")),
                    "model": msg.get("metadata", {}).get("model_slug"),
                })

        children = node.get("children", [])
        current_id = children[0] if children else None

    return messages


def _ts_to_iso(ts) -> str | None:
    if ts is None:
        return None
    from datetime import datetime, timezone
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()


class ChatGPTSyncer:
    BASE = "https://chatgpt.com/backend-api"
    PROVIDER = "chatgpt"

    def __init__(self, cookie: str):
        self.cookie = cookie
        self.headers = {
            "Cookie": cookie,
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": "https://chatgpt.com/",
            "Accept": "application/json",
        }

    def verify(self) -> tuple[bool, str]:
        try:
            r = httpx.get(f"{self.BASE}/accounts/check/v4-2023-04-27",
                          headers=self.headers, timeout=10)
            if r.status_code == 200:
                return True, "OK"
            return False, f"HTTP {r.status_code}"
        except Exception as e:
            return False, str(e)

    def fetch_conversation_list(self, limit=100) -> list[dict]:
        """会話一覧をページネーションで全件取得"""
        result = []
        offset = 0
        while True:
            url = f"{self.BASE}/conversations?offset={offset}&limit={limit}"
            r = httpx.get(url, headers=self.headers, timeout=30)
            r.raise_for_status()
            data = r.json()
            items = data.get("items", [])
            result.extend(items)
            if len(items) < limit:
                break
            offset += limit
        return result

    def fetch_conversation_detail(self, conv_id: str) -> dict:
        url = f"{self.BASE}/conversation/{conv_id}"
        r = httpx.get(url, headers=self.headers, timeout=30)
        r.raise_for_status()
        return r.json()

    def sync(self, conn: sqlite3.Connection) -> dict:
        stats = {"checked": 0, "updated": 0, "errors": 0}

        conv_list = self.fetch_conversation_list()
        stats["checked"] = len(conv_list)

        for conv in conv_list:
            try:
                conv_id = conv["id"]
                updated_at = _ts_to_iso(conv.get("update_time")) or ""

                row = conn.execute(
                    "SELECT updated_at FROM conversations WHERE id=?", (conv_id,)
                ).fetchone()
                if row and row["updated_at"] >= updated_at:
                    continue

                detail = self.fetch_conversation_detail(conv_id)
                mapping = detail.get("mapping", {})
                messages = _extract_linear_messages(mapping)

                updated = upsert_conversation(
                    conn=conn,
                    provider=self.PROVIDER,
                    conv_id=conv_id,
                    title=conv.get("title") or "(無題)",
                    created_at=_ts_to_iso(conv.get("create_time")) or "",
                    updated_at=updated_at,
                    messages=messages,
                    raw_json=detail,
                )
                if updated:
                    stats["updated"] += 1

            except Exception as e:
                stats["errors"] += 1
                print(f"[ChatGPT] conv {conv.get('id')} error: {e}")

        conn.commit()
        return stats
