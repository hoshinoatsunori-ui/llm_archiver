"""
Gemini マイアクティビティHTMLインポーター
Google Takeout → マイアクティビティ → Gemini アプリ で取得した
マイアクティビティ.html を解析してインポートする

構造:
  outer-cell × N件 (各1ターンのやり取り)
    content-cell:
      "送信したメッセージ: {user_text}{datetime}{gemini_response}"

注意: このHTMLは会話スレッドではなく個別ターンのリスト。
      同日の連続ターンを1会話としてグループ化する。
"""
import re
import hashlib
import sqlite3
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    from bs4 import BeautifulSoup
except ImportError:
    raise ImportError("pip install beautifulsoup4 が必要です")

from db.database import upsert_conversation

# 日時パターン: "2026/05/03 21:50:11 JST"
_DT_PATTERN = re.compile(
    r'(\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2})\s*JST'
)
_MSG_PREFIX = "送信したメッセージ:\xa0"
_MSG_PREFIX2 = "送信したメッセージ: "


def _parse_jst_to_iso(dt_str: str) -> str:
    """2026/05/03 21:50:11 → ISO8601 UTC"""
    dt = datetime.strptime(dt_str.strip(), "%Y/%m/%d %H:%M:%S")
    # JSTはUTC+9
    dt_utc = dt - timedelta(hours=9)
    return dt_utc.replace(tzinfo=timezone.utc).isoformat()


def _parse_turns_from_html(html_path: Path) -> list[dict]:
    """
    HTMLを解析してターンリストを返す
    [{user, gemini, timestamp_iso, date_key}]
    """
    with open(html_path, encoding="utf-8") as f:
        soup = BeautifulSoup(f, "html.parser")

    cells = soup.find_all("div", class_="outer-cell")
    turns = []

    for cell in cells:
        content_el = cell.find("div", class_="content-cell")
        if not content_el:
            continue

        raw = content_el.get_text(separator="\n", strip=True)

        # ユーザー発言を抽出
        user_text = ""
        if raw.startswith(_MSG_PREFIX):
            raw = raw[len(_MSG_PREFIX):]
        elif raw.startswith(_MSG_PREFIX2):
            raw = raw[len(_MSG_PREFIX2):]
        else:
            continue  # Geminiアプリ以外のアクティビティはスキップ

        # 日時を探す
        m = _DT_PATTERN.search(raw)
        if not m:
            continue

        dt_str  = m.group(1)
        dt_iso  = _parse_jst_to_iso(dt_str)
        date_key = dt_iso[:10]  # YYYY-MM-DD

        user_text  = raw[:m.start()].strip()
        gemini_text = raw[m.end():].strip()

        if not user_text:
            continue

        turns.append({
            "user":          user_text,
            "gemini":        gemini_text,
            "timestamp_iso": dt_iso,
            "date_key":      date_key,
        })

    # 新しい順 → 古い順に並び替え
    turns.sort(key=lambda x: x["timestamp_iso"])
    return turns


def _group_into_conversations(turns: list[dict],
                              gap_minutes: int = 60) -> list[dict]:
    """
    時間的に近いターンを1会話にグループ化する
    gap_minutes 以上空いたら別会話とみなす
    """
    if not turns:
        return []

    conversations = []
    current = [turns[0]]

    for turn in turns[1:]:
        prev_ts = datetime.fromisoformat(current[-1]["timestamp_iso"])
        curr_ts = datetime.fromisoformat(turn["timestamp_iso"])
        gap = (curr_ts - prev_ts).total_seconds() / 60

        if gap > gap_minutes:
            conversations.append(current)
            current = [turn]
        else:
            current.append(turn)

    conversations.append(current)
    return conversations


def _build_title(turns: list[dict]) -> str:
    """最初のユーザー発言の先頭40文字をタイトルに"""
    first = turns[0]["user"]
    return first[:40] + ("…" if len(first) > 40 else "")


def import_zip(conn: sqlite3.Connection, zip_path: Path) -> dict:
    """
    Gemini TakeoutのZIPをインポート
    マイアクティビティ.html を自動検出する
    """
    import tempfile, shutil
    tmp_dir = Path(tempfile.mkdtemp())
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(tmp_dir)

        # マイアクティビティ.html を探す（最大サイズのHTMLが対象）
        htmls = list(tmp_dir.rglob("*.html"))
        htmls.sort(key=lambda x: x.stat().st_size, reverse=True)

        if not htmls:
            return {"total": 0, "imported": 0, "skipped": 0, "errors": 0,
                    "msg": "HTMLファイルが見つかりません"}

        main_html = htmls[0]
        return import_html(conn, main_html)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def import_html(conn: sqlite3.Connection, html_path: Path) -> dict:
    """マイアクティビティHTMLを直接インポート"""
    stats = {"total": 0, "imported": 0, "skipped": 0, "errors": 0}

    turns = _parse_turns_from_html(html_path)
    if not turns:
        return stats

    conversations = _group_into_conversations(turns, gap_minutes=120)
    stats["total"] = len(conversations)

    for conv_turns in conversations:
        try:
            # 会話IDはタイムスタンプ+先頭テキストのハッシュ
            seed = conv_turns[0]["timestamp_iso"] + conv_turns[0]["user"]
            conv_id = "gemini_" + hashlib.md5(seed.encode()).hexdigest()[:16]

            title      = _build_title(conv_turns)
            created_at = conv_turns[0]["timestamp_iso"]
            updated_at = conv_turns[-1]["timestamp_iso"]

            messages = []
            for i, t in enumerate(conv_turns):
                # ユーザー発言
                messages.append({
                    "id":         f"{conv_id}_u{i}",
                    "role":       "user",
                    "content":    t["user"],
                    "created_at": t["timestamp_iso"],
                    "model":      None,
                })
                # Gemini応答
                if t["gemini"]:
                    messages.append({
                        "id":         f"{conv_id}_a{i}",
                        "role":       "assistant",
                        "content":    t["gemini"],
                        "created_at": t["timestamp_iso"],
                        "model":      "gemini",
                    })

            updated = upsert_conversation(
                conn=conn,
                provider="gemini",
                conv_id=conv_id,
                title=title,
                created_at=created_at,
                updated_at=updated_at,
                messages=messages,
                raw_json={"turns": conv_turns},
            )
            if updated:
                stats["imported"] += 1
            else:
                stats["skipped"] += 1

        except Exception as e:
            stats["errors"] += 1
            print(f"[GeminiImport] error: {e}")

    conn.commit()
    return stats