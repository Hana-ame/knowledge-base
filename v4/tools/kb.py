#!/usr/bin/env python3
# @kb
# cmd: kb
# purpose: Clean-Slate v4 本地知识库单一 CLI：懒同步/FTS5检索/写入/审阅/校验/只读浏览/执行带契约工具
# inputs: q|get|put|build|check|review|run|ui + 参数（见 --help）
# side_effects: 写 kb/ journal/ .cache/index.sqlite .cache/views/（只读命令除懒同步外不改知识文件）
# verified: 2026-12-25
"""KB v4 single-file CLI (standard library only)."""
from __future__ import annotations
import argparse, datetime as dt, hashlib, html, http.server, json, os, re, secrets, sqlite3, subprocess, sys, time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUCKETS = ["facts", "runbooks", "pitfalls", "decisions"]
EVIDENCE = ["E0", "E1", "E2", "E3"]
STATES = ["draft", "active", "archived"]
REQUIRE_GEMINI_REVIEW = True
LEGACY_AGENT_ACTIVE = {"k_880ed0f55c", "k_571439a59b", "k_d0f7ba367e", "k_aa4cbfd720"}
TOOL_EXT = {".py", ".mjs", ".js", ".sh"}
LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:\|[^\]]*)?\]\]")
MD_REL_RE = re.compile(r"\]\((?!https?://|mailto:|#)(?:[^)]*?\.md(?:#[^)]*)?|\.\.?/[^)]*)\)")
SKIP_DIRS = {"__pycache__", ".git", ".cache", "corpora"}

def today(): return dt.date.today().isoformat()
def sha(s): return hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()
def strip_code(text: str):
    text = re.sub(r"```[\s\S]*?```", "", text)
    text = re.sub(r"`[^`\n]*`", "", text)
    return text
def qstr(s):
    s = str(s).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'": return s[1:-1]
    return s

def parse_value(v: str):
    v = v.strip()
    if v.startswith("[") or v.startswith("{") or v.startswith('"'):
        try: return json.loads(v)
        except Exception: pass
    return v

def parse_frontmatter(text: str):
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i; break
    if end is None:
        return {}, text
    meta = {}
    for line in lines[1:end]:
        if not line.strip() or line.startswith((" ", "\t")):
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = parse_value(v)
    body = "\n".join(lines[end + 1:]).lstrip("\n")
    return meta, body

def fmt_val(k, v):
    if isinstance(v, list): return json.dumps(v, ensure_ascii=False)
    if k in ("id", "evidence", "state", "updated", "scope", "supersedes", "superseded_by", "ttl_days", "author", "reviewed_at") and isinstance(v, (str, int)) and not any(c in str(v) for c in ":#[]{}\"'\n"):
        return str(v)
    return json.dumps(str(v), ensure_ascii=False)

def dump_frontmatter(meta: dict, body: str):
    order = ["id", "title", "evidence", "state", "updated", "scope", "tags", "supersedes", "superseded_by", "ttl_days", "author", "source"]
    lines = ["---"]
    for k in order:
        v = meta.get(k)
        if v is None or v == "" or v == []: continue
        lines.append(f"{k}: {fmt_val(k, v)}")
    for k, v in meta.items():
        if k not in order and v is not None and v != "":
            lines.append(f"{k}: {fmt_val(k, v)}")
    lines.append("---\n")
    return "\n".join(lines) + body.lstrip("\n")

def slugify(s: str):
    raw = s or ""
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", raw.strip().lower()).strip("-_")
    s = re.sub(r"-{2,}", "-", s)
    if not s: s = "note-" + hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:6]
    return s[:48].strip("-")

def snippet(text: str, q: str, n=140):
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text: return ""
    pos = -1
    for w in [x for x in re.split(r"\s+", q) if len(x) >= 2]:
        pos = text.lower().find(w.lower())
        if pos >= 0: break
    if pos < 0: pos = 0
    st = max(0, pos - 40)
    out = text[st:st + n]
    return ("…" if st else "") + out + ("…" if st + n < len(text) else "")

def iter_md():
    for base in [ROOT / "kb", ROOT / "journal"]:
        if not base.exists(): continue
        for p in sorted(base.rglob("*.md")):
            yield p

def default_meta(path: Path):
    m = re.match(r"^(k_[A-Za-z0-9]+)-", path.name)
    return {"id": m.group(1) if m else path.stem}

def db_path(): return ROOT / ".cache" / "index.sqlite"

def connect(create=True):
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    if create:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS nodes(
          id TEXT PRIMARY KEY, path TEXT UNIQUE, bucket TEXT, title TEXT, evidence TEXT, state TEXT,
          scope TEXT, tags TEXT, updated TEXT, ttl_days INTEGER, supersedes TEXT, body TEXT,
          sha TEXT, mtime_ns INTEGER, size INTEGER, author TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS fts_kb USING fts5(id UNINDEXED, title, body, scope, tags,
          content='nodes', content_rowid='rowid', detail='column', tokenize='trigram');
        CREATE TABLE IF NOT EXISTS links(src TEXT, dst TEXT, PRIMARY KEY(src, dst));
        CREATE TABLE IF NOT EXISTS tools(
          name TEXT PRIMARY KEY, path TEXT, cmd TEXT, purpose TEXT, inputs TEXT, side_effects TEXT,
          verified TEXT, sha TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS fts_tools USING fts5(name UNINDEXED, cmd, purpose, inputs, side_effects, tokenize="unicode61 tokenchars '_-'");
        """)
        cols = [r[1] for r in con.execute("PRAGMA table_info(nodes)")]
        if "author" not in cols:
            con.execute("ALTER TABLE nodes ADD COLUMN author TEXT")
        con.commit()
    return con

def parse_tool_contract(p: Path):
    try: txt = p.read_text(encoding="utf-8", errors="replace")
    except OSError: return None
    lines = txt.splitlines()[:30]
    marker = re.compile(r"^\s*(?:#|//)\s*@kb\s*$")
    start = next((i for i, l in enumerate(lines) if marker.match(l)), None)
    if start is None: return None
    meta = {}
    for line in lines[start + 1:start + 30]:
        s = line.strip()
        m = re.match(r"^(?:#|//)\s*([A-Za-z_]+)\s*:\s*(.*)$", s)
        if m:
            meta[m.group(1).strip()] = m.group(2).strip()
        elif s.startswith(("#", "//")) and ":" not in s:
            continue
        elif not s:
            if meta: break
        else:
            break
    if not meta: return None
    meta["name"] = p.stem
    meta["path"] = p.relative_to(ROOT).as_posix()
    return meta

def sync(quiet=False, force=False):
    t0 = time.perf_counter()
    if force and db_path().exists():
        con0 = connect()
        con0.executescript("DROP TABLE IF EXISTS fts_kb; DROP TABLE IF EXISTS nodes; DROP TABLE IF EXISTS links; DROP TABLE IF EXISTS fts_tools; DROP TABLE IF EXISTS tools;")
        con0.commit(); con0.close()
    con = connect()
    old = {r["path"]: (r["mtime_ns"], r["size"], r["id"], r["sha"], r["author"]) for r in con.execute("SELECT path,mtime_ns,size,id,sha,author FROM nodes")}
    seen_paths = set(); seen_ids = set(); changed = 0; added = 0; removed = 0; errors = []; tools_changed = 0
    for p in iter_md():
        rel = p.relative_to(ROOT).as_posix()
        seen_paths.add(rel)
        st = p.stat()
        prev = old.get(rel)
        if not force and prev and prev[0] == st.st_mtime_ns and prev[1] == st.st_size and prev[4] is not None:
            seen_ids.add(prev[2])
            continue
        try: text = p.read_text(encoding="utf-8", errors="replace")
        except OSError as e: errors.append(f"{rel}: {e}"); continue
        meta, body = parse_frontmatter(text)
        meta = {**default_meta(p), **meta}
        nid = str(meta.get("id") or p.stem).strip()
        seen_ids.add(nid)
        bucket = rel.split("/")[1] if rel.startswith("kb/") else "journal"
        title = str(meta.get("title") or nid).strip()
        ev = str(meta.get("evidence") or "E0").strip()
        state = str(meta.get("state") or ("draft" if bucket == "journal" and meta.get("author") else "active")).strip()
        ttl = meta.get("ttl_days")
        try: ttl = int(ttl) if ttl not in (None, "") else None
        except Exception: ttl = None
        tags = meta.get("tags") if isinstance(meta.get("tags"), list) else ([] if not meta.get("tags") else [str(meta.get("tags"))])
        h = sha(text)
        scope = str(meta.get("scope") or "")
        con.execute("DELETE FROM nodes WHERE path=? AND id<>?", (rel, nid))
        con.execute("DELETE FROM links WHERE src=?", (nid,))
        con.execute("INSERT INTO nodes(id,path,bucket,title,evidence,state,scope,tags,updated,ttl_days,supersedes,body,sha,mtime_ns,size,author) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET path=excluded.path,bucket=excluded.bucket,title=excluded.title,evidence=excluded.evidence,state=excluded.state,scope=excluded.scope,tags=excluded.tags,updated=excluded.updated,ttl_days=excluded.ttl_days,supersedes=excluded.supersedes,body=excluded.body,sha=excluded.sha,mtime_ns=excluded.mtime_ns,size=excluded.size,author=excluded.author", (nid, rel, bucket, title, ev, state, scope, json.dumps(tags, ensure_ascii=False), str(meta.get("updated") or ""), ttl, str(meta.get("supersedes") or ""), body, h, st.st_mtime_ns, st.st_size, str(meta.get("author") or "")))
        for m in set(LINK_RE.findall(strip_code(body))):
            con.execute("INSERT OR IGNORE INTO links(src,dst) VALUES (?,?)", (nid, m.strip()))
        if prev: changed += 1
        else: added += 1
    for rel, (mn, sz, nid, h, auth) in old.items():
        if rel not in seen_paths and nid not in seen_ids:
            con.execute("DELETE FROM nodes WHERE id=?", (nid,))
            con.execute("DELETE FROM links WHERE src=?", (nid,))
            removed += 1
    tools_dir = ROOT / "tools"
    tool_paths = set()
    if tools_dir.exists():
        for p in sorted(tools_dir.iterdir()):
            if not p.is_file() or p.suffix not in TOOL_EXT: continue
            tool_paths.add(p.relative_to(ROOT).as_posix())
            c = parse_tool_contract(p)
            if not c: continue
            h = sha(p.read_text(encoding="utf-8", errors="replace"))
            prevtool = con.execute("SELECT path,sha FROM tools WHERE name=?", (c["name"],)).fetchone()
            if prevtool and prevtool["path"] == c["path"] and prevtool["sha"] == h:
                continue
            con.execute("DELETE FROM fts_tools WHERE name=?", (c["name"],))
            con.execute("INSERT INTO tools(name,path,cmd,purpose,inputs,side_effects,verified,sha) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET path=excluded.path,cmd=excluded.cmd,purpose=excluded.purpose,inputs=excluded.inputs,side_effects=excluded.side_effects,verified=excluded.verified,sha=excluded.sha", (c["name"], c["path"], c.get("cmd", c["name"]), c.get("purpose", ""), c.get("inputs", ""), c.get("side_effects", ""), c.get("verified", ""), h))
            con.execute("INSERT INTO fts_tools(name,cmd,purpose,inputs,side_effects) VALUES (?,?,?,?,?)", (c["name"], c.get("cmd", c["name"]), c.get("purpose", ""), c.get("inputs", ""), c.get("side_effects", "")))
            tools_changed += 1
    for r in con.execute("SELECT name,path FROM tools").fetchall():
        if r["path"] not in tool_paths:
            con.execute("DELETE FROM tools WHERE name=?", (r["name"],))
            con.execute("DELETE FROM fts_tools WHERE name=?", (r["name"],))
            tools_changed += 1
    if force or added or changed or removed or tools_changed:
        con.execute("INSERT INTO fts_kb(fts_kb) VALUES('rebuild')")
    con.commit()
    if force or added or changed or removed:
        con.execute("VACUUM")
    if not quiet:
        print(f"[kb sync] {time.perf_counter()-t0:.2f}s | +{added} ~{changed} -{removed}" + (f" | errors={len(errors)}" if errors else ""))
        for e in errors[:5]: print("  error:", e)
    return con

STOP_RE = re.compile(r"(如何|怎么|怎样|为什么|为何|什么|哪些|哪个|是否|可以|需要|请问|一下|我们|这个|那个|以及|关于|目前|现在|有没有|怎么样)")
def query_tokens(q: str):
    q = STOP_RE.sub(" ", q or "")
    out = []
    for t in re.findall(r"[A-Za-z0-9_./+#\-\u4e00-\u9fff]+", q):
        if re.fullmatch(r"[A-Za-z0-9_./+#-]+", t):
            parts = re.findall(r"[A-Za-z0-9_+#-]{2,}", t)
            out.extend(parts if parts else ([t] if len(t) >= 2 else []))
        elif len(t) >= 2:
            out.append(t)
    seen = set(); uniq = []
    for t in out:
        k = t.lower()
        if k not in seen: seen.add(k); uniq.append(t)
    return uniq

def terms_for_fts(q: str):
    """trigram query terms: pure ASCII tokens >=3 chars; CJK/mixed chunks -> overlapping 3-grams."""
    out = []
    for t in query_tokens(q):
        if re.fullmatch(r"[A-Za-z0-9_./+#-]+", t):
            if len(t) >= 3: out.append(t)
        elif len(t) >= 3:
            for i in range(len(t) - 2): out.append(t[i:i + 3])
    seen = set(); uniq = []
    for t in out:
        if t.lower() not in seen: seen.add(t.lower()); uniq.append(t)
    return uniq[:16]

def rank_terms(q: str):
    out = []
    for t in query_tokens(q):
        tl = t.lower()
        if len(tl) == 2: out.append(tl)
        elif len(tl) > 2:
            out.append(tl)
            if not re.fullmatch(r"[a-z0-9_./+#-]+", tl):
                for i in range(len(tl) - 1): out.append(tl[i:i + 2])
    seen = set(); uniq = []
    for t in out:
        if t not in seen: seen.add(t); uniq.append(t)
    return uniq[:24]

def evidence_bonus(ev):
    if ev is None: return 0.0
    return {"E3": 1.6, "E2": 1.2, "E1": 0.0, "E0": -1.2}.get(str(ev), -1.2)

def rerank_rows(rows, q):
    rows = [dict(r) for r in rows]
    if not rows: return []
    toks = [t.lower() for t in query_tokens(q)] or ([q.strip().lower()] if q.strip() else [])
    if not toks: toks = [q.strip().lower()]
    def gh(t, hay):
        if t in hay: return 1.0
        if len(t) >= 4 and not re.fullmatch(r"[a-z0-9_./+#-]+", t):
            grams = [t[i:i + 2] for i in range(len(t) - 1)]
            return sum(1 for g in grams if g in hay) / max(1, len(grams))
        return 0.0
    for d in rows:
        title = str(d.get("title", "")).lower(); body = str(d.get("body", "")).lower()
        extra = (str(d.get("tags", "") or "") + " " + str(d.get("scope", "") or "")).lower()
        hay = title + " " + body + " " + extra
        cov = sum(gh(t, hay) for t in toks)
        title_hit = sum(gh(t, title) for t in toks)
        occ = 0
        for t in toks:
            occ += min(title.count(t) * 4 + body.count(t) + extra.count(t), 10)
            if len(t) >= 4 and not re.fullmatch(r"[a-z0-9_./+#-]+", t):
                occ += min(sum(body.count(t[i:i + 2]) for i in range(len(t) - 1)), 10)
        bm = -float(d.get("score") or 0.0)
        state_pen = 0.0 if d.get("state") in ("active", None) else (2.0 if d.get("state") == "draft" else 10.0)
        d["_rank"] = cov * 100 + title_hit * 30 + min(occ, 60) * 0.8 + bm * 0.15 + evidence_bonus(d.get("evidence")) - state_pen
    rows.sort(key=lambda d: -d.get("_rank", 0))
    for d in rows: d.pop("_rank", None)
    return rows

def like_escape(s): return s.replace("%", "")

def like_clause(cols, q, max_tokens=4):
    toks = sorted(query_tokens(q), key=len, reverse=True)[:max_tokens]
    if not toks: toks = [q.strip()] if q.strip() else []
    parts = []; params = []
    for t in toks:
        like = "%" + like_escape(t) + "%"
        parts.append("(" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")")
        params.extend([like] * len(cols))
    return ("(" + " OR ".join(parts) + ")" if parts else "1=0"), params

def has_short_hit(rows, q):
    shorts = [t.lower() for t in query_tokens(q) if len(t) < 3]
    if not shorts: return True
    hays = [" ".join(str(d.get(k, "") or "") for k in ("title", "body", "tags", "scope")).lower() for d in rows]
    return all(any(t in hay for hay in hays) for t in shorts)

def like_per_token(con, sql_tpl, cols, toks, params, limit):
    byid = {}
    for t in toks[:4]:
        like = "%" + like_escape(t) + "%"
        lw = "(" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")"
        sql = sql_tpl.format(where=lw)
        for r in con.execute(sql, [like] * len(cols) + params + [limit]).fetchall():
            d = dict(r); byid.setdefault(d.get("id"), d)
    return list(byid.values())

def search_kb(con, q, limit=8, include_drafts=False, bucket=None, include_journal=False):
    terms = terms_for_fts(q)
    where = ["1=1"]
    params = []
    if not include_drafts: where.append("n.state = 'active'")
    else: where.append("n.state != 'archived'")
    if not include_journal and not bucket: where.append("n.bucket != 'journal'")
    if bucket: where.append("n.bucket = ?"); params.append(bucket)
    cols = "n.id,n.path,n.bucket,n.title,n.evidence,n.state,n.scope,n.tags,n.updated,n.ttl_days,n.supersedes,n.body,n.sha,n.author"
    rows = []
    if terms:
        fq = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        sql = f"SELECT {cols}, bm25(fts_kb) AS score FROM fts_kb JOIN nodes n ON n.id=fts_kb.id WHERE fts_kb MATCH ? AND {' AND '.join(where)} ORDER BY bm25(fts_kb) LIMIT ?"
        try: rows = rerank_rows(con.execute(sql, [fq] + params + [limit * 8]).fetchall(), q)
        except sqlite3.OperationalError: rows = []
    if rows and not has_short_hit(rows[:limit], q):
        toks = sorted(query_tokens(q), key=lambda t: (len(t) >= 3, len(t)))
        like_rows = like_per_token(con, f"SELECT {cols}, 0 AS score FROM nodes n WHERE {{where}} AND {' AND '.join(where)} LIMIT ?", ["n.title", "n.body", "n.scope", "n.tags"], toks, params, limit * 8)
        byid = {d["id"]: d for d in rows}
        for d in like_rows: byid.setdefault(d["id"], d)
        rows = rerank_rows(list(byid.values()), q)
    if not rows:
        toks = sorted(query_tokens(q), key=len, reverse=True)[:4] or ([q.strip()] if q.strip() else [])
        like_rows = like_per_token(con, f"SELECT {cols}, 0 AS score FROM nodes n WHERE {{where}} AND {' AND '.join(where)} LIMIT ?", ["n.title", "n.body", "n.scope", "n.tags"], toks, params, limit * 8)
        rows = rerank_rows(like_rows, q)
    return rows[:limit]

def search_tools(con, q, limit=5):
    toks = [t.lower() for t in query_tokens(q)]
    if not toks: toks = [q.strip().lower()] if q.strip() else []
    rows = []
    for r in con.execute("SELECT name,path,cmd,purpose,inputs,side_effects,verified FROM tools").fetchall():
        hay = " ".join(str(r[k] or "") for k in ("name", "path", "cmd", "purpose", "inputs", "side_effects")).lower()
        score = sum(1 for t in toks if t in hay)
        if score > 0 or not toks:
            d = dict(r); d["score"] = score; rows.append(d)
    rows.sort(key=lambda r: (-r["score"], r["name"]))
    return rows[:limit]

def rank_like_rows(rows, q):
    toks = [t.lower() for t in query_tokens(q)] or [q.strip().lower()]
    scored = []
    for r in rows:
        d = dict(r); title = str(d.get("title", "")).lower(); body = str(d.get("body", "")).lower()
        sc = sum(title.count(t) * 5 + body.count(t) for t in toks if t)
        scored.append((sc, d))
    scored.sort(key=lambda x: (-x[0], 0 if x[1].get("state") == "active" else 1, 0 if x[1].get("evidence") in ("E3", "E2") else 1))
    return [d for _, d in scored]

def pack_path(name): return ROOT / "corpora" / f"{name}.sqlite"

def search_pack(name, q, limit=5):
    p = pack_path(name)
    if not p.exists(): return []
    con = sqlite3.connect(str(p)); con.row_factory = sqlite3.Row
    terms = terms_for_fts(q); rows = []
    try:
        if terms:
            fq = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
            try: rows = con.execute("SELECT d.id,d.title,d.body,d.source, bm25(docs_fts) AS score FROM docs_fts JOIN docs d ON d.rowid=docs_fts.rowid WHERE docs_fts MATCH ? ORDER BY bm25(docs_fts) LIMIT ?", (fq, limit * 8)).fetchall()
            except sqlite3.OperationalError: rows = []
            if rows:
                rows = rerank_rows(rows, q)
                if not has_short_hit(rows[:limit], q):
                    toks = sorted(query_tokens(q), key=lambda t: (len(t) >= 3, len(t)))
                    like_rows = like_per_token(con, "SELECT id,title,body,source,0 AS score FROM docs WHERE {where} LIMIT ?", ["title", "body"], toks, [], limit * 8)
                    byid = {d["id"]: d for d in rows}
                    for d in like_rows: byid.setdefault(d["id"], d)
                    rows = rerank_rows(list(byid.values()), q)
        if not rows:
            toks = sorted(query_tokens(q), key=lambda t: (len(t) >= 3, len(t)))[:4] or ([q.strip()] if q.strip() else [])
            like_rows = like_per_token(con, "SELECT id,title,body,source,0 AS score FROM docs WHERE {where} LIMIT ?", ["title", "body"], toks, [], limit * 8)
            rows = rerank_rows(like_rows, q)
    finally:
        con.close()
    return [dict(r) for r in rows[:limit]]

def print_results(items, as_json=False, max_chars=4000):
    if as_json:
        slim_items = []
        for it in items:
            if it.get("layer") == "tool":
                slim = {"layer": "tool", "name": it.get("name") or it.get("id"), "path": it.get("path", ""), "cmd": it.get("cmd", ""), "purpose": it.get("title") or it.get("purpose", ""), "inputs": it.get("inputs", ""), "side_effects": it.get("side_effects", ""), "verified": it.get("verified", "")}
            else:
                slim = {"layer": it.get("layer", "core"), "id": it.get("id", ""), "path": it.get("path", ""), "bucket": it.get("bucket", ""), "title": it.get("title", ""), "evidence": it.get("evidence", ""), "state": it.get("state", ""), "stale": bool(it.get("stale")), "updated": it.get("updated", ""), "snippet": snippet(it.get("body", ""), it.get("_q", ""), 120)}
                if it.get("sha"): slim["sha8"] = str(it["sha"])[:8]
                if it.get("source"): slim["source"] = it.get("source")
            cand = slim_items + [slim]
            blob = json.dumps(cand, ensure_ascii=False, separators=(",", ":"))
            if len(blob) > max_chars:
                if not slim_items:
                    over = len(blob) - max_chars + 20
                    slim["snippet"] = str(slim.get("snippet", ""))[:max(0, len(str(slim.get("snippet", ""))) - over)]
                    slim_items.append(slim)
                break
            slim_items = cand
        print(json.dumps(slim_items, ensure_ascii=False, separators=(",", ":")))
        return
    lines = []
    for it in items:
        layer = it.get("layer", "core")
        rid = it.get("id") or it.get("name") or "?"
        title = it.get("title", "")
        if layer == "tool":
            lines.append(f"[tool][{rid}] `{it.get('cmd','')}` — {title} | inputs: {it.get('inputs','')} | effects: {it.get('side_effects','')}")
        else:
            evst = f"{it.get('evidence','E0')}/{it.get('state','?')}"
            scope = f" scope={it['scope']}" if it.get("scope") else ""
            warn = " ⚠stale" if it.get("stale") else ""
            sup = f" supersedes={it['supersedes']}" if it.get("supersedes") else ""
            lines.append(f"[{layer}][{rid}] {it.get('bucket','')} ({evst}){scope}{warn}{sup} {title}\n    {it.get('path','')}\n    {snippet(it.get('body',''), it.get('_q',''), 150)}")
    text = "\n".join(lines)
    if len(text) > max_chars: text = text[:max_chars - 20] + "\n…[truncated]"
    print(text if text else "(no results)")

def enrich(r, layer, q, ttl_check=True):
    d = dict(r); d["layer"] = layer; d["_q"] = q
    d["stale"] = False
    if ttl_check and d.get("ttl_days") and d.get("updated"):
        try:
            d["stale"] = (dt.date.today() - dt.date.fromisoformat(str(d["updated"])[:10])).days > int(d["ttl_days"])
        except Exception: pass
    return d

def cmd_q(args):
    con = sync(quiet=True)
    items = []
    core_hits = 0
    sc = args.scope
    core_limit = max(1, args.top - 2) if args.timeline else args.top
    if sc in ("kb", "all"):
        core_rows = search_kb(con, args.query, core_limit, args.include_drafts, args.bucket, include_journal=(args.bucket == "journal"))
        core_hits = len(core_rows)
        for r in core_rows:
            items.append(enrich(r, "core", args.query))
    if sc in ("tools", "all"):
        for r in search_tools(con, args.query, min(args.top, 5)):
            it = enrich(r, "tool", args.query, False); it["title"] = r.get("purpose", ""); items.append(it)
    if sc in ("bili", "all"):
        for r in search_pack("bili", args.query, args.top):
            it = enrich(r, "外部", args.query, False); it["bucket"] = "bili"; items.append(it)
    if sc in ("legacy", "all"):
        for r in search_pack("legacy-v1", args.query, args.top):
            it = enrich(r, "冻结旧库", args.query, False); it["bucket"] = "legacy"; items.append(it)
    fallback_used = False
    if sc == "kb" and core_hits == 0 and getattr(args, "fallback", False):
        fb_rows = search_pack("legacy-v1", args.query, min(3, args.top))
        if fb_rows:
            fallback_used = True
            for r in fb_rows:
                it = enrich(r, "冻结旧库", args.query, False); it["bucket"] = "legacy"; items.append(it)
    if args.timeline and sc in ("kb", "all"):
        jrows = search_kb(con, args.query, max(3, args.top), include_drafts=True, bucket="journal", include_journal=True)
        jrows.sort(key=lambda r: str(r.get("updated") or ""), reverse=True)
        for r in jrows[:max(2, args.top // 2)]:
            items.append(enrich(r, "journal", args.query))
    seen = set(); uniq = []
    for it in items:
        k = it.get("id") or it.get("name")
        if k in seen: continue
        seen.add(k); uniq.append(it)
    if sc == "all":
        order = {"core": 0, "tool": 1, "journal": 2, "外部": 3, "冻结旧库": 4}
        uniq.sort(key=lambda x: (order.get(x.get("layer"), 9), 0 if x.get("state") == "active" else 1))
    elif args.timeline:
        uniq.sort(key=lambda x: (0 if x.get("layer") == "journal" else 1, 0 if x.get("state") == "active" else 1))
    print_results(uniq[: args.top if sc != "all" else args.top * 2], args.json, args.max_chars)
    if sc == "kb" and core_hits == 0:
        qesc = args.query.replace('"', '\\"')
        hint = f'[hint] core 无命中；查旧库请用：python tools/kb.py q "{qesc}" --scope legacy（或 --scope all；加 --fallback 自动补查旧库）'
        if args.json:
            print(hint, file=sys.stderr)
        elif fallback_used:
            print(f'\n[note] core 无命中；以上 [冻结旧库] 为 --fallback 补查结果（legacy-v1.sqlite，top 3）')
        else:
            print("\n" + hint)

def cmd_get(args):
    con = sync(quiet=True)
    raw_id = (args.id or "").strip()
    pack_hint = None
    if raw_id.startswith("legacy://"):
        pack_hint = "legacy-v1"; raw_id = raw_id[len("legacy://"):]
    elif raw_id.startswith("corpus://bili/"):
        pack_hint = "bili"; raw_id = raw_id[len("corpus://bili/"):]
    elif raw_id.startswith("bili://"):
        pack_hint = "bili"; raw_id = raw_id[len("bili://"):]
    else:
        raw_id = raw_id.replace("corpus://legacy/", "").replace("corpus://legacy-v1/", "")
    max_chars = max(100, int(args.max_chars))
    if pack_hint is None:
        r = con.execute("SELECT * FROM nodes WHERE id=?", (raw_id,)).fetchone()
        if r:
            d = dict(r); fp = ROOT / d["path"]
            text = fp.read_text(encoding="utf-8", errors="replace")
            rev = sha(text)[:8]
            out = f"# {d['title']}\n<!-- id={d['id']} bucket={d['bucket']} path={d['path']} evidence={d['evidence']} state={d['state']} rev={rev} -->\n\n{text}"
            back = con.execute("SELECT src FROM links WHERE dst=?", (raw_id,)).fetchall()
            if back and not args.no_backlinks:
                out += "\n## backlinks\n" + "\n".join(f"- {x['src']}" for x in back) + "\n"
            if len(out) > max_chars: out = out[:max_chars - 40] + f"\n…[truncated at {max_chars} chars; use --max-chars N]\n"
            print(out); return
    packs = [pack_hint] if pack_hint else ["legacy-v1", "bili"]
    for pack in packs:
        p = pack_path(pack)
        if not p.exists(): continue
        pc = sqlite3.connect(str(p)); pc.row_factory = sqlite3.Row
        row = pc.execute("SELECT * FROM docs WHERE id=?", (raw_id,)).fetchone(); pc.close()
        if row:
            rd = dict(row)
            out = f"# [{pack}] {rd['title']}\n<!-- id={rd['id']} source={rd.get('source','')} updated={rd.get('updated','')} -->\n\n{rd['body']}"
            if len(out) > max_chars: out = out[:max_chars - 40] + f"\n…[truncated at {max_chars} chars; use --max-chars N]\n"
            print(out); return
    print(f"not found: {args.id}", file=sys.stderr); sys.exit(1)

def atomic_write(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp-{os.getpid()}-{secrets.token_hex(2)}")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, p)
    finally:
        if tmp.exists():
            try: tmp.unlink()
            except OSError: pass

@contextmanager
def write_lock(timeout=10.0):
    """Single-writer lock for put/review across processes (.cache/.write.lock)."""
    lock = ROOT / ".cache" / ".write.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}\n".encode("ascii", "ignore"))
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 120:
                    lock.unlink(); continue
            except OSError:
                pass
            if time.time() >= deadline:
                print("kb: write lock busy (.cache/.write.lock)", file=sys.stderr); sys.exit(1)
            time.sleep(0.1)
    try:
        yield
    finally:
        try: os.close(fd)
        except OSError: pass
        try: lock.unlink()
        except OSError: pass

def write_note(bucket, meta, body, filename=None):
    if bucket == "journal":
        ym = dt.date.today().strftime("%Y/%m")
        d = ROOT / "journal" / ym
    elif bucket in BUCKETS:
        d = ROOT / "kb" / bucket
    else:
        raise ValueError(f"invalid bucket {bucket}")
    d.mkdir(parents=True, exist_ok=True)
    fn = filename or f"{meta['id']}-{slugify(meta['title'])}.md"
    p = d / fn
    atomic_write(p, dump_frontmatter(meta, body))
    return p

def parse_tags_arg(tags):
    if tags is None: return None
    if isinstance(tags, list): parts = tags
    else: parts = [x.strip() for x in str(tags).split(",") if x.strip()]
    return [str(x).strip() for x in parts if str(x).strip()][:3]

def validate_meta_fields(args, meta):
    if args.evidence is not None:
        if args.evidence not in EVIDENCE:
            print("put: evidence must be E0..E3", file=sys.stderr); sys.exit(2)
        meta["evidence"] = args.evidence
    if args.state is not None:
        if args.state not in STATES:
            print("put: state must be draft|active|archived", file=sys.stderr); sys.exit(2)
        meta["state"] = args.state
    if getattr(args, "ttl_days", None) is not None:
        try:
            ttl = int(args.ttl_days)
            if ttl <= 0: raise ValueError
            meta["ttl_days"] = ttl
        except Exception:
            print("put: ttl_days must be positive int", file=sys.stderr); sys.exit(2)
    if getattr(args, "supersedes", None) is not None:
        if args.supersedes == "": meta.pop("supersedes", None)
        else: meta["supersedes"] = args.supersedes
    if getattr(args, "source", None) is not None:
        if args.source == "": meta.pop("source", None)
        else: meta["source"] = args.source
    if getattr(args, "scope", None) is not None:
        if args.scope == "": meta.pop("scope", None)
        else: meta["scope"] = args.scope
    if getattr(args, "tags", None) is not None:
        tags = parse_tags_arg(args.tags)
        if tags: meta["tags"] = tags
        else: meta.pop("tags", None)

def cmd_put(args):
    import difflib
    con = sync(quiet=True)
    if args.id:
        r = con.execute("SELECT * FROM nodes WHERE id=?", (args.id,)).fetchone()
        if not r: print(f"put: id not found {args.id}", file=sys.stderr); sys.exit(1)
        d = dict(r); p = ROOT / d["path"]
        old_text = p.read_text(encoding="utf-8", errors="replace")
        cur_rev = sha(old_text)[:8]
        if not args.force and not args.base_rev:
            print(f"put: update requires --base-rev {cur_rev} (or --force)", file=sys.stderr); sys.exit(2)
        if args.base_rev is not None and args.base_rev != cur_rev:
            print(f"put: base_rev mismatch current={cur_rev}", file=sys.stderr); sys.exit(3)
        meta, old_body = parse_frontmatter(old_text)
        meta = {**default_meta(p), **meta}
        title = args.title if args.title else str(meta.get("title") or d["title"])
        if not title.strip(): print("put: title required", file=sys.stderr); sys.exit(2)
        if args.body_file: body = Path(args.body_file).read_text(encoding="utf-8")
        elif args.body is not None: body = args.body
        else: body = old_body
        if not body.strip(): print("put: body empty", file=sys.stderr); sys.exit(2)
        meta["id"] = args.id; meta["title"] = title; meta["updated"] = today()
        if args.author: meta["author"] = args.author
        validate_meta_fields(args, meta)
        if args.author == "agent" and not args.force and ((args.state is not None and meta.get("state") != "draft") or (args.evidence is not None and meta.get("evidence") in ("E2", "E3"))):
            print("put: author=agent cannot promote state/evidence above draft/E1 (use kb review --approve or --force)", file=sys.stderr); sys.exit(2)
        target_bucket = args.bucket or d["bucket"]
        if target_bucket not in BUCKETS + ["journal"]:
            print("put: bucket must be facts|runbooks|pitfalls|decisions|journal", file=sys.stderr); sys.exit(2)
        if target_bucket == d["bucket"]:
            newp = p
        elif target_bucket == "journal":
            ym = dt.date.today().strftime("%Y/%m")
            newp = ROOT / "journal" / ym / p.name
        else:
            newp = ROOT / "kb" / target_bucket / p.name
        atomic_write(newp, dump_frontmatter(meta, body))
        if newp != p and p.exists(): p.unlink()
        sync(quiet=True)
        print(json.dumps({"id": args.id, "path": newp.relative_to(ROOT).as_posix(), "state": meta.get("state"), "evidence": meta.get("evidence"), "rev": sha(newp.read_text(encoding="utf-8", errors="replace"))[:8]}, ensure_ascii=False)); return
    if not args.bucket or args.bucket not in BUCKETS + ["journal"]:
        print("put: bucket must be facts|runbooks|pitfalls|decisions|journal", file=sys.stderr); sys.exit(2)
    body = args.body
    if args.body_file: body = Path(args.body_file).read_text(encoding="utf-8")
    if body is None and not sys.stdin.isatty(): body = sys.stdin.read()
    body = body or ""
    if not args.title or not body.strip():
        print("put: --title and --body (or --body-file/stdin) required", file=sys.stderr); sys.exit(2)
    evidence = args.evidence if args.evidence is not None else ("E1" if args.bucket == "journal" else "E0")
    state = args.state if args.state is not None else ("active" if args.bucket == "journal" else "draft")
    if evidence not in EVIDENCE:
        print("put: evidence must be E0..E3", file=sys.stderr); sys.exit(2)
    if state not in STATES:
        print("put: state must be draft|active|archived", file=sys.stderr); sys.exit(2)
    norm = lambda s: re.sub(r"\s+", "", str(s).lower())
    for r in con.execute("SELECT id,title,path FROM nodes WHERE state != 'archived'"):
        if norm(r["title"]) == norm(args.title) and not args.new:
            print(f"put: duplicate title exists [{r['id']}] {r['path']} (use --new to force)", file=sys.stderr); sys.exit(4)
    sim = search_kb(con, args.title, 5, include_drafts=True)
    if sim and args.bucket != "journal":
        print("similar candidates:", file=sys.stderr)
        for s in sim[:5]: print(f"  - [{s['id']}] ({s['evidence']}/{s['state']}) {s['title']}", file=sys.stderr)
        max_ratio = max(difflib.SequenceMatcher(None, norm(args.title), norm(s["title"])).ratio() for s in sim)
        if max_ratio >= 0.85 and not args.new:
            print(f"put: blocked: very similar title exists (ratio={max_ratio:.2f}); read candidates and update with --id or rerun with --new", file=sys.stderr); sys.exit(4)
    uid = "k_" + secrets.token_hex(5)
    meta = {"id": uid, "title": args.title, "evidence": evidence, "state": state, "updated": today()}
    validate_meta_fields(args, meta)
    if args.author: meta["author"] = args.author
    if args.author == "agent" and not args.force and (state != "draft" or evidence not in ("E0", "E1")):
        print("put: author=agent is restricted to state=draft, evidence E0/E1 (use kb review --approve or --force)", file=sys.stderr); sys.exit(2)
    p = write_note(args.bucket, meta, body)
    sync(quiet=True)
    print(json.dumps({"id": uid, "path": p.relative_to(ROOT).as_posix(), "state": state, "evidence": evidence, "rev": sha(p.read_text(encoding="utf-8", errors="replace"))[:8], "similar": [s["id"] for s in sim[:3]]}, ensure_ascii=False))

def render_dashboard(con):
    counts = dict(con.execute("SELECT bucket,count(*) c FROM nodes GROUP BY bucket").fetchall())
    states = dict(con.execute("SELECT state,count(*) c FROM nodes GROUP BY state").fetchall())
    evid = dict(con.execute("SELECT evidence,count(*) c FROM nodes GROUP BY evidence").fetchall())
    tools = con.execute("SELECT name,cmd,purpose,path FROM tools ORDER BY name").fetchall()
    pending = con.execute("SELECT id,path,title,updated FROM nodes WHERE state='draft' ORDER BY updated LIMIT 50").fetchall()
    stale = []
    for r in con.execute("SELECT id,path,title,updated,ttl_days FROM nodes WHERE ttl_days IS NOT NULL AND state='active'"):
        try:
            if (dt.date.today() - dt.date.fromisoformat(str(r["updated"])[:10])).days > int(r["ttl_days"]):
                stale.append(dict(r))
        except Exception: pass
    lines = ["# KB v4 仪表盘（自动生成，禁止手改）", "", f"> 生成：{dt.datetime.now().isoformat(timespec='seconds')} ｜ 入口命令：`python tools/kb.py q \"问题\"`", "",
             "## 规模", "", f"- 节点总数：{con.execute('SELECT count(*) FROM nodes').fetchone()[0]}",
             "- 按桶：" + "、".join(f"{k} {v}" for k, v in sorted(counts.items())),
             "- 按状态：" + "、".join(f"{k} {v}" for k, v in sorted(states.items())),
             "- 按证据：" + "、".join(f"{k} {v}" for k, v in sorted(evid.items())), "",
             "## 工具（可执行知识）", ""]
    for t in tools: lines.append(f"- `{t['cmd']}` ({t['path']}) — {t['purpose']}")
    lines += ["", "## 待审 Agent 草稿 / draft", ""]
    lines += [f"- [{r['id']}] {r['title']} ({r['path']}, updated {r['updated']})" for r in pending] or ["- （无）"]
    lines += ["", "## ⚠ TTL 过期候选（JIT review）", ""]
    lines += [f"- [{r['id']}] {r['title']} (updated {r['updated']}, ttl {r['ttl_days']}d)" for r in stale] or ["- （无）"]
    lines += ["", "## 最近 journal", ""]
    for r in con.execute("SELECT id,title,updated,path FROM nodes WHERE bucket='journal' ORDER BY updated DESC LIMIT 10"):
        lines.append(f"- [{r['id']}] {r['title']} ({r['updated']}) — {r['path']}")
    views = ROOT / ".cache" / "views"; views.mkdir(parents=True, exist_ok=True)
    (views / "dashboard.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (views / "dashboard.html").write_text("<html><meta charset='utf-8'><body><pre>" + html.escape("\n".join(lines)) + "</pre></body></html>", encoding="utf-8")
    return con.execute("SELECT count(*) FROM nodes").fetchone()[0], len(tools), len(pending), len(stale)

def cmd_build(args):
    con = sync(quiet=False, force=args.force)
    n, t, d, s = render_dashboard(con)
    print(f"[kb build] nodes={n} tools={t} drafts={d} stale={s} | views=.cache/views/dashboard.md")

def find_file_by_id(nid, con=None):
    if con is None: con = sync(quiet=True)
    r = con.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
    return (ROOT / r["path"] if r else None), r

def cmd_review(args):
    con = sync(quiet=True)
    if args.archive:
        p, r = find_file_by_id(args.archive, con=con)
        if not p: print("not found", file=sys.stderr); sys.exit(1)
        meta, body = parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
        meta["state"] = "archived"; meta["updated"] = today()
        atomic_write(p, dump_frontmatter(meta, body))
        sync(quiet=True); print(f"archived {args.archive}"); return
    if args.approve:
        p, r = find_file_by_id(args.approve, con=con)
        if not p: print("not found", file=sys.stderr); sys.exit(1)
        orig_p = p.read_text(encoding="utf-8", errors="replace")
        meta, body = parse_frontmatter(orig_p)
        if str(meta.get("state") or "") == "archived":
            print("review: cannot approve an archived node (reopen first)", file=sys.stderr); sys.exit(2)
        if args.evidence:
            if args.evidence not in ("E1", "E2", "E3"):
                print("review: --evidence must be E1..E3 (E0 cannot be approved)", file=sys.stderr); sys.exit(2)
            meta["evidence"] = args.evidence
        ev = str(meta.get("evidence") or "E0").strip()
        if ev == "E0":
            print("review: E0 draft requires explicit --evidence E1|E2|E3", file=sys.stderr); sys.exit(2)
        bucket = r["bucket"] if (r is not None and r["bucket"]) else ""
        if bucket in ("runbooks", "decisions") and ev == "E1":
            print(f"review: {bucket} requires evidence E2 or E3 (got E1)", file=sys.stderr); sys.exit(2)
        reviewed_by = getattr(args, "reviewed_by", None)
        if REQUIRE_GEMINI_REVIEW:
            if not reviewed_by:
                print('review: --reviewed-by required (e.g. "human+gemini")', file=sys.stderr); sys.exit(2)
            rb_low = str(reviewed_by).lower()
            if "human" not in rb_low or "gemini" not in rb_low:
                print('review: --reviewed-by must include both human and gemini', file=sys.stderr); sys.exit(2)
            meta["reviewed_by"] = str(reviewed_by).strip(); meta["reviewed_at"] = today()
        elif reviewed_by:
            meta["reviewed_by"] = str(reviewed_by).strip(); meta["reviewed_at"] = today()
        if getattr(args, "ttl_days", None) is not None:
            try:
                ttl = int(args.ttl_days)
                if ttl <= 0: raise ValueError
                meta["ttl_days"] = ttl
            except Exception:
                print("review: --ttl-days must be positive int", file=sys.stderr); sys.exit(2)
        tp = tmeta = tbody = None
        if getattr(args, "supersedes", None):
            target = str(args.supersedes)
            if target == args.approve:
                print("review: cannot supersede self", file=sys.stderr); sys.exit(2)
            tp, tr = find_file_by_id(target, con=con)
            if not tp:
                print(f"review: supersedes target not found {target}", file=sys.stderr); sys.exit(1)
            orig_t = tp.read_text(encoding="utf-8", errors="replace")
            tmeta, tbody = parse_frontmatter(orig_t)
            if str(tmeta.get("state") or "") != "active":
                print(f"review: supersedes target must be active (got {tmeta.get('state')!r})", file=sys.stderr); sys.exit(2)
            if tmeta.get("superseded_by"):
                print(f"review: target already superseded by {tmeta.get('superseded_by')!r}", file=sys.stderr); sys.exit(2)
            meta["supersedes"] = target
        meta["state"] = "active"; meta["updated"] = today()
        # Write new active node first; if archiving the superseded target fails, roll back p.
        atomic_write(p, dump_frontmatter(meta, body))
        if tp is not None:
            tmeta["state"] = "archived"; tmeta["superseded_by"] = args.approve; tmeta["updated"] = today()
            try:
                atomic_write(tp, dump_frontmatter(tmeta, tbody))
            except Exception as e:
                atomic_write(p, orig_p)
                print(f"review: failed writing supersedes target: {e}; rolled back new node", file=sys.stderr); sys.exit(1)
        sync(quiet=True)
        out = {"id": args.approve, "state": "active", "evidence": meta.get("evidence")}
        if meta.get("reviewed_by"): out["reviewed_by"] = meta.get("reviewed_by")
        if meta.get("reviewed_at"): out["reviewed_at"] = meta.get("reviewed_at")
        if meta.get("ttl_days") is not None: out["ttl_days"] = meta.get("ttl_days")
        if meta.get("supersedes"): out["supersedes"] = meta.get("supersedes")
        print(json.dumps(out, ensure_ascii=False)); return
    rows = con.execute("SELECT id,title,path,updated,evidence FROM nodes WHERE state='draft' ORDER BY updated").fetchall()
    print(f"== draft ({len(rows)}) ==")
    for r in rows:
        try: age = max(0, (dt.date.today() - dt.date.fromisoformat(str(r["updated"])[:10])).days)
        except Exception: age = -1
        line = f"- [{r['id']}] {r['title']} ({r['path']}, evidence {r['evidence']}, updated {r['updated']}, age {age}d)"
        sim = [s for s in search_kb(con, r["title"], 4, include_drafts=True) if s["id"] != r["id"]][:2]
        if sim:
            line += " | similar: " + "; ".join(f"[{s['id']}] {s['title']}" for s in sim)
        print(line)
    stale = []
    for r in con.execute("SELECT id,title,path,updated,ttl_days FROM nodes WHERE ttl_days IS NOT NULL AND state='active'"):
        try:
            if (dt.date.today() - dt.date.fromisoformat(str(r["updated"])[:10])).days > int(r["ttl_days"]): stale.append(r)
        except Exception: pass
    print(f"== stale ({len(stale)}) ==")
    for r in stale: print(f"- [{r['id']}] {r['title']} ({r['path']}, updated {r['updated']}, ttl {r['ttl_days']}d)")
    unresolved = []
    for r in con.execute("SELECT src,dst FROM links WHERE dst NOT IN (SELECT id FROM nodes)"):
        unresolved.append(r)
    print(f"== unresolved [[uid]] ({len(unresolved)}) ==")
    for r in unresolved[:30]: print(f"- {r['src']} -> {r['dst']}")

def cmd_check(args):
    errors = []; warnings = []; ids = {}; nodes = 0; link_count = 0; tool_count = 0
    supersede_refs = []; node_meta = {}
    for p in iter_md():
        nodes += 1
        rel = p.relative_to(ROOT).as_posix()
        text = p.read_text(encoding="utf-8", errors="replace")
        meta, body = parse_frontmatter(text)
        if not text.startswith("---"):
            errors.append(f"{rel}: missing frontmatter"); continue
        title = str(meta.get("title") or "").strip()
        ev = str(meta.get("evidence") or "").strip()
        state = str(meta.get("state") or "").strip()
        nid = str(meta.get("id") or "").strip()
        if not title: errors.append(f"{rel}: missing title")
        if ev not in EVIDENCE: errors.append(f"{rel}: invalid evidence {ev!r}")
        if state not in STATES: errors.append(f"{rel}: invalid state {state!r}")
        if state == "active" and ev == "E0": errors.append(f"{rel}: active node cannot have evidence E0")
        if not nid: errors.append(f"{rel}: missing id")
        else:
            if not re.fullmatch(r"k_[a-z0-9]{10}", nid): errors.append(f"{rel}: invalid id {nid!r} (want k_ + 10 lowercase alnum)")
            if nid in ids: errors.append(f"{rel}: duplicate id {nid} also in {ids[nid]}")
            ids[nid] = rel
            if not p.name.startswith(nid + "-") and p.stem != nid: errors.append(f"{rel}: filename does not start with id {nid}-")
        tags = meta.get("tags")
        if tags not in (None, ""):
            if not isinstance(tags, list): errors.append(f"{rel}: tags must be a YAML/JSON list")
            elif len(tags) > 3: errors.append(f"{rel}: tags > 3 ({len(tags)})")
        # path links (ignore code examples)
        plain = strip_code(body)
        for m in LINK_RE.findall(plain):
            link_count += 1
        if MD_REL_RE.search(plain):
            errors.append(f"{rel}: relative .md/../ link found (use [[uid]])")
        # ttl sanity
        if meta.get("ttl_days") not in (None, ""):
            try: int(meta["ttl_days"])
            except Exception: errors.append(f"{rel}: ttl_days not int")
        if nid: node_meta[nid] = (rel, meta)
        for field in ("supersedes", "superseded_by"):
            val = meta.get(field)
            if val not in (None, ""):
                sval = str(val)
                if sval == nid: errors.append(f"{rel}: {field} points to self")
                supersede_refs.append((rel, field, sval))
        if state == "draft":
            try:
                age = (dt.date.today() - dt.date.fromisoformat(str(meta.get("updated"))[:10])).days
                if age > 14: warnings.append(f"{rel}: draft stale {age}d (>14d)")
            except Exception: pass
        scope = str(meta.get("scope") or "")
        newish = scope.startswith("host") or state == "draft" or bool(meta.get("reviewed_by"))
        if state != "archived" and rel.startswith("kb/facts/") and not meta.get("ttl_days") and newish and re.search(r"(?:\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|:\d{2,5}\b)", body):
            warnings.append(f"{rel}: host/new fact mentions IP/port without ttl_days")
        if state == "active" and str(meta.get("author") or "") == "agent" and str(meta.get("updated") or "") >= "2026-12-25" and nid not in LEGACY_AGENT_ACTIVE:
            if "gemini" not in str(meta.get("reviewed_by") or "").lower():
                errors.append(f"{rel}: active agent node (updated>=2026-12-25) lacks reviewed_by with gemini")
    for rel, field, val in supersede_refs:
        if not val.startswith(("legacy:", "legacy://")) and val not in ids:
            errors.append(f"{rel}: {field} target not found {val}")
    for nid, (rel, meta) in node_meta.items():
        sup = meta.get("supersedes")
        if not sup or str(sup).startswith(("legacy:", "legacy://")): continue
        sup = str(sup)
        if sup in node_meta:
            trel, tmeta = node_meta[sup]
            if str(tmeta.get("state") or "") != "archived":
                warnings.append(f"{rel}: supersedes {sup} but target state is {tmeta.get('state')!r} (expected archived)")
            if str(tmeta.get("superseded_by") or "") != nid:
                warnings.append(f"{rel}: supersedes {sup} but target superseded_by={tmeta.get('superseded_by')!r} != {nid}")
    # deferred link resolve (ignore code examples)
    for p in iter_md():
        rel = p.relative_to(ROOT).as_posix()
        plain = strip_code(parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))[1])
        for m in LINK_RE.findall(plain):
            if m.strip() not in ids:
                errors.append(f"{rel}: unresolved [[{m.strip()}]]")
    # tools
    tools_dir = ROOT / "tools"
    seen_cmds = {}
    if tools_dir.exists():
        for p in sorted(tools_dir.iterdir()):
            if not p.is_file() or p.suffix not in TOOL_EXT: continue
            tool_count += 1
            c = parse_tool_contract(p)
            if not c: errors.append(f"{p.relative_to(ROOT).as_posix()}: missing @kb contract header"); continue
            for k in ("cmd", "purpose", "inputs", "side_effects"):
                if not c.get(k): errors.append(f"{p.relative_to(ROOT).as_posix()}: @kb missing {k}")
            cmd = c.get("cmd")
            if cmd:
                if cmd in seen_cmds: errors.append(f"{p.relative_to(ROOT).as_posix()}: duplicate @kb cmd {cmd!r} also in {seen_cmds[cmd]}")
                seen_cmds[cmd] = p.relative_to(ROOT).as_posix()
            if p.suffix == ".py":
                try: compile(p.read_text(encoding="utf-8", errors="replace"), str(p), "exec")
                except SyntaxError as e: errors.append(f"{p.relative_to(ROOT).as_posix()}: syntax error line {e.lineno}: {e.msg}")
    # extra: corpora existence and sha256 sidecars
    for pack in ("bili", "legacy-v1"):
        sqlp = ROOT / "corpora" / f"{pack}.sqlite"
        if not sqlp.exists():
            warnings.append(f"corpora/{pack}.sqlite missing (kb pack not built)"); continue
        shp = ROOT / "corpora" / f"{pack}.sqlite.sha256"
        if not shp.exists():
            warnings.append(f"corpora/{pack}.sqlite.sha256 missing"); continue
        want = shp.read_text(encoding="utf-8").strip().split()[0]
        h = hashlib.sha256()
        with open(sqlp, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""): h.update(chunk)
        if h.hexdigest() != want: errors.append(f"corpora/{pack}.sqlite sha256 mismatch")
    print(f"[kb check] nodes={nodes} ids={len(ids)} links={link_count} tools={tool_count} errors={len(errors)} warnings={len(warnings)}")
    for e in errors[:40]: print("  ✗", e)
    for w in warnings[:10]: print("  ⚠", w)
    if errors: sys.exit(1)

def cmd_run(args):
    con = sync(quiet=True)
    r = con.execute("SELECT * FROM tools WHERE name=? OR cmd=?", (args.tool, args.tool)).fetchone()
    if not r: print(f"run: tool not found {args.tool}", file=sys.stderr); sys.exit(1)
    p = ROOT / r["path"]
    if p.suffix == ".py": cmd = [sys.executable, str(p)]
    elif p.suffix in (".mjs", ".js"): cmd = ["node", str(p)]
    elif p.suffix in (".sh",):
        import shutil
        if not shutil.which("bash"):
            print(f"run: {p.name} is a shell script and requires bash on PATH (not found on this host)", file=sys.stderr); sys.exit(1)
        cmd = ["bash", str(p)]
    else: cmd = [sys.executable, str(p)] if os.name == "nt" else ["sh", str(p)]
    passthrough = args.rest[1:] if args.rest and args.rest[0] == "--" else args.rest
    print(f"[kb run] {' '.join(cmd + passthrough)}")
    rc = subprocess.run(cmd + passthrough, cwd=str(ROOT)).returncode
    print(f"[kb run] exit={rc}")
    if rc: sys.exit(rc)

def cmd_ui(args):
    con = sync(quiet=True)
    render_dashboard(con)
    views = ROOT / ".cache" / "views"; views.mkdir(parents=True, exist_ok=True)
    node_dir = views / "nodes"; node_dir.mkdir(parents=True, exist_ok=True)
    rows = con.execute("SELECT id,bucket,title,evidence,state,path,body,updated FROM nodes WHERE state != 'archived' ORDER BY bucket,title").fetchall()
    wikilink = re.compile(r"\[\[(k_[a-z0-9]{10})(?:\|([^\]]+))?\]\]")
    def linkify(body):
        esc = html.escape(body)
        return wikilink.sub(lambda m: f'<a href="{m.group(1)}.html">{html.escape(m.group(2) or m.group(1))}</a>', esc)
    written = 0
    for r in rows:
        backs = con.execute("SELECT n.id,n.title FROM links l JOIN nodes n ON n.id=l.src WHERE l.dst=? AND n.state != 'archived'", (r["id"],)).fetchall()
        bhtml = "".join(f'<li><a href="{b["id"]}.html">{html.escape(b["title"])}</a></li>' for b in backs)
        page = (f"<!doctype html><html><meta charset='utf-8'><title>{html.escape(r['title'])}</title>"
                "<style>body{font-family:sans-serif;max-width:980px;margin:24px auto;line-height:1.65;padding:0 16px}pre{white-space:pre-wrap;background:#f7f7f7;padding:14px;border-radius:6px}a{color:#0645ad}</style>"
                f"<p><a href='../index.html'>← 返回索引</a></p><h1>{html.escape(r['title'])}</h1>"
                f"<p><code>{html.escape(r['id'])}</code> · {html.escape(r['bucket'])} · {html.escape(r['evidence'])}/{html.escape(r['state'])} · {html.escape(r['path'])} · updated {html.escape(str(r['updated'] or ''))}</p>"
                f"<pre>{linkify(r['body'])}</pre>" + (f"<h3>反链（{len(backs)}）</h3><ul>{bhtml}</ul>" if backs else "") + "</html>")
        (node_dir / f"{r['id']}.html").write_text(page, encoding="utf-8"); written += 1
    parts = ["<!doctype html><html><meta charset='utf-8'><title>KB v4</title><style>body{font-family:sans-serif;max-width:1080px;margin:24px auto;line-height:1.6;padding:0 16px}code{background:#eee;padding:1px 4px}li{margin:4px 0}#f{width:100%;font-size:16px;padding:8px;margin:10px 0}small{color:#666}</style>",
             f"<h1>KB v4（本地只读浏览 · {len(rows)} 节点）</h1><p>检索请用 <code>python tools/kb.py q \"问题\"</code>；本页可按标题/ID/桶/路径过滤，点标题看正文与反链。</p>",
             "<input id='f' placeholder='过滤：标题 / id / bucket / path …' oninput=\"let v=this.value.toLowerCase();document.querySelectorAll('#l li').forEach(li=>{li.style.display=li.dataset.k.includes(v)?'':'none'});document.getElementById('n').textContent='显示 '+document.querySelectorAll('#l li:not([style*=none])').length+' / '+" + str(len(rows)) + "\">",
             f"<p id='n'>显示 {len(rows)} / {len(rows)}</p><ul id='l'>"]
    for r in rows:
        key = html.escape((r["id"] + " " + r["bucket"] + " " + r["evidence"] + "/" + r["state"] + " " + r["title"] + " " + r["path"]).lower())
        parts.append(f"<li data-k='{key}'><a href='nodes/{r['id']}.html'><code>{html.escape(r['id'])}</code></a> · {html.escape(r['bucket'])} · {html.escape(r['evidence'])}/{html.escape(r['state'])} · {html.escape(r['title'])} <small>{html.escape(r['path'])}</small></li>")
    parts.append("</ul></html>")
    (views / "index.html").write_text("".join(parts), encoding="utf-8")
    if args.build_only: print(f"wrote {views / 'index.html'} (+{written} node pages)"); return
    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k): super().__init__(*a, directory=str(views), **k)
        def log_message(self, *a): pass
    print(f"KB UI: http://127.0.0.1:{args.port}/ (Ctrl+C 结束)")
    http.server.ThreadingHTTPServer(("127.0.0.1", args.port), H).serve_forever()

def main():
    ap = argparse.ArgumentParser(description="KB v4 单一 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("q"); q.add_argument("query"); q.add_argument("--scope", choices=["kb", "tools", "bili", "legacy", "all"], default="kb"); q.add_argument("--top", type=int, default=5); q.add_argument("--json", action="store_true"); q.add_argument("--timeline", action="store_true"); q.add_argument("--include-drafts", action="store_true"); q.add_argument("--bucket", choices=BUCKETS + ["journal"]); q.add_argument("--fallback", action="store_true"); q.add_argument("--max-chars", type=int, default=4000); q.set_defaults(func=cmd_q)
    g = sub.add_parser("get"); g.add_argument("id"); g.add_argument("--no-backlinks", action="store_true"); g.add_argument("--max-chars", type=int, default=12000); g.set_defaults(func=cmd_get)
    p = sub.add_parser("put"); p.add_argument("--bucket", choices=BUCKETS + ["journal"]); p.add_argument("--title"); p.add_argument("--body"); p.add_argument("--body-file"); p.add_argument("--evidence", default=None); p.add_argument("--state", default=None); p.add_argument("--scope"); p.add_argument("--tags"); p.add_argument("--author"); p.add_argument("--ttl-days", dest="ttl_days"); p.add_argument("--supersedes"); p.add_argument("--source"); p.add_argument("--id"); p.add_argument("--base-rev"); p.add_argument("--new", action="store_true"); p.add_argument("--force", action="store_true"); p.set_defaults(func=cmd_put)
    b = sub.add_parser("build"); b.add_argument("--force", action="store_true"); b.set_defaults(func=cmd_build)
    c = sub.add_parser("check"); c.set_defaults(func=cmd_check)
    r = sub.add_parser("review")
    mx = r.add_mutually_exclusive_group()
    mx.add_argument("--approve")
    mx.add_argument("--archive")
    r.add_argument("--evidence", choices=["E1", "E2", "E3"])
    r.add_argument("--ttl-days", dest="ttl_days")
    r.add_argument("--supersedes")
    r.add_argument("--reviewed-by", dest="reviewed_by")
    r.set_defaults(func=cmd_review)
    rn = sub.add_parser("run"); rn.add_argument("tool"); rn.add_argument("rest", nargs=argparse.REMAINDER); rn.set_defaults(func=cmd_run)
    u = sub.add_parser("ui"); u.add_argument("--port", type=int, default=8790); u.add_argument("--build-only", action="store_true"); u.set_defaults(func=cmd_ui)
    args = ap.parse_args()
    if args.cmd in ("put", "review"):
        with write_lock():
            args.func(args)
    else:
        args.func(args)

if __name__ == "__main__":
    main()