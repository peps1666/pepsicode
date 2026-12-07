from pathlib import Path

from pepsicode import config
from pepsicode.core.session import create_new_session, save_session
from pepsicode.execution.runtime import ExecutionJournal, execution_journal_dir
from pepsicode.llm.model_discovery import _cache_path, _load_capability_cache, _save_capability_cache


def _signature(path):
    if not path.exists():
        return None
    metadata = path.stat()
    return metadata.st_mtime_ns, metadata.st_size


def test_session_model_cache_and_execution_journal_use_isolated_home(tmp_path, isolate_user_state):
    state = Path.home() / ".pepsi-code"
    assert state == config.PEPSI_CODE_DIR
    assert state.is_relative_to(tmp_path.parent)
    runtime = {"baseUrl": "https://state-isolation.invalid"}
    journal_path = execution_journal_dir(str(tmp_path)) / "isolation.jsonl"
    cache_path = _cache_path(runtime)
    index_path = state / "sessions_index.json"
    watched = [isolate_user_state / path.relative_to(state) for path in (index_path, cache_path, journal_path)]
    watched.extend(path.parent for path in tuple(watched))
    before = [_signature(path) for path in watched]

    session = create_new_session(str(tmp_path))
    session.messages.append({"role": "user", "content": "Isolated session"})
    save_session(session)
    _save_capability_cache(runtime, [{"id": "isolated"}])
    ExecutionJournal(journal_path).append("tool/started", call_id="isolated")

    assert (state / "sessions" / f"{session.session_id}.json").is_file()
    assert index_path.is_file() and journal_path.is_file()
    assert _load_capability_cache(runtime) == [{"id": "isolated"}]
    assert [_signature(path) for path in watched] == before
