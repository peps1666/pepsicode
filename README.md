<div align="center">

<img src="assets/logo.svg" width="560" height="150" alt="pepsicode：荧光绿 P>_ 标识">

**PepsiCode 是本地编程代理。** 在终端、桌面客户端、支持 ACP 的 IDE（如 OpenIDEA、IntelliJ IDEA 2026.1+、Zed）或 QQ 私聊中描述任务，它可以在项目里读代码、改文件、运行检查，并根据失败输出继续修复。

[![Version](https://img.shields.io/badge/version-2.1.0-orange.svg)](docs/development/release-candidate.md)
![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Providers](https://img.shields.io/badge/providers-DeepSeek%20%C2%B7%20Kimi%20%C2%B7%20GLM%20%C2%B7%20Qwen-8b5cf6.svg)](docs/guides/configuration.md#模型配置)
[![CI](https://github.com/peps1666/pepsicode/actions/workflows/ci.yml/badge.svg)](https://github.com/peps1666/pepsicode/actions/workflows/ci.yml)

[核心亮点](#核心亮点) · [快速开始](#快速开始) · [功能速览](#功能速览) · [文档](#文档) · [权限与安全](docs/guides/permissions.md) · [开发与验证](docs/development/development.md)

</div>

<div align="center">

<table>
  <tr>
    <td align="center" valign="top">
      <a href="assets/tui.png"><img src="assets/tui.png" width="450" height="240" alt="pepsicode 终端界面"></a>
      <br>
      <sub><b>终端 TUI</b></sub>
    </td>
    <td align="center" valign="top">
      <a href="assets/desktop-client.png"><img src="assets/desktop-client.png" width="374" height="240" alt="pepsicode 桌面客户端"></a>
      <br>
      <sub><b>桌面客户端</b></sub>
    </td>
  </tr>
</table>

</div>

PepsiCode is a local coding agent for the terminal, desktop, ACP-compatible IDEs (such as OpenIDEA, IntelliJ IDEA 2026.1+, and Zed), and QQ. It can edit a project and run its checks under the permissions you select.

## 核心亮点

- **SuperAgent 异步编排与常驻服务（实验性）** — 内置「协调者 + 多 Worker」事件驱动调度：协调者异步派工并交出控制权，宿主统一管理任务修订、共享预算、独立工作区隔离（Git 仓库自动分配 worktree，非 Git 目录自动建隔离目录）、受管 Worker 子进程与「候选 → 集成 → 验收 → 交付」闭环，失败时可接续原提交有限修复；支持搭配常驻服务（`python -m pepsicode.service`）在客户端断开后按预授权策略继续推进并重连补取进度，详见[异步编排](docs/guides/features.md#异步编排)。
- **一核多端，共享内核（含 ACP IDE 接入）** — 终端全屏 TUI、Electron 桌面客户端、QQ 私聊通道，以及通过 **ACP（Agent Client Protocol）** 接入的外部 IDE 共用同一套 Python 代理内核、工具集与权限审批；运行 `pepsicode --acp` 即可接入 OpenIDEA、IntelliJ IDEA 2026.1+（AI Chat）、Zed 等支持 ACP 的编辑器，在 IDE 内直接流式对话、切换模式并完成权限确认。
- **规划 → 执行 → 验证 → 修复闭环** — 支持只读 Plan 模式先调研出方案，批准后再修改代码；改动后自动发现项目的 `tests` / `lint` / `build` 并执行检查，将失败输出回送模型继续修复，无进展达上限即停止，不把无测试或被拒绝的检查算作通过。
- **副作用前审批与可恢复边界** — 内置工具的文件写入（diff 先行、内容版本校验、原子替换）、进程执行与外部调用统一经过执行层约束；支持按会话切换审批模式与任务期授权，异常中断后保留执行日志与可核对的恢复路径，不静默重放未知副作用。
- **LSP 代码智能与可扩展生态** — 按需启动 Python / TypeScript / Go / Rust 语言服务，支持符号导航、引用查询、诊断与跨文件重命名；提供 Hooks v2（关键前置 Hook 同步确定性阻断，项目级配置按 SHA-256 指纹授权）、MCP（stdio / Streamable HTTP）、Skills、子代理与 Markdown 自定义命令。
- **长会话可控：上下文治理与对话分支** — 工具 schema 按需加载、大输出 artifact 化与自动压缩恢复，输入区常驻缓存命中率与上下文占比；支持树形对话分支（`/tree`、`/fork`、`/retry`）与运行中追加指令队列，多路线试错不丢历史。
- **主流模型开箱即用** — 内置 DeepSeek、Kimi、GLM、Qwen 等服务商向导（`/provider`），按接口或显式配置识别模型与上下文能力，支持思考档位切换与成本用量追踪。

## 快速开始

安装 **Python 3.11+** 后，获取源码并启动终端界面。

```powershell
git clone https://github.com/peps1666/pepsicode.git
cd pepsicode
python -m pip install -e .
python -m pepsicode --install   # 首次配置服务商/模型
pepsicode
```

首次启动也可以直接输入 `/provider` 选择服务商、填写 API Key 和模型；配置会写入 `~/.pepsi-code/settings.json`。

用 `pepsicode --version` 查看本地版本和提交。Windows 便携包的解压、启动与故障排查见[快速上手指南](ONBOARDING.md)，发行包和验收记录见 [GitHub Releases](https://github.com/peps1666/pepsicode/releases)。

> 新会话默认使用自动审批。项目内编辑和常规开发命令可自动执行，高风险命令仍需确认。用 `/permissions` 查看或切换模式。见[权限与安全](docs/guides/permissions.md)。

### 接入 IDE（ACP）

PepsiCode 内置 **Agent Client Protocol（ACP v1）** `stdio` 服务端，可直接接入 **OpenIDEA**、**IntelliJ IDEA 2026.1+（AI Chat，含 PyCharm / WebStorm / GoLand 等 JetBrains IDE）**、**Zed** 等支持 ACP 的编辑器，支持斜杠命令补全与执行（含 `/resume` 与项目自定义 Markdown 命令）、流式正文与思考过程、原生 Diff 卡片、Todo 实时计划面板、自动验证反馈、历史会话浏览与恢复（`session/list` + `session/load`）、模式/模型/思考强度下拉切换、IDE `mcpServers` 透传（stdio / Streamable HTTP）、图片输入、取消中断及 IDE 原生权限审批：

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

配置方式（含 OpenIDEA 自定义 Agent 与 IntelliJ IDEA `~/.jetbrains/acp.json`）及当前范围见 [IDE 接入（ACP）](docs/guides/getting-started.md#ide-接入acp)。

### 接入 QQ 私聊

QQ 通道接受指定好友的文字私聊，可处理本地项目并在聊天中请求审批。接入需要 Node.js 22+、已配置的模型和已登录的 OneBot v11 网关。配置步骤及非官方网关的账号风险见 [QQ 接入指南](integrations/qq/README.md)。

## 功能速览

| 能力 | 说明 | 详情 |
| --- | --- | --- |
| 双前端 | 终端全屏 TUI + Electron 桌面客户端，共享代理内核与权限 | [桌面客户端](docs/guides/desktop.md) |
| IDE 接入（ACP） | ACP v1 `stdio` 服务端（`pepsicode --acp`），可接入 OpenIDEA、IntelliJ IDEA 2026.1+、Zed 等 IDE，支持 `/` 命令、原生 Diff、计划面板、会话恢复、模型/思考档位切换、IDE MCP 与图片输入 | [IDE 接入（ACP）](docs/guides/getting-started.md#ide-接入acp) |
| 代码理解与修改 | LSP 导航、跨文件重命名、diff 先行的编辑工具族、搜索与文件树 | [功能与工作流](docs/guides/features.md#代码理解与修改) |
| 自动验证闭环 | 发现 tests / lint / build，失败回送模型修复，报告可追溯 | [质量闭环](docs/guides/features.md#质量闭环) |
| 权限与 Plan | 按会话选择审批模式。需要先审方案时进入 Plan，只读调查并写入计划文件 | [权限与安全](docs/guides/permissions.md) |
| 异步编排与常驻服务 | SuperAgent 协调者/Worker 异步派工、独立 worktree/进程隔离、集成交付闭环与常驻服务（实验性） | [异步编排](docs/guides/features.md#异步编排) · [任务编排](docs/architecture/task-orchestration.md) |
| 扩展与自动化 | Hooks v2、MCP、Skills、子代理、Markdown 自定义命令 | [Hooks v2](docs/guides/hooks.md) · [扩展](docs/guides/extensions.md) |
| QQ 私聊 | OneBot v11 通道，支持文字对话、任务排队、QQ 内审批及断线恢复 | [QQ 接入指南](integrations/qq/README.md) |
| 上下文与会话 | artifact、压缩、分支/恢复、持久记忆、成本与用量 | [模型、上下文与配置](docs/guides/configuration.md) |

## 文档

按用途查阅[文档导航](docs/README.md)。开发与测试从[设计与开发](docs/development/development.md)开始，执行边界与已知限制见[执行边界](docs/architecture/harness-boundaries.md)。

## License

MIT，见 [LICENSE](LICENSE)。
