"""
Claude (claude.ai) 差分同期
セッションCookieを使ってInternal HTTPエンドポイントから取得
"""
import httpx
import sqlite3
from db.database import upsert_conversation


class ClaudeSyncer:
    BASE = "https://claude.ai/api"
    PROVIDER = "claude"

    def __init__(self, cookie: str, org_id: str):
        self.cookie = cookie
        self.org_id = org_id
        self.headers = {
            "Cookie": cookie,
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": "https://claude.ai/",
            "Accept": "application/json",
        }

    def verify(self) -> tuple[bool, str]:
        """接続確認。(ok, message)を返す"""
        try:
            url = f"{self.BASE}/organizations"
            r = httpx.get(url, headers=self.headers, timeout=10)
            if r.status_code == 200:
                orgs = r.json()
                if orgs:
                    # org_idが未設定なら1つ目を返す
                    detected_org = orgs[0].get("uuid", "")
                    return True, detected_org
            return False, f"HTTP {r.status_code}"
        except Exception as e:
            return False, str(e)

    def fetch_conversation_list(self) -> list[dict]:
        """会話一覧を取得（updated_at降順）"""
        url = f"{self.BASE}/organizations/{self.org_id}/chat_conversations"
        r = httpx.get(url, headers=self.headers, timeout=30)
        r.raise_for_status()
        return r.json()

    def fetch_conversation_detail(self, conv_uuid: str) -> dict:
        """特定会話の全メッセージを取得"""
        url = f"{self.BASE}/organizations/{self.org_id}/chat_conversations/{conv_uuid}"
        r = httpx.get(url, headers=self.headers, timeout=30)
        r.raise_for_status()
        return r.json()

    def sync(self, conn: sqlite3.Connection) -> dict:
        """差分同期実行。統計を返す"""
        stats = {"checked": 0, "updated": 0, "errors": 0}

        conv_list = self.fetch_conversation_list()
        stats["checked"] = len(conv_list)

        for conv in conv_list:
            try:
                conv_id = conv["uuid"]
                updated_at = conv.get("updated_at", "")

                # updated_at で差分チェック（詳細取得前の早期スキップ）
                row = conn.execute(
                    "SELECT updated_at FROM conversations WHERE id=?", (conv_id,)
                ).fetchone()
                if row and row["updated_at"] >= updated_at:
                    continue

                # 詳細取得
                detail = self.fetch_conversation_detail(conv_id)
                raw_messages = detail.get("chat_messages", [])

                # 正規化
                messages = []
                for m in raw_messages:
                    content = m.get("text", "")
                    if not content:
                        continue
                    messages.append({
                        "id": m["uuid"],
                        "role": "user" if m["sender"] == "human" else "assistant",
                        "content": content,
                        "created_at": m.get("created_at"),
                        "model": detail.get("model"),
                    })

                updated = upsert_conversation(
                    conn=conn,
                    provider=self.PROVIDER,
                    conv_id=conv_id,
                    title=conv.get("name") or "(無題)",
                    created_at=conv.get("created_at", ""),
                    updated_at=updated_at,
                    messages=messages,
                    raw_json=detail,
                )
                if updated:
                    stats["updated"] += 1

            except Exception as e:
                stats["errors"] += 1
                print(f"[Claude] conv {conv.get('uuid')} error: {e}")

        conn.commit()
        return stats
