---
title: ChatGPT・Claude・GeminiをSQLiteに統合するローカルアーカイバをPythonで作った
tags:
  - Python
  - Flask
  - SQLite
  - LLM
  - ChatGPT
private: false
updated_at: ''
id: null
organization_url_name: null
slide: false
ignorePublish: false
---

## はじめに

複数の LLM サービスを使い分けていると「あの会話どこだっけ」が頻発します。
Claude で相談した設計、ChatGPT で書いたコード、Gemini で調べた情報…それぞれのサービスを開いて検索するのが面倒すぎるので、**全部ローカルの SQLite に集めて一括検索できるツール**を作りました。

**LLM Archive** — https://github.com/hoshinoatsunori-ui/llm_archiver

### 解決したい課題

| 課題 | 状況 |
|------|------|
| 検索が弱い | 各サービスの検索は部分一致のみ・遅い |
| 分散している | Claude/ChatGPT/Gemini を横断検索できない |
| 振り返りができない | 「今週どんな話題を相談したか」が把握できない |
| プライバシー | 会話データをサードパーティに渡したくない |

---

## 技術スタック

- **バックエンド**: Python 3.10+ / Flask 3.x
- **データベース**: SQLite（FTS5 全文検索）
- **HTTP クライアント**: httpx
- **HTML パーサ**: BeautifulSoup4（Gemini Takeout 解析用）
- **フロントエンド**: Vanilla JS + Chart.js（フレームワークなし）

依存ライブラリが最小限なので `pip install flask httpx beautifulsoup4` だけで動きます。

---

## アーキテクチャ

### ディレクトリ構成

```
llm_archiver/
├── app.py                        # Flask + バックグラウンド同期スレッド
├── analytics.py                  # ML 不要の分析エンジン
├── db/database.py                # SQLite + FTS5 + blob ストア
├── sync/
│   ├── claude_syncer.py          # claude.ai 内部 API 差分同期
│   ├── chatgpt_syncer.py         # chatgpt.com 内部 API 差分同期
│   ├── gemini_importer.py        # JSON フォルダ監視
│   ├── claude_export_importer.py # 公式エクスポート ZIP 取込
│   └── gemini_takeout_importer.py# Google Takeout HTML パーサ
└── templates/                    # Jinja2 テンプレート
```

### データ二層構造（設計のポイント）

「正規化テーブルだけ」ではスキーマ変更でデータが失われるリスクがあります。そのため**二層構造**を採用しました。

```
[ SQLite 正規化テーブル ]  ← 検索・フィルタ・統計
  conversations / messages / FTS5

[ blob ストア (blobs/) ]   ← 原本保全・復元源
  {SHA-256}.json.gz
```

blob ファイル名は Raw JSON の SHA-256 ハッシュです。同一内容は重複保存されず、gzip 圧縮でサイズが約 80% 削減されます。

```python
def save_blob(raw_json: str) -> str:
    blob_hash = hashlib.sha256(raw_json.encode()).hexdigest()
    blob_path = BLOBS_DIR / f"{blob_hash}.json.gz"
    if not blob_path.exists():
        with gzip.open(blob_path, "wt", encoding="utf-8") as f:
            f.write(raw_json)
    return blob_hash
```

---

## 各プロバイダの同期実装

### Claude：`updated_at` を使った差分同期

全件の詳細取得はせず、`updated_at` が変わったものだけ API を叩く差分同期です。

```python
# sync/claude_syncer.py
async def sync(self, db: Database) -> SyncStats:
    org_id = await self._get_org_id()
    convs = await self._fetch_conversation_list(org_id)
    
    for conv in convs:
        existing = db.get_conversation(conv["uuid"])
        # タイムスタンプが同じならスキップ
        if existing and existing["updated_at"] == conv["updated_at"]:
            stats.checked += 1
            continue
        
        detail = await self._fetch_conversation_detail(org_id, conv["uuid"])
        db.upsert_conversation(normalize_claude(detail))
        stats.updated += 1
    
    return stats
```

1,000 会話でも数秒で同期が完了します。

### ChatGPT：DAG メッセージツリーの線形化

ChatGPT の内部 API は会話を DAG（有向非循環グラフ）で返します。分岐した会話ツリーから主線を抽出する必要があります。

```python
# sync/chatgpt_syncer.py
def _extract_linear_thread(mapping: dict, current_node_id: str) -> list[dict]:
    """DAG から線形スレッドを再帰的に抽出"""
    messages = []
    node = mapping.get(current_node_id)
    
    while node:
        msg = node.get("message")
        if msg and msg.get("content"):
            content = msg["content"]
            if content.get("content_type") == "text":
                messages.append({
                    "role": msg["author"]["role"],
                    "content": "\n".join(content.get("parts", [])),
                    "created_at": datetime.fromtimestamp(
                        msg["create_time"], tz=timezone.utc
                    ).isoformat(),
                })
        children = node.get("children", [])
        node = mapping.get(children[0]) if children else None
    
    return messages
```

### Gemini：Takeout HTML からの会話復元

Gemini は公式外部 API がないため Google Takeout の HTML を解析します。最も難しかったのが**どこで会話を区切るか**の判定です。

```python
# sync/gemini_takeout_importer.py
CONVERSATION_GAP_MINUTES = 120  # 2時間以上のギャップで別会話と判定

def _group_turns_into_conversations(turns: list[dict]) -> list[list[dict]]:
    conversations = []
    current = [turns[0]]
    
    for turn in turns[1:]:
        gap_min = (turn["created_at"] - current[-1]["created_at"]).total_seconds() / 60
        if gap_min > CONVERSATION_GAP_MINUTES:
            conversations.append(current)
            current = [turn]
        else:
            current.append(turn)
    
    conversations.append(current)
    return conversations
```

Takeout HTML の `<outer-cell>` 要素にターンが並んでおり、タイムスタンプのギャップをヒューリスティックとして会話を区切っています。

---

## SQLite FTS5 全文検索

```sql
-- FTS5 仮想テーブル（unicode61 トークナイザで日本語も対応）
CREATE VIRTUAL TABLE messages_fts USING fts5(
    content,
    content="messages",
    content_rowid="id",
    tokenize="unicode61"
);

-- INSERT 時に自動でインデックスを更新するトリガ
CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
```

検索クエリ側：

```python
def search_conversations(self, query: str) -> list[dict]:
    sql = """
        SELECT c.*, snippet(messages_fts, 0, '<mark>', '</mark>', '...', 32) AS snippet
        FROM conversations c
        JOIN messages m ON m.conversation_id = c.id
        JOIN messages_fts ON messages_fts.rowid = m.id
        WHERE messages_fts MATCH ?
        GROUP BY c.id
        ORDER BY rank
        LIMIT 200
    """
    return self._fetchall(sql, [query])
```

`snippet()` 関数でヒット箇所をハイライトできます。`unicode61` トークナイザは形態素解析なしでもある程度の日本語検索が可能です（分かち書き不要のフレーズは検索できます）。

---

## ML なしのキーワード分類

外部ライブラリ不要のシンプルなキーワードマッチングで自動分類します。

```python
# analytics.py
CATEGORY_RULES = {
    "embedded": ["rl78", "uart", "watchdog", "割り込み", "マイコン", "crc"],
    "python":   ["pandas", "flask", "asyncio", "pytest", "poetry"],
    "gas_gws":  ["apps script", "google sheets", "calendar api"],
    "ai_llm":   ["claude", "chatgpt", "gemini", "rag", "embedding"],
    "web":      ["react", "typescript", "next.js", "rest api"],
    "infra":    ["docker", "kubernetes", "github actions", "aws"],
    "database": ["sqlite", "fts5", "postgresql", "redis"],
    "data_anal":["pandas", "matplotlib", "bi", "ダッシュボード"],
}

def classify_conversation(title: str, messages: list[str]) -> str:
    text = (title + " " + " ".join(messages)).lower()
    scores = {cat: sum(1 for kw in kws if kw in text)
              for cat, kws in CATEGORY_RULES.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else "other"
```

体感精度は 85% 程度で個人用途では十分です。

---

## TF-IDF によるトレンドキーワード抽出

直近 14 日の会話から TF-IDF でトレンドキーワードを抽出し、ダッシュボードに表示します。

```python
# analytics.py
def compute_tfidf_keywords(conversations: list[dict], top_n: int = 24) -> list[dict]:
    doc_freq = Counter()
    tf_list = []
    for conv in conversations:
        words = _simple_tokenize(conv["content"])
        tf = Counter(words)
        tf_list.append(tf)
        doc_freq.update(tf.keys())
    
    N = len(conversations)
    scores = Counter()
    for tf in tf_list:
        for word, count in tf.items():
            idf = math.log(N / (doc_freq[word] + 1))
            scores[word] += count * idf
    
    max_score = max(scores.values(), default=1)
    return [{"word": w, "score": round(s / max_score * 100)}
            for w, s in scores.most_common(top_n)]
```

Python 標準ライブラリのみで実装しています。

---

## バックグラウンド同期スレッド

Flask アプリとは別スレッドで同期を実行し、UI をブロックしないようにしています。

```python
# app.py
_sync_lock = threading.Lock()
_sync_status = {"running": False, "log": []}

def _run_sync():
    if not _sync_lock.acquire(blocking=False):
        return  # 二重起動を防ぐ
    try:
        _sync_status["running"] = True
        for syncer in [claude_syncer, chatgpt_syncer, gemini_importer]:
            result = asyncio.run(syncer.sync(db))
            _sync_status["log"].append(format_result(result))
    finally:
        _sync_status["running"] = False
        _sync_lock.release()

@app.post("/api/sync/start")
def api_sync_start():
    threading.Thread(target=_run_sync, daemon=True).start()
    return jsonify({"status": "started"})

@app.get("/api/sync/status")
def api_sync_status():
    return jsonify(_sync_status)
```

フロントエンドは `setInterval` で `/api/sync/status` をポーリングし、進捗をトースト通知で表示します。

---

## セキュリティと注意事項

### Cookie の安全な取り扱い

- Cookie は `127.0.0.1:5000` のローカル Web UI からのみ入力
- SQLite にローカル保存のみ、外部送信なし
- `blobs/` と `archive.db` は `.gitignore` で Git 管理外

### 利用規約について

Claude・ChatGPT・Gemini の**非公式内部 API** を使用しています。これは各サービスの利用規約のグレーゾーンに該当するため、**個人用途限定**でご利用ください。

Cookie は 1〜4 週間で失効します。失効後は設定画面から再入力が必要です。

---

## セットアップ手順

```powershell
# 1. リポジトリのクローン
git clone https://github.com/hoshinoatsunori-ui/llm_archiver
cd llm_archiver

# 2. 依存パッケージのインストール
pip install flask httpx beautifulsoup4

# 3. 起動
python app.py

# 4. ブラウザでアクセス
start http://127.0.0.1:5000
```

設定画面（`/settings`）で各サービスの Cookie を入力し、「接続確認」→「今すぐ同期」の順に実行するだけです。

### Cookie の取得方法

**Claude / ChatGPT 共通**:
1. 各サービスにログインした状態で F12 → Network タブを開く
2. 任意のリクエストを選択 → Request Headers の `Cookie` をコピー
3. 設定画面に貼り付け

**Gemini**:
- Chrome 拡張「AI Chat Exporter」でエクスポートした JSON フォルダを監視
- または Google Takeout の ZIP を直接インポート

---

## まとめ

LLM を日常的に使い込んでいる方には「全部ローカルに集めて検索する」というアプローチが地味に効きます。

作って特に良かった点：

- **横断検索**：「あれ、どのサービスで聞いたっけ」がなくなる
- **振り返り**：週次トレンドで「今週は組み込み系の相談が多かった」などが見える
- **完全ローカル**：会話データが外部サービスに渡らない安心感

リポジトリはこちらです。Issue・PR お待ちしています！

https://github.com/hoshinoatsunori-ui/llm_archiver
