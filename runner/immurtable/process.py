"""Checked subprocess boundary for external deployment commands."""

import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path


class CommandError(RuntimeError):
    """An external command failed."""


class ProcessRunner:
    """Runs an argv sequence with checked exit status and text output."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        capture_output: bool = True,
        timeout: float | None = None,
        pass_fds: tuple[int, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        """Runs a checked command, inheriting only explicitly selected extra FDs."""
        if not argv:
            raise ValueError("command argv cannot be empty")
        if (
            not isinstance(pass_fds, tuple)
            or any(type(fd) is not int or fd < 3 for fd in pass_fds)
            or len(set(pass_fds)) != len(pass_fds)
        ):
            raise ValueError(
                "pass_fds must contain distinct open descriptors above stderr"
            )
        try:
            for descriptor in pass_fds:
                os.fstat(descriptor)
        except OSError:
            raise ValueError("pass_fds contains a closed descriptor") from None
        process_env = os.environ.copy()
        if env is not None:
            process_env.update(env)
        try:
            return subprocess.run(
                list(argv),
                cwd=cwd,
                env=process_env,
                text=True,
                capture_output=capture_output,
                check=True,
                shell=False,
                timeout=timeout,
                close_fds=True,
                pass_fds=pass_fds,
            )
        except subprocess.TimeoutExpired:
            pass
        except subprocess.CalledProcessError as error:
            raise CommandError(
                f"{argv[0]} exited with status {error.returncode}"
            ) from error
        except OSError as error:
            raise CommandError(f"could not run {argv[0]}: {error.strerror}") from error
        # Raise outside the handler so captured output is absent from the error chain.
        raise CommandError(f"{argv[0]} timed out")
