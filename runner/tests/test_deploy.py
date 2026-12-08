"""SSH trust and exact-closure deployment boundary tests."""

import json
import os
import shlex
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from immurtable.deploy import DeploymentError, KnownHosts, NixosDeployer, SshWaiter
from immurtable.process import CommandError, ProcessRunner
from immurtable.state import WorkspacePaths


class RecordingProcess:
    """Records commands at the external process boundary."""

    def __init__(self, failures=0, failure_message="ssh exited with status 255"):
        self.calls = []
        self.failures = failures
        self.failure_message = failure_message

    def run(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if len(self.calls) <= self.failures:
            raise CommandError(self.failure_message)
        return SimpleNamespace(stdout="")


OLD_BOOT_ID = "11111111-1111-4111-8111-111111111111"
NEW_BOOT_ID = "22222222-2222-4222-8222-222222222222"


class RebootProcess(RecordingProcess):
    """Models one reboot and the remote observations made by the deployer."""

    def __init__(
        self,
        *,
        boot_ids=(OLD_BOOT_ID, NEW_BOOT_ID),
        system=None,
        hostname="runner-01",
        reboot_error=False,
        poll_failures=0,
    ):
        super().__init__()
        self.boot_ids = iter(boot_ids)
        self.system = system or "/nix/store/desired-system"
        self.hostname = hostname
        self.reboot_error = reboot_error
        self.poll_failures = poll_failures
        self.reboot_requested = False

    def run(self, argv, **kwargs):
        result = super().run(argv, **kwargs)
        if argv[0] != "ssh":
            return result
        command = argv[-1]
        if command == "cat /proc/sys/kernel/random/boot_id":
            if self.reboot_requested and self.poll_failures:
                self.poll_failures -= 1
                raise CommandError("SSH unavailable during reboot")
            return SimpleNamespace(stdout=next(self.boot_ids) + "\n")
        if command == "sudo systemctl reboot --no-block":
            self.reboot_requested = True
            if self.reboot_error:
                raise CommandError("SSH disconnected during reboot")
            return result
        if command == "readlink /run/current-system":
            return SimpleNamespace(stdout=self.system + "\n")
        if command == "hostname":
            return SimpleNamespace(stdout=self.hostname + "\n")
        raise AssertionError(f"unexpected remote command: {command}")


@pytest.fixture
def paths(tmp_path):
    (tmp_path / ".git").mkdir()
    flake_dir = tmp_path / "deployments/example"
    flake_dir.mkdir(parents=True)
    (flake_dir / "flake.nix").write_text("{}\n", encoding="utf-8")
    return WorkspacePaths.from_flake_dir(tmp_path / "deployments/example")


@pytest.fixture
def fake_deploy_clock(monkeypatch):
    elapsed = [0]
    monkeypatch.setattr(
        "immurtable.deploy.time",
        SimpleNamespace(
            monotonic=lambda: elapsed[0],
            sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
        ),
    )
    return elapsed


def target_registry(paths):
    """Projects target ownership while requiring the strict trust schema."""
    data = json.loads(paths.known_host_targets.read_text())
    assert data["version"] == 3
    return {
        "hosts": {
            host: sorted(record["targets"]) for host, record in data["hosts"].items()
        }
    }


def test_deploy_stages_reboots_and_verifies_exact_system_and_hostname(
    paths, fake_deploy_clock
):
    process = RebootProcess(boot_ids=(OLD_BOOT_ID, OLD_BOOT_ID, NEW_BOOT_ID))

    NixosDeployer(process, paths).deploy(
        "runner-01", "/nix/store/desired-system", "192.168.10.42"
    )

    assert [argv[-1] if argv[0] == "ssh" else argv[1] for argv, _ in process.calls] == [
        "cat /proc/sys/kernel/random/boot_id",
        "boot",
        "sudo systemctl reboot --no-block",
        "cat /proc/sys/kernel/random/boot_id",
        "cat /proc/sys/kernel/random/boot_id",
        "readlink /run/current-system",
        "hostname",
    ]
    rebuild, rebuild_kwargs = process.calls[1]
    assert rebuild == [
        "nixos-rebuild",
        "boot",
        "--store-path",
        "/nix/store/desired-system",
        "--no-reexec",
        "--target-host",
        "immurtable@192.168.10.42",
        "--sudo",
    ]
    options = shlex.split(rebuild_kwargs["env"]["NIX_SSHOPTS"])
    for argv, kwargs in process.calls:
        if argv[0] == "ssh":
            assert argv[1:-2] == options
            assert argv[-2] == "immurtable@192.168.10.42"
            assert kwargs["capture_output"] is True
    assert "StrictHostKeyChecking=yes" in options
    assert f'UserKnownHostsFile="{paths.known_hosts}"' in options
    assert "HostKeyAlias=immurtable-host-runner-01" in options
    assert stat.S_IMODE(paths.known_hosts.stat().st_mode) == 0o600
    assert fake_deploy_clock == [5]


def test_deploy_rejects_invalid_pre_reboot_boot_id_before_staging(paths):
    process = RebootProcess(boot_ids=("not-a-boot-id",))

    with pytest.raises(DeploymentError, match="boot ID"):
        NixosDeployer(process, paths).deploy(
            "runner-01", "/nix/store/desired-system", "192.0.2.42"
        )

    assert [argv[0] for argv, _ in process.calls] == ["ssh"]


@pytest.mark.parametrize("reported_boot_id", [OLD_BOOT_ID, "not-a-boot-id"])
def test_deploy_times_out_if_only_old_or_invalid_boot_ids_are_seen(
    paths, fake_deploy_clock, reported_boot_id
):
    process = RebootProcess(
        boot_ids=(OLD_BOOT_ID, *(reported_boot_id for _ in range(100)))
    )

    with pytest.raises(DeploymentError, match="reboot.*300 seconds"):
        NixosDeployer(process, paths).deploy(
            "runner-01", "/nix/store/desired-system", "192.0.2.42"
        )

    assert not any(
        argv[-1] == "readlink /run/current-system" for argv, _ in process.calls
    )
    assert fake_deploy_clock == [300]


def test_deploy_retries_failed_boot_id_poll_with_secure_ssh_options(
    paths, fake_deploy_clock
):
    process = RebootProcess(poll_failures=1)

    NixosDeployer(process, paths).deploy(
        "runner-01", "/nix/store/desired-system", "192.0.2.42"
    )

    assert [argv[-1] for argv, _ in process.calls if argv[0] == "ssh"] == [
        "cat /proc/sys/kernel/random/boot_id",
        "sudo systemctl reboot --no-block",
        "cat /proc/sys/kernel/random/boot_id",
        "cat /proc/sys/kernel/random/boot_id",
        "readlink /run/current-system",
        "hostname",
    ]
    options = shlex.split(process.calls[1][1]["env"]["NIX_SSHOPTS"])
    for argv, _ in process.calls:
        if argv[0] == "ssh":
            assert argv[1:-2] == options
    assert "StrictHostKeyChecking=yes" in options
    assert "HostKeyAlias=immurtable-host-runner-01" in options
    assert fake_deploy_clock == [5]


def test_deploy_rejects_new_boot_id_received_after_deadline(paths, fake_deploy_clock):
    class LateBootProcess(RebootProcess):
        def run(self, argv, **kwargs):
            result = super().run(argv, **kwargs)
            if (
                argv[0] == "ssh"
                and argv[-1] == "cat /proc/sys/kernel/random/boot_id"
                and self.reboot_requested
            ):
                fake_deploy_clock[0] = 301
            return result

    process = LateBootProcess()

    with pytest.raises(DeploymentError, match="reboot.*300 seconds"):
        NixosDeployer(process, paths).deploy(
            "runner-01", "/nix/store/desired-system", "192.0.2.42"
        )

    assert not any(
        argv[-1] == "readlink /run/current-system" for argv, _ in process.calls
    )


@pytest.mark.parametrize(
    ("system", "hostname", "message"),
    [
        ("/nix/store/wrong-system", "runner-01", "system"),
        ("/nix/store/desired-system", "wrong-host", "hostname"),
    ],
)
def test_deploy_rejects_post_boot_mismatch(paths, system, hostname, message):
    process = RebootProcess(system=system, hostname=hostname)

    with pytest.raises(DeploymentError, match=message):
        NixosDeployer(process, paths).deploy(
            "runner-01", "/nix/store/desired-system", "192.0.2.42"
        )


def test_deploy_accepts_ssh_disconnect_only_when_boot_id_changes(paths):
    process = RebootProcess(reboot_error=True)

    NixosDeployer(process, paths).deploy(
        "runner-01", "/nix/store/desired-system", "192.0.2.42"
    )

    assert process.calls[-1][0][-1] == "hostname"


@pytest.mark.parametrize(
    "directory_name",
    ["with ~", 'quote" space', r"back\slash space", "literal%h space"],
)
def test_rebuild_ssh_options_name_one_exact_known_hosts_file(tmp_path, directory_name):
    repo_root = tmp_path / directory_name
    (repo_root / ".git").mkdir(parents=True)
    flake_dir = repo_root / "deployments/example"
    flake_dir.mkdir(parents=True)
    (flake_dir / "flake.nix").write_text("{}\n", encoding="utf-8")
    paths = WorkspacePaths.from_flake_dir(repo_root / "deployments/example")
    process = RebootProcess()

    NixosDeployer(process, paths).deploy(
        "runner-01", "/nix/store/desired-system", "192.0.2.42"
    )

    ssh_arguments = shlex.split(process.calls[1][1]["env"]["NIX_SSHOPTS"])
    config = subprocess.run(
        [
            "ssh",
            "-G",
            "-F",
            "/dev/null",
            *ssh_arguments,
            "immurtable@192.0.2.42",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert f"userknownhostsfile {paths.known_hosts}\n" in config
    assert "hostkeyalias immurtable-host-runner-01\n" in config
    assert "checkhostip no\n" in config


@pytest.mark.parametrize("control", ["\n", "\r", "\t", "\u0085"])
def test_ssh_rejects_control_character_in_known_hosts_path_before_command(
    tmp_path, control
):
    repo_root = tmp_path / f"bad{control}path"
    (repo_root / ".git").mkdir(parents=True)
    flake_dir = repo_root / "deployments/example"
    flake_dir.mkdir(parents=True)
    (flake_dir / "flake.nix").write_text("{}\n", encoding="utf-8")
    paths = WorkspacePaths.from_flake_dir(repo_root / "deployments/example")
    process = RecordingProcess()

    with pytest.raises(DeploymentError):
        SshWaiter(process, paths).wait("runner-01", "192.0.2.42")

    assert process.calls == []


@pytest.mark.parametrize(
    ("host", "closure", "target"),
    [
        ("bad.host", "/nix/store/desired-system", "192.168.10.42"),
        ("runner-01", "/tmp/system", "192.168.10.42"),
        ("runner-01", "/nix/store/../system", "192.168.10.42"),
        ("runner-01", "/nix/store/desired-system", "127.0.0.1;reboot"),
        ("runner-01", "/nix/store/desired-system", "192.168.010.42"),
        ("runner-01", "/nix/store/desired-system", "::1"),
    ],
)
def test_deploy_rejects_invalid_inputs_before_subprocess(paths, host, closure, target):
    process = RecordingProcess()

    with pytest.raises(DeploymentError):
        NixosDeployer(process, paths).deploy(host, closure, target)

    assert process.calls == []


def test_known_hosts_removal_is_scoped_to_validated_ip(paths):
    process = RecordingProcess()

    KnownHosts(process, paths).remove("192.168.10.42")

    assert process.calls == [
        (["ssh-keygen", "-f", str(paths.known_hosts), "-R", "192.168.10.42"], {})
    ]
    assert stat.S_IMODE(paths.known_hosts.stat().st_mode) == 0o600


def test_known_hosts_rejects_command_like_target_without_removal(paths):
    process = RecordingProcess()

    with pytest.raises(DeploymentError):
        KnownHosts(process, paths).remove("192.168.10.42; ssh-keygen -R other")

    assert process.calls == []


class RewritingProcess(RecordingProcess):
    """Applies ssh-keygen's target removal to a real temporary file."""

    def run(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[0] == "ssh-keygen":
            file = Path(argv[2])
            target = argv[-1]
            lines = file.read_text(encoding="utf-8").splitlines(keepends=True)
            file.write_text(
                "".join(line for line in lines if not line.startswith(f"{target} ")),
                encoding="utf-8",
            )
        return SimpleNamespace(stdout="")


def test_remember_persists_target_before_ssh_probe(paths):
    class CheckingProcess(RecordingProcess):
        def run(self, argv, **kwargs):
            assert target_registry(paths) == {"hosts": {"runner-01": ["192.0.2.42"]}}
            return super().run(argv, **kwargs)

    process = CheckingProcess()
    known_hosts = KnownHosts(process, paths)

    known_hosts.remember("runner-01", "192.0.2.42")
    SshWaiter(process, paths).wait("runner-01", "192.0.2.42")

    assert paths.known_host_targets.parent == paths.known_hosts.parent
    assert stat.S_IMODE(paths.known_host_targets.stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.known_host_targets.parent.stat().st_mode) == 0o700


def test_remember_rejects_address_owned_by_another_host_without_mutation(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    before = paths.known_host_targets.read_bytes()

    with pytest.raises(DeploymentError):
        known_hosts.remember("host-b", "192.0.2.10")

    assert paths.known_host_targets.read_bytes() == before
    assert process.calls == []


def test_remove_host_rejects_shared_record_before_key_removal(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    known_hosts.remember("host-a", "192.0.2.11")
    known_hosts.remember("host-b", "192.0.2.12")
    paths.known_host_targets.write_text(
        json.dumps(
            {
                "version": 3,
                "hosts": {
                    "host-a": {"trust": "new", "targets": ["192.0.2.10", "192.0.2.11"]},
                    "host-b": {"trust": "new", "targets": ["192.0.2.10"]},
                },
            }
        ),
        encoding="utf-8",
    )
    paths.known_hosts.write_text(
        "192.0.2.10 host-b-key\n192.0.2.11 host-a-key\n", encoding="utf-8"
    )
    registry_before = paths.known_host_targets.read_bytes()
    keys_before = paths.known_hosts.read_bytes()

    with pytest.raises(DeploymentError):
        known_hosts.remove_host("host-a")

    assert process.calls == []
    assert paths.known_host_targets.read_bytes() == registry_before
    assert paths.known_hosts.read_bytes() == keys_before


def test_remove_host_rejects_shared_fallback_before_key_removal(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.11")
    known_hosts.remember("host-b", "192.0.2.10")
    paths.known_hosts.write_text(
        "192.0.2.10 host-b-key\n192.0.2.11 host-a-key\n", encoding="utf-8"
    )
    registry_before = paths.known_host_targets.read_bytes()
    keys_before = paths.known_hosts.read_bytes()

    with pytest.raises(DeploymentError):
        known_hosts.remove_host("host-a", ["192.0.2.10"])

    assert process.calls == []
    assert paths.known_host_targets.read_bytes() == registry_before
    assert paths.known_hosts.read_bytes() == keys_before


def test_retain_releases_old_address_for_another_host(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    paths.known_hosts.write_text(
        "192.0.2.10 old-a-key\n192.0.2.11 new-a-key\n", encoding="utf-8"
    )

    known_hosts.retain("host-a", "192.0.2.11")
    known_hosts.remember("host-b", "192.0.2.10")
    paths.known_hosts.write_text(
        "192.0.2.10 new-b-key\n192.0.2.11 new-a-key\n", encoding="utf-8"
    )
    known_hosts.remove_host("host-a")

    assert [argv[-1] for argv, _ in process.calls] == [
        "192.0.2.10",
        "192.0.2.11",
        "immurtable-host-host-a",
    ]
    assert paths.known_hosts.read_text(encoding="utf-8") == ("192.0.2.10 new-b-key\n")
    assert target_registry(paths) == {"hosts": {"host-b": ["192.0.2.10"]}}


def test_historical_address_cannot_transfer_until_retain_succeeds(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    known_hosts.remember("host-a", "192.0.2.11")
    paths.known_hosts.write_text(
        "192.0.2.10 old-a-key\n192.0.2.11 new-a-key\n", encoding="utf-8"
    )

    with pytest.raises(DeploymentError):
        known_hosts.remember("host-b", "192.0.2.10")
    assert process.calls == []

    known_hosts.retain("host-a", "192.0.2.11")
    known_hosts.remember("host-b", "192.0.2.10")

    assert [argv[-1] for argv, _ in process.calls] == ["192.0.2.10"]
    assert target_registry(paths) == {
        "hosts": {
            "host-a": ["192.0.2.11"],
            "host-b": ["192.0.2.10"],
        }
    }


def test_retain_rejects_another_hosts_target_before_mutation(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    known_hosts.remember("host-b", "192.0.2.11")
    registry_before = paths.known_host_targets.read_bytes()

    with pytest.raises(DeploymentError):
        known_hosts.retain("host-a", "192.0.2.11")

    assert process.calls == []
    assert paths.known_host_targets.read_bytes() == registry_before


def test_retain_rejects_shared_old_target_without_removal(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    known_hosts.remember("host-a", "192.0.2.11")
    known_hosts.remember("host-b", "192.0.2.12")
    paths.known_host_targets.write_text(
        json.dumps(
            {
                "version": 3,
                "hosts": {
                    "host-a": {"trust": "new", "targets": ["192.0.2.10", "192.0.2.11"]},
                    "host-b": {"trust": "new", "targets": ["192.0.2.10"]},
                },
            }
        ),
        encoding="utf-8",
    )
    registry_before = paths.known_host_targets.read_bytes()

    with pytest.raises(DeploymentError):
        known_hosts.retain("host-a", "192.0.2.11")

    assert process.calls == []
    assert paths.known_host_targets.read_bytes() == registry_before


def test_retain_keeps_full_intent_through_key_removal_failure_and_retry(paths):
    class FailingProcess(RewritingProcess):
        def run(self, argv, **kwargs):
            result = super().run(argv, **kwargs)
            if len(self.calls) == 1:
                raise OSError("key rewrite failed")
            return result

    process = FailingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    paths.known_hosts.write_text(
        "192.0.2.10 old-a-key\n192.0.2.11 new-a-key\n", encoding="utf-8"
    )

    with pytest.raises(OSError):
        known_hosts.retain("host-a", "192.0.2.11")
    assert target_registry(paths) == {"hosts": {"host-a": ["192.0.2.10", "192.0.2.11"]}}

    known_hosts.retain("host-a", "192.0.2.11")
    assert [argv[-1] for argv, _ in process.calls] == ["192.0.2.10"] * 2
    assert paths.known_hosts.read_text(encoding="utf-8") == ("192.0.2.11 new-a-key\n")
    assert target_registry(paths) == {"hosts": {"host-a": ["192.0.2.11"]}}


def test_retain_retries_after_final_registry_publication_failure(paths, monkeypatch):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    paths.known_hosts.write_text(
        "192.0.2.10 old-a-key\n192.0.2.11 new-a-key\n", encoding="utf-8"
    )
    real_replace = os.replace
    writes = [0]

    def fail_final_publish(source, destination):
        if Path(destination) == paths.known_host_targets:
            writes[0] += 1
            if writes[0] == 2:
                raise OSError("registry rename failed")
        real_replace(source, destination)

    monkeypatch.setattr("immurtable.deploy.os.replace", fail_final_publish)

    with pytest.raises(DeploymentError):
        known_hosts.retain("host-a", "192.0.2.11")
    assert target_registry(paths) == {"hosts": {"host-a": ["192.0.2.10", "192.0.2.11"]}}

    known_hosts.retain("host-a", "192.0.2.11")
    assert [argv[-1] for argv, _ in process.calls] == ["192.0.2.10"] * 2
    assert target_registry(paths) == {"hosts": {"host-a": ["192.0.2.11"]}}


@pytest.mark.parametrize("scenario", ["initial", "same-address-replacement"])
def test_retain_syncs_accepted_key_before_registry_publication(
    paths, monkeypatch, scenario
):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    if scenario == "same-address-replacement":
        paths.known_hosts.write_text("192.0.2.10 old-key\n", encoding="utf-8")
        known_hosts.remove_host("host-a")
        known_hosts.remember("host-a", "192.0.2.10")
        process.calls.clear()
    paths.known_hosts.write_text("192.0.2.10 accepted-key\n", encoding="utf-8")
    key_inode = paths.known_hosts.stat().st_ino
    directory_inode = paths.known_hosts.parent.stat().st_ino
    events = []
    real_fsync = os.fsync
    real_replace = os.replace

    def record_fsync(descriptor):
        metadata = os.fstat(descriptor)
        if stat.S_ISREG(metadata.st_mode) and metadata.st_ino == key_inode:
            events.append("key-file")
        elif stat.S_ISDIR(metadata.st_mode) and metadata.st_ino == directory_inode:
            events.append("directory")
        real_fsync(descriptor)

    def record_replace(source, destination):
        if Path(destination) == paths.known_host_targets:
            events.append("registry-publish")
        real_replace(source, destination)

    monkeypatch.setattr("immurtable.deploy.os.fsync", record_fsync)
    monkeypatch.setattr("immurtable.deploy.os.replace", record_replace)

    known_hosts.retain("host-a", "192.0.2.10")

    key_sync = events.index("key-file")
    assert events[key_sync + 1] == "directory"
    assert key_sync < events.index("registry-publish")
    assert process.calls == []
    assert paths.known_hosts.read_text(encoding="utf-8") == (
        "192.0.2.10 accepted-key\n"
    )


@pytest.mark.parametrize("failure", ["file", "directory"])
def test_retain_sync_failure_keeps_accepted_key_intent_for_retry(
    paths, monkeypatch, failure
):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    paths.known_hosts.write_text("192.0.2.10 accepted-key\n", encoding="utf-8")
    key_inode = paths.known_hosts.stat().st_ino
    directory_inode = paths.known_hosts.parent.stat().st_ino
    real_fsync = os.fsync
    real_replace = os.replace
    failed = [False]
    key_was_synced = [False]
    publications = []

    def fail_once(descriptor):
        metadata = os.fstat(descriptor)
        is_key = stat.S_ISREG(metadata.st_mode) and metadata.st_ino == key_inode
        is_directory = (
            stat.S_ISDIR(metadata.st_mode) and metadata.st_ino == directory_inode
        )
        if is_key:
            key_was_synced[0] = True
        if not failed[0] and (
            (failure == "file" and is_key)
            or (failure == "directory" and is_directory and key_was_synced[0])
        ):
            failed[0] = True
            raise OSError(f"{failure} sync failed")
        real_fsync(descriptor)

    def record_replace(source, destination):
        if Path(destination) == paths.known_host_targets:
            publications.append(True)
        real_replace(source, destination)

    monkeypatch.setattr("immurtable.deploy.os.fsync", fail_once)
    monkeypatch.setattr("immurtable.deploy.os.replace", record_replace)

    with pytest.raises(DeploymentError):
        known_hosts.retain("host-a", "192.0.2.10")
    assert publications == []
    assert target_registry(paths) == {"hosts": {"host-a": ["192.0.2.10"]}}
    assert paths.known_hosts.read_text(encoding="utf-8") == (
        "192.0.2.10 accepted-key\n"
    )

    known_hosts.retain("host-a", "192.0.2.10")
    assert publications == [True]
    assert process.calls == []


def test_retain_rejects_missing_accepted_key_file_without_losing_intent(paths):
    known_hosts = KnownHosts(RewritingProcess(), paths)
    known_hosts.remember("host-a", "192.0.2.10")

    with pytest.raises(DeploymentError, match="known-hosts file is missing"):
        known_hosts.retain("host-a", "192.0.2.10")

    assert not paths.known_hosts.exists()
    assert target_registry(paths) == {"hosts": {"host-a": ["192.0.2.10"]}}


def test_retain_with_obsolete_target_requires_key_before_any_cleanup(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    known_hosts.remember("host-a", "192.0.2.11")
    registry_before = paths.known_host_targets.read_bytes()
    registry_inode = paths.known_host_targets.stat().st_ino

    with pytest.raises(DeploymentError, match="known-hosts file is missing"):
        known_hosts.retain("host-a", "192.0.2.11")

    assert not paths.known_hosts.exists()
    assert process.calls == []
    assert paths.known_host_targets.read_bytes() == registry_before
    assert paths.known_host_targets.stat().st_ino == registry_inode

    paths.known_hosts.write_text("192.0.2.11 accepted-key\n", encoding="utf-8")
    known_hosts.retain("host-a", "192.0.2.11")
    assert [argv[-1] for argv, _ in process.calls] == ["192.0.2.10"]
    assert paths.known_hosts.read_text(encoding="utf-8") == (
        "192.0.2.11 accepted-key\n"
    )
    assert target_registry(paths) == {"hosts": {"host-a": ["192.0.2.11"]}}


@pytest.mark.parametrize("invalid_leaf", ["symlink", "directory"])
def test_retain_rejects_invalid_accepted_key_before_obsolete_removal(
    paths, tmp_path, invalid_leaf
):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    known_hosts.remember("host-a", "192.0.2.11")
    registry_before = paths.known_host_targets.read_bytes()
    registry_inode = paths.known_host_targets.stat().st_ino
    if invalid_leaf == "symlink":
        outside = tmp_path / "outside-known-hosts"
        outside.write_text("192.0.2.11 outside-key\n", encoding="utf-8")
        paths.known_hosts.symlink_to(outside)
    else:
        paths.known_hosts.mkdir()

    with pytest.raises(DeploymentError):
        known_hosts.retain("host-a", "192.0.2.11")

    assert process.calls == []
    assert paths.known_host_targets.read_bytes() == registry_before
    assert paths.known_host_targets.stat().st_ino == registry_inode
    if invalid_leaf == "symlink":
        assert outside.read_text(encoding="utf-8") == "192.0.2.11 outside-key\n"


def test_retain_does_not_recreate_key_file_between_obsolete_removals(paths):
    class DisappearingFileProcess(RewritingProcess):
        def run(self, argv, **kwargs):
            result = super().run(argv, **kwargs)
            if len(self.calls) == 1:
                paths.known_hosts.unlink()
            return result

    process = DisappearingFileProcess()
    known_hosts = KnownHosts(process, paths)
    for address in ("192.0.2.10", "192.0.2.11", "192.0.2.12"):
        known_hosts.remember("host-a", address)
    paths.known_hosts.write_text(
        "192.0.2.10 old-key\n192.0.2.11 old-key\n192.0.2.12 accepted-key\n",
        encoding="utf-8",
    )
    registry_before = paths.known_host_targets.read_bytes()

    with pytest.raises(DeploymentError, match="known-hosts file is missing"):
        known_hosts.retain("host-a", "192.0.2.12")

    assert [argv[-1] for argv, _ in process.calls] == ["192.0.2.10"]
    assert not paths.known_hosts.exists()
    assert paths.known_host_targets.read_bytes() == registry_before

    paths.known_hosts.write_text("192.0.2.12 accepted-key\n", encoding="utf-8")
    known_hosts.retain("host-a", "192.0.2.12")
    assert [argv[-1] for argv, _ in process.calls] == [
        "192.0.2.10",
        "192.0.2.10",
        "192.0.2.11",
    ]
    assert target_registry(paths) == {"hosts": {"host-a": ["192.0.2.12"]}}


def test_retain_syncs_accepted_key_before_and_after_obsolete_cleanup(
    paths, monkeypatch
):
    events = []

    class EventProcess(RewritingProcess):
        def run(self, argv, **kwargs):
            events.append("key-removal")
            return super().run(argv, **kwargs)

    process = EventProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("host-a", "192.0.2.10")
    known_hosts.remember("host-a", "192.0.2.11")
    paths.known_hosts.write_text(
        "192.0.2.10 old-key\n192.0.2.11 accepted-key\n", encoding="utf-8"
    )
    key_inode = paths.known_hosts.stat().st_ino
    directory_inode = paths.known_hosts.parent.stat().st_ino
    real_fsync = os.fsync
    real_replace = os.replace

    def record_fsync(descriptor):
        metadata = os.fstat(descriptor)
        if stat.S_ISREG(metadata.st_mode) and metadata.st_ino == key_inode:
            events.append("key-file")
        elif stat.S_ISDIR(metadata.st_mode) and metadata.st_ino == directory_inode:
            events.append("directory")
        real_fsync(descriptor)

    def record_replace(source, destination):
        if Path(destination) == paths.known_host_targets:
            events.append("registry-publish")
        real_replace(source, destination)

    monkeypatch.setattr("immurtable.deploy.os.fsync", record_fsync)
    monkeypatch.setattr("immurtable.deploy.os.replace", record_replace)

    known_hosts.retain("host-a", "192.0.2.11")

    removal = events.index("key-removal")
    final_publish = len(events) - 1 - events[::-1].index("registry-publish")
    assert events.index("key-file") < removal
    assert events[events.index("key-file") + 1] == "directory"
    assert events[removal + 1 : final_publish].count("key-file") >= 2
    assert events[final_publish - 1] == "directory"


def test_remove_host_cleans_all_recorded_and_fallback_targets_before_registry(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    known_hosts.remember("runner-01", "192.0.2.11")
    known_hosts.remember("runner-01", "192.0.2.10")
    known_hosts.remember("other", "192.0.2.20")
    paths.known_hosts.write_text(
        "192.0.2.10 old\n192.0.2.11 old\n192.0.2.12 old\n192.0.2.20 keep\n",
        encoding="utf-8",
    )

    known_hosts.remove_host("runner-01", ["192.0.2.12"])

    assert [argv[-1] for argv, _ in process.calls] == [
        "192.0.2.10",
        "192.0.2.11",
        "192.0.2.12",
        "immurtable-host-runner-01",
    ]
    assert paths.known_hosts.read_text(encoding="utf-8") == "192.0.2.20 keep\n"
    assert target_registry(paths) == {"hosts": {"other": ["192.0.2.20"]}}


def test_delete_then_recreate_same_ip_removes_obsolete_key(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    paths.known_hosts.write_text("192.0.2.10 old\n", encoding="utf-8")

    known_hosts.remove_host("runner-01")
    known_hosts.remember("runner-01", "192.0.2.10")

    assert paths.known_hosts.read_text(encoding="utf-8") == ""
    assert target_registry(paths) == {"hosts": {"runner-01": ["192.0.2.10"]}}


def test_failed_activation_target_is_removable_without_profile(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    paths.known_hosts.write_text("192.0.2.10 accepted\n", encoding="utf-8")
    assert not paths.profiles.exists()

    known_hosts.remove_host("runner-01")

    assert paths.known_hosts.read_text(encoding="utf-8") == ""
    assert target_registry(paths) == {"hosts": {}}


def test_direct_removal_syncs_rewritten_file_before_its_directory(paths, monkeypatch):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    paths.known_hosts.write_text("192.0.2.10 old\n", encoding="utf-8")
    syncs = []
    real_fsync = os.fsync

    def record_fsync(descriptor):
        mode = os.fstat(descriptor).st_mode
        syncs.append("directory" if stat.S_ISDIR(mode) else "file")
        real_fsync(descriptor)

    monkeypatch.setattr("immurtable.deploy.os.fsync", record_fsync)

    known_hosts.remove("192.0.2.10")

    assert paths.known_hosts.read_text(encoding="utf-8") == ""
    assert syncs[-2:] == ["file", "directory"]


def test_remember_syncs_registry_before_and_after_atomic_publication(
    paths, monkeypatch
):
    events = []
    real_fsync = os.fsync
    real_replace = os.replace

    def record_fsync(descriptor):
        mode = os.fstat(descriptor).st_mode
        events.append("directory" if stat.S_ISDIR(mode) else "file")
        real_fsync(descriptor)

    def record_replace(source, destination):
        if Path(destination) == paths.known_host_targets:
            events.append("publish")
        real_replace(source, destination)

    monkeypatch.setattr("immurtable.deploy.os.fsync", record_fsync)
    monkeypatch.setattr("immurtable.deploy.os.replace", record_replace)

    KnownHosts(RecordingProcess(), paths).remember("runner-01", "192.0.2.10")

    assert events[-3:] == ["file", "publish", "directory"]


def test_remove_host_retries_after_key_rewrite_fsync_failure(paths, monkeypatch):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    paths.known_hosts.write_text("192.0.2.10 old\n", encoding="utf-8")
    real_fsync = os.fsync
    failed = [False]

    def fail_once(descriptor):
        if stat.S_ISREG(os.fstat(descriptor).st_mode) and not failed[0]:
            failed[0] = True
            raise OSError("disk sync failed")
        real_fsync(descriptor)

    monkeypatch.setattr("immurtable.deploy.os.fsync", fail_once)
    with pytest.raises(DeploymentError):
        known_hosts.remove_host("runner-01")

    assert target_registry(paths) == {"hosts": {"runner-01": ["192.0.2.10"]}}
    known_hosts.remove_host("runner-01")
    assert [argv[-1] for argv, _ in process.calls] == ["192.0.2.10"] * 2 + [
        "immurtable-host-runner-01"
    ]
    assert target_registry(paths) == {"hosts": {}}


def test_remove_host_retries_after_registry_rename_failure(paths, monkeypatch):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    paths.known_hosts.write_text("192.0.2.10 old\n", encoding="utf-8")
    real_replace = os.replace
    failed = [False]

    def fail_once(source, destination):
        if Path(destination) == paths.known_host_targets and not failed[0]:
            failed[0] = True
            raise OSError("rename failed")
        real_replace(source, destination)

    monkeypatch.setattr("immurtable.deploy.os.replace", fail_once)
    with pytest.raises(DeploymentError):
        known_hosts.remove_host("runner-01")

    assert target_registry(paths) == {"hosts": {"runner-01": ["192.0.2.10"]}}
    known_hosts.remove_host("runner-01")
    assert [argv[-1] for argv, _ in process.calls] == [
        "192.0.2.10",
        "immurtable-host-runner-01",
    ] * 2
    assert target_registry(paths) == {"hosts": {}}


def test_remove_host_retries_after_partial_key_rewrite_failure(paths):
    class PartiallyFailingProcess(RewritingProcess):
        def run(self, argv, **kwargs):
            result = super().run(argv, **kwargs)
            if len(self.calls) == 1:
                raise OSError("ssh-keygen unlink failed after rewrite")
            return result

    process = PartiallyFailingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    paths.known_hosts.write_text("192.0.2.10 old\n", encoding="utf-8")

    with pytest.raises(OSError):
        known_hosts.remove_host("runner-01")
    assert target_registry(paths) == {"hosts": {"runner-01": ["192.0.2.10"]}}

    known_hosts.remove_host("runner-01")
    assert [argv[-1] for argv, _ in process.calls] == ["192.0.2.10"] * 2 + [
        "immurtable-host-runner-01"
    ]
    assert target_registry(paths) == {"hosts": {}}


def test_remove_host_retains_all_targets_until_last_key_is_durable(paths):
    class SecondTargetFails(RewritingProcess):
        def run(self, argv, **kwargs):
            result = super().run(argv, **kwargs)
            if len(self.calls) == 2:
                raise OSError("second key rewrite failed")
            return result

    process = SecondTargetFails()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    known_hosts.remember("runner-01", "192.0.2.11")
    paths.known_hosts.write_text("192.0.2.10 old\n192.0.2.11 old\n", encoding="utf-8")

    with pytest.raises(OSError):
        known_hosts.remove_host("runner-01")
    assert target_registry(paths) == {
        "hosts": {"runner-01": ["192.0.2.10", "192.0.2.11"]}
    }

    known_hosts.remove_host("runner-01")
    assert [argv[-1] for argv, _ in process.calls] == [
        "192.0.2.10",
        "192.0.2.11",
        "192.0.2.10",
        "192.0.2.11",
        "immurtable-host-runner-01",
    ]
    assert target_registry(paths) == {"hosts": {}}


def test_remove_host_retries_after_temporary_cleanup_unlink_failure(paths, monkeypatch):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    paths.known_hosts.write_text("192.0.2.10 old\n", encoding="utf-8")
    real_replace = os.replace
    real_unlink = Path.unlink
    failed = {"rename": False, "unlink": False}

    def fail_rename_once(source, destination):
        if Path(destination) == paths.known_host_targets and not failed["rename"]:
            failed["rename"] = True
            raise OSError("rename failed")
        real_replace(source, destination)

    def fail_unlink_once(path, *args, **kwargs):
        if path.name.endswith(".tmp") and not failed["unlink"]:
            failed["unlink"] = True
            raise OSError("temporary unlink failed")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr("immurtable.deploy.os.replace", fail_rename_once)
    monkeypatch.setattr("immurtable.state.Path.unlink", fail_unlink_once)
    with pytest.raises(DeploymentError):
        known_hosts.remove_host("runner-01")
    assert target_registry(paths) == {"hosts": {"runner-01": ["192.0.2.10"]}}

    known_hosts.remove_host("runner-01")
    assert [argv[-1] for argv, _ in process.calls] == [
        "192.0.2.10",
        "immurtable-host-runner-01",
    ] * 2
    assert target_registry(paths) == {"hosts": {}}


def test_remove_host_is_idempotent_when_registry_and_key_file_are_absent(paths):
    process = RewritingProcess()

    KnownHosts(process, paths).remove_host("runner-01")

    assert process.calls == []
    assert not paths.known_host_targets.exists()
    assert not paths.known_hosts.exists()


@pytest.mark.parametrize(
    "contents",
    [
        "{}",
        '{"hosts":{"runner-01":["192.0.2.10","192.0.2.10"]}}',
        '{"hosts":{"bad.host":["192.0.2.10"]}}',
        '{"hosts":{"runner-01":["192.0.2.010"]}}',
        '{"hosts":{},"hosts":{"runner-01":["192.0.2.10"]}}',
    ],
)
def test_malformed_registry_blocks_key_removal(paths, contents):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    paths.known_host_targets.write_text(contents, encoding="utf-8")

    with pytest.raises(DeploymentError):
        known_hosts.remove_host("runner-01")

    assert process.calls == []


def test_symlink_or_public_registry_is_rejected(paths, tmp_path):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    paths.known_host_targets.chmod(0o644)
    with pytest.raises(DeploymentError):
        known_hosts.remove_host("runner-01")
    paths.known_host_targets.unlink()
    outside = tmp_path / "outside.json"
    outside.write_text('{"hosts":{}}', encoding="utf-8")
    paths.known_host_targets.symlink_to(outside)
    with pytest.raises(DeploymentError):
        known_hosts.remember("runner-01", "192.0.2.11")
    assert outside.read_text(encoding="utf-8") == '{"hosts":{}}'
    assert process.calls == []


def test_symlink_registry_parent_is_rejected_before_mutation(paths, tmp_path):
    paths.known_hosts.parent.parent.mkdir(mode=0o700, parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    paths.known_hosts.parent.symlink_to(outside, target_is_directory=True)

    with pytest.raises(DeploymentError):
        KnownHosts(RecordingProcess(), paths).remember("runner-01", "192.0.2.10")

    assert list(outside.iterdir()) == []


def test_wait_uses_same_trust_options_and_accepts_new_host(paths):
    process = RecordingProcess()

    SshWaiter(process, paths).wait("runner-01", "192.168.10.42", accept_new=True)

    assert process.calls == [
        (
            [
                "ssh",
                "-o",
                f'UserKnownHostsFile="{paths.known_hosts}"',
                "-o",
                "HostKeyAlias=immurtable-host-runner-01",
                "-o",
                "CheckHostIP=no",
                "-o",
                "StrictHostKeyChecking=accept-new",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "immurtable@192.168.10.42",
                "true",
            ],
            {"capture_output": True, "timeout": 5},
        )
    ]
    assert stat.S_IMODE(paths.known_hosts.stat().st_mode) == 0o600


def test_wait_retries_failed_probe_after_five_seconds(paths, monkeypatch):
    process = RecordingProcess(failures=2)
    sleeps = []
    monkeypatch.setattr("immurtable.deploy.time.sleep", sleeps.append)

    SshWaiter(process, paths).wait("runner-01", "192.168.10.42")

    assert len(process.calls) == 3
    assert sleeps == [5, 5]


def test_wait_bounds_stalled_probes_and_treats_timeout_as_failure(paths, monkeypatch):
    now = [0.0]

    class StalledProcess(RecordingProcess):
        def run(self, argv, **kwargs):
            self.calls.append((list(argv), kwargs))
            now[0] += kwargs.get("timeout", 301)
            raise CommandError("ssh timed out")

    process = StalledProcess()
    monkeypatch.setattr("immurtable.deploy.time.monotonic", lambda: now[0])

    def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr("immurtable.deploy.time.sleep", advance)

    with pytest.raises(DeploymentError, match="300 seconds"):
        SshWaiter(process, paths).wait("runner-01", "192.168.10.42")

    assert now[0] == 300
    assert len(process.calls) == 30
    assert all(kwargs["timeout"] == 5 for _, kwargs in process.calls)


def test_wait_caps_probe_timeout_to_remaining_readiness_budget(paths, monkeypatch):
    process = RecordingProcess(failures=1)
    now = [0.0]
    monkeypatch.setattr("immurtable.deploy.time.monotonic", lambda: now[0])

    def jump_near_deadline(_):
        now[0] = 298.0

    monkeypatch.setattr("immurtable.deploy.time.sleep", jump_near_deadline)

    SshWaiter(process, paths).wait("runner-01", "192.168.10.42")

    assert [kwargs["timeout"] for _, kwargs in process.calls] == [5, 2]


def test_wait_rejects_success_that_finishes_after_deadline(paths, monkeypatch):
    now = [0.0]

    class LateSuccessProcess(RecordingProcess):
        def run(self, argv, **kwargs):
            self.calls.append((list(argv), kwargs))
            now[0] = 301.0
            return SimpleNamespace(stdout="")

    process = LateSuccessProcess()
    monkeypatch.setattr("immurtable.deploy.time.monotonic", lambda: now[0])

    with pytest.raises(DeploymentError, match="300 seconds"):
        SshWaiter(process, paths).wait("runner-01", "192.168.10.42")

    assert len(process.calls) == 1


def test_wait_keeps_changed_key_and_hides_command_details_on_timeout(
    paths, monkeypatch
):
    paths.known_hosts.parent.mkdir(parents=True)
    paths.known_hosts.write_text("192.168.10.42 old-key\n", encoding="utf-8")
    process = RecordingProcess(
        failures=100,
        failure_message="REMOTE HOST IDENTIFICATION HAS CHANGED; PRIVATE_KEY=secret",
    )
    now = [0.0]

    def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr("immurtable.deploy.time.monotonic", lambda: now[0])
    monkeypatch.setattr("immurtable.deploy.time.sleep", advance)

    with pytest.raises(DeploymentError, match="192.168.10.42.*300") as error:
        SshWaiter(process, paths).wait("runner-01", "192.168.10.42")

    assert len(process.calls) == 60
    assert now[0] == 300
    assert error.value.__cause__ is None
    assert "PRIVATE_KEY" not in str(error.value)
    assert paths.known_hosts.read_text(encoding="utf-8") == "192.168.10.42 old-key\n"
    assert all(
        argv[0] == "ssh" and "-i" not in argv and "StrictHostKeyChecking=no" not in argv
        for argv, _ in process.calls
    )


@pytest.mark.parametrize(
    ("host", "target"),
    [
        ("runner-01", "localhost"),
        ("bad.host", "192.0.2.42"),
        ("runner-01 HostKeyAlias=other", "192.0.2.42"),
    ],
)
def test_wait_rejects_invalid_identity_before_subprocess(paths, host, target):
    process = RecordingProcess()

    with pytest.raises(DeploymentError):
        SshWaiter(process, paths).wait(host, target)

    assert process.calls == []


def test_new_target_attempt_is_durable_and_crash_retry_is_strict(paths):
    known_hosts = KnownHosts(RecordingProcess(), paths)
    known_hosts.remember("runner-01", "192.0.2.42")

    assert known_hosts.begin_trust_attempt("runner-01", "192.0.2.42") is True
    assert (
        json.loads(paths.known_host_targets.read_text())["hosts"]["runner-01"]["trust"]
        == "attempted"
    )
    assert (
        KnownHosts(RecordingProcess(), paths).begin_trust_attempt(
            "runner-01", "192.0.2.42"
        )
        is False
    )

    process = RecordingProcess()
    SshWaiter(process, paths).wait("runner-01", "192.0.2.42", accept_new=False)
    assert "StrictHostKeyChecking=yes" in process.calls[0][0]
    assert "StrictHostKeyChecking=accept-new" not in process.calls[0][0]


def test_attempted_visible_key_can_be_committed_and_synced(paths, monkeypatch):
    known_hosts = KnownHosts(RecordingProcess(), paths)
    known_hosts.remember("runner-01", "192.0.2.42")
    assert known_hosts.begin_trust_attempt("runner-01", "192.0.2.42")
    paths.known_hosts.write_text("immurtable-host-runner-01 ssh-ed25519 key-v1\n")
    file_inode = paths.known_hosts.stat().st_ino
    directory_inode = paths.known_hosts.parent.stat().st_ino
    synced = []
    original_fsync = os.fsync

    def record_fsync(descriptor):
        metadata = os.fstat(descriptor)
        if metadata.st_ino == file_inode:
            synced.append("file")
        elif metadata.st_ino == directory_inode:
            synced.append("directory")
        original_fsync(descriptor)

    monkeypatch.setattr("immurtable.deploy.os.fsync", record_fsync)
    known_hosts.commit_accepted_trust("runner-01", "192.0.2.42")

    assert ["file", "directory"] == synced[:2]
    assert (
        json.loads(paths.known_host_targets.read_text())["hosts"]["runner-01"]["trust"]
        == "trusted"
    )
    assert known_hosts.begin_trust_attempt("runner-01", "192.0.2.42") is False


def test_attempted_missing_key_cannot_be_committed_or_reauthorized(paths):
    known_hosts = KnownHosts(RecordingProcess(), paths)
    known_hosts.remember("runner-01", "192.0.2.42")
    assert known_hosts.begin_trust_attempt("runner-01", "192.0.2.42")

    with pytest.raises(DeploymentError):
        known_hosts.commit_accepted_trust("runner-01", "192.0.2.42")
    known_hosts.finalize_failed_trust_attempt(
        "runner-01", "192.0.2.42", accept_new_authorized=False
    )

    assert known_hosts.begin_trust_attempt("runner-01", "192.0.2.42") is False


def test_pre_key_failure_restores_new_authorization(paths):
    known_hosts = KnownHosts(RecordingProcess(), paths)
    known_hosts.remember("runner-01", "192.0.2.42")
    authorization = known_hosts.begin_trust_attempt("runner-01", "192.0.2.42")

    known_hosts.finalize_failed_trust_attempt(
        "runner-01", "192.0.2.42", accept_new_authorized=authorization
    )

    assert (
        json.loads(paths.known_host_targets.read_text())["hosts"]["runner-01"]["trust"]
        == "new"
    )
    assert known_hosts.begin_trust_attempt("runner-01", "192.0.2.42") is True


def test_failed_attempt_with_visible_key_commits_trust(paths):
    known_hosts = KnownHosts(RecordingProcess(), paths)
    known_hosts.remember("runner-01", "192.0.2.42")
    authorization = known_hosts.begin_trust_attempt("runner-01", "192.0.2.42")
    paths.known_hosts.write_text("immurtable-host-runner-01 ssh-ed25519 key-v1\n")

    known_hosts.finalize_failed_trust_attempt(
        "runner-01", "192.0.2.42", accept_new_authorized=authorization
    )

    assert (
        json.loads(paths.known_host_targets.read_text())["hosts"]["runner-01"]["trust"]
        == "trusted"
    )


def test_confirmed_cleanup_resets_trust_for_recreated_target(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.42")
    known_hosts.begin_trust_attempt("runner-01", "192.0.2.42")
    paths.known_hosts.write_text("immurtable-host-runner-01 ssh-ed25519 key-v1\n")
    known_hosts.commit_accepted_trust("runner-01", "192.0.2.42")

    known_hosts.remove_host("runner-01")
    known_hosts.remember("runner-01", "192.0.2.42")

    assert known_hosts.begin_trust_attempt("runner-01", "192.0.2.42") is True


@pytest.mark.parametrize("bad_state", ["unknown", None, 1, {"state": "trusted"}])
def test_malformed_trust_state_fails_closed(paths, bad_state):
    known_hosts = KnownHosts(RecordingProcess(), paths)
    known_hosts.remember("runner-01", "192.0.2.42")
    data = json.loads(paths.known_host_targets.read_text())
    data["hosts"]["runner-01"]["trust"] = bad_state
    paths.known_host_targets.write_text(json.dumps(data))

    with pytest.raises(DeploymentError):
        known_hosts.begin_trust_attempt("runner-01", "192.0.2.42")


def test_legacy_target_registry_does_not_authorize_accept_new(paths):
    known_hosts = KnownHosts(RecordingProcess(), paths)
    known_hosts.remember("runner-01", "192.0.2.42")
    paths.known_host_targets.write_text(
        json.dumps({"hosts": {"runner-01": ["192.0.2.42"]}})
    )

    with pytest.raises(DeploymentError):
        known_hosts.begin_trust_attempt("runner-01", "192.0.2.42")


def test_deployer_uses_strict_host_key_checking(paths):
    process = RebootProcess()
    NixosDeployer(process, paths).deploy(
        "runner-01", "/nix/store/desired-system", "192.0.2.42"
    )

    options = shlex.split(process.calls[1][1]["env"]["NIX_SSHOPTS"])
    assert "StrictHostKeyChecking=yes" in options
    assert "StrictHostKeyChecking=accept-new" not in options


def test_first_use_authorization_is_consumed_for_the_whole_host(paths):
    known_hosts = KnownHosts(RecordingProcess(), paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    assert known_hosts.begin_trust_attempt("runner-01", "192.0.2.10")
    known_hosts.remember("runner-01", "192.0.2.11")

    assert not known_hosts.begin_trust_attempt("runner-01", "192.0.2.11")
    known_hosts.finalize_failed_trust_attempt(
        "runner-01", "192.0.2.11", accept_new_authorized=False
    )
    assert not known_hosts.begin_trust_attempt("runner-01", "192.0.2.10")


def test_alias_cleanup_removes_hashed_identity_and_owned_ip_entries(paths):
    known_hosts = KnownHosts(ProcessRunner(), paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    known_hosts.remember("runner-02", "192.0.2.20")
    paths.known_hosts.write_text(
        "immurtable-host-runner-01 ssh-ed25519 key-v1\n"
        "192.0.2.10 ssh-ed25519 key-v1\n"
        "192.0.2.11 ssh-ed25519 key-v1\n"
        "immurtable-host-runner-02 ssh-ed25519 key-other\n"
        "192.0.2.20 ssh-ed25519 key-other\n"
    )
    subprocess.run(
        ["ssh-keygen", "-H", "-f", str(paths.known_hosts)],
        capture_output=True,
        check=True,
    )

    known_hosts.remove_host("runner-01", ["192.0.2.11"])

    for identity, present in (
        ("immurtable-host-runner-01", False),
        ("192.0.2.10", False),
        ("192.0.2.11", False),
        ("immurtable-host-runner-02", True),
        ("192.0.2.20", True),
    ):
        lookup = subprocess.run(
            ["ssh-keygen", "-F", identity, "-f", str(paths.known_hosts)],
            capture_output=True,
            check=False,
        )
        assert lookup.returncode == (0 if present else 1)
    assert target_registry(paths) == {"hosts": {"runner-02": ["192.0.2.20"]}}


def test_ip_scoped_v2_registry_fails_closed_without_removal(paths):
    process = RewritingProcess()
    known_hosts = KnownHosts(process, paths)
    known_hosts.remember("runner-01", "192.0.2.10")
    paths.known_host_targets.write_text(
        json.dumps({"version": 2, "hosts": {"runner-01": {"192.0.2.10": "trusted"}}})
    )
    before = paths.known_host_targets.read_bytes()

    with pytest.raises(DeploymentError):
        known_hosts.remember("runner-01", "192.0.2.11")
    with pytest.raises(DeploymentError):
        known_hosts.remove_host("runner-01")
    assert paths.known_host_targets.read_bytes() == before
    assert process.calls == []
