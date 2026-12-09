from pepsicode.core.git_meta import read_git_head
from pepsicode.core.session import _read_git_head
from pepsicode.worktree.manager import WorktreeManager


def test_head_reader_follows_common_loose_and_packed_refs(tmp_path):
    sha = "a" * 40
    other_sha = "b" * 64
    git_dir = tmp_path / ".git"
    worktree = tmp_path / "linked"
    worktree_git = git_dir / "worktrees" / "linked"
    worktree_git.mkdir(parents=True)
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: ../.git/worktrees/linked\n", encoding="utf-8")
    (worktree_git / "commondir").write_text("../..\n", encoding="utf-8")
    branch = "refs/heads/task"
    (worktree_git / "HEAD").write_text(f"ref: {branch}\n", encoding="utf-8")
    (git_dir / "HEAD").write_text(f"ref: {branch}\n", encoding="utf-8")
    (git_dir / "packed-refs").write_text(f"# pack-refs with: peeled\n{sha} {branch}\n^{other_sha}\n", encoding="utf-8")

    assert _read_git_head(checkout=tmp_path) == sha
    assert read_git_head(worktree) == sha
    assert WorktreeManager.read_worktree_head_sha(str(worktree)) == sha
    assert WorktreeManager.read_worktree_head_sha(str(tmp_path)) is None

    loose_ref = git_dir / branch
    loose_ref.parent.mkdir(parents=True)
    loose_ref.write_text(other_sha, encoding="utf-8")
    assert read_git_head(worktree) == other_sha
    assert WorktreeManager.read_worktree_head_sha(str(worktree)) == other_sha

    (worktree_git / "HEAD").write_text(sha, encoding="utf-8")
    assert read_git_head(worktree) == sha
    assert WorktreeManager.read_worktree_head_sha(str(worktree)) == sha


def test_shared_reader_preserves_different_validation_policies(tmp_path):
    git_dir = tmp_path / "metadata"
    git_dir.mkdir()
    (tmp_path / ".git").write_text("gitdir: metadata\n", encoding="utf-8")
    (git_dir / "HEAD").write_text("invalid-sha", encoding="utf-8")

    assert _read_git_head(tmp_path) is None
    assert WorktreeManager.read_worktree_head_sha(str(tmp_path)) == "invalid-sha"
