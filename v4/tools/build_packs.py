#!/usr/bin/env python3
# @kb
# cmd: build-packs
# purpose: 把旧库 24,845 篇 B 站转录与 2,091 篇旧笔记压成只读 FTS5 SQLite 单文件语料包（corpora/bili.sqlite、legacy-v1.sqlite）
# inputs: 可选 --source-dir <dir>（默认 E:\knowledge-base\notes；兼容旧参数 --old-notes）
# side_effects: 流式写 corpora/*.sqlite.tmp 后原子替换为 corpora/bili.sqlite、legacy-v1.sqlite 与 .sha256 旁文件；不修改旧库
# verified: 2026-12-25
"""Build read-only corpus packs from legacy notes (standard library only)."""
from __future__ import annotations
import argparse, hashlib, os, re, sqlite3, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
KB_ROOT = HERE.parent
def _default_old_notes():
    # 默认按当前布局定位 E:\knowledge-base\notes；staging 也自动找到根 notes
    for cand in (KB_ROOT.parent / "notes", KB_ROOT.parent.parent / "notes"):
        if cand.exists(): return cand
    return Path(r"E:\knowledge-base\notes")

DEFAULT_OLD_NOTES = Path(r"E:\knowledge-base\notes") if Path(r"E:\knowledge-base\notes").exists() else _default_old_notes()
CORPORA = KB_ROOT / "corpora"

def parse_text(path: Path):
    text = path.read_text(encoding="utf-8", errors="replace")
    title = ""; updated = ""; old_id = ""; body = text
    if text.startswith("---"):
        lines = text.splitlines()
        end = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end = i; break
        if end is not None:
            for line in lines[1:end]:
                if ":" in line and not line.startswith((" ", "\t")):
                    k, v = line.split(":", 1)
                    k = k.strip(); v = v.strip().strip('"').strip("'")
                    if k == "title": title = v
                    elif k == "updated": updated = v
                    elif k == "id": old_id = v
            body = "\n".join(lines[end + 1:]).lstrip("\n")
    if not title:
        m = re.search(r"^#\s+(.+)$", body, re.M)
        title = m.group(1).strip() if m else path.stem
    return old_id or path.stem, title, body, updated

def file_sha256(p: Path):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""): h.update(chunk)
    return h.hexdigest()

def open_tmp(final: Path, src_desc: str):
    tmp = final.with_name(final.name + ".tmp")
    for q in (tmp, Path(str(tmp) + "-journal"), Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        if q.exists(): q.unlink()
    con = sqlite3.connect(str(tmp))
    con.executescript("""
    PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA temp_store=FILE;
    CREATE TABLE docs(id TEXT PRIMARY KEY, title TEXT, body TEXT, source TEXT, updated TEXT);
    CREATE VIRTUAL TABLE docs_fts USING fts5(title, body,
        content='docs', content_rowid='rowid', detail='column', tokenize='trigram');
    CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
    """)
    return con, tmp, src_desc

def flush(con, batch):
    if not batch: return 0
    n = len(batch)
    con.executemany("INSERT OR REPLACE INTO docs(id,title,body,source,updated) VALUES (?,?,?,?,?)", batch)
    con.commit(); batch.clear()
    return n

def finalize(con, tmp: Path, final: Path, src_desc: str, count: int, schema: str):
    con.executemany("INSERT OR REPLACE INTO meta(k,v) VALUES (?,?)", [("count", str(count)), ("source", src_desc), ("built_at", time.strftime("%Y-%m-%dT%H:%M:%S")), ("schema", schema)])
    con.commit()
    con.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
    con.commit()
    try: con.execute("INSERT INTO docs_fts(docs_fts) VALUES('optimize')")
    except sqlite3.OperationalError: pass
    con.commit()
    con.execute("VACUUM")
    con.close()
    h = file_sha256(tmp)
    shp_tmp = final.with_name(final.name + ".sha256.tmp")
    shp_tmp.write_text(f"{h}  {final.name}\n", encoding="utf-8")
    os.replace(tmp, final)
    os.replace(shp_tmp, final.with_name(final.name + ".sha256"))
    return h

def main():
    t0 = time.perf_counter()
    ap = argparse.ArgumentParser(); ap.add_argument("--source-dir", "--old-notes", dest="source_dir", default=str(DEFAULT_OLD_NOTES)); args = ap.parse_args()
    old_notes = Path(args.source_dir)
    CORPORA.mkdir(parents=True, exist_ok=True)
    if not old_notes.exists():
        print(f"[packs] old notes dir not found: {old_notes}", file=sys.stderr); sys.exit(1)
    b_final = CORPORA / "bili.sqlite"; l_final = CORPORA / "legacy-v1.sqlite"
    b_con, b_tmp, b_src = open_tmp(b_final, "E:\\knowledge-base\\notes\\bili-*.md (legacy v1, read-only)")
    l_con, l_tmp, l_src = open_tmp(l_final, "E:\\knowledge-base\\notes non-bili *.md (legacy v1, read-only)")
    b_batch = []; l_batch = []; nb = nl = 0
    scan_t = time.perf_counter(); scanned = 0
    for ent in os.scandir(old_notes):
        if not ent.is_file() or not ent.name.endswith(".md"):
            continue
        p = Path(ent.path); scanned += 1
        did, title, body, updated = parse_text(p)
        row = (did, title, body, updated, "notes/" + ent.name)
        if ent.name.startswith("bili-"):
            b_batch.append(row)
            if len(b_batch) >= 500: nb += flush(b_con, b_batch)
        else:
            l_batch.append(row)
            if len(l_batch) >= 500: nl += flush(l_con, l_batch)
    nb += flush(b_con, b_batch); nl += flush(l_con, l_batch)
    print(f"[packs] scanned={scanned} bili={nb} legacy={nl} in {time.perf_counter()-scan_t:.1f}s")
    hb = finalize(b_con, b_tmp, b_final, b_src, nb, "docs+fts5-trigram-external-column-v2")
    print(f"[packs] bili.sqlite docs={nb} size={b_final.stat().st_size/1048576:.1f}MB sha256={hb[:16]}…")
    hl = finalize(l_con, l_tmp, l_final, l_src, nl, "docs+fts5-trigram-external-column-v2")
    print(f"[packs] legacy-v1.sqlite docs={nl} size={l_final.stat().st_size/1048576:.1f}MB sha256={hl[:16]}…")
    print(f"[packs] done in {time.perf_counter()-t0:.1f}s")

if __name__ == "__main__":
    main()