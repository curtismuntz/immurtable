"""Strict deployment manifests and local, offline NixOS closure plans."""

import dataclasses
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from immurtable.process import ProcessRunner
from immurtable.state import (
    DeploymentState,
    ManifestRoot,
    WorkspaceLock,
    WorkspacePaths,
    validate_dns_label,
)

_STORE_PATH = re.compile(r"/nix/store/[A-Za-z0-9][A-Za-z0-9+._?=-]*\Z")
_RESOURCE_ADDRESS = re.compile(
    r"proxmox_virtual_environment_vm\.[A-Za-z_][A-Za-z0-9_]*\Z"
)


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate deployment manifest field: {key}")
        result[key] = value
    return result


def _valid_store_path(value: object) -> str:
    if not isinstance(value, str) or _STORE_PATH.fullmatch(value) is None:
        raise ValueError(f"invalid Nix store path: {value!r}")
    return value


@dataclasses.dataclass(frozen=True)
class HostManifest:
    closure: str
    resource_address: str


@dataclasses.dataclass(frozen=True)
class DeploymentManifest:
    bootstrap_image: str
    terraform_config: str
    hosts: Mapping[str, HostManifest]

    @classmethod
    def load(cls, path: Path) -> "DeploymentManifest":
        """Loads the exact JSON schema produced by deployment-manifest."""
        try:
            data = json.loads(
                Path(path).read_text(encoding="utf-8"),
                object_pairs_hook=_unique_json_object,
            )
        except OSError as error:
            raise ValueError(f"cannot read deployment manifest: {path}") from error
        if not isinstance(data, dict) or set(data) != {
            "bootstrapImage",
            "terraformConfig",
            "hosts",
        }:
            raise ValueError("invalid deployment manifest fields")
        if not isinstance(data["hosts"], dict):
            # Manifest schema errors are reported as ValueError by the CLI.
            raise ValueError("deployment manifest hosts must be an object")  # noqa: TRY004
        hosts = {}
        for name, host in data["hosts"].items():
            validate_dns_label(name)
            if not isinstance(host, dict) or set(host) != {
                "closure",
                "resourceAddress",
            }:
                raise ValueError(f"invalid deployment manifest host: {name}")
            address = host["resourceAddress"]
            if (
                not isinstance(address, str)
                or _RESOURCE_ADDRESS.fullmatch(address) is None
            ):
                raise ValueError(f"invalid Terraform resource address: {address!r}")
            hosts[name] = HostManifest(_valid_store_path(host["closure"]), address)
        return cls(
            bootstrap_image=_valid_store_path(data["bootstrapImage"]),
            terraform_config=_valid_store_path(data["terraformConfig"]),
            hosts=hosts,
        )


@dataclasses.dataclass(frozen=True)
class NixPlanEntry:
    host: str
    status: Literal["unchanged", "changed", "initial", "removed"]
    diff: str | None = None


class NixClient:
    """Uses Nix to validate, realize a manifest, and diff local closures."""

    def __init__(
        self,
        process: ProcessRunner,
        paths: WorkspacePaths,
        engine_source: str | None = None,
        engine_nar_hash: str | None = None,
    ):
        self.process = process
        self.paths = paths
        self.engine_source = engine_source
        self.engine_nar_hash = engine_nar_hash

    def _input_override(self) -> list[str]:
        if self.engine_source is None:
            return []
        has_engine_input, locked_nar_hash = self._locked_engine()
        if not has_engine_input:
            return []
        if self.engine_nar_hash is not None and self.engine_nar_hash == locked_nar_hash:
            return []
        return ["--override-input", "immurtable", self.engine_source]

    def _locked_engine(self) -> tuple[bool, str | None]:
        try:
            lock = json.loads(
                (self.paths.flake_dir / "flake.lock").read_text(encoding="utf-8")
            )
            nodes = lock["nodes"]
            root_inputs = nodes["root"]["inputs"]
            if "immurtable" not in root_inputs:
                return False, None
            engine_node = root_inputs["immurtable"]
            nar_hash = nodes[engine_node]["locked"]["narHash"]
        except (KeyError, OSError, TypeError, json.JSONDecodeError):
            return True, None
        return True, nar_hash if isinstance(nar_hash, str) else None

    def _flake_ref(self) -> str:
        reference = f"git+{self.paths.git_root.as_uri()}"
        relative = self.paths.flake_dir.relative_to(self.paths.git_root)
        if relative == Path("."):
            return reference
        return f"{reference}?dir={quote(relative.as_posix(), safe='/')}"

    def _path_flake_ref(self, root: Path) -> str:
        reference = f"path:{quote(str(root), safe='/')}"
        relative = self.paths.flake_dir.relative_to(self.paths.git_root)
        if relative == Path("."):
            return reference
        return f"{reference}?dir={quote(relative.as_posix(), safe='/')}"

    def _git_object_format(self) -> str:
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.paths.git_root),
                    "rev-parse",
                    "--show-object-format",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError:
            return "sha1"
        return result.stdout.strip() if result.returncode == 0 else "sha1"

    def _copy_tracked_worktree(self, destination: Path) -> None:
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.paths.git_root),
                    "ls-files",
                    "--cached",
                    "--recurse-submodules",
                    "-z",
                ],
                check=False,
                capture_output=True,
            )
        except OSError as error:
            raise ValueError("cannot inspect deployment Git checkout") from error
        if result.returncode != 0:
            raise ValueError("cannot list tracked deployment files")

        root = self.paths.git_root.resolve()
        for encoded_path in result.stdout.split(b"\0"):
            if not encoded_path:
                continue
            relative = Path(os.fsdecode(encoded_path))
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"unsafe tracked deployment path: {relative}")
            source = root / relative
            try:
                mode = source.lstat().st_mode
            except FileNotFoundError:
                continue
            try:
                source.parent.resolve().relative_to(root)
            except ValueError as error:
                raise ValueError(
                    f"tracked deployment path escapes checkout: {relative}"
                ) from error
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if stat.S_ISLNK(mode):
                target.symlink_to(os.readlink(source))
            elif stat.S_ISREG(mode):
                shutil.copy2(source, target, follow_symlinks=False)
            else:
                raise ValueError(f"unsupported tracked deployment path: {relative}")

    @contextmanager
    def _deployment_flake_ref(self) -> Iterator[str]:
        if self._git_object_format() != "sha256":
            yield self._flake_ref()
            return
        with tempfile.TemporaryDirectory(prefix="immurtable-source-") as temporary:
            source = Path(temporary) / "source"
            source.mkdir()
            self._copy_tracked_worktree(source)
            yield self._path_flake_ref(source)

    def validate(self) -> str:
        """Builds lightweight checks and evaluates Terraform JSON."""
        with self._deployment_flake_ref() as flake:
            checks = (
                "inventory",
                "nixos-modules",
                "hosts-eval",
                "terraform",
                "bootstrap-eval",
                "public-module",
                "nix-format",
                "statix",
                "python-format",
                "python-lint",
                "python-tests",
                "secret-leakage",
            )
            self.process.run(
                ["nix", "build", *self._input_override(), "--no-link"]
                + [f"{flake}#checks.x86_64-linux.{name}" for name in checks],
                capture_output=False,
            )
            return self.process.run(
                [
                    "nix",
                    "eval",
                    *self._input_override(),
                    "--json",
                    f"{flake}#legacyPackages.x86_64-linux.terraformConfig",
                ]
            ).stdout

    @contextmanager
    def build_manifest(self, lock: WorkspaceLock) -> Iterator[DeploymentManifest]:
        """Roots the exact manifest and all its references until context exit.

        Requires the held workspace lock. Only the root-publishing Nix child
        inherits it, preventing a surviving child from overwriting a later run's
        root. Keep the context open through the last host's profile commit.
        """
        descriptor = lock.descriptor_for(self.paths.lock)
        root = ManifestRoot(self.paths.manifest_root)
        root.prepare()
        try:
            with self._deployment_flake_ref() as flake:
                output = self.process.run(
                    [
                        "nix",
                        "build",
                        *self._input_override(),
                        "--out-link",
                        str(root.path),
                        "--print-out-paths",
                        f"{flake}#deployment-manifest",
                    ],
                    pass_fds=(descriptor,),
                ).stdout.splitlines()
            if len(output) != 1 or not output[0].strip():
                raise ValueError("nix build did not return exactly one manifest path")
            yield DeploymentManifest.load(Path(output[0]))
        finally:
            root.clear()

    def diff_closures(self, old: str, new: str) -> str:
        """Returns a local store diff between exact closure paths."""
        return self.process.run(["nix", "store", "diff-closures", old, new]).stdout

    def plan(
        self, manifest: DeploymentManifest, state: DeploymentState
    ) -> tuple[NixPlanEntry, ...]:
        """Compares desired closures with local profiles without remote calls."""
        entries = []
        for host, desired in sorted(manifest.hosts.items()):
            current = state.current(host)
            if current is None:
                entries.append(NixPlanEntry(host, "initial"))
            elif current.closure == desired.closure:
                entries.append(NixPlanEntry(host, "unchanged"))
            else:
                entries.append(
                    NixPlanEntry(
                        host,
                        "changed",
                        self.diff_closures(current.closure, desired.closure),
                    )
                )
        entries.extend(
            NixPlanEntry(host, "removed")
            for host in sorted(set(state.list_hosts()) - set(manifest.hosts))
        )
        return tuple(entries)
