from django.urls import path

from . import a2a_views, views

urlpatterns = [
    path("", views.index, name="index"),
    path("mcp", views.mcp_page, name="mcp_page"),
    path("architecture", views.architecture_page, name="architecture_page"),
    # A2A（Agent2Agent）：对外提供 agent 能力（协议 v1.0）
    path("agent-card.json", a2a_views.agent_card, name="a2a_agent_card"),
    path(".well-known/agent-card.json", a2a_views.a2a_well_known, name="a2a_agent_card_well_known"),
    path("a2a/guide", a2a_views.connection_guide, name="a2a_connection_guide"),
    path("a2a", a2a_views.a2a_endpoint, name="a2a_endpoint"),
    path("architecture/data", views.architecture_data, name="architecture_data"),
    path("chat/sessions", views.sessions, name="sessions"),
    path("chat/sessions/create", views.session_create, name="session_create"),
    path("chat/sessions/rename", views.session_rename, name="session_rename"),
    path("chat/sessions/delete", views.session_delete, name="session_delete"),
    path("chat/history", views.history, name="history"),
    path("chat/tools", views.tools, name="tools"),
    path("chat/skills", views.skills, name="skills"),
    path("chat/skills-mode", views.skill_mode_save, name="skill_mode_save"),
    path("chat/config", views.current_config, name="current_config"),
    path("chat/config-save", views.config_save, name="config_save"),
    path("chat/stream", views.chat_stream, name="chat_stream"),
    path("chat/approve", views.approve_tool, name="approve_tool"),
    path("chat/runs/pending", views.pending_run, name="pending_run"),
    path("chat/runs/resume", views.resume_run, name="resume_run"),
    path("chat/mcp", views.mcp_list, name="mcp_list"),
    path("chat/mcp/save", views.mcp_save, name="mcp_save"),
    path("chat/mcp/delete", views.mcp_delete, name="mcp_delete"),
    path("chat/mcp/test", views.mcp_test, name="mcp_test"),
    path("chat/mcp/test-stored", views.mcp_test_stored, name="mcp_test_stored"),
    path("chat/mcp/status", views.mcp_status, name="mcp_status"),
    path("chat/mcp/toggle", views.mcp_toggle, name="mcp_toggle"),
    path("chat/mcp/confirm", views.mcp_confirm_tools, name="mcp_confirm_tools"),
    path("chat/mcp/builtin", views.mcp_builtin, name="mcp_builtin"),
]
