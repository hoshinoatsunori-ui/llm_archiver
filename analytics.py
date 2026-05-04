"""
分析エンジン（LLM不使用・完全ローカル）
- キーワードベース自動分類
- 週次トレンド集計
- 頻出キーワード抽出（TF-IDF）
"""
import re
import math
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta

# ─── カテゴリ定義 ─────────────────────────────────────
CATEGORY_RULES: list[tuple[str, str, list[str]]] = [
    ("embedded",  "組込み開発",    [
        "rl78","hl78","hl79","lte-m","lpwa","uart","at+","atコマンド",
        "ファームウェア","fsm","wdt","watchdog","drx","edrx","fota",
        "gnss","evk","rpi","raspberry","組込み","embedded","mcu","マイコン",
        "シリアル","pcap","tcpdump","wireshark","cedrxs","kcnxcfg",
    ]),
    ("python",    "Python",        [
        "python","pandas","numpy","sklearn","flask","fastapi","django",
        "sqlalchemy","playwright","aiohttp","asyncio","pip","venv",
        "dataframe","groupby","matplotlib","plotly","zendesk",
    ]),
    ("gas_gws",   "GAS / GWS",     [
        "gas","google apps script","スプレッドシート","spreadsheet",
        "calendar","gmail","drive","notion","google workspace",
        "clasp","trigger","lockservice","日報","週報",
    ]),
    ("database",  "データベース",  [
        "sqlite","mysql","postgresql","fts5","sql","クエリ","index",
        "migration","schema","テーブル","join","トランザクション","tokenize",
    ]),
    ("ai_llm",    "AI / LLM",      [
        "llm","gpt","claude","gemini","rag","embedding","prompt",
        "langchain","ollama","fine-tune","推論","トークン","anthropic",
        "openai","生成ai","chatgpt",
    ]),
    ("web",       "Web開発",       [
        "html","css","javascript","typescript","react","vue",
        "rest","http","fetch","json","webpack","tailwind","frontend",
        "restful","blueprint","methodview",
    ]),
    ("infra",     "インフラ/DevOps",[
        "docker","kubernetes","github","git","ci","cd","linux","ubuntu",
        "nginx","aws","gcp","azure","ssh","powershell","bash","deploy",
    ]),
    ("data_anal", "データ分析",    [
        "分析","集計","グラフ","chart","可視化","dashboard","kpi",
        "csv","excel","tableau","bi","統計","回帰",
    ]),
]

CATEGORY_LABELS = {cid: label for cid, label, _ in CATEGORY_RULES}
CATEGORY_LABELS["other"] = "その他"

_STOP_JA = {"です","ます","する","ある","いる","ない","こと","もの","これ",
            "それ","ため","して","でき","おり","なり","れる","られ","ので"}


def _tokenize(text: str) -> list[str]:
    """英数字トークン + 日本語チャンクを抽出"""
    tokens: list[str] = []
    tl = text.lower()
    # 英数字（AT+コマンド等含む）
    tokens.extend(re.findall(r'[a-z][a-z0-9_\+\-\.]*[a-z0-9]|[a-z0-9]{2,}', tl))
    # 日本語: 助詞で分割 → 2文字以上
    ja = re.sub(r'[^\u3040-\u9fff\uff00-\uffef]', ' ', text)
    ja = re.sub(r'[のにはをがでともなやへかも](?=[\u3040-\u9fff])', ' ', ja)
    tokens.extend(c for c in re.findall(r'[\u3040-\u9fff\uff00-\uffef]{2,}', ja)
                  if c not in _STOP_JA)
    return tokens


def classify_conversation(title: str, content: str) -> str:
    combined = (title + " " + content).lower()
    scores: dict[str, int] = defaultdict(int)
    for cid, _, keywords in CATEGORY_RULES:
        for kw in keywords:
            if kw in combined:
                scores[cid] += 1
    return max(scores, key=lambda k: scores[k]) if scores else "other"


# ─── DB マイグレーション ──────────────────────────────
def migrate_add_category(conn: sqlite3.Connection):
    cols = [r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()]
    if "category" not in cols:
        conn.execute("ALTER TABLE conversations ADD COLUMN category TEXT DEFAULT 'other'")
        conn.commit()


def run_classification(conn: sqlite3.Connection) -> int:
    migrate_add_category(conn)
    rows = conn.execute(
        "SELECT c.id, c.title, GROUP_CONCAT(m.content,' ') as body "
        "FROM conversations c LEFT JOIN messages m ON m.conversation_id=c.id "
        "GROUP BY c.id"
    ).fetchall()
    for row in rows:
        cat = classify_conversation(row["title"] or "", row["body"] or "")
        conn.execute("UPDATE conversations SET category=? WHERE id=?", (cat, row["id"]))
    conn.commit()
    return len(rows)


# ─── 週次トレンド ─────────────────────────────────────
def get_weekly_trend(conn: sqlite3.Connection, weeks: int = 8) -> dict:
    now    = datetime.now(timezone.utc)
    monday = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)

    labels, week_ranges = [], []
    for i in range(weeks - 1, -1, -1):
        start = monday - timedelta(weeks=i)
        labels.append("今週" if i == 0 else f"-{i}W")
        week_ranges.append((start.isoformat(), (start + timedelta(weeks=1)).isoformat()))

    providers = ["claude", "chatgpt", "gemini"]
    datasets  = {p: [] for p in providers}
    for start, end in week_ranges:
        for p in providers:
            n = conn.execute(
                "SELECT COUNT(*) FROM conversations "
                "WHERE provider=? AND updated_at>=? AND updated_at<?",
                (p, start, end)
            ).fetchone()[0]
            datasets[p].append(n)

    return {"labels": labels, "datasets": datasets}


# ─── カテゴリ分布 ─────────────────────────────────────
def get_category_distribution(conn: sqlite3.Connection) -> list[dict]:
    migrate_add_category(conn)
    rows = conn.execute(
        "SELECT category, COUNT(*) as n FROM conversations GROUP BY category ORDER BY n DESC"
    ).fetchall()
    return [{"id": r["category"],
             "label": CATEGORY_LABELS.get(r["category"], r["category"]),
             "count": r["n"]} for r in rows]


# ─── 頻出キーワード（TF-IDF） ────────────────────────
def get_trending_keywords(conn: sqlite3.Connection,
                          days: int = 14, top_n: int = 24) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    recent = conn.execute(
        "SELECT m.content FROM messages m "
        "JOIN conversations c ON c.id=m.conversation_id "
        "WHERE m.created_at>=? AND m.role='user'", (cutoff,)
    ).fetchall()
    all_msgs = conn.execute("SELECT content FROM messages WHERE role='user'").fetchall()

    if not recent:
        # fallback: 全期間
        recent = all_msgs

    all_docs = [_tokenize(r["content"]) for r in all_msgs]
    df: Counter = Counter()
    for doc in all_docs:
        df.update(set(doc))
    N = max(len(all_docs), 1)

    recent_tf: Counter = Counter()
    for row in recent:
        recent_tf.update(_tokenize(row["content"]))

    scores: dict[str, float] = {}
    for term, tf in recent_tf.items():
        if len(term) < 2:
            continue
        idf = math.log(N / (df.get(term, 1)) + 1)
        scores[term] = tf * idf

    top = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:top_n]
    max_sc = top[0][1] if top else 1
    return [{"keyword": kw, "score": round(sc / max_sc * 100), "count": recent_tf[kw]}
            for kw, sc in top]


# ─── 最新アクティビティ ───────────────────────────────
def get_recent_activity(conn: sqlite3.Connection, limit: int = 5) -> list[dict]:
    migrate_add_category(conn)
    rows = conn.execute("""
        SELECT c.id, c.provider, c.title, c.updated_at, c.category,
               COUNT(m.id) as msg_count
        FROM conversations c
        LEFT JOIN messages m ON m.conversation_id=c.id
        GROUP BY c.id ORDER BY c.updated_at DESC LIMIT ?
    """, (limit,)).fetchall()
    return [{"id": r["id"], "provider": r["provider"],
             "title": r["title"] or "(無題)",
             "updated_at": (r["updated_at"] or "")[:16].replace("T", " "),
             "category": CATEGORY_LABELS.get(r["category"], "その他"),
             "msg_count": r["msg_count"]} for r in rows]


# ─── 全統計まとめ ─────────────────────────────────────
def get_full_stats(conn: sqlite3.Connection) -> dict:
    migrate_add_category(conn)
    run_classification(conn)
    total_conv = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
    total_msg  = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    by_provider = {r["provider"]: r["n"] for r in conn.execute(
        "SELECT provider, COUNT(*) as n FROM conversations GROUP BY provider"
    ).fetchall()}
    return {
        "total_conversations": total_conv,
        "total_messages":      total_msg,
        "by_provider":         by_provider,
        "category_dist":       get_category_distribution(conn),
        "weekly_trend":        get_weekly_trend(conn),
        "trending_keywords":   get_trending_keywords(conn),
        "recent_activity":     get_recent_activity(conn),
    }
