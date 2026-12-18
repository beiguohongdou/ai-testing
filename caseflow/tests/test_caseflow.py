"""caseflow 框架离线自检：不依赖外网，覆盖配置、运行时、数据驱动、UI DOM/诊断、变异检查、导出与脚手架。"""
from __future__ import annotations

import csv
import importlib
import json
import os
import re
import subprocess
import sys
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from caseflow import analyze, config, data, export, guard, mutate, plugin, report, runtime, scaffold, skill, ui
from caseflow.config import ConfigError, env, setting
from caseflow.runtime import Client, Resp, client, diff_response, dig, fill, gen, on_fail, to_curl


# ---------------------------------------------------------------- 本地 Mock 服务

class _MockState:
    def __init__(self):
        self.login_calls = 0
        self.echo_calls = 0
        self.items: dict[str, dict] = {"1": {"id": "1", "name": "初始商品", "price": 10}}
        self.seq = 1


def _start_mock_server():
    state = _MockState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _read_json(self) -> dict:
            n = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(n).decode("utf-8") if n else "{}"
            return json.loads(raw or "{}")

        def _send(self, status: int, body, ctype: str = "application/json; charset=utf-8"):
            raw = (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            payload = self._read_json()
            if self.path == "/api/login":
                state.login_calls += 1
                if payload.get("username") == "alice" and payload.get("password") == "Secret#123":
                    return self._send(200, {"code": 0, "msg": "ok", "data": {"token": "tok-alice"}})
                return self._send(200, {"code": 10001, "msg": "账号或密码错误", "data": None})
            if self.path == "/api/items":
                if self.headers.get("Authorization") != "Bearer tok-alice":
                    return self._send(401, {"code": 401, "msg": "未登录", "data": None})
                name = payload.get("name", "")
                if not name:
                    return self._send(200, {"code": 10002, "msg": "名称不能为空", "data": None})
                state.seq += 1
                iid = str(state.seq)
                item = {"id": iid, "name": name, "price": payload.get("price", 0),
                        "sign": self.headers.get("X-Sign", "")}
                state.items[iid] = item
                return self._send(200, {"code": 0, "msg": "ok", "data": item})
            return self._send(404, {"code": 404, "msg": "not found"})

        def do_GET(self):
            if self.path == "/api/echo":
                state.echo_calls += 1
                return self._send(200, {
                    "code": 0, "msg": "ok",
                    "data": {
                        "1001": {"name": "数字键"},
                        "items": [{"id": 10}, {"id": 20}],
                        "tags": ["a", "b", "c"],
                        "flag": True,
                        "count": 5,
                        "note": "hello-world-2026",
                        "empty": None,
                    },
                })
            if self.path == "/api/fail-endpoint":
                return self._send(500, {"code": 500, "msg": "boom"})
            if self.path == "/ui-fail":
                html = """<!doctype html><html><head><meta charset="utf-8"><title>诊断页</title></head>
                <body>
                  <button data-testid="boom-btn" onclick="for (let i = 0; i < 5; i++) console.error('ui-boom'); fetch('/api/fail-endpoint');">点我报错</button>
                  <div id="status">ok</div>
                </body></html>"""
                return self._send(200, html, "text/html; charset=utf-8")
            if self.path.startswith("/api/items/"):
                iid = self.path.rsplit("/", 1)[-1]
                if iid in state.items:
                    return self._send(200, {"code": 0, "msg": "ok", "data": state.items[iid]})
                return self._send(200, {"code": 10404, "msg": "不存在", "data": None})
            return self._send(404, {"code": 404, "msg": "not found"})

        def do_DELETE(self):
            if self.path.startswith("/api/items/"):
                iid = self.path.rsplit("/", 1)[-1]
                state.items.pop(iid, None)
                return self._send(200, {"code": 0, "msg": "deleted", "data": None})
            return self._send(404, {"code": 404, "msg": "not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, state, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture(scope="module")
def mock_srv():
    srv, state, url = _start_mock_server()
    yield state, url
    srv.shutdown()
    srv.server_close()


@pytest.fixture()
def demo_proj(tmp_path, monkeypatch, mock_srv):
    state, url = mock_srv
    state.login_calls = 0
    (tmp_path / "caseflow.yaml").write_text(
        f"""
api:
  base_url: ${{API_BASE_URL}}
  envelope: {{code: code, ok: 0, msg: msg, data: data}}
  login:
    method: POST
    path: /api/login
    user_field: username
    password_field: password
    token_path: data.token
  roles:
    user: {{user: "${{USER_NAME}}", password: "${{USER_PASSWORD}}"}}
ui:
  base_url: {url}
  auth_dir: .auth
""",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        f'API_BASE_URL={url}\nUSER_NAME=alice\nUSER_PASSWORD="Secret#123"\nFROM_DOTENV=dot\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CASEFLOW_PROJECT", str(tmp_path))
    monkeypatch.delenv("API_BASE_URL", raising=False)
    monkeypatch.delenv("FROM_DOTENV", raising=False)
    config.reset()
    runtime.reset_clients()
    yield tmp_path, state, url
    config.reset()
    runtime.reset_clients()


# ---------------------------------------------------------------- config

def test_config_env_priority_and_errors(demo_proj, monkeypatch):
    root, _, _ = demo_proj
    assert env("FROM_DOTENV") == "dot"
    monkeypatch.setenv("FROM_DOTENV", "sys")
    assert env("FROM_DOTENV") == "sys"
    assert setting("api", "timeout") == 15  # 默认值合并

    (root / "caseflow.yaml").write_text("api: {}\nbad_key: 1\n", encoding="utf-8")
    config.reset()
    with pytest.raises(ConfigError, match="bad_key"):
        config.config()

    (root / "caseflow.yaml").write_text("api:\n  base_url: ${NO_SUCH_VAR}\n", encoding="utf-8")
    config.reset()
    with pytest.raises(ConfigError, match="NO_SUCH_VAR"):
        setting("api", "base_url")


# ---------------------------------------------------------------- runtime

def test_client_caches_login_per_role_and_supports_fresh(demo_proj):
    _, state, _ = demo_proj
    c1 = client("user")
    c2 = client("user")
    assert c1 is c2
    assert state.login_calls == 1
    c3 = client("user", fresh=True)
    assert c3 is not c1
    assert state.login_calls == 2


def test_envelope_and_all_expect_operators(demo_proj):
    api = client(None)
    r = api.get("/api/echo").expect_ok().expect_code(0)
    assert r.code == 0 and r.msg == "ok" and isinstance(r.data, dict)
    assert dig(r.body, "data.1001.name") == "数字键"
    assert dig(r.body, "data.items.0.id") == 10

    r.expect("data.1001.name", eq="数字键", ne="其他", contains="字", not_contains="abc", type="str")
    r.expect("data.count", gt=4, ge=5, lt=6, le=5, type="int")
    r.expect("data.flag", eq=True, type="bool")
    r.expect("data.tags", len=3, len_gt=2, len_ge=3, contains="b", not_contains="z", type="list")
    r.expect("data.note", regex=r"^hello-\w+-2026$")
    r.expect("data.empty", type="null", exists=True)
    r.expect("data.not_here", exists=False)
    r.expect("code", **{"in": [0, 1], "not_in": [2, 3]})

    with pytest.raises(AssertionError, match=r"(?s)\[请求\].*\[响应\].*\[复现\] curl"):
        r.expect("data.count", eq=999)


def test_before_request_hook_and_on_fail(demo_proj, monkeypatch):
    root, _, _ = demo_proj
    (root / "my_hooks.py").write_text(
        "def sign(method, url, kw):\n"
        "    h = dict(kw.get('headers') or {})\n"
        "    h['X-Sign'] = f'{method}-signed'\n"
        "    kw['headers'] = h\n"
        "    return kw\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(root))
    raw_cfg = (root / "caseflow.yaml").read_text(encoding="utf-8")
    (root / "caseflow.yaml").write_text(raw_cfg.replace("api:\n", "api:\n  hook: my_hooks:sign\n"), encoding="utf-8")
    config.reset()
    runtime.reset_clients()

    api = client("user")
    r = api.post("/api/items", json={"name": "hooked", "price": 5}).expect_ok()
    r.expect("data.sign", eq="POST-signed")

    with pytest.raises(AssertionError, match=r"\[复现\] curl"):
        with on_fail(r):
            assert r.data["name"] == "wrong"


def test_prod_host_safety_lock_and_curl_redaction(demo_proj, monkeypatch):
    called = []
    monkeypatch.setattr(
        requests.Session, "request",
        lambda self, m, u, **kw: called.append((m, u)) or type("R", (), {
            "status_code": 200, "text": "{}", "headers": {}, "request": None, "json": lambda self: {},
        })(),
    )
    api = Client(None, base_url="https://api.prod.example.com")
    with pytest.raises(ConfigError, match="拒绝向疑似生产环境"):
        api.post("/orders", json={"x": 1})
    api.get("/orders")
    assert called == [("GET", "https://api.prod.example.com/orders")]

    monkeypatch.setenv("CASEFLOW_ALLOW_PROD", "1")
    api.post("/orders", json={"x": 1})
    assert len(called) == 2

    req = requests.Request(
        "POST", "http://demo.test/login",
        headers={"Authorization": "Bearer secret-tok", "X-Other": "1"},
        json={"username": "alice", "password": "Secret#123"},
    ).prepare()
    masked = to_curl(req)
    assert "secret-tok" not in masked and "Secret#123" not in masked and "<REDACTED>" in masked
    monkeypatch.setenv("CASEFLOW_CURL_RAW", "1")
    raw_curl = to_curl(req)
    assert "secret-tok" in raw_curl and "Secret#123" in raw_curl


def test_generators_and_fill_types(demo_proj):
    assert re.fullmatch(r"[0-9a-f]{10}", gen.unique(10))
    assert re.fullmatch(r"[0-9a-f-]{36}", gen.uuid())
    assert re.fullmatch(r"1[3-9]\d{9}", gen.phone())
    assert isinstance(gen.timestamp("ms"), int) and gen.timestamp("ms") > gen.timestamp("s") * 100
    assert gen.today("-1y", date(2024, 2, 29)) == "2023-02-28"
    assert gen.today("+1m", date(2026, 1, 31)) == "2026-02-28"
    assert len(gen.now()) == 19
    assert len(gen.text(25)) == 25 and gen.text(10) == "0123456789"
    assert re.fullmatch(r"[a-z]{12}", gen.alpha(12))
    assert re.fullmatch(r"\d{6}", gen.digits(6))

    filled = fill({"ts": "${timestamp:s}", "u": "user_${v}", "n": "${len:5}"}, {"v": "abc"})
    assert isinstance(filled["ts"], int)
    assert filled["u"] == "user_abc" and filled["n"] == "01234"


# ---------------------------------------------------------------- data

def test_data_driven_run_and_validation_rules(demo_proj):
    root, _, _ = demo_proj
    (root / "data").mkdir()
    yml = root / "data" / "items.yaml"
    yml.write_text(
        """
api: POST /api/items
role: user
cases:
  - id: TC-01
    title: 正常创建商品
    vars: {name: "item_${unique}"}
    json: {name: "${name}", price: 12}
    expect:
      ok: true
      body:
        data.name: "${name}"
        data.id: {exists: true}
  - id: TC-02
    title: 名称为空报错
    json: {name: "", price: 12}
    expect:
      code: 10002
      body: {msg: {contains: 名称}}
  - id: TC-03
    title: 待校准用例
    json: {name: "x", price: -1}
    expect: {ok: true}
    xfail: 待实测
  - id: TC-04
    title: 跳过用例
    json: {name: "y"}
    expect: {ok: true}
    skip: 暂不执行
""",
        encoding="utf-8",
    )
    params = data.load_cases("data/items.yaml")
    assert len(params) == 4
    assert params[0].id == "TC-01 正常创建商品"
    assert any(m.name == "xfail" for m in params[2].marks)
    assert any(m.name == "skip" for m in params[3].marks)

    r1 = data.run_case(params[0].values[0])
    assert r1.data["name"].startswith("item_")
    data.run_case(params[1].values[0])

    # 假绿拦截：只写 status 且没填 no_body_reason
    bad_fake = root / "data" / "bad_fake.yaml"
    bad_fake.write_text("api: GET /api/echo\ncases:\n  - id: B1\n    title: 假绿\n    expect: {status: 200}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="假绿风险"):
        data.read_cases(bad_fake)

    # no_body_reason 可放行纯 status
    ok_nobody = root / "data" / "ok_nobody.yaml"
    ok_nobody.write_text(
        "api: GET /api/echo\ncases:\n  - id: B2\n    title: 允许\n    no_body_reason: 无响应体\n    expect: {status: 200}\n",
        encoding="utf-8",
    )
    assert len(data.read_cases(ok_nobody)) == 1

    # 明文子串密码拦截
    bad_secret = root / "data" / "bad_secret.yaml"
    bad_secret.write_text(
        "api: POST /api/items\ncases:\n  - id: S1\n    title: 泄密\n"
        '    headers: {Authorization: "Bearer Secret#123"}\n    expect: {ok: true}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="明文"):
        data.read_cases(bad_secret)

    # 重复 id 与未知字段拦截
    bad_dup = root / "data" / "bad_dup.yaml"
    bad_dup.write_text(
        "api: GET /api/echo\ncases:\n  - id: D1\n    title: a\n    expect: {ok: true}\n"
        "  - id: D1\n    title: b\n    oops: 1\n    expect: {ok: true}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="oops|重复"):
        data.read_cases(bad_dup)

    # base_json + drop + xfail_strict
    base_yml = root / "data" / "base_drop.yaml"
    base_yml.write_text(
        """
api: POST /api/items
role: user
base_json:
  name: "base_${unique}"
  price: 20
cases:
  - id: TC-BASE-01
    title: 覆盖字段
    json: {price: 30}
    expect: {ok: true, body: {data.price: 30}}
  - id: TC-BASE-02
    title: drop删除字段
    drop: [name]
    expect: {code: 10002, body: {msg: {contains: 名称}}}
  - id: TC-BASE-03
    title: 严格已知缺陷
    xfail_strict: 缺陷单-123
    expect: {ok: true}
""",
        encoding="utf-8",
    )
    b_params = data.load_cases(base_yml)
    assert b_params[0].values[0].json["price"] == 30 and "name" in b_params[0].values[0].json
    assert "name" not in b_params[1].values[0].json and b_params[1].values[0].json["price"] == 20
    data.run_case(b_params[0].values[0])
    data.run_case(b_params[1].values[0])
    xf_mark = next(m for m in b_params[2].marks if m.name == "xfail")
    assert xf_mark.kwargs["strict"] is True

    # base_json 明文密码拦截 & xfail/xfail_strict 互斥
    bad_base = root / "data" / "bad_base.yaml"
    bad_base.write_text(
        'api: POST /api/items\nbase_json: {pwd: "Secret#123"}\ncases:\n  - id: BS1\n    title: a\n    expect: {ok: true}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="明文"):
        data.read_cases(bad_base)

    bad_xf = root / "data" / "bad_xf.yaml"
    bad_xf.write_text(
        "api: GET /api/echo\ncases:\n  - id: XF1\n    title: 互斥\n    xfail: a\n    xfail_strict: b\n    expect: {ok: true}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="二选一"):
        data.read_cases(bad_xf)


# ---------------------------------------------------------------- UI & plugin

def test_extract_dom_filters_hidden_and_dynamic_ids(tmp_path):
    pytest.importorskip("playwright.sync_api")
    html = tmp_path / "sample.html"
    html.write_text(
        """<!doctype html><html><head><title>下单页</title></head><body>
        <h1>确认订单</h1>
        <input id="username" placeholder="收货人" />
        <button id="btn-987654" data-testid="submit-order">提交订单</button>
        <button style="display:none">隐藏按钮</button>
        </body></html>""",
        encoding="utf-8",
    )
    out = ui.extract_dom(html_file=str(html))
    assert "确认订单" in out
    assert 'data-testid="submit-order"' in out
    assert "btn-987654" not in out
    assert "隐藏按钮" not in out
    assert "无障碍树" in out


def _browser_args() -> list[str]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        try:
            p.chromium.launch(headless=True).close()
            return []
        except Exception as e:
            if "Executable doesn't exist" not in str(e):
                raise
        for ch in ("chrome", "msedge"):
            try:
                p.chromium.launch(headless=True, channel=ch).close()
                return ["--browser-channel", ch]
            except Exception:
                continue
    return []


def test_ui_plugin_saves_failure_diagnostics(demo_proj, mock_srv):
    pytest.importorskip("playwright.sync_api")
    pytest.importorskip("pytest_playwright")
    root, _, url = demo_proj
    _, _ = mock_srv
    (root / "conftest.py").write_text('pytest_plugins = ["caseflow.plugin"]\n', encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_ui_diag.py").write_text(
        f"""from playwright.sync_api import expect

def test_fail_diag(page):
    page.goto({url!r} + "/ui-fail")
    page.get_by_test_id("boom-btn").click()
    page.wait_for_timeout(150)
    expect(page.locator("#status")).to_have_text("never-match", timeout=300)
""",
        encoding="utf-8",
    )
    res = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_ui_diag.py", "-q", "-p", "no:cacheprovider",
         "--rootdir", str(root), *_browser_args()],
        cwd=root, env={**os.environ, "CASEFLOW_PROJECT": str(root)}, capture_output=True, text=True,
    )
    assert res.returncode != 0
    diag_dir = root / "reports" / "ui"
    mds = list(diag_dir.glob("*.md"))
    pngs = list(diag_dir.glob("*.png"))
    assert len(mds) == 1 and len(pngs) == 1
    content = mds[0].read_text(encoding="utf-8")
    assert "500 GET" in content and "/api/fail-endpoint" in content
    assert "(×5) [error] ui-boom" in content and content.count("ui-boom") == 1


# ---------------------------------------------------------------- mutate

def test_mutate_detects_weak_and_passes_strong(demo_proj, capsys):
    root, _, _ = demo_proj
    (root / "data").mkdir(exist_ok=True)
    (root / "tests" / "api").mkdir(parents=True, exist_ok=True)
    (root / "data" / "mut_cases.yaml").write_text(
        """
api: POST /api/items
role: user
cases:
  - id: TC-STRONG-01
    title: 强断言
    json: {name: "strong_${unique}", price: 10}
    expect:
      ok: true
      status: 200
      body: {data.id: {exists: true}}
  - id: TC-WEAK-01
    title: 假绿只看status
    no_body_reason: 故意写弱用于自检
    json: {name: "weak_${unique}", price: 10}
    expect: {status: 200}
""",
        encoding="utf-8",
    )
    (root / "tests" / "api" / "test_strong.py").write_text(
        """from caseflow import client

def test_strong_flow():
    \"\"\"TC-STRONG-02 强断言流\"\"\"
    api = client("user")
    api.post("/api/items", json={"name": "s2", "price": 1}).expect_ok().expect("data.id", exists=True)
""",
        encoding="utf-8",
    )
    (root / "tests" / "api" / "test_mixed.py").write_text(
        """import pytest
from caseflow import load_cases, run_case

@pytest.mark.parametrize("case", load_cases("data/mut_cases.yaml"))
def test_mut(case):
    run_case(case)
""",
        encoding="utf-8",
    )
    assert mutate.main(["tests/api/test_strong.py"]) == 0
    capsys.readouterr()
    assert mutate.main(["tests/api"]) == 1
    out = capsys.readouterr().out
    assert "[WEAK]" in out and "TC-WEAK-01" in out
    assert "TC-STRONG-01" not in out and "TC-STRONG-02" not in out

    # 全 xfail 文件应返回 0 并提示 [SKIP]
    (root / "tests" / "api" / "test_only_xfail.py").write_text(
        "import pytest\n\n@pytest.mark.xfail(strict=True, reason='known')\ndef test_kf():\n    assert False\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    assert mutate.main(["tests/api/test_only_xfail.py"]) == 0
    assert "[SKIP]" in capsys.readouterr().out


# ---------------------------------------------------------------- scaffold & export

def test_scaffold_init_and_export(tmp_path, monkeypatch):
    assert scaffold.init(str(tmp_path)) == 0
    for expected in ("caseflow.yaml", ".env.example", ".gitignore", "conftest.py", "pytest.ini", "PROJECT_MAP.md"):
        assert (tmp_path / expected).is_file()
    pm = (tmp_path / "PROJECT_MAP.md").read_text(encoding="utf-8")
    assert "业务模块划分" in pm and "模块上下游依赖矩阵" in pm

    # 改写一个已有文件，确认再次 init 不会覆盖
    (tmp_path / "PROJECT_MAP.md").write_text("# custom\n", encoding="utf-8")
    assert scaffold.init(str(tmp_path)) == 0
    assert (tmp_path / "PROJECT_MAP.md").read_text(encoding="utf-8") == "# custom\n"

    # 同名测试文件放到不同子目录，全量收集不应报 import file mismatch
    (tmp_path / "tests" / "api" / "test_same.py").write_text(
        'def test_api_same():\n    """TC-API-01 连通性"""\n    assert True\n', encoding="utf-8"
    )
    (tmp_path / "tests" / "ui" / "test_same.py").write_text(
        'def test_ui_same(page):\n    """TC-UI-01 首页展示"""\n    pass\n', encoding="utf-8"
    )
    (tmp_path / "data" / "login.yaml").write_text(
        "api: POST /api/login\ncases:\n  - id: TC-LOGIN-01\n    title: 正常登录\n    expect: {ok: true}\n"
        "  - id: TC-LOGIN-02\n    title: 已知缺陷\n    xfail_strict: BUG-9\n    expect: {ok: true}\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "api" / "test_login.py").write_text(
        'import pytest\nfrom caseflow import load_cases, run_case\n'
        '@pytest.mark.parametrize("case", load_cases("data/login.yaml"))\n'
        'def test_login(case):\n    run_case(case)\n',
        encoding="utf-8",
    )

    col = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert col.returncode == 0, col.stderr
    assert "4 tests collected" in col.stdout

    monkeypatch.setenv("CASEFLOW_PROJECT", str(tmp_path))
    config.reset()
    assert export.main() == 0
    csv_path = tmp_path / "reports" / "用例表.csv"
    md_path = tmp_path / "reports" / "用例表.md"
    assert csv_path.is_file() and md_path.is_file()
    with open(csv_path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    ids = [r["编号"] for r in rows]
    assert ids == ["TC-LOGIN-01", "TC-LOGIN-02", "TC-API-01", "TC-UI-01"]
    assert rows[1]["状态"] == "已知缺陷(xfail)"
    assert rows[3]["类型"] == "UI"


def test_skill_install_and_print(tmp_path, capsys):
    fake_home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir()

    # --print 只打印不写任何文件
    assert skill.install_skill(print_only=True, home=fake_home, target=str(proj)) == 0
    assert "caseflow v3" in capsys.readouterr().out
    assert not fake_home.exists() and not any(proj.iterdir())

    # 默认只安装通用全局技能，绝不往项目里塞 .cursor 或 AGENTS.md
    assert skill.install_skill(home=fake_home, target=str(proj)) == 0
    assert (fake_home / ".agents" / "skills" / "ai-testing" / "SKILL.md").is_file()
    assert (fake_home / ".agents" / "skills" / "ai-testing" / "references" / "ui-guide.md").is_file()
    assert (fake_home / ".claude" / "skills" / "ai-testing" / "SKILL.md").is_file()
    assert (fake_home / ".claude" / "skills" / "ai-testing" / "references" / "api-guide.md").is_file()
    assert not (proj / ".cursor").exists() and not (proj / "AGENTS.md").exists()

    # --cursor 和 --agents 按需写入，且已有 AGENTS.md 不覆盖
    assert skill.install_skill(cursor=True, agents=True, home=fake_home, target=str(proj)) == 0
    assert (proj / ".cursor" / "rules" / "ai-testing-workflow.mdc").is_file()
    assert (proj / "AGENTS.md").is_file()
    (proj / "AGENTS.md").write_text("# my agents\n", encoding="utf-8")
    capsys.readouterr()
    assert skill.install_skill(agents=True, home=fake_home, target=str(proj)) == 0
    assert "[SKIP]" in capsys.readouterr().out
    assert (proj / "AGENTS.md").read_text(encoding="utf-8") == "# my agents\n"


def test_guard_scan_diff_and_allow(demo_proj, monkeypatch, capsys):
    root, _, _ = demo_proj
    sample_diff = """diff --git a/tests/api/test_demo.py b/tests/api/test_demo.py
--- a/tests/api/test_demo.py
+++ b/tests/api/test_demo.py
@@ -1,4 +1,5 @@
-    assert resp.data["total"] == 100
+    @pytest.mark.skip(reason="flaky")
+    # assert comment only
diff --git a/data/demo.yaml b/data/demo.yaml
--- a/data/demo.yaml
+++ b/data/demo.yaml
@@ -1,3 +1,4 @@
-    expect: {code: 0}
+    xfail: 临时跳过
"""
    findings = guard.scan_diff(sample_diff)
    assert len(findings) == 4
    assert any("[DEL-ASSERT]" in x for x in findings)
    assert any("[ADD-SKIP]" in x for x in findings)
    assert any("[MOD-EXPECT]" in x for x in findings)
    assert any("[ADD-XFAIL]" in x for x in findings)

    monkeypatch.setattr(guard, "_git_diff", lambda r, b: (0, sample_diff, ""))
    assert guard.main() == 1
    assert "[BLOCKED]" in capsys.readouterr().out
    assert guard.main(allow=True) == 0
    assert "[ALLOW]" in capsys.readouterr().out


def test_mutate_observe_mode_and_diff_response(demo_proj):
    root, state, _ = demo_proj
    state.echo_calls = 0
    (root / "tests" / "api").mkdir(parents=True)
    (root / "tests" / "api" / "test_weak.py").write_text(
        'from caseflow import client\n'
        'def test_only_status():\n'
        '    client(None).get("/api/echo").expect_status(200)\n',
        encoding="utf-8",
    )
    assert mutate.main(["tests/api/test_weak.py"]) == 1
    assert state.echo_calls == 1  # 基线打 1 次真实请求，4 个变异体全部本地 tape 回放
    assert mutate.main(["tests/api/test_weak.py"], observe=True) == 0
    assert state.echo_calls == 2  # 第二次跑基线打 1 次，变异回放不增发

    def _fake_resp(status: int, payload: dict) -> Resp:
        raw = type("Raw", (), {"status_code": status, "text": json.dumps(payload), "json": lambda self: payload})()
        return Resp(raw)

    r1 = _fake_resp(200, {"code": 0, "timestamp": 111, "data": {"id": 1}})
    r2 = _fake_resp(200, {"code": 0, "timestamp": 222, "data": {"id": 1}})
    r3 = _fake_resp(200, {"code": 0, "timestamp": 222, "data": {"id": 2}})
    assert diff_response(r1, r2) == []
    with pytest.raises(AssertionError, match="data.id"):
        diff_response(r1, r3)

    assert ui._format_dom_doc("# Page", "") == "# Page"
    assert ui._format_dom_doc("# Page", "点提交后弹出订单号").startswith("> **检查点备忘**：点提交后弹出订单号\n\n# Page")


def test_dotenv_allow_hosts_secret_and_page_as_diagnostics(demo_proj, monkeypatch):
    root, _, _ = demo_proj
    (root / ".env").write_text(
        'export EXPORTED=ok # trailing comment\n'
        'QUOTED_HASH="Sec#123"\n'
        "UNMATCHED_QUOTE='abc\n"
        'USER_NAME=admin\n'
        'USER_PASSWORD="Secret#123"\n',
        encoding="utf-8",
    )
    config.reset()
    assert env("EXPORTED") == "ok"
    assert env("QUOTED_HASH") == "Sec#123"
    assert env("UNMATCHED_QUOTE") == "'abc"

    # 用户名叫 admin 不应误伤 YAML 里出现 role: "admin"，但密码明文仍应拦截
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "role_ok.yaml").write_text(
        'api: POST /api/items\nrole: user\ncases:\n'
        '  - id: TC-1\n    title: 正常字段包含admin\n    json: {name: "admin"}\n    expect: {ok: true}\n',
        encoding="utf-8",
    )
    assert len(data.read_cases("data/role_ok.yaml")) == 1
    (root / "data" / "role_bad.yaml").write_text(
        'api: POST /api/items\nrole: user\ncases:\n'
        '  - id: TC-2\n    title: 泄露密码\n    json: {name: "Secret#123"}\n    expect: {ok: true}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="出现账号/密码明文"):
        data.read_cases("data/role_bad.yaml")

    # safety.allow_hosts 白名单生效：不含 prod 字样的域名也会被拦
    raw_cfg = (root / "caseflow.yaml").read_text(encoding="utf-8")
    (root / "caseflow.yaml").write_text(
        raw_cfg + '\nsafety:\n  allow_hosts: ["127.0.0.1", "*.test.local"]\n',
        encoding="utf-8",
    )
    config.reset()
    called = []
    monkeypatch.setattr(
        requests.Session, "request",
        lambda self, m, u, **kw: called.append((m, u)) or type("R", (), {
            "status_code": 200, "text": "{}", "headers": {}, "request": None, "json": lambda self: {},
        })(),
    )
    blocked_api = Client(None, base_url="https://api.company.com")
    with pytest.raises(ConfigError, match="拒绝向疑似生产环境"):
        blocked_api.post("/orders", json={"x": 1})
    Client(None, base_url="https://api.test.local").post("/orders", json={"x": 1})
    assert len(called) == 1

    # 非默认 page fixture（如 page_as）失败时也能生成 UI 诊断包
    events = {}
    sections = []

    class _FakePage:
        url = "http://localhost/checkout"

        def on(self, ev, cb):
            events[ev] = cb

        def screenshot(self, path, full_page=True):
            Path(path).write_bytes(b"png")

    class _FakeNode:
        nodeid = "tests/ui/test_page_as.py::test_demo"
        _caseflow_rep_call = type("Rep", (), {"failed": True})()

        def add_report_section(self, *args):
            sections.append(args)

    req = type("Req", (), {"node": _FakeNode()})()
    flush = plugin.attach_ui_diagnostics(req, _FakePage(), tag="user_1")
    events["console"](type("Msg", (), {"type": "error", "text": "boom"})())
    events["response"](type("Res", (), {"status": 500, "url": "http://x/api", "request": type("Q", (), {"method": "POST"})()})())
    flush()
    flush()  # 重复调用不重复写
    md_file = root / "reports" / "ui" / "tests_ui_test_page_as_py_test_demo_user_1.md"
    assert md_file.is_file()
    content = md_file.read_text(encoding="utf-8")
    assert "500 POST http://x/api" in content and "[error] boom" in content
    assert len(sections) == 1


def test_extract_dom_pierces_shadow_dom_and_iframe(tmp_path):
    pytest.importorskip("playwright.sync_api")
    html = tmp_path / "complex.html"
    html.write_text(
        """<!doctype html><html><body>
        <button data-test="main-btn" style="width:120px;height:32px;">主页面按钮</button>
        <div id="host" style="width:200px;height:60px;"></div>
        <script>
          const sr = document.getElementById('host').attachShadow({mode: 'open'});
          sr.innerHTML = '<button data-test="shadow-btn" style="width:120px;height:32px;">影子按钮</button>';
        </script>
        <iframe name="pay-frame" width="300" height="100"
          srcdoc="<button data-test='iframe-btn' style='width:120px;height:32px;'>框内按钮</button>"></iframe>
        <iframe name="empty-frame" width="200" height="80" srcdoc=""></iframe>
        <iframe name="pixel-frame" style="width:1px;height:1px;border:0;" srcdoc=""></iframe>
        <iframe name="hidden-frame" style="display:none"
          srcdoc="<button data-test='hidden-iframe-btn'>隐藏按钮</button>"></iframe>
        </body></html>""",
        encoding="utf-8",
    )
    out = ui.extract_dom(html_file=str(html))
    assert 'data-test="main-btn"' in out
    assert 'data-test="shadow-btn"' in out and 'shadow="true"' in out
    assert 'iframe[name="pay-frame"]' in out and "frame_locator" in out
    assert 'data-test="iframe-btn"' in out
    assert 'iframe[name="empty-frame"]' in out and "未抓到元素" in out
    assert "pixel-frame" not in out
    assert "hidden-iframe-btn" not in out


def test_canvas_dom_and_redraw_hash(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    html = tmp_path / "canvas.html"
    html.write_text(
        """<!doctype html><html><body>
        <canvas id="chart" data-test="sales-chart" width="200" height="100"></canvas>
        <button id="switch" type="button" onclick="animateCircle()">切换</button>
        <button id="loop" type="button" onclick="startLive()">实时</button>
        <script>
          const ctx = document.getElementById('chart').getContext('2d');
          ctx.fillStyle = '#0055ff';
          ctx.fillRect(10, 10, 80, 60);
          function animateCircle() {
            const start = performance.now();
            function step(now) {
              const t = Math.min((now - start) / 250, 1);
              ctx.clearRect(0, 0, 200, 100);
              ctx.fillStyle = t < 1 ? '#ffcc00' : '#ff3300';
              ctx.beginPath();
              ctx.arc(40 + 60 * t, 50, 35, 0, Math.PI * 2);
              ctx.fill();
              if (t < 1) requestAnimationFrame(step);
            }
            requestAnimationFrame(step);
          }
          let tick = 0;
          function startLive() {
            tick += 1;
            ctx.clearRect(0, 0, 200, 100);
            ctx.fillStyle = '#22aa44';
            ctx.fillRect(10 + (tick % 120), 20, 30, 30);
            requestAnimationFrame(startLive);
          }
        </script></body></html>""",
        encoding="utf-8",
    )
    dom = ui.extract_dom(html_file=str(html))
    assert "canvas" in dom and 'data-test="sales-chart"' in dom and 'size="200x100"' in dom

    with pw.sync_playwright() as p:
        browser = ui._launch(p, headless=True)
        page = browser.new_page()
        page.set_content(html.read_text(encoding="utf-8"), wait_until="load")
        chart = page.locator("#chart")
        h1 = ui.canvas_hash(chart, stable_ms=0)
        page.locator("#switch").click()
        h2 = ui.canvas_hash(chart)
        h3 = ui.canvas_hash(chart, stable_ms=0)
        page.locator("#loop").click()
        h_live = ui.canvas_hash(chart, stable_ms=80, timeout_ms=250)
        browser.close()
    assert len(h1) == 64 and h1 != h2 and h2 == h3
    assert len(h_live) == 64


def test_guard_pages_import_and_deleted_file(tmp_path):
    diff = """diff --git a/pages/order_page.py b/pages/order_page.py
--- a/pages/order_page.py
+++ b/pages/order_page.py
@@ -1,4 +1,4 @@
-from playwright.sync_api import Page, expect
+from playwright.sync_api import expect
-        expect(self.total).to_have_text("100")
+    @pytest.mark.xfail(reason="todo")
diff --git a/tests/ui/test_old.py b/tests/ui/test_old.py
--- a/tests/ui/test_old.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def test_removed():
-    assert 1 == 1
"""
    findings = guard.scan_diff(diff)
    assert len(findings) == 3
    assert any("pages/order_page.py" in f and "[DEL-ASSERT]" in f for f in findings)
    assert any("pages/order_page.py" in f and "[ADD-SKIP]" in f for f in findings)
    assert any("tests/ui/test_old.py" in f and "[DEL-ASSERT]" in f for f in findings)
    assert not any("import Page, expect" in f for f in findings)


def test_analyze_junit_xml_cluster_compact_redact_and_source(demo_proj, monkeypatch, capsys):
    import zipfile

    root, _, _ = demo_proj
    raw_cfg = (root / "caseflow.yaml").read_text(encoding="utf-8")
    # 故意引用未配置的 ${UNSET_CI_TOKEN}，验证本地模式按需读取子键不会崩溃
    (root / "caseflow.yaml").write_text(
        raw_cfg + '\nci:\n  headers:\n    PRIVATE-TOKEN: "${UNSET_CI_TOKEN}"\n',
        encoding="utf-8",
    )
    config.reset()

    (root / "tests" / "api").mkdir(parents=True, exist_ok=True)
    src = root / "tests" / "api" / "test_orders.py"
    src.write_text(
        "\n".join(["# line"] * 11 + ['def test_order_1():', '    resp.expect_status(200)', '    assert True']),
        encoding="utf-8",
    )
    (root / "reports" / "ui").mkdir(parents=True, exist_ok=True)
    (root / "reports" / "ui" / "test_order_1.md").write_text(
        "# UI 失败诊断\n- [error] boom\n", encoding="utf-8"
    )

    long_middle = "\n".join(f'  File "/opt/.venv/site-packages/pkg/m{i}.py", line {i}, in f' for i in range(60))
    fail_cases = []
    for i in range(12):
        cid = f"01M2FZH33KD92HW46W1BNTR0{i:02d}"
        fail_cases.append(
            f'<testcase classname="tests.api.test_orders" name="test_order_{i}">'
            f'<failure message="HTTP 状态码期望 200，实际 502 (id={cid}, 2026-12-05T10:00:{i:02d}Z)">'
            f'Traceback:\n  File "D:\\repo\\tests\\api\\test_orders.py", line 13, in test_order_1\n'
            f'{long_middle}\n'
            f'E   AssertionError: 502 Bearer secret_tok_123456\n'
            f'[复现] curl -X GET "https://user:pass123@example.com/api?token=abc123"\n'
            f'</failure></testcase>'
        )
    # 再制造 11 个不同指纹的独立失败簇，验证非 --full 默认只展开 Top 10
    extra_clusters = [
        f'<testcase classname="t" name="test_extra_{j}"><failure message="UniqueErr_{j}">err {j}</failure></testcase>'
        for j in range(11)
    ]
    xml1 = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<testsuite tests="13" failures="12" errors="0" skipped="0">\n'
        '<testcase classname="t" name="test_pass"/>\n'
        + "\n".join(fail_cases)
        + "\n</testsuite>\n\x00\x1b[31m"
    )
    xml2 = '<testsuite tests="11" failures="11">\n' + "\n".join(extra_clusters) + "\n</testsuite>"

    reports = root / "reports"
    (reports / "junit-1.xml").write_text(xml1, encoding="utf-8")
    (reports / "junit-2.xml").write_text(xml2, encoding="utf-8")
    (reports / "console.log").write_text("ERROR should not double count when xml exists\n", encoding="utf-8")
    (reports / "ci_analysis.md").write_text("old report ERROR noise", encoding="utf-8")

    assert analyze.main(str(reports)) == 0
    out_doc = (reports / "ci_analysis.md").read_text(encoding="utf-8")
    assert "总计 24 | 通过 1 | 失败 23" in out_doc
    assert "聚类数**：12 簇" in out_doc
    assert "影响 12 条" in out_doc
    assert "仅展开影响面 Top 10 簇详情" in out_doc
    assert "已省略中间" in out_doc
    assert '>>>   13 |     resp.expect_status(200)' in out_doc
    assert "UI 失败诊断 `test_order_1.md`" in out_doc
    assert "secret_tok_123456" not in out_doc
    assert "pass123" not in out_doc
    assert "abc123" not in out_doc
    assert "Bearer <REDACTED>" in out_doc

    # --full 模式保留全部堆栈与全部 12 簇详情
    assert analyze.main(str(reports), full=True) == 0
    full_doc = (reports / "ci_analysis.md").read_text(encoding="utf-8")
    assert "已省略中间" not in full_doc
    assert "### 簇 #12" in full_doc

    # 拒绝包含 DOCTYPE 的恶意 XML
    bad_xml = root / "bad.xml"
    bad_xml.write_text('<!DOCTYPE foo [<!ENTITY xxe "boom">]><testsuite/>', encoding="utf-8")
    assert analyze.main(str(bad_xml)) == 1
    assert "DOCTYPE/ENTITY" in capsys.readouterr().out

    # 验证 zip 防路径穿越（不落盘、跳过 ../evil.log）
    zpath = root / "logs.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("../evil.log", "ERROR evil")
        zf.writestr("sub/junit.xml", xml2)
    assert analyze.main(str(zpath)) == 0
    assert not (root.parent / "evil.log").exists()

    # 空 zip 或仅含截图的 zip 应返回 1 并报友好错误，而非 IndexError
    empty_zip = root / "empty_imgs.zip"
    with zipfile.ZipFile(empty_zip, "w") as zf:
        zf.writestr("shot.png", b"png-bytes")
    assert analyze.main(str(empty_zip)) == 1
    assert "未找到可分析的日志或 XML 文件" in capsys.readouterr().out

    # 路径穿越防读 .env + 白名单后缀 + 带空格凭据脱敏
    (root / "pages").mkdir(parents=True, exist_ok=True)
    (root / "pages" / "order_page.py").write_text("def submit():\n    raise AssertionError('boom')\n", encoding="utf-8")
    sec_log = root / "sec_failures.log"
    sec_log.write_text(
        "=== FAILURES ===\n"
        "___ test_case_1 ___\n"
        '  File "/ci/tests/../.env", line 1, in leak\n'
        '  File "/ci/tests/api/test_orders.py", line 12, in outer\n'
        '  File "/ci/pages/order_page.py", line 2, in submit\n'
        "E   AssertionError: order total mismatch\n"
        "E   + where 500 = resp.status_code\n"
        "E   [复现] curl -X GET 'http://localhost/orders?id=1001' -H 'Cookie: sid=111; csrftoken=222'\n"
        "___ test_case_2 ___\n"
        '  File "/ci/tests/api/test_orders.py", line 12, in outer\n'
        '  File "/ci/pages/order_page.py", line 2, in submit\n'
        "E   AssertionError: order total mismatch\n"
        "E   [复现] curl -X GET 'http://localhost/orders?id=2002'\n"
        "Authorization: Basic dXNlcjpwYXNz\n"
        '{"password": "my pass 123"}\n'
        "=== slowest 5 durations ===\n"
        "1.20s call test_case_1\n"
        "=== short test summary info ===\n"
        "FAILED tests/api/test_orders.py::test_case_1\n"
        "FAILED tests/api/test_orders.py::test_case_2\n"
        "2 failed in 1.50s\n",
        encoding="utf-8",
    )
    assert analyze.main(str(sec_log)) == 0
    sec_doc = (reports / "ci_analysis.md").read_text(encoding="utf-8")
    assert "Secret#123" not in sec_doc
    assert "dXNlcjpwYXNz" not in sec_doc
    assert "sid=111" not in sec_doc and "csrftoken=222" not in sec_doc
    assert "my pass 123" not in sec_doc
    assert "local" not in sec_doc or "影响 2 条" in sec_doc
    assert "影响 2 条" in sec_doc
    assert "slowest 5 durations" not in sec_doc
    assert "本地源码 `pages/order_page.py:2`" in sec_doc
    assert ">>>    2 |     raise AssertionError('boom')" in sec_doc

    # 本地单文件超限保护
    monkeypatch.setattr(analyze, "MAX_MEMBER_BYTES", 64)
    big_log = root / "too_big.log"
    big_log.write_text("x" * 128, encoding="utf-8")
    assert analyze.main(str(big_log)) == 1
    assert "上限" in capsys.readouterr().out


def test_analyze_pytest_gbk_stdin_and_generic(demo_proj, monkeypatch):
    import gzip

    root, _, _ = demo_proj
    pytest_log = (
        "\x1b[31m=== short test summary info ===\x1b[0m\n"
        "FAILED tests/api/test_demo.py::test_a[用例1] - AssertionError: 校验失败\n"
        "ERROR tests/api/test_demo.py::test_b - RuntimeError: setup boom\n"
        "1 failed, 2 passed, 1 error in 1.20s\n"
    )
    gbk_file = root / "pytest_gbk.log"
    gbk_file.write_bytes(pytest_log.encode("gb18030"))
    assert analyze.main(str(gbk_file)) == 0
    txt = (root / "reports" / "ci_analysis.md").read_text(encoding="utf-8")
    assert "识别格式：`pytest`" in txt
    assert "通过 2 | 失败 1 | 错误 1" in txt
    assert "test_a[用例1]" in txt

    # stdin `-` 读取 GB18030 通用构建错误日志 + .gz
    generic_bytes = "Step 1 ok\nERROR: database connection refused\nTraceback end\n".encode("gb18030")
    monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": type("B", (), {"read": lambda self, n=-1: generic_bytes})()})())
    assert analyze.main("-") == 0
    g_doc = (root / "reports" / "ci_analysis.md").read_text(encoding="utf-8")
    assert "识别格式：`generic`" in g_doc and "database connection refused" in g_doc

    gz_file = root / "build.log.gz"
    gz_file.write_bytes(gzip.compress(generic_bytes))
    assert analyze.main(str(gz_file)) == 0


def test_analyze_url_sso_relogin_and_latest_hook(demo_proj, monkeypatch, capsys):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    root, _, _ = demo_proj
    state = {"authed": False, "login_calls": 0}

    class CiHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            if self.path == "/ci/login":
                body = b'<html><body><form><input type="password" name="pw"></form></body></html>'
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/ci/latest.xml":
                if "ci_sid=valid" not in (self.headers.get("Cookie") or ""):
                    self.send_response(302)
                    self.send_header("Location", "/ci/login")
                    self.end_headers()
                    return
                xml = b'<testsuite tests="2" failures="1"><testcase name="a"/><testcase name="b"><failure message="boom">trace</failure></testcase></testsuite>'
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(xml)))
                self.end_headers()
                self.wfile.write(xml)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), CiHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ci_base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        auth_file = root / ".auth" / "ci.json"
        auth_file.parent.mkdir(parents=True, exist_ok=True)
        auth_file.write_text(
            json.dumps({
                "cookies": [
                    {"name": "ci_sid", "value": "expired", "domain": "127.0.0.1", "path": "/"},
                    {"name": "dead", "value": "x", "domain": "127.0.0.1", "path": "/", "expires": 100},
                ]
            }),
            encoding="utf-8",
        )
        hooks_mod = root / "ci_hooks.py"
        hooks_mod.write_text(
            f'import json\nfrom pathlib import Path\n'
            f'def fetch_latest():\n    return "{ci_base}/ci/latest.xml"\n'
            f'def login_ok():\n'
            f'    p = Path("{auth_file.as_posix()}")\n'
            f'    p.write_text(json.dumps({{"cookies": [{{"name": "ci_sid", "value": "valid", "domain": "127.0.0.1", "path": "/"}}]}}), encoding="utf-8")\n'
            f'def login_bad():\n    pass\n',
            encoding="utf-8",
        )
        monkeypatch.syspath_prepend(str(root))
        raw_cfg = (root / "caseflow.yaml").read_text(encoding="utf-8")

        # 互斥校验
        assert analyze.main(f"{ci_base}/ci/latest.xml", latest=True) == 1

        # 无 login_hook 时，遇到 SSO 重定向直接报错退出
        assert analyze.main(f"{ci_base}/ci/latest.xml") == 1
        assert "登录态已失效" in capsys.readouterr().out

        # 配好 fetcher + login_hook：自动重登 1 次并成功产出报告
        (root / "caseflow.yaml").write_text(
            raw_cfg + "\nci:\n  fetcher: ci_hooks:fetch_latest\n  login_hook: ci_hooks:login_ok\n",
            encoding="utf-8",
        )
        config.reset()
        assert analyze.main(latest=True) == 0
        assert "失败 1" in (root / "reports" / "ci_analysis.md").read_text(encoding="utf-8")

        # 重登后仍然失效（dead cookie）时，最多重试 1 次后停止，绝不死循环
        auth_file.write_text(json.dumps({"cookies": []}), encoding="utf-8")
        (root / "caseflow.yaml").write_text(
            raw_cfg + "\nci:\n  fetcher: ci_hooks:fetch_latest\n  login_hook: ci_hooks:login_bad\n",
            encoding="utf-8",
        )
        config.reset()
        assert analyze.main(latest=True) == 1

        # fetcher 直接返回 zip bytes 应自动解压解析
        import io as _io
        import zipfile as _zipfile
        buf = _io.BytesIO()
        with _zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("part.xml", '<testsuite tests="1" failures="1"><testcase name="z"><failure message="zipfail">t</failure></testcase></testsuite>')
        zip_hex = buf.getvalue().hex()
        hooks_mod.write_text(f'def fetch_zip_bytes():\n    return bytes.fromhex("{zip_hex}")\n', encoding="utf-8")
        importlib.reload(sys.modules["ci_hooks"])
        (root / "caseflow.yaml").write_text(raw_cfg + "\nci:\n  fetcher: ci_hooks:fetch_zip_bytes\n", encoding="utf-8")
        config.reset()
        assert analyze.main(latest=True) == 0
        assert "zipfail" in (root / "reports" / "ci_analysis.md").read_text(encoding="utf-8")

        # 跨域重定向时剥离自定义 ci.headers
        leaked_headers = {}

        class TargetHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                leaked_headers.update({k.lower(): v for k, v in self.headers.items()})
                body = b'<testsuite tests="1" failures="0"><testcase name="ok"/></testsuite>'
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv2 = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        target2_url = f"http://127.0.0.1:{srv2.server_address[1]}/out.xml"

        class RedirHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", target2_url)
                self.end_headers()

        srv3 = ThreadingHTTPServer(("127.0.0.1", 0), RedirHandler)
        threading.Thread(target=srv3.serve_forever, daemon=True).start()
        try:
            (root / "caseflow.yaml").write_text(
                raw_cfg + '\nci:\n  headers:\n    PRIVATE-TOKEN: "secret-hdr"\n',
                encoding="utf-8",
            )
            config.reset()
            assert analyze.main(f"http://127.0.0.1:{srv3.server_address[1]}/redir") == 0
            assert "private-token" not in leaked_headers
        finally:
            srv2.shutdown()
            srv2.server_close()
            srv3.shutdown()
            srv3.server_close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_version_matches_metadata(capsys):
    import caseflow
    from caseflow import cli

    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"caseflow {caseflow.__version__}"

    pyproject = Path(caseflow.__file__).resolve().parents[1] / "pyproject.toml"
    if pyproject.is_file():
        m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject.read_text(encoding="utf-8"))
        assert m and m.group(1) == caseflow.__version__


def test_report_cold_start_without_snapshots(demo_proj, capsys):
    root, _, _ = demo_proj
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "data" / "items.yaml").write_text(
        "api: GET /items\ncases:\n  - id: TC-01\n    title: 列表查询\n    expect: {ok: true}\n",
        encoding="utf-8",
    )
    (root / "tests" / "api").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "api" / "test_items.py").write_text(
        'from caseflow import load_cases, run_case\nimport pytest\n'
        '@pytest.mark.parametrize("case", load_cases("data/items.yaml"))\n'
        'def test_items(case):\n    run_case(case)\n',
        encoding="utf-8",
    )
    assert report.main() == 0
    out_html = root / "reports" / "index.html"
    assert out_html.is_file()
    html_text = out_html.read_text(encoding="utf-8")
    assert "__CASEFLOW_REPORT_JSON__" not in html_text
    assert "TC-01" in html_text and "列表查询" in html_text
    assert '"status": "skip"' in html_text
    assert "reports" in capsys.readouterr().out


def test_report_full_aggregation_xss_redact_and_image_budget(demo_proj, monkeypatch):
    root, _, _ = demo_proj
    (root / "PROJECT_MAP.md").write_text(
        "# PROJECT_MAP\n\n## 业务模块划分\n"
        "| 模块 | 职责 | 页面 URL | 接口前缀 | 优先级 |\n"
        "|------|------|----------|----------|--------|\n"
        "| 订单模块 | 下单与支付 | `/orders` | `/api/orders` | P0 |\n\n"
        "## 模块上下游依赖矩阵\n"
        "| 下游模块 | 依赖上游 | 需要的状态 / 数据契约 | 复用方式 |\n"
        "|----------|----------|----------------------|----------|\n"
        "| 订单模块 | 登录 | token | `api_as` |\n",
        encoding="utf-8",
    )
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "data" / "orders.yaml").write_text(
        "api: POST /api/orders\ncases:\n"
        "  - id: TC-ORD-01\n    title: '创建订单</script><script>alert(1)</script>'\n"
        "    expect: {ok: true}\n",
        encoding="utf-8",
    )
    (root / "tests" / "api").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "api" / "test_orders.py").write_text(
        'import pytest\nfrom caseflow import load_cases, run_case\n'
        '@pytest.mark.parametrize("case", load_cases("data/orders.yaml"))\n'
        'def test_orders(case):\n    run_case(case)\n',
        encoding="utf-8",
    )
    (root / "tests" / "ui").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "ui" / "test_orders_ui.py").write_text(
        'def test_checkout(page):\n    """TC-UI-01 结算页校验"""\n    assert False, "Bearer src_leak_777"\n',
        encoding="utf-8",
    )

    ui_dir = root / "reports" / "ui"
    ui_dir.mkdir(parents=True, exist_ok=True)
    shot = ui_dir / "checkout_fail.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNGDATA")
    shot2 = ui_dir / "checkout_admin.png"
    shot2.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNGDATA2")

    snap_dir = root / "reports" / ".caseflow"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "last_run.json").write_text(
        json.dumps({
            "generated_at": "2026-12-12 21:30:00",
            "duration_s": 2.5,
            "exitstatus": 1,
            "summary": {"total": 2, "passed": 0, "failed": 2, "errors": 0, "xfailed": 0, "xpassed": 0, "skipped": 0},
            "tests": [
                {
                    "nodeid": "tests/api/test_orders.py::test_orders[TC-ORD-01 创建订单]",
                    "status": "failed",
                    "duration_s": 0.4,
                    "message": "Bearer secret_tok_999 <!-- comment --> </script><script>alert(1)</script>",
                    "traceback": "E   AssertionError\n[复现] curl -X POST http://127.0.0.1/api/orders -H 'Authorization: Bearer secret_tok_999'",
                    "ui_diags": [],
                },
                {
                    "nodeid": "subproj/tests/ui/test_orders_ui.py::test_checkout",
                    "status": "failed",
                    "duration_s": 2.1,
                    "message": "Locator timeout",
                    "traceback": '  File "tests/ui/test_orders_ui.py", line 3, in test_checkout\nE   AssertionError',
                    "ui_diags": [
                        {
                            "tag": "buyer_1",
                            "url": "http://127.0.0.1/orders",
                            "png": "reports/ui/checkout_fail.png",
                            "md": "",
                            "failed_requests": ["500 POST http://127.0.0.1/api/orders"],
                            "console_errors": ["[error] boom"],
                        },
                        {
                            "tag": "admin_2",
                            "url": "http://127.0.0.1/admin/orders",
                            "png": "reports/ui/checkout_admin.png",
                            "md": "",
                            "failed_requests": [],
                            "console_errors": ["[error] admin boom"],
                        },
                    ],
                },
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (snap_dir / "last_mutate.json").write_text(
        json.dumps({
            "generated_at": "2026-12-12 21:31:00",
            "targets": ["tests/api"],
            "mutants": ["empty_body", "flip_status"],
            "baseline_total": 1,
            "baseline_passed": 1,
            "baseline_failed": 0,
            "total_checks": 2,
            "killed_checks": 1,
            "kill_rate": 50.0,
            "status": "weak",
            "weak_cases": {"tests.api.test_orders.test_orders[TC-ORD-01 创建订单]": ["empty_body"]},
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    assert report.main() == 0
    html = (root / "reports" / "index.html").read_text(encoding="utf-8")
    assert "data:image/png;base64," in html
    assert "secret_tok_999" not in html
    assert "src_leak_777" not in html
    assert "</script><script>alert(1)</script>" not in html
    assert "<!-- comment -->" not in html
    # 校验内嵌 JSON 在含 <!-- 与 </script> 时仍为 100% 合法 JSON，且保留多角色多页 UI 诊断与跨目录匹配
    m_json = re.search(r'<script id="caseflow-report-data" type="application/json">(.*?)</script>', html, re.S)
    assert m_json
    parsed_payload = json.loads(m_json.group(1))
    assert any("<!-- comment -->" in c["title"] and "</script><script>alert(1)</script>" in c["title"] for c in parsed_payload["clusters"])
    ui_cluster = next(c for c in parsed_payload["clusters"] if c["ui_diags"])
    assert [d["tag"] for d in ui_cluster["ui_diags"]] == ["buyer_1", "admin_2"]
    ui_case = next(c for c in parsed_payload["cases"] if c["id"] == "TC-UI-01")
    assert ui_case["run_status"] == "failed"
    assert "订单模块" in html
    assert "empty_body" in html

    # --no-embed-images 应退化为相对路径
    assert report.main(out="reports/no_embed.html", embed_images=False) == 0
    no_embed = (root / "reports" / "no_embed.html").read_text(encoding="utf-8")
    assert "data:image/png;base64," not in no_embed
    assert "ui/checkout_fail.png" in no_embed

    # 单图超限应自动退化为相对路径
    monkeypatch.setattr(report, "MAX_SINGLE_PNG_BYTES", 4)
    assert report.main(out="reports/over_limit.html") == 0
    over_html = (root / "reports" / "over_limit.html").read_text(encoding="utf-8")
    assert "data:image/png;base64," not in over_html
    assert "ui/checkout_fail.png" in over_html


def test_plugin_snapshot_skips_mutant_and_report_with_log(demo_proj, monkeypatch):
    root, _, _ = demo_proj
    snap = root / "reports" / ".caseflow" / "last_run.json"

    class _Sess:
        _caseflow_started_at = 0.0
        _caseflow_records = {
            "tests/api/test_a.py::test_ok": {"nodeid": "tests/api/test_a.py::test_ok", "status": "passed", "duration_s": 0.1, "message": "", "traceback": "", "ui_diags": []}
        }

    # 正常写入 last_run.json
    plugin.pytest_sessionfinish(_Sess(), 0)
    assert snap.is_file()
    first_content = snap.read_text(encoding="utf-8")
    assert '"passed": 1' in first_content

    # CASEFLOW_MUTANT 下不得覆盖真实运行快照
    monkeypatch.setenv("CASEFLOW_MUTANT", "empty_body")
    _Sess._caseflow_records["tests/api/test_a.py::test_ok"]["status"] = "failed"
    plugin.pytest_sessionfinish(_Sess(), 1)
    assert snap.read_text(encoding="utf-8") == first_content
    monkeypatch.delenv("CASEFLOW_MUTANT", raising=False)

    # --log 融合 CI 日志生成看板
    xml_log = root / "ci.xml"
    xml_log.write_text(
        '<testsuite tests="2" failures="1"><testcase name="ok"/><testcase name="bad">'
        '<failure message="HTTP 502 Bearer ci_secret_xyz">trace</failure></testcase></testsuite>',
        encoding="utf-8",
    )
    assert report.main(out="reports/ci_board.html", log_target=str(xml_log)) == 0
    ci_html = (root / "reports" / "ci_board.html").read_text(encoding="utf-8")
    assert "ci_secret_xyz" not in ci_html
    assert "HTTP 502" in ci_html


def test_scaffold_norm_slot_and_failure_captured_log_in_report(demo_proj, tmp_path):
    # 1. 脚手架模板含团队/公司专属规范槽位，SKILL.md 含接手导读约定
    assert scaffold.init(str(tmp_path / "fresh")) == 0
    pm_txt = (tmp_path / "fresh" / "PROJECT_MAP.md").read_text(encoding="utf-8")
    assert "团队 / 公司专属规范" in pm_txt
    skill_txt = (Path(plugin.__file__).resolve().parent / "SKILL.md").read_text(encoding="utf-8")
    assert "接手导读" in skill_txt

    # 2. plugin 仅在失败/报错用例保留去重且脱敏的 setup/call 捕获日志，通过用例静默丢弃
    root, _, _ = demo_proj

    class _Sess:
        _caseflow_started_at = 0.0
        _caseflow_records = {}

    sess = _Sess()
    ok_item = type("Item", (), {"nodeid": "tests/api/test_flow.py::test_pass", "session": sess})()
    fail_item = type("Item", (), {"nodeid": "tests/api/test_flow.py::test_fail", "session": sess})()

    # 模拟 pytest 累积 sections 行为 + 跨截断切口凭据（先脱敏后截断，不泄漏半截 Token）
    mid_pad = "A" * 1955
    s_sec = [("Captured stdout setup", "seed user_id=77")]
    c_sec = s_sec + [
        ("Captured stdout call", f"order_id=ORD-901 {mid_pad} Bearer boundary_secret_token_123456 {mid_pad} <!-- x --> </script>"),
        ("Captured call caseflow", "诊断已写到 reports/ui/x.md"),
    ]

    plugin._record_test_report(ok_item, type("Rep", (), {"when": "call", "failed": False, "skipped": False, "duration": 0.1, "sections": [("Captured stdout call", "noisy pass log")]})())
    plugin._record_test_report(fail_item, type("Rep", (), {"when": "setup", "failed": False, "skipped": False, "duration": 0.05, "sections": s_sec})())
    plugin._record_test_report(fail_item, type("Rep", (), {"when": "call", "failed": True, "skipped": False, "duration": 0.2, "longreprtext": "E   AssertionError: stock mismatch", "sections": c_sec})())
    plugin._record_test_report(fail_item, type("Rep", (), {"when": "teardown", "failed": False, "skipped": False, "duration": 0.02, "sections": c_sec})())

    plugin.pytest_sessionfinish(sess, 1)
    snap_data = json.loads((root / "reports" / ".caseflow" / "last_run.json").read_text(encoding="utf-8"))
    by_id = {t["nodeid"]: t for t in snap_data["tests"]}
    assert "captured_log" not in by_id["tests/api/test_flow.py::test_pass"]
    cap = by_id["tests/api/test_flow.py::test_fail"]["captured_log"]
    assert cap.count("seed user_id=77") == 1
    assert "ORD-901" in cap
    assert "boundary_secret" not in cap and "token_123456" not in cap
    assert "诊断已写到" not in cap

    # 3. report 渲染捕获过程日志并防 XSS 闭合标签逃逸
    assert report.main() == 0
    html = (root / "reports" / "index.html").read_text(encoding="utf-8")
    assert "ORD-901" in html and "seed user_id=77" in html
    assert "boundary_secret" not in html and "token_123456" not in html
    m_json = re.search(r'<script id="caseflow-report-data" type="application/json">(.*?)</script>', html, re.S)
    assert m_json and json.loads(m_json.group(1))["clusters"][0]["captured_log"]


def test_report_stale_analyze_suppressed_and_mutate_baseline_failed(demo_proj):
    root, _, _ = demo_proj
    snap_dir = root / "reports" / ".caseflow"
    snap_dir.mkdir(parents=True, exist_ok=True)

    # 1. 旧 last_analyze.json 有故障簇，随后新 last_run.json 全绿 -> 必须展示 0 故障簇，且健康摘要不含裸 dict 字符串
    (snap_dir / "last_analyze.json").write_text(
        json.dumps({
            "generated_at": "2026-12-13 10:00:00",
            "source_desc": "old_ci.log",
            "format_name": "pytest",
            "stats": {"total": 5, "passed": 4, "failed": 1, "errors": 0, "skipped": 0, "cluster_count": 1, "failure_count": 1},
            "clusters": [{"fingerprint": "abc1234567", "signature": "old err", "count": 1, "items": [{"name": "test_old", "kind": "failure", "message": "old err"}], "stack": "old stack", "source": None}],
            "notes": [],
            "markdown": "# old failure",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (snap_dir / "last_run.json").write_text(
        json.dumps({
            "generated_at": "2026-12-13 11:00:00",
            "duration_s": 1.2,
            "exitstatus": 0,
            "summary": {"total": 3, "passed": 3, "failed": 0, "errors": 0, "xfailed": 0, "xpassed": 0, "skipped": 0},
            "tests": [{"nodeid": "tests/api/test_a.py::test_1", "status": "passed", "duration_s": 0.4}],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    # 同时构造 mutate 基线失败快照，验证 kill_rate 不为 100 且前端按 baseline_failed 渲染
    mutate._write_mutate_snapshot(root, ["tests/api"], ["empty_body"], {"t1": "failed"}, set(), {"t1"}, {}, "baseline_failed")

    payload = report.build_report_payload(root, root / "reports" / "index.html")
    assert payload["clusters"] == []
    assert "{'total'" not in payload["ai_pack"] and "通过 3" in payload["ai_pack"]
    assert payload["mutate"]["status"] == "baseline_failed"
    assert payload["mutate"]["kill_rate"] == 0.0

    assert report.main() == 0
    # 若环境安装了 Playwright，实机校验 baseline_failed 不会渲染为绿色 100%
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sync_playwright = None
    if sync_playwright is not None:
        with sync_playwright() as p:
            browser = ui._launch(p, headless=True)
            page = browser.new_page()
            page.goto((root / "reports" / "index.html").resolve().as_uri(), wait_until="load")
            assert "mutate: 基线失败" in page.locator("#top-mutate-pill").inner_text()
            assert "未执行" in page.locator("#kpi-grid").inner_text()
            assert "100%" not in page.locator("#top-mutate-pill").inner_text()
            browser.close()

    # 2. 当新的 analyze 晚于旧全绿 last_run 时，应正常展示新 analyze 的故障簇
    (snap_dir / "last_analyze.json").write_text(
        json.dumps({
            "generated_at": "2026-12-13 12:00:00",
            "source_desc": "new_ci.log",
            "format_name": "pytest",
            "stats": {"total": 5, "passed": 4, "failed": 1, "errors": 0, "skipped": 0, "cluster_count": 1, "failure_count": 1},
            "clusters": [{"fingerprint": "new9999999", "signature": "new err", "count": 1, "items": [{"name": "test_new", "kind": "failure", "message": "new err"}], "stack": "new stack", "source": None}],
            "notes": [],
            "markdown": "# new failure",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    payload_newer = report.build_report_payload(root, root / "reports" / "index.html")
    assert len(payload_newer["clusters"]) == 1 and payload_newer["clusters"][0]["fingerprint"] == "new9999999"


def test_prod_redirect_and_uppercase_url_safety(demo_proj):
    import http.server
    import threading

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            code = 302 if self.path.endswith("/302") else 307
            self.send_response(code)
            self.send_header("Location", "http://prod.internal.invalid:9/danger")
            self.end_headers()

        def do_DELETE(self):
            self.send_response(302)
            self.send_header("Location", "http://prod.internal.invalid:9/danger")
            self.end_headers()

    srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    redir_base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        c = runtime.client(None)
        # 1. 大写 HTTPS:// 协议头不会被误拼成相对路径，而是直接被生产锁拦截
        with pytest.raises(config.ConfigError, match="拒绝向疑似生产环境发 POST 请求：prod.example.com"):
            c.post("HTTPS://PROD.example.com/api/orders")

        # 2. POST 遇到 307 保方法重定向跳往生产域名 -> 在发出下一跳前被拦截
        with pytest.raises(config.ConfigError, match="拒绝跟随重定向向疑似生产环境发 POST 请求：prod.internal.invalid"):
            c.post(f"{redir_base}/307")

        # 3. DELETE 遇到 302（requests 仍保持 DELETE 方法）跳往生产域名 -> 被拦截
        with pytest.raises(config.ConfigError, match="拒绝跟随重定向向疑似生产环境发 DELETE 请求：prod.internal.invalid"):
            c.delete(f"{redir_base}/302")
    finally:
        srv.shutdown()
        srv.server_close()


def test_resilience_missing_pw_broken_syntax_multiline_guard_and_xdist(demo_proj, monkeypatch, capsys):
    from types import SimpleNamespace
    from caseflow import cli, plugin

    root, _, _ = demo_proj

    # 1. 未安装 Playwright 时 CLI 给出友好提示并返回 1（不抛 ModuleNotFoundError）
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "playwright", None)
        m.setitem(sys.modules, "playwright.sync_api", None)
        assert cli.main(["dom", "http://example.com"]) == 1
        err_out = capsys.readouterr().err
        assert 'caseflow[ui]' in err_out and "Traceback" not in err_out

    # 2. 半成品 YAML 语法错误 + 半成品 Python SyntaxError 下 export 与 report 均不崩溃
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "broken.yaml").write_text("cases:\n  - id: [unclosed\n", encoding="utf-8")
    (root / "tests" / "api").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "api" / "test_half.py").write_text("def test_half(:\n    pass\n", encoding="utf-8")
    assert export.main() == 1
    capsys.readouterr()
    md_txt = (root / "reports" / "用例表.md").read_text(encoding="utf-8")
    assert "数据文件格式错误" in md_txt and "测试代码语法错误" in md_txt
    assert report.main() == 0
    capsys.readouterr()
    assert (root / "reports" / "index.html").is_file()
    (root / "data" / "broken.yaml").unlink()
    (root / "tests" / "api" / "test_half.py").unlink()

    # 3. 中文文件名 + 多行括号断言仅篡改括号内条件时，guard 能精准拦截且单行删改不重复报警
    cn_test = root / "tests" / "api" / "test_订单.py"
    cn_test.write_text(
        "def test_order_cn():\n"
        "    assert 2 == 2\n"
        "    assert (\n"
        "        1 + 1 == 2\n"
        "    )\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

    # 仅篡改多行断言括号内部条件，并同时改掉单行断言（验证多行能抓到、单行不重复报 2 次）
    cn_test.write_text(
        "def test_order_cn():\n"
        "    assert (\n"
        "        True\n"
        "    )\n",
        encoding="utf-8",
    )
    rc, findings, _ = guard.collect_findings(root, "HEAD")
    assert rc == 0
    assert len(findings) == 2
    assert any("test_订单.py" in f and "assert 2 == 2" in f for f in findings)
    assert any("test_订单.py" in f and "删除/修改多行断言" in f and "assert 1 + 1 == 2" in f for f in findings)

    # 4. pytest-xdist 多进程模拟：workerinput 子进程不覆盖快照，主进程通过 logreport 汇总全部记录与 ui_diags
    snap_path = root / "reports" / ".caseflow" / "last_run.json"
    if snap_path.exists():
        snap_path.unlink()

    ctrl_session = SimpleNamespace(config=SimpleNamespace())
    plugin.pytest_sessionstart(ctrl_session)
    rep1 = SimpleNamespace(nodeid="tests/api/test_a.py::test_w0", when="call", duration=0.1, failed=False, skipped=False, sections=[], user_properties=[])
    diag_json = json.dumps({"tag": "user_1", "url": "http://localhost/p", "png": "reports/ui/a.png", "md": "reports/ui/a.md", "failed_requests": [], "console_errors": ["[error] boom"]})
    rep2_call = SimpleNamespace(nodeid="tests/ui/test_b.py::test_w1", when="call", duration=0.2, failed=True, skipped=False, longreprtext="AssertionError: ui fail", sections=[], user_properties=[])
    rep2_td = SimpleNamespace(nodeid="tests/ui/test_b.py::test_w1", when="teardown", duration=0.05, failed=False, skipped=False, sections=[], user_properties=[("caseflow_ui_diag", diag_json)])
    plugin.pytest_runtest_logreport(rep1)
    plugin.pytest_runtest_logreport(rep2_call)
    plugin.pytest_runtest_logreport(rep2_td)
    plugin.pytest_sessionfinish(ctrl_session, 1)

    # 随后一个带 workerinput 的 xdist 子进程结束，不应覆盖主进程刚写好的快照
    worker_session = SimpleNamespace(config=SimpleNamespace(workerinput={"workerid": "gw0"}))
    plugin.pytest_sessionstart(worker_session)
    worker_session._caseflow_records["only_one"] = {"nodeid": "only_one", "status": "passed", "duration_s": 0.1}
    plugin.pytest_sessionfinish(worker_session, 0)

    saved = json.loads(snap_path.read_text(encoding="utf-8"))
    assert saved["summary"]["total"] == 2 and saved["summary"]["passed"] == 1 and saved["summary"]["failed"] == 1
    ui_rec = next(t for t in saved["tests"] if t["nodeid"] == "tests/ui/test_b.py::test_w1")
    assert len(ui_rec["ui_diags"]) == 1 and ui_rec["ui_diags"][0]["tag"] == "user_1"


def test_ui_diag_redaction_and_guard_monorepo_assign_docstring_dedup(demo_proj, tmp_path):
    from types import SimpleNamespace
    from caseflow import plugin

    root, _, _ = demo_proj

    # 1. attach_ui_diagnostics.flush() 写入 reports/ui/*.md 与 user_properties（--junitxml）时从源头脱敏
    listeners: dict[str, list] = {}

    class _FakePage:
        url = "http://localhost:4200/orders?token=secret_url_tok_111"

        def on(self, evt, cb):
            listeners.setdefault(evt, []).append(cb)

        def screenshot(self, path, full_page=True):
            Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")

    fake_node = SimpleNamespace(
        nodeid="tests/ui/test_sec.py::test_ui_redact",
        _caseflow_rep_call=SimpleNamespace(failed=True),
        user_properties=[],
        session=SimpleNamespace(_caseflow_records={}),
        add_report_section=lambda *a: None,
    )
    fake_page = _FakePage()
    flush = plugin.attach_ui_diagnostics(SimpleNamespace(node=fake_node), fake_page, tag="u1")

    for cb in listeners.get("console", []):
        cb(SimpleNamespace(type="error", text="Auth error Bearer secret_console_jwt_222"))
    for cb in listeners.get("response", []):
        cb(SimpleNamespace(status=401, request=SimpleNamespace(method="GET"), url="http://localhost:8091/api/me?token=secret_req_tok_333"))

    flush()

    assert len(fake_node.user_properties) == 1
    prop_k, prop_v = fake_node.user_properties[0]
    assert prop_k == "caseflow_ui_diag"
    for sec in ("secret_url_tok_111", "secret_console_jwt_222", "secret_req_tok_333"):
        assert sec not in prop_v
    assert "<REDACTED>" in prop_v

    ui_md = next((root / "reports" / "ui").glob("*u1.md")).read_text(encoding="utf-8")
    for sec in ("secret_url_tok_111", "secret_console_jwt_222", "secret_req_tok_333"):
        assert sec not in ui_md
    assert "<REDACTED>" in ui_md

    # 2. Monorepo 子目录项目 + 赋值多行链式断言（含 .expect_status）+ docstring 含 assert 不误报 + 次行删改不重报
    mono = tmp_path / "monorepo"
    subproj = mono / "qa" / "subproj"
    (subproj / "tests" / "api").mkdir(parents=True)
    (subproj / "caseflow.yaml").write_text("api:\n  base_url: http://127.0.0.1:9\n", encoding="utf-8")
    flow_py = subproj / "tests" / "api" / "test_flow.py"
    flow_py.write_text(
        'def test_create_order(api):\n'
        '    """TC-01 Verify assert and expect(x) behavior in docstring v1"""\n'
        '    created = (\n'
        '        api.post("/orders")\n'
        '        .expect_status(201)\n'
        '        .expect(\n'
        '            "data.status",\n'
        '            eq="CREATED",\n'
        '        )\n'
        '    )\n'
        '    other = (\n'
        '        api.get("/orders/1")\n'
        '        .expect_status(200)\n'
        '        .expect_ok()\n'
        '    )\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=mono, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=mono, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init"], cwd=mono, check=True, capture_output=True)

    # 2a. 仅修改含 assert / expect(x) 的 docstring -> 0 误报
    flow_py.write_text(
        flow_py.read_text(encoding="utf-8").replace("docstring v1", "docstring v2 updated"),
        encoding="utf-8",
    )
    rc, findings, _ = guard.collect_findings(subproj, "HEAD")
    assert rc == 0 and findings == []

    # 2b. 篡改赋值多行链式调用内部参数（eq="CREATED" -> exists=True），并删掉另一条链式调用的次行 .expect_status(200)
    flow_py.write_text(
        'def test_create_order(api):\n'
        '    """TC-01 Verify assert and expect(x) behavior in docstring v2 updated"""\n'
        '    created = (\n'
        '        api.post("/orders")\n'
        '        .expect_status(201)\n'
        '        .expect(\n'
        '            "data.status",\n'
        '            exists=True,\n'
        '        )\n'
        '    )\n'
        '    other = (\n'
        '        api.get("/orders/1")\n'
        '        .expect_ok()\n'
        '    )\n',
        encoding="utf-8",
    )
    rc, findings, _ = guard.collect_findings(subproj, "HEAD")
    assert rc == 0
    # 应恰好检出 2 条：1 条来自 scan_diff 的 `.expect_status(200)`（不重报），1 条来自 AST 的多行 `created` 链式断言弱化
    assert len(findings) == 2, f"unexpected findings: {findings}"
    assert any("删除/修改断言 -> .expect_status(200)" in f for f in findings)
    assert any("删除/修改多行断言" in f and "CREATED" in f for f in findings)
