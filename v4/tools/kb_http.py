#!/usr/bin/env python3
# @kb
# cmd: kb-http
# purpose: KB v4 本地只读 HTTP 服务：全局搜索、节点浏览、反向链接与 JSON API；支持 kb_http.json 配置多站点、多 path、白名单/token 权限
# inputs: --host 127.0.0.1 --port 8765 (配置: kb_http.json；token 环境变量见站点配置)
# side_effects: 读 .cache/index.sqlite 与 kb/ journal/；不修改知识节点
# verified: 2026-12-25
"""KB v4 tiny local HTTP service (stdlib only)."""
from __future__ import annotations
import argparse, hmac, html, json, os, re, sys, traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import kb  # noqa: E402

WIKI_RE = re.compile(r"\[\[(k_[a-z0-9]{10})(?:\|([^\]]+))?\]\]")
ID_RE = re.compile(r"^k_[a-z0-9]{10}$")
SCOPES = [("kb", "核心 active"), ("all", "全部（核心+工具+语料）"), ("tools", "工具契约"), ("bili", "B 站语料"), ("legacy", "旧笔记语料")]

CSS = """
:root{color-scheme:light}*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;background:#f6f7f9;color:#1d232b;line-height:1.65}
header{background:#111827;color:#f9fafb;padding:16px 24px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header a{color:#f9fafb;text-decoration:none;font-weight:700;font-size:18px}
header form{display:flex;gap:8px;flex:1;min-width:280px}
header input[type=search]{flex:1;padding:8px 11px;border-radius:7px;border:0;font-size:14px;min-width:160px}
header select{padding:8px;border-radius:7px;border:0;font-size:13px;background:#fff}
header button{padding:8px 14px;border-radius:7px;border:0;background:#2563eb;color:#fff;font-weight:600;cursor:pointer}
main{max-width:1060px;margin:24px auto;padding:0 18px 40px}
h1{font-size:22px;margin:0 0 14px}h2{font-size:17px;margin:22px 0 10px}
.meta{color:#6b7280;font-size:12.5px;margin:4px 0 12px}
.card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px 16px;margin:10px 0;box-shadow:0 1px 2px rgba(0,0,0,.03)}
.card h3{margin:0 0 5px;font-size:16px}.card h3 a{color:#111827;text-decoration:none}.card h3 a:hover{color:#2563eb;text-decoration:underline}
.badge{display:inline-block;padding:1px 7px;border-radius:999px;background:#eef2ff;color:#3730a3;font-size:12px;margin-right:5px}
.badge.gray{background:#f3f4f6;color:#4b5563}.badge.green{background:#dcfce7;color:#166534}.badge.amber{background:#fef3c7;color:#92400e}
.snippet{color:#374151;font-size:13.5px;white-space:pre-wrap;word-break:break-word}
pre.content{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:18px;white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,SFMono-Regular,Consolas,'Microsoft YaHei',monospace;font-size:13.5px;line-height:1.7}
pre.content a{color:#1d4ed8}.stats{display:flex;gap:10px;flex-wrap:wrap;margin:12px 0}.stat{background:#fff;border:1px solid #e5e7eb;border-radius:9px;padding:10px 14px;min-width:110px}.stat b{display:block;font-size:20px}.stat span{color:#6b7280;font-size:12.5px}
ul.plain{list-style:none;padding:0;margin:0}ul.plain li{padding:8px 0;border-bottom:1px solid #eef0f3}ul.plain a{color:#1d4ed8;text-decoration:none}
input:focus,select:focus{outline:2px solid #93c5fd}
@media(max-width:640px){header{padding:12px}header form{flex-basis:100%}header input[type=search]{min-width:0}}
"""

def esc(v):
    return html.escape(str(v if v is not None else ""), quote=True)

def linkify_escaped(text, base=""):
    return WIKI_RE.sub(lambda m: f'<a href="{base}/node/{m.group(1)}">{esc(m.group(2) or m.group(1))}</a>', esc(text))

def load_config():
    p = Path(os.environ.get("KB_HTTP_CONFIG", str(ROOT / "kb_http.json")))
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            sys.stderr.write(f"[kb-http] bad config {p}: {e}; refusing to start (fail-closed)\n")
            raise SystemExit(1)
    return {"sites": {"local": {"hosts": ["*"], "allow_remote": False, "paths": {"/": {"scopes": ["kb"], "states": ["active"]}}}}}

CONFIG = load_config()

def resolve_site(host_header):
    h = (host_header or "").strip().lower()
    try:
        host_only = urlparse("//" + h).hostname or h.split(":", 1)[0]
    except Exception:
        host_only = h.split(":", 1)[0]
    wildcard = None
    first = None
    for name, cfg in (CONFIG.get("sites") or {}).items():
        if first is None:
            first = (name, cfg, {})
        hosts = [str(x).strip().lower() for x in cfg.get("hosts", [])]
        if h in hosts or host_only in hosts:
            return name, cfg, {"matched_host": h}
        if "*" in hosts and wildcard is None:
            wildcard = (name, cfg, {"matched_host": "*"})
    if wildcard:
        return wildcard
    if first:
        return first
    return "local", {"hosts": ["*"], "paths": {"/": {}}}, {"matched_host": "*"}

def resolve_mount(site_cfg, path):
    best = None
    for m, cfg in (site_cfg.get("paths") or {"/": {}}).items():
        m = "/" + str(m).strip("/") if str(m).strip("/") else "/"
        if m == "/":
            rem = path
        elif path == m or path.startswith(m + "/"):
            rem = path[len(m):] or "/"
        else:
            continue
        if best is None or len(m) > len(best[0]):
            best = (m, cfg or {}, rem)
    if best is None:
        return None
    mount, cfg, rem = best
    if not rem.startswith("/"):
        rem = "/" + rem
    return mount, cfg, rem

def norm_base(mount):
    return "" if mount == "/" else mount

def allowed_scopes(mount_cfg):
    lim = mount_cfg.get("scopes")
    return [k for k, _ in SCOPES if lim is None or k in lim]

def node_allowed(d, mount_cfg):
    buckets = mount_cfg.get("buckets")
    if buckets is not None and d.get("bucket") not in buckets:
        return False
    states = mount_cfg.get("states")
    if states is not None and d.get("state") not in states:
        layer = d.get("layer")
        if layer in ("bili", "legacy"):
            if not ({"active", "corpus"} & set(states)):
                return False
        elif layer == "tool":
            if "active" not in states:
                return False
        else:
            return False
    tags = mount_cfg.get("tags")
    if tags:
        have = set(d.get("tags") or [])
        if not all(t in have for t in tags):
            return False
    excl = mount_cfg.get("exclude_tags")
    if excl and (set(d.get("tags") or []) & set(excl)):
        return False
    return True

def item_allowed(it, mount_cfg):
    if not node_allowed(it, mount_cfg):
        return False
    if it.get("layer") == "core":
        return True
    states = mount_cfg.get("states")
    if states is not None and it.get("layer") in ("bili", "legacy"):
        return bool({"active", "corpus"} & set(states))
    return True

def extract_token(headers, qs):
    auth = headers.get("Authorization", "") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    x = headers.get("X-KB-Token", "") or ""
    return x.strip()

def auth_ok(site_cfg, mount_cfg, headers, qs):
    needed = mount_cfg.get("require_token", site_cfg.get("require_token", False))
    if not needed:
        return True, ""
    env_name = mount_cfg.get("token_env") or site_cfg.get("token_env") or "KB_HTTP_TOKEN"
    expected = os.environ.get(env_name, "")
    if not expected:
        tf = mount_cfg.get("token_file") or site_cfg.get("token_file")
        if tf:
            p = Path(tf)
            if not p.is_absolute():
                p = ROOT / p
            try:
                expected = p.read_text(encoding="utf-8").strip()
            except Exception:
                expected = ""
    if not expected:
        return False, "auth not configured"
    provided = extract_token(headers, qs)
    if not provided or not hmac.compare_digest(provided, expected):
        return False, "invalid or missing token"
    return True, ""

def remote_allowed(site_cfg, client_addr):
    if site_cfg.get("allow_remote", True):
        return True
    return client_addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

def public_config(site_name, site_cfg, mount, mount_cfg):
    return {
        "site": site_name,
        "mount": mount,
        "scopes": allowed_scopes(mount_cfg),
        "buckets": mount_cfg.get("buckets"),
        "tags": mount_cfg.get("tags"),
        "exclude_tags": mount_cfg.get("exclude_tags"),
        "states": mount_cfg.get("states"),
        "require_token": bool(mount_cfg.get("require_token", site_cfg.get("require_token", False))),
        "allow_remote": bool(site_cfg.get("allow_remote", True)),
        "sites": sorted((CONFIG.get("sites") or {}).keys()),
        "mounts": sorted((site_cfg.get("paths") or {}).keys()),
    }

def full_page(title, body, base="", q="", scope="kb", allowed=None):
    allowed = allowed or [k for k, _ in SCOPES]
    opts = "".join(f"<option value='{esc(k)}' {'selected' if k == scope else ''}>{esc(v)}</option>" for k, v in SCOPES if k in allowed)
    home = esc(base + "/")
    action = esc(base + "/")
    return ("<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{esc(title)}</title><style>{CSS}</style></head><body>"
            f"<header><a href='{home}'>本地 KB</a><form method='get' action='{action}'>"
            f"<input type='search' name='q' placeholder='搜问题、关键词、ID…' value='{esc(q)}'>"
            f"<select name='scope'>{opts}</select><button>搜索</button></form></header>"
            f"<main>{body}</main></body></html>")

def open_con():
    return kb.sync(quiet=True)

def normalize_hit(r, layer, q):
    raw_tags = r.get("tags")
    if isinstance(raw_tags, str):
        try: tags = json.loads(raw_tags)
        except Exception: tags = []
    elif isinstance(raw_tags, list):
        tags = raw_tags
    else:
        tags = []
    return {"layer": layer, "id": r.get("id") or r.get("name") or "", "bucket": r.get("bucket", ""),
            "title": r.get("title") or r.get("purpose") or "", "evidence": r.get("evidence", ""),
            "state": r.get("state", ""), "scope": r.get("scope", ""), "updated": r.get("updated", ""),
            "path": r.get("path", ""), "tags": tags,
            "snippet": kb.snippet(r.get("body", "") or r.get("purpose", ""), q, 220),
            "body": r.get("body", ""), "cmd": r.get("cmd", "")}

def do_search(con, q, scope="kb", top=10, mount_cfg=None):
    q = (q or "").strip()
    if not q:
        return []
    top = max(1, min(int(top or 10), 50))
    filtered = bool(mount_cfg) and any(mount_cfg.get(k) is not None for k in ("buckets", "tags", "exclude_tags", "states"))
    fetch = min(100, max(top * 4, 40)) if filtered else top
    items = []
    if scope in ("kb", "all"):
        inc_journal = bool(mount_cfg and mount_cfg.get("include_journal"))
        for r in kb.search_kb(con, q, fetch, include_journal=inc_journal): items.append(normalize_hit(r, "core", q))
    if scope in ("tools", "all"):
        for r in kb.search_tools(con, q, min(fetch, 5)):
            d = normalize_hit(r, "tool", q); d["bucket"] = "tools"; d["state"] = "active"; d["evidence"] = "tool"; items.append(d)
    if scope in ("bili", "all"):
        for r in kb.search_pack("bili", q, fetch):
            d = normalize_hit(r, "bili", q); d["bucket"] = "bili"; d["state"] = "corpus"; d["evidence"] = "pack"; items.append(d)
    if scope in ("legacy", "all"):
        for r in kb.search_pack("legacy-v1", q, fetch):
            d = normalize_hit(r, "legacy", q); d["bucket"] = "legacy"; d["state"] = "corpus"; d["evidence"] = "pack"; items.append(d)
    if mount_cfg:
        items = [it for it in items if item_allowed(it, mount_cfg)]
    return items[: top if scope != "all" else top * 2]

def get_node(con, nid):
    if not ID_RE.fullmatch(nid or ""):
        return None
    r = con.execute("SELECT id,path,bucket,title,evidence,state,scope,tags,updated,ttl_days,supersedes,body,author FROM nodes WHERE id=?", (nid,)).fetchone()
    if not r:
        return None
    d = dict(r)
    try: d["tags"] = json.loads(d.get("tags") or "[]")
    except Exception: d["tags"] = []
    d["backlinks"] = [dict(x) for x in con.execute(
        "SELECT n.id,n.title,n.bucket,n.state,n.tags FROM links l JOIN nodes n ON n.id=l.src WHERE l.dst=? AND n.state='active' ORDER BY n.title", (nid,)).fetchall()]
    return d

def filter_backlinks(d, mount_cfg):
    out = []
    for b in d.get("backlinks", []):
        b = dict(b)
        try: b["tags"] = json.loads(b.get("tags") or "[]")
        except Exception: b["tags"] = []
        if node_allowed(b, mount_cfg):
            out.append(b)
    d["backlinks"] = out
    return d

def stats_view(con):
    states = dict(con.execute("SELECT state,count(*) FROM nodes GROUP BY state").fetchall())
    buckets = dict(con.execute("SELECT bucket,count(*) FROM nodes WHERE state='active' GROUP BY bucket").fetchall())
    cards = [("active", states.get("active", 0)), ("draft", states.get("draft", 0)), ("archived", states.get("archived", 0))]
    cards += [(f"active:{k}", v) for k, v in sorted(buckets.items())]
    return "".join(f"<div class='stat'><b>{esc(v)}</b><span>{esc(k)}</span></div>" for k, v in cards)

def hit_html(it, q, base=""):
    if it["layer"] in ("core", "tool") and ID_RE.fullmatch(it.get("id", "")):
        title = f'<a href="{base}/node/{esc(it["id"])}">{esc(it["title"])}</a>'
    else:
        title = esc(it["title"])
    badges = f'<span class="badge">{esc(it.get("layer", "core"))}</span><span class="badge gray">{esc(it.get("bucket", ""))}</span>'
    if it.get("evidence"):
        badges += f'<span class="badge green">{esc(it["evidence"])}</span>'
    if it.get("state"):
        badges += f'<span class="badge amber">{esc(it["state"])}</span>'
    meta = f'<div class="meta">{badges} {esc(it.get("id", ""))} · {esc(it.get("path", ""))} {esc(it.get("updated", ""))}</div>'
    return f'<div class="card"><h3>{title}</h3>{meta}<div class="snippet">{esc(it.get("snippet", ""))}</div></div>'

class Handler(BaseHTTPRequestHandler):
    server_version = "kb-http/1.1"

    def log_message(self, fmt, *args):
        msg = fmt % args
        msg = re.sub(r'([?&]token=)[^&\s"]+', r'\1***', msg)
        sys.stderr.write("[kb-http] " + msg + "\n")

    def send_bytes(self, body, ctype, status=200, extra_headers=None):
        if isinstance(body, str): body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, status=200, extra_headers=None):
        self.send_bytes(json.dumps(obj, ensure_ascii=False, indent=2), "application/json; charset=utf-8", status, extra_headers)

    def error_page(self, status, msg, base="", q="", scope="kb", allowed=None, api=False, extra=None):
        if api:
            obj = {"error": msg, "status": status}
            if extra: obj.update(extra)
            self.send_json(obj, status)
        else:
            body = f"<h1>{esc(status)}</h1><p>{esc(msg)}</p>"
            self.send_bytes(full_page(str(status), body, base, q, scope, allowed), "text/html; charset=utf-8", status)

    def do_GET(self):
        con = None
        try:
            u = urlparse(self.path)
            path = u.path.rstrip("/") or "/"
            qs = parse_qs(u.query or "")
            site_name, site_cfg, smeta = resolve_site(self.headers.get("Host"))
            if not remote_allowed(site_cfg, self.client_address[0]):
                self.error_page(403, "remote access denied for this site", api=path.startswith("/api/")); return
            resolved = resolve_mount(site_cfg, path)
            if not resolved:
                self.error_page(404, "unknown path", api=path.startswith("/api/")); return
            mount, mount_cfg, sub = resolved
            base = norm_base(mount)
            allowed = allowed_scopes(mount_cfg)
            api_mode = sub.startswith("/api/")
            if sub == "/health":
                ok_h, _ = auth_ok(site_cfg, mount_cfg, self.headers, qs)
                if not ok_h:
                    self.send_json({"status": "ok"}); return
                con = open_con()
                counts = dict(con.execute("SELECT state,count(*) FROM nodes GROUP BY state").fetchall())
                self.send_json({"status": "ok", "service": "kb-http", "nodes": counts,
                                "site": site_name, "mount": mount}); return
            ok, reason = auth_ok(site_cfg, mount_cfg, self.headers, qs)
            if not ok:
                if api_mode:
                    self.send_json({"error": reason, "status": 401, "site": site_name}, 401, {"WWW-Authenticate": "Bearer"})
                else:
                    self.send_bytes(full_page("401", f"<h1>401</h1><p>{esc(reason)}</p>", base, allowed=allowed), "text/html; charset=utf-8", 401)
                return
            if sub == "/api/config":
                self.send_json(public_config(site_name, site_cfg, mount, mount_cfg)); return
            if sub == "/api/stats":
                con = open_con()
                counts = dict(con.execute("SELECT state,count(*) FROM nodes GROUP BY state").fetchall())
                buckets = dict(con.execute("SELECT bucket,count(*) FROM nodes WHERE state='active' GROUP BY bucket").fetchall())
                self.send_json({"states": counts, "active_buckets": buckets}); return
            if sub == "/api/search":
                q = (qs.get("q") or [""])[0]
                scope = (qs.get("scope") or ["kb"])[0]
                if scope not in dict(SCOPES):
                    scope = "kb" if "kb" in allowed else (allowed[0] if allowed else "kb")
                if scope not in allowed:
                    self.error_page(403, f"scope '{scope}' not allowed at {mount}", api=True, extra={"allowed_scopes": allowed}); return
                try: top = int((qs.get("top") or ["10"])[0])
                except ValueError: top = 10
                con = open_con(); items = do_search(con, q, scope, top, mount_cfg)
                for it in items: it.pop("body", None)
                self.send_json(items); return
            if sub.startswith("/api/node/"):
                nid = sub.split("/api/node/", 1)[1]
                if not ID_RE.fullmatch(nid or ""):
                    self.send_json({"error": "not found", "id": nid}, 404); return
                con = open_con(); d = get_node(con, nid)
                if not d: self.send_json({"error": "not found", "id": nid}, 404); return
                if not node_allowed(d, mount_cfg):
                    self.error_page(403, "node not allowed at this path", api=True, extra={"id": nid, "mount": mount}); return
                filter_backlinks(d, mount_cfg)
                self.send_json(d); return
            if sub.startswith("/node/"):
                nid = sub.split("/node/", 1)[1]
                con = open_con(); d = get_node(con, nid)
                if not d:
                    self.error_page(404, "no such node", base, allowed=allowed); return
                if not node_allowed(d, mount_cfg):
                    self.error_page(403, "node not allowed at this path", base, allowed=allowed); return
                filter_backlinks(d, mount_cfg)
                tags = " ".join(f'<span class="badge gray">{esc(t)}</span>' for t in d.get("tags", []))
                meta = (f'<div class="meta"><span class="badge">{esc(d["bucket"])}</span>'
                        f'<span class="badge green">{esc(d["evidence"])}</span><span class="badge amber">{esc(d["state"])}</span>{tags}'
                        f' &nbsp; {esc(d["id"])} · updated {esc(d.get("updated", ""))}'
                        + (f' · scope {esc(d["scope"])}' if d.get("scope") else "")
                        + (f' · ttl {esc(d["ttl_days"])}d' if d.get("ttl_days") else "") + '</div>')
                back = ""
                if d.get("backlinks"):
                    back = "<h2>反链</h2><ul class='plain'>" + "".join(
                        f'<li><a href="{base}/node/{esc(b["id"])}">{esc(b["title"])}</a></li>' for b in d["backlinks"] if ID_RE.fullmatch(b["id"])) + "</ul>"
                body = (f"<h1>{esc(d['title'])}</h1>{meta}<pre class='content'>{linkify_escaped(d.get('body', ''), base)}</pre>{back}")
                self.send_bytes(full_page(d["title"], body, base, allowed=allowed), "text/html; charset=utf-8"); return
            if sub in ("/", "/search"):
                q = (qs.get("q") or [""])[0]; scope = (qs.get("scope") or ["kb"])[0]
                if scope not in dict(SCOPES):
                    scope = "kb" if "kb" in allowed else (allowed[0] if allowed else "kb")
                if scope not in allowed:
                    self.error_page(403, f"scope '{scope}' not allowed at {mount}", base, q, allowed=allowed); return
                con = open_con()
                if q:
                    items = do_search(con, q, scope, 15, mount_cfg)
                    body = f"<h1>搜索：{esc(q)}</h1><div class='meta'>{len(items)} 条结果 · scope={esc(scope)} · mount={esc(mount)} · site={esc(site_name)}</div>"
                    body += "".join(hit_html(it, q, base) for it in items) if items else "<div class='card'>没有结果。</div>"
                    self.send_bytes(full_page(f"搜索 {q} - KB", body, base, q, scope, allowed), "text/html; charset=utf-8"); return
                body = f"<h1>本地知识库</h1><div class='meta'>site={esc(site_name)} · mount={esc(mount)} · scopes={esc(','.join(allowed))}</div><div class='stats'>{stats_view(con)}</div>"
                recent_core, recent_journal = [], []
                rows = con.execute("SELECT id,title,bucket,state,evidence,tags,updated FROM nodes WHERE state='active' ORDER BY updated DESC, rowid DESC LIMIT 300").fetchall()
                for r in rows:
                    d = dict(r)
                    try: d["tags"] = json.loads(d.get("tags") or "[]")
                    except Exception: d["tags"] = []
                    if not node_allowed(d, mount_cfg):
                        continue
                    if d["bucket"] == "journal": recent_journal.append(d)
                    else: recent_core.append(d)
                    if len(recent_core) >= 15 and len(recent_journal) >= 10:
                        break
                body += "<h2>最近更新（active 核心）</h2><ul class='plain'>"
                for d in recent_core[:15]:
                    body += f'<li><a href="{base}/node/{esc(d["id"])}">{esc(d["title"])}</a> <span class="meta">{esc(d["bucket"])} · {esc(d["evidence"])} · {esc(d["updated"])}</span></li>'
                body += "</ul><h2>最近 journal</h2><ul class='plain'>"
                for d in recent_journal[:10]:
                    body += f'<li><a href="{base}/node/{esc(d["id"])}">{esc(d["title"])}</a> <span class="meta">{esc(d["updated"])}</span></li>'
                body += "</ul><h2>API / 站点配置</h2><div class='card snippet'>GET /api/search?q=关键词&amp;scope=kb|all|tools|bili|legacy&amp;top=10<br>GET /api/node/&lt;id&gt;<br>GET /api/stats · GET /api/config · GET /health<br>当前 mount：" + esc(mount) + " · site：" + esc(site_name) + "</div>"
                self.send_bytes(full_page("本地 KB", body, base, allowed=allowed), "text/html; charset=utf-8"); return
            self.error_page(404, "unknown path", base, allowed=allowed, api=api_mode);
        except Exception as e:
            traceback.print_exc()
            self.send_json({"error": str(e)}, 500)
        finally:
            if con is not None:
                try: con.close()
                except Exception: pass

def main():
    ap = argparse.ArgumentParser(description="KB v4 local HTTP service")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[kb-http] serving {ROOT} on http://{args.host}:{args.port}/ (sites: {sorted((CONFIG.get('sites') or {}).keys())})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()

if __name__ == "__main__":
    main()