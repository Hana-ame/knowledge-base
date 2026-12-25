#!/usr/bin/env python3
# @kb
# cmd: redteam-audit
# purpose: 对 KB v4 的检索排序、短词召回、JSON输出、写入隔离、链接一致性、WAL/体积与并发安全做红队回归检查
# inputs: 无参数（仅使用本库 .cache/redteam-tmp 并自动清理，不修改正式节点）
# side_effects: 读 kb/ 与 .cache/index.sqlite；临时写 .cache/redteam-tmp 后删除
# verified: 2026-12-25
"""KB v4 engineering red-team regression suite (stdlib only)."""
from __future__ import annotations
import json, os, shutil, sqlite3, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KB_PY = ROOT / "tools" / "kb.py"
sys.path.insert(0, str(ROOT / "tools"))
import kb  # noqa: E402

RESULTS = []

def record(sev: str, name: str, ok: bool, detail: str):
    RESULTS.append((sev, name, ok, detail))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}][{sev}] {name}: {detail}")

def run_kb(*args):
    return subprocess.run([sys.executable, str(KB_PY), *args], cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace")

def main():
    con = kb.sync(quiet=True)

    # 1. P0: evidence 不应压过明显更相关的 bm25
    q1 = "Android 下载目录改成私有目录为什么找不到文件"
    r1 = kb.search_kb(con, q1, limit=5)
    top_ok = bool(r1) and r1[0]["id"] == "k_e33253f6ac"
    record("P0", "bm25_beats_evidence_noise", top_ok,
           f"top1={r1[0]['id']}({r1[0]['evidence']}) {r1[0]['title'][:40]}" if r1 else "no results")

    # 2. P0: 混排短词不丢词
    q2 = "项目里 K3 禁用"
    r2 = kb.search_kb(con, q2, limit=5)
    hit_k3 = any("K3" in x["title"] or "kimi-k3" in x["title"] for x in r2)
    record("P0", "mixed_short_token_recall", hit_k3,
           f"top1={r2[0]['id'] if r2 else None} top3={[x['id'] for x in r2[:3]]}")

    # 3. P0: kb q --json 必须始终输出合法 JSON
    proc = run_kb("q", "纪律", "--json", "--max-chars", "4000")
    try:
        parsed = json.loads(proc.stdout)
        json_ok = isinstance(parsed, list)
        j_detail = f"valid list len={len(parsed)} chars={len(proc.stdout)}"
    except Exception as e:
        json_ok = False
        j_detail = f"broken JSON len={len(proc.stdout)} err={e}"
    record("P0", "json_output_valid", json_ok, j_detail)

    # 4. P0: archived 节点不应出现在默认 search_kb 中
    src_sql = Path(KB_PY).read_text(encoding="utf-8")
    arch_guarded = ("state = 'active'" in src_sql) or ("state != 'archived'" in src_sql)
    record("P0", "archived_excluded_by_default", arch_guarded,
           "search_kb WHERE excludes archived" if arch_guarded else "search_kb only checks state != 'draft'")

    # 5. P0: distill_core 不可无条件清空所有 k_*.md，且默认 dry-run
    dc_src = (ROOT / "tools" / "distill_core.py").read_text(encoding="utf-8")
    safe_distill = ("prev_paths" in dc_src and '"--apply"' in dc_src and "d.glob(\"k_*.md\").unlink" not in dc_src)
    record("P0", "distill_core_safe_reentry", safe_distill,
           "report-scoped delete + dry-run default + --apply gate" if safe_distill else "unsafe distill re-entry")

    # 6. P0: author=agent 不能直接写 active / E2+（无 --force）
    guard_src = "author=agent" in src_sql and "restricted" in src_sql
    record("P0", "agent_cannot_self_promote", guard_src, "cmd_put guards author=agent" if guard_src else "no agent guard")

    # 7. P1: sync() 与 check() 的 links 抽取口径一致
    code_link_drift = 0
    for p in kb.iter_md():
        txt = p.read_text(encoding="utf-8", errors="replace")
        raw_l = set(kb.LINK_RE.findall(txt))
        plain_l = set(kb.LINK_RE.findall(kb.strip_code(kb.parse_frontmatter(txt)[1])))
        if raw_l - plain_l:
            code_link_drift += 1
    sync_strips = "strip_code" in src_sql.split("def sync", 1)[1].split("def ", 1)[0]
    record("P1", "links_strip_code_consistent", sync_strips or code_link_drift == 0,
           f"sync_uses_strip_code={sync_strips}, files_with_code_links={code_link_drift}")

    # 8. P1: index.sqlite 膨胀比与 WAL 模式
    db_size = kb.db_path().stat().st_size
    md_size = sum(p.stat().st_size for p in kb.iter_md())
    ratio = db_size / max(md_size, 1)
    jm = con.execute("PRAGMA journal_mode").fetchone()[0]
    record("P1", "sqlite_wal_and_bloat", (jm.lower() == "wal" and ratio < 4.5),
           f"journal_mode={jm}, db={db_size/1024:.0f}KB / md={md_size/1024:.0f}KB ({ratio:.1f}x)")

    # 9. P1: slugify 非法/纯符号标题不发生静态碰撞
    s1, s2 = kb.slugify("!!!"), kb.slugify("???")
    record("P1", "slugify_no_empty_hash_collision", s1 != s2, f"slug('!!!')={s1}, slug('???')={s2}")

    # 10. P1: @kb 契约解析不被普通字符串误触发
    tmp_dir = ROOT / ".cache" / "redteam-tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        fake = tmp_dir / "fake_tool.py"
        fake.write_text("#!/usr/bin/env python3\nx = 'hello @kb'\n# cmd: fake\n", encoding="utf-8")
        c = kb.parse_tool_contract(fake)
        record("P1", "at_kb_parser_strict", c is None, f"parsed={c}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # 11. P1: Windows 并发 kb q 不报 database is locked
    import concurrent.futures
    def one_q(i): return run_kb("q", "知识库 索引", "--top", "2").returncode
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        rcs = list(ex.map(one_q, range(4)))
    record("P1", "concurrent_q_no_lock", all(rc == 0 for rc in rcs), f"rcs={rcs}")

    # 12. P1: kb get 原生支持 legacy:// URI 前缀，直接读语料包全文
    lp = sqlite3.connect(str(ROOT / "corpora" / "legacy-v1.sqlite"))
    old_id = lp.execute("SELECT id FROM docs LIMIT 1").fetchone()[0]
    lp.close()
    gp = run_kb("get", "legacy://" + old_id, "--max-chars", "20000")
    uri_ok = gp.returncode == 0 and len(gp.stdout) > 100 and "not found" not in gp.stderr
    record("P1", "get_legacy_uri_supported", uri_ok,
           f"legacy://{old_id} rc={gp.returncode} chars={len(gp.stdout)}")

    # 13. P1: core 无命中打印降级提示；显式 --fallback 补查旧库并标 [冻结旧库]
    np = run_kb("q", "zzzqqqxyz987")
    hint_ok = np.returncode == 0 and "(no results)" in np.stdout and "--scope legacy" in np.stdout
    fp = run_kb("q", "grid-skeleton-out", "--fallback", "--top", "2")
    fb_ok = fp.returncode == 0 and "[冻结旧库]" in fp.stdout
    record("P1", "nohit_hint_and_fallback", hint_ok and fb_ok,
           f"hint={hint_ok} fallback={fb_ok}")

    # 14. P1: 含下划线检索词（NO_PROXY）的自然中文问句必须命中核心节点
    nq = run_kb("q", "NO_PROXY 双冒号 无效端口", "--top", "3")
    nq_ok = nq.returncode == 0 and "k_120e0f50a8" in nq.stdout
    record("P1", "underscore_token_like_fallback", nq_ok,
           f"rc={nq.returncode} has_k120={('k_120e0f50a8' in nq.stdout)} head={nq.stdout[:60].replace(chr(10),' ')}")

    # 15-17. P0: review approval gates (isolated temp root, never touch real nodes)
    tmp_root = ROOT / ".cache" / "redteam-tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    try:
        (tmp_root / "tools").mkdir(parents=True, exist_ok=True)
        (tmp_root / "kb" / "facts").mkdir(parents=True, exist_ok=True)
        (tmp_root / "kb" / "runbooks").mkdir(parents=True, exist_ok=True)
        shutil.copy2(KB_PY, tmp_root / "tools" / "kb.py")
        def run_tmp_kb(*args):
            return subprocess.run([sys.executable, str(tmp_root / "tools" / "kb.py"), *args], cwd=str(tmp_root), capture_output=True, text=True, encoding="utf-8", errors="replace")
        p1 = run_tmp_kb("put", "--bucket", "facts", "--title", "redteam e0 gate", "--body", "body", "--author", "agent", "--tags", "a,b,c")
        id1 = json.loads(p1.stdout.strip().splitlines()[-1])["id"] if p1.returncode == 0 else ""
        r_noev = run_tmp_kb("review", "--approve", id1)
        e0_rejected = r_noev.returncode == 2 and "--evidence" in (r_noev.stderr or "")
        record("P0", "review_rejects_e0_without_evidence", e0_rejected,
               f"put_rc={p1.returncode} review_rc={r_noev.returncode} stderr={r_noev.stderr.strip()[:80]}")
        r_node_human = run_tmp_kb("review", "--approve", id1, "--evidence", "E1", "--reviewed-by", "human")
        r_node_gemini = run_tmp_kb("review", "--approve", id1, "--evidence", "E1", "--reviewed-by", "human+gemini")
        node_text = next((tmp_root / "kb" / "facts").glob(id1 + "-*.md")).read_text(encoding="utf-8") if id1 else ""
        reviewed_ok = r_node_gemini.returncode == 0 and "reviewed_by" in node_text and "reviewed_at" in node_text and "state: active" in node_text
        record("P0", "review_requires_human_gemini", r_node_human.returncode == 2 and reviewed_ok,
               f"human_only_rc={r_node_human.returncode} human_gemini_rc={r_node_gemini.returncode}")
        p2 = run_tmp_kb("put", "--bucket", "runbooks", "--title", "redteam runbook gate", "--body", "body", "--author", "agent", "--tags", "a,b,c")
        id2 = json.loads(p2.stdout.strip().splitlines()[-1])["id"] if p2.returncode == 0 else ""
        r_rb_e1 = run_tmp_kb("review", "--approve", id2, "--evidence", "E1", "--reviewed-by", "human+gemini")
        runbook_e1_rejected = r_rb_e1.returncode == 2 and "E2" in (r_rb_e1.stderr or "")
        record("P0", "review_rejects_runbook_e1", runbook_e1_rejected,
               f"put_rc={p2.returncode} review_rc={r_rb_e1.returncode} stderr={r_rb_e1.stderr.strip()[:80]}")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    # 18. 延迟基线打印
    t0 = time.perf_counter()
    run_kb("q", "权限")
    warm_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[bench] warm `kb q` subprocess = {warm_ms:.0f} ms")

    fails = [x for x in RESULTS if not x[2]]
    p0_fails = [x for x in fails if x[0] == "P0"]
    print(f"[summary] total={len(RESULTS)} pass={len(RESULTS)-len(fails)} fail={len(fails)} (P0_fail={len(p0_fails)})")
    if fails:
        sys.exit(1)

if __name__ == "__main__":
    main()