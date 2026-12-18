"""生成单文件离线后台看板 reports/index.html，聚合用例资产、运行结果、UI 现场证据与门禁状态。"""
from __future__ import annotations

import base64
from datetime import datetime
import json
import os
from pathlib import Path
import re
from typing import Any
import webbrowser

from caseflow import __version__, analyze, export, guard
from caseflow.config import ConfigError, config, project_root, setting

MAX_SINGLE_PNG_BYTES = 1_500_000
MAX_TOTAL_PNG_BYTES = 8_000_000
MAX_EMBED_CLUSTERS = 10
MAX_AI_PACK_CLUSTERS = 10
MAX_AI_PACK_LOG_CHARS = 1200

_CURL_RE = re.compile(r"(?:^|\n)(?:\[复现\]\s*|E\s+\[复现\]\s*)(curl\s+[^\n]+)")
_TEMPLATE_PATH = Path(__file__).resolve().parent / "assets" / "report_template.html"


def _safe_setting(*keys: str) -> str:
    try:
        val = setting(*keys)
        return analyze._redact_text(str(val)) if val else ""
    except ConfigError:
        node: Any = config()
        for k in keys:
            if not isinstance(node, dict):
                return ""
            node = node.get(k)
        return analyze._redact_text(str(node)) if node else ""


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _clean_md_inline(text: str) -> str:
    return text.replace("`", "").strip()


def _extract_path_tokens(raw_url: str) -> list[str]:
    tokens: list[str] = []
    cleaned = raw_url.strip().strip("`").split(":")[0].rstrip("*").strip("/")
    for seg in cleaned.split("/"):
        seg = seg.strip().lower()
        if not seg or seg in ("api", "v1", "v2", "v3"):
            continue
        tokens.append(seg)
        if seg.endswith("s") and len(seg) > 3:
            tokens.append(seg[:-1])
    return tokens


def _parse_project_map(root: Path) -> tuple[str, list[dict[str, Any]], dict[str, str]]:
    """解析 PROJECT_MAP.md 中的系统名称、业务模块划分与上下游依赖备注。"""
    pm = root / "PROJECT_MAP.md"
    if not pm.is_file():
        return root.name, [], {}
    text = pm.read_text(encoding="utf-8", errors="replace")
    proj_name = root.name
    m_name = re.search(r"名称\s*/\s*地址[：:]\s*([^\n—(（]+)", text)
    if m_name and "待填" not in m_name.group(1):
        proj_name = _clean_md_inline(m_name.group(1))

    modules: list[dict[str, Any]] = []
    deps: dict[str, str] = {}
    section = ""
    headers: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            section = line[3:].strip()
            headers = []
            continue
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if all(set(c) <= {"-", ":"} for c in cells if c):
            continue
        if not headers:
            headers = cells
            continue
        if not cells or all(not c or "待填" in c for c in cells):
            continue
        row = {headers[i]: (cells[i] if i < len(cells) else "") for i in range(len(headers))}
        if "业务模块" in section and row.get("模块"):
            name = _clean_md_inline(row["模块"])
            pages: list[str] = []
            tokens: list[str] = []
            for p in re.split(r"[,，、\s]+", row.get("页面 URL", "")):
                p_clean = p.strip().strip("`").split(":")[0].rstrip("*")
                if not p_clean or p_clean in ("—", "-"):
                    continue
                pages.append(p_clean)
                tokens.extend(_extract_path_tokens(p_clean))
            apis: list[str] = []
            for a in re.split(r"[,，、]+", row.get("接口前缀", "")):
                token = a.strip().strip("`")
                if not token or token in ("—", "-"):
                    continue
                for part in token.split():
                    if part.startswith("/"):
                        apis.append(part.rstrip("*"))
                        tokens.extend(_extract_path_tokens(part))
            # 补充常见中英文业务词关联，提升跨项目匹配率
            mod_text = name + " " + row.get("职责", "")
            for zh, en_list in (
                ("认证", ["auth", "login", "register", "totp"]),
                ("登录", ["auth", "login"]),
                ("商品", ["product", "brand", "category", "catalog"]),
                ("购物", ["cart"]),
                ("结算", ["checkout", "payment", "order"]),
                ("下单", ["checkout", "order"]),
                ("收藏", ["favorite"]),
                ("订单", ["invoice", "order"]),
                ("留言", ["contact", "message"]),
                ("管理", ["admin", "report"]),
                ("环境", ["infra", "health", "status"]),
            ):
                if zh in mod_text:
                    tokens.extend(en_list)
            dedup_tokens = list(dict.fromkeys(tokens))
            modules.append({"name": name, "pages": pages, "apis": apis, "tokens": dedup_tokens, "priority": row.get("优先级", "")})
        elif "依赖矩阵" in section and row.get("下游模块"):
            dep_key = _clean_md_inline(row["下游模块"])
            dep_val = _clean_md_inline(row.get("需要的状态 / 数据契约", "") or row.get("依赖上游", ""))
            deps[dep_key] = dep_val
    return proj_name, modules, deps


def _infer_module(row: dict[str, str], pm_modules: list[dict[str, Any]]) -> str:
    target = row.get("请求 / 函数", "")
    file_path = row.get("文件", "").replace("\\", "/")
    title = row.get("标题", "")
    haystack = f"{file_path} {target} {title}".lower()

    # 1. 优先精确匹配 API 路径前缀（最长前缀优先，避免 /cart 抢占 /api/orders）
    best_api_mod = ""
    best_api_len = 0
    for mod in pm_modules:
        for prefix in mod["apis"]:
            if prefix and prefix in target and len(prefix) > best_api_len:
                best_api_mod = mod["name"]
                best_api_len = len(prefix)
    if best_api_mod:
        return best_api_mod

    # 2. 匹配文件/函数/标题词根（优先匹配文件名 stem，避免用例标题中泛词干扰）
    file_stem = Path(file_path).stem.lower()
    best_mod = ""
    best_score = 0
    for mod in pm_modules:
        score = 0
        for tok in mod.get("tokens", []):
            if tok in file_stem:
                score += 3
            elif tok in target.lower():
                score += 2
            elif tok in haystack:
                score += 1
        if score > best_score:
            best_score = score
            best_mod = mod["name"]
    if best_mod:
        return best_mod

    stem = Path(file_path).stem
    if stem.startswith("test_"):
        stem = stem[5:]
    for suffix in ("_ui", "_api", "_data", "_flow"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    return stem or "默认模块"


def _match_run_record(row: dict[str, str], run_tests: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not run_tests:
        return None
    cid = row.get("编号", "")
    rel_file = row.get("文件", "").replace("\\", "/")
    target = row.get("请求 / 函数", "")

    if rel_file.startswith("data/") and cid and cid != "-":
        needle_a = f"[{cid} "
        needle_b = f"[{cid}]"
        for t in run_tests:
            nid = t.get("nodeid", "")
            if needle_a in nid or needle_b in nid:
                return t
        return None

    for t in run_tests:
        nid = t.get("nodeid", "").replace("\\", "/")
        fpart, _, func_part = nid.partition("::")
        if (fpart == rel_file or fpart.endswith("/" + rel_file)) and func_part:
            clean_func = func_part.replace("::", ".").split("[")[0]
            if clean_func == target:
                return t
    return None


def _match_weak_mutants(row: dict[str, str], weak_cases: dict[str, list[str]]) -> list[str]:
    if not weak_cases:
        return []
    cid = row.get("编号", "")
    rel_file = row.get("文件", "").replace("\\", "/")
    target = row.get("请求 / 函数", "")

    if rel_file.startswith("data/") and cid and cid != "-":
        for k, ms in weak_cases.items():
            if f"[{cid} " in k or f"[{cid}]" in k:
                return list(ms)
        return []

    mod_prefix = rel_file.removesuffix(".py").replace("/", ".")
    expected = f"{mod_prefix}.{target}"
    for k, ms in weak_cases.items():
        if k.split("[")[0] == expected:
            return list(ms)
    return []


def _extract_curl(text: str) -> str:
    m = _CURL_RE.search(text or "")
    return analyze._redact_text(m.group(1).strip()) if m else ""


def _resolve_png_src(
    root: Path,
    out_dir: Path,
    rel_png: str,
    *,
    embed: bool,
    budget_state: dict[str, int],
) -> tuple[str, bool]:
    if not rel_png:
        return "", False
    root_res = root.resolve()
    p = (root_res / rel_png).resolve()
    if not p.is_relative_to(root_res) or not p.is_file():
        return "", False
    size = p.stat().st_size
    if (
        embed
        and budget_state["count"] < MAX_EMBED_CLUSTERS
        and size <= MAX_SINGLE_PNG_BYTES
        and budget_state["bytes"] + size <= MAX_TOTAL_PNG_BYTES
    ):
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        budget_state["count"] += 1
        budget_state["bytes"] += size
        return f"data:image/png;base64,{b64}", True
    rel = os.path.relpath(p, out_dir.resolve()).replace("\\", "/")
    return rel, False


def _diagnosis_hint(ui_diags: list[dict[str, Any]], curl: str) -> str:
    if ui_diags:
        has_req = any(d.get("failed_requests") for d in ui_diags)
        has_con = any(d.get("console_errors") for d in ui_diags)
        if has_req:
            return "页面操作后捕获到 HTTP ≥ 400 后端失败请求，优先排查后端接口或前置造数，严禁修改 PO 定位器或放宽断言。"
        if has_con:
            return "未见接口错误但捕获到前端控制台报错，优先排查前端页面脚本异常。"
        return "未捕获失败接口与前端报错，优先检查 PO 定位器、前置状态或页面等待时机。"
    if curl:
        return "已附带脱敏复现 curl 命令，可直接复制复现并比对预期/实际响应，严禁为凑绿灯删改断言。"
    return "请结合精简堆栈与本地源码定位根因（环境 / 被测系统疑似 Bug / 测试脚本数据），严禁擅自放宽断言。"


def _compact_ai_log(text: str, limit: int = MAX_AI_PACK_LOG_CHARS) -> str:
    if len(text) <= limit:
        return text
    half = max(120, (limit - 60) // 2)
    return f"{text[:half]}\n...（AI 摘要包已裁剪中间 {len(text) - half * 2} 字符，完整日志见看板面板）...\n{text[-half:]}"


def _build_clusters_from_run(
    root: Path,
    out_dir: Path,
    run_snap: dict[str, Any],
    *,
    embed_images: bool,
) -> tuple[list[dict[str, Any]], str]:
    failed_recs = [t for t in run_snap.get("tests", []) if t.get("status") in ("failed", "error")]
    if not failed_recs:
        return [], ""

    items: list[analyze.FailureItem] = []
    rec_by_name: dict[str, dict[str, Any]] = {}
    for rec in failed_recs:
        nid = rec.get("nodeid", "")
        tb = rec.get("traceback", "") or rec.get("message", "")
        items.append(
            analyze.FailureItem(
                name=nid,
                kind="error" if rec.get("status") == "error" else "failure",
                message=rec.get("message", ""),
                body=tb,
                source_hint=analyze._extract_source_hint(tb or nid),
            )
        )
        rec_by_name[nid] = rec

    clusters = analyze.cluster_failures(items)
    budget = {"count": 0, "bytes": 0}
    out_clusters: list[dict[str, Any]] = []
    md_lines = [
        "# caseflow 失败诊断摘要包",
        f"- 运行时间：{run_snap.get('generated_at', '-')}（总耗时 {run_snap.get('duration_s', 0)}s）",
        f"- 失败聚类数：{len(clusters)} 簇（共 {len(failed_recs)} 条失败/错误用例）",
        "",
    ]
    if len(clusters) > MAX_AI_PACK_CLUSTERS:
        md_lines += [f"> 注：AI 诊断包仅展开影响面 Top {MAX_AI_PACK_CLUSTERS} 簇详情，其余 {len(clusters) - MAX_AI_PACK_CLUSTERS} 簇见看板页面。", ""]

    for idx, c in enumerate(clusters, start=1):
        rep = c.items[0]
        rep_rec = rec_by_name.get(rep.name, {})
        ui_diags_out: list[dict[str, Any]] = []
        for it in c.items:
            raw_diags = rec_by_name.get(it.name, {}).get("ui_diags", [])
            if not raw_diags:
                continue
            for d in raw_diags:
                src, embedded = _resolve_png_src(
                    root, out_dir, d.get("png", ""), embed=embed_images, budget_state=budget
                )
                ui_diags_out.append({
                    "tag": analyze._redact_text(d.get("tag", "")),
                    "url": analyze._redact_text(d.get("url", "")),
                    "png_src": src,
                    "png_embedded": embedded,
                    "failed_requests": [analyze._redact_text(x) for x in d.get("failed_requests", [])],
                    "console_errors": [analyze._redact_text(x) for x in d.get("console_errors", [])],
                })
            break

        stack = analyze._redact_text(analyze.compact_stack(rep.body))
        curl = _extract_curl(rep_rec.get("traceback", "") or rep.body)
        captured_log = ""
        for it in c.items:
            raw_cap = rec_by_name.get(it.name, {}).get("captured_log", "")
            if raw_cap:
                captured_log = analyze._redact_text(raw_cap)
                break
        src_data = analyze.read_local_source_data(rep.source_hint)
        loc = f"{src_data['path']}:{src_data['line']}" if src_data else (f"{rep.source_hint[0]}:{rep.source_hint[1]}" if rep.source_hint else rep.name.split("::")[0])
        title = rep.message or rep.name
        hint = _diagnosis_hint(ui_diags_out, curl)

        out_clusters.append({
            "fingerprint": c.fingerprint,
            "signature": analyze._redact_text(c.signature),
            "title": analyze._redact_text(title),
            "location": loc,
            "count": len(c.items),
            "affected": [analyze._redact_text(x.name) for x in c.items],
            "stack": stack,
            "curl": curl,
            "captured_log": captured_log,
            "diagnosis_hint": hint,
            "hint_summary": analyze._redact_text(rep.message or loc),
            "ui_diags": ui_diags_out,
            "source_snippet": src_data,
        })

        if idx <= MAX_AI_PACK_CLUSTERS:
            md_lines += [
                f"## 簇 #{idx} [#{c.fingerprint}]（影响 {len(c.items)} 条）",
                f"- 代表用例：`{rep.name}`",
                f"- 核心报错：{analyze._redact_text(title)}",
                "```text",
                stack,
                "```",
                "",
            ]
            if curl:
                md_lines += [f"- 脱敏复现：`{curl}`", ""]
            if captured_log:
                md_lines += ["- 捕获过程日志：", "```text", _compact_ai_log(captured_log), "```", ""]

    return out_clusters, analyze._redact_text("\n".join(md_lines))


def _build_clusters_from_analyze(
    root: Path,
    out_dir: Path,
    snap: dict[str, Any],
    *,
    embed_images: bool,
) -> tuple[list[dict[str, Any]], str]:
    budget = {"count": 0, "bytes": 0}
    ui_dir = root / "reports" / "ui"
    png_files = list(ui_dir.glob("*.png")) if ui_dir.is_dir() else []
    out_clusters: list[dict[str, Any]] = []

    for c in snap.get("clusters", []):
        items = c.get("items") or []
        rep = items[0] if items else {}
        rep_name = rep.get("name", c.get("signature", "未知失败"))
        stack = analyze._redact_text(c.get("stack", ""))
        curl = _extract_curl(stack)
        src_data = c.get("source")
        loc = f"{src_data['path']}:{src_data['line']}" if src_data else rep_name.split("::")[0]

        ui_diags_out: list[dict[str, Any]] = []
        short = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", rep_name.split("::")[-1].split("[")[0]).strip("_")
        if short and png_files:
            for png in png_files:
                if short in png.name:
                    src, embedded = _resolve_png_src(
                        root, out_dir, png.relative_to(root).as_posix(), embed=embed_images, budget_state=budget
                    )
                    ui_diags_out.append({
                        "url": "",
                        "png_src": src,
                        "png_embedded": embedded,
                        "failed_requests": [],
                        "console_errors": [],
                    })
                    break

        out_clusters.append({
            "fingerprint": c.get("fingerprint", "-"),
            "signature": analyze._redact_text(c.get("signature", "")),
            "title": analyze._redact_text(rep.get("message") or rep_name),
            "location": loc,
            "count": int(c.get("count", len(items) or 1)),
            "affected": [analyze._redact_text(x.get("name", "")) for x in items],
            "stack": stack,
            "curl": curl,
            "diagnosis_hint": _diagnosis_hint(ui_diags_out, curl),
            "hint_summary": analyze._redact_text(rep.get("message") or loc),
            "ui_diags": ui_diags_out,
            "source_snippet": src_data,
        })

    return out_clusters, analyze._redact_text(snap.get("markdown", ""))


def _collect_guard_status(root: Path) -> dict[str, Any]:
    code, raw_findings, err = guard.collect_findings(root, "HEAD")
    if code != 0:
        msg = (err or "").strip()
        if "not a git repository" in msg.lower() or "bad revision" in msg.lower():
            return {"status": "skip", "base": "HEAD", "findings": [], "summary": "当前目录无可用 Git 基准，已跳过断言防篡改检查"}
        return {"status": "skip", "base": "HEAD", "findings": [], "summary": analyze._redact_text(f"git diff 执行异常：{msg}")}
    findings = [analyze._redact_text(x) for x in raw_findings]
    if not findings:
        return {"status": "pass", "base": "HEAD", "findings": [], "summary": "已扫描 tests/ · pages/ · data/，无擅自删改断言、整文件删除或私加 skip"}
    return {"status": "blocked", "base": "HEAD", "findings": findings, "summary": f"检测到 {len(findings)} 处疑似弱化/绕过断言变更，请人工确认"}


def _safe_json_for_html(obj: Any) -> str:
    """转为 100% 合法的 RFC 8259 JSON 并统一转义 `<` 与行分隔符，彻底阻断 </script> 与 <!-- 注入。"""
    raw = json.dumps(obj, ensure_ascii=False)
    return raw.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _is_analyze_newer(
    run_snap: dict[str, Any] | None,
    run_path: Path,
    analyze_snap: dict[str, Any] | None,
    analyze_path: Path,
) -> bool:
    if not analyze_snap:
        return False
    if not run_snap:
        return True
    a_ts = str(analyze_snap.get("generated_at", "") or "")
    r_ts = str(run_snap.get("generated_at", "") or "")
    if a_ts != r_ts:
        return a_ts > r_ts
    try:
        return analyze_path.stat().st_mtime_ns > run_path.stat().st_mtime_ns
    except OSError:
        return False


def _format_run_summary_line(run_snap: dict[str, Any] | None) -> str:
    if not run_snap:
        return "未运行"
    s = run_snap.get("summary")
    if not isinstance(s, dict):
        return "未运行"
    return (
        f"总计 {s.get('total', 0)} | 通过 {s.get('passed', 0)} | "
        f"失败 {s.get('failed', 0)} | 错误 {s.get('errors', 0)} | "
        f"xfail {s.get('xfailed', 0)} | 跳过 {s.get('skipped', 0)}"
    )


def build_report_payload(
    root: Path,
    out_path: Path,
    *,
    log_target: str | None = None,
    latest: bool = False,
    auth: str | None = None,
    embed_images: bool = True,
) -> dict[str, Any]:
    proj_name, pm_modules, pm_deps = _parse_project_map(root)
    run_path = root / "reports" / ".caseflow" / "last_run.json"
    mutate_path = root / "reports" / ".caseflow" / "last_mutate.json"
    analyze_path = root / "reports" / ".caseflow" / "last_analyze.json"
    run_snap = _read_json(run_path)
    mutate_snap = _read_json(mutate_path)
    analyze_snap = _read_json(analyze_path)

    if log_target or latest:
        sources = analyze._collect_sources(log_target, latest=latest, auth=auth)
        parsed = analyze._parse_sources(sources)
        src_desc = "latest (--latest)" if latest else (log_target or "-")
        report_text, _ = analyze.render_report(parsed, src_desc)
        analyze_snap = analyze.build_analysis_snapshot(parsed, src_desc, report_text)

    run_tests = (run_snap or {}).get("tests", [])
    weak_cases = (mutate_snap or {}).get("weak_cases", {})
    raw_rows = export.data_rows(root) + export.code_rows(root)

    cases_out: list[dict[str, Any]] = []
    mod_stats: dict[str, dict[str, Any]] = {}
    for m in pm_modules:
        dep_note = pm_deps.get(m["name"], "")
        if not dep_note:
            for dk, dv in pm_deps.items():
                if m["name"] in dk:
                    dep_note = dv
                    break
        mod_stats[m["name"]] = {
            "name": m["name"], "api_count": 0, "ui_count": 0, "total": 0,
            "passed": 0, "failed": 0, "xfailed": 0, "weak": 0,
            "note": dep_note,
        }

    for r in raw_rows:
        mod_name = _infer_module(r, pm_modules)
        ms = mod_stats.setdefault(
            mod_name,
            {"name": mod_name, "api_count": 0, "ui_count": 0, "total": 0, "passed": 0, "failed": 0, "xfailed": 0, "weak": 0, "note": ""},
        )
        matched_run = _match_run_record(r, run_tests)
        weak_mutants = _match_weak_mutants(r, weak_cases)
        run_status = matched_run.get("status", "") if matched_run else ""
        dur = matched_run.get("duration_s") if matched_run else None

        ms["total"] += 1
        if r.get("类型") == "UI":
            ms["ui_count"] += 1
        else:
            ms["api_count"] += 1
        if run_status == "passed":
            ms["passed"] += 1
        elif run_status in ("failed", "error"):
            ms["failed"] += 1
        elif run_status == "xfailed" or "xfail" in r.get("状态", ""):
            ms["xfailed"] += 1
        if weak_mutants:
            ms["weak"] += 1

        cases_out.append({
            "id": analyze._redact_text(r.get("编号", "-")),
            "title": analyze._redact_text(r.get("标题", "")),
            "kind": r.get("类型", "接口"),
            "module": mod_name,
            "file": r.get("文件", ""),
            "target": analyze._redact_text(r.get("请求 / 函数", "")),
            "expect": analyze._redact_text(r.get("预期", "")),
            "static_status": r.get("状态", "可运行"),
            "run_status": run_status,
            "duration_s": dur,
            "weak_mutants": weak_mutants,
            "note": analyze._redact_text(r.get("备注", "")),
        })

    modules_out = [v for v in mod_stats.values() if v["total"] > 0 or v["name"] in {m["name"] for m in pm_modules}]

    clusters_out: list[dict[str, Any]] = []
    ai_pack = ""
    diag_source = "本地运行快照"

    if (log_target or latest) and analyze_snap:
        clusters_out, ai_pack = _build_clusters_from_analyze(root, out_path.parent, analyze_snap, embed_images=embed_images)
        diag_source = f"CI 日志 ({analyze_snap.get('source_desc', '-')})"
    elif _is_analyze_newer(run_snap, run_path, analyze_snap, analyze_path):
        if analyze_snap and analyze_snap.get("clusters"):
            clusters_out, ai_pack = _build_clusters_from_analyze(root, out_path.parent, analyze_snap, embed_images=embed_images)
        diag_source = f"最近 analyze ({(analyze_snap or {}).get('source_desc', '-')})"
    elif run_snap:
        if any(t.get("status") in ("failed", "error") for t in run_tests):
            clusters_out, ai_pack = _build_clusters_from_run(root, out_path.parent, run_snap, embed_images=embed_images)
        diag_source = f"pytest 运行快照 ({run_snap.get('generated_at', '-')})"

    if not ai_pack:
        ai_pack = (
            f"# caseflow 质量状态摘要（{proj_name}）\n"
            f"- 静态用例总数：{len(cases_out)} 条\n"
            f"- 最近运行：{_format_run_summary_line(run_snap)}\n"
            f"- 当前故障簇：{len(clusters_out)} 簇\n"
        )

    guard_data = _collect_guard_status(root)
    mutate_data = (
        {"available": True, **mutate_snap}
        if mutate_snap
        else {"available": False, "status": "none", "weak_cases": {}, "killed_checks": 0, "total_checks": 0, "kill_rate": 0}
    )
    run_data = (
        {"available": True, "generated_at": run_snap.get("generated_at", ""), "duration_s": run_snap.get("duration_s", 0), "summary": run_snap.get("summary", {})}
        if run_snap
        else {"available": False}
    )

    return {
        "meta": {
            "version": __version__,
            "project_name": proj_name,
            "api_base_url": _safe_setting("api", "base_url"),
            "ui_base_url": _safe_setting("ui", "base_url"),
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "ai_pack_tokens": max(1, len(ai_pack) // 2),
        },
        "run": run_data,
        "guard": guard_data,
        "mutate": mutate_data,
        "diag_source": diag_source,
        "clusters": clusters_out,
        "modules": modules_out,
        "cases": cases_out,
        "ai_pack": ai_pack,
    }


def main(
    out: str | None = None,
    *,
    log_target: str | None = None,
    latest: bool = False,
    auth: str | None = None,
    embed_images: bool = True,
    open_browser: bool = False,
) -> int:
    root = project_root()
    dest = Path(out) if out else root / "reports" / "index.html"
    if not dest.is_absolute():
        dest = root / dest

    try:
        payload = build_report_payload(
            root,
            dest,
            log_target=log_target,
            latest=latest,
            auth=auth,
            embed_images=embed_images,
        )
    except analyze.AnalyzeError as e:
        print(f"[FAIL] {e}")
        return 1

    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    html = template.replace("__CASEFLOW_REPORT_JSON__", _safe_json_for_html(payload))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(html, encoding="utf-8")

    print(
        f"report：{len(payload['cases'])} 条用例 | 故障簇 {len(payload['clusters'])} 个 "
        f"| guard={payload['guard']['status']} → {dest}"
    )
    if open_browser:
        webbrowser.open(dest.resolve().as_uri())
    return 0
