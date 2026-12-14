# 安装与启动

> 从源码安装、配置并启动 pepsicode。

[← 返回 README](../../README.md)

## 快速开始

### 环境要求

- Python 3.11+
- Windows、macOS 或 Linux
- 一个 Anthropic 兼容接口；也可以使用内置 mock 模型进行本地验证

### 安装与启动

```bash
git clone https://github.com/peps1666/pepsicode.git
cd pepsicode
python -m pip install -e ".[dev]"
python -m pepsicode.main --install
```

安装后可以直接运行：

```bash
pepsicode
```

也可以不安装命令入口：

```bash
python -m pepsicode.main
```

使用 mock 模型启动：

```powershell
$env:PEPSI_CODE_MODEL_MODE = "mock"
python -m pepsicode.main
```

```bash
PEPSI_CODE_MODEL_MODE=mock python -m pepsicode.main
```

检查配置是否正确：

```bash
python -m pepsicode.main --validate-config
```

## IDE 接入（ACP）

PepsiCode 提供 Agent Client Protocol（ACP v1）`stdio` 服务端，支持接入 OpenIDEA、IntelliJ IDEA 2026.1+（AI Chat）等支持 ACP 的 IDE：

```bash
pepsicode --acp
# 或
pepsicode acp
# 或不依赖 PATH 入口
python -m pepsicode.acp
```

在 IntelliJ IDEA 2026.1+ 中，可在 `~/.jetbrains/acp.json`（Windows 为 `%USERPROFILE%\.jetbrains\acp.json`）添加自定义 Agent；在 OpenIDEA 的「设置 → 智能体 → 编程智能体 → 添加自定义 Agent」中填写相同命令与 `--acp` 参数：

```json
{
  "agent_servers": {
    "PepsiCode": {
      "command": "/absolute/path/to/pepsicode",
      "args": ["--acp"],
      "env": {}
    }
  }
}
```

当前 ACP 入口支持：
- **会话与恢复**：`initialize`、`session/new`、`session/list`（按工作区列出历史会话）、`session/load`（恢复历史消息树、权限/Plan/验证与模型状态并按 ACP 规范回放记录）、`session/prompt`、`session/cancel`，以及聊天内 `/resume [latest | <session-id>]` 手动恢复。
- **模式与配置切换**：`session/set_mode`（`ask` / `auto` / `plan` / `full_access`）、`session/set_config_option`（`mode` / `model` / `thought_level`）及兼容的 `session/set_model`。
- **斜杠命令与自定义命令**：广播 `available_commands_update` 并拦截执行内置 `/help`、`/plan`、`/resume`、`/permissions`、`/model`、`/effort`、`/tools`、`/skills`、`/hooks`、`/agents`、`/answer` 等命令及工作区自定义 Markdown 命令。
- **富展示与多模态**：流式消息与思考块、文件编辑原生 Diff 卡片（审批弹窗与工具结果均支持 `type: "diff"`）、Todo 实时计划进度（`plan`）、自动验证闭环反馈、`ask_user` 澄清提示以及图片输入块（`image/png`、`image/jpeg`、`image/gif`、`image/webp`）。
- **IDE MCP 联动与安全边界**：支持接入 IDE 传入的 stdio 与 Streamable HTTP `mcpServers`（经 `pepsicode/mcp/security.py` 校验且不跳过 `PermissionManager` 审批，用户本地配置优先于同名客户端项）；所有文件/进程/外部副作用与 `session/request_permission` 保持内核执行边界及 fail-closed 语义。暂不支持旧版 `sse` MCP 传输与 `audio` 输入块。
