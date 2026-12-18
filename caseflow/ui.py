"""Playwright UI 提效工具：半自动保存登录态、DOM 瘦身（喂给 AI 写 Page Object）、登录态注入、失败诊断。

    caseflow auth https://test.example.com/login           # 手动登录一次（验证码也手动过），保存登录态
    caseflow dom  https://test.example.com/orders          # 输出单页交互元素骨架，贴给 AI 写 PO
    caseflow dom  https://test.example.com -i              # 交互式连抓多页（先走完加购等上游操作，再回车抓结算页）
"""
from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from caseflow.config import ConfigError, project_root, setting


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except ModuleNotFoundError:
        raise ConfigError('当前环境未安装 Playwright UI 依赖，请先运行：pip install "caseflow[ui]" && playwright install chromium') from None

# 只收集能交互 / 能断言的元素；输出给 AI 的每一行都是一个候选定位器
_COLLECT_JS = r"""
(root) => {
  const sel = 'a,button,input,select,textarea,[role],[data-testid],[data-test],[data-qa],[contenteditable="true"],label,h1,h2,h3,table,form,dialog,canvas';
  const out = [];
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const text = (el) => (el.innerText || el.value || '').replace(/\s+/g, ' ').trim().slice(0, 60);
  const collectEl = (el, inShadow) => {
    if (!visible(el)) return;
    const tag = el.tagName.toLowerCase();
    const a = {};
    for (const k of ['id','name','type','role','placeholder','aria-label','title','href','data-testid','data-test','data-qa','for']) {
      const v = el.getAttribute(k);
      if (v && !(k === 'id' && /\d{4,}|^[a-f0-9-]{16,}$/.test(v))) a[k] = v.slice(0, 80);
    }
    if (tag === 'select') a.options = [...el.options].slice(0, 8).map(o => o.text.trim()).join('|');
    if (tag === 'table') a.headers = [...el.querySelectorAll('th')].slice(0, 10).map(th => th.innerText.trim()).join('|');
    if (tag === 'canvas') {
      const r = el.getBoundingClientRect();
      a.size = `${Math.round(r.width)}x${Math.round(r.height)}`;
    }
    if (el.disabled) a.disabled = 'true';
    if (inShadow) a.shadow = 'true';
    const t = ['table','form','canvas'].includes(tag) ? '' : text(el);
    out.push({tag, attrs: a, text: t});
  };
  const walk = (node, inShadow) => {
    if (!node || out.length >= 400) return;
    for (const el of node.querySelectorAll('*')) {
      if (out.length >= 400) break;
      if (el.matches(sel)) collectEl(el, inShadow);
      if (el.shadowRoot) walk(el.shadowRoot, true);
    }
  };
  walk(root, false);
  return out;
}
"""


def _format_elements(items: list[dict]) -> list[str]:
    lines = []
    for it in items:
        attrs = " ".join(f'{k}="{v}"' for k, v in it["attrs"].items())
        lines.append(f"- {it['tag']} | {attrs} | {it['text']}".rstrip(" |"))
    return lines


def _safe_aria(root, limit: int = 8000, timeout: int | None = None) -> str:
    try:
        try:
            snap = root.aria_snapshot(timeout=timeout) if timeout is not None else root.aria_snapshot()
        except TypeError:
            snap = root.aria_snapshot()
        return (snap or "")[:limit]
    except Exception:  # 老版本 Playwright 没有 aria_snapshot
        return ""


def _frame_selector(frame) -> str:
    try:
        el = frame.frame_element()
        for attr in ("data-testid", "data-test", "name", "id", "title"):
            val = el.get_attribute(attr)
            if val and not (attr == "id" and re.search(r"\d{4,}|^[a-f0-9-]{16,}$", val)):
                return f'iframe[{attr}="{val}"]'
        if frame.name:
            return f'iframe[name="{frame.name}"]'
        if src := el.get_attribute("src"):
            return f'iframe[src*="{src[:60]}"]'
    except Exception:
        pass
    return f'iframe[url="{frame.url[:60]}"]' if getattr(frame, "url", "") else "iframe"


def _collect_frames(page) -> list[str]:
    if not hasattr(page, "frames") or not hasattr(page, "main_frame"):
        return []
    out: list[str] = []
    for frame in page.frames:
        if frame == page.main_frame or frame.is_detached():
            continue
        try:
            el = frame.frame_element()
            if not el.is_visible():
                continue
            box = el.bounding_box()
            if not box or box["width"] < 10 or box["height"] < 10:
                continue
        except Exception:
            continue
        hint = _frame_selector(frame)
        body = frame.locator("body").first
        try:
            items = body.evaluate(_COLLECT_JS, timeout=3000)
        except Exception:
            items = []
        aria = _safe_aria(body, limit=3000, timeout=3000)
        if not items and not aria:
            out += ["", f"## iframe：{hint}（未抓到元素：可能仍在加载或受跨域/沙箱限制，可改用 caseflow dom -i 或 playwright codegen）"]
            continue
        out += ["", f"## iframe：{hint}（需用 page.frame_locator('{hint}') 定位）"]
        out += _format_elements(items)
        if aria:
            out += ["", "```yaml", aria, "```"]
    return out


def slim_dom(page, selector: str = "body") -> str:
    """把当前页面压缩成「交互元素清单 + 无障碍树」，通常 1~3k token，足够 AI 写出稳定定位器。"""
    root = page.locator(selector).first
    items = root.evaluate(_COLLECT_JS)
    lines = [f"# 页面：{page.title()}", f"URL：{page.url}", "", "## 交互元素（tag | 属性 | 文本）"]
    lines += _format_elements(items)
    if aria := _safe_aria(root):
        lines += ["", "## 无障碍树（get_by_role / get_by_label 的依据）", "```yaml", aria, "```"]
    lines += _collect_frames(page)
    lines += ["", "> 定位器优先级：get_by_test_id > get_by_role(name=) > get_by_label > get_by_placeholder > 稳定 id/name；",
              "> 避开动态 id、nth()、样式类名；以上内容由 caseflow dom 生成，元素以真实页面为准。"]
    return "\n".join(lines)


def _launch(p, headless: bool):
    channel = setting("ui", "channel")
    if channel:
        return p.chromium.launch(headless=headless, channel=channel)
    try:
        return p.chromium.launch(headless=headless)
    except Exception as e:
        if "Executable doesn't exist" not in str(e):
            raise
        for fallback in ("chrome", "msedge"):
            try:
                return p.chromium.launch(headless=headless, channel=fallback)
            except Exception:
                continue
        raise e


def auth_path(name: str = "user") -> Path:
    return project_root() / setting("ui", "auth_dir", default=".auth") / f"{name}.json"


def capture_auth(url: str, name: str = "user") -> Path:
    """打开有界面的浏览器，你手动登录（含验证码），回到终端按回车，保存登录态到 .auth/<name>.json。"""
    sync_playwright = _require_playwright()

    out = auth_path(name)
    out.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = _launch(p, headless=False)
        context = browser.new_context()
        page = context.new_page()
        page.goto(url)
        input("在浏览器里完成登录（验证码也手动过），看到登录后的页面后回到这里按回车…")
        context.storage_state(path=str(out))
        browser.close()
    return out


def extract_dom(url: str | None = None, auth: str | None = None, selector: str = "body",
                html_file: str | None = None, wait: str | None = None) -> str:
    """打开页面（可带登录态）并输出瘦身 DOM。html_file 用于离线页面。"""
    sync_playwright = _require_playwright()

    with sync_playwright() as p:
        browser = _launch(p, headless=True)
        state = auth or (str(auth_path()) if auth_path().is_file() else None)
        context = browser.new_context(**({"storage_state": state} if state and url else {}))
        page = context.new_page()
        if html_file:
            page.set_content(Path(html_file).read_text(encoding="utf-8"), wait_until="load")
        else:
            page.goto(url, wait_until="networkidle")
        if wait:
            page.locator(wait).first.wait_for()
        text = slim_dom(page, selector)
        browser.close()
    return text


def _format_dom_doc(text: str, note: str = "") -> str:
    note = note.strip()
    return f"> **检查点备忘**：{note}\n\n{text}" if note else text


def capture_dom_interactive(url: str, auth: str | None = None, selector: str = "body",
                            out_dir: str = "reports/dom") -> list[Path]:
    """打开有界面浏览器，手动走完上游业务操作（如登录 → 加购 → 打开弹窗）再抓取当前页瘦身 DOM，输入 q 结束。"""
    sync_playwright = _require_playwright()

    dest = Path(out_dir)
    if not dest.is_absolute():
        dest = project_root() / dest
    dest.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    with sync_playwright() as p:
        browser = _launch(p, headless=False)
        state = auth or (str(auth_path()) if auth_path().is_file() else None)
        context = browser.new_context(**({"storage_state": state} if state else {}))
        page = context.new_page()
        page.goto(url)
        print("浏览器已打开：请手动操作到目标页面/前置状态（例如先加购再进结算页），然后回终端抓取。")
        idx = 1
        while True:
            try:
                raw = input(f"输入页面名称保存 DOM（回车默认 page_{idx}，输入 q 退出）：").strip()
            except EOFError:
                break
            if raw.lower() in ("q", "quit", "exit"):
                break
            name = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", raw).strip("_") or f"page_{idx}"
            try:
                note = input("本页操作意图 / 看到什么算成功（可选，直接回车跳过）：").strip()
            except EOFError:
                note = ""
            try:
                text = slim_dom(page, selector)
            except Exception as e:
                print(f"[FAIL] 抓取失败（可切回目标页后再试）：{e}")
                continue
            doc = _format_dom_doc(text, note)
            target = dest / f"{name}.md"
            target.write_text(doc, encoding="utf-8")
            saved.append(target)
            print(f"[OK] 已保存 {target}（约 {len(doc) // 2} token）")
            idx += 1
        browser.close()
    return saved


def inject_storage(page, url: str, local_storage: dict[str, str] | None = None,
                   cookies: list[dict] | None = None) -> None:
    """把接口登录拿到的 Token / Cookie 直接写进浏览器，跳过 UI 登录页（接口→UI 衔接用）。"""
    if cookies:
        page.context.add_cookies(cookies)
    if local_storage:
        t, c = urlparse(url), urlparse(page.url)
        if (c.scheme, c.netloc) != (t.scheme, t.netloc):
            page.goto(url)
        page.evaluate(
            "(items) => { for (const [k, v] of Object.entries(items)) localStorage.setItem(k, v); }",
            local_storage,
        )


def context_args(name: str = "user") -> dict:
    """给 conftest 的 browser_context_args 用：带上 base_url，和已保存的登录态（有就用）。"""
    args = {}
    if base := setting("ui", "base_url"):
        args["base_url"] = base
    state = auth_path(name)
    if state.is_file():
        args["storage_state"] = str(state)
    return args


def canvas_hash(locator, *, stable_ms: int = 150, timeout_ms: int = 5000) -> str:
    """校验 `<canvas>` 可见且宽高 > 0，等待动画静止（连续两帧哈希一致）后返回；超过 `timeout_ms` 仍在变动则返回最新帧哈希（兼容实时跳动图表）。"""
    locator.wait_for(state="visible", timeout=timeout_ms)
    box = locator.bounding_box()
    if not box or box["width"] <= 0 or box["height"] <= 0:
        raise AssertionError("canvas 不可见或宽高为 0")

    def _snap() -> str:
        try:
            raw = locator.evaluate("el => el.toDataURL('image/png')").encode("utf-8")
        except Exception:  # 跨域画布等情况降级用截图计算
            raw = locator.screenshot()
        return hashlib.sha256(raw).hexdigest()

    prev = _snap()
    if stable_ms <= 0:
        return prev
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        locator.page.wait_for_timeout(stable_ms)
        curr = _snap()
        if curr == prev:
            return curr
        prev = curr
    return prev
