"""Trusted SSH access and activation of exact NixOS store closures."""

import ipaddress
import json
import os
import shlex
import stat
import subprocess
import time
import unicodedata
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import TypedDict

from immurtable.nix import _valid_store_path
from immurtable.process import CommandError, ProcessRunner
from immurtable.state import (
    StateError,
    WorkspacePaths,
    _atomic_json,
    _private_parent,
    _read_regular_text,
    _reject_symlink_parents,
    _sync_directory,
    validate_dns_label,
)


class DeploymentError(RuntimeError):
    """A deployment target or SSH readiness check is invalid."""


class _HostTrust(TypedDict):
    """One machine identity's trust and addresses reserved for cleanup."""

    trust: str
    targets: list[str]


def _host_key_alias(host: str) -> str:
    """Names a validated inventory identity independently of its DHCP address."""
    try:
        validate_dns_label(host)
    except ValueError as error:
        raise DeploymentError("invalid deployment host") from error
    return f"immurtable-host-{host}"


def _valid_target(target: str) -> str:
    """Returns a canonical IPv4 target suitable for SSH and known-host keys."""
    try:
        address = ipaddress.ip_address(target)
    except (TypeError, ValueError) as error:
        raise DeploymentError("invalid deployment target") from error
    if not isinstance(target, str) or address.version != 4 or str(address) != target:
        raise DeploymentError("invalid deployment target")
    return target


def _ensure_known_hosts(path: Path, *, require_file: bool = False) -> None:
    """Prepares a private regular known-hosts file without following symlinks."""
    try:
        _private_parent(path)
        flags = os.O_RDWR | os.O_NOFOLLOW
        if not require_file:
            flags |= os.O_CREAT
        descriptor = os.open(path, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise DeploymentError("known-hosts file is not regular")
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
    except FileNotFoundError as error:
        raise DeploymentError("accepted known-hosts file is missing") from error
    except OSError as error:
        raise DeploymentError("cannot prepare known-hosts file") from error


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise DeploymentError("duplicate host-target registry field")
        result[key] = value
    return result


def _read_targets(path: Path) -> dict[str, _HostTrust]:
    """Loads only a private, exact-schema host-to-target registry."""
    try:
        _reject_symlink_parents(path)
        try:
            parent_mode = path.parent.lstat().st_mode
        except FileNotFoundError:
            return {}
        if not stat.S_ISDIR(parent_mode) or stat.S_IMODE(parent_mode) != 0o700:
            raise DeploymentError("host-target registry directory is not private")
        try:
            file_mode = path.lstat().st_mode
        except FileNotFoundError:
            return {}
        if not stat.S_ISREG(file_mode) or stat.S_IMODE(file_mode) != 0o600:
            raise DeploymentError("host-target registry file is not private")
        data = json.loads(_read_regular_text(path), object_pairs_hook=_unique_object)
        if not isinstance(data, dict) or set(data) != {"version", "hosts"}:
            raise DeploymentError("invalid host-target registry schema")
        if type(data["version"]) is not int or data["version"] != 3:
            raise DeploymentError("unsupported host-target registry version")
        hosts = data["hosts"]
        if not isinstance(hosts, dict):
            raise DeploymentError("invalid host-target registry hosts")
        for host, record in hosts.items():
            validate_dns_label(host)
            if not isinstance(record, dict) or set(record) != {"trust", "targets"}:
                raise DeploymentError("invalid host trust record")
            trust = record["trust"]
            if not isinstance(trust, str) or trust not in (
                "new",
                "attempted",
                "trusted",
            ):
                raise DeploymentError("invalid host trust state")
            targets = record["targets"]
            if not isinstance(targets, list) or not targets:
                raise DeploymentError("invalid host-target registry targets")
            for target in targets:
                _valid_target(target)
            if len(set(targets)) != len(targets):
                raise DeploymentError("duplicate host target")
        return hosts
    except (OSError, StateError, ValueError, json.JSONDecodeError) as error:
        raise DeploymentError("cannot read host-target registry") from error


def _write_targets(path: Path, hosts: dict[str, _HostTrust]) -> None:
    try:
        _atomic_json(path, {"version": 3, "hosts": hosts})
    except (OSError, StateError) as error:
        raise DeploymentError("cannot publish host-target registry") from error


def _require_unshared(
    hosts: dict[str, _HostTrust], host: str, targets: set[str]
) -> None:
    """Rejects any address also recorded for another host."""
    other_targets = {
        target
        for other_host, record in hosts.items()
        if other_host != host
        for target in record["targets"]
    }
    overlap = targets & other_targets
    if overlap:
        raise DeploymentError(f"SSH target {min(overlap)} is recorded for another host")


def _sync_known_hosts(path: Path, *, require_file: bool = False) -> None:
    """Makes the final known-hosts file and its directory durable."""
    try:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if require_file:
                raise DeploymentError("accepted known-hosts file is missing")
            descriptor = None
        if descriptor is not None:
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise DeploymentError("known-hosts file is not regular")
                os.fchmod(descriptor, 0o600)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        _sync_directory(path.parent)
    except OSError as error:
        raise DeploymentError("cannot sync known-hosts removal") from error


def _has_host_key(path: Path, identity: str) -> bool:
    """Checks an exact identity using OpenSSH's known-hosts parser."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    _ensure_known_hosts(path, require_file=True)
    try:
        result = subprocess.run(
            ["ssh-keygen", "-F", identity, "-f", str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DeploymentError("cannot inspect accepted SSH key") from error
    if result.returncode not in (0, 1):
        raise DeploymentError("cannot inspect accepted SSH key")
    return result.returncode == 0


def ssh_options(
    known_hosts: Path, host: str, *, accept_new: bool = False
) -> tuple[str, ...]:
    """Returns the common, noninteractive SSH trust policy."""
    alias = _host_key_alias(host)
    filename = str(known_hosts)
    if any(unicodedata.category(character) == "Cc" for character in filename):
        raise DeploymentError("known-hosts path contains a control character")
    if "${" in filename:
        raise DeploymentError("known-hosts path contains an SSH expansion")
    quoted_filename = (
        filename.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    )
    return (
        "-o",
        f'UserKnownHostsFile="{quoted_filename}"',
        "-o",
        f"HostKeyAlias={alias}",
        "-o",
        "CheckHostIP=no",
        "-o",
        f"StrictHostKeyChecking={'accept-new' if accept_new else 'yes'}",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
    )


class KnownHosts:
    """Persists managed host trust and durably cleans owned SSH keys."""

    def __init__(self, process: ProcessRunner, paths: WorkspacePaths):
        self.process = process
        self.paths = paths

    def remove(self, target: str, *, require_file: bool = False) -> None:
        """Removes an IP entry without resetting any managed host's trust."""
        target = _valid_target(target)
        self._remove_key(target, require_file=require_file)

    def _remove_key(self, identity: str, *, require_file: bool = False) -> None:
        _ensure_known_hosts(self.paths.known_hosts, require_file=require_file)
        self.process.run(
            ["ssh-keygen", "-f", str(self.paths.known_hosts), "-R", identity]
        )
        _sync_known_hosts(self.paths.known_hosts, require_file=require_file)

    def remember(self, host: str, target: str) -> None:
        """Durably records a target before SSH may accept its key."""
        try:
            validate_dns_label(host)
        except ValueError as error:
            raise DeploymentError("invalid deployment host") from error
        target = _valid_target(target)
        try:
            _private_parent(self.paths.known_host_targets)
        except (OSError, StateError) as error:
            raise DeploymentError("cannot prepare host-target registry") from error
        hosts = _read_targets(self.paths.known_host_targets)
        _require_unshared(hosts, host, {target})
        # Only a new host identity gets first-use authorization. DHCP changes
        # extend its cleanup history without resetting trust.
        record = hosts.setdefault(host, {"trust": "new", "targets": []})
        record["targets"] = sorted(set(record["targets"]) | {target})
        _write_targets(self.paths.known_host_targets, hosts)

    def begin_trust_attempt(self, host: str, target: str) -> bool:
        """Consumes first-use authorization before an SSH connection."""
        try:
            validate_dns_label(host)
        except ValueError as error:
            raise DeploymentError("invalid deployment host") from error
        target = _valid_target(target)
        hosts = _read_targets(self.paths.known_host_targets)
        record = hosts.get(host)
        if record is None or target not in record["targets"]:
            raise DeploymentError("SSH target was not remembered")
        _require_unshared(hosts, host, {target})
        if record["trust"] != "new":
            return False
        record["trust"] = "attempted"
        _write_targets(self.paths.known_host_targets, hosts)
        return True

    def commit_accepted_trust(self, host: str, target: str) -> None:
        """Persists an accepted key before marking it trusted."""
        try:
            validate_dns_label(host)
        except ValueError as error:
            raise DeploymentError("invalid deployment host") from error
        target = _valid_target(target)
        hosts = _read_targets(self.paths.known_host_targets)
        record = hosts.get(host)
        if (
            record is None
            or target not in record["targets"]
            or record["trust"] not in ("attempted", "trusted")
        ):
            raise DeploymentError("SSH trust attempt is not recorded")
        _require_unshared(hosts, host, {target})
        if not _has_host_key(self.paths.known_hosts, _host_key_alias(host)):
            raise DeploymentError("accepted SSH key is missing")
        _sync_known_hosts(self.paths.known_hosts, require_file=True)
        if record["trust"] != "trusted":
            record["trust"] = "trusted"
            _write_targets(self.paths.known_host_targets, hosts)

    def finalize_failed_trust_attempt(
        self, host: str, target: str, *, accept_new_authorized: bool
    ) -> None:
        """Resolves a failed live attempt without reopening crash uncertainty."""
        if type(accept_new_authorized) is not bool:
            raise DeploymentError("invalid SSH trust authorization")
        try:
            validate_dns_label(host)
        except ValueError as error:
            raise DeploymentError("invalid deployment host") from error
        target = _valid_target(target)
        hosts = _read_targets(self.paths.known_host_targets)
        record = hosts.get(host)
        if record is None or target not in record["targets"]:
            raise DeploymentError("SSH target was not remembered")
        _require_unshared(hosts, host, {target})
        if _has_host_key(self.paths.known_hosts, _host_key_alias(host)):
            self.commit_accepted_trust(host, target)
        elif record["trust"] == "attempted" and accept_new_authorized:
            record["trust"] = "new"
            _write_targets(self.paths.known_host_targets, hosts)

    def remove_host(self, host: str, additional_targets: Iterable[str] = ()) -> None:
        """Removes all known keys before clearing a host's cleanup intent."""
        try:
            validate_dns_label(host)
        except ValueError as error:
            raise DeploymentError("invalid deployment host") from error
        fallback = {_valid_target(target) for target in additional_targets}
        hosts = _read_targets(self.paths.known_host_targets)
        record = hosts.get(host)
        targets = sorted(set(record["targets"] if record else ()) | fallback)
        _require_unshared(hosts, host, set(targets))
        for target in targets:
            self.remove(target)
        if record is not None or self.paths.known_hosts.exists():
            self._remove_key(_host_key_alias(host))
        if host in hosts:
            del hosts[host]
            _write_targets(self.paths.known_host_targets, hosts)

    def retain(self, host: str, target: str) -> None:
        """Durably keeps one successful target after removing obsolete keys."""
        try:
            validate_dns_label(host)
        except ValueError as error:
            raise DeploymentError("invalid deployment host") from error
        target = _valid_target(target)
        try:
            _private_parent(self.paths.known_host_targets)
        except (OSError, StateError) as error:
            raise DeploymentError("cannot prepare host-target registry") from error
        hosts = _read_targets(self.paths.known_host_targets)
        record = hosts.get(host, {"trust": "new", "targets": []})
        previous = set(record["targets"])
        _require_unshared(hosts, host, previous | {target})
        _sync_known_hosts(self.paths.known_hosts, require_file=True)
        record["targets"] = sorted(previous | {target})
        hosts[host] = record
        obsolete = sorted(previous - {target})
        if obsolete or target not in previous:
            _write_targets(self.paths.known_host_targets, hosts)
        for address in obsolete:
            self.remove(address, require_file=True)
        _sync_known_hosts(self.paths.known_hosts, require_file=True)
        record["targets"] = [target]
        _write_targets(self.paths.known_host_targets, hosts)


class SshWaiter:
    """Waits up to five minutes for noninteractive SSH availability."""

    def __init__(self, process: ProcessRunner, paths: WorkspacePaths):
        self.process = process
        self.paths = paths

    def wait(self, host: str, target: str, *, accept_new: bool = False) -> None:
        target = _valid_target(target)
        if type(accept_new) is not bool:
            raise DeploymentError("invalid SSH trust authorization")
        options = ssh_options(self.paths.known_hosts, host, accept_new=accept_new)
        _ensure_known_hosts(self.paths.known_hosts)
        deadline = time.monotonic() + 300
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                self.process.run(
                    [
                        "ssh",
                        *options,
                        f"immurtable@{target}",
                        "true",
                    ],
                    capture_output=True,
                    timeout=min(5, remaining),
                )
            except CommandError:
                pass
            else:
                if time.monotonic() < deadline:
                    return
                break
            if (remaining := deadline - time.monotonic()) > 0:
                time.sleep(min(5, remaining))
        raise DeploymentError(f"SSH target {target} was not ready within 300 seconds")


class NixosDeployer:
    """Stages and verifies the exact closure after a full host reboot."""

    def __init__(self, process: ProcessRunner, paths: WorkspacePaths):
        self.process = process
        self.paths = paths

    def deploy(self, host: str, closure: str, target: str) -> None:
        try:
            validate_dns_label(host)
            _valid_store_path(closure)
        except ValueError as error:
            raise DeploymentError("invalid host or closure") from error
        target = _valid_target(target)
        options = ssh_options(self.paths.known_hosts, host)
        _ensure_known_hosts(self.paths.known_hosts)

        def remote(command: str, *, timeout: float = 10) -> str:
            return self.process.run(
                ["ssh", *options, f"immurtable@{target}", command],
                capture_output=True,
                timeout=timeout,
            ).stdout.strip()

        def valid_boot_id(value: str) -> bool:
            try:
                return str(uuid.UUID(value)) == value
            except (ValueError, AttributeError):
                return False

        try:
            previous_boot_id = remote("cat /proc/sys/kernel/random/boot_id")
        except CommandError as error:
            raise DeploymentError(f"cannot read boot ID from {host}") from error
        if not valid_boot_id(previous_boot_id):
            raise DeploymentError(f"invalid pre-reboot boot ID from {host}")

        self.process.run(
            [
                "nixos-rebuild",
                "boot",
                "--store-path",
                closure,
                "--no-reexec",
                "--target-host",
                f"immurtable@{target}",
                "--sudo",
            ],
            env={"NIX_SSHOPTS": shlex.join(options)},
            capture_output=False,
        )
        try:
            remote("sudo systemctl reboot --no-block")
        except CommandError:
            # SSH can disconnect as systemd begins shutdown. The boot ID is
            # the authoritative result of this request.
            pass

        deadline = time.monotonic() + 300
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                boot_id = remote(
                    "cat /proc/sys/kernel/random/boot_id", timeout=min(5, remaining)
                )
            except CommandError:
                pass
            else:
                if (
                    valid_boot_id(boot_id)
                    and boot_id != previous_boot_id
                    and time.monotonic() < deadline
                ):
                    break
            if (remaining := deadline - time.monotonic()) > 0:
                time.sleep(min(5, remaining))
        else:
            raise DeploymentError(f"{host} reboot was not verified within 300 seconds")

        try:
            current_system = remote("readlink /run/current-system")
            runtime_hostname = remote("hostname")
        except CommandError as error:
            raise DeploymentError(
                f"cannot verify post-reboot system on {host}"
            ) from error
        if current_system != closure:
            raise DeploymentError(
                f"post-reboot system mismatch on {host}: expected {closure}, got {current_system}"
            )
        if runtime_hostname != host:
            raise DeploymentError(
                f"post-reboot hostname mismatch on {host}: expected {host}, got {runtime_hostname}"
            )
