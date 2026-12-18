"""Regressions for adaptive verification, task_state usability, and runtime performance."""

from __future__ import annotations

import http.server
import json
import os
import threading
import urllib.error
import urllib.request
from unittest.mock import Mock

import pytest

from pepsicode.cli.cli_commands import try_handle_local_command
from pepsicode.context.context_manager import ContextManager
from pepsicode.context.instructions import load_agent_instructions
from pepsicode.context.prompt import _git_branch
from pepsicode.core import session as sessions
from pepsicode.core.session_tree import recording_session
from pepsicode.core.task_acceptance import validate_criteria
from pepsicode.core.task_control import begin_task, classify_intent, snapshot
from pepsicode.core.verification import run_verified_turn
from pepsicode.core.verification_discovery import discover_checks, filter_checks_for_paths
from pepsicode.core.workspace_state import workspace_state
from pepsicode.execution.journal import ExecutionJournal
from pepsicode.execution.runtime import ExecutionScope, RequestBudget, bind_scope
from pepsicode.llm.cost_tracker import CostTracker
from pepsicode.llm.http_pool import _POOL, pooled_urlopen
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolContext, ToolRegistry
from pepsicode.tools.grep_files import grep_files_tool
from pepsicode.tools.task_state import task_state_tool
from pepsicode.tools.write_file import write_file_tool


@pytest.fixture
def isolated_session(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "PEPSI_CODE_DIR", tmp_path / "home")
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path / "home" / "sessions")
    monkeypatch.setattr("pepsicode.approval.store.PEPSI_CODE_PERMISSIONS_PATH", tmp_path / "permissions.json")
    project = tmp_path / "project"
    project.mkdir()
    return sessions.create_new_session(str(project)), project


# ---------------------------------------------------------------------------
# 1. Adaptive verification & everyday chat vs development tasks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prompt",
    [
        "你好",
        "项目性能优化而且不需要每个任务都测试收尾 以及task State老是报错的问题 先给方案",
        "帮我看看这个报错是怎么回事",
        "聊聊这个模块的架构设计",
        "give me a plan first",
    ],
)
def test_everyday_chat_and_plan_requests_stay_answers(prompt):
    intent = classify_intent(prompt)
    assert intent["kind"] == "answer"


def test_everyday_chat_on_default_profile_skips_workspace_scan_and_tests(isolated_session, monkeypatch):
    session, project = isolated_session
    scan = Mock(side_effect=AssertionError("everyday chat must not scan workspace"))
    monkeypatch.setattr("pepsicode.core.task_verification.workspace_state", scan)
    tools = ToolRegistry([write_file_tool])
    # Even if an earlier turn left unverified mutations, a pure chat reply must not run tests.
    tools.mutation_count = 1
    tools.verified_mutation_count = 0
    runtime = {"verificationMode": "auto"}
    with recording_session(session):
        messages = run_verified_turn(
            runtime=runtime,
            runner=lambda **opts: [*opts["messages"], {"role": "assistant", "content": "你好！有什么可以帮你？"}],
            model=object(),
            tools=tools,
            messages=[{"role": "user", "content": "你好"}],
            cwd=str(project),
            permissions=PermissionManager(str(project), mode="auto"),
        )
    assert not scan.called
    assert messages[-1]["content"] == "你好！有什么可以帮你？"
    assert session.task_control["task"]["status"] == "answered"
    assert runtime["_lastVerification"]["reason_code"] == "conversation_answer"


@pytest.mark.parametrize(
    "prompt",
    [
        "你觉得这个模块重构值不值得做？",
        "把性能优化思路给我讲一下",
        "这个 bug 修复方案靠谱吗？",
    ],
)
def test_discussion_with_dev_keywords_does_not_fail_when_no_files_changed(isolated_session, monkeypatch, prompt):
    session, project = isolated_session
    scan = Mock(side_effect=AssertionError("non-mutating discussion must not scan workspace"))
    monkeypatch.setattr("pepsicode.core.task_verification.workspace_state", scan)
    tools = ToolRegistry([write_file_tool])
    runtime = {"verificationMode": "auto"}
    with recording_session(session):
        messages = run_verified_turn(
            runtime=runtime,
            runner=lambda **opts: [*opts["messages"], {"role": "assistant", "content": "从架构来看建议先评估收益。"}],
            model=object(),
            tools=tools,
            messages=[{"role": "user", "content": prompt}],
            cwd=str(project),
            permissions=PermissionManager(str(project), mode="auto"),
        )
    assert not scan.called
    assert not messages[-1].get("isError")
    assert session.task_control["task"]["status"] == "answered"
    assert runtime["_lastVerification"]["reason_code"] == "no_workspace_changes"


def test_docs_only_edit_skips_tests_and_full_scan_in_adaptive_mode(isolated_session, monkeypatch):
    session, project = isolated_session
    (project / "tests").mkdir()
    (project / "tests" / "test_fail.py").write_text("def test_fail(): assert False\n", encoding="utf-8")
    scan = Mock(side_effect=AssertionError("docs-only edit must not scan whole workspace"))
    monkeypatch.setattr("pepsicode.core.task_verification.workspace_state", scan)
    tools = ToolRegistry([write_file_tool])
    runtime = {"verificationMode": "auto"}
    permissions = PermissionManager(str(project), mode="full_access")

    def edit_docs(**options):
        res = tools.execute(
            "write_file",
            {"path": "README.md", "content": "# Updated docs\n"},
            ToolContext(str(project), permissions=permissions),
        )
        assert res.ok
        return [*options["messages"], {"role": "assistant", "content": "Updated README.md"}]

    try:
        with recording_session(session):
            messages = run_verified_turn(
                runtime=runtime,
                runner=edit_docs,
                model=object(),
                tools=tools,
                messages=[{"role": "user", "content": "修改 README.md 文档说明"}],
                cwd=str(project),
                permissions=permissions,
            )
    finally:
        permissions.close()
    assert not scan.called
    assert not messages[-1].get("isError")
    assert session.task_control["task"]["status"] == "complete"
    assert runtime["_lastVerification"]["reason_code"] == "docs_only"


def test_dev_code_edit_runs_only_relevant_package_checks_and_completes(isolated_session):
    session, project = isolated_session
    (project / "tests").mkdir()
    (project / "tests" / "test_ok.py").write_text("from app import VAL\ndef test_val(): assert VAL == 1\n")
    frontend = project / "frontend"
    frontend.mkdir()
    (frontend / "package.json").write_text(json.dumps({"scripts": {"test": "node -e 'process.exit(1)'"}}))

    tools = ToolRegistry([write_file_tool])
    runtime = {"verificationMode": "auto"}
    permissions = PermissionManager(str(project), mode="full_access")

    def write_python(**options):
        res = tools.execute(
            "write_file",
            {"path": "app.py", "content": "VAL = 1\n"},
            ToolContext(str(project), permissions=permissions),
        )
        assert res.ok
        return [*options["messages"], {"role": "assistant", "content": "Implemented app.py"}]

    try:
        with recording_session(session):
            messages = run_verified_turn(
                runtime=runtime,
                runner=write_python,
                model=object(),
                tools=tools,
                messages=[{"role": "user", "content": "实现 app.py"}],
                cwd=str(project),
                permissions=permissions,
            )
    finally:
        permissions.close()
    assert not messages[-1].get("isError")
    assert session.task_control["task"]["status"] == "complete"
    assert session.task_control["task"]["assurance"] == "project_verified"


def test_filter_checks_scopes_to_touched_package(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_py.py").write_text("def test_ok(): pass\n")
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "package.json").write_text(json.dumps({"scripts": {"test": "vitest", "build": "vite build"}}))
    checks = discover_checks(str(tmp_path))
    py_only = filter_checks_for_paths(checks, tmp_path, ["src/main.py"])
    assert [c.name for c in py_only] == ["Python tests"]
    fe_only = filter_checks_for_paths(checks, tmp_path, ["frontend/src/App.tsx"])
    assert [c.name for c in fe_only] == ["frontend: test", "frontend: build"]
    docs_only = filter_checks_for_paths(checks, tmp_path, ["README.md"])
    assert docs_only == []


def test_verify_slash_command_inspects_and_updates_mode():
    runtime = {"verificationMode": "auto"}
    out = try_handle_local_command("/verify", runtime=runtime)
    assert out is not None and "auto" in out
    out2 = try_handle_local_command("/verify off", runtime=runtime)
    assert out2 is not None and runtime["verificationMode"] == "off"
    out3 = try_handle_local_command("/verify invalid", runtime=runtime)
    assert out3 is not None and "Usage: /verify" in out3


# ---------------------------------------------------------------------------
# 2. task_state error fixes & usability
# ---------------------------------------------------------------------------


def test_task_state_stale_revision_is_recoverable_and_reports_current_identity(tmp_path):
    scope = ExecutionScope(str(tmp_path), budget=RequestBudget(CostTracker()))
    context = ToolContext(str(tmp_path), execution=scope)
    registry = ToolRegistry([task_state_tool])
    with bind_scope(scope):
        task = begin_task([{"role": "user", "content": "Implement feature.py"}], {})
        stale = registry.execute(
            "task_state",
            {
                "action": "define",
                "task_id": task["id"],
                "revision": 99,
                "criteria": [{"id": "c1", "kind": "file_exists", "path": "feature.py"}],
            },
            context,
        )
        assert not stale.ok
        assert stale.status == "error"  # Recoverable error, not permission-blocked or unknown.
        assert not scope.has_unknown
        assert task["id"] in stale.output
        assert f"revision={task['revision']}" in stale.output
        assert task["inputs"][-1] in stale.output

        # Omitting task_id with matching revision auto-binds to the active task.
        auto_bound = registry.execute(
            "task_state",
            {
                "action": "define",
                "revision": task["revision"],
                "criteria": [{"id": "c1", "kind": "file_exists", "path": str(tmp_path / "feature.py")}],
            },
            context,
        )
        assert auto_bound.ok, auto_bound.output
        assert snapshot()["task"]["criteria"][0]["path"] == "feature.py"


def test_task_state_validation_messages_and_subagent_guard(tmp_path):
    scope = ExecutionScope(str(tmp_path), budget=RequestBudget(CostTracker()))
    registry = ToolRegistry([task_state_tool])
    with bind_scope(scope):
        task = begin_task([{"role": "user", "content": "Implement feature.py"}], {})
        missing_kind = registry.execute(
            "task_state",
            {"action": "classify", "task_id": task["id"], "revision": 1, "reason": "clarify"},
            ToolContext(str(tmp_path), execution=scope),
        )
        assert not missing_kind.ok and "classify requires kind" in missing_kind.output

        missing_reason = registry.execute(
            "task_state",
            {"action": "classify", "task_id": task["id"], "revision": 1, "kind": "change"},
            ToolContext(str(tmp_path), execution=scope),
        )
        assert not missing_reason.ok and "classify requires a non-empty reason" in missing_reason.output

        child = scope.child()
        with bind_scope(child):
            child_res = registry.execute(
                "task_state",
                {
                    "action": "define",
                    "task_id": task["id"],
                    "revision": 1,
                    "criteria": [{"id": "x", "kind": "file_exists", "path": "a.py"}],
                },
                ToolContext(str(tmp_path), execution=child),
            )
            assert not child_res.ok and "Sub-agents" in child_res.output


def test_validate_criteria_normalizes_paths_and_names_unknown_fields(tmp_path):
    abs_inside = str(tmp_path / "pkg" / "mod.py")
    criteria = validate_criteria([{"id": "c1", "kind": "file_exists", "path": abs_inside}], cwd=tmp_path)
    assert criteria[0]["path"] == "pkg/mod.py"

    with pytest.raises(ValueError, match="argv"):
        validate_criteria([{"id": "cmd", "kind": "command", "command": ["pytest"]}], cwd=tmp_path)

    with pytest.raises(ValueError, match="bogus_field"):
        validate_criteria([{"id": "c2", "kind": "file_exists", "path": "a.py", "bogus_field": 1}], cwd=tmp_path)


# ---------------------------------------------------------------------------
# 3. Performance optimizations
# ---------------------------------------------------------------------------


def test_evals_directory_excluded_from_workspace_state_discovery_and_grep(tmp_path):
    evals_dir = tmp_path / ".evals" / "run-1"
    evals_dir.mkdir(parents=True)
    (evals_dir / "test_noise.py").write_text("NEEDLE_IN_EVALS\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("hello = 1\n", encoding="utf-8")

    state = workspace_state(tmp_path)
    assert not any(key.startswith(".evals") for key in state["entries"])
    assert discover_checks(str(tmp_path)) == []
    res = grep_files_tool.run(
        grep_files_tool.validator({"pattern": "NEEDLE_IN_EVALS", "path": "."}),
        ToolContext(str(tmp_path)),
    )
    assert res.ok and "No matches found" in res.output


def test_git_branch_reads_head_directly_for_repo_and_worktree(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feat/perf\n", encoding="utf-8")
    assert _git_branch(repo) == "feat/perf"

    wt = tmp_path / "worktree"
    wt.mkdir()
    wt_git = tmp_path / "wt-gitdir"
    wt_git.mkdir()
    (wt_git / "HEAD").write_text("ref: refs/heads/worktree-branch\n", encoding="utf-8")
    (wt / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
    assert _git_branch(wt) == "worktree-branch"


def test_instructions_cache_invalidates_on_file_update(tmp_path):
    (tmp_path / ".git").mkdir()
    agents_file = tmp_path / "AGENTS.md"
    agents_file.write_text("Rule v1\n", encoding="utf-8")
    first = load_agent_instructions(str(tmp_path))
    assert "Rule v1" in first
    assert load_agent_instructions(str(tmp_path)) == first

    agents_file.write_text("Rule v2 updated content\n", encoding="utf-8")
    second = load_agent_instructions(str(tmp_path))
    assert "Rule v2 updated content" in second


def test_context_manager_cached_token_stats_stay_accurate():
    cm = ContextManager(model="claude-sonnet-4-20250514")
    cm.messages = [
        {"role": "system", "content": "System prompt"},
        {"role": "user", "content": "Hello 你好"},
    ]
    s1 = cm.get_stats()
    s2 = cm.get_stats()
    assert s1.total_tokens == s2.total_tokens and s1.total_tokens > 0
    cm.messages.append({"role": "assistant", "content": "More text " * 50})
    s3 = cm.get_stats()
    assert s3.total_tokens > s2.total_tokens


def test_journal_tiered_fsync_preserves_mutation_durability(tmp_path, monkeypatch):
    synced = []
    orig_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), orig_fsync(fd)))
    journal = ExecutionJournal(tmp_path / "exec.jsonl")
    journal.append("tool/started", call_id="r1", tool="read_file", mutating=False)
    assert len(synced) == 0
    journal.append("tool/started", call_id="w1", tool="write_file", mutating=True)
    assert len(synced) == 1
    journal.append("tool/settled", call_id="w1", tool="write_file", state="succeeded", effect_state="committed")
    assert len(synced) == 1
    journal.append("tool/settled", call_id="w2", tool="write_file", state="unknown", effect_state="unknown")
    assert len(synced) == 2


def test_http_pool_reuses_keep_alive_connections_and_raises_http_error():
    client_ports: list[int] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            client_ports.append(self.client_address[1])
            if self.path == "/error":
                payload = b'{"error":{"message":"bad request"}}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            payload = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _POOL.close_all()
    try:
        for _ in range(2):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/ok",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with pooled_urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                assert json.loads(resp.read().decode("utf-8")) == {"ok": True}
        assert len(client_ports) == 2
        assert client_ports[0] == client_ports[1]  # Same TCP connection reused!

        err_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/error",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            pooled_urlopen(err_req, timeout=5)
        assert exc_info.value.code == 400
        assert json.loads(exc_info.value.read().decode("utf-8"))["error"]["message"] == "bad request"
    finally:
        _POOL.close_all()
        server.shutdown()
        server.server_close()
