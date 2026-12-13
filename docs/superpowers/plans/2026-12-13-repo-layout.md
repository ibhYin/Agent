# 目录重排实现计划

> **面向 AI 代理的工作者：** 必需子技能：使用 subagent-driven-development（推荐）或 executing-plans 逐任务实现此计划。步骤使用复选框（`- [ ]`）语法来跟踪进度。

**目标：** 在不改任何行为的前提下，把仓库按职责重新归置：测试集中到 `tests/`，引擎按 `graph / tools / memory / mcp / a2a` 归组，评测搬到顶层 `eval/`，`chat/views.py` 拆成包。

**架构：** 全程是整文件搬家加改 import，外加一处新增（无副作用的 `agent_engine/paths.py`）。
每个任务结束时全量测试必须全绿且用例数仍是 515，然后本地提交一个。在一个隔离的 worktree 里做，
不碰 8000 端口正在跑的那个目录；全部做完后快进合回 `main`。

**技术栈：** Python 3.13（conda 环境 `/opt/anaconda3/envs/agent`）、Django 6.1、unittest + Django 测试运行器、git。

**规格：** [目录重排设计](../specs/2026-12-13-repo-layout-design.md)（搬迁对照表、连带改动清单、对环境的影响都在里面；执行时两份都要读）。

## 全局约束

- 系统没有 `python` 命令。所有 Python 命令用 `/opt/anaconda3/envs/agent/bin/python`（下文简写为 `python`）。
- 全量测试命令：`python manage.py test`。每个任务结束时的通过标准是输出里同时有 `Ran <N> tests` 和 `OK`；只看 `OK` 不算。
  N 不能比上一个任务少。开工时是 515；任务 1 会加一条守卫测试，之后各任务以任务 1 跑出来的数字为准。
- 不改任何行为：接口路径、SSE 事件形状、表结构、工具确认规则都不变。唯一的代码新增是 `agent_engine/paths.py`、一个守卫测试、CI 的一段用例数检查。
- 测试文件名必须 `test` 开头（`manage.py test` 只发现 `test*.py`）。
- 旧模块路径不留兼容壳。
- 不改 `docs/` 目录下已有文档里的旧路径（那是历史记录）。`docs/superpowers/` 下这次新写的两份除外。
- 不杀 8000 端口的进程，不在它的目录里施工。冒烟验证另起端口。
- 提交信息用 Conventional Commits，中文描述；不推送、不打标签。

## 审查重点（Review Focus）

1. **测试没被发现却报通过。** 人会期待：测试文件挪了位置后 `manage.py test` 仍然跑到全部用例。
   钉住它：任务 1 给 CI 加用例数下限检查；每个任务的验收都核对 `Ran 515 tests`。
2. **项目根算错，文件静默写到别处。** 人会期待：探针文件写到仓库的 `workspace/`，用完清干净。
   钉住它：任务 1 把测试里按 `__file__` 算项目根的 6 处全部改成从 `agent_engine.paths` 导入，并在跑完测试后核对 `workspace/` 里没有残留的探针文件。
3. **独立的 MCP 服务进程开始读 `.env`，API Key 进了子进程环境。** 人会期待：MCP 服务进程的导入链不经过 `dotenv`。
   钉住它：任务 2 的守卫测试 `test_server_import_does_not_load_dotenv`，以及把同一条检查加进 CI。
4. **某个 import 或字符串里的旧路径没改到，只在没被测试覆盖的分支里才触发。** 人会期待：所有模块都能导入，源码里没有旧路径残留。
   钉住它：任务 2、3 结束时逐个导入全部模块并做残留检查。
5. **拆 `views.py` 时某个名字没分到对应模块，只在没覆盖的分支里用到。** 人会期待：每个端点都能正常响应。
   钉住它：任务 4 用 `symtable` 检查每个模块没有未定义的全局名，任务 6 逐个访问端点做冒烟。

---

### 任务 0：隔离工作区与基线

**文件：**
- 提交：`docs/superpowers/specs/2026-12-13-repo-layout-design.md`、`docs/superpowers/plans/2026-12-13-repo-layout.md`

- [ ] **步骤 1：建 worktree 和分支**

在仓库主目录执行，工作区放在仓库内的 `.worktrees/`（不触发 8000 端口服务的自动重载，也不会跑到工作目录之外）：

```bash
echo ".worktrees/" >> .git/info/exclude
git worktree add .worktrees/repo-layout -b refactor/repo-layout main
```

- [ ] **步骤 2：把两份文档带进 worktree 并补上被忽略的目录**

```bash
cd .worktrees/repo-layout
mkdir -p docs/superpowers/specs docs/superpowers/plans
cp ../../docs/superpowers/specs/2026-12-13-repo-layout-design.md docs/superpowers/specs/
cp ../../docs/superpowers/plans/2026-12-13-repo-layout.md docs/superpowers/plans/
mkdir workspace        # 被 gitignore，测试会往里写
```

- [ ] **步骤 3：跑基线，确认 worktree 本身是个能跑测试的环境**

运行：`python manage.py test`
预期：`Ran 515 tests` + `OK`。不是的话先查清 worktree 缺了什么（被忽略的文件之类），不要往下做。

- [ ] **步骤 4：Commit**

```bash
git add docs/superpowers
git commit -m "docs: 目录重排设计与实施计划"
```

---

### 任务 1：测试搬进 `tests/`

**文件：**
- 移动：`agent_engine/tests_<名字>.py` → `tests/engine/test_<名字>.py`（13 个）；`agent_engine/tests_eval.py` → `tests/eval/test_eval.py`
- 移动：`chat/tests.py` → `tests/chat/test_chat.py`；`chat/tests_<名字>.py` → `tests/chat/test_<名字>.py`（8 个）
- 创建：`tests/__init__.py`、`tests/engine/__init__.py`、`tests/chat/__init__.py`、`tests/eval/__init__.py`（空文件）
- 创建：`agent_engine/paths.py`
- 修改：`.github/workflows/ci.yml`、`agent_engine/architecture.py`（开头注释里的测试命令）、`chat/templates/chat/architecture.html`（页面上的测试命令）、`README.md`（提到测试文件路径的地方）

- [ ] **步骤 1：写守卫测试（现状下应当通过）**

在 `tests` 还没搬之前，往 `agent_engine/tests_mcp_server.py` 的 `NoDjangoDependencyTest` 里加一个用例，钉住"MCP 服务端的导入链不读 `.env`"：

```python
    def test_server_import_does_not_load_dotenv(self):
        """独立 MCP 进程不该拿到 .env 里的 API Key：导入链不能经过 dotenv。"""
```

做法与同类里已有的 `test_imports_without_django_settings` 一致：起子进程，`cwd` 为项目根，执行
`import sys, agent_engine.mcp_server; assert 'dotenv' not in sys.modules, 'MCP 服务端 import 了 dotenv'`，断言返回码为 0。

- [ ] **步骤 2：运行，确认在现状下通过**

运行：`python manage.py test agent_engine.tests_mcp_server`
预期：`OK`。

- [ ] **步骤 3：新建 `agent_engine/paths.py`**

```python
"""项目根目录。

只做一件事：给出 PROJECT_ROOT。不读 .env、不导入任何别的模块——独立的 MCP 服务进程
也会导入它（经 tools/registry.py、mcp/servers/common.py），不能在 import 时产生副作用。
"""
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
```

- [ ] **步骤 4：`git mv` 测试文件**

先建目录：`mkdir -p tests/engine tests/chat tests/eval`。然后：

```
agent_engine/tests_approvals.py     tests/engine/test_approvals.py
agent_engine/tests_checkpoint.py    tests/engine/test_checkpoint.py
agent_engine/tests_context.py       tests/engine/test_context.py
agent_engine/tests_elicitation.py   tests/engine/test_elicitation.py
agent_engine/tests_logging.py       tests/engine/test_logging.py
agent_engine/tests_mcp_client.py    tests/engine/test_mcp_client.py
agent_engine/tests_mcp_headers.py   tests/engine/test_mcp_headers.py
agent_engine/tests_mcp_server.py    tests/engine/test_mcp_server.py
agent_engine/tests_mcp_servers.py   tests/engine/test_mcp_servers.py
agent_engine/tests_mcp_sse.py       tests/engine/test_mcp_sse.py
agent_engine/tests_planner.py       tests/engine/test_planner.py
agent_engine/tests_react.py         tests/engine/test_react.py
agent_engine/tests_skills.py        tests/engine/test_skills.py
agent_engine/tests_eval.py          tests/eval/test_eval.py
chat/tests.py                       tests/chat/test_chat.py
chat/tests_a2a.py                   tests/chat/test_a2a.py
chat/tests_compaction.py            tests/chat/test_compaction.py
chat/tests_logging.py               tests/chat/test_logging.py
chat/tests_mcp_headers.py           tests/chat/test_mcp_headers.py
chat/tests_plan.py                  tests/chat/test_plan.py
chat/tests_runs.py                  tests/chat/test_runs.py
chat/tests_skills.py                tests/chat/test_skills.py
chat/tests_tool_digest.py           tests/chat/test_tool_digest.py
```

再建四个空的 `__init__.py`。

- [ ] **步骤 5：改测试里的相对导入**

| 现在 | 之后 |
|------|------|
| `from .tests_react import` | `from tests.engine.test_react import` |
| `from agent_engine.tests_react import` | `from tests.engine.test_react import` |
| `from .tests_a2a import` | `from tests.chat.test_a2a import` |
| `from .tests_plan import` | `from tests.chat.test_plan import` |
| `from .models import` | `from chat.models import` |
| `from .views import _digest_state` | `from chat.views import _digest_state` |

- [ ] **步骤 6：测试里按 `__file__` 算项目根的 6 处，改成从 `agent_engine.paths` 导入 `PROJECT_ROOT`**

`test_mcp_servers.py`、`test_mcp_server.py`、`test_skills.py` 三个模块级的 `PROJECT_ROOT = Path(__file__).resolve().parent.parent` 删掉，改为导入。
`test_mcp_client.py` 的 `cwd=str(Path(__file__).resolve().parent.parent)` 和 `tests/chat/test_chat.py` 里同样的两处，改为 `cwd=str(PROJECT_ROOT)`。
`tests/chat/test_logging.py` 里 `pathname=__file__` 是日志记录的字段，不动。

- [ ] **步骤 7：改写死的测试路径文案**

- `manage.py test chat.tests.ArchitectureDataTest` → `manage.py test tests.chat.test_chat.ArchitectureDataTest`（`architecture.py` 开头注释、`architecture.html` 页面文案各一处）
- CI 注释里"django 的测试发现规则会把 agent_engine/tests_*.py 一并收进来" → 改成说明用例在顶层 `tests/` 下、文件名必须 `test` 开头
- README、测试文件开头说明里凡是写成 `agent_engine/tests_xxx.py`、`chat/tests_xxx.py` 的路径，改成新路径
- 用这条命令找全：`git grep -n "tests_[a-z_]*\.py\|chat\.tests\b\|agent_engine\.tests_" -- ':!docs'`

- [ ] **步骤 8：CI 加用例数下限检查**

把"单元测试（全量）"那一步的输出留存，后面加一步核对确实跑到了用例：

```yaml
      - name: 单元测试（全量）
        run: |
          set -o pipefail
          python manage.py test -v 2 2>&1 | tee test-output.log

      # 测试一个都没被发现时，manage.py test 照样报 OK——所以单独核对用例数。
      # 下限只防"一个都没跑到"，不是精确数字：以后加用例不用改这里。
      - name: 用例数下限
        run: |
          ran=$(grep -E "^Ran [0-9]+ tests" test-output.log | tail -n 1)
          echo "$ran"
          echo "$ran" | grep -Eq "Ran [1-9][0-9]{2,} tests"
```

- [ ] **步骤 9：运行全量测试**

运行：`python manage.py test`
预期：`Ran 515 tests`（比原来多 1：步骤 1 加的守卫测试）+ `OK`。记录实际数字，后面各任务以它为准。

- [ ] **步骤 10：核对没有残留**

运行：`git ls-files | grep -E "tests_|/tests\.py"`
预期：无输出。另确认 `workspace/` 下没有测试留下的探针文件（`git status --short workspace/` 不显示新文件以外的异常，目录内容与开工前一致）。

- [ ] **步骤 11：Commit**

```bash
git add -A
git commit -m "refactor(tests): 测试集中到顶层 tests/
- agent_engine/tests_*.py → tests/engine/test_*.py，chat/tests_*.py → tests/chat/test_*.py
- 文件名统一 test 开头：manage.py test 只发现 test*.py
- 新增 agent_engine/paths.py，测试里的项目根不再各自按 __file__ 推算
- CI 增加用例数下限检查；补一条守卫测试：MCP 服务端的导入链不读 .env"
```

---

### 任务 2：引擎归组

**文件：**
- 移动：设计文档"引擎"对照表里的 15 项
- 创建：`agent_engine/graph/__init__.py`、`tools/__init__.py`、`memory/__init__.py`、`mcp/__init__.py`、`a2a/__init__.py`（各一行说明本包放什么）
- 修改：`agent_engine/config.py`、`architecture.py`；`chat/` 下引用引擎的模块；`tests/` 下全部测试；`.github/workflows/ci.yml`；`mcp.json.example`；`chat/templates/chat/mcp.html`、`architecture.html`；`chat/static/chat/js/architecture.js`；`README.md`

- [ ] **步骤 1：`git mv`**

先建包目录：`mkdir -p agent_engine/graph agent_engine/tools agent_engine/memory agent_engine/mcp agent_engine/a2a`。然后：

```
agent_engine/agent.py         → agent_engine/graph/react.py
agent_engine/planner.py       → agent_engine/graph/planner.py
agent_engine/checkpoint.py    → agent_engine/graph/checkpoint.py
agent_engine/tools.py         → agent_engine/tools/registry.py
agent_engine/tool_digest.py   → agent_engine/tools/digest.py
agent_engine/skills.py        → agent_engine/tools/skills.py
agent_engine/context.py       → agent_engine/memory/context.py
agent_engine/compaction.py    → agent_engine/memory/compaction.py
agent_engine/mcp_client.py    → agent_engine/mcp/client.py
agent_engine/mcp_config.py    → agent_engine/mcp/config.py
agent_engine/mcp_server.py    → agent_engine/mcp/server.py
agent_engine/mcp_servers/     → agent_engine/mcp/servers/
agent_engine/a2a_protocol.py  → agent_engine/a2a/protocol.py
agent_engine/a2a_server.py    → agent_engine/a2a/server.py
agent_engine/a2a_client.py    → agent_engine/a2a/client.py
```

- [ ] **步骤 2：改搬动文件里的相对导入**

| 文件 | 现在 | 之后 |
|------|------|------|
| `graph/react.py` | `from . import config` | `from .. import config` |
| | `from .context import` | `from ..memory.context import` |
| | `from .skills import` | `from ..tools.skills import` |
| | `from .approvals import` | `from ..approvals import` |
| | `from .tools import` | `from ..tools.registry import` |
| `graph/planner.py` | `from . import config` | `from .. import config` |
| | `from .agent import`（模块级和函数内各一处） | `from .react import` |
| | `from .compaction import` | `from ..memory.compaction import` |
| | `from .tools import` | `from ..tools.registry import` |
| `tools/skills.py` | 函数内 `from .tools import tool as register_tool` | `from .registry import tool as register_tool` |
| `memory/compaction.py` | `from . import config` | `from .. import config` |
| | `from .agent import _make_client` | `from ..graph.react import _make_client` |
| `mcp/config.py` | `from .mcp_client import`（两处） | `from .client import` |
| `mcp/server.py` | `from .tools import`（模块级和函数内各一处） | `from ..tools.registry import` |
| `mcp/servers/fs.py`、`sqlite.py` | `from agent_engine.mcp_server import run_cli` | `from agent_engine.mcp.server import run_cli` |
| `a2a/server.py` | `import agent_engine.a2a_protocol as proto` | `import agent_engine.a2a.protocol as proto` |
| | `from agent_engine.agent import run_agent` | `from agent_engine.graph.react import run_agent` |

`graph/react.py` 和 `graph/planner.py` 里的 `from .checkpoint import` 同包内移动，不用改。
`memory/compaction.py` 里的 `from .context import` 同理。

- [ ] **步骤 3：`PROJECT_ROOT` 收拢到 `paths.py`**

删除各文件自己算的那一行，改为导入：

| 文件 | 导入语句 |
|------|---------|
| `agent_engine/config.py`、`agent_engine/architecture.py` | `from .paths import PROJECT_ROOT` |
| `tools/registry.py`、`tools/skills.py`、`mcp/config.py` | `from ..paths import PROJECT_ROOT` |
| `mcp/servers/common.py` | `from ...paths import PROJECT_ROOT` |

`mcp/servers/__init__.py` 已经是 `from .common import PROJECT_ROOT`，不动。

- [ ] **步骤 4：全仓库替换绝对路径**（范围：所有被跟踪的文件，`docs/` 下已有文档除外）

替换时把全部旧路径并成一个按长度降序的正则、一次扫描，每个旧路径只替换一次（分先后逐条替换的话，`agent_engine.tools` 那条会把刚替换出的 `agent_engine.tools.digest` 再改坏）：

| # | 旧 | 新 |
|---|----|----|
| 1 | `agent_engine.mcp_servers` | `agent_engine.mcp.servers` |
| 2 | `agent_engine.mcp_server` | `agent_engine.mcp.server` |
| 3 | `agent_engine.mcp_client` | `agent_engine.mcp.client` |
| 4 | `agent_engine.mcp_config` | `agent_engine.mcp.config` |
| 5 | `agent_engine.a2a_protocol` | `agent_engine.a2a.protocol` |
| 6 | `agent_engine.a2a_server` | `agent_engine.a2a.server` |
| 7 | `agent_engine.a2a_client` | `agent_engine.a2a.client` |
| 8 | `agent_engine.tool_digest` | `agent_engine.tools.digest` |
| 9 | `agent_engine.tools` | `agent_engine.tools.registry` |
| 10 | `agent_engine.skills` | `agent_engine.tools.skills` |
| 11 | `agent_engine.context` | `agent_engine.memory.context` |
| 12 | `agent_engine.compaction` | `agent_engine.memory.compaction` |
| 13 | `agent_engine.checkpoint` | `agent_engine.graph.checkpoint` |
| 14 | `agent_engine.planner` | `agent_engine.graph.planner` |
| 15 | `agent_engine.agent` | `agent_engine.graph.react` |

文件路径形式的写法（注释、文档、`architecture.py` 的 `files=`、README）按同一张表的斜杠版替换：
`agent_engine/<旧名>.py` → 新路径；`agent_engine/mcp_servers` → `agent_engine/mcp/servers`。

这一步会一并改到：`assertLogs("agent_engine.agent")` 等 5 处日志名、`mcp/servers/__init__.py` 里 `BUILTINS` 的模块名、
测试里按字符串写的模块路径、`mcp.json.example` 的示例命令、MCP 页输入框的占位文字、CI 里的两条命令。

- [ ] **步骤 5：`architecture.py` 的文案**

- 模块说明和页面底部那句"工具定义只在 tools.py 存在一处" → 写成 `tools/registry.py`
- `source` 字段仍是 `agent_engine/architecture.py`（该文件没动）

- [ ] **步骤 6：CI 改成新命令，并加一条守卫**

- `python -m agent_engine.mcp_server` → `python -m agent_engine.mcp.server`（两处）
- 评测那条 `python -m agent_engine.eval --check` 这个任务先不动，任务 3 改
- 新增一步，与任务 1 的守卫测试同义：

```yaml
      - name: MCP 服务端不读 .env
        run: python -c "import sys, agent_engine.mcp.server; assert 'dotenv' not in sys.modules, 'MCP 服务端的导入链经过了 dotenv'"
```

- [ ] **步骤 7：运行全量测试**

运行：`python manage.py test`
预期：`Ran 516 tests`（任务 1 记录的数字）+ `OK`。

- [ ] **步骤 8：逐个导入全部模块**

运行（在仓库根目录）：

```bash
git ls-files 'agent_engine/*.py' 'chat/*.py' | grep -v migrations | sed 's#/#.#g; s#\.py$##' | xargs -n 1 python -c "import sys, importlib; importlib.import_module(sys.argv[1])"
```

需要 Django 环境的 `chat.*` 模块若因缺少 `DJANGO_SETTINGS_MODULE` 导入失败，改用 `python manage.py shell -c` 逐个导入。
预期：没有 `ModuleNotFoundError` / `ImportError`。

- [ ] **步骤 9：残留检查**

运行：

```bash
git grep -nE "agent_engine[./](agent|planner|checkpoint|skills|context|compaction|mcp_(client|config|server|servers)|a2a_(protocol|server|client)|tool_digest)([./]|\b)" -- ':!docs'
git grep -nE "agent_engine\.tools([^.]|$)" -- ':!docs'
```

预期：两条都无输出（第二条排除了 `tools.registry` / `tools.digest` / `tools.skills` 这三个合法写法）。

- [ ] **步骤 10：Commit**

```bash
git add -A
git commit -m "refactor(engine): 按职责归组为 graph / tools / memory / mcp / a2a

- agent.py → graph/react.py，planner.py、checkpoint.py → graph/（整文件搬家，编排的落点）
- tools.py、tool_digest.py、skills.py → tools/；context.py、compaction.py → memory/
- mcp_*.py、mcp_servers/ → mcp/；a2a_*.py → a2a/
- PROJECT_ROOT 只在 agent_engine/paths.py 定义一处，其余导入（config.py 会在 import 时读 .env，
  所以不放那里）
- 启动命令随之变化：python -m agent_engine.mcp.server、agent_engine.mcp.servers.fs|sqlite、
  agent_engine.a2a.client；已入库的内置 MCP 服务需在 /mcp 页点「更新配置」"
```

---

### 任务 3：评测搬到顶层 `eval/`

**文件：**
- 移动：`agent_engine/eval/{__init__,__main__,compare,dataset,runner}.py` → `eval/`
- 修改：`eval/runner.py`、`eval/dataset.py`、`tests/eval/test_eval.py`、`eval/tasks.json`（一句提示文字）、`.github/workflows/ci.yml`、`README.md`

- [ ] **步骤 1：`git mv`**

```bash
git mv agent_engine/eval/__init__.py agent_engine/eval/__main__.py agent_engine/eval/compare.py agent_engine/eval/dataset.py agent_engine/eval/runner.py eval/
```

- [ ] **步骤 2：改 `eval/runner.py` 的导入与路径**

| 现在 | 之后 |
|------|------|
| `from .. import config` | `from agent_engine import config` |
| `from ..agent import run_agent` | `from agent_engine.graph.react import run_agent` |
| `from ..tools import WORKSPACE` | `from agent_engine.tools.registry import WORKSPACE` |
| `REPORTS_DIR = Path(__file__).resolve().parent.parent.parent / "eval" / "reports"` | `REPORTS_DIR = Path(__file__).resolve().parent / "reports"` |

`from . import dataset` 不动。

- [ ] **步骤 3：改 `eval/dataset.py` 的路径**

`DEFAULT_PATH = Path(__file__).resolve().parent.parent.parent / "eval" / "tasks.json"` → `DEFAULT_PATH = Path(__file__).resolve().parent / "tasks.json"`。

- [ ] **步骤 4：改其余引用**

- `tests/eval/test_eval.py`：`from agent_engine.eval import dataset, runner` → `from eval import dataset, runner`；`from agent_engine.eval.dataset import Task` → `from eval.dataset import Task`。文件里若有直接写 `agent_engine.eval` 的字符串一并改。
- CI：`python -m agent_engine.eval --check` → `python -m eval --check`
- README：`python -m agent_engine.eval` 三处写法 → `python -m eval`；`agent_engine/eval/` → `eval/`
- `eval/tasks.json` 里的提示文字 `python -m agent_engine.eval --check` → `python -m eval --check`

- [ ] **步骤 5：运行全量测试**

运行：`python manage.py test`
预期：与任务 2 相同的用例数 + `OK`。

- [ ] **步骤 6：确认 `eval` 解析到本仓库的包，题库体检能跑**

运行：`python -c "import eval; print(eval.__file__)"`
预期：打印本仓库 `eval/__init__.py` 的路径（不是别的同名包）。

运行：`python -m eval --check`
预期：体检通过，退出码 0。

- [ ] **步骤 7：Commit**

```bash
git add -A
git commit -m "refactor(eval): 评测代码搬到顶层 eval/，与题库放在一起

- 命令由 python -m agent_engine.eval 改为 python -m eval"
```

---

### 任务 4：拆 `chat/views.py`

**文件：**
- 删除：`chat/views.py`
- 创建：`chat/views/__init__.py`、`common.py`、`pages.py`、`sessions.py`、`tools.py`、`skills.py`、`config.py`、`stream.py`、`runs.py`、`approvals.py`、`mcp.py`
- 修改：`tests/chat/` 下引用 `chat.views` 的测试、`agent_engine/architecture.py`（4 个节点的 `files=`）

- [ ] **步骤 1：按表切分**

函数归属以设计文档"宿主"一节为准（与 `views.py` 的实际函数一一对应，没有遗漏的函数）。补充约定：

- `HEARTBEAT_SECONDS`、`_approval_coordinators`、`_approval_lock` 归 `stream.py`；`approvals.py` 从 `.stream` 导入后两者。
- `_json_body` 归 `common.py`，谁用谁导入。
- 每个模块只带自己用到的 import。各视图函数上的 `@csrf_exempt`、`logger = logging.getLogger(__name__)` 跟着走。
- `__init__.py`：保留原来那段端点清单的文档字符串；只重新导出 `chat/urls.py` 用到的视图函数，不导出下划线开头的内部名字。
- 函数体、注释一字不改——这个任务是纯搬家。

- [ ] **步骤 2：改测试的打桩目标**

| 现在 | 之后 | 处数 |
|------|------|------|
| `chat.views.run_agent` | `chat.views.stream.run_agent` | 14 |
| `chat.views.run_planned` | `chat.views.stream.run_planned` | 15 |
| `chat.views.MCPHub` | `chat.views.stream.MCPHub` | 13 |
| `chat.views.StreamingHttpResponse` | `chat.views.stream.StreamingHttpResponse` | 1 |
| `chat.views.MCPClient` | `chat.views.mcp.MCPClient` | 2 |
| `from chat.views import _digest_state` | `from chat.views.mcp import _digest_state` | 1 |

另有 4 处是经包对象取名字的，改成从子模块取：

- `tests/chat/test_plan.py` 的 `plain_planner`：`from chat import views` + `views.run_agent` → `from chat.views import stream` + `stream.run_agent`
- `tests/chat/test_logging.py` 的 `_decide`：读写 `_approval_coordinators` 的那个模块对象改为 `chat.views.stream`
- `tests/chat/test_chat.py` 的 `_open_stream`、`tests/chat/test_runs.py` 里 `__import__("chat.views", …)`：取 `StreamingHttpResponse` 的模块改为 `chat.views.stream`

- [ ] **步骤 3：改 `architecture.py` 里 4 个节点的 `files=`**

| 节点 | `files=` |
|------|---------|
| `api-chat` | `["chat/views/stream.py", "chat/views/runs.py"]` |
| `api-sessions` | `["chat/views/sessions.py"]` |
| `api-config` | `["chat/views/config.py", "chat/views/tools.py"]` |
| `api-mcp` | `["chat/views/mcp.py"]` |

- [ ] **步骤 4：检查没有未定义的全局名**

保存下面的脚本到仓库外的临时文件（不要放进仓库），对 `chat/views/` 下每个文件各跑一次：

```python
import builtins, symtable, sys

path = sys.argv[1]
top = symtable.symtable(open(path, encoding="utf-8").read(), path, "exec")
defined = {s.get_name() for s in top.get_symbols()
           if s.is_assigned() or s.is_imported() or s.is_namespace()} | set(dir(builtins))

def walk(table):
    for sym in table.get_symbols():
        if sym.is_referenced() and sym.is_global() and sym.get_name() not in defined:
            print(f"{path}: {table.get_name()} 用到了未定义的名字 {sym.get_name()}")
    for child in table.get_children():
        walk(child)

walk(top)
```

预期：对 11 个文件都无输出。

- [ ] **步骤 5：运行全量测试与系统检查**

运行：`python manage.py test`
预期：与任务 3 相同的用例数 + `OK`。

运行：`python manage.py check`
预期：`System check identified no issues`.

- [ ] **步骤 6：Commit**

```bash
git add -A
git commit -m "refactor(chat): views.py 拆成 views/ 包

页面、会话、工具与技能、配置、SSE 流、断点续跑与计划确认、工具审批、MCP 管理，
各一个模块；chat/urls.py 经 views/__init__.py 的重新导出取视图函数，路由不变。"
```

---

### 任务 5：文档收尾

**文件：**
- 修改：`README.md`（项目结构一节、残留的旧路径与旧命令、示例日志里的 logger 名）、`CHANGELOG.md`

- [ ] **步骤 1：README 的项目结构一节按最终目录重画**

以 `git ls-files` 的实际结果为准画出顶层与 `agent_engine/`、`tests/`、`eval/`、`chat/` 四处，每个目录一行说明。

- [ ] **步骤 2：README 其余部分**

- 残留检查（任务 2 步骤 9 的两条命令，再加一条 `git grep -n "chat/views\.py\|agent_engine[./]eval\|manage.py test chat\." -- ':!docs'`）全部无输出
- 示例日志里的 logger 名：`agent_engine.agent` → `agent_engine.graph.react`，`chat.views` → `chat.views.stream` 等对应模块名
- 断点续跑、规划模式、日志等章节里指向源码的路径核对一遍

- [ ] **步骤 3：CHANGELOG 的 `Unreleased` 下加一节**

```markdown
### 变更

- 仓库目录按职责重排，行为不变：
  - 测试集中到顶层 `tests/`（`engine/`、`chat/`、`eval/`）
  - 引擎归组为 `graph/`（编排）、`tools/`、`memory/`、`mcp/`、`a2a/`
  - 评测代码搬到顶层 `eval/`；`chat/views.py` 拆成 `views/` 包
- 命令行入口随之改名：

  | 旧 | 新 |
  |----|----|
  | `python -m agent_engine.mcp_server` | `python -m agent_engine.mcp.server` |
  | `python -m agent_engine.mcp_servers.fs` / `.sqlite` | `python -m agent_engine.mcp.servers.fs` / `.sqlite` |
  | `python -m agent_engine.a2a_client` | `python -m agent_engine.a2a.client` |
  | `python -m agent_engine.eval` | `python -m eval` |

- 日志里的 logger 名跟着模块名变（例如 `agent_engine.agent` → `agent_engine.graph.react`）

### 需要手动处理

- 升级后在 `/mcp` 页对内置的 `filesystem`、`sqlite` 服务各点一次「更新配置」：
  数据库里存的是旧的启动命令，不更新的话这两个服务的工具不会出现
```

- [ ] **步骤 4：运行全量测试**

运行：`python manage.py test`
预期：与任务 4 相同的用例数 + `OK`（文档不该影响测试，跑一遍确认没误伤）。

- [ ] **步骤 5：Commit**

```bash
git add -A
git commit -m "docs: README 按新目录重画项目结构，CHANGELOG 记录目录重排与命令改名"
```

---

### 任务 6：最终验证与合回 `main`

**文件：** 不改源码

- [ ] **步骤 1：CI 同款命令逐条跑一遍**（都在 worktree 根目录）

```bash
python manage.py check
python manage.py test -v 2 2>&1 | tee /tmp/repo-layout-test.log; echo "exit=$?"
grep -E "^Ran [0-9]+ tests" /tmp/repo-layout-test.log | tail -n 1
python -m eval --check
python -c "import sys, agent_engine.mcp.server; assert 'django' not in sys.modules, 'MCP 服务端意外 import 了 Django'"
python -c "import sys, agent_engine.mcp.server; assert 'dotenv' not in sys.modules, 'MCP 服务端的导入链经过了 dotenv'"
python -c "from agent_engine.mcp.server import build_asgi_app; app = build_asgi_app(); print('routes:', [r.path for r in app.routes])"
```

预期：检查无问题；用例数与任务 5 一致且全绿；体检通过；三条 `python -c` 都退出码 0。

- [ ] **步骤 2：另起端口冒烟**（worktree 里是一个全新的空库，不涉及任何真实数据）

```bash
python manage.py migrate
python manage.py runserver 127.0.0.1:8013 --noreload
```

逐个访问并确认状态码：

| 请求 | 预期 |
|------|------|
| `GET /`、`/mcp`、`/architecture` | 200 |
| `GET /architecture/data` | 200，返回的 JSON 里每个节点的 `files` 都能对上磁盘上的文件 |
| `GET /chat/sessions`、`/chat/tools`、`/chat/config`、`/chat/mcp`、`/chat/skills` | 200 |
| `POST /chat/orchestration`（不存在的 session_id） | 404，JSON 里是"会话不存在" |
| `POST /chat/stream`（`{"message":"嗨"}`） | 200 的 SSE；因为没配模型，流里是一条可读的 `error` 事件，服务端没有 traceback |

验证完停掉这个临时服务。

- [ ] **步骤 3：核对 `workspace/` 没有被测试污染**

运行：`git status --short workspace/ ; ls workspace`
预期：只有开工前就有的内容（开工时是空目录）。

- [ ] **步骤 4：快进合回 `main`**

回到仓库主目录。主目录里那两份未跟踪的文档与分支上已提交的内容是同一份的旧版本，直接删掉再合并：

```bash
rm docs/superpowers/specs/2026-12-13-repo-layout-design.md docs/superpowers/plans/2026-12-13-repo-layout.md
git merge --ff-only refactor/repo-layout
git worktree remove .worktrees/repo-layout
git branch -d refactor/repo-layout
```

- [ ] **步骤 5：在主目录再跑一遍全量测试**

运行：`python manage.py test`
预期：与任务 5 相同的用例数 + `OK`。

- [ ] **步骤 6：向用户交代收尾事项**（不是命令，是最终汇报里必须写明的三件事）

- 8000 端口的服务需要重启一次
- 需要在 `/mcp` 页对 `filesystem`、`sqlite` 各点一次「更新配置」
- 没有推送；CI 的新步骤要等推送后才能在 GitHub 上真正跑一遍，本地只验证了等价命令
