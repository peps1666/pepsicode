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

当前 ACP 入口支持 `initialize`、`session/new`、`session/set_mode`（`ask` / `auto` / `plan` / `full_access`）、`session/prompt`、`session/cancel`，以及流式消息/思考块、工具状态通知与权限审批（`session/request_permission`，复用内核 `execution/` 与权限边界，断连或超时按 fail-closed 拒绝）。暂不支持历史会话加载（`session/load`）、图片/音频输入块及客户端传入的 `mcpServers` 透传。
