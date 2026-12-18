"""Attach console for the resident service (M3 §19.1)."""

from __future__ import annotations

import json
import queue
import sys
import threading
from typing import Callable, TextIO

from pepsicode.logging_config import get_logger

logger = get_logger("service-console")
REQUEST_TIMEOUT, AUTH_TIMEOUT, READY_TIMEOUT = 30.0, 10.0, 10.0
_MAX_PRINT_CHARS, _HISTORY_TAIL, _REPLAY_SUMMARY_CHARS = 4000, 5, 160


class ServiceConsoleError(RuntimeError):
    """Console-level failure (connection, authentication, protocol)."""


class ConsoleClosedError(ServiceConsoleError):
    """The connection dropped (or was closed by this console)."""


class ServiceRequestError(ServiceConsoleError):
    """The service answered the request with an error frame."""


class ServiceConnection:
    def __init__(self, url: str, token: str, open_timeout: float = 5.0) -> None:
        self._lock = threading.Lock()
        self._pending: dict[int, queue.SimpleQueue] = {}
        self._closed = threading.Event()
        self._early_events: list[tuple[str, dict]] = []
        self._event_handler: Callable[[str, dict], None] | None = None
        self._frame_id = 0
        try:
            from websockets.sync.client import connect
        except ImportError as error:
            raise ServiceConsoleError("The 'websockets' package is required for the attach console") from error
        try:
            self._ws = connect(url, open_timeout=open_timeout, close_timeout=5)
        except Exception as error:  # noqa: BLE001
            raise ServiceConsoleError(f"Cannot connect to {url}: {error}") from error
        self._reader = threading.Thread(target=self._read_loop, name="service-console-reader")
        self._reader.start()

    @property
    def event_handler(self) -> Callable[[str, dict], None] | None:
        return self._event_handler

    @event_handler.setter
    def event_handler(self, handler: Callable[[str, dict], None] | None) -> None:
        with self._lock:
            self._event_handler = handler
            buffered, self._early_events = self._early_events, []
        if handler is not None:
            for name, data in buffered:
                handler(name, data)

    def authenticate(self, token: str) -> None:
        if not self.request("connection/auth", {"token": token, "orchestration": 1}, timeout=AUTH_TIMEOUT).get(
            "authenticated"
        ):
            raise ServiceConsoleError("Authentication failed")

    def request(self, method: str, params: dict | None = None, timeout: float | None = REQUEST_TIMEOUT) -> dict:
        with self._lock:
            if self._closed.is_set():
                raise ConsoleClosedError("connection closed")
            self._frame_id += 1
            frame_id = self._frame_id
            waiter: queue.SimpleQueue = queue.SimpleQueue()
            self._pending[frame_id] = waiter
        try:
            self._ws.send(json.dumps({"kind": "request", "id": frame_id, "method": method, "params": params or {}}))
        except Exception as error:  # noqa: BLE001
            with self._lock:
                self._pending.pop(frame_id, None)
            raise ConsoleClosedError(f"send failed: {error}") from error
        try:
            response = waiter.get(timeout=timeout) if timeout is not None else waiter.get()
        except queue.Empty as error:
            with self._lock:
                self._pending.pop(frame_id, None)
            raise ServiceConsoleError(f"{method} timed out") from error
        if isinstance(response, Exception):
            raise response
        if "error" in response:
            err = response.get("error")
            raise ServiceRequestError((err.get("message") if isinstance(err, dict) else str(err)) or f"{method} failed")
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            self._ws.close()
        except Exception as error:
            logger.debug("Service WebSocket cleanup failed (%s)", type(error).__name__)
        self._reader.join(timeout=5)

    def _read_loop(self) -> None:
        try:
            while not self._closed.is_set():
                try:
                    raw = self._ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                if raw is not None:
                    self._dispatch_frame(json.loads(raw))
        except Exception as error:  # noqa: BLE001
            logger.debug("Service console reader exited: %s", error)
        finally:
            with self._lock:
                self._closed.set()
                waiters = list(self._pending.values())
                self._pending.clear()
            for waiter in waiters:
                waiter.put(ConsoleClosedError("connection closed"))

    def _dispatch_frame(self, frame: dict) -> None:
        kind = frame.get("kind")
        if kind == "response":
            with self._lock:
                rid = frame.get("id")
                waiter = self._pending.pop(rid, None) if isinstance(rid, int) else None
            if waiter is not None:
                waiter.put(frame)
        elif kind == "event":
            name = str(frame.get("event", ""))
            payload = frame.get("data") if isinstance(frame.get("data"), dict) else {}
            with self._lock:
                handler = self._event_handler
                if handler is None:
                    self._early_events.append((name, payload))
                    return
            try:
                handler(name, payload)
            except Exception:  # noqa: BLE001
                logger.exception("Service console event handler failed for %s", name)


def _clip(text: str, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else f"{text[:limit]}…（截断，共 {len(text)} 字符）"


class ServiceConsole:
    def __init__(
        self,
        connection: ServiceConnection,
        *,
        session_id: str | None = None,
        input_stream: TextIO | None = None,
        output: TextIO | None = None,
    ) -> None:
        self.connection = connection
        self.connection.event_handler = self.handle_event
        self.input_stream, self.output, self.session_id = input_stream, output, session_id
        self.turn_running = False
        self.pending_prompt: dict | None = None
        self.banner: dict = {}
        self._ready = threading.Event()
        self._output_lock = threading.Lock()
        self._turn_threads: list[threading.Thread] = []

    def _print(self, text: str = "") -> None:
        with self._output_lock:
            print(text, file=self.output if self.output is not None else sys.stdout, flush=True)

    def _request(self, method: str, params: dict, fail_prefix: str) -> dict | None:
        try:
            return self.connection.request(method, params)
        except ServiceConsoleError as error:
            self._print(f"{fail_prefix}：{error}")
            return None

    def handle_event(self, name: str, data: dict) -> None:
        if name == "connection/ready":
            self.banner = data
            self._ready.set()
        elif name == "message/end":
            content = _clip(str(data.get("content", "")), _MAX_PRINT_CHARS)
            tag = "[错误回复]" if data.get("is_error") else "[进度]" if data.get("role") == "progress" else "[助手]"
            self._print(f"{tag} {content}")
        elif name == "turn/end":
            self.turn_running = False
            status = data.get("status", "ok")
            suffix = f": {data.get('error', '')}" if status == "error" else ""
            self._print(f"[轮次结束] status={status}{suffix}")
        elif name == "service/notice":
            self._print(f"[服务] {data.get('kind', '')} {data.get('session_id', '')}".rstrip())
        elif name == "notification":
            self._print(f"[通知] {data.get('title', '')} — {data.get('body', '')}")
        elif name == "permission/request":
            self.pending_prompt = data
            self._print(f"[待审批] ({data.get('kind', 'unknown')}) {_clip(str(data.get('summary', '')), 200)}")
            self._print("[待审批] 输入 y 允许一次 / n 拒绝")
        elif name == "permission/withdrawn":
            if self.pending_prompt is not None and self.pending_prompt.get("prompt_id") == data.get("prompt_id"):
                self.pending_prompt = None
                self._print("[审批已撤回]")
        elif name == "error":
            self._print(f"[服务错误] {data.get('message', data)}")

    def run(self) -> int:
        if not self._ready.wait(READY_TIMEOUT):
            self._print("[错误] 服务未在时限内报告就绪（connection/ready 超时）")
            return 1
        if not self.banner.get("service"):
            self._print("目标服务不是常驻服务（interactive 模式断开会取消任务）；attach 控制台仅用于 service 模式。")
            self.connection.close()
            return 1
        self._print_banner()
        if self.session_id and not self._attach(self.session_id):
            self.connection.close()
            return 1
        while True:
            try:
                out = self.output if self.output is not None else sys.stdout
                with self._output_lock:
                    out.write(f"{self.session_id or 'no-session'}> ")
                    out.flush()
                raw_line = (self.input_stream if self.input_stream is not None else sys.stdin).readline()
                if raw_line == "":
                    raise EOFError
                line = raw_line.rstrip("\r\n").strip()
            except EOFError:
                break
            except KeyboardInterrupt:
                if self.pending_prompt is not None:
                    self._handle_prompt_answer("n")
                elif self.turn_running:
                    self._cancel_turn()
                else:
                    break
                continue
            if not line:
                continue
            if self.pending_prompt is not None:
                self._handle_prompt_answer(line)
            elif line.startswith("/"):
                if not self._dispatch_command(line):
                    break
            else:
                self._submit_text(line)
        self._shutdown()
        return 0

    def _shutdown(self) -> None:
        if self.session_id is not None:
            try:
                self.connection.request("session/detach", {}, timeout=5.0)
                self._print("已 detach；会话与服务继续运行")
            except ServiceConsoleError:
                logger.debug("Detach request failed during shutdown", exc_info=True)
        self.connection.close()
        for thread in list(self._turn_threads):
            thread.join(timeout=2.0)

    def _dispatch_command(self, line: str) -> bool:
        parts = line.split(maxsplit=1)
        cmd, arg = parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")
        if cmd in ("/detach", "/quit", "/exit"):
            return False
        handlers: dict[str, Callable[[], object]] = {
            "/help": lambda: self._print(
                "命令：/sessions 列出会话 · /attach <id|latest> 接管会话 · /status 服务状态 · "
                "/notifications 待处理通知 · /cancel 取消当前轮次 · /detach 断开（不停止任务） · /help"
            ),
            "/sessions": self._list_sessions,
            "/attach": lambda: self._attach(arg or "latest"),
            "/status": self._print_status,
            "/notifications": self._print_notifications,
            "/cancel": self._cancel_turn,
        }
        if fn := handlers.get(cmd):
            fn()
        else:
            self._print(f"未知命令 {cmd}；/help 查看可用命令")
        return True

    def _fetch_sessions(self) -> list[dict] | None:
        res = self._request("session/list", {}, "会话列表获取失败")
        if res is None:
            return None
        sessions = res.get("sessions", [])
        if not sessions:
            self._print("服务没有已保存的会话")
            return None
        return sessions

    def _list_sessions(self) -> None:
        for item in self._fetch_sessions() or ():
            marker = "*" if item.get("session_id") == self.session_id else " "
            self._print(
                f"{marker} {item.get('session_id')} · 更新 {item.get('updated_at', '')} · "
                f"消息 {item.get('message_count', 0)} · {item.get('first_message', '')[:60]}"
            )

    def _attach(self, target: str) -> bool:
        session_id = target
        if target in ("", "latest"):
            sessions = self._fetch_sessions()
            if not sessions:
                return False
            session_id = max(sessions, key=lambda it: str(it.get("updated_at", "")))["session_id"]
        view = self._request("session/resume", {"session_id": session_id}, "attach 失败")
        if view is None:
            return False
        self.session_id = str(view.get("session_id", session_id))
        history, cursor = view.get("history", []), view.get("event_cursor", 0)
        self._print(f"已 attach 会话 {self.session_id}（消息 {len(history)} 条，事件游标 {cursor}）")
        for item in history[-_HISTORY_TAIL:]:
            self._print(f"[历史·{item.get('role', '')}] {_clip(str(item.get('content', '')), 200)}")
        self._replay_events(int(cursor) if isinstance(cursor, (int, float)) else 0)
        return True

    def _replay_events(self, cursor: int) -> None:
        page = self._request("session/events", {"cursor": cursor, "limit": 200}, "离线事件补放失败")
        if page is None:
            return
        counts: dict[str, int] = {}
        for item in page.get("events", []):
            name = str(item.get("event", ""))
            counts[name] = counts.get(name, 0) + 1
            if name in ("service/notice", "notification", "error"):
                self._print(
                    f"[补放·{name}] {_clip(json.dumps(item.get('data') or {}, ensure_ascii=False), _REPLAY_SUMMARY_CHARS)}"
                )
        if counts:
            self._print("离线期间事件：" + ", ".join(f"{n}×{c}" for n, c in sorted(counts.items())))

    def _print_status(self) -> None:
        for method in ("service/status", "service/health"):
            if (payload := self._request(method, {}, f"{method} 失败")) is not None:
                self._print(json.dumps(payload, ensure_ascii=False, indent=2))

    def _print_notifications(self) -> None:
        if (page := self._request("notifications/fetch", {"cursor": 0}, "通知获取失败")) is None:
            return
        items = page.get("notifications", [])
        self._print(f"待处理通知 {len(items)} 条")
        for it in items:
            self._print(f"  [{it.get('status', '')}] {it.get('title', '')} — {it.get('body', '')}")

    def _cancel_turn(self) -> None:
        if self.session_id is None:
            self._print("尚未 attach 会话")
        elif self._request("turn/cancel", {}, "取消失败") is not None:
            self._print("已请求取消当前轮次")

    def _submit_text(self, text: str) -> None:
        if self.session_id is None:
            self._print("尚未 attach 会话：先使用 /attach <session_id|latest>")
        elif self.turn_running:
            self._enqueue(text)
        else:
            self.turn_running = True
            t = threading.Thread(target=self._run_turn_request, args=(text,), name="service-console-turn")
            self._turn_threads.append(t)
            t.start()

    def _run_turn_request(self, text: str) -> None:
        try:
            self.connection.request("turn/run", {"input": text}, timeout=None)
        except ServiceRequestError as error:
            self.turn_running = False
            msg = str(error)
            if "previous turn is still finishing" in msg:
                self._print("服务端报告上一轮次仍在收尾；已转为排队输入。")
                self._enqueue(text)
            elif "policy" in msg.lower():
                self._print(f"无法开始新轮次：{msg}")
                self._print("service 模式下 turn/run 需要有效的预授权策略；排队输入与取消不受影响。")
            else:
                self._print(f"轮次失败：{msg}")
        except ServiceConsoleError:
            self.turn_running = False

    def _enqueue(self, text: str) -> None:
        if (item := self._request("turn/enqueue", {"input": text, "mode": "steer"}, "排队失败")) is not None:
            self._print(f"已排队输入（id={item.get('id', '')}，mode={item.get('mode', '')}）")

    def _handle_prompt_answer(self, line: str) -> None:
        if (prompt := self.pending_prompt) is None:
            return
        ans = line.strip().lower()
        decision = "allow_once" if ans in ("y", "yes") else "deny_once" if ans in ("n", "no") else None
        if decision is None:
            self._print("请输入 y（允许一次）或 n（拒绝）")
            return
        if (
            res := self._request(
                "tool/approve", {"prompt_id": prompt.get("prompt_id", ""), "decision": decision}, "审批提交失败"
            )
        ) is not None:
            self._print(f"已提交审批（{decision}，resolved={res.get('resolved')}）")
        self.pending_prompt = None

    def _print_banner(self) -> None:
        self._print(
            f"常驻服务已连接 · 代次 {self.banner.get('generation', '')} · 执行模式 {self.banner.get('execution_mode', 'service')}"
        )
        try:
            page = self.connection.request("notifications/fetch", {"cursor": 0})
        except ServiceConsoleError:
            page = {}
        self._print(f"待处理通知 {len(page.get('notifications', []))} 条（/notifications 查看）")
        self._print("提示：退出控制台不会停止任务；停止服务请使用 python -m pepsicode.service stop")


def run_service_console(
    *,
    url: str,
    token: str,
    session_id: str | None = None,
    list_only: bool = False,
    input_stream: TextIO | None = None,
    output: TextIO | None = None,
) -> int:
    try:
        connection = ServiceConnection(url, token)
    except ServiceConsoleError as error:
        print(f"无法连接常驻服务：{error}")
        return 1
    try:
        connection.authenticate(token)
    except ServiceConsoleError as error:
        print(f"鉴权失败：{error}")
        connection.close()
        return 1
    console = ServiceConsole(connection, session_id=session_id, input_stream=input_stream, output=output)
    if list_only:
        console._list_sessions()
        connection.close()
        return 0
    try:
        return console.run()
    except KeyboardInterrupt:
        console._shutdown()
        return 130
