"""Tests for .githooks/pre-push: fast checks only, chosen by what the branch changes.

Each test makes a real `git push` from a throwaway repository, with stand-ins for
the tools that record how the hook called them.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / ".githooks" / "pre-push"
PYTHON_FILE = "custom_components/securitas/hub.py"
FRONTEND_FILE = "custom_components/securitas/www/card.js"
TOOLS = ("ruff", "python3", "pyright", "npm")
# What a test or build run looks like in the recorded calls. CI runs these.
SLOW = ("-m pytest", "npm test")


class Repo:
    """A clone with the hook installed, an `origin`, an `upstream` and recording tools."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "clone"
        self.calls_file = root / "calls.log"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env |= {
            "PATH": f"{root / 'tools'}:/usr/bin:/bin",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "HOME": str(root),
            "CALLS": str(self.calls_file),
        }

    def create(self) -> None:
        (self.root / "tools").mkdir()
        for tool in TOOLS:
            self.stub(tool)
        self._run("git", "init", "-q", "-b", "main", "clone", cwd=self.root)
        self.git("config", "user.email", "t@test")
        self.git("config", "user.name", "t")
        self.commit("README.md")
        for remote in ("origin", "upstream"):
            self._run(
                "git",
                "init",
                "-q",
                "--bare",
                "-b",
                "main",
                f"{remote}.git",
                cwd=self.root,
            )
            self.git("remote", "add", remote, f"../{remote}.git")
            self.git("push", "-q", remote, "main")
        self.git("config", "core.hooksPath", str(HOOK.parent))

    def stub(self, tool: str, exit_code: int = 0) -> None:
        exe = self.root / "tools" / tool
        exe.write_text(f'#!/bin/sh\necho "{tool} $*" >> "$CALLS"\nexit {exit_code}\n')
        exe.chmod(0o755)

    def _run(
        self, *args: str, cwd: Path, check: bool = True
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            args, cwd=cwd, env=self.env, check=check, capture_output=True, text=True
        )

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return self._run("git", *args, cwd=self.path, check=check)

    def commit(self, name: str) -> None:
        file = self.path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text((file.read_text() if file.exists() else "") + "line\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", f"chore: change {name}")

    def push(self, *args: str) -> str:
        """Push, and return what the hook called."""
        self.calls_file.unlink(missing_ok=True)
        self.git("push", "-q", *args)
        return self.calls()

    def calls(self) -> str:
        return self.calls_file.read_text() if self.calls_file.exists() else ""


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("template")
    Repo(root).create()
    return root


@pytest.fixture
def repo(template: Path, tmp_path: Path) -> Repo:
    return Repo(shutil.copytree(template, tmp_path / "repo"))


def _assert_nothing_slow(calls: str) -> None:
    assert [
        line for line in calls.splitlines() if any(word in line for word in SLOW)
    ] == []


def _assert_checked_since(ref: str, repo: Repo, calls: str, branch: str) -> None:
    base, tip = repo.git("rev-parse", ref, branch).stdout.split()
    assert f"check_docs.py {base}..{tip}\n" in calls


def test_python_change_is_linted_but_not_tested(repo: Repo) -> None:
    repo.git("switch", "-q", "-c", "fix/x")
    repo.commit(PYTHON_FILE)
    calls = repo.push("origin", "fix/x")
    assert "ruff check" in calls
    _assert_nothing_slow(calls)


def test_frontend_change_is_linted_but_not_tested(repo: Repo) -> None:
    repo.git("switch", "-q", "-c", "fix/x")
    repo.commit(FRONTEND_FILE)
    calls = repo.push("origin", "fix/x")
    assert "npm run lint" in calls
    _assert_nothing_slow(calls)


def test_failed_lint_blocks_the_push(repo: Repo) -> None:
    repo.stub("ruff", exit_code=1)
    repo.git("switch", "-q", "-c", "fix/x")
    repo.commit(PYTHON_FILE)
    assert repo.git("push", "-q", "origin", "fix/x", check=False).returncode != 0


def test_deleting_a_branch_checks_nothing(repo: Repo) -> None:
    repo.git("push", "-q", "origin", "main:fix/x")
    repo.commit(PYTHON_FILE)
    assert repo.push("origin", "--delete", "fix/x") == ""


def test_pushing_an_unchanged_branch_again_checks_nothing(repo: Repo) -> None:
    repo.git("switch", "-q", "-c", "fix/x")
    repo.commit(PYTHON_FILE)
    repo.push("origin", "fix/x")
    assert repo.push("origin", "fix/x") == ""


def test_without_a_main_to_compare_with_every_commit_is_checked(repo: Repo) -> None:
    repo.commit(PYTHON_FILE)
    repo.commit("README.md")
    for remote in ("upstream", "origin"):
        repo.git("update-ref", "-d", f"refs/remotes/{remote}/main")
    assert "ruff check" in repo.push("origin", "main")


def test_commits_already_on_main_are_not_checked_again(repo: Repo) -> None:
    """Bringing the fork's main up to date pushes commits upstream has already tested."""
    repo.commit(PYTHON_FILE)
    repo.git("push", "-q", "--no-verify", "upstream", "main")
    assert repo.push("origin", "main") == ""


def test_new_branch_on_an_out_of_date_fork_checks_only_its_own_files(
    repo: Repo,
) -> None:
    repo.commit(PYTHON_FILE)
    repo.git("push", "-q", "--no-verify", "upstream", "main")
    repo.git("switch", "-q", "-c", "docs/x")
    repo.commit("README.md")
    calls = repo.push("origin", "docs/x")
    assert "ruff check" not in calls
    _assert_checked_since("upstream/main", repo, calls, "docs/x")


def test_new_branch_with_an_out_of_date_upstream_checks_only_its_own_files(
    repo: Repo,
) -> None:
    repo.commit(PYTHON_FILE)
    repo.git("push", "-q", "--no-verify", "origin", "main")
    repo.git("switch", "-q", "-c", "docs/x")
    repo.commit("README.md")
    calls = repo.push("origin", "docs/x")
    assert "ruff check" not in calls
    _assert_checked_since("origin/main", repo, calls, "docs/x")


def test_rebased_branch_checks_only_its_own_files(repo: Repo) -> None:
    repo.git("switch", "-q", "-c", "docs/x")
    repo.commit("README.md")
    repo.push("origin", "docs/x")
    repo.git("switch", "-q", "main")
    repo.commit(PYTHON_FILE)
    repo.git("push", "-q", "--no-verify", "upstream", "main")
    repo.git("rebase", "-q", "main", "docs/x")
    calls = repo.push("--force", "origin", "docs/x")
    assert "ruff check" not in calls
    _assert_checked_since("upstream/main", repo, calls, "docs/x")
