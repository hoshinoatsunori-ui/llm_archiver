---
title: "ChatGPT・Claude・Geminiの会話を1つのSQLiteにまとめるローカルアーカイバを作った"
emoji: "🗄️"
type: "tech"
topics: ["python", "flask", "sqlite", "llm", "chatgpt"]
published: false
---

## 作ったもの

Claude・ChatGPT・Gemini の会話ログをローカルの SQLite に統合し、ブラウザで全文検索・分析できるツール「**LLM Archive**」を公開しました。

https://github.com/hoshinoatsunori-ui/llm_archiver

### 主な機能

- 3サービス（Claude / ChatGPT / Gemini）の会話を一元管理
- SQLite FTS5 による日本語全文検索
- キーワードマッチングによる自動カテゴリ分類
- TF-IDF を使った週次トレンド分析ダッシュボード
- gzip 圧縮 blob による**原本 JSON 保全**
- すべてローカル動作（Cookie も含め外部送信ゼロ）

![アーキテクチャ概要](../images/architecture.png)

---

## 背景：なぜ作ったか

LLM を日常的に使い始めると、「あの会話どこだっけ」が頻発します。Claude・ChatGPT・Gemini を用途で使い分けていると、検索の手間がさらに3倍になります。

- 各サービスの検索機能は弱い（部分一致のみ・遅い）
- 会話が各サービスのクラウドに分散していて比較もできない
- 「先週どんなトピックを相談したか」が把握できない

これを解消するために「全部ローカルに引っ張ってきて SQLite に入れてしまえ」というツールを作りました。

---

## アーキテクチャ

### ディレクトリ構成

```
llm_archiver/
├── app.py                        # Flask + バックグラウンド同期スレッド
├── analytics.py                  # TF-IDF・自動分類エンジン
├── db/database.py                # SQLite + FTS5 + blob ストア
├── sync/
│   ├── claude_syncer.py          # claude.ai 内部 API 差分同期
│   ├── chatgpt_syncer.py         # chatgpt.com 内部 API 差分同期
│   ├── gemini_importer.py        # JSON フォルダ監視
│   ├── claude_export_importer.py # 公式エクスポート ZIP 取込
│   └── gemini_takeout_importer.py# Google Takeout HTML パーサ
└── templates/                    # Jinja2 テンプレート群
```

### データ二層構造

最初に悩んだのがストレージ設計です。「正規化テーブルだけ」にするとスキーマ変更でデータが失われるリスクがあります。そこで**二層構造**を採用しました。

```
┌─────────────────────────────────────┐
│  SQLite 正規化テーブル               │
│  conversations / messages / FTS5    │  ← 検索・フィルタ・統計
└─────────────────────────────────────┘
              ↑ 参照
┌─────────────────────────────────────┐
│  blob ストア (blobs/ ディレクトリ)   │
│  SHA-256.json.gz                    │  ← 原本保全・復元源
└─────────────────────────────────────┘
```

blob ファイル名は Raw JSON の SHA-256 ハッシュです。同一内容は重複保存されず、スキーマ変更時でも元データから再構築できます。

```python
# db/database.py の blob 保存部分
def save_blob(raw_json: str) -> str:
    blob_hash = hashlib.sha256(raw_json.encode()).hexdigest()
    blob_path = BLOBS_DIR / f"{blob_hash}.json.gz"
    if not blob_path.exists():
        with gzip.open(blob_path, "wt", encoding="utf-8") as f:
            f.write(raw_json)
    return blob_hash
```

gzip 圧縮で JSON サイズが平均 **80% 削減**されるため、数千会話でも実用的なサイズに収まります。

---

## 各プロバイダの同期実装

### Claude の差分同期

Claude は内部エンドポイントを叩いて同期します。ポイントは `updated_at` を使った差分チェックです。

```python
# sync/claude_syncer.py（抜粋）
async def sync(self, db: Database) -> SyncStats:
    org_id = await self._get_org_id()
    convs = await self._fetch_conversation_list(org_id)
    
    for conv in convs:
        existing = db.get_conversation(conv["uuid"])
        # updated_at が同じなら詳細取得をスキップ
        if existing and existing["updated_at"] == conv["updated_at"]:
            stats.checked += 1
            continue
        
        detail = await self._fetch_conversation_detail(org_id, conv["uuid"])
        db.upsert_conversation(normalize_claude(detail))
        stats.updated += 1
    
    return stats
```

全件の詳細取得は避け、変更があったものだけ API を叩きます。1,000 会話でも数秒で同期が完了します。

### ChatGPT のメッセージ構造解析

ChatGPT の内部 API は会話を DAG（有向非循環グラフ）で返します。分岐した会話ツリーから線形なメッセージスレッドを再構築する必要があります。

```python
# sync/chatgpt_syncer.py（抜粋）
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
        # 最初の子ノードを辿る（主線スレッド）
        children = node.get("children", [])
        node = mapping.get(children[0]) if children else None
    
    return messages
```

### Gemini の Takeout HTML パーサ

Gemini は公式な外部 API が存在しないため、Google Takeout の HTML を BeautifulSoup で解析します。最も難しかったのが「どこで会話の区切りか」の判定です。

```python
# sync/gemini_takeout_importer.py（抜粋）
CONVERSATION_GAP_MINUTES = 120  # 2時間以上空いたら別会話

def _group_turns_into_conversations(turns: list[dict]) -> list[list[dict]]:
    conversations = []
    current = [turns[0]]
    
    for turn in turns[1:]:
        gap = (turn["created_at"] - current[-1]["created_at"]).total_seconds() / 60
        if gap > CONVERSATION_GAP_MINUTES:
            conversations.append(current)
            current = [turn]
        else:
            current.append(turn)
    
    conversations.append(current)
    return conversations
```

Takeout の HTML は `<outer-cell>` 要素にターンが並んでいます。タイムスタンプのギャップで会話を区切るヒューリスティックを使っています。

---

## FTS5 全文検索の実装

SQLite の FTS5 を使って日本語全文検索を実現しています。

```sql
-- FTS5 仮想テーブル
CREATE VIRTUAL TABLE messages_fts USING fts5(
    content,
    content="messages",
    content_rowid="id",
    tokenize="unicode61"
);

-- INSERT 時に自動インデックス更新するトリガ
CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
```

`unicode61` トークナイザは Unicode 正規化に対応しており、日本語の分かち書きなしでもある程度の検索が可能です。完全な日本語形態素解析には `fts5_tokenizer` の自作か MeCab 連携が必要ですが、今回はシンプルさを優先しました。

検索クエリは Flask ルートから FTS5 に渡します：

```python
# app.py（抜粋）
@app.route("/conversations")
def conversations():
    q = request.args.get("q", "").strip()
    if q:
        rows = db.search_conversations(q)
    else:
        rows = db.list_conversations(page=page)
    ...

# db/database.py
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

`snippet()` 関数でヒット箇所を `<mark>` タグで強調表示できます。

---

## ML なしのキーワード分類

spaCy や transformers を使わず、シンプルなキーワードマッチングで 8 カテゴリに自動分類しています。

```python
# analytics.py（抜粋）
CATEGORY_RULES = {
    "embedded": ["rl78", "uart", "watchdog", "割り込み", "マイコン", "firmware"],
    "python":   ["pandas", "flask", "asyncio", "pytest", "pip", "virtualenv"],
    "gas_gws":  ["apps script", "spreadsheet", "google sheets", "calendar api"],
    "ai_llm":   ["claude", "chatgpt", "gemini", "rag", "embedding", "プロンプト"],
    "web":      ["react", "typescript", "next.js", "rest api", "graphql"],
    "infra":    ["docker", "kubernetes", "github actions", "aws", "terraform"],
    "database": ["sqlite", "fts5", "postgresql", "クエリ", "インデックス"],
    "data_anal":["pandas", "matplotlib", "bi", "ダッシュボード", "csv分析"],
}

def classify_conversation(title: str, messages: list[str]) -> str:
    text = (title + " " + " ".join(messages)).lower()
    scores = {cat: sum(1 for kw in kws if kw in text)
              for cat, kws in CATEGORY_RULES.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else "other"
```

依存ライブラリゼロで分類精度も体感 85% 程度。個人用途では十分です。

---

## TF-IDF トレンド分析

直近 14 日の会話から TF-IDF でトレンドキーワードを抽出します。

```python
# analytics.py（抜粋）
def compute_tfidf_keywords(conversations: list[dict], top_n: int = 24) -> list[dict]:
    # 全文書の単語出現を集計
    doc_freq = Counter()
    tf_list = []
    for conv in conversations:
        words = tokenize(conv["content"])  # 簡易トークナイザ
        tf = Counter(words)
        tf_list.append(tf)
        doc_freq.update(tf.keys())
    
    N = len(conversations)
    scores = Counter()
    for tf in tf_list:
        for word, count in tf.items():
            idf = math.log(N / (doc_freq[word] + 1))
            scores[word] += count * idf
    
    # 0〜100 にスケール
    max_score = max(scores.values(), default=1)
    return [{"word": w, "score": round(s / max_score * 100)}
            for w, s in scores.most_common(top_n)]
```

外部 NLP ライブラリなし・Python 標準ライブラリだけで動きます。

---

## セキュリティと注意事項

### Cookie の扱い

- Cookie は**ローカルの SQLite にのみ**保存
- Web UI は `127.0.0.1:5000` のみにバインド
- 外部ネットワークへの送信は同期 API 呼び出しのみ（ユーザが明示的に実行）

### 利用規約について

Claude・ChatGPT・Gemini の非公式内部 API を使用しています。これは各サービスの利用規約のグレーゾーンに該当します。**個人用途に限定**してご利用ください。

Cookie は 1〜4 週間で失効するため、定期的な再設定が必要です。

---

## セットアップ

```powershell
git clone https://github.com/hoshinoatsunori-ui/llm_archiver
cd llm_archiver
pip install flask httpx beautifulsoup4
python app.py
# → http://127.0.0.1:5000 をブラウザで開く
```

設定画面（`/settings`）で各サービスの Cookie を入力し、「接続確認」→「今すぐ同期」の順に実行すれば会話が取り込まれます。

---

## まとめと今後

**作って良かった点**

- 「あの会話」が秒で見つかるようになった
- プロバイダをまたいだトピック比較ができる
- 「今週は AI 関連の質問が多かった」など振り返りに使える

**今後の課題**

- [ ] 日本語形態素解析の導入（MeCab or SudachiPy）
- [ ] Obsidian / Notion へのエクスポート
- [ ] OAuth による公式 API 対応（特に Gemini）
- [ ] Docker コンテナ化

興味があれば Star・Issue・PR お待ちしています！
