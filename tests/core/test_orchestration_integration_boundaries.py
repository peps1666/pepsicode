import os
import sys
from pathlib import Path

import pytest

from pepsicode.core import session as sessions
from pepsicode.core.session_tree import recording_session
from pepsicode.core.task_control import begin_task
from pepsicode.execution.runtime import ExecutionJournal, ExecutionScope, bind_scope, execution_journal_dir
from pepsicode.orchestration.environment import prepare_owned
from pepsicode.orchestration.integration import integrate_candidates, run_integration_acceptance
from pepsicode.orchestration.store import admit_work, claim_launch, settle_launch
from pepsicode.permissions import PermissionManager


@pytest.fixture
def directory_integration(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "PEPSI_CODE_DIR", tmp_path / "state")
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path / "state" / "sessions")
    monkeypatch.setattr("pepsicode.config.PEPSI_CODE_DIR", tmp_path / "state")
    monkeypatch.setattr("pepsicode.approval.store.PEPSI_CODE_PERMISSIONS_PATH", tmp_path / "permissions.json")
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "obsolete.txt").write_text("delete me", encoding="utf-8")
    (repo / "sample_module.py").write_text("VALUE = 42\n", encoding="utf-8")
    if os.name == "nt":
        (repo / "verify result.cmd").write_text("@echo off\necho %~1\n", encoding="utf-8")
    session = sessions.create_new_session(str(repo))
    approval = {"delete": "allow_once"}

    def prompt(request):
        for detail in request["details"]:
            if "Delete file" in detail:
                return {"decision": approval["delete"]}
        return {"decision": "allow_once"}

    permissions = PermissionManager(str(repo), mode="ask", prompt=prompt)
    journal = ExecutionJournal(execution_journal_dir(str(repo)) / "integration.jsonl")
    scope = ExecutionScope(str(repo), permissions=permissions, journal=journal)
    try:
        with recording_session(session), bind_scope(scope):
            task = begin_task([{"role": "user", "content": "Remove the obsolete file"}], {})
            work = admit_work(
                session,
                task_id=task["id"],
                revision=task["revision"],
                work_key="cleanup",
                specification={"goal": "Remove the obsolete file", "agent_type": "general", "deliverable": "project"},
            )
            environment = prepare_owned(session, work["work_id"], scope=scope, isolation="workspace")
            assert claim_launch(session, generation="host")
            (Path(environment["worktree"]) / "obsolete.txt").unlink()
            assert settle_launch(
                session, attempt_id=work["attempt_id"], generation="host", outcome="result_ready", summary="removed"
            )
            yield session, scope, work["work_id"], approval
    finally:
        permissions.close()


@pytest.mark.parametrize("allow_delete", [True, False])
def test_directory_integration_deletion_requires_approval_and_journals_commit(directory_integration, allow_delete):
    session, scope, work_id, approval = directory_integration
    if allow_delete:
        record = integrate_candidates(session, scope, [work_id])
        assert record["state"] == "integrated"
        assert record["changes"]["deleted"] == ["obsolete.txt"]
    else:
        approval["delete"] = "deny_once"
        with pytest.raises(PermissionError):
            integrate_candidates(session, scope, [work_id])
        (record,) = session.task_control["orchestration"]["integrations"].values()
        assert record["state"] == "integration_failed"
    target = Path(record["worktree"]) / "obsolete.txt"
    assert target.exists() is not allow_delete
    assert (Path(session.workspace) / target.name).exists()
    journal = ExecutionJournal.read(scope.journal.path)
    assert (
        any(
            row["event"] == "file/committed" and row.get("path") == str(target) and row.get("version") == "missing"
            for row in journal
        )
        is allow_delete
    )


def test_integration_acceptance_isolates_python_bytecode(directory_integration, monkeypatch):
    session, scope, work_id, _ = directory_integration
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    record = integrate_candidates(session, scope, [work_id])
    check = [
        sys.executable,
        "-c",
        "import sys, sample_module; assert sample_module.VALUE == 42; print(sys.pycache_prefix)",
    ]
    result = run_integration_acceptance(
        session,
        scope,
        record["integration_id"],
        runtime={"verificationCommands": [{"name": "import", "command": check}]},
    )
    assert result["state"] == "accepted"
    cache = Path(result["acceptance"]["commands"][0]["output_excerpt"].strip())
    assert cache.name.startswith("pepsi-verify-cache-") and not cache.exists()
    assert not list(Path(record["worktree"]).rglob("*.pyc"))


@pytest.mark.skipif(os.name != "nt", reason="Windows batch command")
def test_integration_acceptance_resolves_batch_command_in_checkout(directory_integration):
    session, scope, work_id, _ = directory_integration
    record = integrate_candidates(session, scope, [work_id])
    argv = ["verify result.cmd", "argument with spaces"]
    result = run_integration_acceptance(
        session, scope, record["integration_id"], runtime={"verificationCommands": [{"name": "batch", "command": argv}]}
    )
    assert result["state"] == "accepted"
    assert result["acceptance"]["commands"][0]["output_excerpt"].strip() == "argument with spaces"
    assert result["acceptance"]["commands"][0]["command"] == argv
    journal = ExecutionJournal.read(scope.journal.path)
    assert any(
        row["event"] == "process/prepared"
        and Path(row["argv"][0]).name.lower() == "cmd.exe"
        and row["argv"][1:5] == ["/d", "/v:off", "/s", "/c"]
        for row in journal
    )
