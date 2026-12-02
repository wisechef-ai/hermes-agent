"""Directional tests for tools/runtime_checkout_guard.py — the worker-session
runtime-checkout write guard.

Both directions (pitfall 109): an identical command targeting the RUNTIME
checkout is refused, and the same command targeting the dev-loop checkout is
accepted. A knob that can only go RED is as dead as one that can never go RED.
"""

import json
import re
import subprocess
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from tools.runtime_checkout_guard import (
    assert_worker_workspace_outside_runtime,
    detect_runtime_checkout_violation,
    dev_loop_root,
    file_write_refusal,
    guard_active,
    runtime_checkout_root,
)


@pytest.fixture
def checkouts(tmp_path):
    """A runtime checkout and a dev-loop checkout, both real git repos."""
    runtime = tmp_path / "hermes-agent"
    dev = tmp_path / "hermes-agent-main"
    for root in (runtime, dev):
        root.mkdir()
        (root / "tools").mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
    return runtime.resolve(), dev.resolve()


def _detect(command, cwd, runtime, dev=None):
    return detect_runtime_checkout_violation(
        command, str(cwd), runtime_root=runtime, dev_root=dev)


class TestDirectionalRefusal:
    """Identical commands: the runtime checkout is refused, the dev-loop is not."""

    @pytest.mark.parametrize(
        "make",
        [
            lambda root: f"cd {root}",
            lambda root: f"cd {root}/tools",
            lambda root: f"pushd {root}",
            lambda root: f"git -C {root} checkout fix/x",
            lambda root: f"git -C {root} switch main",
            lambda root: f"git -C {root} pull",
            lambda root: f"git -C {root} commit -m wip",
            lambda root: f"git -C {root} reset --hard HEAD~1",
            lambda root: f"git --work-tree={root} checkout fix/x",
            lambda root: f"cp notes.txt {root}/tools/x.py",
            lambda root: f"mv notes.txt {root}/tools/x.py",
            lambda root: f"touch {root}/new.py",
            lambda root: f"rm {root}/tools/x.py",
            lambda root: f"mkdir {root}/newdir",
            lambda root: f"echo hi > {root}/new.py",
            lambda root: f"echo hi >> {root}/new.py",
            lambda root: f"echo hi 2> {root}/new.py",
            lambda root: f"tee -a {root}/log.txt",
            lambda root: f"sed -i s/a/b/ {root}/tools/x.py",
            lambda root: f"tar -C {root} -xf bundle.tgz",
            lambda root: f"unzip -d {root} bundle.zip",
        ],
    )
    def test_runtime_refused_devloop_accepted(self, checkouts, tmp_path, make):
        runtime, dev = checkouts
        (tmp_path / "notes.txt").write_text("x")
        hit, message = _detect(make(runtime), tmp_path, runtime, dev)
        assert hit is True
        assert message is not None
        assert str(dev) in message          # the refusal names the dev-loop checkout
        assert str(runtime) in message
        # The IDENTICAL command against the dev-loop checkout is accepted.
        hit_dev, _ = _detect(make(dev), tmp_path, runtime, dev)
        assert hit_dev is False

    def test_relative_cd_into_runtime_refused(self, checkouts):
        runtime, dev = checkouts
        hit, _ = _detect(f"cd {runtime.name}", runtime.parent, runtime, dev)
        assert hit is True
        hit, _ = _detect(f"cd {dev.name}", dev.parent, runtime, dev)
        assert hit is False

    def test_cd_into_runtime_then_anything_fires_on_the_cd(self, checkouts, tmp_path):
        runtime, dev = checkouts
        hit, message = _detect(f"cd {runtime} && git status", tmp_path, runtime, dev)
        assert hit is True
        assert message is not None
        assert str(dev) in message

    def test_cd_into_devloop_then_git_passes(self, checkouts, tmp_path):
        runtime, dev = checkouts
        hit, _ = _detect(f"cd {dev} && git checkout -b fix/x", tmp_path, runtime, dev)
        assert hit is False

    def test_sudo_wrapper_still_refused(self, checkouts, tmp_path):
        runtime, dev = checkouts
        hit, _ = _detect(f"sudo cp notes.txt {runtime}/y.py", tmp_path, runtime, dev)
        assert hit is True

    def test_bash_c_payload_refused(self, checkouts, tmp_path):
        runtime, dev = checkouts
        hit, _ = _detect(f"bash -c 'cp notes.txt {runtime}/y.py'", tmp_path, runtime, dev)
        assert hit is True

    def test_heredoc_into_bash_refused(self, checkouts, tmp_path):
        runtime, dev = checkouts
        command = f"cat <<'EOF' | bash\ncp notes.txt {runtime}/y.py\nEOF"
        hit, _ = _detect(command, tmp_path, runtime, dev)
        assert hit is True

    def test_worktree_removal_of_runtime_refused(self, checkouts, tmp_path):
        runtime, dev = checkouts
        hit, _ = _detect(f"git worktree remove {runtime}", tmp_path, runtime, dev)
        assert hit is True


class TestReadsNeverBlocked:
    """Reading the runtime checkout is a legitimate worker operation."""

    @pytest.mark.parametrize(
        "make",
        [
            lambda root: f"cat {root}/tools/x.py",
            lambda root: f"grep -rn hermes-agent {root}/tools",
            lambda root: f"ls {root}",
            lambda root: f"git -C {root} status",
            lambda root: f"git -C {root} log --oneline -3",
            lambda root: f"git -C {root} diff",
            lambda root: f"git -C {root} branch --list",
            lambda root: f"git -C {root} status 2> /dev/null",
        ],
    )
    def test_reads_pass(self, checkouts, tmp_path, make):
        runtime, dev = checkouts
        (runtime / "tools" / "x.py").write_text("x = 1\n")
        hit, _ = _detect(make(runtime), tmp_path, runtime, dev)
        assert hit is False


class TestQuotedMentionsAreNotRedirects:
    def test_quoted_mention_of_runtime_path_not_blocked(self, checkouts, tmp_path):
        runtime, dev = checkouts
        command = f'echo "do not write > {runtime}/x" > {tmp_path}/out.txt'
        hit, _ = _detect(command, tmp_path, runtime, dev)
        assert hit is False

    def test_workspace_relative_writes_pass(self, checkouts, tmp_path):
        runtime, dev = checkouts
        hit, _ = _detect("echo hi > out.txt", tmp_path, runtime, dev)
        assert hit is False


class TestGuardActivation:
    def test_worker_env_activates(self, checkouts, monkeypatch):
        runtime, dev = checkouts
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
        monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(runtime))
        monkeypatch.setenv("HERMES_DEV_CHECKOUT", str(dev))
        assert guard_active() is True
        assert runtime_checkout_root() == runtime.resolve()
        assert dev_loop_root() == dev.resolve()

    def test_interactive_session_inactive(self, checkouts, monkeypatch):
        runtime, _dev = checkouts
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(runtime))
        assert guard_active() is False

    def test_missing_runtime_root_inactive(self, checkouts, monkeypatch, tmp_path):
        _runtime, _dev = checkouts
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
        monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(tmp_path / "nope"))
        assert guard_active() is False


class TestSpawnWorkspacePin:
    def test_workspace_inside_runtime_refused(self, checkouts, monkeypatch):
        runtime, dev = checkouts
        monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(runtime))
        monkeypatch.setenv("HERMES_DEV_CHECKOUT", str(dev))
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)  # dispatcher carries no worker env
        with pytest.raises(RuntimeError, match=re.escape(str(dev))):
            assert_worker_workspace_outside_runtime(str(runtime / "tools"))

    def test_workspace_inside_devloop_accepted(self, checkouts, monkeypatch):
        runtime, dev = checkouts
        monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(runtime))
        monkeypatch.setenv("HERMES_DEV_CHECKOUT", str(dev))
        assert_worker_workspace_outside_runtime(str(dev))  # no raise

    def test_scratch_workspace_accepted(self, checkouts, monkeypatch, tmp_path):
        runtime, _dev = checkouts
        monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(runtime))
        scratch = tmp_path / "workspaces" / "t_1"
        scratch.mkdir(parents=True)
        assert_worker_workspace_outside_runtime(str(scratch))


class TestFileWriteRefusal:
    def _pin(self, monkeypatch, runtime, dev):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
        monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(runtime))
        monkeypatch.setenv("HERMES_DEV_CHECKOUT", str(dev))

    def test_runtime_target_refused(self, checkouts, monkeypatch):
        runtime, dev = checkouts
        self._pin(monkeypatch, runtime, dev)
        err = file_write_refusal(str(runtime / "tools" / "x.py"), "t_1")
        assert err is not None
        assert str(dev) in err

    def test_devloop_target_allowed(self, checkouts, monkeypatch):
        runtime, dev = checkouts
        self._pin(monkeypatch, runtime, dev)
        assert file_write_refusal(str(dev / "tools" / "x.py"), "t_1") is None

    def test_interactive_write_allowed(self, checkouts, monkeypatch):
        runtime, _dev = checkouts
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(runtime))
        assert file_write_refusal(str(runtime / "tools" / "x.py"), "t_1") is None


class TestFileToolsWiring:
    """write_file / patch refuse runtime-checkout targets for worker sessions."""

    def _pin(self, monkeypatch, runtime, dev):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_wiring")
        monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(runtime))
        monkeypatch.setenv("HERMES_DEV_CHECKOUT", str(dev))

    def test_write_file_into_runtime_refused(self, checkouts, monkeypatch):
        runtime, dev = checkouts
        self._pin(monkeypatch, runtime, dev)
        from tools.file_tools import write_file_tool
        target = runtime / "tools" / "x.py"
        result = write_file_tool(str(target), "new content", task_id="t_wiring")
        assert "Refused" in str(result)
        assert str(dev) in str(result)
        assert not target.exists()  # refused before any write

    def test_patch_into_runtime_refused(self, checkouts, monkeypatch):
        runtime, dev = checkouts
        self._pin(monkeypatch, runtime, dev)
        from tools.file_tools import patch_tool
        target = runtime / "tools" / "x.py"
        target.write_text("a\n")
        result = patch_tool(
            mode="replace", path=str(target), old_string="a", new_string="b",
            task_id="t_wiring")
        assert "Refused" in str(result)
        assert str(dev) in str(result)
        assert target.read_text() == "a\n"  # refused before any edit

    def test_write_file_into_devloop_not_refused(self, checkouts, monkeypatch):
        runtime, dev = checkouts
        self._pin(monkeypatch, runtime, dev)
        from tools.file_tools import write_file_tool
        result = write_file_tool(str(dev / "tools" / "x.py"), "new content", task_id="t_wiring")
        assert "Refused" not in str(result)

    def test_interactive_write_into_runtime_not_refused(self, checkouts, monkeypatch):
        runtime, _dev = checkouts
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(runtime))
        from tools.file_tools import write_file_tool
        result = write_file_tool(str(runtime / "tools" / "x.py"), "c", task_id="t_open")
        assert "Refused" not in str(result)


def _make_env_config(**overrides):
    config = {
        "env_type": "local",
        "timeout": 180,
        "cwd": "/tmp",
        "host_cwd": None,
        "modal_mode": "auto",
        "docker_image": "",
        "modal_image": "",
        "daytona_image": "",
    }
    config.update(overrides)
    return config


def _run(command, config, monkeypatch, runtime, dev, worker=True, **kwargs):
    from tools.terminal_tool import terminal_tool

    if worker:
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_wiring")
    else:
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_RUNTIME_CHECKOUT", str(runtime))
    monkeypatch.setenv("HERMES_DEV_CHECKOUT", str(dev))
    mock_env = MagicMock()
    mock_env.execute.return_value = {"output": "ok", "returncode": 0}
    mock_env.cwd = config["cwd"]

    with ExitStack() as stack:
        stack.enter_context(
            patch("tools.terminal_tool._get_env_config", return_value=config)
        )
        stack.enter_context(patch("tools.terminal_tool._start_cleanup_thread"))
        stack.enter_context(
            patch("tools.terminal_tool._active_environments", {"default": mock_env})
        )
        stack.enter_context(patch("tools.terminal_tool._last_activity", {"default": 0}))
        stack.enter_context(
            patch("tools.terminal_tool._session_cwd", {})
        )
        stack.enter_context(
            patch("tools.terminal_tool._check_all_guards", return_value={"approved": True})
        )
        result = json.loads(terminal_tool(command=command, **kwargs))
    return result, mock_env


class TestTerminalWiring:
    """terminal_tool refuses runtime-checkout targets for worker sessions."""

    def test_worker_write_into_runtime_blocked(self, checkouts, monkeypatch, tmp_path):
        runtime, dev = checkouts
        config = _make_env_config(cwd=str(tmp_path))
        result, env = _run(f"cp notes {runtime}/x.py", config, monkeypatch, runtime, dev)
        assert result["status"] == "blocked"
        assert str(dev) in result["error"]
        env.execute.assert_not_called()

    def test_worker_write_into_devloop_runs(self, checkouts, monkeypatch, tmp_path):
        runtime, dev = checkouts
        config = _make_env_config(cwd=str(tmp_path))
        result, env = _run(f"cp notes {dev}/x.py", config, monkeypatch, runtime, dev)
        assert result.get("status") != "blocked"
        env.execute.assert_called_once()

    def test_worker_cwd_inside_runtime_blocked(self, checkouts, monkeypatch):
        runtime, dev = checkouts
        config = _make_env_config(cwd=str(runtime))
        result, env = _run("git status", config, monkeypatch, runtime, dev)
        assert result["status"] == "blocked"
        assert str(dev) in result["error"]
        env.execute.assert_not_called()

    def test_worker_workdir_inside_runtime_blocked(self, checkouts, monkeypatch, tmp_path):
        runtime, dev = checkouts
        config = _make_env_config(cwd=str(tmp_path))
        result, env = _run("git pull", config, monkeypatch, runtime, dev, workdir=str(runtime))
        assert result["status"] == "blocked"
        env.execute.assert_not_called()

    def test_worker_git_branch_switch_in_runtime_blocked(self, checkouts, monkeypatch, tmp_path):
        runtime, dev = checkouts
        config = _make_env_config(cwd=str(tmp_path))
        result, env = _run(
            f"git -C {runtime} switch fix/process-wait-guidance-poll-first",
            config, monkeypatch, runtime, dev)
        assert result["status"] == "blocked"
        assert str(dev) in result["error"]
        env.execute.assert_not_called()

    def test_interactive_session_not_blocked(self, checkouts, monkeypatch):
        runtime, dev = checkouts
        config = _make_env_config(cwd=str(runtime))
        result, env = _run("git reset --hard HEAD", config, monkeypatch, runtime, dev, worker=False)
        assert result.get("status") != "blocked"
        env.execute.assert_called_once()

    def test_worker_read_from_runtime_runs(self, checkouts, monkeypatch, tmp_path):
        runtime, dev = checkouts
        config = _make_env_config(cwd=str(tmp_path))
        result, env = _run(f"git -C {runtime} status", config, monkeypatch, runtime, dev)
        assert result.get("status") != "blocked"
        env.execute.assert_called_once()

    def test_worker_redirect_into_runtime_blocked(self, checkouts, monkeypatch, tmp_path):
        runtime, dev = checkouts
        config = _make_env_config(cwd=str(tmp_path))
        result, env = _run(f"echo hi > {runtime}/new.py", config, monkeypatch, runtime, dev)
        assert result["status"] == "blocked"
        env.execute.assert_not_called()
