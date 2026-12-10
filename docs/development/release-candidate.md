# 2.1.0 发布候选

本候选汇总自 `v2.0.7` 以来的终端界面、桌面客户端和编排更新。发行状态与安装包见 [GitHub Releases](https://github.com/peps1666/pepsicode/releases)，变更与安装步骤见 [v2.1.0 发布说明](../releases/v2.1.0.md)。

Python 包、运行时常量、桌面 package/lockfile 均使用 `2.1.0`。`python scripts/check_project.py --tag v2.1.0` 校验标签、版本字段、README 徽章和入口本地链接。二进制验收见下方清单。

`python -m pepsicode --version` 显示渠道、提交和 dirty 标记。桌面模型设置中的“关于 Pepsicode”以及启动日志显示本机构建身份。无法验证源码身份的安装包显示 `unknown`。

`scripts/build_desktop_backend.py` 写入 `build/build-info.json`，包含完整 Git SHA、dirty、构建时间、Python/平台及渠道，分别嵌入冻结后端并随桌面资源打包。版本不匹配会拒绝加载。冻结后端 `--self-test` 与服务端 ready 事件也返回该身份。

## 交付前仍须执行

- [ ] 选择正式发布候选提交，确认工作区干净，记录完整提交及版本。
- [ ] 在该提交执行 Python/客户端 CI 与离线 smoke，归档运行链接。
- [ ] 在 Windows x64 构建候选 ZIP，记录 SHA-256、CRC 和完整构建清单。
- [ ] 完整解压到中文和空格路径，在 PATH 不含 Python/Node 时验证消息往返与退出清理。纯净虚拟机验证单列。
- [ ] 复核入门文档和能力边界，确认成品与候选清单对应。代码变化后重新构建成品。
- [ ] 经确认推送 `v2.1.0` 后，核对发布流水线通过、Release 说明与两个下载附件可用。

[Windows Release 工作流](../../.github/workflows/release.yml) 在推送版本标签时构建对应提交，检查干净的 `tagged` 构建身份，运行冻结后端和桌面生命周期 smoke，通过后上传 ZIP 和校验文件并发布。也可手动选择已有标签，并保留草稿。只需要打包与 smoke 时，可运行 [Windows ZIP 工作流](../../.github/workflows/windows-zip.yml)。以上复选框以正式候选提交的验收记录为准。
