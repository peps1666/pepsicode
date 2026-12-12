# 设计与开发

> 设计取舍、测试、构建与真实任务评测。

[← 返回 README](../../README.md)

## 设计取舍

跨项目的 Agent 工作规范由 `pepsicode/prompts/AGENTS.md` 随应用打包加载；仓库根目录的 `AGENTS.md` 仅约束在 PepsiCode 仓库中开发时的工作，不会作为其他项目的通用目录说明。

几条贯穿全项目的取舍，读代码或写扩展时可以拿它当判断依据：

- **确定性优先。** 关键的前置 Hook 同步执行，能在权限检查前确定性阻断；只有非前置的后台动作交给受管线程池，并在进程退出时收敛。
- **上下文是稀缺资源。** 工具 schema 按需加载，大输出转 artifact，只把有界预览交给模型；压缩不删除已归档的原始消息。
- **权限不能外借。** Hook 配置不能声明免审批，`deny` 在完全访问下依然生效，Plan 模式无条件禁用命令 Hook。
- **失败要可见。** 无测试、被拒绝、未执行的检查都不会被算作通过；验证无进展、压缩无进展都会显式停止而不是静默重试。
- **没有魔法数字。** 模型、思考档位、缓存能力和上下文容量都以接口或显式配置为准，不按名称前缀猜测。

## 开发与验证

Plan 与 Build 共用基础指令，并在每次模型请求前按当前模式刷新专属指令。Plan 用于调查和制定方案；内置工具的执行边界拒绝普通文件修改及进程执行，仅允许写入当前计划文件。面对复杂任务时，Plan 在计划文件中编写 `## TDD 测试方案`（测试用例、预期失败点与验证命令），用户不满意可在 Plan 内反复反馈修改，批准后再切换 Build 按“先测试（红灯）后实现（绿灯）”执行；Build 模式面对复杂任务同样优先编写测试再实现。Build 仍受当前访问权限与审批约束。具体边界和限制见 [Harness 执行边界](../architecture/harness-boundaries.md)。

TUI 右侧边栏可用 `Ctrl+B` 或 `/panel [on|off|auto]` 开关。`auto` 模式会在有 Todo 或子 Agent 轨迹时自动展示状态。点击侧栏卡片或对话中的子 Agent 调用行，可以在右侧查看实时活动、Token、任务目标和最近工具调用。侧栏内可滚动详情，窄终端通过输入区上方的紧凑条查看状态。

桌面端在对话工具条目和「执行轨迹」中提供「侧边查看」，也可以从会话标题栏打开子 Agent 列表。右侧「子 Agent」页按等待确认、运行、异常与完成分组，打开单个执行时再读取完整详情。派发、重试和直接调用共用内核追踪投影，支持从详情定位发起步骤。点击详情栏右上角的「×」可收起侧边栏。

```bash
python -m ruff check pepsicode tests
python -m pytest -q
```

日常开发可以运行 `python -m pytest -m "not slow" -q`，跳过标记为 `slow` 的重型集成测试。默认 pytest 命令和 CI 仍运行全量测试。

行为评测与离线冒烟：

```bash
python -m pepsicode.evals --list
python -m pepsicode.evals --mode smoke
# 使用已配置模型执行真实任务（会产生模型调用费用）
python -m pepsicode.evals --mode real --runs 3
```

首批覆盖分页 bug、跨文件功能、两次压缩后继续工作和跨进程恢复，独立验收并输出成功率、耗时、token、费用估算与失败原因。Smoke 使用脚本代理，不计为模型效果。配置、统计边界和报告格式见[真实任务评测](task-evaluations.md)。

用户任务另有独立的状态、修订号与验收证据：实现类任务需要具体验收条件，运行中的需求变更会使旧证据失效；输入队列、Todo 和澄清问题随会话保存。处理流程及限制见[任务生命周期与验收](../architecture/task-orchestration.md)。

Hooks v2 专项测试：

```bash
python -m pytest -q tests/regression/test_hooks_v2.py
```

CI 在 Ubuntu 与 Windows 上跑 Python 3.11 / 3.12 矩阵，包含 ruff 检查、格式检查与全量测试。贡献说明见 [docs/development/CONTRIBUTING.md](CONTRIBUTING.md)。

主要目录：

```text
pepsicode/
  main.py                CLI 入口
  config.py              配置加载
  tooling.py             工具协议与注册表
  permissions.py         权限与 Plan 模式边界
  core/                  代理引擎：agent_loop（主循环）、session、task_control、任务编排
  llm/                   模型层：anthropic_adapter、mock_model、重试与成本统计
  context/               上下文层：压缩恢复、记忆系统、系统提示词、skills
  intelligence/          语言服务接入与代码智能
  cli/                   命令层：斜杠命令、管理 CLI、安装器
  server/                WebSocket 服务端（python -m pepsicode.server）与协议定义
  service/               M3 常驻服务：宿主、策略、事件日志、通知发件箱、连接器与 CLI
  hooks/                 Hooks v2 模型、加载、信任、引擎与运行时接线
  tools/                 内置工具
  agents/                子代理定义与追踪
  approval/              审批后端
  sandbox/               命令沙箱分类
  worktree/              Git worktree 会话管理
  tui/                   终端界面（app.py 为全屏 TUI 主程序）
pepsicode-client/        Electron 桌面客户端
  electron/              主进程（main.ts）与预加载（preload.ts）
  src/                   React 前端源码
    conversation/        聊天界面组件
    sidebar/             会话列表与项目选择
    stores/              Zustand 状态管理（session / connection）
    theme/               白色主题设计令牌
docs/                    guides / architecture / development
tests/                   按模块分组的 Python 测试
benchmarks/              性能基准脚本与结果
```

## TUI 首页动画

TUI 新对话首页使用整个终端视口作为低亮度鲨鱼动画背景，按 10 FPS 刷新。标题、Logo 和提示文字覆盖背景，输入区及状态栏整行保持不透明；发送首次问题或恢复已有对话后停止显示与刷新。动画复用现有输入循环，不创建线程或外部进程；选择文字时冻结，打开菜单或弹窗时暂停。过小的窗口或超过 120,000 个字符格的视口不播放；正常尺寸不裁成固定的下方区域。设置 `PEPSI_CODE_SHARKS=0` 可关闭。

`pepsicode/tui/idle_sharks.py` 按 ascii-sharks `src/renderer.ts` 的 classic 轮廓、鱼鳍、脊线、眼睛与鳃裂比例，每个动画帧在字符格上重新栅格化一条顶视鲨鱼。位置、朝向、身体弯曲和摆尾都是时间的连续函数，没有预烘焙的帧图集，因此不会帧跳变，窗口尺寸变化时也不会拉伸变形。半块字符（`▀`）提供两倍垂直采样，抵消终端字符格 1:2 的压扁；巡游路线是一圈缓慢漂移的椭圆，直道滑行、两端转弯，尾部随路径摆动。MIT 许可见 `pepsicode/tui/assets/sharks-LICENSE.txt`。运行时不需要 Node 或 Canvas，终端不支持颜色时自动退化为无色块字符。

## 品牌标识

PepsiCode 使用用户提供的荧光绿 `P>_` 品牌标识，原稿保存在 `assets/brand-reference.png`。`pepsicode/branding.py` 保存共同的配色与像素轮廓：TUI 首页在 `PEPSI CODE` 左侧使用与字标等高的 7 列 × 3 行荧光绿半块字符 `P>_` 标识（禁用颜色时自动退化为无色半块字符）；白色客户端、窗口和 Windows 应用图标统一使用原稿 `02 DESKTOP` 中的深底圆角荧光绿 `P>_` 图标。GitHub README 使用纯白底色的 `P>_` + `pepsicode` 标识，GIF 动图保留光标闪烁与提示符微动，并为减少动态效果的偏好提供静态 PNG；SVG 版本也支持 `prefers-reduced-motion`。

安装 Pillow 后，在仓库根目录运行 `python scripts/generate_app_icon.py`，统一生成 `assets/logo.{svg,png,gif}`、`pepsicode-client/public/app-icon.{svg,png}`、`pepsicode-client/public/brand-mark.svg` 和 `pepsicode-client/assets/app-icon.ico`。字标优先提取 `assets/brand-reference.png` 中的原稿字形，缺失时退化为系统粗体无衬线字体。生成结果随源码提交，正常运行与打包不需要 Pillow。
