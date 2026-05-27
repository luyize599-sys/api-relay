import sys
import io
import os
import uuid
import secrets
import sqlite3
import time
import json
import argparse
from datetime import datetime, timezone

import requests
from flask import Flask, request, jsonify, g

# ---- encoding for Windows GBK terminal ----
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

app = Flask(__name__)

# ---- config ----
UPSTREAM_URL = os.getenv(
    "UPSTREAM_URL",
    "https://wild-meadow-6ffa.luyize599.workers.dev/v1/chat/completions",
)
UPSTREAM_KEY = os.getenv(
    "UPSTREAM_KEY",
    "ark-8914a7f4-df86-49a7-aa0d-e940fc243a6a-b0444",
)
UPSTREAM_MODEL = os.getenv("UPSTREAM_MODEL", "deepseek-v3-2-251201")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "admin-super-secret")

DB_PATH = os.getenv("DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "api_keys.db"))
KEY_PREFIX = "sk-lero-"


# ============================================================
#  DATABASE
# ============================================================

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
    return g.db


@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS api_keys (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            key           TEXT    NOT NULL UNIQUE,
            name          TEXT    NOT NULL DEFAULT '',
            quota_calls   INTEGER NOT NULL DEFAULT 0,    -- 0 = unlimited
            used_calls    INTEGER NOT NULL DEFAULT 0,
            quota_tokens  INTEGER NOT NULL DEFAULT 0,    -- 0 = unlimited
            used_tokens   INTEGER NOT NULL DEFAULT 0,
            is_active     INTEGER NOT NULL DEFAULT 1,
            created_at    TEXT    NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS call_log (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            key_id    INTEGER NOT NULL,
            model     TEXT    NOT NULL DEFAULT '',
            tokens    INTEGER NOT NULL DEFAULT 0,
            called_at TEXT    NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (key_id) REFERENCES api_keys(id)
        )
        """
    )
    db.commit()
    db.close()


# ============================================================
#  HELPERS
# ============================================================

def generate_key():
    suffix = secrets.token_hex(16)  # 32 hex chars
    return f"{KEY_PREFIX}{suffix}"


def check_admin():
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    return token == ADMIN_TOKEN


def require_admin():
    if not check_admin():
        return jsonify({"error": "unauthorized"}), 401
    return None


# ============================================================
#  ADMIN API  (use with Authorization: Bearer admin-super-secret)
# ============================================================

@app.route("/admin/keys", methods=["GET"])
def list_keys():
    err = require_admin()
    if err:
        return err
    db = get_db()
    rows = db.execute(
        "SELECT id, key, name, quota_calls, used_calls, quota_tokens, used_tokens, "
        "is_active, created_at FROM api_keys ORDER BY id DESC"
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/admin/keys", methods=["POST"])
def create_key():
    err = require_admin()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    name = data.get("name", "")
    quota_calls = int(data.get("quota_calls", 0))
    quota_tokens = int(data.get("quota_tokens", 0))

    if quota_calls < 0 or quota_tokens < 0:
        return jsonify({"error": "quota must be >= 0 (0 = unlimited)"}), 400
    if quota_calls == 0 and quota_tokens == 0:
        return jsonify({"error": "set at least one quota (calls or tokens), or both"}), 400

    key = generate_key()
    db = get_db()
    db.execute(
        "INSERT INTO api_keys (key, name, quota_calls, quota_tokens) VALUES (?, ?, ?, ?)",
        (key, name, quota_calls, quota_tokens),
    )
    db.commit()

    print(f"\n[+] New key created: {key}")
    return jsonify({"key": key, "name": name, "quota_calls": quota_calls, "quota_tokens": quota_tokens}), 201


@app.route("/admin/keys/<key>", methods=["DELETE"])
def delete_key(key):
    err = require_admin()
    if err:
        return err
    db = get_db()
    cur = db.execute("DELETE FROM api_keys WHERE key = ?", (key,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "key not found"}), 404
    return jsonify({"deleted": key})


@app.route("/admin/keys/<key>/toggle", methods=["POST"])
def toggle_key(key):
    err = require_admin()
    if err:
        return err
    db = get_db()
    row = db.execute("SELECT is_active FROM api_keys WHERE key = ?", (key,)).fetchone()
    if not row:
        return jsonify({"error": "key not found"}), 404
    new = 0 if row["is_active"] else 1
    db.execute("UPDATE api_keys SET is_active = ? WHERE key = ?", (new, key))
    db.commit()
    status = "enabled" if new else "disabled"
    return jsonify({"key": key, "status": status})


# ============================================================
#  BUYER-FACING PROXY  (buyer uses their sk-lero-xxx key)
# ============================================================

@app.route("/v1/chat/completions", methods=["POST"])
def chat_completions():
    # --- auth ---
    auth = request.headers.get("Authorization", "")
    buyer_key = auth.replace("Bearer ", "").strip()
    if not buyer_key.startswith(KEY_PREFIX):
        return jsonify({"error": "invalid api key"}), 401

    # --- quota check ---
    db = get_db()
    row = db.execute(
        "SELECT id, quota_calls, used_calls, quota_tokens, used_tokens, is_active "
        "FROM api_keys WHERE key = ?",
        (buyer_key,),
    ).fetchone()

    if not row:
        return jsonify({"error": "api key not found"}), 401

    if not row["is_active"]:
        return jsonify({"error": "api key has been disabled"}), 403

    quota_calls = row["quota_calls"]
    used_calls = row["used_calls"]
    quota_tokens = row["quota_tokens"]
    used_tokens = row["used_tokens"]
    key_id = row["id"]

    # check call quota
    if quota_calls > 0 and used_calls >= quota_calls:
        return jsonify({
            "error": "额度已用尽，请联系卖家充值。",
            "detail": "call quota exhausted",
            "quota_calls": quota_calls,
            "used_calls": used_calls,
        }), 429

    # check token quota (pre-check — we don't know usage yet, but if already over, block early)
    if quota_tokens > 0 and used_tokens >= quota_tokens:
        return jsonify({
            "error": "额度已用尽，请联系卖家充值。",
            "detail": "token quota exhausted",
            "quota_tokens": quota_tokens,
            "used_tokens": used_tokens,
        }), 429

    # --- forward to upstream (Cloudflare Worker) ---
    body = request.get_json(force=True, silent=True) or {}
    body["model"] = UPSTREAM_MODEL  # force our model
    body["stream"] = False

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {UPSTREAM_KEY}",
    }

    t0 = time.time()
    try:
        upstream_resp = requests.post(
            UPSTREAM_URL,
            headers=headers,
            json=body,
            timeout=120,
        )
    except requests.RequestException as e:
        return jsonify({"error": f"upstream request failed: {e}"}), 502

    upstream_latency = time.time() - t0

    # --- deduct quota ---
    call_ok = upstream_resp.status_code == 200
    tokens_used = 0

    if call_ok:
        try:
            upstream_data = upstream_resp.json()
            tokens_used = (
                upstream_data.get("usage", {}).get("total_tokens", 0)
            )
        except (ValueError, KeyError):
            tokens_used = 0

    # always count the call
    db.execute("UPDATE api_keys SET used_calls = used_calls + 1 WHERE id = ?", (key_id,))
    if tokens_used > 0:
        db.execute("UPDATE api_keys SET used_tokens = used_tokens + ? WHERE id = ?", (tokens_used, key_id))
    db.execute("INSERT INTO call_log (key_id, model, tokens) VALUES (?, ?, ?)", (key_id, UPSTREAM_MODEL, tokens_used))
    db.commit()

    # re-fetch updated usage for response headers
    updated = db.execute(
        "SELECT used_calls, used_tokens FROM api_keys WHERE id = ?", (key_id,)
    ).fetchone()

    # --- return upstream response ---
    resp = app.response_class(
        response=upstream_resp.content,
        status=upstream_resp.status_code,
        content_type="application/json",
    )
    resp.headers["X-Upstream-Latency"] = f"{upstream_latency:.2f}s"
    resp.headers["X-RateLimit-Remaining-Calls"] = str(
        max(0, quota_calls - updated["used_calls"]) if quota_calls > 0 else "unlimited"
    )
    resp.headers["X-RateLimit-Remaining-Tokens"] = str(
        max(0, quota_tokens - updated["used_tokens"]) if quota_tokens > 0 else "unlimited"
    )
    return resp


# ============================================================
#  HEALTH CHECK
# ============================================================

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "upstream": UPSTREAM_URL, "model": UPSTREAM_MODEL})


# ============================================================
#  CLI
# ============================================================

def print_banner():
    print()
    print("=" * 60)
    print("  API 额度分发与中转管理服务")
    print("  Upstream: Cloudflare Worker -> Volcengine Ark")
    print("  Model:    " + UPSTREAM_MODEL)
    print("=" * 60)
    print()


def cli():
    parser = argparse.ArgumentParser(description="API 额度分发与中转管理")
    sub = parser.add_subparsers(dest="cmd")

    # start server
    sub.add_parser("start", help="启动中转服务")

    # create key
    create_parser = sub.add_parser("create", help="生成子 API Key")
    create_parser.add_argument("--calls", type=int, default=500, help="调用次数额度 (默认 500)")
    create_parser.add_argument("--tokens", type=int, default=0, help="Token 额度 (0=不限)")
    create_parser.add_argument("--name", type=str, default="", help="备注名称")
    create_parser.add_argument("--port", type=int, default=5000, help="服务端口 (用于打印完整 curl 示例)")

    # list keys
    sub.add_parser("list", help="列出所有子 Key")

    # delete key
    del_parser = sub.add_parser("delete", help="删除子 Key")
    del_parser.add_argument("--key", type=str, required=True, help="要删除的子 Key")

    # toggle key
    toggle_parser = sub.add_parser("toggle", help="启用/禁用子 Key")
    toggle_parser.add_argument("--key", type=str, required=True, help="要切换的子 Key")

    # reset key usage
    reset_parser = sub.add_parser("reset", help="重置子 Key 用量")
    reset_parser.add_argument("--key", type=str, required=True, help="要重置的子 Key")

    args = parser.parse_args()

    if args.cmd == "start" or args.cmd is None:
        port = int(os.environ.get("PORT", 5000))
        print_banner()
        print(f"启动中转服务于 0.0.0.0:{port} ...")
        app.run(host="0.0.0.0", port=port, debug=False)

    elif args.cmd == "create":
        admin_url = f"http://localhost:{args.port}/admin/keys"
        payload = {
            "name": args.name,
            "quota_calls": args.calls,
            "quota_tokens": args.tokens,
        }
        try:
            r = requests.post(
                admin_url,
                json=payload,
                headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
                timeout=5,
            )
            if r.status_code == 201:
                data = r.json()
                print(f"\n  [OK] 子 Key 已生成")
                print(f"  Key:    {data['key']}")
                print(f"  Name:   {data['name'] or '(未命名)'}")
                print(f"  Calls:  {data['quota_calls']}" + (" (不限)" if data['quota_calls'] == 0 else ""))
                print(f"  Tokens: {data['quota_tokens']}" + (" (不限)" if data['quota_tokens'] == 0 else ""))
                print(f"\n  买家使用方式 (curl):")
                print(f'  curl -X POST http://<你的外网IP>:{args.port}/v1/chat/completions \\')
                print(f'       -H "Content-Type: application/json" \\')
                print(f'       -H "Authorization: Bearer {data["key"]}" \\')
                print(f"       -d '{{\"messages\":[{{\"role\":\"user\",\"content\":\"你好\"}}]}}'")
                print()
                print(f"  本地测试:")
                print(f'  curl -s -X POST http://localhost:{args.port}/v1/chat/completions -H "Content-Type: application/json" -H "Authorization: Bearer {data["key"]}" -d "{{\"messages\":[{{\"role\":\"user\",\"content\":\"你好，用一句话介绍你自己\"}}]}}" --%')
            else:
                print(f"  [ERR] {r.status_code} {r.text}")
        except requests.ConnectionError:
            print(f"  [ERR] 服务未启动，请先运行: python api_manager.py start")

    elif args.cmd == "list":
        try:
            r = requests.get(
                f"http://localhost:5000/admin/keys",
                headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
                timeout=5,
            )
            if r.status_code == 200:
                keys = r.json()
                if not keys:
                    print("\n  暂无子 Key\n")
                    return
                print(f"\n  {'Key':50s} {'name':12s} {'calls':>8s} {'tokens':>10s} {'active':>6s}")
                print("  " + "-" * 92)
                for k in keys:
                    calls = f"{k['used_calls']}/{k['quota_calls']}" if k["quota_calls"] > 0 else f"{k['used_calls']}/∞"
                    tokens = f"{k['used_tokens']}/{k['quota_tokens']}" if k["quota_tokens"] > 0 else f"{k['used_tokens']}/∞"
                    status = "ON" if k["is_active"] else "OFF"
                    print(f"  {k['key']:50s} {k['name'][:12]:12s} {calls:>8s} {tokens:>10s} {status:>6s}")
                print()
            else:
                print(f"  [ERR] {r.status_code} {r.text}")
        except requests.ConnectionError:
            print(f"  [ERR] 服务未启动，请先运行: python api_manager.py start")

    elif args.cmd == "delete":
        try:
            r = requests.delete(
                f"http://localhost:5000/admin/keys/{args.key}",
                headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
                timeout=5,
            )
            if r.status_code == 200:
                print(f"\n  [OK] 已删除: {args.key}\n")
            else:
                print(f"  [ERR] {r.status_code} {r.text}")
        except requests.ConnectionError:
            print(f"  [ERR] 服务未启动，请先运行: python api_manager.py start")

    elif args.cmd == "toggle":
        try:
            r = requests.post(
                f"http://localhost:5000/admin/keys/{args.key}/toggle",
                headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
                timeout=5,
            )
            data = r.json()
            if r.status_code == 200:
                print(f"\n  [OK] Key {data['status']}: {data['key']}\n")
            else:
                print(f"  [ERR] {r.status_code} {r.text}")
        except requests.ConnectionError:
            print(f"  [ERR] 服务未启动，请先运行: python api_manager.py start")

    elif args.cmd == "reset":
        try:
            r = requests.post(
                f"http://localhost:5000/admin/reset/{args.key}",
                headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
                timeout=5,
            )
            if r.status_code == 200:
                print(f"\n  [OK] 已重置用量: {args.key}\n")
            else:
                print(f"  [ERR] {r.status_code} {r.text}")
        except requests.ConnectionError:
            print(f"  [ERR] 服务未启动，请先运行: python api_manager.py start")

    else:
        # unknown subcommand → fallback to start
        port = int(os.environ.get("PORT", 5000))
        print_banner()
        print(f"启动中转服务于 0.0.0.0:{port} ...")
        app.run(host="0.0.0.0", port=port, debug=False)


# ============================================================
#  RESET endpoint (also needed by CLI)
# ============================================================

@app.route("/admin/reset/<key>", methods=["POST"])
def reset_key(key):
    err = require_admin()
    if err:
        return err
    db = get_db()
    cur = db.execute(
        "UPDATE api_keys SET used_calls = 0, used_tokens = 0 WHERE key = ?",
        (key,),
    )
    db.execute("DELETE FROM call_log WHERE key_id = (SELECT id FROM api_keys WHERE key = ?)", (key,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "key not found"}), 404
    return jsonify({"reset": key})


# ============================================================
#  AUTO-INIT DB (safe to call multiple times — CREATE TABLE IF NOT EXISTS)
# ============================================================
init_db()

# ============================================================
#  MAIN
# ============================================================

if __name__ == "__main__":
    cli()
