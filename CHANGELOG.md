# 更新日志

本文件记录每个版本的改动，格式参照 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### 变更

- **Web 框架从 Django 迁移到 FastAPI**（接口与行为 1:1 保留，前端一行未改）：
  - 页面仍由服务端渲染（模板转 Jinja2 兼容子集），数据交互不变（JSON + SSE）
  - SSE 断开检测改为 ASGI 原生：删除只对 runserver 生效的 socket 猴补丁
    （`chat/disconnect.py`），新增 `_sse_body` 包裹层保证断开后收尾链一定执行
  - 引擎与宿主的最后一处框架耦合移除：`agent_engine.mcp.config` 不再 import
    `chat.models`，数据库 MCP 配置由宿主读好传入（`load_specs` 增加 `db_specs` 参数）
  - 中间件、启动清扫、错误形状（`{"error": ...}`）、SSE 线格式与心跳逐条对应；
    CSRF/auth/session 等 Django 未使用组件随迁移删除
  - 新增「单进程约束」：工具审批与 A2A 任务队列依赖进程内存

- 仓库目录按职责重排，行为不变：
  - 测试集中到顶层 `tests/`（`engine/`、`chat/`、`eval/`），文件名统一 `test` 开头
  - 引擎归组为 `graph/`（编排）、`tools/`、`memory/`、`mcp/`、`a2a/`
  - 评测代码搬到顶层 `eval/`，和题库放在一起
  - `chat/views.py` 拆成 `views/` 包
  - 新增 `agent_engine/paths.py`：项目根目录只在这一处定义，没有 import 副作用
- 命令行入口随之改名：

  | 旧 | 新 |
  |----|----|
  | `python -m agent_engine.mcp_server` | `python -m agent_engine.mcp.server` |
  | `python -m agent_engine.mcp_servers.fs` / `.sqlite` | `python -m agent_engine.mcp.servers.fs` / `.sqlite` |
  | `python -m agent_engine.a2a_client` | `python -m agent_engine.a2a.client` |
  | `python -m agent_engine.eval` | `python -m eval` |

- 日志里的 logger 名跟着模块名变（例如 `agent_engine.agent` → `agent_engine.graph.react`，
  `chat.views` → `chat.views.stream` 等）
- CI 增加两道检查：用例数下限（测试一个都没被发现时 `manage.py test` 照样报通过）、
  MCP 服务端的导入链不读 `.env`

### 需要手动处理

- 升级后在 `/mcp` 页对内置的 `filesystem`、`sqlite` 服务各点一次「更新配置」：
  数据库里存的是旧的启动命令，不更新的话这两个服务的工具不会出现
- Web 框架从 Django 换成 FastAPI，启动方式变化：

  | 旧 | 新 |
  |----|----|
  | `python manage.py migrate` | 不需要了：应用启动时自动建表（现有 sqlite 原样复用） |
  | `python manage.py runserver` | `uvicorn glassbox.app:app --host 127.0.0.1 --port 3002` |
  | `python manage.py test` | `python -m unittest discover -s tests -t .` |
  | `LOG_LEVEL=DEBUG python manage.py runserver` | `LOG_LEVEL=DEBUG uvicorn glassbox.app:app` |

  已加密的 API Key 与全部历史数据无需迁移（表结构与加密派生逻辑逐字保留）；
  服务必须单进程运行（工具审批与 A2A 任务队列依赖进程内存，uvicorn 不要加 `--workers`）。
- **默认端口从 8000 改为 3002**（`start.command` 与 README 同步更新）：
  书签、脚本里指向 `127.0.0.1:8000` 的地址要改成 `127.0.0.1:3002`；
  A2A 参考客户端（`agent_engine/a2a/client.py`）的默认连接地址已同步
- 可选清理：库里残留的 Django 系统表（`auth_*`、`django_*`）已无用途，
  跑 `scripts/cleanup_django_tables.sh` 可先备份再删掉（业务表不动）

## [0.1.0] - 2026-12-13

首个带版本号的发布。此前的 50 个提交是开发过程记录，没有打过版本，
这里按模块汇总到 0.1.0 名下。

### 新增

**智能体引擎**
- ReAct 循环：想一步、做一步，显式思考进右栏；最多 10 轮迭代
- 规划模式（plan-and-execute）：先拆成步骤清单、用户确认后执行，执行中走不通就自动重规划；
  支持最多 3 个步骤并行；计划在刷新后仍可见，确认时可以增删步骤、改标题与说明
- 会话级模式开关：自动（模型判断）/ 总是规划 / 关
- Agent Skill 机制：按需加载的操作手册，`/命令` 显式调用，三档调用策略
- 上下文管理：最老的一段历史压成摘要并落库复用，上下文分两层裁剪
- 任务断点续跑：检查点落库，中断后从未完成处继续（格式 v2，兼容旧数据）
- LLM 临时性失败自动重试；客户端断开后 1–2 秒内停下

**MCP 与安全**
- agent 可调用外部 MCP 服务（stdio / SSE），有 MCP 管理页（状态、启停、内置服务）
- 本地 MCP 服务：文件系统、SQLite 只读
- 工具注册表对外暴露成 MCP 服务
- 有副作用的工具执行前需用户确认；服务端反向确认（elicitation）
- 远程 MCP 服务支持 headers 鉴权；工具清单指纹，检测远程服务的描述变更

**A2A**
- A2A v1.0 服务端：把 agent 本身暴露给其他 agent

**界面与宿主**
- 三段式工作台：会话列表、对话、执行痕迹；四套主题
- 多会话，最终回答落库
- 交互式功能架构页 `/architecture`
- LLM 配置存数据库（设置面板），`.env` 兜底，密钥加密存储

**可观测与工程**
- 结构化日志与请求关联 ID：控制台人类可读，`logs/app.jsonl` 按天轮转 JSON；
  只记元数据，不记消息正文与工具参数
- 任务级评测：给「agent 到底行不行」打分
- GitHub Actions 持续集成

### 修复

- 开发环境改用 conda `agent`（Python 3.13），依赖写死版本区间，
  HTTP 模块判断只认 openai 的核心依赖（此前在部分环境会 ModuleNotFoundError）
- 冷启动时工具列表漏掉 `load_skill`
- Thought 不再取决于模型是否吐 reasoning 字段
- `base_url` 不再盲目补 `/v1`
- 仓库改名后 MCP 配置失效无从发现
- 工具元数据为空时确认判断报错

### 已知限制

- A2A 任务不走规划模式
- 规划模式的判断、规划、汇总与执行共用一份 LLM 配置
- 续跑时正在执行的步骤会重跑一遍，已产生的副作用可能重复
- `@csrf_exempt` 用于本地学习场景，生产环境需改为 token 校验

[Unreleased]: https://github.com/ibhYin/Agent/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/ibhYin/Agent/releases/tag/v0.1.0
