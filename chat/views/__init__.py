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


from .approvals import router as approvals_router
from .config import router as config_router
from .mcp import router as mcp_router
from .pages import router as pages_router
from .runs import router as runs_router
from .sessions import router as sessions_router
from .skills import router as skills_router
from .stream import router as stream_router
from .tools import router as tools_router

# FastAPI 应用按域挂载：业务 API 统一挂在 prefix="/chat" 下（上面列的是
# 最终 URL），页面路由与 a2a 路由无共同前缀、不加 prefix；a2a 端点在 P5 迁入
routers = [
    pages_router,
    sessions_router,
    tools_router,
    skills_router,
    config_router,
    stream_router,
    approvals_router,
    runs_router,
    mcp_router,
]
