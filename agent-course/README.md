# Agent 从入门到精通 · 交互式课程

20 课的 Agent 教程，**零依赖、单文件、可离线**。以领域知识地图为准，本仓库的项目代码只作为每课末尾的对照，不决定课程范围。

- 20 课四个篇：基础篇（Agent 是什么）→ 进阶篇（做得深）→ 攻防篇（做得稳）→ 工程篇（做得久）
- 交替式单页：每小节知识后紧跟题目，单选 / 填空 / 问答，即时判分；填空错两次直接给答案
- 每个事实都有出处：正文下方的“出处”行可展开，是官方文档或原始论文的原话，逐字核对过
- 每课末尾有“对照你的项目”：这一课在本仓库哪几处代码里有对应，项目缺了什么
- 进度存 localStorage，右上角随时清除答题记录
- 双击 `index.html` 离线可学

## 进度

- [x] 第 1～20 课全部完成（2026-12-21）：合计 194 题（单选 55 / 填空 86 / 问答 53）、184 条逐字出处

各课出处来源：ReAct（arXiv:2210.03629）、Reflexion（arXiv:2303.11366）、OpenAI function calling / structured outputs / conversation state / compaction、Claude tool use / context windows / streaming / errors / rate limits / prompt caching / 词汇表、Anthropic《Building effective agents》《Built a multi-agent research system》、MCP 规范（modelcontextprotocol.io）、A2A 协议（a2a-protocol.org）、OWASP Top 10 for LLM Apps、Simon Willison（prompt injection）、MDN（SSE）、LangGraph 文档。

## 改课程内容

课程数据在本目录 `index.html` 的 `course-data` script 块里（必须是 `const COURSE = [...]` 开头的严格 JSON）。改完必跑：

```bash
node agent-course/test-logic.mjs   # 判分逻辑
node agent-course/test-data.mjs    # 出题铁律（每题只考上方讲过的内容、填空答案逐字出现在正文、正文必须有出处或标明是整理者的话）
```

两个都通过再 push。本目录只有静态页面和两个 Node 脚本，不参与 Python 的 CI，也不被项目代码引用。
