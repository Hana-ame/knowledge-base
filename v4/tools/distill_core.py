#!/usr/bin/env python3
# @kb
# cmd: distill-core
# purpose: 从旧库 notes/ 确定性蒸馏 400 篇核心笔记为 KB v4 节点（legacy 治理类置 archived），并把旧相对链接转成 [[k_...]] 或 legacy://
# inputs: 可选 --old-notes <dir>（默认自动探测 <KB上级>/notes 或 <KB上上级>/notes）、--apply（默认 dry-run，仅当显式 --apply 才写盘/删除旧蒸馏产出）
# side_effects: --apply 时仅替换 .cache/distill-report.json 记录过的旧蒸馏节点并写新节点、更新 .cache/distill-report.json；绝不删除未记录的人工/Agent 节点
# verified: 2026-12-25
"""Distill 400 legacy notes into KB v4 nodes (deterministic, stdlib only)."""
from __future__ import annotations
import argparse, collections, hashlib, json, os, re, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
KB_ROOT = HERE.parent
def _default_old_notes():
    for cand in (KB_ROOT.parent / "notes", KB_ROOT.parent.parent / "notes"):
        if cand.exists(): return cand
    return KB_ROOT.parent / "notes"

DEFAULT_OLD_NOTES = _default_old_notes()
QUOTA = collections.OrderedDict([
    ("pit", 110), ("path", 110), ("discipline", 40), ("lesson", 22), ("method", 22),
    ("decision", 1), ("facts", 45), ("ci", 15), ("agent", 8), ("dsh", 8),
    ("tool", 5), ("kb", 5), ("ref", 5), ("proj", 4),
])
PREFIX_TO_BUCKET = {
    "path": "runbooks", "method": "runbooks",
    "pit": "pitfalls", "lesson": "pitfalls", "ci": "pitfalls",
    "discipline": "decisions", "decision": "decisions",
    "facts": "facts", "agent": "facts", "dsh": "facts", "tool": "facts",
    "kb": "facts", "ref": "facts", "proj": "facts",
}

def parse_old(path: Path):
    text = path.read_text(encoding="utf-8", errors="replace")
    meta = {}
    body = text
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
                    meta[k.strip()] = v.strip()
            body = "\n".join(lines[end + 1:]).lstrip("\n")
    old_id = qstrip(meta.get("id")) or path.stem
    title = qstrip(meta.get("title"))
    if not title:
        m = re.search(r"^#\s+(.+)$", body, re.M)
        title = m.group(1).strip() if m else path.stem
    updated = qstrip(meta.get("updated"))
    tags_raw = meta.get("tags", "")
    if tags_raw.startswith("["):
        tags = [qstrip(x) for x in tags_raw.strip("[]").split(",") if qstrip(x)]
    else:
        tags = [t.strip() for t in tags_raw.replace(",", " ").split() if t.strip()]
    review = meta.get("review", "")
    m = re.match(r"^\s*\[\s*(\d+)", review)
    lvl = int(m.group(1)) if m else 0
    if lvl >= 5: evidence = "E3"
    elif lvl == 3 or "verified" in review or "人工审阅" in review: evidence = "E2"
    else: evidence = "E1"
    drop = {"path", "pitfall", "pit", "pitfalls", "discipline", "facts", "decision", "decisions", "runbook", "runbooks"}
    tags = [t for t in tags if str(t).lower() not in drop][:3]
    return {"old_id": old_id, "title": title, "body": body, "updated": updated, "tags": tags, "evidence": evidence, "path": path}

def qstrip(v):
    if v is None: return ""
    v = str(v).strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'": return v[1:-1]
    return v

def slug_of(old_id):
    s = re.sub(r"^(pit|path|discipline|lesson|method|decision|facts|ci|agent|dsh|tool|kb|ref|proj)-", "", old_id)
    s = re.sub(r"[^A-Za-z0-9_-]+", "-", s).strip("-").lower()
    if not s: s = hashlib.sha1(old_id.encode()).hexdigest()[:8]
    return s[:52].strip("-")

def new_id(old_id):
    return "k_" + hashlib.sha1(("kbv4:" + old_id).encode("utf-8")).hexdigest()[:10]

def convert_links(body: str, id_map: dict):
    # old-style [[oldid]] first
    def repl_wiki(m):
        raw = m.group(1).strip(); label = m.group(2).strip() if m.group(2) else raw
        if raw.startswith("k_"): return m.group(0)
        target = raw.split("#")[0].strip().replace(".md", "")
        base = target.split("/")[-1]
        if base in id_map: return f"[[{id_map[base]}|{label}]]"
        return f"[{label}](legacy://{base})"
    body = re.sub(r"\[\[([^\]|#]+)(?:\|([^\]]+))?\]\]", repl_wiki, body)
    # markdown links; skip images
    def repl_md(m):
        label, target = m.group(1), m.group(2).strip()
        if target.startswith(("http://", "https://", "mailto:", "#", "legacy://", "corpus://")):
            return m.group(0)
        t = target.split("#")[0].strip()
        if t.endswith(".md"):
            base = t.replace("\\", "/").split("/")[-1][:-3]
            if base in id_map:
                return f"[[{id_map[base]}|{label}]]"
            return f"[{label}](legacy://{base})"
        if t.startswith(("http:", "https:")):
            return m.group(0)
        return label + "（旧库文件：" + t + "）"
    body = re.sub(r"(?<!!)\[([^\]\n]+)\]\(([^)\n]+)\)", repl_md, body)
    # leftover bare relative image refs like ![](../shots/x.png) -> alt text
    body = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", lambda m: f"[图：{m.group(1) or '旧库截图'}（旧库 {m.group(2)}）]", body)
    return body

def main():
    t0 = time.perf_counter()
    ap = argparse.ArgumentParser(); ap.add_argument("--old-notes", default=str(DEFAULT_OLD_NOTES)); ap.add_argument("--apply", action="store_true"); args = ap.parse_args()
    old_notes = Path(args.old_notes)
    if not old_notes.exists():
        print(f"[distill] old notes dir not found: {old_notes}", file=sys.stderr); sys.exit(1)
    by_prefix = collections.defaultdict(list)
    for ent in os.scandir(old_notes):
        if not ent.is_file() or not ent.name.endswith(".md"): continue
        if ent.name.startswith("bili-"): continue
        prefix = ent.name.split("-")[0]
        if prefix not in QUOTA: continue
        p = Path(ent.path)
        try: st = p.stat()
        except OSError: continue
        by_prefix[prefix].append((p, st.st_mtime_ns, prefix))
    chosen = []
    for prefix, n in QUOTA.items():
        items = sorted(by_prefix.get(prefix, []), key=lambda x: (-x[1], x[0].name))
        # prefer reviewed/verified (review line contains verified) then newest
        def score(it):
            try: head = it[0].read_text(encoding="utf-8", errors="replace")[:1200]
            except OSError: head = ""
            return (0 if "review:" in head and "verified" in head else 1, -it[1], it[0].name)
        items.sort(key=score)
        pick = items[:n]
        chosen.extend(pick)
        print(f"  {prefix}: available={len(items)} picked={len(pick)}")
    print(f"[distill] selected {len(chosen)} notes; reading…")
    parsed = []
    for p, _, _ in chosen:
        d = parse_old(p); d["prefix"] = p.name.split("-")[0]; parsed.append(d)
    id_map = {d["old_id"]: new_id(d["old_id"]) for d in parsed}
    if not args.apply:
        print(f"[distill] dry-run: selected {len(parsed)} notes; nothing written. Rerun with --apply to rewrite distilled nodes (only paths recorded in .cache/distill-report.json are replaced).")
        return
    # remove only files generated by previous distill runs (never hand/agent-authored nodes)
    prev_paths = set()
    old_report = KB_ROOT / ".cache" / "distill-report.json"
    if old_report.exists():
        try:
            for w in json.loads(old_report.read_text(encoding="utf-8")).get("written", []):
                prev_paths.add(w.get("path"))
        except Exception: pass
    for b in ("facts", "runbooks", "pitfalls", "decisions"):
        d = KB_ROOT / "kb" / b
        d.mkdir(parents=True, exist_ok=True)
        if prev_paths:
            for oldf in d.glob("k_*.md"):
                if oldf.relative_to(KB_ROOT).as_posix() in prev_paths:
                    oldf.unlink()
    counts = collections.Counter(); written = []; archived_legacy = 0
    LEGACY_GOV_RE = re.compile(r"(indexes/|unfiled|INDEX\.md|kb-verify\.mjs|check-index-paths\.mjs|check-related-paths\.mjs|check-inline-paths\.mjs)", re.I)
    for d in parsed:
        bucket = PREFIX_TO_BUCKET[d["prefix"]]
        nid = id_map[d["old_id"]]
        body = convert_links(d["body"], id_map).strip() + "\n"
        is_legacy_gov = bool(LEGACY_GOV_RE.search(d["title"] + "\n" + body))
        state = "archived" if is_legacy_gov else "active"
        if is_legacy_gov:
            archived_legacy += 1
            body = "> ⚠️ v4 治理提示：本节点蒸馏自旧库 v1，正文涉及已废弃的 indexes/、unfiled 或旧门禁流程；仅作历史参考，不作为现行操作规则。\n\n" + body
        updated = d["updated"] or "2026-12-25"
        m = re.match(r"^\d{4}-\d{2}-\d{2}", updated)
        if not m: updated = "2026-12-25"
        else: updated = m.group(0)
        lines = ["---", f"id: {nid}", f"title: {json.dumps(d['title'], ensure_ascii=False)}", f"evidence: {d['evidence']}", f"state: {state}", f"updated: {updated}"]
        if d["tags"]: lines.append(f"tags: {json.dumps(d['tags'], ensure_ascii=False)}")
        lines.append(f"source: {json.dumps('legacy://' + d['old_id'], ensure_ascii=False)}")
        lines.append("---")
        out = "\n".join(lines) + "\n\n" + body
        fp = KB_ROOT / "kb" / bucket / f"{nid}-{slug_of(d['old_id'])}.md"
        fp.write_text(out, encoding="utf-8", newline="\n")
        counts[bucket] += 1
        written.append({"new_id": nid, "old_id": d["old_id"], "bucket": bucket, "path": fp.relative_to(KB_ROOT).as_posix(), "evidence": d["evidence"], "state": state, "title": d["title"]})
    report = {"selected": len(written), "archived_legacy_governance": archived_legacy, "buckets": dict(counts), "quota": dict(QUOTA), "written": written}
    cache = KB_ROOT / ".cache"; cache.mkdir(exist_ok=True)
    (cache / "distill-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[distill] wrote {len(written)} nodes {dict(counts)} archived_legacy={archived_legacy} in {time.perf_counter()-t0:.1f}s")

if __name__ == "__main__":
    main()