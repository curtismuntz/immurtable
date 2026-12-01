"""Workflow transitions using real clients/state and fake external commands."""

import json
import os
import shlex
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from immurtable.deploy import DeploymentError, KnownHosts, NixosDeployer, SshWaiter
from immurtable.models import DeploymentRecord, DeploymentTarget, PlanChanges
from immurtable.nix import NixClient, NixPlanEntry
from immurtable.process import CommandError
from immurtable.state import (
    ApplyJournal,
    DeploymentState,
    LockHeldError,
    NixStoreRoots,
    WorkspaceLock,
    WorkspacePaths,
)
from immurtable.tofu import OpenTofuClient
from immurtable.workflow import Workflow, WorkflowError, format_nix_plan_entry


def target_registry(paths):
    """Projects ownership while requiring the strict trust schema."""
    data = json.loads(paths.known_host_targets.read_text())
    assert data["version"] == 3
    return {
        "hosts": {
            host: sorted(record["targets"]) for host, record in data["hosts"].items()
        }
    }


class ExternalCommands:
    """Models command artifacts while leaving all Python services real."""

    def __init__(self, paths, manifest_path):
        self.paths = paths
        self.manifest_path = manifest_path
        self.calls = []
        self.actions = {}
        self.targets = {"runner-01": "192.0.2.10"}
        self.output_exists = True
        self.host_keys = {}
        self.fail_apply = False
        self.fail_diff = False
        self.fail_target = None
        self.probe_error = None
        self.fail_after_accept = False
        self.reboot_stalls = False
        self.post_boot_system = None
        self.boot_counts = {}
        self.before_command = lambda argv: None
        self.after_apply = lambda: None
        self.after_probe = lambda: None

    def run(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append((argv, kwargs))
        self.before_command(argv)
        output = ""
        if argv[:2] == ["nix", "build"]:
            if "--print-out-paths" in argv:
                if "--out-link" in argv:
                    root = Path(argv[argv.index("--out-link") + 1])
                    root.unlink(missing_ok=True)
                    root.symlink_to(self.manifest_path)
                output = str(self.manifest_path) + "\n"
        elif argv[:2] == ["nix", "eval"]:
            output = "{}"
        elif argv[:3] == ["nix", "store", "diff-closures"]:
            if self.fail_diff:
                raise CommandError("closure diff failed")
            output = "package: old -> new\n"
        elif argv[:2] == ["tofu", "plan"]:
            for option in argv:
                if option.startswith("-out="):
                    Path(option.removeprefix("-out=")).write_bytes(b"sensitive plan")
        elif argv[:2] == ["tofu", "show"]:
            output = json.dumps(
                {
                    "resource_changes": [
                        {
                            "address": "proxmox_virtual_environment_vm.host_"
                            + host.replace("-", "_"),
                            "change": {"actions": actions},
                        }
                        for host, actions in self.actions.items()
                    ]
                }
            )
        elif argv[:2] == ["tofu", "apply"]:
            assert Path(argv[-1]).read_bytes() == b"sensitive plan"
            assert ApplyJournal(self.paths.journal).load() is not None
            if self.fail_apply:
                raise CommandError("infrastructure apply failed")
            self.after_apply()
        elif argv[:2] == ["tofu", "output"]:
            targets = {
                host: {
                    "resourceAddress": "proxmox_virtual_environment_vm.host_"
                    + host.replace("-", "_"),
                    "vmId": 100 + index,
                    "ipv4Addresses": [[address]] if address is not None else [],
                }
                for index, (host, address) in enumerate(self.targets.items())
            }
            if argv == ["tofu", "output", "-json"]:
                output = json.dumps(
                    {
                        "deployment_targets": {
                            "sensitive": False,
                            "type": [
                                "map",
                                [
                                    "object",
                                    {
                                        "resourceAddress": "string",
                                        "vmId": "number",
                                        "ipv4Addresses": ["list", ["list", "string"]],
                                    },
                                ],
                            ],
                            "value": targets,
                        }
                    }
                    if self.output_exists
                    else {}
                )
            elif not self.output_exists:
                raise CommandError("named deployment_targets output is absent")
            else:
                output = json.dumps(targets)
        elif argv[0] == "nix-store":
            Path(argv[-1]).unlink(missing_ok=True)
            Path(argv[-1]).symlink_to(argv[2])
        elif argv[0] == "nixos-rebuild":
            options = shlex.split(kwargs["env"]["NIX_SSHOPTS"])
            assert "StrictHostKeyChecking=yes" in options
            if argv[argv.index("--target-host") + 1] == self.fail_target:
                raise CommandError("activation failed")
        elif argv[0] == "ssh-keygen":
            known_hosts = Path(argv[2])
            lines = known_hosts.read_text().splitlines(keepends=True)
            known_hosts.write_text(
                "".join(line for line in lines if not line.startswith(f"{argv[-1]} "))
            )
        elif argv[0] == "ssh":
            if self.probe_error is not None and not self.fail_after_accept:
                raise self.probe_error
            target = argv[-2].split("@", 1)[1]
            identity = next(
                (
                    option.removeprefix("HostKeyAlias=")
                    for option in argv
                    if option.startswith("HostKeyAlias=")
                ),
                target,
            )
            key = self.host_keys.get(target, "key-v1")
            lines = self.paths.known_hosts.read_text().splitlines()
            previous = [line for line in lines if line.startswith(f"{identity} ")]
            accepted = f"{identity} ssh-ed25519 {key}"
            if previous and previous != [accepted]:
                raise CommandError("stale SSH key")
            if not previous:
                if "StrictHostKeyChecking=accept-new" not in argv:
                    assert "StrictHostKeyChecking=yes" in argv
                    raise CommandError("strict SSH rejects unknown key")
                self.paths.known_hosts.write_text("\n".join([*lines, accepted]) + "\n")
            if argv[-1] == "true":
                self.after_probe()
            if self.probe_error is not None:
                raise self.probe_error
            if argv[-1] == "sudo systemctl reboot --no-block":
                if not self.reboot_stalls:
                    self.boot_counts[target] = self.boot_counts.get(target, 0) + 1
            elif argv[-1] == "cat /proc/sys/kernel/random/boot_id":
                digit = self.boot_counts.get(target, 0) + 1
                output = f"{digit:08x}-1111-4111-8111-111111111111\n"
            elif argv[-1] == "readlink /run/current-system":
                host = next(
                    host for host, address in self.targets.items() if address == target
                )
                output = (
                    self.post_boot_system
                    or json.loads(self.manifest_path.read_text())["hosts"][host][
                        "closure"
                    ]
                ) + "\n"
            elif argv[-1] == "hostname":
                output = (
                    next(
                        host
                        for host, address in self.targets.items()
                        if address == target
                    )
                    + "\n"
                )
        elif argv[:2] not in (["tofu", "init"], ["tofu", "validate"]):
            raise AssertionError(f"unexpected command: {argv}")
        return SimpleNamespace(stdout=output)


@pytest.fixture
def services(tmp_path, monkeypatch):
    elapsed = [0]

    def advance_time(seconds):
        elapsed[0] += seconds

    monkeypatch.setattr(
        "immurtable.deploy.time",
        SimpleNamespace(
            monotonic=lambda: elapsed[0],
            sleep=advance_time,
        ),
    )
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "test-token")
    (tmp_path / ".git").mkdir()
    flake = tmp_path / "deployments/example"
    flake.mkdir(parents=True)
    (flake / "flake.nix").write_text("{}")
    paths = WorkspacePaths.from_flake_dir(tmp_path / "deployments/example")
    manifest_path = tmp_path / "manifest.json"
    manifest = {
        "bootstrapImage": "/nix/store/image",
        "terraformConfig": "/nix/store/terraform",
        "hosts": {
            "runner-01": {
                "closure": "/nix/store/same",
                "resourceAddress": "proxmox_virtual_environment_vm.host_runner_01",
            },
        },
    }
    manifest_path.write_text(json.dumps(manifest))
    process = ExternalCommands(paths, manifest_path)
    state = DeploymentState(paths, NixStoreRoots(process))
    journal = ApplyJournal(paths.journal)
    nix = NixClient(process, paths)
    tofu = OpenTofuClient(process, paths)
    workflow = Workflow(
        nix=nix,
        tofu=tofu,
        state=state,
        journal=journal,
        lock=WorkspaceLock(paths.lock),
        known_hosts=KnownHosts(process, paths),
        waiter=SshWaiter(process, paths),
        deployer=NixosDeployer(process, paths),
    )
    yield SimpleNamespace(
        workflow=workflow,
        process=process,
        paths=paths,
        state=state,
        journal=journal,
        nix=nix,
        tofu=tofu,
        manifest=manifest,
        manifest_path=manifest_path,
    )
    assert not paths.manifest_root.is_symlink()


def commands(services, executable):
    return [argv for argv, _ in services.process.calls if argv[0] == executable]


def test_only_manifest_publisher_inherits_held_workspace_lock(services):
    selected = []

    def confirm(_):
        selected.append(services.workflow.lock.descriptor_for(services.paths.lock))
        return "yes"

    assert services.workflow.apply(confirm) == 0
    publishers = []
    for argv, kwargs in services.process.calls:
        if "--out-link" in argv:
            assert kwargs["pass_fds"] == tuple(selected)
            publishers.append(argv)
        else:
            assert "pass_fds" not in kwargs
    assert len(publishers) == 1


def seed_current(services, host="runner-01", closure="/nix/store/same"):
    services.state.advance(host, closure, "192.0.2.9")
    services.process.calls.clear()


@pytest.mark.parametrize("operation", ["plan", "apply"])
def test_retained_roots_are_registered_under_lock_before_validation(
    services, monkeypatch, operation
):
    seed_current(services)
    root = services.paths.profiles / ".runner-01-1-link"

    def observe(argv):
        with pytest.raises(LockHeldError), WorkspaceLock(services.paths.lock):
            pass

    def stop_after_registration():
        assert commands(services, "nix-store") == [
            ["nix-store", "--realise", "/nix/store/same", "--add-root", str(root)]
        ]
        assert root.readlink() == Path("/nix/store/same")
        raise RuntimeError("stop before external workflow")

    services.process.before_command = observe
    monkeypatch.setattr(services.workflow, "validate", stop_after_registration)
    with pytest.raises(RuntimeError, match="stop before external workflow"):
        if operation == "apply":
            services.workflow.apply(lambda _: "no")
        else:
            services.workflow.plan()


@pytest.mark.parametrize("operation", ["plan", "apply"])
def test_failed_root_registration_stops_before_validation(services, operation):
    seed_current(services)

    def fail_registration(argv):
        assert argv[0] == "nix-store"
        raise CommandError("root registration failed")

    services.process.before_command = fail_registration
    with pytest.raises(CommandError, match="root registration failed"):
        if operation == "apply":
            services.workflow.apply(lambda _: "yes")
        else:
            services.workflow.plan()

    assert len(services.process.calls) == 1
    assert services.state.current("runner-01").closure == "/nix/store/same"


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "decline",
        "materialize",
        "initialize",
        "create_saved_plan",
        "plan",
        "format",
        "input",
        "apply_saved_plan",
        "deployment_targets",
        "recover_pending_actions",
        "remember",
        "begin_trust_attempt",
        "commit_accepted_trust",
        "retain",
        "wait",
        "deploy",
        "advance",
        "interrupt",
        "interrupt-deploy",
    ],
)
def test_apply_holds_manifest_root_until_last_consumer_and_releases_it(
    services, monkeypatch, failure
):
    root = services.paths.state / "deployment-manifest"
    visited = []

    def observe(name, operation):
        def call(*args, **kwargs):
            assert root.is_symlink()
            assert root.readlink() == services.manifest_path
            with pytest.raises(LockHeldError), WorkspaceLock(services.paths.lock):
                pass
            visited.append(name)
            if name == failure:
                raise OSError("selected failure")
            if name == "input" and failure == "interrupt":
                raise KeyboardInterrupt
            if name == "deploy" and failure == "interrupt-deploy":
                raise KeyboardInterrupt
            return operation(*args, **kwargs)

        return call

    for service, names in [
        (
            services.tofu,
            [
                "materialize",
                "initialize",
                "create_saved_plan",
                "apply_saved_plan",
                "deployment_targets",
            ],
        ),
        (services.nix, ["plan"]),
        (services.workflow, ["recover_pending_actions"]),
        (
            services.workflow.known_hosts,
            ["remember", "begin_trust_attempt", "commit_accepted_trust", "retain"],
        ),
        (services.workflow.waiter, ["wait"]),
        (services.workflow.deployer, ["deploy"]),
        (services.state, ["advance"]),
    ]:
        for name in names:
            monkeypatch.setattr(service, name, observe(name, getattr(service, name)))
    monkeypatch.setattr(
        "immurtable.workflow.format_nix_plan_entry",
        observe("format", format_nix_plan_entry),
    )
    input_fn = observe("input", lambda _: "no" if failure == "decline" else "yes")
    if failure in (None, "decline"):
        assert services.workflow.apply(input_fn) == (1 if failure == "decline" else 0)
        assert visited[-1] == ("input" if failure == "decline" else "advance")
    else:
        with pytest.raises(
            KeyboardInterrupt if failure.startswith("interrupt") else OSError,
            match=None if failure.startswith("interrupt") else "selected failure",
        ):
            services.workflow.apply(input_fn)
        assert visited[-1] == {"interrupt": "input", "interrupt-deploy": "deploy"}.get(
            failure, failure
        )
    assert not root.is_symlink()
    with WorkspaceLock(services.paths.lock):
        pass


@pytest.mark.parametrize(
    "failure", [None, "materialize", "tofu-plan", "plan", "format"]
)
def test_plan_releases_manifest_after_calculation_and_printing(
    services, monkeypatch, failure
):
    root = services.paths.state / "deployment-manifest"
    seen = []

    def observe(name, operation):
        def call(*args, **kwargs):
            assert root.readlink() == services.manifest_path
            seen.append(name)
            if name == failure:
                raise OSError("selected failure")
            return operation(*args, **kwargs)

        return call

    for service, name in [(services.tofu, "materialize"), (services.nix, "plan")]:
        monkeypatch.setattr(service, name, observe(name, getattr(service, name)))
    monkeypatch.setattr(services.tofu, "plan", observe("tofu-plan", services.tofu.plan))
    monkeypatch.setattr(
        "immurtable.workflow.format_nix_plan_entry",
        observe("format", format_nix_plan_entry),
    )
    if failure:
        with pytest.raises(OSError, match="selected failure"):
            services.workflow.plan()
    else:
        assert services.workflow.plan() == 0
        assert seen == ["materialize", "tofu-plan", "plan", "format"]
    assert not root.is_symlink()


def test_manifest_cleanup_is_durable_before_releasing_workspace_lock(
    services, monkeypatch
):
    root = services.paths.manifest_root
    events = []
    unlink = Path.unlink
    sync = os.fsync

    def observe_unlink(path, *args, **kwargs):
        if path == root and root.is_symlink():
            with pytest.raises(LockHeldError), WorkspaceLock(services.paths.lock):
                pass
            events.append("unlink")
        return unlink(path, *args, **kwargs)

    def observe_sync(descriptor):
        if events and Path(os.readlink(f"/proc/self/fd/{descriptor}")) == root.parent:
            assert not root.is_symlink()
            with pytest.raises(LockHeldError), WorkspaceLock(services.paths.lock):
                pass
            events.append("sync")
        sync(descriptor)

    monkeypatch.setattr(Path, "unlink", observe_unlink)
    monkeypatch.setattr(os, "fsync", observe_sync)
    assert services.workflow.apply(lambda _: "no") == 1
    assert events == ["unlink", "sync"]


@pytest.mark.parametrize("actions", [["create"], ["delete", "create"]])
def test_create_or_replace_forces_unchanged_closure_and_removes_old_key(
    services, actions
):
    seed_current(services)
    services.process.actions = {"runner-01": actions}
    assert services.workflow.apply(lambda _: "yes") == 0
    assert commands(services, "ssh-keygen")[0][-2:] == ["-R", "192.0.2.9"]
    assert commands(services, "nixos-rebuild")[0][2:4] == [
        "--store-path",
        "/nix/store/same",
    ]
    assert services.state.current("runner-01") == DeploymentRecord(
        "/nix/store/same", "192.0.2.10"
    )
    assert services.journal.load() is None
    assert not services.tofu.saved_plan.exists()


def test_apply_advances_state_only_after_reboot_and_post_boot_checks(
    services, monkeypatch
):
    observed = []
    original = services.state.advance

    def advance_after_verification(*args):
        remote = [argv[-1] for argv in commands(services, "ssh")]
        assert remote[-3:] == [
            "cat /proc/sys/kernel/random/boot_id",
            "readlink /run/current-system",
            "hostname",
        ]
        observed.extend(remote)
        return original(*args)

    monkeypatch.setattr(services.state, "advance", advance_after_verification)
    assert services.workflow.apply(lambda _: "yes") == 0
    assert observed.index("sudo systemctl reboot --no-block") < observed.index(
        "readlink /run/current-system"
    )
    assert commands(services, "nixos-rebuild")[0][1] == "boot"


@pytest.mark.parametrize("failure", ["reboot_stalls", "post_boot_system"])
def test_apply_does_not_advance_state_when_reboot_or_verification_fails(
    services, failure
):
    setattr(
        services.process,
        failure,
        True if failure == "reboot_stalls" else "/nix/store/wrong-system",
    )

    with pytest.raises(DeploymentError):
        services.workflow.apply(lambda _: "yes")

    assert services.state.current("runner-01") is None
    assert not (services.paths.profiles / "runner-01").exists()
    assert commands(services, "nixos-rebuild")[0][1] == "boot"


@pytest.mark.parametrize("answer", ["no", "", "Yes", "yes ", " yes"])
def test_decline_discards_real_saved_plan_without_applying(services, answer):
    def decline(prompt):
        assert prompt == "Apply this plan? Type yes: "
        assert services.tofu.saved_plan.read_bytes() == b"sensitive plan"
        return answer

    assert services.workflow.apply(decline) == 1
    assert not services.tofu.saved_plan.exists()
    assert not services.paths.journal.exists()
    assert not commands(services, "ssh")
    assert not commands(services, "nixos-rebuild")
    assert not any(argv[:2] == ["tofu", "apply"] for argv, _ in services.process.calls)


@pytest.mark.parametrize("failure", ["diff", "format", "input", "interrupt", "journal"])
def test_pre_apply_errors_discard_real_saved_plan(services, monkeypatch, failure):
    seed_current(services, closure="/nix/store/old")

    def fail(*args, **kwargs):
        assert services.tofu.saved_plan.is_file()
        raise OSError("intermediate failure")

    input_fn = lambda _: "yes"
    expected = (OSError, CommandError)
    if failure == "diff":
        services.process.fail_diff = True
    elif failure == "format":
        monkeypatch.setattr("immurtable.workflow.format_nix_plan_entry", fail)
    elif failure == "input":
        input_fn = fail
    elif failure == "interrupt":

        def interrupt(_):
            raise KeyboardInterrupt

        input_fn = interrupt
        expected = KeyboardInterrupt
    else:
        monkeypatch.setattr(services.journal, "save", fail)

    with pytest.raises(expected):
        services.workflow.apply(input_fn)
    assert not services.tofu.saved_plan.exists()
    assert not commands(services, "ssh")
    assert not any(argv[:2] == ["tofu", "apply"] for argv, _ in services.process.calls)
    assert services.state.current("runner-01").closure == "/nix/store/old"


def test_infrastructure_failure_preserves_deletion_and_pending_replacement(services):
    seed_current(services)
    seed_current(services, "old-runner")
    services.process.actions = {
        "runner-01": ["delete", "create"],
        "old-runner": ["delete"],
    }
    services.process.fail_apply = True
    with pytest.raises(CommandError, match="infrastructure apply"):
        services.workflow.apply(lambda _: "yes")
    assert services.state.current("runner-01") is not None
    assert services.state.current("old-runner") is not None
    assert services.journal.load() == PlanChanges(
        replaced=frozenset({"runner-01"}),
        deleted=frozenset({"old-runner"}),
    )
    assert not commands(services, "ssh")
    assert not commands(services, "ssh-keygen")
    assert not commands(services, "nixos-rebuild")
    assert not services.tofu.saved_plan.exists()


def test_successful_deletion_prunes_all_host_generations(services):
    seed_current(services, "old-runner")
    services.process.actions = {"old-runner": ["delete"]}
    assert services.workflow.apply(lambda _: "yes") == 0
    assert services.state.current("old-runner") is None
    assert not list(services.paths.profiles.glob(".old-runner-*"))


def test_pending_replacement_recovery_is_idempotent(services):
    seed_current(services)
    services.journal.save(PlanChanges(replaced=frozenset({"runner-01"})))
    services.workflow.recover_pending_actions({})
    services.workflow.recover_pending_actions({})
    assert services.state.current("runner-01") is None
    assert [argv[-1] for argv in commands(services, "ssh-keygen")] == [
        "192.0.2.9",
        "immurtable-host-runner-01",
    ]
    assert services.journal.load() is None


def test_recovery_preserves_deletion_still_in_current_outputs(services):
    seed_current(services, "old-runner")
    services.journal.save(PlanChanges(deleted=frozenset({"old-runner"})))
    services.workflow.recover_pending_actions(
        {"old-runner": DeploymentTarget(101, "192.0.2.9")}
    )
    assert services.state.current("old-runner") is not None
    assert services.journal.load() == PlanChanges(deleted=frozenset({"old-runner"}))


def test_recovery_failure_retains_journal_for_retry(services, monkeypatch):
    seed_current(services)
    changes = PlanChanges(created=frozenset({"runner-01"}))
    services.journal.save(changes)

    def fail(_):
        raise OSError("cannot remove key")

    monkeypatch.setattr(services.workflow.known_hosts, "remove", fail)
    with pytest.raises(OSError):
        services.workflow.recover_pending_actions({})
    assert services.journal.load() == changes
    assert services.state.current("runner-01") is not None


def test_apply_recovers_pending_actions_after_init_before_new_plan(services):
    seed_current(services)
    services.journal.save(PlanChanges(replaced=frozenset({"runner-01"})))
    assert services.workflow.apply(lambda _: "yes") == 0
    calls = [argv[:2] for argv, _ in services.process.calls]
    initialize = calls.index(["tofu", "init"], calls.index(["tofu", "validate"]))
    output = calls.index(["tofu", "output"])
    remove_key = next(i for i, argv in enumerate(calls) if argv[0] == "ssh-keygen")
    assert initialize < output < remove_key < calls.index(["tofu", "plan"])
    assert len(commands(services, "nixos-rebuild")) == 1


def test_noop_skips_all_ssh_and_profile_advancement(services):
    seed_current(services)
    original = (services.paths.profiles / "runner-01").readlink()
    assert services.workflow.apply(lambda _: "yes") == 0
    assert not commands(services, "ssh")
    assert not commands(services, "ssh-keygen")
    assert not commands(services, "nixos-rebuild")
    assert (services.paths.profiles / "runner-01").readlink() == original


@pytest.mark.parametrize("failed_host", [None, "runner-02"])
def test_sorted_deployments_advance_only_successes_and_stop_on_failure(
    services, failed_host
):
    for number in [3, 1, 2]:
        host = f"runner-0{number}"
        services.manifest["hosts"][host] = {
            "closure": f"/nix/store/system-{number}",
            "resourceAddress": f"proxmox_virtual_environment_vm.host_runner_0{number}",
        }
        services.process.targets[host] = f"192.0.2.{number}"
        seed_current(services, host, "/nix/store/old")
    services.manifest_path.write_text(json.dumps(services.manifest))
    services.process.fail_target = "immurtable@192.0.2.2" if failed_host else None

    def verify_commit_boundary(argv):
        if argv[0] == "nixos-rebuild" or (
            argv[0] == "nix-store" and not Path(argv[-1]).is_symlink()
        ):
            assert (services.paths.state / "deployment-manifest").is_symlink()
        if argv[0] == "nixos-rebuild":
            assert services.journal.load() is None
            assert not services.tofu.saved_plan.exists()
            target = argv[argv.index("--target-host") + 1]
            if target == "immurtable@192.0.2.2":
                assert (
                    services.state.current("runner-01").closure == "/nix/store/system-1"
                )
                assert services.state.current("runner-02").closure == "/nix/store/old"

    services.process.before_command = verify_commit_boundary
    if failed_host:
        with pytest.raises(CommandError, match="activation failed"):
            services.workflow.apply(lambda _: "yes")
    else:
        assert services.workflow.apply(lambda _: "yes") == 0
    deployments = commands(services, "nixos-rebuild")
    assert not (services.paths.state / "deployment-manifest").is_symlink()
    assert [argv[3] for argv in deployments] == (
        ["/nix/store/system-1", "/nix/store/system-2"]
        if failed_host
        else ["/nix/store/system-1", "/nix/store/system-2", "/nix/store/system-3"]
    )
    assert services.state.current("runner-01").closure == "/nix/store/system-1"
    assert services.state.current("runner-02").closure == (
        "/nix/store/old" if failed_host else "/nix/store/system-2"
    )
    assert services.state.current("runner-03").closure == (
        "/nix/store/old" if failed_host else "/nix/store/system-3"
    )


def test_failed_replacement_activation_retains_retry_intent(services):
    seed_current(services)
    services.process.actions = {"runner-01": ["delete", "create"]}
    services.process.fail_target = "immurtable@192.0.2.10"
    with pytest.raises(CommandError):
        services.workflow.apply(lambda _: "yes")
    assert services.state.current("runner-01") is None
    assert services.journal.load() is None
    services.process.actions = {}
    services.process.fail_target = None
    assert services.workflow.apply(lambda _: "yes") == 0
    assert services.state.current("runner-01").closure == "/nix/store/same"


def test_missing_deployment_target_is_a_domain_error(services):
    services.process.targets = {}
    with pytest.raises(WorkflowError, match="runner-01"):
        services.workflow.apply(lambda _: "yes")
    assert services.state.current("runner-01") is None
    assert not commands(services, "ssh")


def test_plan_sorts_entries_without_ssh_or_journal_recovery(services, capsys):
    seed_current(services, "aaa-old")
    services.journal.save(PlanChanges(replaced=frozenset({"aaa-old"})))
    assert services.workflow.plan() == 0
    assert capsys.readouterr().out.splitlines() == [
        "aaa-old: removed",
        "runner-01: initial",
    ]
    assert not commands(services, "ssh")
    assert not commands(services, "ssh-keygen")
    assert not commands(services, "nixos-rebuild")
    assert services.journal.load() is not None
    assert services.state.current("aaa-old") is not None
    assert not services.tofu.saved_plan.exists()


@pytest.mark.parametrize("operation", ["plan", "apply"])
def test_mutating_workflows_take_lock_before_any_command(services, operation):
    with WorkspaceLock(services.paths.lock), pytest.raises(LockHeldError):
        if operation == "apply":
            services.workflow.apply(lambda _: "yes")
        else:
            services.workflow.plan()
    assert not services.process.calls


def test_validate_needs_no_credentials_or_workspace_state(services, monkeypatch):
    monkeypatch.delenv("TF_VAR_proxmox_api_token")
    assert services.workflow.validate() == 0
    assert not services.paths.state.exists()
    assert commands(services, "tofu") == [
        ["tofu", "init", "-backend=false", "-input=false"],
        ["tofu", "validate"],
    ]
    assert not any("--print-out-paths" in argv for argv, _ in services.process.calls)


def test_validate_does_not_take_workspace_lock(services, monkeypatch):
    monkeypatch.delenv("TF_VAR_proxmox_api_token")
    with WorkspaceLock(services.paths.lock):
        assert services.workflow.validate() == 0


def test_plan_formatter_preserves_diff_and_removes_trailing_newline():
    assert (
        format_nix_plan_entry(NixPlanEntry("runner-01", "changed", "old -> new\n"))
        == "runner-01: changed\nold -> new"
    )
    assert (
        format_nix_plan_entry(NixPlanEntry("runner-01", "initial"))
        == "runner-01: initial"
    )


def test_first_failed_apply_retries_without_named_output(services):
    services.process.actions = {"runner-01": ["create"]}
    services.process.output_exists = False
    services.process.fail_apply = True
    with pytest.raises(CommandError, match="infrastructure apply"):
        services.workflow.apply(lambda _: "yes")
    assert services.journal.load().created == frozenset({"runner-01"})

    services.process.fail_apply = False
    services.process.after_apply = lambda: setattr(
        services.process, "output_exists", True
    )
    assert services.workflow.apply(lambda _: "yes") == 0
    assert services.state.current("runner-01") == DeploymentRecord(
        "/nix/store/same", "192.0.2.10"
    )
    assert services.journal.load() is None


def test_recovery_ignores_incomplete_addresses_until_apply_refreshes_them(services):
    seed_current(services)
    services.journal.save(PlanChanges(replaced=frozenset({"runner-01"})))
    services.process.targets = {"runner-01": None}
    services.process.after_apply = lambda: setattr(
        services.process, "targets", {"runner-01": "192.0.2.10"}
    )
    assert services.workflow.apply(lambda _: "yes") == 0
    assert services.state.current("runner-01").target == "192.0.2.10"
    assert len(commands(services, "nixos-rebuild")) == 1


@pytest.mark.parametrize("membership", [None, frozenset({"old-runner"})])
def test_recovery_consumes_replacement_but_preserves_uncertain_deletion(
    services, membership
):
    seed_current(services)
    seed_current(services, "old-runner")
    services.journal.save(
        PlanChanges(
            replaced=frozenset({"runner-01"}), deleted=frozenset({"old-runner"})
        )
    )
    services.workflow.recover_pending_actions(membership)
    assert services.state.current("runner-01") is None
    assert services.state.current("old-runner") is not None
    assert services.journal.load() == PlanChanges(deleted=frozenset({"old-runner"}))


def test_stale_deletion_survives_no_delete_plan_until_output_refresh(services):
    seed_current(services, "old-runner")
    services.journal.save(PlanChanges(deleted=frozenset({"old-runner"})))
    services.process.targets["old-runner"] = "192.0.2.9"
    services.process.actions = {"runner-01": ["create"]}

    def check_journal_before_apply(argv):
        if argv[:2] == ["tofu", "apply"]:
            assert services.journal.load() == PlanChanges(
                created=frozenset({"runner-01"}), deleted=frozenset({"old-runner"})
            )

    services.process.before_command = check_journal_before_apply
    services.process.after_apply = lambda: setattr(
        services.process, "targets", {"runner-01": "192.0.2.10"}
    )
    assert services.workflow.apply(lambda _: "yes") == 0
    assert services.state.current("old-runner") is None
    assert not list(services.paths.profiles.glob(".old-runner-*"))
    assert services.journal.load() is None


def test_decline_preserves_uncertain_deletion_and_discards_new_plan(services):
    seed_current(services, "old-runner")
    services.journal.save(PlanChanges(deleted=frozenset({"old-runner"})))
    services.process.output_exists = False
    assert services.workflow.apply(lambda _: "no") == 1
    assert services.journal.load() == PlanChanges(deleted=frozenset({"old-runner"}))
    assert services.state.current("old-runner") is not None
    assert not services.tofu.saved_plan.exists()


def test_delete_then_recreate_same_address_replaces_accepted_key(services):
    assert services.workflow.apply(lambda _: "yes") == 0
    host = services.manifest["hosts"].pop("runner-01")
    services.manifest_path.write_text(json.dumps(services.manifest))
    services.process.targets = {}
    services.process.actions = {"runner-01": ["delete"]}
    assert services.workflow.apply(lambda _: "yes") == 0
    assert services.state.current("runner-01") is None
    assert services.paths.known_hosts.read_text() == ""

    services.manifest["hosts"]["runner-01"] = host
    services.manifest_path.write_text(json.dumps(services.manifest))
    services.process.targets = {"runner-01": "192.0.2.10"}
    services.process.actions = {"runner-01": ["create"]}
    services.process.host_keys["192.0.2.10"] = "key-v2"
    assert services.workflow.apply(lambda _: "yes") == 0
    assert (
        services.paths.known_hosts.read_text()
        == "immurtable-host-runner-01 ssh-ed25519 key-v2\n"
    )
    assert services.state.current("runner-01").target == "192.0.2.10"


def test_failed_activation_then_replacement_cleans_key_without_profile(services):
    services.process.fail_target = "immurtable@192.0.2.10"
    with pytest.raises(CommandError, match="activation failed"):
        services.workflow.apply(lambda _: "yes")
    assert services.state.current("runner-01") is None
    assert (
        services.paths.known_hosts.read_text()
        == "immurtable-host-runner-01 ssh-ed25519 key-v1\n"
    )
    services.process.fail_target = None
    services.process.actions = {"runner-01": ["delete", "create"]}
    services.process.host_keys["192.0.2.10"] = "key-v2"
    assert services.workflow.apply(lambda _: "yes") == 0
    assert (
        services.paths.known_hosts.read_text()
        == "immurtable-host-runner-01 ssh-ed25519 key-v2\n"
    )
    assert services.state.current("runner-01").target == "192.0.2.10"


@pytest.mark.parametrize("action", ["replaced", "deleted"])
def test_key_sync_failure_preserves_journal_and_profile_until_retry(
    services, monkeypatch, action
):
    from immurtable import deploy

    seed_current(services)
    services.workflow.known_hosts.remember("runner-01", "192.0.2.10")
    services.paths.known_hosts.write_text("192.0.2.10 ssh-ed25519 old-key\n")
    changes = PlanChanges(**{action: frozenset({"runner-01"})})
    services.journal.save(changes)
    sync = deploy._sync_known_hosts

    def interrupted_sync(path, *, require_file=False):
        assert "old-key" not in path.read_text()
        raise DeploymentError("interrupted key sync")

    monkeypatch.setattr(deploy, "_sync_known_hosts", interrupted_sync)
    with pytest.raises(DeploymentError, match="interrupted key sync"):
        services.workflow.recover_pending_actions(frozenset())
    assert services.state.current("runner-01") is not None
    assert services.journal.load() == changes
    assert target_registry(services.paths) == {"hosts": {"runner-01": ["192.0.2.10"]}}
    monkeypatch.setattr(deploy, "_sync_known_hosts", sync)
    services.workflow.recover_pending_actions(frozenset())
    assert services.state.current("runner-01") is None
    assert services.journal.load() is None
    assert target_registry(services.paths) == {"hosts": {}}


def test_target_is_remembered_before_first_ssh_acceptance(services):
    def verify_registry(argv):
        if argv[0] == "ssh":
            assert target_registry(services.paths) == {
                "hosts": {"runner-01": ["192.0.2.10"]}
            }

    services.process.before_command = verify_registry
    assert services.workflow.apply(lambda _: "yes") == 0


def test_retain_cleanup_failure_prevents_profile_advance(services, monkeypatch):
    from immurtable import deploy

    seed_current(services, closure="/nix/store/old")
    services.workflow.known_hosts.remember("runner-01", "192.0.2.9")
    services.paths.known_hosts.write_text("192.0.2.9 ssh-ed25519 obsolete-key\n")
    sync = deploy._sync_known_hosts

    def interrupted_sync(path, *, require_file=False):
        if "obsolete-key" in path.read_text():
            return sync(path, require_file=require_file)
        assert commands(services, "nixos-rebuild")
        assert "obsolete-key" not in path.read_text()
        raise DeploymentError("interrupted retain cleanup")

    monkeypatch.setattr(deploy, "_sync_known_hosts", interrupted_sync)
    with pytest.raises(DeploymentError, match="interrupted retain cleanup"):
        services.workflow.apply(lambda _: "yes")
    assert services.state.current("runner-01").closure == "/nix/store/old"
    assert target_registry(services.paths) == {
        "hosts": {"runner-01": ["192.0.2.10", "192.0.2.9"]}
    }


@pytest.mark.parametrize("failed_sync", ["accepted-file", "accepted-directory"])
@pytest.mark.parametrize("changed_retry_key", [False, True])
def test_accepted_key_commit_boundary(
    services, monkeypatch, failed_sync, changed_retry_key
):
    """A new key must be durable before its first successful profile exists."""
    events = []
    watched = {}
    fail_once = True
    real_fsync = os.fsync
    real_advance = services.state.advance

    def observe_activation(argv):
        if argv[0] == "nixos-rebuild":
            # SSH has written the accepted key to this actual temporary inode.
            assert "ssh-ed25519" in services.paths.known_hosts.read_text()
            watched["file"] = services.paths.known_hosts.stat().st_ino
            watched["directory"] = services.paths.known_hosts.parent.stat().st_ino
            events.clear()

    def sync_boundary(descriptor):
        nonlocal fail_once
        metadata = os.fstat(descriptor)
        event = None
        if stat.S_ISREG(metadata.st_mode) and metadata.st_ino == watched.get("file"):
            event = "accepted-file"
        elif stat.S_ISDIR(metadata.st_mode) and metadata.st_ino == watched.get(
            "directory"
        ):
            event = "accepted-directory"
        if (
            event == failed_sync
            and fail_once
            and (event == "accepted-file" or "accepted-file" in events)
        ):
            fail_once = False
            raise OSError("interrupted accepted-key sync")
        real_fsync(descriptor)
        if event is not None:
            events.append(event)

    def commit_profile(host, closure, target):
        assert "accepted-file" in events, "accepted key inode was not synced"
        assert "accepted-directory" in events, "accepted key directory was not synced"
        assert events.index("accepted-file") < events.index("accepted-directory")
        events.append("advance")
        real_advance(host, closure, target)

    services.process.before_command = observe_activation
    monkeypatch.setattr(os, "fsync", sync_boundary)
    monkeypatch.setattr(services.state, "advance", commit_profile)

    with pytest.raises(DeploymentError, match="cannot sync known-hosts"):
        services.workflow.apply(lambda _: "yes")

    assert "advance" not in events
    assert services.state.current("runner-01") is None
    with (
        services.workflow.lock,
        services.nix.build_manifest(services.workflow.lock) as manifest,
    ):
        assert services.nix.plan(manifest, services.state) == (
            NixPlanEntry("runner-01", "initial"),
        )
    assert target_registry(services.paths) == {"hosts": {"runner-01": ["192.0.2.10"]}}
    assert (
        services.paths.known_hosts.read_text()
        == "immurtable-host-runner-01 ssh-ed25519 key-v1\n"
    )
    assert services.journal.load() is None
    assert not services.tofu.saved_plan.exists()
    assert not commands(services, "ssh-keygen")
    watched.clear()

    if changed_retry_key:
        services.process.host_keys["192.0.2.10"] = "key-v2"
        # No infrastructure action authorizes changing the accepted key.
        with pytest.raises(DeploymentError, match="not ready"):
            services.workflow.apply(lambda _: "yes")
        assert services.state.current("runner-01") is None
        assert len(commands(services, "nixos-rebuild")) == 1
        assert not commands(services, "ssh-keygen")
        assert (
            services.paths.known_hosts.read_text()
            == "immurtable-host-runner-01 ssh-ed25519 key-v1\n"
        )
        services.process.actions = {"runner-01": ["delete", "create"]}

    assert services.workflow.apply(lambda _: "yes") == 0
    assert not fail_once
    assert (
        events.index("accepted-file")
        < events.index("accepted-directory")
        < events.index("advance")
    )
    assert services.state.current("runner-01") == DeploymentRecord(
        "/nix/store/same", "192.0.2.10"
    )
    assert target_registry(services.paths) == {"hosts": {"runner-01": ["192.0.2.10"]}}
    expected_key = "key-v2" if changed_retry_key else "key-v1"
    assert (
        services.paths.known_hosts.read_text()
        == f"immurtable-host-runner-01 ssh-ed25519 {expected_key}\n"
    )


def trust_state(services):
    return json.loads(services.paths.known_host_targets.read_text())["hosts"][
        "runner-01"
    ]["trust"]


@pytest.mark.parametrize("visible_key", [False, True])
def test_readiness_failure_resolves_only_live_first_use(services, visible_key):
    services.process.probe_error = CommandError("probe failed")
    services.process.fail_after_accept = visible_key
    with pytest.raises(DeploymentError, match="not ready"):
        services.workflow.apply(lambda _: "yes")
    assert trust_state(services) == ("trusted" if visible_key else "new")
    assert services.state.current("runner-01") is None
    assert not commands(services, "nixos-rebuild")
    assert not services.tofu.saved_plan.exists()

    services.process.probe_error = None
    services.process.calls.clear()
    assert services.workflow.apply(lambda _: "yes") == 0
    mode = "yes" if visible_key else "accept-new"
    assert f"StrictHostKeyChecking={mode}" in commands(services, "ssh")[0]
    assert trust_state(services) == "trusted"
    assert services.state.current("runner-01") is not None


@pytest.mark.parametrize("finalization_fails", [False, True])
def test_readiness_error_preserved_unless_trust_finalization_fails(
    services, monkeypatch, finalization_fails
):
    readiness_error = DeploymentError("readiness failed")
    safety_error = DeploymentError("trust finalization failed")

    def fail_wait(host, target, *, accept_new):
        assert host == "runner-01"
        assert target == "192.0.2.10" and accept_new
        assert trust_state(services) == "attempted"
        raise readiness_error

    def fail_finalization(*args, **kwargs):
        raise safety_error

    monkeypatch.setattr(services.workflow.waiter, "wait", fail_wait)
    if finalization_fails:
        monkeypatch.setattr(
            services.workflow.known_hosts,
            "finalize_failed_trust_attempt",
            fail_finalization,
        )
    with pytest.raises(DeploymentError) as caught:
        services.workflow.apply(lambda _: "yes")
    assert caught.value is (safety_error if finalization_fails else readiness_error)
    if finalization_fails:
        assert caught.value.__context__ is readiness_error
    assert trust_state(services) == ("attempted" if finalization_fails else "new")
    assert services.state.current("runner-01") is None


def test_accepted_trust_is_durable_before_activation(services, monkeypatch):
    synced = []
    watched = {}
    real_fsync = os.fsync

    def accepted_key():
        assert trust_state(services) == "attempted"
        watched["file"] = services.paths.known_hosts.stat().st_ino
        watched["directory"] = services.paths.known_hosts.parent.stat().st_ino

    def observe_sync(descriptor):
        inode = os.fstat(descriptor).st_ino
        real_fsync(descriptor)
        for label, expected in watched.items():
            if inode == expected:
                synced.append(label)

    def before_activation(argv):
        if argv[0] == "nixos-rebuild":
            assert trust_state(services) == "trusted"
            assert synced[:2] == ["file", "directory"]
            assert services.state.current("runner-01") is None

    services.process.after_probe = accepted_key
    services.process.before_command = before_activation
    monkeypatch.setattr(os, "fsync", observe_sync)
    assert services.workflow.apply(lambda _: "yes") == 0


@pytest.mark.parametrize(
    "boundary", ["before-commit", "commit-sync", "commit-sync-error"]
)
@pytest.mark.parametrize("key_after_crash", ["survives", "rollback", "missing"])
def test_crash_left_attempt_never_reopens_first_use(
    services, monkeypatch, boundary, key_after_crash
):
    known_hosts = services.workflow.known_hosts
    real_commit = known_hosts.commit_accepted_trust
    real_fsync = os.fsync

    def crash_before_commit(*args):
        raise KeyboardInterrupt("crash after readiness")

    def crash_during_sync(descriptor):
        if (
            services.paths.known_hosts.exists()
            and os.fstat(descriptor).st_ino == services.paths.known_hosts.stat().st_ino
        ):
            if boundary == "commit-sync-error":
                raise OSError("accepted key fsync failed")
            raise KeyboardInterrupt("crash while syncing accepted key")
        real_fsync(descriptor)

    if boundary == "before-commit":
        monkeypatch.setattr(known_hosts, "commit_accepted_trust", crash_before_commit)
    else:
        monkeypatch.setattr(os, "fsync", crash_during_sync)
    failure = DeploymentError if boundary == "commit-sync-error" else KeyboardInterrupt
    with pytest.raises(failure):
        services.workflow.apply(lambda _: "yes")
    assert trust_state(services) == "attempted"
    assert not commands(services, "nixos-rebuild")
    assert services.state.current("runner-01") is None
    assert (
        services.paths.known_hosts.read_text()
        == "immurtable-host-runner-01 ssh-ed25519 key-v1\n"
    )
    monkeypatch.setattr(known_hosts, "commit_accepted_trust", real_commit)
    monkeypatch.setattr(os, "fsync", real_fsync)

    # Simulate actual loss of the unsynced append/inode, retaining the durable
    # attempted registry. Retry must base authorization on persisted state.
    if key_after_crash == "rollback":
        services.paths.known_hosts.write_text("")
    elif key_after_crash == "missing":
        services.paths.known_hosts.unlink()
    services.process.calls.clear()
    if key_after_crash == "survives":
        assert services.workflow.apply(lambda _: "yes") == 0
    else:
        services.process.host_keys["192.0.2.10"] = "key-v2"
        with pytest.raises(DeploymentError, match="not ready"):
            services.workflow.apply(lambda _: "yes")
        assert trust_state(services) == "attempted"
        assert services.state.current("runner-01") is None
        assert not commands(services, "nixos-rebuild")
        assert services.paths.known_hosts.read_text() == ""
    assert all(
        "StrictHostKeyChecking=yes" in call for call in commands(services, "ssh")
    )

    if key_after_crash != "survives":
        services.process.actions = {"runner-01": ["delete", "create"]}
        services.process.calls.clear()
        assert services.workflow.apply(lambda _: "yes") == 0
        assert "StrictHostKeyChecking=accept-new" in commands(services, "ssh")[0]
    assert trust_state(services) == "trusted"
    assert services.state.current("runner-01") is not None


def test_interruption_before_acceptance_cannot_reauthorize_missing_key(services):
    services.process.probe_error = KeyboardInterrupt("readiness interrupted")
    with pytest.raises(KeyboardInterrupt):
        services.workflow.apply(lambda _: "yes")
    assert trust_state(services) == "attempted"
    assert services.state.current("runner-01") is None
    assert services.paths.known_hosts.read_text() == ""
    services.process.probe_error = None
    services.process.host_keys["192.0.2.10"] = "key-v2"
    services.process.calls.clear()
    with pytest.raises(DeploymentError, match="not ready"):
        services.workflow.apply(lambda _: "yes")
    assert trust_state(services) == "attempted"
    assert all(
        "StrictHostKeyChecking=yes" in call for call in commands(services, "ssh")
    )
    assert not commands(services, "nixos-rebuild")
    assert services.paths.known_hosts.read_text() == ""


def test_activation_failure_keeps_committed_trust_on_noop_retry(services):
    services.process.fail_target = "immurtable@192.0.2.10"
    with pytest.raises(CommandError, match="activation failed"):
        services.workflow.apply(lambda _: "yes")
    assert trust_state(services) == "trusted"
    assert services.state.current("runner-01") is None
    services.process.fail_target = None
    services.process.host_keys["192.0.2.10"] = "key-v2"
    services.process.calls.clear()
    with pytest.raises(DeploymentError, match="not ready"):
        services.workflow.apply(lambda _: "yes")
    assert all(
        "StrictHostKeyChecking=yes" in call for call in commands(services, "ssh")
    )
    assert not commands(services, "nixos-rebuild")
    assert (
        services.paths.known_hosts.read_text()
        == "immurtable-host-runner-01 ssh-ed25519 key-v1\n"
    )
    assert services.state.current("runner-01") is None


def test_initial_acceptance_and_activation_use_same_stable_identity(services):
    assert services.workflow.apply(lambda _: "yes") == 0

    probe = commands(services, "ssh")[0]
    assert "HostKeyAlias=immurtable-host-runner-01" in probe
    assert "StrictHostKeyChecking=accept-new" in probe
    assert probe[-2] == "immurtable@192.0.2.10"
    activation = next(
        kwargs for argv, kwargs in services.process.calls if argv[0] == "nixos-rebuild"
    )
    options = shlex.split(activation["env"]["NIX_SSHOPTS"])
    assert "HostKeyAlias=immurtable-host-runner-01" in options
    assert "StrictHostKeyChecking=yes" in options
    lookup = subprocess.run(
        [
            "ssh-keygen",
            "-F",
            "immurtable-host-runner-01",
            "-f",
            str(services.paths.known_hosts),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "immurtable-host-runner-01 ssh-ed25519 key-v1" in lookup.stdout


def move_host(services, key):
    """Changes only the DHCP output and desired closure, leaving actions empty."""
    services.manifest["hosts"]["runner-01"]["closure"] = "/nix/store/changed"
    services.manifest_path.write_text(json.dumps(services.manifest))
    services.process.targets["runner-01"] = "192.0.2.11"
    services.process.host_keys["192.0.2.11"] = key
    services.process.calls.clear()


def test_dhcp_move_preserves_key_and_releases_previous_address(services):
    assert services.workflow.apply(lambda _: "yes") == 0
    accepted = services.paths.known_hosts.read_bytes()
    move_host(services, "key-v1")

    assert services.workflow.apply(lambda _: "yes") == 0

    assert "StrictHostKeyChecking=yes" in commands(services, "ssh")[0]
    assert commands(services, "ssh")[0][-2] == "immurtable@192.0.2.11"
    assert services.paths.known_hosts.read_bytes() == accepted
    assert services.state.current("runner-01") == DeploymentRecord(
        "/nix/store/changed", "192.0.2.11"
    )
    assert target_registry(services.paths) == {"hosts": {"runner-01": ["192.0.2.11"]}}
    services.workflow.known_hosts.remember("runner-02", "192.0.2.10")
    services.workflow.known_hosts.remove_host("runner-02")
    assert services.paths.known_hosts.read_bytes() == accepted


def test_dhcp_move_rejects_changed_key_before_activation(services):
    assert services.workflow.apply(lambda _: "yes") == 0
    accepted = services.paths.known_hosts.read_bytes()
    previous = services.state.current("runner-01")
    move_host(services, "key-v2")

    with pytest.raises(DeploymentError, match="not ready"):
        services.workflow.apply(lambda _: "yes")

    assert all(
        "StrictHostKeyChecking=yes" in argv for argv in commands(services, "ssh")
    )
    assert not commands(services, "nixos-rebuild")
    assert not commands(services, "ssh-keygen")
    assert services.state.current("runner-01") == previous
    assert services.paths.known_hosts.read_bytes() == accepted
    assert target_registry(services.paths) == {
        "hosts": {"runner-01": ["192.0.2.10", "192.0.2.11"]}
    }


@pytest.mark.parametrize("target", ["192.0.2.10", "192.0.2.11"])
def test_reviewed_replacement_reauthorizes_stable_identity(services, target):
    assert services.workflow.apply(lambda _: "yes") == 0
    services.process.targets["runner-01"] = target
    services.process.host_keys[target] = "key-v2"
    services.process.actions = {"runner-01": ["delete", "create"]}
    services.process.calls.clear()

    assert services.workflow.apply(lambda _: "yes") == 0

    assert "StrictHostKeyChecking=accept-new" in commands(services, "ssh")[0]
    assert services.paths.known_hosts.read_text() == (
        "immurtable-host-runner-01 ssh-ed25519 key-v2\n"
    )
    assert services.state.current("runner-01").target == target
    assert target_registry(services.paths) == {"hosts": {"runner-01": [target]}}


@pytest.mark.parametrize(
    "key_after_crash", ["absent", "survives", "rollback", "missing"]
)
def test_dhcp_move_cannot_reopen_interrupted_first_use(services, key_after_crash):
    services.process.probe_error = KeyboardInterrupt("crash before trust commit")
    services.process.fail_after_accept = key_after_crash != "absent"
    with pytest.raises(KeyboardInterrupt):
        services.workflow.apply(lambda _: "yes")
    assert trust_state(services) == "attempted"
    if key_after_crash == "rollback":
        services.paths.known_hosts.write_text("")
    elif key_after_crash == "missing":
        services.paths.known_hosts.unlink()
    accepted = (
        b"immurtable-host-runner-01 ssh-ed25519 key-v1\n"
        if key_after_crash == "survives"
        else b""
    )
    services.process.probe_error = None
    move_host(services, "key-v2")

    with pytest.raises(DeploymentError, match="not ready"):
        services.workflow.apply(lambda _: "yes")

    assert all(
        "StrictHostKeyChecking=yes" in argv for argv in commands(services, "ssh")
    )
    assert not commands(services, "nixos-rebuild")
    assert services.state.current("runner-01") is None
    assert services.paths.known_hosts.read_bytes() == accepted
    assert trust_state(services) == (
        "trusted" if key_after_crash == "survives" else "attempted"
    )
