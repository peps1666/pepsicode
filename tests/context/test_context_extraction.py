from pepsicode.context.context_manager import ContextManager
from pepsicode.context.memory import MemoryManager, MemoryPaths, MemoryScope


def test_compaction_includes_injected_orchestration_recovery():
    task_control = {
        "task": {"id": "task-1", "revision": 4, "status": "running"},
        "orchestration": {"work": [{"work_key": "worker", "state": "failed", "summary": "verification failed"}]},
    }
    manager = ContextManager(context_window=1_600, recovery_provider=lambda: task_control)
    for _ in range(30):
        manager.add_message({"role": "user", "content": "x" * 300})

    compacted = manager.compact_messages(force=True)

    marker = next(message["content"] for message in compacted if message.get("_compaction_marker"))
    assert "Task: task-1 (revision=4, status=running)" in marker
    assert "verification failed" in marker


def test_memory_manager_uses_shared_scope_paths(tmp_path, monkeypatch):
    paths = MemoryPaths(
        user_memory=tmp_path / "user",
        project_memory=tmp_path / "project",
        local_memory=tmp_path / "local",
    )
    monkeypatch.setattr(MemoryPaths, "for_workspace", classmethod(lambda cls, workspace: paths))
    manager = MemoryManager(str(tmp_path))

    assert manager.store.paths == {
        MemoryScope.USER: paths.user_memory,
        MemoryScope.PROJECT: paths.project_memory,
        MemoryScope.LOCAL: paths.local_memory,
    }
