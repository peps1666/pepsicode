"""Keyboard model / effort pickers. Rendering is independent of terminal IO."""

from __future__ import annotations

from dataclasses import dataclass, field

from pepsicode.llm.model_settings import model_capabilities, model_catalog, model_display_name
from pepsicode.llm.providers import PROVIDERS, provider_catalog
from pepsicode.tui.chrome import (
    ACCENT,
    BOLD,
    BORDER,
    BRAND_LIME,
    BRIGHT_RED,
    BRIGHT_WHITE,
    HIGHLIGHT_BG,
    RESET,
    SUBTLE,
    TEXT,
    TEXT_FAINT,
    YELLOW,
    frame_modal_box,
    paint_row,
    picker_window,
    render_divider,
    string_display_width,
    truncate_plain,
    wrap_text,
)

EFFORT_LABELS = {
    "default": ("默认", "由服务端决定思考方式与强度"),
    "off": ("关闭思考", "不启用额外思考"),
    "low": ("低", "速度优先，适合简单任务"),
    "medium": ("中", "兼顾响应速度与推理深度"),
    "high": ("高", "适合复杂分析与编程任务"),
    "xhigh": ("超高", "更深入地处理复杂任务"),
    "max": ("最高", "使用最高支持强度，可能增加耗时和费用"),
}
EFFORT_SHORT_LABELS = {
    "default": "默认",
    "off": "关",
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "超高",
    "max": "最高",
}
PERMISSION_OPTIONS = [
    ("ask", "每次询问", "编辑文件、执行本地命令、项目外访问和外部工具均需确认"),
    ("auto", "自动审批", "项目内编辑与常规命令自动放行；高风险命令、项目外访问和外部工具需确认"),
    ("full_access", "完全信任（高风险）", "文件、命令及外部工具均免权限确认"),
]
_TITLES = {"provider": "选择服务商", "model": "选择模型", "effort": "选择思考强度", "permissions": "选择权限模式"}


@dataclass(frozen=True)
class SettingOption:
    value: str
    label: str
    description: str
    reasoning_levels: tuple[str, ...] = ()
    default_effort: str = ""


@dataclass
class SettingsPicker:
    kind: str
    model: str
    options: list[SettingOption]
    current: str
    selected: int = 0
    persist: bool = False
    notice: str = ""
    error: str = ""
    return_input: str = ""
    provider: str | None = None
    provider_name: str = ""
    current_effort: str = "default"
    effort_by_model: dict[str, str] = field(default_factory=dict)

    def selected_option(self) -> SettingOption | None:
        return self.options[self.selected] if 0 <= self.selected < len(self.options) else None

    def selected_reasoning_levels(self) -> tuple[str, ...]:
        if self.kind == "effort":
            return tuple(o.value for o in self.options)
        if self.kind == "model" and (opt := self.selected_option()) is not None:
            return opt.reasoning_levels or ("default",)
        return ()

    def selected_effort(self) -> str:
        if self.kind == "effort":
            return opt.value if (opt := self.selected_option()) is not None else "default"
        if self.kind == "model" and (opt := self.selected_option()) is not None:
            levels = opt.reasoning_levels or ("default",)
            if (chosen := self.effort_by_model.get(opt.value)) in levels:
                return chosen
            if opt.value == self.current and self.current_effort in levels:
                return self.current_effort
            return "default" if "default" in levels else levels[0]
        return "default"

    def step_effort(self, delta: int) -> bool:
        if self.kind == "effort":
            if len(self.options) <= 1:
                return False
            nxt = max(0, min(len(self.options) - 1, self.selected + delta))
            if nxt == self.selected:
                return False
            self.selected = nxt
            return True
        if self.kind == "model" and (opt := self.selected_option()) is not None:
            levels = opt.reasoning_levels or ("default",)
            if len(levels) <= 1:
                return False
            cur = self.selected_effort()
            idx = levels.index(cur) if cur in levels else 0
            nxt = max(0, min(len(levels) - 1, idx + delta))
            if nxt == idx:
                return False
            self.effort_by_model[opt.value] = levels[nxt]
            return True
        return False


def render_effort_progress_bar(levels: tuple[str, ...], active: str, width: int, *, compact: bool = False) -> str:
    if not levels:
        return ""
    idx = levels.index(active) if active in levels else 0

    def build(labeled: bool, fill_seg: str, empty_seg: str, gap: str) -> str:
        parts: list[str] = []
        for i, lvl in enumerate(levels):
            if i > 0:
                parts.append(f"{BRAND_LIME}{fill_seg}{RESET}" if i <= idx else f"{BORDER}{empty_seg}{RESET}")
            if i == idx:
                node = f"{BRAND_LIME}{BOLD}◉{RESET}"
                lbl_color = f"{BRIGHT_WHITE}{BOLD}"
            elif i < idx:
                node = f"{BRAND_LIME}●{RESET}"
                lbl_color = TEXT
            else:
                node = f"{SUBTLE}○{RESET}"
                lbl_color = SUBTLE
            parts.append(node)
            if labeled:
                parts.append(f"{gap}{lbl_color}{EFFORT_SHORT_LABELS.get(lvl, lvl)}{RESET}")
        return "".join(parts)

    if not compact:
        for fill_seg, empty_seg, gap in ((" ━━ ", " ── ", " "), ("━━", "──", ""), ("━", "─", "")):
            bar = build(True, fill_seg, empty_seg, gap)
            if string_display_width(bar) <= width:
                return bar
    short = EFFORT_SHORT_LABELS.get(levels[idx], levels[idx])
    for fill_seg, empty_seg, suffix in (
        ("━━", "──", f" {BRIGHT_WHITE}{BOLD}{short}{RESET} {SUBTLE}({idx + 1}/{len(levels)}){RESET}"),
        ("━", "─", f" {BRIGHT_WHITE}{BOLD}{short}{RESET}"),
    ):
        bar = build(False, fill_seg, empty_seg, "") + suffix
        if string_display_width(bar) <= width:
            return bar
    return truncate_plain(build(False, "━", "─", "") + f" {BRIGHT_WHITE}{BOLD}{short}{RESET}", max(1, width))


def create_permissions_picker(current: str) -> SettingsPicker:
    options = [
        *(SettingOption(*o) for o in PERMISSION_OPTIONS),
        SettingOption("__workspace_default__", "设置工作区默认", "选择新会话默认权限，不改变当前会话"),
    ]
    return SettingsPicker(
        kind="permissions",
        model="",
        options=options,
        current=current,
        selected=next((i for i, o in enumerate(options) if o.value == current), 0),
    )


def create_settings_picker(runtime: dict, kind: str, *, notice: str = "", return_input: str = "") -> SettingsPicker:
    current = (
        runtime.get("provider", "")
        if kind == "provider"
        else runtime["model"]
        if kind == "model"
        else runtime.get("reasoningEffort", "default")
    )
    if kind == "provider":
        options = [
            *(
                SettingOption(
                    e["id"], e["name"], "独立 API Key 已配置" if e["configured"] else "未配置，选择后填写 API Key"
                )
                for e in provider_catalog(runtime)
            ),
            SettingOption("__add__", "+ 自定义厂商", "逐步配置其他 Anthropic 兼容服务商"),
        ]
    elif kind == "model":
        options = [
            SettingOption(
                it["id"],
                it["name"],
                f"上下文：{it.get('contextWindow', '未提供')}({it.get('limitSources', {}).get('contextWindow', '未知')}) · "
                f"最大输出：{it.get('maxOutputTokens', '未提供')}({it.get('limitSources', {}).get('maxOutputTokens', '未知')}) · API ID：{it['id']}",
                reasoning_levels=tuple(it.get("reasoningLevels") or ("default",)),
                default_effort=str(it.get("defaultEffort") or ""),
            )
            for it in model_catalog(runtime)
        ]
    else:
        cap = model_capabilities(runtime, runtime["model"])
        options = [
            SettingOption(
                lvl,
                EFFORT_LABELS.get(lvl, (lvl, ""))[0],
                f"接口默认强度：{cap['defaultEffort']}"
                if lvl == "default" and cap.get("defaultEffort")
                else EFFORT_LABELS.get(lvl, (lvl, "接口提供的思考强度"))[1],
            )
            for lvl in cap["reasoningLevels"]
        ]
    current_effort = runtime.get("reasoningEffort", "default")
    effort_by_model = (
        {
            o.value: (
                current_effort
                if o.value == current and current_effort in (o.reasoning_levels or ("default",))
                else "default"
            )
            for o in options
        }
        if kind == "model"
        else {}
    )
    return SettingsPicker(
        kind=kind,
        model=model_display_name(runtime),
        options=options,
        current=current,
        selected=next((i for i, o in enumerate(options) if o.value == current), 0),
        notice=notice
        or runtime.get("catalogError", "")
        or ("接口未提供思考档位元数据，保留默认设置。" if kind == "effort" and len(options) <= 1 else ""),
        return_input=return_input,
        provider=runtime.get("provider"),
        provider_name=runtime.get("providerName", ""),
        current_effort=current_effort,
        effort_by_model=effort_by_model,
    )


def render_settings_picker(picker: SettingsPicker, cols: int, rows: int) -> list[str]:
    cols, rows = max(10, cols), max(5, rows)
    box_w = min(max(8, cols - 2), 86)
    content_w = max(4, box_w - 4) if box_w >= 10 else box_w
    compact = rows < 13 or box_w < 34
    header: list[str] = []
    levels = picker.selected_reasoning_levels()
    active_effort = picker.selected_effort()
    has_adjustable_effort = len(levels) > 1
    if not compact:
        if picker.provider:
            prov = picker.provider_name or PROVIDERS.get(picker.provider, {}).get("name", picker.provider)
            header.append(f"{TEXT_FAINT}服务商{RESET}  {TEXT}{prov}{RESET}")
        if picker.kind != "permissions":
            header.append(f"{TEXT_FAINT}当前模型{RESET}  {TEXT}{picker.model}{RESET}")
        if picker.kind == "effort" and has_adjustable_effort:
            prefix = f"{TEXT_FAINT}强度进度{RESET}  "
            bar = render_effort_progress_bar(levels, active_effort, max(8, content_w - string_display_width(prefix)))
            header.append(truncate_plain(f"{prefix}{bar}", content_w))
        if msg := (picker.error or picker.notice):
            color = BRIGHT_RED if picker.error else YELLOW
            header.extend(f"{color}{ln}{RESET}" for ln in wrap_text(msg, content_w).splitlines()[:2])
        if header:
            header.append(render_divider(content_w))
    elif picker.error:
        header.append(f"{BRIGHT_RED}{truncate_plain(picker.error, content_w)}{RESET}")
    effort_rows: list[str] = []
    if picker.kind == "model" and picker.options:
        if has_adjustable_effort:
            if not compact:
                prefix, hint_tag = f"{TEXT_FAINT}思考强度{RESET}  ", f"  {SUBTLE}←/→{RESET}"
                bar_w = max(8, content_w - string_display_width(prefix) - string_display_width(hint_tag))
                bar = render_effort_progress_bar(levels, active_effort, bar_w)
                gap = max(
                    1,
                    content_w
                    - string_display_width(prefix)
                    - string_display_width(bar)
                    - string_display_width(hint_tag),
                )
                eff_label, eff_desc = EFFORT_LABELS.get(active_effort, (active_effort, "接口提供的思考强度"))
                opt = picker.selected_option()
                if active_effort == "default" and opt is not None and opt.default_effort:
                    eff_desc = f"接口默认强度：{opt.default_effort}"
                effort_rows = [
                    render_divider(content_w),
                    truncate_plain(f"{prefix}{bar}{' ' * gap}{hint_tag}", content_w),
                    truncate_plain(
                        f"          {BRIGHT_WHITE}{eff_label}{RESET}{SUBTLE}（{active_effort}）· {eff_desc}{RESET}",
                        content_w,
                    ),
                ]
            elif rows >= 9:
                prefix = f"{TEXT_FAINT}强度{RESET} "
                bar = render_effort_progress_bar(
                    levels, active_effort, max(6, content_w - string_display_width(prefix)), compact=True
                )
                effort_rows = [truncate_plain(f"{prefix}{bar}", content_w)]
        elif not compact:
            effort_rows = [
                render_divider(content_w),
                truncate_plain(
                    f"{TEXT_FAINT}思考强度{RESET}  {SUBTLE}默认（当前模型未提供可选档位）{RESET}", content_w
                ),
            ]
    persist_state = f"{BRAND_LIME}{BOLD}开{RESET}" if picker.persist else f"{SUBTLE}关{RESET}"
    if picker.kind == "permissions":
        footer_rows = (
            [render_divider(content_w), f"{SUBTLE}√ 当前模式 · 选择后随当前会话保存{RESET}"] if not compact else []
        )
        box_footer = f"{SUBTLE}↑/↓ 选择 · Enter 应用 · Esc 返回{RESET}"
    elif not compact:
        footer_rows = [
            *effort_rows,
            render_divider(content_w),
            f"{TEXT_FAINT}保存为新会话默认：{RESET}{persist_state}  {SUBTLE}[s 切换] · 从下一轮对话生效{RESET}",
        ]
        if picker.kind == "model" and has_adjustable_effort:
            box_footer = f"{SUBTLE}↑/↓ 模型 · ←/→ 思考强度 · Enter 应用 · r 刷新 · Esc 返回{RESET}"
        elif picker.kind == "effort" and has_adjustable_effort:
            box_footer = f"{SUBTLE}↑/↓ 或 ←/→ 选择 · Enter 应用 · r 刷新 · Esc 返回{RESET}"
        else:
            box_footer = f"{SUBTLE}↑/↓ 选择 · Enter 应用 · r 刷新 · Esc 返回{RESET}"
    else:
        footer_rows = [*effort_rows, f"{SUBTLE}默认:{RESET}{persist_state} {SUBTLE}[s] · Enter 应用 · Esc 返回{RESET}"]
        box_footer = (
            f"{SUBTLE}↑/↓ · ←/→ 强度 · Enter 应用{RESET}"
            if picker.kind in {"model", "effort"} and has_adjustable_effort
            else f"{SUBTLE}↑/↓ · Enter 应用 · r 刷新{RESET}"
        )
    avail = max(1, (rows - (2 if box_w >= 10 else 0) - len(header) - len(footer_rows)) // 2)
    start, end = picker_window(picker.selected, len(picker.options), avail)
    body: list[str] = []
    for idx in range(start, end):
        opt = picker.options[idx]
        is_sel, is_cur = idx == picker.selected, opt.value == picker.current
        vtag = f"（{opt.value}）" if picker.kind == "effort" else ""
        badge = f"  {BRAND_LIME}{BOLD if is_sel else ''}√ 当前{RESET}" if is_cur else ""
        if is_sel:
            txt = f"{ACCENT}{BOLD}>{RESET} {BRIGHT_WHITE}{BOLD}{opt.label}{RESET}{SUBTLE}{vtag}{RESET}{badge}"
            body.append(paint_row(truncate_plain(txt, content_w), content_w, HIGHLIGHT_BG))
        else:
            body.append(truncate_plain(f"  {TEXT}{opt.label}{RESET}{SUBTLE}{vtag}{RESET}{badge}", content_w))
        body.append(f"  {SUBTLE}{truncate_plain(opt.description, max(1, content_w - 2))}{RESET}")
    if not picker.options:
        msg = (
            "请在 settings.json 的 providers 中配置服务商。"
            if picker.kind == "provider"
            else "接口没有返回可选模型。按 r 重新读取，Esc 返回。"
        )
        body = [f"{SUBTLE}{ln}{RESET}" for ln in wrap_text(msg, content_w).splitlines()]
    counter = f"{picker.selected + 1 if picker.options else 0}/{len(picker.options)}"
    return frame_modal_box(
        header + body + footer_rows,
        box_w,
        cols,
        rows,
        title=_TITLES[picker.kind],
        right_title=counter,
        footer=box_footer,
    )
