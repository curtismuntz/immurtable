"""OpenTofu command, saved-plan, and output boundary tests."""

import dataclasses
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from immurtable.models import DeploymentTarget, PlanChanges
from immurtable.nix import DeploymentManifest, HostManifest
from immurtable.process import CommandError
from immurtable.state import StateError, WorkspacePaths
from immurtable.tofu import (
    OpenTofuClient,
    OpenTofuError,
    parse_plan_changes,
    select_ipv4,
)

HOST = "proxmox_virtual_environment_vm.host_runner_01"
TARGET_TYPE = [
    "object",
    {
        "resourceAddress": "string",
        "vmId": "number",
        "ipv4Addresses": ["list", ["list", "string"]],
    },
]


def all_output_json(targets):
    """Models OpenTofu's all-output wrapper for deployment_targets."""
    return json.dumps(
        {
            "deployment_targets": {
                "sensitive": False,
                "type": ["object", {host: TARGET_TYPE for host in targets}],
                "value": targets,
            }
        }
    )


def all_output_with_type(targets, type_description):
    """Builds a wrapper with independently supplied type metadata."""
    outputs = json.loads(all_output_json(targets))
    outputs["deployment_targets"]["type"] = type_description
    return json.dumps(outputs)


class RecordingProcess:
    """Replaces only the external command and captures its inputs."""

    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    def run(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        return SimpleNamespace(stdout=self.outputs.pop(0) if self.outputs else "")


@pytest.fixture
def paths(tmp_path):
    (tmp_path / ".git").mkdir()
    flake_dir = tmp_path / "deployments/example"
    flake_dir.mkdir(parents=True)
    (flake_dir / "flake.nix").write_text("{}\n", encoding="utf-8")
    return WorkspacePaths.from_flake_dir(tmp_path / "deployments/example")


@pytest.fixture
def manifest():
    return DeploymentManifest(
        "/nix/store/image-qcow2",
        "/nix/store/terraform-config",
        {"runner-01": HostManifest("/nix/store/system", HOST)},
    )


def test_parse_replacement_and_deletion():
    plan = {
        "resource_changes": [
            {"address": HOST, "change": {"actions": ["delete", "create"]}},
            {
                "address": "proxmox_virtual_environment_vm.host_old",
                "change": {"actions": ["delete"]},
            },
        ]
    }
    changes = parse_plan_changes(
        plan,
        {
            "runner-01": HOST,
            "old": "proxmox_virtual_environment_vm.host_old",
        },
    )
    assert changes == PlanChanges(
        replaced=frozenset({"runner-01"}), deleted=frozenset({"old"})
    )


@pytest.mark.parametrize(
    "actions,field",
    [
        (["create"], "created"),
        (["create", "delete"], "replaced"),
        (["update"], "updated"),
        (["delete"], "deleted"),
    ],
)
def test_parse_classifies_each_mutable_action(actions, field):
    changes = parse_plan_changes(
        {"resource_changes": [{"address": HOST, "change": {"actions": actions}}]},
        {"runner-01": HOST},
    )
    assert getattr(changes, field) == frozenset({"runner-01"})


def test_parse_ignores_no_op_and_non_host_resources():
    changes = parse_plan_changes(
        {
            "resource_changes": [
                {"address": HOST, "change": {"actions": ["no-op"]}},
                {
                    "address": "proxmox_virtual_environment_vm.template",
                    "change": {"actions": ["create"]},
                },
                {
                    "address": "proxmox_virtual_environment_file.bootstrap_image",
                    "change": {"actions": ["delete"]},
                },
            ]
        },
        {"runner-01": HOST},
    )
    assert changes == PlanChanges()


@pytest.mark.parametrize("actions", [["create"], ["update"], ["delete", "create"]])
def test_parse_rejects_unknown_mutable_host(actions):
    with pytest.raises(OpenTofuError):
        parse_plan_changes(
            {
                "resource_changes": [
                    {
                        "address": "proxmox_virtual_environment_vm.host_unknown",
                        "change": {"actions": actions},
                    }
                ]
            },
            {"runner-01": HOST},
        )


def test_parse_derives_deleted_host_missing_from_manifest():
    changes = parse_plan_changes(
        {
            "resource_changes": [
                {
                    "address": "proxmox_virtual_environment_vm.host_old_runner",
                    "change": {"actions": ["delete"]},
                }
            ]
        },
        {},
    )
    assert changes.deleted == frozenset({"old-runner"})


def test_parse_derives_deleted_host_with_consecutive_hyphens():
    changes = parse_plan_changes(
        {
            "resource_changes": [
                {
                    "address": "proxmox_virtual_environment_vm.host_old__runner",
                    "change": {"actions": ["delete"]},
                }
            ]
        },
        {},
    )
    assert changes.deleted == frozenset({"old--runner"})


@pytest.mark.parametrize(
    "address",
    [
        "proxmox_virtual_environment_vm.host_",
        "proxmox_virtual_environment_vm.host__bad",
        "proxmox_virtual_environment_vm.host_bad_",
        "proxmox_virtual_environment_vm.host_bad[0]",
        "proxmox_virtual_environment_vm.host_BAD",
    ],
)
def test_parse_rejects_invalid_deleted_host_address(address):
    with pytest.raises(OpenTofuError):
        parse_plan_changes(
            {
                "resource_changes": [
                    {"address": address, "change": {"actions": ["delete"]}}
                ]
            },
            {},
        )


@pytest.mark.parametrize(
    "plan",
    [
        {"resource_changes": "bad"},
        {"resource_changes": [{"address": HOST, "change": {"actions": ["read"]}}]},
        {"resource_changes": [{"address": HOST, "change": {"actions": "create"}}]},
        {"resource_changes": [{"address": HOST}]},
    ],
)
def test_parse_rejects_malformed_host_plan(plan):
    with pytest.raises(OpenTofuError):
        parse_plan_changes(plan, {"runner-01": HOST})


def test_parse_empty_plan_has_no_changes():
    assert parse_plan_changes({}, {"runner-01": HOST}) == PlanChanges()


def test_select_ipv4_skips_unusable_and_ipv6_addresses():
    assert (
        select_ipv4([["127.0.0.1"], ["fe80::1", "192.168.10.42", "10.0.0.8"]])
        == "192.168.10.42"
    )


@pytest.mark.parametrize(
    "addresses",
    [
        [],
        [["127.0.0.1", "169.254.2.3"]],
        [["0.0.0.0", "224.0.0.1"]],
        [["fe80::1", "not an IP"]],
    ],
)
def test_select_ipv4_rejects_no_usable_address(addresses):
    with pytest.raises(OpenTofuError, match="no usable IPv4"):
        select_ipv4(addresses)


def test_select_ipv4_chooses_first_usable_in_interface_order():
    assert select_ipv4([["not an IP", "10.1.2.3"], ["192.168.1.2"]]) == "10.1.2.3"


def test_validate_uses_fresh_directory_without_state_or_token(paths, monkeypatch):
    monkeypatch.delenv("TF_VAR_proxmox_api_token", raising=False)
    process = RecordingProcess()
    client = OpenTofuClient(process, paths)
    client.validate('{"terraform": {}}')
    assert len(process.calls) == 2
    init, validate = process.calls
    assert init[0] == ["tofu", "init", "-backend=false", "-input=false"]
    assert validate[0] == ["tofu", "validate"]
    assert init[1]["cwd"] == validate[1]["cwd"]
    assert init[1]["cwd"] != paths.opentofu
    assert not Path(init[1]["cwd"]).exists()
    assert not paths.state.exists()


def test_validate_writes_exact_json_before_running_commands(paths):
    class InspectingProcess(RecordingProcess):
        def run(self, argv, **kwargs):
            assert (kwargs["cwd"] / "config.tf.json").read_text(
                encoding="utf-8"
            ) == '{"terraform": {}}'
            return super().run(argv, **kwargs)

    OpenTofuClient(InspectingProcess(), paths).validate('{"terraform": {}}')


def test_materialize_private_directory_and_atomically_replaces_symlink(paths, manifest):
    client = OpenTofuClient(RecordingProcess(), paths)
    client.materialize(manifest)
    link = paths.opentofu / "config.tf.json"
    assert paths.opentofu.stat().st_mode & 0o777 == 0o700
    assert link.is_symlink()
    assert os.readlink(link) == manifest.terraform_config
    replacement = dataclasses.replace(
        manifest, terraform_config="/nix/store/new-config"
    )
    client.materialize(replacement)
    assert os.readlink(link) == "/nix/store/new-config"
    assert list(paths.opentofu.iterdir()) == [link]


def test_materialize_keeps_old_link_when_atomic_replace_fails(
    paths, manifest, monkeypatch
):
    client = OpenTofuClient(RecordingProcess(), paths)
    client.materialize(manifest)
    link = paths.opentofu / "config.tf.json"
    replacement = dataclasses.replace(
        manifest, terraform_config="/nix/store/new-config"
    )

    def fail_replace(_source, _destination):
        raise OSError("injected replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="injected replace failure"):
        client.materialize(replacement)

    assert link.is_symlink()
    assert os.readlink(link) == manifest.terraform_config
    assert list(paths.opentofu.iterdir()) == [link]


def test_materialize_rejects_symlinked_state_parent(paths, manifest, tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    paths.state.symlink_to(external, target_is_directory=True)

    with pytest.raises(StateError, match="symlink"):
        OpenTofuClient(RecordingProcess(), paths).materialize(manifest)

    assert list(external.iterdir()) == []


def test_commands_use_exact_argv_and_saved_plan(paths, manifest, monkeypatch):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    shown = json.dumps(
        {"resource_changes": [{"address": HOST, "change": {"actions": ["create"]}}]}
    )
    process = RecordingProcess("", "", "", shown, "")
    client = OpenTofuClient(process, paths)
    client.materialize(manifest)
    client.initialize()
    client.plan()
    changes = client.create_saved_plan()
    client.apply_saved_plan()
    saved = paths.opentofu / "apply.tfplan"
    assert changes.created == frozenset({"runner-01"})
    assert process.calls == [
        (
            ["tofu", "init", "-input=false"],
            {"cwd": paths.opentofu, "capture_output": False},
        ),
        (
            ["tofu", "plan", "-input=false"],
            {"cwd": paths.opentofu, "capture_output": False},
        ),
        (
            ["tofu", "plan", "-input=false", f"-out={saved}"],
            {"cwd": paths.opentofu, "capture_output": False},
        ),
        (["tofu", "show", "-json", str(saved)], {"cwd": paths.opentofu}),
        (
            ["tofu", "apply", "-input=false", str(saved)],
            {"cwd": paths.opentofu, "capture_output": False},
        ),
    ]
    assert "secret-token" not in repr(process.calls)


def test_discard_saved_plan_removes_regular_file_and_is_idempotent(paths):
    paths.opentofu.mkdir(parents=True)
    saved = paths.opentofu / "apply.tfplan"
    saved.write_text("sensitive plan", encoding="utf-8")
    client = OpenTofuClient(RecordingProcess(), paths)

    client.discard_saved_plan()
    client.discard_saved_plan()

    assert not saved.exists()


def test_discard_saved_plan_rejects_symlink_leaf(paths, tmp_path):
    paths.opentofu.mkdir(parents=True)
    target = tmp_path / "outside-plan"
    target.write_text("keep me", encoding="utf-8")
    (paths.opentofu / "apply.tfplan").symlink_to(target)

    with pytest.raises(OpenTofuError, match="regular"):
        OpenTofuClient(RecordingProcess(), paths).discard_saved_plan()

    assert target.read_text(encoding="utf-8") == "keep me"


def test_discard_saved_plan_rejects_symlink_parent(paths, tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    saved = external / "apply.tfplan"
    saved.write_text("keep me", encoding="utf-8")
    paths.state.symlink_to(external, target_is_directory=True)

    with pytest.raises(StateError, match="symlink"):
        OpenTofuClient(RecordingProcess(), paths).discard_saved_plan()

    assert saved.read_text(encoding="utf-8") == "keep me"


def test_discard_saved_plan_syncs_directory_after_unlink(paths, monkeypatch):
    paths.opentofu.mkdir(parents=True)
    saved = paths.opentofu / "apply.tfplan"
    saved.write_text("sensitive plan", encoding="utf-8")
    real_fsync = os.fsync
    synced_directory = []

    def record_fsync(descriptor):
        if os.fstat(descriptor).st_ino == paths.opentofu.stat().st_ino:
            assert not saved.exists()
            synced_directory.append(True)
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", record_fsync)
    OpenTofuClient(RecordingProcess(), paths).discard_saved_plan()

    assert synced_directory == [True]


def test_discard_saved_plan_retries_directory_sync_after_unlink_failure(
    paths, monkeypatch
):
    paths.opentofu.mkdir(parents=True)
    saved = paths.opentofu / "apply.tfplan"
    saved.write_text("sensitive plan", encoding="utf-8")
    parent_identity = (paths.opentofu.stat().st_dev, paths.opentofu.stat().st_ino)
    real_fsync = os.fsync
    sync_attempts = []

    def fail_first_directory_sync(descriptor):
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) == parent_identity:
            assert not saved.exists()
            sync_attempts.append(True)
            if len(sync_attempts) == 1:
                raise OSError("injected fsync failure")
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fail_first_directory_sync)
    client = OpenTofuClient(RecordingProcess(), paths)

    with pytest.raises(OSError, match="injected fsync failure"):
        client.discard_saved_plan()
    assert not saved.exists()

    client.discard_saved_plan()
    assert sync_attempts == [True, True]


def test_discard_saved_plan_is_harmless_before_workspace_exists(paths):
    OpenTofuClient(RecordingProcess(), paths).discard_saved_plan()
    assert not paths.state.exists()


def test_create_saved_plan_discards_file_when_show_fails(paths, manifest, monkeypatch):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")

    class CreatingProcess(RecordingProcess):
        def run(self, argv, **kwargs):
            if argv[:2] == ["tofu", "plan"]:
                assert not client.saved_plan.exists()
                client.saved_plan.write_text("fresh sensitive plan", encoding="utf-8")
            return super().run(argv, **kwargs)

    client = OpenTofuClient(CreatingProcess("", "{"), paths)
    client.materialize(manifest)

    with pytest.raises(OpenTofuError, match="invalid JSON"):
        client.create_saved_plan()

    assert not client.saved_plan.exists()


def test_create_saved_plan_discards_partial_file_after_plan_failure(
    paths, manifest, monkeypatch
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")

    class PartialPlanProcess(RecordingProcess):
        def run(self, argv, **kwargs):
            client.saved_plan.write_text("partial sensitive plan", encoding="utf-8")
            raise CommandError("tofu exited with status 1")

    client = OpenTofuClient(PartialPlanProcess(), paths)
    client.materialize(manifest)

    with pytest.raises(CommandError, match="status 1"):
        client.create_saved_plan()

    assert not client.saved_plan.exists()


def test_create_saved_plan_removes_stale_file_before_new_plan(
    paths, manifest, monkeypatch
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")

    class FreshPlanProcess(RecordingProcess):
        def run(self, argv, **kwargs):
            if argv[:2] == ["tofu", "plan"]:
                assert not client.saved_plan.exists()
                client.saved_plan.write_text("fresh sensitive plan", encoding="utf-8")
            return super().run(argv, **kwargs)

    process = FreshPlanProcess("", "{}")
    client = OpenTofuClient(process, paths)
    client.materialize(manifest)
    client.saved_plan.write_text("stale sensitive plan", encoding="utf-8")

    assert client.create_saved_plan() == PlanChanges()
    assert client.saved_plan.read_text(encoding="utf-8") == "fresh sensitive plan"


def test_create_saved_plan_rejects_stale_symlink_before_command(
    paths, manifest, monkeypatch, tmp_path
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    target = tmp_path / "outside-plan"
    target.write_text("keep me", encoding="utf-8")
    process = RecordingProcess()
    client = OpenTofuClient(process, paths)
    client.materialize(manifest)
    client.saved_plan.symlink_to(target)

    with pytest.raises(OpenTofuError, match="regular"):
        client.create_saved_plan()

    assert process.calls == []
    assert target.read_text(encoding="utf-8") == "keep me"


@pytest.mark.parametrize("fails", [False, True], ids=["success", "failed-apply"])
def test_apply_discards_sensitive_plan_after_command(
    paths, manifest, monkeypatch, fails
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    client = OpenTofuClient(RecordingProcess(), paths)
    client.materialize(manifest)
    client.saved_plan.write_text("sensitive plan", encoding="utf-8")

    if fails:

        def fail_apply(_argv, **_kwargs):
            raise CommandError("tofu exited with status 1")

        monkeypatch.setattr(client.process, "run", fail_apply)
        with pytest.raises(CommandError, match="status 1"):
            client.apply_saved_plan()
    else:
        client.apply_saved_plan()

    assert not client.saved_plan.exists()


def test_apply_missing_token_still_discards_sensitive_plan(
    paths, manifest, monkeypatch
):
    monkeypatch.delenv("TF_VAR_proxmox_api_token", raising=False)
    client = OpenTofuClient(RecordingProcess(), paths)
    client.materialize(manifest)
    client.saved_plan.write_text("sensitive plan", encoding="utf-8")

    with pytest.raises(OpenTofuError, match="TF_VAR_proxmox_api_token"):
        client.apply_saved_plan()

    assert not client.saved_plan.exists()


@pytest.mark.parametrize(
    "method", ["plan", "create_saved_plan", "apply_saved_plan", "deployment_targets"]
)
def test_remote_commands_require_token_before_process_call(
    paths, manifest, monkeypatch, method
):
    monkeypatch.delenv("TF_VAR_proxmox_api_token", raising=False)
    process = RecordingProcess()
    client = OpenTofuClient(process, paths)
    client.materialize(manifest)
    with pytest.raises(OpenTofuError, match="TF_VAR_proxmox_api_token"):
        getattr(client, method)()
    assert process.calls == []


def test_deployment_targets_parses_immutable_targets(paths, manifest, monkeypatch):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    output = {
        "runner-01": {
            "resourceAddress": HOST,
            "vmId": 112,
            "ipv4Addresses": [["127.0.0.1", "192.168.1.8"]],
        }
    }
    process = RecordingProcess(json.dumps(output))
    client = OpenTofuClient(process, paths)
    client.materialize(manifest)
    targets = client.deployment_targets()
    assert targets == {"runner-01": DeploymentTarget(112, "192.168.1.8")}
    with pytest.raises(dataclasses.FrozenInstanceError):
        targets["runner-01"].address = "10.0.0.1"
    assert process.calls == [
        (["tofu", "output", "-json", "deployment_targets"], {"cwd": paths.opentofu})
    ]


def test_deployment_targets_accepts_valid_removed_host_during_recovery(
    paths, manifest, monkeypatch
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    output = {
        "runner-01": {
            "resourceAddress": HOST,
            "vmId": 112,
            "ipv4Addresses": [["10.0.0.1"]],
        },
        "old-runner": {
            "resourceAddress": "proxmox_virtual_environment_vm.host_old_runner",
            "vmId": 113,
            "ipv4Addresses": [["10.0.0.2"]],
        },
    }
    client = OpenTofuClient(RecordingProcess(json.dumps(output)), paths)
    client.materialize(manifest)

    assert client.deployment_targets() == {
        "runner-01": DeploymentTarget(112, "10.0.0.1"),
        "old-runner": DeploymentTarget(113, "10.0.0.2"),
    }


@pytest.mark.parametrize(
    "host,address",
    [
        ("unknown", HOST),
        ("bad_name", "proxmox_virtual_environment_vm.host_bad_name"),
        ("UPPER", "proxmox_virtual_environment_vm.host_UPPER"),
        ("a" * 64, "proxmox_virtual_environment_vm.host_" + "a" * 64),
        ("old-runner", "proxmox_virtual_environment_vm.template"),
    ],
)
def test_deployment_targets_rejects_invalid_removed_host(
    paths, manifest, monkeypatch, host, address
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    output = {
        host: {
            "resourceAddress": address,
            "vmId": 113,
            "ipv4Addresses": [["10.0.0.2"]],
        }
    }
    client = OpenTofuClient(RecordingProcess(json.dumps(output)), paths)
    client.materialize(manifest)

    with pytest.raises(OpenTofuError):
        client.deployment_targets()


@pytest.mark.parametrize(
    "output",
    [
        "",
        "not json",
        "[]",
        "null",
        '{"value": null}',
        json.dumps(
            {
                "runner-01": {
                    "resourceAddress": HOST,
                    "vmId": True,
                    "ipv4Addresses": [["10.0.0.1"]],
                }
            }
        ),
        json.dumps(
            {
                "runner-01": {
                    "resourceAddress": HOST,
                    "vmId": 7,
                    "ipv4Addresses": ["10.0.0.1"],
                }
            }
        ),
        json.dumps(
            {
                "runner-01": {
                    "resourceAddress": "wrong",
                    "vmId": 7,
                    "ipv4Addresses": [["10.0.0.1"]],
                }
            }
        ),
        json.dumps(
            {
                "unknown": {
                    "resourceAddress": HOST,
                    "vmId": 7,
                    "ipv4Addresses": [["10.0.0.1"]],
                }
            }
        ),
    ],
)
def test_deployment_targets_rejects_empty_or_malformed_output(
    paths, manifest, monkeypatch, output
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    client = OpenTofuClient(RecordingProcess(output), paths)
    client.materialize(manifest)
    with pytest.raises(OpenTofuError) as error:
        client.deployment_targets()
    assert "secret-token" not in str(error.value)


def test_recovery_target_hosts_returns_none_before_output_established(
    paths, manifest, monkeypatch
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")

    class NoNamedOutputProcess(RecordingProcess):
        def run(self, argv, **kwargs):
            if argv[-1] == "deployment_targets":
                raise CommandError("named output is absent")
            return super().run(argv, **kwargs)

    process = NoNamedOutputProcess("{}")
    client = OpenTofuClient(process, paths)
    client.materialize(manifest)

    assert client.recovery_target_hosts() is None
    assert process.calls == [(["tofu", "output", "-json"], {"cwd": paths.opentofu})]
    assert "secret-token" not in repr(process.calls)


def test_recovery_target_hosts_distinguishes_present_empty_output(
    paths, manifest, monkeypatch
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    client = OpenTofuClient(RecordingProcess(all_output_json({})), paths)
    client.materialize(manifest)

    assert client.recovery_target_hosts() == frozenset()


@pytest.mark.parametrize(
    "address_list",
    [
        pytest.param(None, id="null"),
        pytest.param([], id="empty"),
        pytest.param([[]], id="empty-interface"),
        pytest.param([["not-an-ip"]], id="unusable-text"),
    ],
)
def test_recovery_target_hosts_accepts_incomplete_guest_addresses(
    paths, manifest, monkeypatch, address_list
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    target = {"resourceAddress": HOST, "vmId": 112, "ipv4Addresses": address_list}
    client = OpenTofuClient(
        RecordingProcess(all_output_json({"runner-01": target})), paths
    )
    client.materialize(manifest)

    assert client.recovery_target_hosts() == frozenset({"runner-01"})


def test_recovery_target_hosts_accepts_missing_address_field(
    paths, manifest, monkeypatch
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    target = {"resourceAddress": HOST, "vmId": 112}
    client = OpenTofuClient(
        RecordingProcess(all_output_json({"runner-01": target})), paths
    )
    client.materialize(manifest)

    assert client.recovery_target_hosts() == frozenset({"runner-01"})


def test_recovery_target_hosts_accepts_valid_removed_host(paths, manifest, monkeypatch):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    output = {
        "runner-01": {"resourceAddress": HOST, "vmId": 112},
        "old--runner": {
            "resourceAddress": "proxmox_virtual_environment_vm.host_old__runner",
            "vmId": 113,
        },
    }
    client = OpenTofuClient(RecordingProcess(all_output_json(output)), paths)
    client.materialize(manifest)

    assert client.recovery_target_hosts() == frozenset({"runner-01", "old--runner"})


def test_recovery_target_hosts_accepts_consistent_map_element_type(
    paths, manifest, monkeypatch
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    targets = {"runner-01": {"resourceAddress": HOST, "vmId": 112}}
    output = all_output_with_type(targets, ["map", TARGET_TYPE])
    client = OpenTofuClient(RecordingProcess(output), paths)
    client.materialize(manifest)

    assert client.recovery_target_hosts() == frozenset({"runner-01"})


@pytest.mark.parametrize(
    "targets,type_description",
    [
        ({}, ["map", None]),
        ({}, ["map", "string"]),
        ({}, ["map", ["object", {"resourceAddress": "number"}]]),
        ({}, ["object", {"old-runner": TARGET_TYPE}]),
        ({"runner-01": {"resourceAddress": HOST}}, ["object", {}]),
        ({"runner-01": {"resourceAddress": HOST}}, ["object", {"runner-01": "string"}]),
        (
            {"runner-01": {"resourceAddress": HOST}},
            ["object", {"runner-01": ["object", {"resourceAddress": "string"}]}],
        ),
        (
            {"runner-01": {"resourceAddress": HOST}},
            ["object", {"runner-01": ["object", {"resourceAddress": "number"}]}],
        ),
        (
            {"runner-01": {"resourceAddress": HOST}},
            [
                "object",
                {
                    "runner-01": [
                        "object",
                        {"resourceAddress": "string", "ipv4Addresses": "number"},
                    ]
                },
            ],
        ),
    ],
)
def test_recovery_target_hosts_rejects_contradictory_type_metadata(
    paths, manifest, monkeypatch, targets, type_description
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    output = all_output_with_type(targets, type_description)
    client = OpenTofuClient(RecordingProcess(output), paths)
    client.materialize(manifest)

    with pytest.raises(OpenTofuError, match="type"):
        client.recovery_target_hosts()


def test_recovery_target_hosts_ignores_other_well_formed_outputs(
    paths, manifest, monkeypatch
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    outputs = json.loads(all_output_json({}))
    outputs["other"] = {"sensitive": False, "type": "string", "value": "hello"}
    client = OpenTofuClient(RecordingProcess(json.dumps(outputs)), paths)
    client.materialize(manifest)

    assert client.recovery_target_hosts() == frozenset()


@pytest.mark.parametrize(
    "output",
    [
        "",
        "{",
        "[]",
        "null",
        '{"deployment_targets":null}',
        '{"deployment_targets":{"value":{}}}',
        '{"deployment_targets":{"sensitive":"false","type":"object","value":{}}}',
        '{"deployment_targets":{"sensitive":false,"type":null,"value":{}}}',
        '{"deployment_targets":{"sensitive":false,"type":"string","value":{}}}',
        '{"deployment_targets":{"sensitive":false,"type":"object","value":[]}}',
        all_output_json(
            {
                "bad_name": {
                    "resourceAddress": "proxmox_virtual_environment_vm.host_bad_name"
                }
            }
        ),
        all_output_json({"runner-01": {"resourceAddress": "wrong"}}),
        all_output_json({"old-runner": {"resourceAddress": HOST}}),
        all_output_json({"runner-01": {"resourceAddress": HOST, "vmId": True}}),
        all_output_json(
            {"runner-01": {"resourceAddress": HOST, "ipv4Addresses": "bad"}}
        ),
    ],
)
def test_recovery_target_hosts_rejects_malformed_output(
    paths, manifest, monkeypatch, output
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")
    client = OpenTofuClient(RecordingProcess(output), paths)
    client.materialize(manifest)

    with pytest.raises(OpenTofuError) as error:
        client.recovery_target_hosts()
    assert "secret-token" not in str(error.value)


def test_recovery_target_hosts_propagates_unrelated_command_failure(
    paths, manifest, monkeypatch
):
    monkeypatch.setenv("TF_VAR_proxmox_api_token", "secret-token")

    class FailingProcess(RecordingProcess):
        def run(self, argv, **kwargs):
            raise CommandError("backend unavailable")

    client = OpenTofuClient(FailingProcess(), paths)
    client.materialize(manifest)

    with pytest.raises(CommandError, match="backend unavailable"):
        client.recovery_target_hosts()


def test_recovery_target_hosts_requires_token_before_command(
    paths, manifest, monkeypatch
):
    monkeypatch.delenv("TF_VAR_proxmox_api_token", raising=False)
    process = RecordingProcess("{}")
    client = OpenTofuClient(process, paths)
    client.materialize(manifest)

    with pytest.raises(OpenTofuError, match="TF_VAR_proxmox_api_token"):
        client.recovery_target_hosts()
    assert process.calls == []
