# 目录重排设计

日期：2026-12-13　状态：已批准，待实施

## 意图

用户接下来打算用 LangGraph 替换手写的 agent 编排。在换框架之前，先把仓库目录按"是什么"
重新归置，让"编排"和"与框架无关的能力"分开，替换时有明确的落点。

用户已确认：

- 这一轮只重排目录，不引入 LangGraph
- 框架的事之后再说

现状问题（都已核对过代码）：

- 测试和源码混放：`agent_engine/` 里 14 个测试文件约 4000 行，`chat/` 里 9 个
- `chat/views.py` 1210 行，页面、会话、配置、SSE、断点续跑、计划确认、MCP 管理全在一个文件
- 按成文时间而不是职责分：MCP 散在 `mcp_client / mcp_config / mcp_server / mcp_servers/`，
  评测代码在引擎里而题库在顶层，`PROJECT_ROOT` 在 6 个文件里各算一遍
- 编排和能力缠在 `agent.py` 一个文件里

## 目标 / 非目标 / 反目标

- 目标：按职责归置；`graph/` 成为以后替换编排的唯一落点；测试集中到 `tests/`
- 非目标：引入 LangGraph；拆 `agent.py` 内部；改任何接口、事件流、表结构
- 反目标：任何一步之后测试变红，或者测试数变了却没人发现；静默改错路径
  （例如把文件写到别的 `workspace/`）；留下一批只为兼容旧路径而存在的空壳文件

## 搬迁对照表

### 引擎 `agent_engine/`

| 现在 | 之后 |
|------|------|
| `agent.py` | `graph/react.py` |
| `planner.py` | `graph/planner.py` |
| `checkpoint.py` | `graph/checkpoint.py` |
| `tools.py` | `tools/registry.py` |
| `tool_digest.py` | `tools/digest.py` |
| `skills.py` | `tools/skills.py` |
| `context.py` | `memory/context.py` |
| `compaction.py` | `memory/compaction.py` |
| `mcp_client.py` | `mcp/client.py` |
| `mcp_config.py` | `mcp/config.py` |
| `mcp_server.py` | `mcp/server.py` |
| `mcp_servers/` | `mcp/servers/` |
| `a2a_protocol.py` | `a2a/protocol.py` |
| `a2a_server.py` | `a2a/server.py` |
| `a2a_client.py` | `a2a/client.py` |
| `eval/` | 顶层 `eval/`（见下） |
| `config.py`、`approvals.py`、`architecture.py` | 不动 |
| （新增）`paths.py` | 只定义 `PROJECT_ROOT`，没有任何 import 副作用 |

`graph/` 这次只做整文件搬家。`state.py / nodes / events.py / build.py` 那种拆法等定了框架再做——
节点的形状取决于用什么框架，现在拆是猜。

### 评测：`agent_engine/eval/` → 顶层 `eval/`

`eval/` 现在只有数据（`tasks.json`、`reports/`），代码在引擎里。评测是引擎的使用方，
和 `chat/`、A2A 宿主同类，所以并到数据旁边：

```
eval/
├── __init__.py  __main__.py
├── dataset.py   runner.py   compare.py
├── tasks.json
└── reports/          （gitignore）
```

命令随之变化：`python -m agent_engine.eval` → `python -m eval`。

### 测试：`tests/engine/`、`tests/chat/`、`tests/eval/`

| 现在 | 之后 |
|------|------|
| `agent_engine/tests_<名字>.py`（13 个） | `tests/engine/test_<名字>.py` |
| `agent_engine/tests_eval.py` | `tests/eval/test_eval.py` |
| `chat/tests.py` | `tests/chat/test_chat.py` |
| `chat/tests_<名字>.py`（8 个） | `tests/chat/test_<名字>.py` |

**文件名必须是 `test` 开头。** `manage.py test` 默认只发现 `test*.py`，仓库没有改过这条规则；
名字不带 `test` 前缀的话测试一个都跑不到，而且照样报 OK。每步验收除了全绿，还要核对用例数没有减少
（CI 里加一条用例数下限检查）。
顺带避开另一个坑：不带前缀会出现 `tests/engine/logging.py`，直接运行这个文件时会把标准库 `logging` 顶掉。

引擎测试原本就是绝对导入（`import agent_engine.agent`），搬家只需跟着源码改路径。
宿主测试用的是相对导入（`from .models import`、`from .views import`、`from .tests_a2a import`），
全部改成绝对导入（`from chat.models import`、`from tests.chat.test_a2a import`）。

**测试里自己算项目根的地方**（审阅时查到 5 处，分布在 `tests_mcp_server`、`tests_mcp_servers`、
`tests_mcp_client` 和 `chat/tests.py`）：它们按 `__file__` 往上两级算，搬进 `tests/<组>/` 之后会指到
`tests/` 目录。其中 4 处会让子进程找不到包、用例直接变红；有 1 处是清理探针文件用了
`missing_ok=True`，路径错了不报错，文件会留在真正的 `workspace/` 里——这一处测试查不出来，要靠人核对。
统一改成从 `agent_engine.paths` 导入。

### 宿主 `chat/`：`views.py` → `views/`

| 模块 | 内容 |
|------|------|
| `__init__.py` | 端点清单的文档字符串 + 重新导出全部**视图函数**（`chat/urls.py` 的 `views.xxx` 不用改） |
| `common.py` | `_json_body` |
| `pages.py` | `index`、`mcp_page`、`architecture_page`、`architecture_data` |
| `sessions.py` | `history`、`_with_plans`、`_session_dict`、`sessions`、`session_create`、`session_rename`、`session_delete` |
| `tools.py` | `tools`（可用工具列表） |
| `skills.py` | `skills`、`skill_mode_save` |
| `config.py` | `current_config`、`config_save` |
| `stream.py` | `_stream_agent_run`、`chat_stream`、`HEARTBEAT_SECONDS`、确认协调器登记表 `_approval_coordinators` / `_approval_lock` |
| `runs.py` | `pending_run`、`resume_run`、`plan_confirm`、`orchestration_save`、`_llm_config`、`resume_point_of`、`_resumable_run`、`_resume_response` |
| `approvals.py` | `approve_tool` |
| `mcp.py` | `_spec_to_dict` 到 `mcp_status` 的全部 MCP 管理端点 |

`chat/a2a_views.py` 不拆，只改它指向引擎的 import（它有自己的 1000 行测试，全部按 `a2a_views.X` 打桩）。

## 连带要改的地方

- **`PROJECT_ROOT` 只留一处**：现在 6 个文件各写一遍 `Path(__file__).resolve().parent.parent`，
  搬进子目录后深度会变，算错就是静默写错目录。
  唯一定义放在新增的 `agent_engine/paths.py`，其余文件从它导入（`config.py` 也从它导入）。
  **不放进 `config.py`**：`config.py` 在 import 时会读 `.env`，而独立的 MCP 服务进程
  （`mcp.server`、两个内置服务）现在不经过 `config`，也就拿不到 `.env` 里的 API Key；
  放进 `config.py` 会让每个内置 MCP 子进程的环境里多出这把密钥。
  `eval/` 的 `DEFAULT_PATH`、`REPORTS_DIR` 改成相对 `eval/` 自己算。
- **import**：源码、测试里的 `agent_engine.agent` 等全部改到新路径。
  函数内的相对导入有 3 处要跟着改深度（`skills.py` 和 `mcp_server.py`、`planner.py` 各一处），
  改错会在 import 期报错，不会静默。
- **按 logger 名抓日志的测试有 5 处**（`assertLogs("agent_engine.agent")` 4 处、
  `assertLogs("agent_engine.planner")` 1 处），模块改名后要跟着改，否则测试变红。
- **测试打桩目标**（拆 `views/` 之后）：
  - `chat.views.run_agent / run_planned / MCPHub / StreamingHttpResponse` → `chat.views.stream.*`
    （共 43 处打桩）
  - `chat.views.MCPClient` → `chat.views.mcp.MCPClient`
  - `from .views import _digest_state` → `from chat.views.mcp import _digest_state`
  - 经包对象取内部名字的 4 处要改成从子模块取：测试桩 `plain_planner` 调的 `views.run_agent`、
    两处直接读写 `_approval_coordinators`、两处经包对象取 `StreamingHttpResponse`
- **`architecture.py`**：节点的 `files=` 列表改成新路径。`validate()` 会检查文件存在，已有测试断言为空；
  这些路径还会被拼成页面上指向 GitHub 的链接。第 2 步改引擎相关节点，第 5 步改指向 `chat/views.py` 的 4 个节点。
  另有三处文案：模块开头和架构页上的单测命令示例、页面底部的"工具定义只在 tools.py 存在一处"。
- **命令行入口**（文档、CI、示例里出现）：
  - `python -m agent_engine.mcp_server` → `python -m agent_engine.mcp.server`
  - `python -m agent_engine.mcp_servers.fs|sqlite` → `python -m agent_engine.mcp.servers.fs|sqlite`
  - `python -m agent_engine.a2a_client` → `python -m agent_engine.a2a.client`
  - `python -m agent_engine.eval` → `python -m eval`
  - `manage.py test chat.tests.XxxTest` → `manage.py test tests.chat.test_chat.XxxTest`
- **清单之外、审阅时补上的写死位置**：`mcp.json.example` 的示例启动命令、
  MCP 管理页 args 输入框的占位文字（`agent_engine.mcp_servers.fs`）、题库 `eval/tasks.json` 里一句
  提示文字（`python -m agent_engine.eval --check`）。
- **`.github/workflows/ci.yml`**：上面的命令与注释。
- **`README.md`**：约 60 处路径；项目结构一节重画；示例日志里的 logger 名。
- **`CHANGELOG.md`**：`Unreleased` 下加一条"变更"，写明新旧命令对照。

## 步骤顺序

每步结束都要：`manage.py test` 全绿且用例数不减少（开工时 515；第一步会加一条守卫测试，之后以它为准）、
`manage.py check` 通过，然后本地提交一个。不推送。

施工放在仓库内的独立 worktree（`.worktrees/`）里，不在 8000 端口服务所在的目录里改文件；
全部做完后快进合回 `main`。这样施工期间那个服务不会反复重载，只在合回时重载一次。

1. **测试搬进 `tests/`**（只动测试文件和它们的 import；源码不动）
2. **引擎归组**（`git mv` + 改 import + 新增 `paths.py` + `architecture.py` 的文件列表与文案 + CI/README 里的命令）
3. **评测搬到顶层 `eval/`**
4. **文档收尾**（README 项目结构、CHANGELOG）——并进第 2、3 步各自的提交里也可，由建造者定
5. **拆 `chat/views.py`**（最后做，可单独砍掉：它和 LangGraph 无关，价值是让宿主也好读）

第 5 步如果中途想停，前四步自成一体。

## 验证

除每步的全量测试外，全部做完后手动过一遍：

- `python manage.py check`
- `python -m eval --check`
- `python -c "import sys, agent_engine.mcp.server; assert 'django' not in sys.modules"`
  和 `from agent_engine.mcp.server import build_asgi_app`（CI 里的两条）
- 同样的方式确认 `agent_engine.mcp.server` 的 import 链不经过 `dotenv`（`paths.py` 不带副作用）
- 另起端口起服务：`/architecture/data` 能出图、`/chat/tools` 能列工具、发一条消息走普通循环正常
- 残留检查：源码里不应再有 `agent_engine.agent`、`agent_engine.planner`、`agent_engine.checkpoint`、
  `agent_engine.skills`、`agent_engine.context`、`agent_engine.compaction`、`agent_engine.mcp_…`、
  `agent_engine.a2a_…`、`agent_engine.tool_digest`、`agent_engine.eval`、`agent_engine.tools`（后面不跟 `.registry` / `.digest` / `.skills`）。
  历史文档 `docs/` 里的旧路径不改。

## 对现有环境的直接影响

- **数据库里存着两条旧命令。** `chat_mcpserverconfig` 表里的 `filesystem` 和 `sqlite` 两个内置服务，
  启动参数是 `-m agent_engine.mcp_servers.fs` / `…sqlite`。第 2 步之后这两个子进程起不来；
  错误不会抛到页面上，只记一条 warning，对应工具从 agent 里消失。
  MCP 管理页会把它们标成"配置已过期"——这是现成的机制（内置定义变了就提示更新）。
  **需要用户在 `/mcp` 页对这两个服务各点一次"更新配置"。** 本机 `mcp.json` 是空的，不受影响。
- **8000 端口的服务不受施工影响，但合回 `main` 时会自动重载一次。** 施工在独立的 worktree 里进行，
  文件不会落盘到它的目录；不去动这个进程。合回之后建议重启一次。
- **模块路径变了**：仓库外凡是写死旧路径的地方会失效（编辑器配置、笔记、别的机器上的 MCP 客户端配置），
  这些没法替用户检查。
- **日志里的 logger 名会变**：引擎的 `agent_engine.agent` → `agent_engine.graph.react`，
  宿主的 `chat.views` → `chat.views.stream` 等。按旧名字过滤日志的地方需要跟着改。

## 我替用户做的决定（用户可推翻）

| 决定 | 备选 |
|------|------|
| 旧模块路径不留兼容壳，命令直接换新写法 | 在 `agent_engine/mcp_server.py` 等处留转发模块 |
| 库里那两条旧命令靠用户在 `/mcp` 页手动"更新配置" | 加一条数据迁移自动改写 |
| `graph/` 只整文件搬家，不拆 `state/nodes/events` | 现在就按 LangGraph 的节点形状拆 |
| `architecture.py` 留在 `agent_engine/`（页面文案和测试都写着这个路径） | 挪到 `chat/` |
| `chat/a2a_views.py` 不拆 | 一并拆进 `views/` |
| 测试目录叫 `tests/`，文件用 `test_` 前缀，下设 `engine/ chat/ eval/` | 留在各包内；或文件名不带前缀并改发现规则 |
| `PROJECT_ROOT` 放进新增的无副作用 `paths.py` | 放进 `config.py`；或各文件继续各算各的 |
| `config.py`、`approvals.py` 留在引擎顶层 | 各自归入 `graph/` |
| 每步一个本地提交，不打版本标签（内部重构，随下一个版本发布） | 整体一个提交 |
