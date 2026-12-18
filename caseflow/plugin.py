"""pytest 插件：在项目 conftest.py 写 `pytest_plugins = ["caseflow.plugin"]` 启用。

提供：
- fixture `api`：匿名客户端；`api_as("admin")`：按角色取客户端（同一角色只登录一次）
- UI 用例（用了 Playwright 的 page fixture）失败时，自动把截图、前端报错、失败的接口请求写到 reports/ui/
"""
from __future__ import annotations

from datetime import datetime
import json
import os
import re
import time
from pathlib import Path

import pytest

from caseflow.config import project_root
from caseflow.runtime import client


@pytest.fixture
def api():
    return client(None)


@pytest.fixture
def api_as():
    return client


MAX_CAPTURED_LOG_CHARS = 4000
MAX_RAW_SECTION_CHARS = 65536


def _extract_failure_message(longrepr: str) -> str:
    if not longrepr:
        return ""
    lines = [ln.strip() for ln in longrepr.splitlines() if ln.strip()]
    for ln in lines:
        if ln.startswith("E "):
            return ln[2:].strip()[:300]
    for ln in reversed(lines):
        if not ln.startswith(("---", "===", "___")):
            return ln[:300]
    return lines[-1][:300] if lines else ""


def _clamp_section_lines(text: str, limit: int = MAX_RAW_SECTION_CHARS) -> str:
    if len(text) <= limit:
        return text
    lines = text.splitlines()
    head: list[str] = []
    tail: list[str] = []
    half = limit // 2
    used = 0
    for ln in lines:
        if used + len(ln) + 1 > half:
            break
        head.append(ln)
        used += len(ln) + 1
    used = 0
    for ln in reversed(lines):
        if used + len(ln) + 1 > half:
            break
        tail.append(ln)
        used += len(ln) + 1
    tail.reverse()
    return "\n".join(head) + "\n...（单段超长输出已按行裁剪）...\n" + "\n".join(tail)


def _collect_captured_sections(rec: dict, rep) -> None:
    seen: list[tuple[str, str]] = rec.setdefault("_sections", [])
    raw_sections = getattr(rep, "sections", None)
    if isinstance(raw_sections, list) and raw_sections:
        for name, content in raw_sections:
            name_s = str(name or "").strip()
            body_s = _clamp_section_lines(str(content or "").strip())
            if not body_s or "caseflow" in name_s.lower():
                continue
            pair = (name_s, body_s)
            if pair not in seen:
                seen.append(pair)
        return
    when = getattr(rep, "when", "call")
    for label, attr in (("Captured log", "caplog"), ("Captured stdout", "capstdout"), ("Captured stderr", "capstderr")):
        val = _clamp_section_lines(str(getattr(rep, attr, "") or "").strip())
        if val:
            pair = (f"{label} {when}", val)
            if pair not in seen:
                seen.append(pair)


def _format_captured_log(sections: list[tuple[str, str]], redact_fn, max_chars: int = MAX_CAPTURED_LOG_CHARS) -> str:
    if not sections:
        return ""
    blocks = [f"[{redact_fn(name)}]\n{redact_fn(body)}" for name, body in sections if body]
    joined = "\n\n".join(blocks).strip()
    if len(joined) <= max_chars:
        return joined
    half = max(200, (max_chars - 80) // 2)
    omitted = len(joined) - half * 2
    return f"{joined[:half]}\n...（已省略中间 {omitted} 字符过程日志）...\n{joined[-half:]}"


_ACTIVE_SESSIONS: list = []


def _is_xdist_worker(session) -> bool:
    return hasattr(getattr(session, "config", None), "workerinput")


def _record_test_report(target, rep) -> None:
    if isinstance(target, dict):
        records = target
        nodeid = getattr(rep, "nodeid", "")
    else:
        session = getattr(target, "session", None)
        records = getattr(session, "_caseflow_records", None)
        nodeid = getattr(rep, "nodeid", "") or getattr(target, "nodeid", "")
    if records is None or not nodeid:
        return
    rec = records.setdefault(
        nodeid,
        {
            "nodeid": nodeid,
            "status": "passed",
            "duration_s": 0.0,
            "message": "",
            "traceback": "",
            "ui_diags": [],
        },
    )
    rec["duration_s"] = round(float(rec["duration_s"]) + float(getattr(rep, "duration", 0.0) or 0.0), 4)
    _collect_captured_sections(rec, rep)
    for prop_k, prop_v in getattr(rep, "user_properties", ()) or ():
        if prop_k == "caseflow_ui_diag" and isinstance(prop_v, str):
            try:
                diag = json.loads(prop_v)
            except ValueError:
                continue
            existing = {(d.get("tag"), d.get("md")) for d in rec["ui_diags"]}
            if (diag.get("tag"), diag.get("md")) not in existing:
                rec["ui_diags"].append(diag)
    if rep.when == "setup":
        if rep.failed:
            rec["status"] = "error"
            rec["traceback"] = getattr(rep, "longreprtext", "") or ""
            rec["message"] = _extract_failure_message(rec["traceback"])
        elif rep.skipped:
            rec["status"] = "xfailed" if hasattr(rep, "wasxfail") else "skipped"
            rec["message"] = str(getattr(rep, "wasxfail", "") or "")
    elif rep.when == "call":
        if hasattr(rep, "wasxfail"):
            rec["status"] = "xfailed" if rep.skipped else "xpassed"
            rec["message"] = str(getattr(rep, "wasxfail", "") or "")
        elif rep.failed:
            rec["status"] = "failed"
            rec["traceback"] = getattr(rep, "longreprtext", "") or ""
            rec["message"] = _extract_failure_message(rec["traceback"])
        elif rep.skipped:
            rec["status"] = "skipped"
        else:
            rec["status"] = "passed"
    elif rep.when == "teardown" and rep.failed:
        td_text = getattr(rep, "longreprtext", "") or ""
        if rec["status"] in ("passed", "skipped", "xfailed"):
            rec["status"] = "error"
            rec["message"] = _extract_failure_message(td_text)
        rec["traceback"] = "\n\n".join(x for x in (rec["traceback"], td_text) if x)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    session._caseflow_started_at = time.time()
    session._caseflow_records = {}
    _ACTIVE_SESSIONS.append(session)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"_caseflow_rep_{rep.when}", rep)


def pytest_runtest_logreport(report):
    if not _ACTIVE_SESSIONS:
        return
    session = _ACTIVE_SESSIONS[-1]
    if _is_xdist_worker(session):
        return
    records = getattr(session, "_caseflow_records", None)
    if records is not None:
        _record_test_report(records, report)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    if _ACTIVE_SESSIONS and _ACTIVE_SESSIONS[-1] is session:
        _ACTIVE_SESSIONS.pop()
    elif session in _ACTIVE_SESSIONS:
        _ACTIVE_SESSIONS.remove(session)
    if _is_xdist_worker(session):
        return
    if os.environ.get("CASEFLOW_MUTANT") or os.environ.get("CASEFLOW_TAPE_RECORD") or os.environ.get("CASEFLOW_TAPE_REPLAY"):
        return
    records = getattr(session, "_caseflow_records", None)
    if not records:
        return
    root = project_root()
    if not ((root / "caseflow.yaml").is_file() or os.environ.get("CASEFLOW_PROJECT")):
        return

    from caseflow.analyze import _redact_text, compact_stack

    started_at = getattr(session, "_caseflow_started_at", None)
    duration_s = round(max(0.0, time.time() - started_at), 2) if started_at else 0.0
    summary = {"total": len(records), "passed": 0, "failed": 0, "errors": 0, "xfailed": 0, "xpassed": 0, "skipped": 0}
    tests_out: list[dict] = []

    for rec in records.values():
        st = rec["status"]
        if st == "error":
            summary["errors"] += 1
        elif st in summary:
            summary[st] += 1
        item_out: dict = {
            "nodeid": rec["nodeid"],
            "status": st,
            "duration_s": rec["duration_s"],
        }
        if st in ("failed", "error"):
            tb = _redact_text(compact_stack(rec.get("traceback", "")))
            msg = _redact_text(rec.get("message", ""))
            item_out["message"] = msg
            item_out["traceback"] = tb
            if cap_text := _format_captured_log(rec.get("_sections", []), _redact_text):
                item_out["captured_log"] = cap_text
        elif rec.get("message"):
            item_out["message"] = _redact_text(rec["message"])
        if rec.get("ui_diags"):
            item_out["ui_diags"] = [
                {
                    "tag": d.get("tag", ""),
                    "url": _redact_text(d.get("url", "")),
                    "png": d.get("png", ""),
                    "md": d.get("md", ""),
                    "failed_requests": [_redact_text(x) for x in d.get("failed_requests", [])],
                    "console_errors": [_redact_text(x) for x in d.get("console_errors", [])],
                }
                for d in rec["ui_diags"]
            ]
        tests_out.append(item_out)

    snap_dir = root / "reports" / ".caseflow"
    snap_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "duration_s": duration_s,
        "exitstatus": int(exitstatus),
        "summary": summary,
        "tests": tests_out,
    }
    (snap_dir / "last_run.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _dedup(items: list[str], limit: int = 30, max_len: int = 300) -> list[str]:
    counts: dict[str, int] = {}
    for raw in items:
        s = raw if len(raw) <= max_len else raw[:max_len] + "…"
        counts[s] = counts.get(s, 0) + 1
    out = [f"(×{n}) {text}" if n > 1 else text for text, n in counts.items()]
    return out[:limit]


def _safe_name(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff-]+", "_", text)


def attach_ui_diagnostics(request, page, tag: str = ""):
    """为指定 Playwright page 绑定失败诊断采集，返回应在关闭页面前调用的 flush() 回调。"""
    console, failed = [], []
    page.on("console", lambda m: console.append(f"[{m.type}] {m.text}") if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: console.append(f"[pageerror] {e}"))
    page.on("response", lambda r: failed.append(f"{r.status} {r.request.method} {r.url}") if r.status >= 400 else None)
    flushed = False

    def flush() -> None:
        nonlocal flushed
        if flushed:
            return
        rep = getattr(request.node, "_caseflow_rep_call", None)
        if rep is None or not rep.failed:
            return
        flushed = True
        root = project_root()
        out = root / "reports" / "ui"
        out.mkdir(parents=True, exist_ok=True)
        suffix = f"_{_safe_name(tag)}" if tag else ""
        name = _safe_name(request.node.nodeid)[-140:] + suffix
        shot = out / f"{name}.png"
        shot_rel = ""
        try:
            page.screenshot(path=str(shot), full_page=True)
            if shot.is_file():
                shot_rel = shot.relative_to(root).as_posix()
        except Exception as e:  # 页面已关闭等
            shot = f"截图失败：{e}"
        from caseflow.analyze import _redact_text

        page_url = _redact_text(str(getattr(page, "url", "") or ""))
        dedup_failed = _dedup([_redact_text(x) for x in failed])
        dedup_console = _dedup([_redact_text(x) for x in console])
        lines = [f"# UI 失败诊断：{request.node.nodeid}", "", f"- 页面：{page_url}", f"- 截图：{shot}", "",
                 "## 失败的接口请求（HTTP ≥ 400）", *(f"- {x}" for x in dedup_failed or ["（无）"]), "",
                 "## 前端报错", *(f"- {x}" for x in dedup_console or ["（无）"]), "",
                 "> 有失败接口 → 多半是后端 / 数据问题；只有前端报错 → 多半是前端问题；都没有 → 查定位器和等待。"]
        md_path = out / f"{name}.md"
        md_path.write_text("\n".join(lines), encoding="utf-8")
        request.node.add_report_section("call", "caseflow", f"诊断已写到 {md_path}")
        diag_entry = {
            "tag": tag,
            "url": page_url,
            "png": shot_rel,
            "md": md_path.relative_to(root).as_posix(),
            "failed_requests": dedup_failed,
            "console_errors": dedup_console,
        }
        user_props = getattr(request.node, "user_properties", None)
        if isinstance(user_props, list):
            user_props.append(("caseflow_ui_diag", json.dumps(diag_entry, ensure_ascii=False)))
        session = getattr(request.node, "session", None)
        records = getattr(session, "_caseflow_records", None)
        if records is not None and request.node.nodeid in records:
            existing = {(d.get("tag"), d.get("md")) for d in records[request.node.nodeid].get("ui_diags", [])}
            if (diag_entry["tag"], diag_entry["md"]) not in existing:
                records[request.node.nodeid].setdefault("ui_diags", []).append(diag_entry)

    return flush


@pytest.fixture(autouse=True)
def _caseflow_ui_diagnostics(request):
    if "page" not in request.fixturenames:
        yield
        return
    flush = attach_ui_diagnostics(request, request.getfixturevalue("page"))
    yield
    flush()
