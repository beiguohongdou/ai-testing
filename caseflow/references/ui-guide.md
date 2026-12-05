# 轨道 A：Playwright UI 自动化指引

> **分工原则**：UI 只扛 20% 核心主干路与页面渲染/交互；80% 的参数边界、多组合异常交给接口轨道。  
> 完整代码范例见 `examples/pages/shop_page.py` 和 `examples/tests/ui/test_checkout_ui.py`。

## 1. 打通登录与上游数据依赖

- **多角色登录隔离**：`caseflow auth <登录URL> --name <角色>`（默认 `user`）把登录态存为 `.auth/<角色>.json`。新脚手架默认让 `page` 保持干净未登录态，需要免登录的业务用例使用 `page_as("user")` / `page_as("admin")`，与登录/退出用例互不污染。
- **跨模块上游业务数据**：前置造数（如注册一次性临时账号）和清脏数据（清空购物车/收藏）**优先直接调用接口 `client()`**，不要在 UI 里用 `if locator.count():` 碰运气清理（存在异步加载竞态，又慢又不稳）。

## 2. 获取页面元素的两种方式与成本选型

| 方式 | 怎么操作 | Token 消耗 | 推荐模型 | 适用场景 |
|---|---|---|---|---|
| **方案 1：脚本抓瘦身 DOM（主力，最省钱稳定）** | 单页直接 `caseflow dom <url> -o page.md`；**需先走完上游操作/弹窗的**用 `caseflow dom <login_url> -i`（浏览器里手动点到目标状态后回车抓取，可顺手输入本页检查点备忘），或用 `playwright codegen` 录一段草稿 | **极低**（每页 50～150 行交互骨架，约 **1,000～2,500 Token**） | 任意主流代码/对话模型均可高准确率完成 | 日常 90% 的页面元素获取与 PO 编写 |
| **方案 2：Browser MCP / Agent 自主点击探索** | 让带浏览器工具的 Agent 自己点开页面、读 Accessibility Snapshot 或截图 | **偏高**（多轮截图 + 树回传，单页流程常 **1.5万～5万+ Token**） | 强 Tool-Calling / 多模态模型 | 无人值守探索陌生系统，且预算充足时 |

- `caseflow dom` 会自动穿透开放 Shadow DOM 与可见 `<iframe>`（含 `## iframe:` 分节的元素需用 `page.frame_locator(...)` 定位），并识别可见 `<canvas>` 尺寸。
- **图表与算法出图双轨校验**：
  - 后端返回结构化数据 + 前端 `<canvas>` 渲染：API 层测算法规则/数值边界；UI 层用 `expect_response` 校验切换选项时新参数已正确传给后端，并用 `from caseflow.ui import canvas_hash` 断言画布非零尺寸且切换前后哈希变化（确认真实重绘）。
  - 后端直接返回成品图片：固定入参配合 `expect(locator).to_have_screenshot(...)` 基线回归，或校验图片非空且不同选项哈希不同。

## 3. 生成 PO 与原生 Playwright 用例的铁律

- **PO 一页一文件**：`pages/` 下按页面拆文件（如 `pages/login_page.py`、`pages/register_page.py`），每个文件只放 1 个 Page Object 类；PO 构造只接收 `page: Page`，直接用相对路径 `page.goto("/path")`（利用 `browser_context_args` 的 `base_url`），不在用例里手传 `base_url`。
- **禁止无意义套娃封装（3 条边界）**：
  - 禁止单行无逻辑纯转发方法（如 `def a(self): return self.b()`）；
  - 只在 1 处使用的简单输入/点击直接内联在业务动作里，不拆成只用一次的私有小方法（`_fill_xxx` / `_click_xxx`）；
  - 无参静态元素定位器直接定义为 `__init__` 实例属性（Playwright `Locator` 本身惰性求值），只有需要传参的动态元素（如按商品 ID / 文本查找行）才写成方法。
- **页面职责零泄漏（定位器与状态判断全归 Page）**：
  - `tests/ui/test_*.py` **严禁直接出现** `page.locator(...)`、`page.get_by_*` 等原始元素定位代码（URL 跳转与 URL 断言除外）；
  - 页面加载等待、弹窗处理、登录态/元素存在性等**状态判断方法**（如 `wait_loaded()`、`is_*()`、`dismiss_*_if_visible()`）必须封装在对应 Page 类中，禁止散落在用例里。
- **断言分层（兼顾通用性与团队习惯）**：简单单点断言可在用例中针对 Page 暴露的语义属性执行（如 `expect(cart.total).to_have_text(...)`）；涉及多元素/多状态的复合页面校验可封装为 Page 的 `expect_*` 方法。若所在团队约定“全部 `expect` 断言都放进 Page 类”，只需在当前项目 `PROJECT_MAP.md` 中声明该约定即可。
- **一函数一场景 + 按业务类分组**：用 `class TestXxx:` 按模块分组，每条 `test_*` 只测 1 个明确场景（6~15 行一眼可读）；禁止在一条用例里塞多角色串测，禁止在用例体里手写 `browser.new_context()` 或 `setting(...)`。
- **清理统一进 `fixture` teardown（`yield`）**：删除临时账号、恢复账号资料、清空购物车等统一放根目录唯一 `conftest.py` 的 `yield` fixture 后置（显式用 `# setup` / `# teardown` 注释标明），用例体内不写 `try ... finally`。全项目默认只保留根目录 1 个 `conftest.py` 并用分节注释归类，单 fixture 保持 3~15 行简短可读，超过 ~15 行的长造数/恢复/查询或底层工具按业务模块拆文件放进 `utils/<模块>_helpers.py`。
- **先做映射表，再写代码**：拿到瘦身 DOM 后，先对照测试步骤确认「每一步操作/断言对应 DOM 里的哪个 `data-testid` / `role` / `label`」，找不到就直接提示「页面缺该元素（可能缺上游状态）」，**严禁凭想象编造定位器**。
- **定位器优先级**：`get_by_test_id` > `get_by_role(..., name=...)` > `get_by_label` > `get_by_placeholder` > 稳定 `id`/`name`；避开动态长数字 id、`.nth()` 和样式类名。
- **反脆弱铁律**：
  - **严禁 `time.sleep()`**。
  - **异步回填表单防覆盖**：遇到进入页面后会自动拉取默认值回填的表单（如结算页默认地址），必须先等回填接口响应完成（`page.expect_response(...)`）或默认值出现后再 `fill()`，避免刚填完被晚到的回填覆盖清空。
  - **必须用 Web-First 断言**：`expect(locator).to_be_visible()` / `to_have_text()` / `to_have_count()`，禁止用 `assert locator.inner_text() == ...`（不会自动等待，极易偶发挂）。
  - **写入类用例禁止盲目自动重跑**：涉及下单、扣款、创建工单等数据写入的 UI 用例，禁止无脑配置自动重试（`--reruns`）；写入结果不明时应停在当前环节核查，优先将接口返回的业务标识带到页面精确核对。
  - 用例 docstring 第一行写 `TC-编号 标题`（供 `caseflow export` 扫描出表）。
  - **注释与文档去冗余**：代码注释、模块 docstring 与 `PROJECT_MAP.md` 只写业务含义，禁止写入框架内部术语（如“轨道 A/B”“一页一文件”“一函数一场景”“元素依据 reports/dom/...”）或对话过程说明。
