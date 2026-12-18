from __future__ import annotations

import json
import math
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import suppress
from pathlib import Path
from typing import Any

from pepsicode.cancellation import TurnCancelledError
from pepsicode.execution import process as process_service
from pepsicode.subprocess_utils import hide_window_kwargs

LANGUAGES = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescriptreact",
    ".js": "javascript",
    ".jsx": "javascriptreact",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
}
DEFAULT_SERVERS: dict[str, list[tuple[str, list[str]]]] = {
    "python": [("basedpyright-langserver", ["--stdio"]), ("pyright-langserver", ["--stdio"]), ("pylsp", [])],
    "typescript": [("typescript-language-server", ["--stdio"])],
    "go": [("gopls", [])],
    "rust": [("rust-analyzer", [])],
}
_ACTION_METHODS = {
    "symbols": "documentSymbol",
    "definition": "definition",
    "references": "references",
    "rename": "rename",
}


def language_for(path: Path) -> str:
    return LANGUAGES.get(path.suffix.lower(), "")


def document_key(uri: str) -> str:
    return uri.lower() if os.name == "nt" else uri


def document_lines(text: str) -> list[str]:
    parts = re.split(r"(\r\n|\r|\n)", text)
    return [parts[i] + (parts[i + 1] if i + 1 < len(parts) else "") for i in range(0, len(parts), 2)]


def position(text: str, line: int, column: int) -> dict:
    lines = document_lines(text)
    if not 1 <= line <= len(lines) or not 1 <= column <= len(lines[line - 1].rstrip("\r\n")) + 1:
        raise ValueError("line or column is outside the document")
    return {"line": line - 1, "character": len(lines[line - 1][: column - 1].encode("utf-16-le")) // 2}


def offset(text: str, location: dict) -> int:
    lines = document_lines(text)
    line, character = location.get("line"), location.get("character")
    if isinstance(line, bool) or not isinstance(line, int) or not 0 <= line < len(lines):
        raise ValueError("Invalid edit line")
    if isinstance(character, bool) or not isinstance(character, int) or character < 0:
        raise ValueError("Invalid edit character")
    units, body = 0, lines[line].rstrip("\r\n")
    prefix = sum(map(len, lines[:line]))
    for idx, ch in enumerate(body):
        if units == character:
            return prefix + idx
        units += len(ch.encode("utf-16-le")) // 2
    if units != character:
        raise ValueError("Edit splits a UTF-16 character or exceeds the line")
    return prefix + len(body)


class LspUnavailableError(RuntimeError):
    pass


class LspClient:
    def __init__(
        self,
        root: Path,
        command: list[str],
        context,
        settings: dict | None = None,
        timeout: float | None = None,
        environment: dict[str, str] | None = None,
        initialization_options=None,
        language_resolver=None,
    ) -> None:
        self.root = root
        executable = shutil.which(command[0]) or command[0]
        initialize_timeout = (75 if Path(executable).stem.casefold() == "pylsp" else 20) if timeout is None else timeout
        timeout = 15 if timeout is None else timeout
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("Language server timeout must be a positive finite number")
        if settings is not None and not isinstance(settings, dict):
            raise ValueError("Language server settings must be an object")
        self.timeout, self.settings, self.language_for = (
            float(timeout),
            settings or {},
            language_resolver or language_for,
        )
        self.capabilities: dict = {}
        self._lock, self._document_lock, self._write_lock = threading.RLock(), threading.Lock(), threading.Lock()
        self._pending: dict[int, Future] = {}
        self._next_id, self._closed = 0, False
        self._documents: dict[str, tuple[str, int]] = {}
        self.diagnostics: dict[str, tuple[int | None, list]] = {}
        self._diagnostics_changed = threading.Condition()
        argv = [executable, *command[1:]]
        if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
            argv = ["cmd", "/d", "/s", "/c", subprocess.list2cmdline(argv)]
        self.process = process_service.Popen(
            argv,
            persistent=True,
            cwd=root,
            env={**os.environ, **environment} if environment else None,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            **hide_window_kwargs({"start_new_session": True} if os.name != "nt" else {}),
        )
        self._job = getattr(self.process, "_pepsi_job", None)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        try:
            result = self.request(
                "initialize",
                {
                    "processId": os.getpid(),
                    "rootUri": root.as_uri(),
                    "workspaceFolders": [{"uri": root.as_uri(), "name": root.name}],
                    "initializationOptions": initialization_options,
                    "capabilities": {
                        "general": {"positionEncodings": ["utf-16"]},
                        "workspace": {"configuration": True, "workspaceEdit": {"documentChanges": True}},
                        "textDocument": {"publishDiagnostics": {"versionSupport": True}, "diagnostic": {}},
                    },
                },
                context.cancellation_event,
                timeout=initialize_timeout,
            )
            if not isinstance(result, dict) or not isinstance(result.get("capabilities"), dict):
                raise LspUnavailableError("Language server returned an invalid initialize response")
            self.capabilities = result["capabilities"]
            if self.capabilities.get("positionEncoding", "utf-16") != "utf-16":
                raise LspUnavailableError("Language server did not negotiate UTF-16 positions")
            self.notify("initialized", {})
            self.notify("workspace/didChangeConfiguration", {"settings": self.settings})
        except BaseException:
            self.close()
            raise

    def _send(self, message: dict) -> None:
        payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
        with self._write_lock:
            self.process.stdin.write(f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
            self.process.stdin.flush()

    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _handle_server_request(self, method: str, message: dict) -> None:
        msg_id = message["id"]
        if method == "workspace/configuration":
            values = []
            for item in message.get("params", {}).get("items", []):
                value: Any = self.settings
                for part in item.get("section", "").split("."):
                    value = value.get(part, {}) if isinstance(value, dict) else {}
                values.append(value)
            self._send({"jsonrpc": "2.0", "id": msg_id, "result": values})
        elif method == "workspace/applyEdit":
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {"applied": False, "failureReason": "Edits require an explicit rename_symbol tool call"},
                }
            )
        elif method in {"client/registerCapability", "window/workDoneProgress/create"}:
            self._send({"jsonrpc": "2.0", "id": msg_id, "result": None})
        else:
            self._send(
                {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": "Unsupported client request"}}
            )

    def _read(self) -> None:
        stdout = self.process.stdout
        try:
            while not self._closed:
                headers = {}
                while True:
                    line = stdout.readline(8192)
                    if not line:
                        raise EOFError("Language server exited")
                    if line in {b"\r\n", b"\n"}:
                        break
                    key, sep, value = line.decode("ascii").partition(":")
                    if not sep:
                        raise ValueError("Invalid LSP header")
                    headers[key.lower()] = value.strip()
                length = int(headers.get("content-length", 0))
                if not 0 < length <= 8 * 1024 * 1024:
                    raise ValueError("Invalid LSP response size")
                payload = stdout.read(length)
                if len(payload) != length:
                    raise EOFError("Incomplete LSP response")
                message = json.loads(payload)
                method = message.get("method")
                if method == "textDocument/publishDiagnostics":
                    params = message.get("params", {})
                    with self._diagnostics_changed:
                        self.diagnostics[document_key(params["uri"])] = (
                            params.get("version"),
                            params.get("diagnostics", []),
                        )
                        self._diagnostics_changed.notify_all()
                elif method and "id" in message:
                    self._handle_server_request(method, message)
                elif "id" in message:
                    with self._lock:
                        future = self._pending.pop(message["id"], None)
                    if future is not None and not future.done():
                        if message.get("error"):
                            future.set_exception(
                                LspUnavailableError(str(message["error"].get("message", "LSP request failed")))
                            )
                        else:
                            future.set_result(message.get("result"))
        except (OSError, ValueError, EOFError, KeyError, TypeError) as error:
            with self._lock:
                pending = list(self._pending.values())
                self._pending.clear()
            for future in pending:
                if not future.done():
                    future.set_exception(LspUnavailableError(str(error)))
        finally:
            if stdout is not None:
                with suppress(OSError):
                    stdout.close()

    def request(self, method: str, params: dict, cancellation=None, *, timeout: float | None = None):
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            future: Future[Any] = Future()
            self._pending[request_id] = future
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
            while True:
                if cancellation is not None and cancellation.is_set():
                    with suppress(OSError):
                        self.notify("$/cancelRequest", {"id": request_id})
                    raise TurnCancelledError("Code intelligence request cancelled")
                if (remaining := deadline - time.monotonic()) <= 0:
                    with suppress(OSError):
                        self.notify("$/cancelRequest", {"id": request_id})
                    raise LspUnavailableError(f"Language server timed out during {method}")
                try:
                    return future.result(timeout=min(0.05, remaining))
                except FutureTimeout:
                    continue
        finally:
            with self._lock:
                self._pending.pop(request_id, None)

    def open_document(self, path: Path) -> tuple[str, str]:
        text, uri = path.read_bytes().decode("utf-8"), path.as_uri()
        key = document_key(uri)
        previous = self._documents.get(key)
        if previous is None or previous[0] != text:
            version = previous[1] + 1 if previous else 1
            with self._diagnostics_changed:
                self.diagnostics.pop(key, None)
            if previous is None:
                self.notify(
                    "textDocument/didOpen",
                    {
                        "textDocument": {
                            "uri": uri,
                            "languageId": self.language_for(path),
                            "version": version,
                            "text": text,
                        }
                    },
                )
            else:
                self.notify(
                    "textDocument/didChange",
                    {"textDocument": {"uri": uri, "version": version}, "contentChanges": [{"text": text}]},
                )
            self._documents[key] = (text, version)
        return uri, text

    def query(self, action: str, path: Path, line: int, column: int, context, new_name: str = ""):
        with self._document_lock:
            uri, text = self.open_document(path)
            key = document_key(uri)
            params: dict[str, Any] = {"textDocument": {"uri": uri}}
            if action == "diagnostics":
                if self.capabilities.get("diagnosticProvider"):
                    return self.request("textDocument/diagnostic", params, context.cancellation_event)
                with self._diagnostics_changed:
                    deadline = time.monotonic() + min(self.timeout, 3)
                    while key not in self.diagnostics:
                        if context.cancellation_event is not None and context.cancellation_event.is_set():
                            raise TurnCancelledError("Code intelligence request cancelled")
                        if (remaining := deadline - time.monotonic()) <= 0:
                            return {
                                "status": "not_available",
                                "reason": "Language server has not published diagnostics for this document",
                            }
                        self._diagnostics_changed.wait(min(remaining, 0.05))
                    version, items = self.diagnostics[key]
                    if version is not None and version != self._documents[key][1]:
                        return {"status": "not_available", "reason": "Diagnostics are for an older document version"}
                    return {"kind": "full", "items": items}
            if action != "symbols":
                params["position"] = position(text, line, column)
            if action == "references":
                params["context"] = {"includeDeclaration": True}
            if action == "rename":
                params["newName"] = new_name
            return self.request(f"textDocument/{_ACTION_METHODS[action]}", params, context.cancellation_event)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._job is not None:
            for fn in (self._job.terminate, self._job.close):
                with suppress(OSError):
                    fn()
        elif (killpg := getattr(os, "killpg", None)) is not None:
            with suppress(ProcessLookupError):
                killpg(self.process.pid, signal.SIGTERM)
        if self.process.poll() is None:
            with suppress(ProcessLookupError):
                self.process.terminate()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                self.process.kill()
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=1)
        self._reader.join(timeout=1)
        if self.process.stdin is not None:
            with suppress(OSError):
                self.process.stdin.close()


class LanguageServers:
    def __init__(self, root: str, settings: dict | None = None) -> None:
        self.root = Path(root).resolve()
        self.settings = {} if settings is None else settings
        if not isinstance(self.settings, dict):
            raise ValueError("languageServers must be an object")
        self.extensions = dict(LANGUAGES)
        for language, config in self.settings.items():
            if not isinstance(language, str) or not language or (config is not False and not isinstance(config, dict)):
                raise ValueError("languageServers must map language names to configuration objects or false")
            if config is False:
                continue
            extensions = config.get("extensions", [])
            if not isinstance(extensions, list) or not all(
                isinstance(ext, str) and ext.startswith(".") and len(ext) > 1 and not any(c in ext for c in "/\\")
                for ext in extensions
            ):
                raise ValueError("Language server extensions must be an array such as ['.cs', '.csx']")
            language_id = config.get("languageId", language)
            if not isinstance(language_id, str) or not language_id:
                raise ValueError("Language server languageId must be a non-empty string")
            self.extensions.update({ext.lower(): language for ext in extensions})
        self.clients: dict[str, LspClient] = {}
        self._lock = threading.Lock()

    def language_for(self, path: Path) -> str:
        language = self.extensions.get(path.suffix.lower(), "")
        config = self.settings.get(language)
        language_id = config.get("languageId", language) if isinstance(config, dict) else language
        return language_id if isinstance(language_id, str) else language

    def client(self, path: Path, context) -> LspClient:
        language = self.extensions.get(path.suffix.lower(), "")
        family = "typescript" if language in {"javascript", "javascriptreact", "typescriptreact"} else language
        if not family:
            raise LspUnavailableError(f"No language server configured for {path.suffix}")
        server_key = language if language in self.settings else family
        config = self.settings.get(server_key)
        if config is False:
            raise LspUnavailableError(f"Language server disabled for {language}")
        with self._lock:
            existing = self.clients.get(server_key)
            if existing is not None and existing.process.poll() is None:
                return existing
            if existing is not None:
                existing.close()
            if isinstance(config, dict) and "command" in config:
                command, args = config.get("command"), config.get("args", [])
                if (
                    not isinstance(command, str)
                    or not command
                    or not isinstance(args, list)
                    or not all(isinstance(a, str) for a in args)
                ):
                    raise ValueError("Language server requires a command string and an args array")
                argv = [command, *args]
            else:
                argv = next(([cmd, *args] for cmd, args in DEFAULT_SERVERS.get(family, []) if shutil.which(cmd)), None)
                if argv is None:
                    raise LspUnavailableError(
                        f"No installed language server for {language}; configure languageServers or install one"
                    )
                config = config or {}
                if "args" in config:
                    args = config["args"]
                    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                        raise ValueError("Language server args must be an array of strings")
                    argv = [argv[0], *args]
            environment = config.get("env", {})
            if not isinstance(environment, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in environment.items()
            ):
                raise ValueError("Language server env must map strings to strings")
            timeout = config.get("timeout", 15)
            if timeout is None:
                raise ValueError("Language server timeout must be a positive finite number")
            client = LspClient(
                self.root,
                argv,
                context,
                config.get("settings"),
                timeout if "timeout" in config else None,
                environment,
                config.get("initializationOptions"),
                self.language_for,
            )
            self.clients[server_key] = client
            return client

    def close(self) -> None:
        for client in self.clients.values():
            client.close()
        self.clients.clear()
