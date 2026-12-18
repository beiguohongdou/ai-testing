"""防篡改硬门禁：检查 git diff，拦截擅自删减断言、改弱预期或私加 skip/xfail 的行为。

    caseflow guard                 # 检查工作区相对 HEAD 的改动
    caseflow guard --base main     # 检查相对指定分支/提交的改动
    caseflow guard --allow         # 人工确认需求变更后放行（仍打印清单，返回 0）
"""
from __future__ import annotations

import ast
from collections import Counter
import re
import subprocess
from pathlib import Path

from caseflow.config import project_root

_PY_ASSERT_RE = re.compile(r"\bassert\b|\bexpect\s*\(|\.(expect_ok|expect_code|expect_status|expect)\s*\(")
_PY_IMPORT_RE = re.compile(r"^(from\s+\S+\s+import|import\s+)\b")
_PY_SKIP_RE = re.compile(r"@pytest\.mark\.(skip|skipif|xfail)\b|\bpytest\.(skip|xfail)\s*\(")
_YAML_EXPECT_RE = re.compile(r"^\s*(expect|status|code|ok)\s*:")
_YAML_XFAIL_RE = re.compile(r"^\s*(xfail|xfail_strict)\s*:")


def _is_target_file(path: str) -> str | None:
    norm = path.replace("\\", "/")
    if (norm.startswith("tests/") or norm.startswith("pages/")) and norm.endswith(".py"):
        return "py"
    if norm.startswith("data/") and norm.endswith((".yaml", ".yml")):
        return "yaml"
    return None


def _unquote_git_path(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        buf = bytearray()
        i = 0
        while i < len(inner):
            if inner[i] == "\\" and i + 1 < len(inner):
                if i + 3 < len(inner) and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                    buf.append(int(inner[i + 1 : i + 4], 8))
                    i += 4
                    continue
                esc = {'"': ord('"'), "\\": ord("\\"), "t": 9, "n": 10}.get(inner[i + 1])
                if esc is not None:
                    buf.append(esc)
                    i += 2
                    continue
            buf.extend(inner[i].encode("utf-8"))
            i += 1
        return buf.decode("utf-8", errors="replace")
    return s


def _strip_diff_prefix(raw: str, prefix: str) -> str | None:
    path = _unquote_git_path(raw)
    if path == "/dev/null":
        return "/dev/null"
    return path[len(prefix):] if path.startswith(prefix) else path


def scan_diff(diff_text: str) -> list[str]:
    """解析 unified diff，返回可疑的断言篡改/绕过告警列表。"""
    findings: list[str] = []
    old_file: str | None = None
    cur_file: str | None = None
    cur_kind: str | None = None

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            old_file = None
            cur_file = None
            cur_kind = None
            continue
        if line.startswith("--- "):
            parsed_old = _strip_diff_prefix(line[4:], "a/")
            old_file = None if parsed_old == "/dev/null" else parsed_old
            continue
        if line.startswith("+++ "):
            target = _strip_diff_prefix(line[4:], "b/")
            cur_file = old_file if target == "/dev/null" else target
            cur_kind = _is_target_file(cur_file) if cur_file else None
            continue
        if not cur_kind or not cur_file:
            continue
        if line.startswith("@@"):
            continue

        if line.startswith("-"):
            body = line[1:]
            stripped = body.lstrip()
            if not stripped or stripped.startswith("#"):
                continue
            if cur_kind == "py":
                if stripped.startswith(('"""', "'''")):
                    continue
                if not _PY_IMPORT_RE.match(stripped) and _PY_ASSERT_RE.search(stripped):
                    findings.append(f"[DEL-ASSERT] {cur_file}: 删除/修改断言 -> {stripped[:100]}")
            elif cur_kind == "yaml" and _YAML_EXPECT_RE.search(body):
                findings.append(f"[MOD-EXPECT] {cur_file}: 删除/修改预期字段 -> {stripped[:100]}")

        elif line.startswith("+"):
            body = line[1:]
            stripped = body.lstrip()
            if not stripped or stripped.startswith("#"):
                continue
            if cur_kind == "py" and _PY_SKIP_RE.search(stripped):
                findings.append(f"[ADD-SKIP] {cur_file}: 新增 skip/xfail 标记 -> {stripped[:100]}")
            elif cur_kind == "yaml" and _YAML_XFAIL_RE.search(body):
                findings.append(f"[ADD-XFAIL] {cur_file}: 新增 xfail 标记 -> {stripped[:100]}")

    return findings


def _git_diff(root: Path, base: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "--relative", "--unified=0", base, "--", "tests", "pages", "data"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout, proc.stderr


def _extract_py_assertions(source: str) -> tuple[Counter[str], dict[str, list[list[str]]], set[str]] | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    lines = source.splitlines()
    counts: Counter[str] = Counter()
    span_lines: dict[str, list[list[str]]] = {}
    doc_lines: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            norm = ast.unparse(node)
        elif isinstance(node, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Return)):
            val = node.value
            if val is None:
                continue
            if isinstance(val, ast.Constant):
                if isinstance(node, ast.Expr) and isinstance(val.value, str):
                    end_doc = min(len(lines), getattr(node, "end_lineno", None) or node.lineno)
                    for i in range(max(1, node.lineno), end_doc + 1):
                        doc_lines.add(lines[i - 1].lstrip()[:100])
                continue
            val_src = ast.unparse(val)
            if not _PY_ASSERT_RE.search(val_src):
                continue
            norm = val_src
        else:
            continue
        counts[norm] += 1
        end_ln = min(len(lines), getattr(node, "end_lineno", None) or node.lineno)
        span = [lines[i - 1].lstrip()[:100] for i in range(max(1, node.lineno), end_ln + 1)]
        span_lines.setdefault(norm, []).append(span)
    return counts, span_lines, doc_lines


def _changed_py_targets(diff_text: str) -> list[str]:
    seen: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = _strip_diff_prefix(line[4:], "b/")
            if target and target != "/dev/null" and _is_target_file(target) == "py" and target not in seen:
                seen.append(target)
    return seen


def _git_show_file(root: Path, base: str, rel_file: str) -> str | None:
    clean_rel = rel_file.replace("\\", "/").lstrip("./")
    proc = subprocess.run(
        ["git", "show", f"{base}:./{clean_rel}"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stdout if proc.returncode == 0 else None


def collect_findings(root: Path, base: str = "HEAD") -> tuple[int, list[str], str]:
    code, out, err = _git_diff(root, base)
    if code != 0:
        return code, [], err
    findings = scan_diff(out)
    reported_by_file: dict[str, Counter[str]] = {}
    prefix_tag = "[DEL-ASSERT] "
    sep_tag = ": 删除/修改断言 -> "
    for item in findings:
        if item.startswith(prefix_tag) and sep_tag in item:
            f_part, s_part = item[len(prefix_tag):].split(sep_tag, 1)
            reported_by_file.setdefault(f_part, Counter())[s_part] += 1

    for rel_file in _changed_py_targets(out):
        cur_path = root / rel_file
        if not cur_path.is_file():
            continue
        old_src = _git_show_file(root, base, rel_file)
        if old_src is None:
            continue
        old_parsed = _extract_py_assertions(old_src)
        new_parsed = _extract_py_assertions(cur_path.read_text(encoding="utf-8", errors="replace"))
        if old_parsed is None or new_parsed is None:
            continue
        old_counts, old_spans, old_doc_lines = old_parsed
        new_counts, _, _ = new_parsed
        if old_doc_lines:
            real_assert_lines = {k for spans in old_spans.values() for sp in spans for k in sp}
            pure_doc = old_doc_lines - real_assert_lines
            if pure_doc:
                findings = [
                    it for it in findings
                    if not (it.startswith(f"{prefix_tag}{rel_file}{sep_tag}") and it.split(sep_tag, 1)[1] in pure_doc)
                ]
        already = reported_by_file.get(rel_file, Counter())
        for norm_stmt, lost_cnt in (old_counts - new_counts).items():
            candidates = old_spans.get(norm_stmt, [])
            covered = 0
            for span in candidates:
                matched_any = False
                for key in span:
                    if already[key] > 0:
                        already[key] -= 1
                        matched_any = True
                if matched_any:
                    covered += 1
            for _ in range(max(0, lost_cnt - covered)):
                findings.append(f"[DEL-ASSERT] {rel_file}: 删除/修改多行断言 -> {norm_stmt[:100]}")
    return 0, findings, ""


def main(base: str = "HEAD", allow: bool = False) -> int:
    root = project_root()
    code, findings, err = collect_findings(root, base)
    if code != 0:
        msg = (err or "").strip()
        if "not a git repository" in msg.lower() or "bad revision" in msg.lower():
            print(f"[SKIP] 当前目录无可用 Git 基准（{base}），跳过断言防篡改检查")
            return 0
        print(f"[FAIL] git diff 执行失败：{msg}")
        return 1
    if not findings:
        print("[OK] guard：未发现擅自删改断言或私加 skip/xfail 的变更")
        return 0

    for item in findings:
        print(item)
    if allow:
        print(f"[ALLOW] guard：检测到 {len(findings)} 处预期/跳过变更，已按 --allow 放行")
        return 0
    print(f"[BLOCKED] guard：发现 {len(findings)} 处疑似弱化/绕过断言的变更，请人工确认；确认无误可加 --allow 放行")
    return 1
