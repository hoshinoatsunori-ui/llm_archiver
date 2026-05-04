# LLM Archive — ローカル会話アーカイバ

ChatGPT・Claude・Gemini の会話ログを SQLite に統合し、ブラウザ UI で全文検索・分析できるローカル Web アプリ。すべてのデータはローカルのみに保存されます。

![Python](https://img.shields.io/badge/Python-3.10%2B-blue)
![Flask](https://img.shields.io/badge/Flask-3.x-green)
![SQLite](https://img.shields.io/badge/SQLite-FTS5-orange)
![License](https://img.shields.io/badge/License-MIT-lightgrey)

## 主な機能

- **3サービス対応**: Claude / ChatGPT / Gemini の会話を一元管理
- **差分同期**: `updated_at` 比較で変更のある会話のみ取得（API 負荷最小化）
- **全文検索**: SQLite FTS5 による高速フレーズ検索
- **自動分類**: キーワードマッチングで会話を 8 カテゴリに自動タグ付け
- **分析ダッシュボード**: 週次トレンド・TF-IDF キーワード・プロバイダ別統計
- **原本保全**: gzip 圧縮 JSON blob で元レスポンスを保管
- **完全ローカル**: Cookie はローカル SQLite にのみ保存、外部送信なし

## アーキテクチャ

```
llm_archiver/
├── app.py                        # Flask 本体 + バックグラウンド同期スレッド
├── analytics.py                  # ML 不要の分析エンジン (TF-IDF, 自動分類)
├── db/
│   └── database.py               # SQLite + FTS5 + blob ストア
├── sync/
│   ├── claude_syncer.py          # claude.ai 内部 API 差分同期
│   ├── chatgpt_syncer.py         # chatgpt.com 内部 API 差分同期
│   ├── gemini_importer.py        # JSON フォルダ監視 (Level 1)
│   ├── claude_export_importer.py # Claude 公式エクスポート ZIP 取込
│   └── gemini_takeout_importer.py# Google Takeout HTML パーサ
├── templates/
│   ├── base.html                 # 共通レイアウト + サイドバー
│   ├── conversations.html        # 会話一覧 + 検索
│   ├── reader.html               # メッセージ閲覧
│   ├── settings.html             # 設定画面
│   └── analytics.html            # ダッシュボード
└── blobs/                        # gzip 圧縮の原本 JSON (gitignore 対象)
```

### データ二層構造

| 層 | 内容 | 役割 |
|----|------|------|
| SQLite テーブル | 正規化済みメタデータ + メッセージ | 検索・フィルタ・統計 |
| blob ファイル | SHA-256 named gzip JSON | 原本保全・スキーマ変更時の復元源 |

## セットアップ

```powershell
# 1. 依存パッケージのインストール
pip install flask httpx beautifulsoup4

# 2. 起動
python app.py

# 3. ブラウザでアクセス
start http://127.0.0.1:5000
```

## Cookie の取得方法

### Claude

1. Chrome で claude.ai にログイン
2. F12 → Network タブ → 任意のリクエスト → Request Headers の `Cookie` をコピー
3. 設定画面に貼り付け → 「接続確認」で `org_id` が自動取得される

### ChatGPT

1. chatgpt.com にログイン
2. F12 → Network → 任意のリクエスト → `Cookie` ヘッダをコピー
3. 設定画面に貼り付け

### Gemini

**方法 A (推奨): Chrome 拡張経由**
1. Chrome 拡張「AI Chat Exporter」をインストール
2. gemini.google.com で会話を開きエクスポート (JSON 形式)
3. エクスポート先フォルダを設定画面に登録

**方法 B: Google Takeout**
1. [Google Takeout](https://takeout.google.com) で Gemini のデータをエクスポート
2. 設定画面の「Takeout インポート」から ZIP ファイルを選択

## 自動分類カテゴリ

| カテゴリ | 対象キーワード例 |
|---------|---------------|
| `embedded` | RL78, UART, watchdog, マイコン |
| `python` | pandas, Flask, asyncio, pytest |
| `gas_gws` | Apps Script, Sheets, Calendar |
| `database` | SQLite, FTS5, クエリ |
| `ai_llm` | Claude, GPT, RAG, embedding |
| `web` | React, TypeScript, REST |
| `infra` | Docker, Kubernetes, GitHub, AWS |
| `data_anal` | BI, CSV, ダッシュボード |

## 注意事項

- Cookie は**ローカルの SQLite にのみ**保存。外部送信しません
- 非公式内部エンドポイントを使用するため、サービス側の変更で動作しなくなる場合があります
- Cookie は定期的に失効します（目安: 1〜4 週間）。失効後は設定から再入力してください
- 本ツールの使用はサービスの利用規約のグレーゾーンに該当します。**個人用途**でご利用ください

## 設計判断

| 判断 | 理由 |
|------|------|
| 原本 blob を gzip で別保管 | 正規化レイヤが壊れても原本から復元可能 |
| `updated_at` 差分チェック | 変化のない会話の詳細取得をスキップ（API 負荷軽減） |
| FTS5 virtual table + trigger | INSERT 時に自動インデックス更新 |
| Gemini はファイル監視優先 | 内部 API が不安定なため安全側に倒す |
| ML ライブラリなし | キーワードマッチングで十分な分類精度；依存関係を最小化 |

## ライセンス

MIT License
