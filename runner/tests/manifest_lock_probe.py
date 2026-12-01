"""Bounded Linux subprocess probe for a surviving manifest-build writer."""

import ctypes
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

from immurtable.nix import NixClient
from immurtable.process import ProcessRunner
from immurtable.state import LockHeldError, WorkspaceLock, WorkspacePaths


def reap(pid):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        waited, status = os.waitpid(pid, os.WNOHANG)
        if waited:
            return status
        time.sleep(0.01)
    raise AssertionError("disposable process did not exit within ten seconds")


def probe(repo, old_repo, mode):
    # Keep orphan cleanup local to this disposable supervisor, not pytest/PID 1.
    assert ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0
    paths = WorkspacePaths.from_flake_dir(repo / "deployments/example")
    notify_read, notify_write = os.pipe()
    owner = os.fork()
    if owner == 0:
        os.close(notify_read)
        original_popen = subprocess.Popen

        def pause_nix(*args, **kwargs):
            argv = args[0] if args else kwargs["args"]
            if Path(argv[0]).name != "nix":
                return original_popen(*args, **kwargs)
            # No pipe reader remains after owner death; avoid a SIGPIPE on output.
            kwargs.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            child = original_popen(*args, **kwargs)
            os.kill(child.pid, signal.SIGSTOP)
            _, status = os.waitpid(child.pid, os.WUNTRACED)
            assert os.WIFSTOPPED(status), "Nix exited before the pause"
            os.write(notify_write, str(child.pid).encode())
            if mode == "interrupt":
                raise KeyboardInterrupt
            if mode == "exception":
                raise RuntimeError("failure after child creation")
            return child

        subprocess.Popen = pause_nix
        client = NixClient(ProcessRunner(), paths)
        client._flake_ref = lambda: f"git+{old_repo.as_uri()}?dir=deployments/example"
        try:
            with WorkspaceLock(paths.lock) as lock, client.build_manifest(lock):
                raise AssertionError("owner unexpectedly completed")
        except (KeyboardInterrupt, RuntimeError):
            os._exit(0)
        os._exit(3)

    os.close(notify_write)
    old_child = None
    owner_reaped = False
    child_reaped = False
    try:
        assert select.select([notify_read], [], [], 10)[0], "owner never started Nix"
        notification = os.read(notify_read, 100)
        assert notification, "owner failed before starting Nix"
        old_child = int(notification)
        assert not paths.manifest_root.is_symlink(), "Nix published before pause"
        if mode == "kill":
            os.kill(owner, signal.SIGKILL)
        status = reap(owner)
        owner_reaped = True
        assert (
            os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
            if mode == "kill"
            else os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
        )
        os.kill(old_child, 0)
        try:
            with WorkspaceLock(paths.lock):
                raise AssertionError("restart acquired lock while old Nix survived")
        except LockHeldError:
            pass
        os.kill(old_child, signal.SIGCONT)
        status = reap(old_child)
        child_reaped = True
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
        assert "old-manifest" in paths.manifest_root.readlink().name
        with (
            WorkspaceLock(paths.lock) as lock,
            NixClient(ProcessRunner(), paths).build_manifest(lock) as manifest,
        ):
            selected = paths.manifest_root.readlink()
            assert "new-manifest" in selected.name
            assert "new-image" in manifest.bootstrap_image
            roots = ProcessRunner().run(
                ["nix-store", "--query", "--roots", str(selected)]
            )
            assert str(paths.manifest_root) in roots.stdout
            assert paths.manifest_root.readlink() == selected
        assert not paths.manifest_root.is_symlink()
    finally:
        os.close(notify_read)
        for pid, reaped in [(owner, owner_reaped), (old_child, child_reaped)]:
            if pid is not None and not reaped:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                reap(pid)


if __name__ == "__main__":
    probe(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
