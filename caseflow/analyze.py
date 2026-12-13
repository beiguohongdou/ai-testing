"""流水线日志分析：支持本地文件/目录/压缩包/管道/URL/--latest，降噪聚类脱敏后输出 reports/ci_analysis.md。"""
from __future__ import annotations

import gzip
import hashlib
import importlib
import io
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from requests.cookies import create_cookie

from caseflow.config import project_root, setting
from caseflow.ui import auth_path

MAX_MEMBER_BYTES = 20 * 1024 * 1024
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 100
MAX_CLUSTERS_DETAIL = 10
MAX_STACK_LINES = 50
MAX_STACK_CHARS = 3000

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_XML_ENTITY_RE = re.compile(r"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)
_LOGIN_URL_RE = re.compile(r"/(login|signin|sso|oauth|auth/login|cas/login)(?:[/?#]|$)", re.IGNORECASE)
_PASSWORD_INPUT_RE = re.compile(r"<input[^>]+type\s*=\s*[\"']?password[\"']?", re.IGNORECASE)

_BIZ_PATH_RE = re.compile(r"(?:^|[\s\"'(])((?:[A-Za-z]:)?[^\s\"'()]*(?:tests|pages|utils|data)/[^\s\"'():]+):(\d+)")
_PY_FRAME_RE = re.compile(r'File\s+"([^"]*(?:tests|pages|utils|data)/[^"]+)",\s*line\s+(\d+)', re.IGNORECASE)
_THIRD_PARTY_RE = re.compile(r"(?:site-packages|\.venv|venv|node_modules|pluggy|pytest|_pytest)/", re.IGNORECASE)
_SOURCE_EXT_WHITELIST = {".py", ".yaml", ".yml"}

_NOISE_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_NOISE_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_NOISE_HEX_RE = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)
_NOISE_NUM_RE = re.compile(r"\b\d{5,}\b")
_NOISE_ULID_RE = re.compile(r"\b01[0-9A-Za-z]{24}\b")

_PYTEST_SEC_RE = re.compile(r"^={3,}\s+(FAILURES|ERRORS)\s+={3,}$")
_PYTEST_END_RE = re.compile(r"^={3,}\s+(?!FAILURES\b|ERRORS\b).+?\s+={3,}$")
_PYTEST_ITEM_RE = re.compile(r"^_{3,}\s+(.+?)\s+_{3,}$")
_PYTEST_SUMMARY_HDR_RE = re.compile(r"^={3,}\s+short test summary info\s+={3,}$", re.IGNORECASE)
_PYTEST_STAT_RE = re.compile(r"(\d+)\s+(failed|passed|error|errors|skipped|xfailed|xpassed|deselected)\b", re.IGNORECASE)
_PYTEST_NOTE_PREFIXES = ("+", "-", "?", "~", "[请求]", "[响应]", "[复现]", "[变异体]")

_GENERIC_ANCHOR_RE = re.compile(
    r"\b(?:ERROR|FATAL|CRITICAL|Exception|Traceback \(most recent call last\)|AssertionError|TimeoutError|SyntaxError|ImportError)\b"
    r"|HTTP\s+5\d\d\b|exit\s+code\s+[1-9]\d*",
    re.IGNORECASE,
)


class AnalyzeError(Exception):
    """日志获取或解析异常。"""


class AuthExpiredError(AnalyzeError):
    """CI 平台登录态失效或触发登录重定向。"""


@dataclass
class FailureItem:
    name: str
    kind: str = "failure"
    message: str = ""
    body: str = ""
    source_hint: tuple[str, int] | None = None


@dataclass
class ParseResult:
    format_name: str
    total: int | None = None
    passed: int | None = None
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    failures: list[FailureItem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class FailureCluster:
    fingerprint: str
    signature: str
    items: list[FailureItem]


def _import_hook(spec: str):
    mod, sep, fn = spec.partition(":")
    if not sep or not mod or not fn:
        raise AnalyzeError(f"钩子格式错误 '{spec}'，应为 '模块名:函数名'")
    try:
        return getattr(importlib.import_module(mod), fn)
    except Exception as e:
        raise AnalyzeError(f"无法加载钩子 '{spec}'：{e}") from e


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _redact_text(text: str) -> str:
    """对日志和诊断输出中的常见凭据、Token、账密 URL 及配置敏感字段做打码（含空格值）。"""
    if not text:
        return text
    headers_r = [re.escape(str(h)) for h in (setting("redact", "headers", default=[]) or []) if h]
    fields_r = [re.escape(str(f)) for f in (setting("redact", "fields", default=[]) or []) if f]

    out = re.sub(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}", r"\1<REDACTED>", text)
    out = re.sub(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}\b", "<REDACTED>", out)
    out = re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@", r"\1<REDACTED>:<REDACTED>@", out)

    if headers_r:
        h_joined = "|".join(sorted(set(headers_r)))
        out = re.sub(
            rf"(?im)([\"'])((?:{h_joined})\s*:\s*)(?:[^'\"\r\n]+)\1",
            r"\1\2<REDACTED>\1",
            out,
        )
        out = re.sub(
            rf"(?im)(^|\s)((?:{h_joined})\s*:\s*)(?!<REDACTED>)[^\r\n]+",
            r"\1\2<REDACTED>",
            out,
        )

    keys = sorted(set(headers_r + fields_r))
    if keys:
        joined = "|".join(keys)
        out = re.sub(rf"(?i)([?&](?:{joined})=)[^&\s\"']+", r"\1<REDACTED>", out)
        out = re.sub(
            rf"(?im)(^|[\s{{,'\"])((?:[\"']?(?:{joined})[\"']?)\s*[:=]\s*)([\"'])([^\"'\r\n]+)\3",
            r"\1\2\3<REDACTED>\3",
            out,
        )
        out = re.sub(
            rf"(?im)(^|[\s{{,'\"])((?:[\"']?(?:{joined})[\"']?)\s*[:=]\s*)([^\"'\s,}}\]\r\n]+)",
            r"\1\2<REDACTED>",
            out,
        )
    return out


# ---------------------------------------------------------------- 压缩包与多输入读取


def _read_gz_bytes(raw: bytes, name: str = "<gz>") -> str:
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gf:
        data = gf.read(MAX_MEMBER_BYTES + 1)
    if len(data) > MAX_MEMBER_BYTES:
        raise AnalyzeError(f"Gzip 文件 {name} 解压超过 {MAX_MEMBER_BYTES // (1024 * 1024)}MB 上限，已拒绝")
    return _decode_bytes(data)


def _read_zip_sources(raw: bytes, source_name: str = "<zip>", *, allow_empty: bool = False) -> list[tuple[str, str]]:
    """纯内存安全读取 zip 归档中的文本日志/XML，防 zip slip 与伪造大小炸弹。"""
    entries: list[tuple[str, str]] = []
    total_read = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_MEMBERS:
            raise AnalyzeError(f"Zip {source_name} 成员数超过 {MAX_ARCHIVE_MEMBERS} 上限，已拒绝")
        for info in infos:
            if info.is_dir():
                continue
            norm = info.filename.replace("\\", "/")
            if norm.startswith("/") or ".." in Path(norm).parts:
                continue
            if not norm.lower().endswith((".xml", ".log", ".txt")):
                continue
            with zf.open(info, "r") as mf:
                chunk = mf.read(MAX_MEMBER_BYTES + 1)
            if len(chunk) > MAX_MEMBER_BYTES:
                raise AnalyzeError(f"Zip 成员 {norm} 超过 {MAX_MEMBER_BYTES // (1024 * 1024)}MB 上限，已拒绝")
            total_read += len(chunk)
            if total_read > MAX_ARCHIVE_BYTES:
                raise AnalyzeError(f"Zip {source_name} 总解压体积超过 {MAX_ARCHIVE_BYTES // (1024 * 1024)}MB 上限，已拒绝")
            entries.append((norm, _decode_bytes(chunk)))
    if not entries and not allow_empty:
        raise AnalyzeError(f"Zip {source_name} 中未找到可分析的日志或 XML 文件")
    return entries


def _bytes_to_sources(raw_bytes: bytes, name_hint: str) -> list[tuple[str, str]]:
    lower = name_hint.lower()
    if lower.endswith(".zip") or raw_bytes[:4] == b"PK\x03\x04":
        return _read_zip_sources(raw_bytes, name_hint)
    if lower.endswith(".gz") or raw_bytes[:2] == b"\x1f\x8b":
        out_name = name_hint[:-3] if lower.endswith(".gz") and len(name_hint) > 3 else f"{name_hint}.log"
        return [(out_name, _read_gz_bytes(raw_bytes, name_hint))]
    return [(name_hint, _decode_bytes(raw_bytes))]


def _read_file_limited(path: Path, max_bytes: int) -> bytes:
    size = path.stat().st_size
    if size > max_bytes:
        raise AnalyzeError(f"文件 {path.name} 大小（{size // (1024 * 1024)}MB）超过 {max_bytes // (1024 * 1024)}MB 上限，已拒绝")
    return path.read_bytes()


def _load_cookies_to_session(session: requests.Session, auth_file: Path) -> None:
    if not auth_file.is_file():
        raise AnalyzeError(f"找不到登录态文件：{auth_file}（可运行 `caseflow auth <入口URL> --name ci` 生成）")
    try:
        state = json.loads(auth_file.read_text(encoding="utf-8"))
    except Exception as e:
        raise AnalyzeError(f"登录态文件 {auth_file} 解析失败：{e}") from e
    now = time.time()
    for c in state.get("cookies", []):
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0 and exp < now:
            continue
        domain = c.get("domain") or ""
        if not domain or not c.get("name"):
            continue
        cookie = create_cookie(
            name=c["name"],
            value=c.get("value", ""),
            domain=domain,
            path=c.get("path") or "/",
            secure=bool(c.get("secure", False)),
            expires=int(exp) if isinstance(exp, (int, float)) and exp > 0 else None,
        )
        session.cookies.set_cookie(cookie)


def _looks_like_login_page(resp: requests.Response, orig_url: str) -> bool:
    if resp.status_code in (401, 403):
        return True
    orig_path = urlparse(orig_url).path
    final_path = urlparse(resp.url).path
    if final_path != orig_path and _LOGIN_URL_RE.search(final_path):
        return True
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "html" in ctype or resp.text[:200].lstrip().lower().startswith(("<!doctype html", "<html")):
        if _PASSWORD_INPUT_RE.search(resp.text[:20000]):
            return True
    return False


def _resolve_auth_file(explicit_auth: str | None) -> Path | None:
    if explicit_auth:
        return Path(explicit_auth)
    cfg_auth = setting("ci", "auth")
    if cfg_auth:
        p = Path(str(cfg_auth))
        return p if p.is_absolute() else project_root() / p
    default_ci = auth_path("ci")
    return default_ci if default_ci.is_file() else None


class _SafeCiSession(requests.Session):
    """跨域重定向时自动剥离用户自定义 ci.headers，防 Token 泄露。"""

    def __init__(self, custom_header_names: list[str]):
        super().__init__()
        self._custom_header_names = custom_header_names

    def rebuild_auth(self, prepared_request, response):
        super().rebuild_auth(prepared_request, response)
        orig = urlparse(response.request.url)
        new = urlparse(prepared_request.url)
        if (orig.scheme, orig.netloc) != (new.scheme, new.netloc):
            for h in self._custom_header_names:
                prepared_request.headers.pop(h, None)


def _fetch_url_bytes(url: str, explicit_auth: str | None = None) -> tuple[bytes, str]:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise AnalyzeError(f"不支持的 URL 协议（仅允许 http/https）：{url}")

    headers = setting("ci", "headers", default={}) or {}
    session = _SafeCiSession([str(k) for k in headers])
    if headers:
        session.headers.update({str(k): str(v) for k, v in headers.items()})
    auth_file = _resolve_auth_file(explicit_auth)
    if auth_file is not None:
        _load_cookies_to_session(session, auth_file)

    basic = setting("ci", "basic_auth")
    auth_tuple = (str(basic["user"]), str(basic["password"])) if isinstance(basic, dict) and "user" in basic and "password" in basic else None
    verify_ssl = bool(setting("ci", "verify_ssl", default=True))
    timeout = setting("ci", "timeout", default=30)

    try:
        with session.get(url, auth=auth_tuple, verify=verify_ssl, timeout=timeout, allow_redirects=True, stream=True) as resp:
            if resp.status_code in (401, 403) or (
                urlparse(resp.url).path != urlparse(url).path and _LOGIN_URL_RE.search(urlparse(resp.url).path)
            ):
                raise AuthExpiredError(f"访问 {url} 需要登录或登录态已失效（HTTP {resp.status_code}，落点 {resp.url}）")
            if resp.status_code >= 400:
                raise AnalyzeError(f"拉取日志失败：HTTP {resp.status_code} {url}")

            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    raise AnalyzeError(f"远端日志 {url} 超过 {MAX_ARCHIVE_BYTES // (1024 * 1024)}MB 上限，已中止下载")
                chunks.append(chunk)
            content = b"".join(chunks)

            ctype = (resp.headers.get("Content-Type") or "").lower()
            head_text = _decode_bytes(content[:20000])
            if ("html" in ctype or head_text[:200].lstrip().lower().startswith(("<!doctype html", "<html"))) and _PASSWORD_INPUT_RE.search(head_text):
                raise AuthExpiredError(f"访问 {url} 需要登录或登录态已失效（HTTP {resp.status_code}，落点 {resp.url}）")

            cd = resp.headers.get("Content-Disposition", "")
            m = re.search(r'filename="?([^";]+)"?', cd)
            hint_name = m.group(1) if m else urlparse(resp.url).path.rsplit("/", 1)[-1] or "remote.log"
            return content, hint_name
    except requests.RequestException as e:
        raise AnalyzeError(f"拉取日志失败（{url}）：{e}") from e


def _collect_sources(
    target: str | None,
    *,
    latest: bool = False,
    auth: str | None = None,
    out_path: Path | None = None,
) -> list[tuple[str, str]]:
    """根据入口收集标准化的 (来源名, 文本内容) 列表。"""
    if latest and target:
        raise AnalyzeError("--latest 与位置参数 <target> 不能同时传入")
    if not latest and not target:
        raise AnalyzeError("请指定日志文件/目录/URL/`-`，或使用 --latest")

    login_hook_spec = setting("ci", "login_hook")
    retried = False

    while True:
        try:
            if latest:
                fetcher_spec = setting("ci", "fetcher")
                if not fetcher_spec:
                    raise AnalyzeError("使用 --latest 需要在 caseflow.yaml 配置 ci.fetcher（如 utils.ci_fetcher:fetch_latest）")
                fetched = _import_hook(str(fetcher_spec))()
                if isinstance(fetched, bytes):
                    return _bytes_to_sources(fetched, "latest")
                if isinstance(fetched, Path):
                    target_val = str(fetched)
                elif isinstance(fetched, str):
                    stripped = fetched.strip()
                    if stripped.startswith(("http://", "https://")) or ("\n" not in stripped and Path(stripped).exists()):
                        target_val = stripped
                    else:
                        return [("latest.log", stripped)]
                else:
                    raise AnalyzeError(f"ci.fetcher 必须返回 str/bytes/Path，实际返回 {type(fetched).__name__}")
            else:
                target_val = target or ""

            if target_val == "-":
                raw_bytes = sys.stdin.buffer.read(MAX_ARCHIVE_BYTES + 1)
                if len(raw_bytes) > MAX_ARCHIVE_BYTES:
                    raise AnalyzeError("标准输入超过大小上限")
                return [("stdin", _decode_bytes(raw_bytes))]

            if target_val.startswith(("http://", "https://")):
                raw_bytes, name_hint = _fetch_url_bytes(target_val, explicit_auth=auth)
                return _bytes_to_sources(raw_bytes, name_hint)

            p = Path(target_val)
            if not p.exists():
                raise AnalyzeError(f"找不到日志路径：{target_val}")
            if p.is_file():
                low = p.name.lower()
                limit = MAX_ARCHIVE_BYTES if low.endswith((".zip", ".gz")) else MAX_MEMBER_BYTES
                return _bytes_to_sources(_read_file_limited(p, limit), p.name)

            # 目录扫描：排除输出报告自身、reports/ui/ 及常见内部缓存目录
            excluded_out = out_path.resolve() if out_path else None
            ui_dir = (project_root() / "reports" / "ui").resolve()
            files: list[tuple[str, str]] = []
            for child in sorted(p.rglob("*")):
                if not child.is_file():
                    continue
                if any(part in (".git", ".venv", "venv", "__pycache__", "node_modules", ".caseflow") for part in child.parts):
                    continue
                resolved = child.resolve()
                if excluded_out and resolved == excluded_out:
                    continue
                if resolved == ui_dir or ui_dir in resolved.parents:
                    continue
                clow = child.name.lower()
                if clow.endswith((".xml", ".log", ".txt")):
                    rel = child.relative_to(p).as_posix()
                    files.append((rel, _decode_bytes(_read_file_limited(child, MAX_MEMBER_BYTES))))
                elif clow.endswith(".zip"):
                    files.extend(_read_zip_sources(_read_file_limited(child, MAX_ARCHIVE_BYTES), child.name, allow_empty=True))
                elif clow.endswith(".gz"):
                    files.append((child.stem, _read_gz_bytes(_read_file_limited(child, MAX_ARCHIVE_BYTES), child.name)))
            if not files:
                raise AnalyzeError(f"目录 {target_val} 中未找到可分析的日志或 XML 文件")
            return files

        except AuthExpiredError as err:
            if retried or not login_hook_spec:
                hint = "（如无自动登录钩子，可先运行 `caseflow auth <入口URL> --name ci` 更新登录态）"
                raise AuthExpiredError(f"{err} {hint}") from err
            retried = True
            _import_hook(str(login_hook_spec))()
            continue


# ---------------------------------------------------------------- 日志解析器


def _safe_rel_source(raw_path: str) -> str | None:
    norm = raw_path.replace("\\", "/")
    for anchor in ("tests/", "pages/", "utils/", "data/"):
        idx = norm.find(anchor)
        if idx == -1:
            continue
        rel = norm[idx:]
        parts = Path(rel).parts
        if ".." in parts or Path(rel).is_absolute():
            return None
        if Path(rel).suffix.lower() not in _SOURCE_EXT_WHITELIST:
            return None
        return rel
    return None


def _extract_source_hint(text: str) -> tuple[str, int] | None:
    norm = text.replace("\\", "/")
    candidates: list[tuple[int, str, int]] = []
    for regex in (_PY_FRAME_RE, _BIZ_PATH_RE):
        for m in regex.finditer(norm):
            raw_path = m.group(1)
            if _THIRD_PARTY_RE.search(raw_path):
                continue
            rel = _safe_rel_source(raw_path)
            if rel:
                candidates.append((m.start(), rel, int(m.group(2))))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    _, rel, line_no = candidates[-1]
    return rel, line_no


def _looks_like_junit_xml(text: str) -> bool:
    head = text.lstrip()[:500].lower()
    return ("<testsuite" in head or "<testsuites" in head) and head.startswith("<")


def parse_junit_xml(text: str) -> ParseResult | None:
    if _XML_ENTITY_RE.search(text):
        raise AnalyzeError("XML 包含禁止的 DOCTYPE/ENTITY 声明，已拒绝解析")
    cleaned = _XML_CTRL_RE.sub("", _strip_ansi(text)).strip()
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        return None

    tag = root.tag.rsplit("}", 1)[-1].lower()
    if tag == "testsuites":
        suites = [el for el in root.findall(".//testsuite")] or list(root)
    elif tag == "testsuite":
        suites = [root]
    else:
        return None

    res = ParseResult(format_name="junit-xml")
    total_cnt = 0
    failed_cnt = 0
    error_cnt = 0
    skipped_cnt = 0

    for suite in suites:
        tcs = suite.findall(".//testcase")
        if not tcs:
            total_cnt += int(suite.attrib.get("tests", 0) or 0)
            failed_cnt += int(suite.attrib.get("failures", 0) or 0)
            error_cnt += int(suite.attrib.get("errors", 0) or 0)
            skipped_cnt += int(suite.attrib.get("skipped", 0) or 0)
            continue
        for tc in tcs:
            total_cnt += 1
            cls = tc.attrib.get("classname", "")
            name = tc.attrib.get("name", "unknown")
            full_name = f"{cls}::{name}" if cls and name not in cls else name
            fail_el = tc.find("failure")
            err_el = tc.find("error")
            skip_el = tc.find("skipped")
            if skip_el is not None and fail_el is None and err_el is None:
                skipped_cnt += 1
                continue
            node = fail_el if fail_el is not None else err_el
            if node is not None:
                kind = "error" if err_el is not None and fail_el is None else "failure"
                if kind == "error":
                    error_cnt += 1
                else:
                    failed_cnt += 1
                msg = (node.attrib.get("message") or "").strip()
                stack = (node.text or "").strip()
                syserr = (tc.findtext("system-err") or "").strip()
                body_parts = [p for p in (stack, f"[system-err]\n{syserr}" if syserr else "") if p]
                body = "\n".join(body_parts) or msg
                first_line = msg or (body.splitlines()[-1] if body else "")
                res.failures.append(
                    FailureItem(
                        name=full_name,
                        kind=kind,
                        message=first_line,
                        body=body,
                        source_hint=_extract_source_hint(body),
                    )
                )

    res.total = total_cnt
    res.failed = failed_cnt
    res.errors = error_cnt
    res.skipped = skipped_cnt
    res.passed = max(0, total_cnt - failed_cnt - error_cnt - skipped_cnt)
    return res


def _parse_pytest_stats(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in reversed(text.splitlines()[-40:]):
        if not any(k in line.lower() for k in ("passed", "failed", "error", "skipped", "xfailed")):
            continue
        matches = _PYTEST_STAT_RE.findall(line)
        if matches:
            for num, label in matches:
                key = "errors" if label.lower() in ("error", "errors") else label.lower()
                counts[key] = int(num)
            break
    return counts


def parse_pytest_log(text: str) -> ParseResult | None:
    clean = _strip_ansi(text)
    lines = clean.splitlines()
    items: list[FailureItem] = []

    section_kind: str | None = None
    cur_name: str | None = None
    cur_buf: list[str] = []

    def _flush_item():
        nonlocal cur_name, cur_buf
        if cur_name:
            body = "\n".join(cur_buf).strip()
            msg = ""
            fallback_e = ""
            for ln in body.splitlines():
                s = ln.strip()
                if s.startswith("E "):
                    detail = s[2:].strip()
                    if not fallback_e:
                        fallback_e = detail
                    if detail and not detail.startswith(_PYTEST_NOTE_PREFIXES):
                        msg = detail
                        break
            if not msg:
                msg = fallback_e or (body.splitlines()[-1].strip() if body else "")
            items.append(
                FailureItem(
                    name=cur_name,
                    kind="error" if section_kind == "ERRORS" else "failure",
                    message=msg,
                    body=body,
                    source_hint=_extract_source_hint(body),
                )
            )
        cur_name = None
        cur_buf = []

    for line in lines:
        m_sec = _PYTEST_SEC_RE.match(line.strip())
        if m_sec:
            _flush_item()
            section_kind = m_sec.group(1)
            continue
        if section_kind and _PYTEST_END_RE.match(line.strip()):
            _flush_item()
            section_kind = None
            continue
        if section_kind:
            m_item = _PYTEST_ITEM_RE.match(line.strip())
            if m_item:
                _flush_item()
                cur_name = m_item.group(1).strip()
            elif cur_name:
                cur_buf.append(line)
    _flush_item()

    # 若既无 FAILURES 又无 ERRORS（例如 --tb=line / --tb=no），退回到 short test summary info
    if not items:
        in_summary = False
        for line in lines:
            st = line.strip()
            if _PYTEST_SUMMARY_HDR_RE.match(st):
                in_summary = True
                continue
            if in_summary:
                if st.startswith("==="):
                    break
                m = re.match(r"^(FAILED|ERROR)\s+(.+?)(?:\s+-\s+(.*))?$", st)
                if m:
                    kind = "error" if m.group(1) == "ERROR" else "failure"
                    name = m.group(2).strip()
                    msg = (m.group(3) or "").strip()
                    items.append(
                        FailureItem(
                            name=name,
                            kind=kind,
                            message=msg,
                            body=st,
                            source_hint=_extract_source_hint(name + "\n" + msg),
                        )
                    )

    stats = _parse_pytest_stats(clean)
    if not items and not stats:
        return None

    failed_cnt = stats.get("failed", sum(1 for x in items if x.kind == "failure"))
    error_cnt = stats.get("errors", sum(1 for x in items if x.kind == "error"))
    passed_cnt = stats.get("passed")
    skipped_cnt = stats.get("skipped", 0) + stats.get("xfailed", 0)
    total_cnt = (passed_cnt + failed_cnt + error_cnt + skipped_cnt) if passed_cnt is not None else None
    return ParseResult(
        format_name="pytest",
        total=total_cnt,
        passed=passed_cnt,
        failed=failed_cnt,
        errors=error_cnt,
        skipped=skipped_cnt,
        failures=items,
    )


def parse_generic_log(text: str, source_name: str = "log") -> ParseResult:
    """通用构建/运行日志兜底解析：保留报错锚点上下文窗口与日志末尾 30 行。"""
    clean = _strip_ansi(text)
    lines = clean.splitlines()
    windows: list[tuple[int, int]] = []
    for idx, line in enumerate(lines):
        if _GENERIC_ANCHOR_RE.search(line):
            start = max(0, idx - 3)
            end = min(len(lines), idx + 13)
            if windows and start <= windows[-1][1] + 1:
                windows[-1] = (windows[-1][0], max(windows[-1][1], end))
            else:
                windows.append((start, end))

    items: list[FailureItem] = []
    for w_idx, (s, e) in enumerate(windows[:30], start=1):
        chunk = "\n".join(lines[s:e]).strip()
        anchor_line = next((ln.strip() for ln in lines[s:e] if _GENERIC_ANCHOR_RE.search(ln)), lines[s].strip())
        items.append(
            FailureItem(
                name=f"{source_name}#block-{w_idx}",
                kind="error",
                message=anchor_line[:180],
                body=chunk,
                source_hint=_extract_source_hint(chunk),
            )
        )

    tail = "\n".join(lines[-30:]).strip() if lines else ""
    notes = [f"日志末尾摘录（最后 30 行）：\n```\n{tail}\n```"] if tail and not items else []
    return ParseResult(
        format_name="generic",
        failed=0,
        errors=len(items),
        failures=items,
        notes=notes,
    )


def _merge_results(results: list[ParseResult]) -> ParseResult:
    if len(results) == 1:
        return results[0]
    merged = ParseResult(format_name=results[0].format_name)
    totals = [r.total for r in results if r.total is not None]
    passeds = [r.passed for r in results if r.passed is not None]
    merged.total = sum(totals) if len(totals) == len(results) else None
    merged.passed = sum(passeds) if len(passeds) == len(results) else None
    merged.failed = sum(r.failed for r in results)
    merged.errors = sum(r.errors for r in results)
    merged.skipped = sum(r.skipped for r in results)
    for r in results:
        merged.failures.extend(r.failures)
        merged.notes.extend(r.notes)
    return merged


def _parse_sources(sources: list[tuple[str, str]]) -> ParseResult:
    if not sources:
        raise AnalyzeError("未提供任何可分析的日志内容")
    xml_results: list[ParseResult] = []
    other_sources: list[tuple[str, str]] = []

    for name, text in sources:
        if name.lower().endswith(".xml") or _looks_like_junit_xml(text):
            parsed = parse_junit_xml(text)
            if parsed is not None:
                xml_results.append(parsed)
                continue
        other_sources.append((name, text))

    # 归档同时包含 junit.xml 与 console.log 时，以 JUnit XML 为主数据源合并统计，避免重复计数
    if xml_results:
        return _merge_results(xml_results)

    text_results: list[ParseResult] = []
    for name, text in other_sources:
        parsed = parse_pytest_log(text)
        if parsed is not None:
            text_results.append(parsed)
        else:
            text_results.append(parse_generic_log(text, name))
    return _merge_results(text_results)


# ---------------------------------------------------------------- 截断、聚类、源码关联与报告生成


def compact_stack(body: str, full: bool = False) -> str:
    """保头保尾防截丢：保留异常行、[请求/响应/复现]、业务帧及末尾 18 行，只折叠中间第三方框架堆栈。"""
    if full or not body:
        return body
    lines = body.splitlines()
    if len(lines) <= MAX_STACK_LINES and len(body) <= MAX_STACK_CHARS:
        return body

    keep: set[int] = set(range(min(6, len(lines)))) | set(range(max(0, len(lines) - 18), len(lines)))
    for i, ln in enumerate(lines):
        s = ln.strip()
        if (
            s.startswith(("E ", "[请求]", "[响应]", "[复现]", "Caused by:", "AssertionError", "ERROR"))
            or _BIZ_PATH_RE.search(ln.replace("\\", "/"))
            or _PY_FRAME_RE.search(ln.replace("\\", "/"))
        ) and not _THIRD_PARTY_RE.search(ln):
            keep.update(range(max(0, i - 1), min(len(lines), i + 2)))

    out: list[str] = []
    omitted = 0
    for i, ln in enumerate(lines):
        if i in keep:
            if omitted:
                out.append(f"...（已省略中间 {omitted} 行框架内部堆栈，加 --full 查看完整堆栈）...")
                omitted = 0
            out.append(ln)
        else:
            omitted += 1
    if omitted:
        out.append(f"...（已省略 {omitted} 行框架内部堆栈，加 --full 查看完整堆栈）...")
    return "\n".join(out)


def _normalize_signature(text: str) -> str:
    s = _NOISE_TIME_RE.sub("<TIME>", text)
    s = _NOISE_UUID_RE.sub("<ID>", s)
    s = _NOISE_ULID_RE.sub("<ID>", s)
    s = _NOISE_HEX_RE.sub("<ADDR>", s)
    s = _NOISE_NUM_RE.sub("<NUM>", s)
    return re.sub(r"\s+", " ", s).strip()


def cluster_failures(items: list[FailureItem]) -> list[FailureCluster]:
    groups: dict[str, FailureCluster] = {}
    for item in items:
        sig_base = item.message or (item.body.splitlines()[-1] if item.body else item.name)
        hint = f"{item.source_hint[0]}:{item.source_hint[1]}" if item.source_hint else ""
        sig = _normalize_signature(f"{item.kind} | {sig_base}" + (f" @ {hint}" if hint else ""))
        fp = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:10]
        if fp not in groups:
            groups[fp] = FailureCluster(fingerprint=fp, signature=sig, items=[])
        groups[fp].items.append(item)
    return sorted(groups.values(), key=lambda c: len(c.items), reverse=True)


def read_local_source_data(hint: tuple[str, int] | None, radius: int = 6) -> dict[str, Any] | None:
    if not hint:
        return None
    rel_path, line_no = hint
    safe_rel = _safe_rel_source(rel_path)
    if not safe_rel:
        return None
    root_resolved = project_root().resolve()
    target = (root_resolved / safe_rel).resolve()
    if not target.is_relative_to(root_resolved) or not target.is_file():
        return None
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if not (1 <= line_no <= len(lines)):
        return None
    start = max(1, line_no - radius)
    end = min(len(lines), line_no + radius)
    return {
        "path": safe_rel,
        "line": line_no,
        "lines": [{"num": i, "text": _redact_text(lines[i - 1]), "target": i == line_no} for i in range(start, end + 1)],
    }


def _read_local_source_snippet(hint: tuple[str, int] | None, radius: int = 6) -> str:
    data = read_local_source_data(hint, radius=radius)
    if not data:
        return ""
    snippet = [f"{'>>>' if x['target'] else '   '} {x['num']:4d} | {x['text']}" for x in data["lines"]]
    return f"本地源码 `{data['path']}:{data['line']}`：\n```python\n" + "\n".join(snippet) + "\n```"


def _find_ui_diagnostics(items: list[FailureItem]) -> list[str]:
    ui_dir = project_root() / "reports" / "ui"
    if not ui_dir.is_dir():
        return []
    md_files = list(ui_dir.glob("*.md"))
    if not md_files:
        return []
    matched: list[str] = []
    seen: set[Path] = set()
    for item in items:
        short_name = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", item.name.split("::")[-1].split("[")[0]).strip("_")
        if not short_name:
            continue
        for md in md_files:
            if md in seen or short_name not in md.name:
                continue
            seen.add(md)
            matched.append(f"### UI 失败诊断 `{md.name}`\n" + md.read_text(encoding="utf-8", errors="replace").strip())
            if len(matched) >= 5:
                return matched
    return matched


def render_report(parsed: ParseResult, source_desc: str, *, full: bool = False) -> tuple[str, str]:
    clusters = cluster_failures(parsed.failures)
    lines: list[str] = [
        "# 流水线日志诊断包",
        "",
        "> **给 AI / 本地大模型的分析指引**：请严格基于下列脱敏证据包输出 **5 段式根因报告**：",
        "> 1. 全局总览与故障聚类（区分系统性雪崩 vs 单点失败）；",
        "> 2. 根因定性（`环境/基础设施`、`被测系统疑似 Bug`、`测试脚本/数据`、`流水线配置/鉴权` 四选一并给证据）；",
        "> 3. 关键证据链（附出错代码行/接口响应/前端报错）；",
        "> 4. 可执行修复或提单建议（严禁建议放宽或删减业务断言）；",
        "> 5. 修复优先级建议。",
        "",
        "## 一、执行总览",
        f"- **日志来源**：{source_desc}（识别格式：`{parsed.format_name}`）",
        f"- **统计汇总**：总计 {parsed.total if parsed.total is not None else '未知'} | "
        f"通过 {parsed.passed if parsed.passed is not None else '未知'} | "
        f"失败 {parsed.failed} | 错误 {parsed.errors} | 跳过 {parsed.skipped}",
        f"- **失败聚类数**：{len(clusters)} 簇（共 {len(parsed.failures)} 条异常记录）",
        "",
    ]

    if clusters:
        lines += [
            "## 二、故障指纹聚类表（按影响面降序）",
            "| 序号 | 指纹 | 影响数 | 代表用例 | 核心报错摘要 |",
            "|---|---|---|---|---|",
        ]
        for idx, c in enumerate(clusters, start=1):
            rep_name = c.items[0].name.replace("|", "\\|")
            sig = c.signature[:120].replace("|", "\\|")
            lines.append(f"| {idx} | `{c.fingerprint}` | {len(c.items)} | `{rep_name}` | `{sig}` |")
        lines.append("")

        show_clusters = clusters if full else clusters[:MAX_CLUSTERS_DETAIL]
        lines.append("## 三、代表性故障详情")
        if not full and len(clusters) > MAX_CLUSTERS_DETAIL:
            lines.append(f"> 注：为控制上下文体积，仅展开影响面 Top {MAX_CLUSTERS_DETAIL} 簇详情，其余 {len(clusters) - MAX_CLUSTERS_DETAIL} 簇见上方聚类表；加 `--full` 可展开全部。")
        lines.append("")

        for idx, c in enumerate(show_clusters, start=1):
            lines.append(f"### 簇 #{idx}（指纹 `{c.fingerprint}` · 影响 {len(c.items)} 条）")
            listed = [x.name for x in c.items[:10]]
            suffix = f" ... 等共 {len(c.items)} 条" if len(c.items) > 10 else ""
            lines.append("- **受影响用例**：" + "、".join(f"`{n}`" for n in listed) + suffix)
            rep = c.items[0]
            stack = compact_stack(rep.body, full=full)
            lines += ["", "```text", stack, "```", ""]
            if snippet := _read_local_source_snippet(rep.source_hint):
                lines += [snippet, ""]

        ui_diags = _find_ui_diagnostics(parsed.failures)
        if ui_diags:
            lines += ["## 四、关联前端 UI 诊断", "", *ui_diags, ""]
    elif parsed.notes:
        lines += ["## 二、日志关键摘录", *parsed.notes, ""]
    else:
        lines += ["## 二、结论", "未在日志中检测到失败用例或异常报错特征。", ""]

    report_text = _redact_text("\n".join(lines).rstrip() + "\n")
    summary_lines = [
        f"analyze：格式={parsed.format_name} | 失败={parsed.failed} | 错误={parsed.errors} | 聚类={len(clusters)} 簇"
    ]
    for idx, c in enumerate(clusters[:5], start=1):
        summary_lines.append(f"  #{idx} [{len(c.items)}条] {c.signature[:90]}")
    terminal_summary = _redact_text("\n".join(summary_lines))
    return report_text, terminal_summary


def build_analysis_snapshot(
    parsed: ParseResult,
    source_desc: str,
    report_text: str,
    *,
    full: bool = False,
) -> dict[str, Any]:
    clusters = cluster_failures(parsed.failures)
    out_clusters: list[dict[str, Any]] = []
    for c in clusters if full else clusters[:MAX_CLUSTERS_DETAIL]:
        rep = c.items[0]
        src_data = read_local_source_data(rep.source_hint)
        out_clusters.append({
            "fingerprint": c.fingerprint,
            "signature": _redact_text(c.signature),
            "count": len(c.items),
            "items": [{"name": _redact_text(x.name), "kind": x.kind, "message": _redact_text(x.message)} for x in c.items[:15]],
            "stack": _redact_text(compact_stack(rep.body, full=full)),
            "source": src_data,
        })
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_desc": _redact_text(source_desc),
        "format_name": parsed.format_name,
        "stats": {
            "total": parsed.total,
            "passed": parsed.passed,
            "failed": parsed.failed,
            "errors": parsed.errors,
            "skipped": parsed.skipped,
            "cluster_count": len(clusters),
            "failure_count": len(parsed.failures),
        },
        "clusters": out_clusters,
        "notes": [_redact_text(n) for n in parsed.notes],
        "markdown": report_text,
    }


def main(
    target: str | None = None,
    *,
    latest: bool = False,
    auth: str | None = None,
    out: str | None = None,
    full: bool = False,
) -> int:
    dest = Path(out) if out else project_root() / "reports" / "ci_analysis.md"
    if not dest.is_absolute():
        dest = project_root() / dest

    try:
        sources = _collect_sources(target, latest=latest, auth=auth, out_path=dest)
        parsed = _parse_sources(sources)
        source_desc = "latest (--latest)" if latest else (target or "-")
        report_text, summary = render_report(parsed, source_desc, full=full)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(report_text, encoding="utf-8")
        snap_dir = project_root() / "reports" / ".caseflow"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap = build_analysis_snapshot(parsed, source_desc, report_text, full=full)
        (snap_dir / "last_analyze.json").write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
        print(summary)
        print(f"[OK] 诊断包已生成：{dest}（约 {len(report_text) // 2} token）")
        return 0
    except AnalyzeError as e:
        print(f"[FAIL] {e}")
        return 1
