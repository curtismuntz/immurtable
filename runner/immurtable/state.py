"""Atomic local state for Immurtable deployments."""

import dataclasses
import fcntl
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any, Self

from immurtable.models import DeploymentRecord, PlanChanges
from immurtable.process import ProcessRunner

DNS_LABEL = re.compile(r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$")


class StateError(RuntimeError):
    """Persisted workspace state is invalid."""


class LockHeldError(RuntimeError):
    """Another workflow owns the workspace lock."""


def validate_dns_label(value: str) -> str:
    """Returns a safe host name or rejects it before path construction."""
    if (
        not isinstance(value, str)
        or len(value) > 63
        or DNS_LABEL.fullmatch(value) is None
    ):
        raise ValueError(f"invalid DNS label: {value!r}")
    return value


def _private_parent(path: Path) -> None:
    """Creates workspace-owned parent directories with private permissions."""
    _reject_symlink_parents(path)
    directories = list(reversed(path.parents))
    managed_start = next(
        (
            index
            for index, directory in enumerate(directories)
            if directory.name == ".state"
        ),
        len(directories) - 1,
    )
    if managed_start == len(directories) - 1:
        while managed_start > 0 and not directories[managed_start - 1].exists():
            managed_start -= 1
    for directory in directories[managed_start:]:
        if not directory.exists():
            directory.mkdir(mode=0o700)
        elif not directory.is_dir():
            raise StateError(f"state directory is not a directory: {directory}")
        _sync_directory(directory.parent)


def _reject_symlink_parents(path: Path) -> None:
    for parent in path.parents:
        if parent.is_symlink():
            raise StateError(f"state directory cannot be a symlink: {parent}")


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _read_regular_text(path: Path, *, missing_ok: bool = False) -> str | None:
    """Reads a regular state file without following a leaf symlink."""
    _reject_symlink_parents(path)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as error:
        if missing_ok:
            return None
        raise StateError(f"missing state file: {path}") from error
    if not stat.S_ISREG(mode):
        raise StateError(f"state file is not regular: {path}")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "r", encoding="utf-8") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise StateError(f"state file is not regular: {path}")
            return source.read()
    except (OSError, UnicodeError) as error:
        raise StateError(f"cannot read state file: {path}") from error


def _atomic_json(path: Path, value: object) -> None:
    """Replaces one JSON file after a complete, private temporary write."""
    _private_parent(path)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(value, output, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


@dataclasses.dataclass(frozen=True)
class WorkspacePaths:
    """Mutable paths confined to the repository's Immurtable state directory."""

    git_root: Path
    state: Path
    opentofu: Path
    profiles: Path
    known_hosts: Path
    journal: Path
    lock: Path

    @property
    def flake_dir(self) -> Path:
        """Returns the flake directory containing this workspace state."""
        return self.state.parent

    @property
    def known_host_targets(self) -> Path:
        """Returns the private registry beside the SSH known-hosts file."""
        return self.known_hosts.with_name("host-targets.json")

    @property
    def manifest_root(self) -> Path:
        """Returns the single replaceable root for the active deployment run."""
        return self.state / "deployment-manifest"

    @classmethod
    def from_flake_dir(cls, flake_dir: Path) -> "WorkspacePaths":
        """Builds paths for one deployment flake inside a Git checkout."""
        flake_dir = Path(flake_dir).resolve()
        if not (flake_dir / "flake.nix").is_file():
            raise ValueError(f"not an Immurtable deployment flake: {flake_dir}")
        git_root = next(
            (
                candidate
                for candidate in (flake_dir, *flake_dir.parents)
                if (candidate / ".git").exists()
            ),
            None,
        )
        if git_root is None:
            raise ValueError(
                f"Immurtable deployment flake is not in a Git checkout: {flake_dir}"
            )
        state = flake_dir / ".state"
        _reject_symlink_parents(state / "workspace")
        return cls(
            git_root=git_root,
            state=state,
            opentofu=state / "opentofu",
            profiles=state / "nixos/profiles",
            known_hosts=state / "ssh/known_hosts",
            journal=state / "apply-journal.json",
            lock=state / "workflow.lock",
        )


class ManifestRoot:
    """Prepares and durably releases the workspace's Nix build out-link.

    The caller holds the workspace lock. Nix creates/replaces the actual root
    during its build, including a stale symlink left by a killed predecessor.
    """

    def __init__(self, path: Path):
        self.path = Path(path).absolute()

    def _present(self) -> bool:
        _reject_symlink_parents(self.path)
        try:
            mode = self.path.lstat().st_mode
        except FileNotFoundError:
            return False
        if not stat.S_ISLNK(mode):
            raise StateError(f"manifest root is not a symlink: {self.path}")
        return True

    def prepare(self) -> None:
        """Creates private parents and refuses to overwrite foreign leaves."""
        _private_parent(self.path)
        self._present()

    def clear(self) -> None:
        """Unlinks only this root, syncing even a retry after a prior unlink."""
        if self._present():
            self.path.unlink()
        if self.path.parent.is_dir():
            _sync_directory(self.path.parent)


class NixStoreRoots:
    """Adds versioned roots through the shared subprocess boundary."""

    def __init__(self, runner: ProcessRunner | None = None):
        self.runner = runner or ProcessRunner()

    def add(self, closure: str, root: Path) -> None:
        self.runner.run(
            ["nix-store", "--realise", closure, "--add-root", str(root.absolute())]
        )


class DeploymentState:
    """Versioned GC roots whose current selector is the final commit point."""

    def __init__(
        self, paths: WorkspacePaths | Path, roots: NixStoreRoots | None = None
    ):
        self.profiles = (
            paths.profiles
            if isinstance(paths, WorkspacePaths)
            else Path(paths) / "profiles"
        )
        self.roots = roots or NixStoreRoots()

    def register_existing_roots(self) -> None:
        """Restores persistent GC registrations at the workspace's current path.

        The caller holds the workspace lock. Nix's external auto-root links use
        absolute paths, so moving a workspace requires registering every retained
        generation again, including unselected or partially committed ones.
        Only filenames and symlink targets are inspected; JSON is not needed.
        """
        _reject_symlink_parents(self.profiles / "generation")
        if not self.profiles.exists():
            return
        for root in sorted(self.profiles.iterdir()):
            match = re.fullmatch(r"\.(.+)-[1-9]\d*-link", root.name)
            if (
                match is None
                or len(match.group(1)) > 63
                or DNS_LABEL.fullmatch(match.group(1)) is None
            ):
                continue
            if not root.is_symlink():
                raise StateError(f"generation root is not a symlink: {root}")
            closure = os.readlink(root)
            if Path(closure).parent != Path("/nix/store") or closure.endswith(".drv"):
                raise StateError(f"generation root is not a store output: {root}")
            # Nix replaces the existing symlink and registers its absolute path;
            # never unlink the retained root before asking Nix to protect it.
            self.roots.add(closure, root)
            _sync_directory(self.profiles)

    def _next_generation(self, host: str) -> int:
        if not self.profiles.exists():
            return 1
        pattern = re.compile(rf"^\.{re.escape(host)}-(\d+)(?:-link|\.json)$")
        generations = (
            int(match.group(1))
            for path in self.profiles.iterdir()
            if (match := pattern.fullmatch(path.name)) is not None
        )
        return max(generations, default=0) + 1

    def current(self, host: str) -> DeploymentRecord | None:
        validate_dns_label(host)
        selector = self.profiles / host
        _reject_symlink_parents(selector)
        if not selector.is_symlink():
            if selector.exists():
                raise StateError(f"current selector is not a symlink: {selector}")
            return None
        root_name = os.readlink(selector)
        match = re.fullmatch(rf"\.{re.escape(host)}-([1-9]\d*)-link", root_name)
        if match is None:
            raise StateError(f"invalid current selector: {selector}")
        root = self.profiles / root_name
        metadata = self.profiles / f".{host}-{match.group(1)}.json"
        if not root.is_symlink():
            raise StateError(f"missing generation root: {root}")
        try:
            data = json.loads(_read_regular_text(metadata))
        except (StateError, json.JSONDecodeError) as error:
            raise StateError(f"invalid deployment metadata: {metadata}") from error
        if (
            not isinstance(data, dict)
            or set(data) != {"closure", "target"}
            or not isinstance(data["closure"], str)
            or not isinstance(data["target"], str)
        ):
            raise StateError(f"invalid deployment metadata: {metadata}")
        if os.readlink(root) != data["closure"]:
            raise StateError(f"generation root disagrees with metadata: {root}")
        return DeploymentRecord(data["closure"], data["target"])

    def advance(self, host: str, closure: str, target: str) -> None:
        validate_dns_label(host)
        _private_parent(self.profiles / "generation")
        generation = self._next_generation(host)
        root = self.profiles / f".{host}-{generation}-link"
        metadata = self.profiles / f".{host}-{generation}.json"
        self.roots.add(closure, root)
        _sync_directory(self.profiles)
        _atomic_json(metadata, {"closure": closure, "target": target})
        temporary = self.profiles / f".{host}.current.tmp"
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(root.name)
        os.replace(temporary, self.profiles / host)
        _sync_directory(self.profiles)

    def invalidate(self, host: str) -> None:
        validate_dns_label(host)
        _reject_symlink_parents(self.profiles / host)
        try:
            (self.profiles / host).unlink()
        except FileNotFoundError:
            if self.profiles.is_dir():
                _sync_directory(self.profiles)
            return
        _sync_directory(self.profiles)

    def remove(self, host: str) -> None:
        validate_dns_label(host)
        self.invalidate(host)
        if not self.profiles.exists():
            return
        pattern = re.compile(rf"^\.{re.escape(host)}-[1-9]\d*(?:-link|\.json)$")
        removed = False
        for path in self.profiles.iterdir():
            if pattern.fullmatch(path.name):
                path.unlink()
                removed = True
        if removed:
            _sync_directory(self.profiles)

    def list_hosts(self) -> tuple[str, ...]:
        _reject_symlink_parents(self.profiles / "selector")
        if not self.profiles.exists():
            return ()
        hosts = (
            path.name
            for path in self.profiles.iterdir()
            if path.is_symlink()
            and DNS_LABEL.fullmatch(path.name)
            and re.fullmatch(
                rf"\.{re.escape(path.name)}-[1-9]\d*-link", os.readlink(path)
            )
        )
        return tuple(sorted(hosts))


class WorkspaceLock:
    """A nonblocking, process-wide advisory lock for one workspace."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._file: Any = None

    def __enter__(self) -> Self:
        if self._file is not None:
            raise LockHeldError(f"workflow lock is already held: {self.path}")
        _private_parent(self.path)
        if self.path.is_symlink():
            raise StateError(f"workflow lock cannot be a symlink: {self.path}")
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        lock_file = os.fdopen(descriptor, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            lock_file.close()
            raise LockHeldError(f"workflow lock is held: {self.path}") from error
        except BaseException:
            lock_file.close()
            raise
        self._file = lock_file
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        if self._file is not None:
            # An explicit LOCK_UN would unlock the shared open-file description
            # even if an orphaned Nix build still holds its inherited descriptor.
            self._file.close()
            self._file = None

    def descriptor_for(self, path: Path) -> int:
        """Returns the held descriptor only for this workspace's current lock.

        Passing it explicitly to the manifest publisher extends the flock until
        that child exits, even if its Python owner is interrupted or killed.
        """
        path = Path(path).absolute()
        if self._file is None or self._file.closed or self.path.absolute() != path:
            raise StateError(f"workspace lock is not held for: {path}")
        _reject_symlink_parents(path)
        held = os.fstat(self._file.fileno())
        current = path.lstat()
        if not stat.S_ISREG(current.st_mode) or (held.st_dev, held.st_ino) != (
            current.st_dev,
            current.st_ino,
        ):
            raise StateError(f"workspace lock file changed: {path}")
        return self._file.fileno()


class ApplyJournal:
    """A pending infrastructure plan persisted before apply."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> PlanChanges | None:
        try:
            contents = _read_regular_text(self.path, missing_ok=True)
            if contents is None:
                return None
            data = json.loads(contents)
        except json.JSONDecodeError as error:
            raise StateError(f"invalid apply journal: {self.path}") from error
        fields = {field.name for field in dataclasses.fields(PlanChanges)}
        if not isinstance(data, dict) or set(data) != fields:
            raise StateError(f"invalid apply journal: {self.path}")
        try:
            for field in fields:
                if not isinstance(data[field], list) or not all(
                    isinstance(host, str) for host in data[field]
                ):
                    raise ValueError("journal hosts must be string lists")
                for host in data[field]:
                    validate_dns_label(host)
        except ValueError as error:
            raise StateError(f"invalid apply journal: {self.path}") from error
        return PlanChanges(**{field: frozenset(data[field]) for field in fields})

    def save(self, changes: PlanChanges) -> None:
        data = {
            field.name: sorted(getattr(changes, field.name))
            for field in dataclasses.fields(PlanChanges)
        }
        for hosts in data.values():
            for host in hosts:
                validate_dns_label(host)
        _atomic_json(self.path, data)

    def clear(self) -> None:
        _reject_symlink_parents(self.path)
        try:
            self.path.unlink()
        except FileNotFoundError:
            if self.path.parent.is_dir():
                _sync_directory(self.path.parent)
            return
        _sync_directory(self.path.parent)
