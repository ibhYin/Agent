"""端点：
- GET  /                       聊天页面
- GET  /chat/sessions          会话列表（左栏用）
- POST /chat/sessions/create   新建空会话
- POST /chat/sessions/rename   重命名
- POST /chat/sessions/delete   删除会话及其消息
- GET  /chat/history?session_id=...   加载某会话的历史消息
- GET  /chat/tools             可用工具列表（本地 @tool + 外部 MCP，自动合并）
- GET  /chat/config            当前生效的 LLM 配置（不含 key 明文）
- POST /chat/config-save       保存 LLM 配置（key 加密存 DB，空值不覆盖）
- POST /chat/stream            发送一条消息，SSE 流式返回 agent 的全部过程
- POST /chat/approve           用户确认一次待执行的工具调用（凭 approval_token）
- GET  /chat/runs/pending      会话最近一条可恢复的运行（前端"继续执行"按钮用）
- POST /chat/runs/resume       从断点恢复一次被中断的运行（SSE，与 /chat/stream 同构）
- POST /chat/runs/plan-confirm 确认/修改/拒绝一份待确认的计划（SSE，接着执行）
- POST /chat/orchestration     设置会话的规划模式（auto/plan/off）
- GET  /chat/mcp               外部 MCP 服务配置（文件 + 数据库，env 不回显）
- POST /chat/mcp/save          新增或更新一个 MCP 服务
- POST /chat/mcp/delete        删除一个数据库里的 MCP 服务
- POST /chat/mcp/test          试连一个服务并列出它能提供的工具
- GET  /chat/skills            技能列表 + 各自的调用策略（设置面板用）
- POST /chat/skills-mode       设置一个技能的调用策略（both/explicit/off）"""

from .pages import mcp_page, architecture_data, architecture_page, index
from .sessions import session_delete, session_rename, history, session_create, sessions
from .tools import tools
from .skills import skills, skill_mode_save
from .config import config_save, current_config
from .stream import chat_stream
from .runs import orchestration_save, plan_confirm, resume_run, pending_run
from .approvals import approve_tool
from .mcp import mcp_status, mcp_confirm_tools, mcp_list, mcp_test_stored, mcp_test, mcp_delete, mcp_builtin, mcp_save, mcp_toggle
