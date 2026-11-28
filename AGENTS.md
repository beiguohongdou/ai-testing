# caseflow · 维护规则

### 修改核心源码强制人工审查门禁

凡修改 `caseflow/` 下的任意核心 Python 源码（`ui.py`、`runtime.py`、`data.py`、`guard.py`、`mutate.py`、`plugin.py`、`config.py`、`export.py`、`cli.py`、`scaffold.py`、`tests/` 等）：

1. 修改完成并跑通 `caseflow selftest` 后，**严禁直接执行 `git commit` 或 `git push`**（即使对话前序提过“改完顺便推送”也不得跳过此门禁）；
2. **必须在回复中完整输出 `git diff`**（供用户直接审阅或复制给另一全新会话做独立 Review）；
3. 必须等待用户明确回复“确认提交/推送”后，再执行 `git commit` 与 `git push`。
