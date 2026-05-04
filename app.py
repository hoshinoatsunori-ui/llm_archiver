"""
Flask Webアプリ本体
- 会話一覧・検索・リーダー
- 設定（Cookie入力・接続確認）
- 手動同期 / 起動時自動同期
"""
import sys, os
sys.path.insert(0, os.path.dirname(__file__))

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from flask import Flask, render_template, request, jsonify, redirect, url_for

from db.database import init_db, get_conn, get_setting, set_setting
from sync.claude_syncer import ClaudeSyncer
from sync.chatgpt_syncer import ChatGPTSyncer
from sync.gemini_importer import import_directory
from analytics import get_full_stats, CATEGORY_LABELS
from sync.claude_export_importer import import_zip as claude_import_zip
from sync.gemini_takeout_importer import import_zip as gemini_import_zip
from analytics import get_full_stats, CATEGORY_LABELS
from sync.claude_export_importer import import_zip as claude_import_zip
from sync.gemini_takeout_importer import import_zip as gemini_import_zip

app = Flask(__name__)
_sync_lock = threading.Lock()
_sync_status = {"running": False, "last": None, "log": []}


# ── ヘルパー ──────────────────────────────────────────
def _run_sync():
    """バックグラウンド同期スレッド"""
    if _sync_lock.locked():
        return
    with _sync_lock:
        _sync_status["running"] = True
        _sync_status["log"] = []
        conn = get_conn()

        # Claude
        claude_cookie = get_setting("claude_cookie", "")
        claude_org    = get_setting("claude_org_id", "")
        if claude_cookie and claude_org:
            try:
                s = ClaudeSyncer(claude_cookie, claude_org)
                st = s.sync(conn)
                _sync_status["log"].append(
                    f"Claude: {st['checked']}件確認, {st['updated']}件更新, {st['errors']}件エラー"
                )
            except Exception as e:
                _sync_status["log"].append(f"Claude: エラー - {e}")

        # ChatGPT
        chatgpt_cookie = get_setting("chatgpt_cookie", "")
        if chatgpt_cookie:
            try:
                s = ChatGPTSyncer(chatgpt_cookie)
                st = s.sync(conn)
                _sync_status["log"].append(
                    f"ChatGPT: {st['checked']}件確認, {st['updated']}件更新, {st['errors']}件エラー"
                )
            except Exception as e:
                _sync_status["log"].append(f"ChatGPT: エラー - {e}")

        # Gemini (フォルダ監視)
        gemini_dir = get_setting("gemini_import_dir", "")
        if gemini_dir and Path(gemini_dir).is_dir():
            try:
                st = import_directory(conn, Path(gemini_dir))
                _sync_status["log"].append(
                    f"Gemini: {st['total']}件スキャン, {st['imported']}件取込"
                )
            except Exception as e:
                _sync_status["log"].append(f"Gemini: エラー - {e}")

        conn.close()
        _sync_status["running"] = False
        _sync_status["last"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


# ── ルート ────────────────────────────────────────────
@app.route("/")
def index():
    return redirect(url_for("conversations"))


@app.route("/conversations")
def conversations():
    from analytics import get_category_distribution, migrate_add_category, CATEGORY_LABELS
    provider = request.args.get("provider", "all")
    q        = request.args.get("q", "").strip()
    category = request.args.get("category", "")
    page     = int(request.args.get("page", 1))
    per_page = 40
    offset   = (page - 1) * per_page

    conn = get_conn()
    migrate_add_category(conn)
    params = []
    where_clauses = []

    if provider != "all":
        where_clauses.append("c.provider = ?")
        params.append(provider)

    if category:
        where_clauses.append("c.category = ?")
        params.append(category)

    if q:
        fts_rows = conn.execute(
            "SELECT DISTINCT conversation_id FROM messages "
            "WHERE rowid IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)",
            (q,)
        ).fetchall()
        ids = [r["conversation_id"] for r in fts_rows]
        if not ids:
            cat_list = get_category_distribution(conn)
            conn.close()
            return render_template("conversations.html",
                                   convs=[], total=0, page=page,
                                   per_page=per_page, q=q, provider=provider,
                                   category=category, category_list=cat_list,
                                   sync_status=_sync_status)
        placeholders = ",".join("?" * len(ids))
        where_clauses.append(f"c.id IN ({placeholders})")
        params.extend(ids)

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    total = conn.execute(
        f"SELECT COUNT(*) FROM conversations c {where_sql}", params
    ).fetchone()[0]

    rows = conn.execute(f"""
        SELECT c.id, c.provider, c.title, c.updated_at, c.category,
               COUNT(m.id) AS msg_count
        FROM conversations c
        LEFT JOIN messages m ON m.conversation_id = c.id
        {where_sql}
        GROUP BY c.id
        ORDER BY c.updated_at DESC
        LIMIT ? OFFSET ?
    """, params + [per_page, offset]).fetchall()

    # cat_label を付与
    convs = []
    for r in rows:
        d = dict(r)
        d["cat_label"] = CATEGORY_LABELS.get(d.get("category", "other"), "その他")
        convs.append(d)

    cat_list = get_category_distribution(conn)
    conn.close()
    return render_template("conversations.html",
                           convs=convs, total=total, page=page,
                           per_page=per_page, q=q, provider=provider,
                           category=category, category_list=cat_list,
                           sync_status=_sync_status)


@app.route("/conversation/<conv_id>")
def conversation_detail(conv_id):
    conn = get_conn()
    conv = conn.execute(
        "SELECT * FROM conversations WHERE id=?", (conv_id,)
    ).fetchone()
    if not conv:
        conn.close()
        return "Not found", 404

    msgs = conn.execute("""
        SELECT role, content, created_at, model
        FROM messages WHERE conversation_id=?
        ORDER BY created_at ASC, rowid ASC
    """, (conv_id,)).fetchall()
    conn.close()
    return render_template("reader.html", conv=conv, msgs=msgs,
                           sync_status=_sync_status, provider="")


# ── API ───────────────────────────────────────────────
@app.route("/api/sync", methods=["POST"])
def api_sync():
    if _sync_status["running"]:
        return jsonify({"ok": False, "msg": "同期中です"})
    t = threading.Thread(target=_run_sync, daemon=True)
    t.start()
    return jsonify({"ok": True, "msg": "同期開始"})


@app.route("/api/sync/status")
def api_sync_status():
    return jsonify(_sync_status)


@app.route("/api/verify/<provider>", methods=["POST"])
def api_verify(provider):
    data = request.json or {}
    try:
        if provider == "claude":
            s = ClaudeSyncer(data.get("cookie",""), data.get("org_id","") or "__auto__")
            ok, msg = s.verify()
            if ok and not data.get("org_id"):
                # org_idを自動検出して返す
                return jsonify({"ok": ok, "org_id": msg})
            return jsonify({"ok": ok, "msg": msg})
        elif provider == "chatgpt":
            s = ChatGPTSyncer(data.get("cookie",""))
            ok, msg = s.verify()
            return jsonify({"ok": ok, "msg": msg})
        else:
            return jsonify({"ok": False, "msg": "不明なプロバイダ"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        keys = [
            "claude_cookie", "claude_org_id",
            "chatgpt_cookie",
            "gemini_import_dir",
            "sync_on_startup",
        ]
        for k in keys:
            v = request.form.get(k, "")
            set_setting(k, v)
        return redirect(url_for("settings"))

    cfg = {
        "claude_cookie":   get_setting("claude_cookie", ""),
        "claude_org_id":   get_setting("claude_org_id", ""),
        "chatgpt_cookie":  get_setting("chatgpt_cookie", ""),
        "gemini_import_dir": get_setting("gemini_import_dir", ""),
        "sync_on_startup": get_setting("sync_on_startup", "0"),
    }
    return render_template("settings.html", cfg=cfg, sync_status=_sync_status)


@app.route("/api/stats")
def api_stats():
    conn = get_conn()
    total_conv = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
    total_msg  = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    by_provider = conn.execute(
        "SELECT provider, COUNT(*) as n FROM conversations GROUP BY provider"
    ).fetchall()
    conn.close()
    return jsonify({
        "total_conversations": total_conv,
        "total_messages": total_msg,
        "by_provider": {r["provider"]: r["n"] for r in by_provider},
    })




@app.route("/api/analytics")
def api_analytics():
    conn = get_conn()
    stats = get_full_stats(conn)
    conn.close()
    return jsonify(stats)


@app.route("/analytics")
def analytics_page():
    conn = get_conn()
    stats = get_full_stats(conn)
    conn.close()
    return render_template("analytics.html", stats=stats,
                           sync_status=_sync_status, provider="")


@app.route("/api/import/claude-zip", methods=["POST"])
def api_import_claude_zip():
    """Claude公式エクスポートZIPのアップロードインポート"""
    import tempfile, os
    f = request.files.get("file")
    if not f or not f.filename.endswith(".zip"):
        return jsonify({"ok": False, "msg": "ZIPファイルを選択してください"})
    try:
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            f.save(tmp.name)
            tmp_path = tmp.name
        conn = get_conn()
        from pathlib import Path
        stats = claude_import_zip(conn, Path(tmp_path))
        conn.close()
        os.unlink(tmp_path)
        return jsonify({"ok": True, "stats": stats,
                        "msg": f"{stats['imported']}件インポート完了（スキップ{stats['skipped']}件）"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/api/import/gemini-zip", methods=["POST"])
def api_import_gemini_zip():
    """Gemini TakeoutマイアクティビティZIPのアップロードインポート"""
    import tempfile, os
    f = request.files.get("file")
    if not f or not f.filename.endswith(".zip"):
        return jsonify({"ok": False, "msg": "ZIPファイルを選択してください"})
    try:
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            f.save(tmp.name)
            tmp_path = tmp.name
        conn = get_conn()
        from pathlib import Path
        stats = gemini_import_zip(conn, Path(tmp_path))
        conn.close()
        os.unlink(tmp_path)
        return jsonify({"ok": True, "stats": stats,
                        "msg": f"{stats['imported']}件インポート完了（スキップ{stats['skipped']}件）"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


if __name__ == "__main__":
    init_db()
    # 起動時自動同期
    if get_setting("sync_on_startup", "0") == "1":
        t = threading.Thread(target=_run_sync, daemon=True)
        t.start()
    app.run(host="127.0.0.1", port=5000, debug=False)