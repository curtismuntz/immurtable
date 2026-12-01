"""Manifest validation and offline NixOS planning tests."""

import dataclasses
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from immurtable.nix import (
    DeploymentManifest,
    HostManifest,
    NixClient,
    NixPlanEntry,
)
from immurtable.process import CommandError, ProcessRunner
from immurtable.state import (
    DeploymentState,
    StateError,
    WorkspaceLock,
    WorkspacePaths,
)


class RecordingProcess:
    """Records the external command boundary and supplies its text output."""

    def __init__(self, *outputs: str):
        self.outputs = list(outputs)
        self.calls = []

    def run(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        output = self.outputs.pop(0) if self.outputs else ""
        if "--out-link" in argv and output.strip():
            root = Path(argv[argv.index("--out-link") + 1])
            root.unlink(missing_ok=True)
            root.symlink_to(output.splitlines()[0])
        return SimpleNamespace(stdout=output)


class LinkingRoots:
    """Reproduces the GC root link created by nix-store for real state reads."""

    def add(self, closure, root):
        root.symlink_to(closure)


@pytest.fixture
def paths(tmp_path):
    (tmp_path / ".git").mkdir()
    flake_dir = tmp_path / "deployments/example"
    flake_dir.mkdir(parents=True)
    (flake_dir / "flake.nix").write_text("{}\n", encoding="utf-8")
    return WorkspacePaths.from_flake_dir(tmp_path / "deployments/example")


@pytest.fixture
def state(paths):
    return DeploymentState(paths, LinkingRoots())


@pytest.fixture
def manifest_data():
    return {
        "bootstrapImage": "/nix/store/image-qcow2",
        "terraformConfig": "/nix/store/terraform-config",
        "hosts": {
            "runner-01": {
                "closure": "/nix/store/new-system",
                "resourceAddress": "proxmox_virtual_environment_vm.host_runner_01",
            }
        },
    }


@pytest.fixture
def manifest(tmp_path, manifest_data):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest_data), encoding="utf-8")
    return DeploymentManifest.load(path)


def test_workspace_flake_dir_is_derived_from_selected_state(paths):
    assert paths.flake_dir == paths.state.parent
    assert paths.flake_dir.name == "example"


def test_validate_uses_root_deployment_flake_without_dir_query(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "flake.nix").write_text("{}\n", encoding="utf-8")
    paths = WorkspacePaths.from_flake_dir(tmp_path)
    process = RecordingProcess("", "{}")

    NixClient(process, paths).validate()

    assert process.calls[0][0][3] == (
        f"git+{tmp_path.as_uri()}#checks.x86_64-linux.inventory"
    )


def test_validate_uses_selected_nested_deployment_flake(tmp_path):
    (tmp_path / ".git").mkdir()
    flake_dir = tmp_path / "deployments/lab"
    flake_dir.mkdir(parents=True)
    (flake_dir / "flake.nix").write_text("{}\n", encoding="utf-8")
    paths = WorkspacePaths.from_flake_dir(flake_dir)
    process = RecordingProcess("", "{}")

    NixClient(process, paths).validate()

    assert process.calls[0][0][3] == (
        f"git+{tmp_path.as_uri()}?dir=deployments/lab#checks.x86_64-linux.inventory"
    )


def test_validate_propagates_exact_engine_source(paths):
    process = RecordingProcess("", "{}")

    NixClient(process, paths, engine_source="path:/engine-source").validate()

    for argv, _kwargs in process.calls:
        assert argv[2:5] == [
            "--override-input",
            "immurtable",
            "path:/engine-source",
        ]


def test_validate_uses_matching_locked_engine_without_override(paths):
    (paths.flake_dir / "flake.lock").write_text(
        json.dumps(
            {
                "nodes": {
                    "root": {"inputs": {"immurtable": "immurtable"}},
                    "immurtable": {"locked": {"narHash": "sha256-engine"}},
                }
            }
        ),
        encoding="utf-8",
    )
    process = RecordingProcess("", "{}")

    NixClient(
        process,
        paths,
        engine_source="path:/engine-source",
        engine_nar_hash="sha256-engine",
    ).validate()

    for argv, _kwargs in process.calls:
        assert "--override-input" not in argv


def test_validate_overrides_mismatched_locked_engine(paths):
    (paths.flake_dir / "flake.lock").write_text(
        json.dumps(
            {
                "nodes": {
                    "root": {"inputs": {"immurtable": "immurtable"}},
                    "immurtable": {"locked": {"narHash": "sha256-locked"}},
                }
            }
        ),
        encoding="utf-8",
    )
    process = RecordingProcess("", "{}")

    NixClient(
        process,
        paths,
        engine_source="path:/engine-source",
        engine_nar_hash="sha256-local",
    ).validate()

    for argv, _kwargs in process.calls:
        assert argv[2:5] == [
            "--override-input",
            "immurtable",
            "path:/engine-source",
        ]


def test_validate_self_hosted_engine_without_input_does_not_override(paths):
    (paths.flake_dir / "flake.lock").write_text(
        json.dumps({"nodes": {"root": {"inputs": {}}}}),
        encoding="utf-8",
    )
    process = RecordingProcess("", "{}")

    NixClient(
        process,
        paths,
        engine_source="path:/engine-source",
        engine_nar_hash="sha256-engine",
    ).validate()

    for argv, _kwargs in process.calls:
        assert "--override-input" not in argv


def test_load_manifest_maps_exact_schema_to_frozen_dataclasses(manifest):
    assert manifest == DeploymentManifest(
        bootstrap_image="/nix/store/image-qcow2",
        terraform_config="/nix/store/terraform-config",
        hosts={
            "runner-01": HostManifest(
                closure="/nix/store/new-system",
                resource_address="proxmox_virtual_environment_vm.host_runner_01",
            )
        },
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        manifest.bootstrap_image = "/nix/store/other"


@pytest.mark.parametrize(
    "damage",
    [
        lambda data: data.update(extra="surprise"),
        lambda data: data.pop("hosts"),
        lambda data: data["hosts"]["runner-01"].update(extra="surprise"),
        lambda data: data["hosts"]["runner-01"].pop("closure"),
        lambda data: data.update(hosts=[]),
        lambda data: data["hosts"].update({"runner-02": []}),
    ],
    ids=[
        "extra-top-level",
        "missing-top-level",
        "extra-host-field",
        "missing-host-field",
        "non-map-hosts",
        "non-map-host-entry",
    ],
)
def test_load_rejects_malformed_schema(tmp_path, manifest_data, damage):
    damage(manifest_data)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest_data), encoding="utf-8")

    with pytest.raises(ValueError):
        DeploymentManifest.load(path)


@pytest.mark.parametrize("contents", ["", "{", "[]", "null", '"hello"'])
def test_load_rejects_non_manifest_json(tmp_path, contents):
    path = tmp_path / "manifest.json"
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError):
        DeploymentManifest.load(path)


def test_load_rejects_duplicate_json_fields(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(
        '{"bootstrapImage":"/nix/store/one",'
        '"bootstrapImage":"/nix/store/two",'
        '"terraformConfig":"/nix/store/config","hosts":{}}',
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        DeploymentManifest.load(path)


@pytest.mark.parametrize(
    "store_path",
    [
        "",
        "relative",
        "/tmp/closure",
        "/nix/store/",
        "/nix/store/../escape",
        "/nix/store/child/file",
        "/nix/store//double",
        "/nix/store/with space",
    ],
)
@pytest.mark.parametrize("field", ["bootstrapImage", "terraformConfig", "closure"])
def test_load_rejects_invalid_store_paths(tmp_path, manifest_data, field, store_path):
    if field == "closure":
        manifest_data["hosts"]["runner-01"][field] = store_path
    else:
        manifest_data[field] = store_path
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest_data), encoding="utf-8")

    with pytest.raises(ValueError):
        DeploymentManifest.load(path)


@pytest.mark.parametrize("field", ["bootstrapImage", "terraformConfig", "closure"])
@pytest.mark.parametrize("bad_value", [None, 7, [], {}])
def test_load_rejects_non_string_store_paths(tmp_path, manifest_data, field, bad_value):
    if field == "closure":
        manifest_data["hosts"]["runner-01"][field] = bad_value
    else:
        manifest_data[field] = bad_value
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest_data), encoding="utf-8")

    with pytest.raises(ValueError):
        DeploymentManifest.load(path)


@pytest.mark.parametrize("host", ["", "UPPER", "-bad", "bad-", "../escape", "a" * 64])
def test_load_rejects_invalid_dns_host_names(tmp_path, manifest_data, host):
    manifest_data["hosts"][host] = manifest_data["hosts"].pop("runner-01")
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest_data), encoding="utf-8")

    with pytest.raises(ValueError):
        DeploymentManifest.load(path)


@pytest.mark.parametrize(
    "address",
    [
        "",
        "host_runner_01",
        "proxmox_virtual_environment_vm.",
        "proxmox_virtual_environment_vm.1bad",
        "proxmox_virtual_environment_vm.host-runner-01",
        "proxmox_virtual_environment_vm.host_runner_01.other",
        7,
    ],
)
def test_load_rejects_invalid_terraform_resource_address(
    tmp_path, manifest_data, address
):
    manifest_data["hosts"]["runner-01"]["resourceAddress"] = address
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest_data), encoding="utf-8")

    with pytest.raises(ValueError):
        DeploymentManifest.load(path)


def test_validate_builds_only_lightweight_checks_then_evaluates_json(paths):
    expected_json = '{"resource":{}}\n'
    process = RecordingProcess("", expected_json)
    flake = f"git+file://{paths.flake_dir.parents[1]}?dir=deployments/example"

    actual = NixClient(process, paths).validate()

    assert actual == expected_json
    assert process.calls == [
        (
            ["nix", "build", "--no-link"]
            + [
                f"{flake}#checks.x86_64-linux.{name}"
                for name in (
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
            ],
            {"capture_output": False},
        ),
        (
            [
                "nix",
                "eval",
                "--json",
                f"{flake}#legacyPackages.x86_64-linux.terraformConfig",
            ],
            {},
        ),
    ]


def test_build_manifest_realizes_one_named_output(paths, tmp_path, manifest_data):
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")
    process = RecordingProcess(f"{manifest_path}\n")
    flake = f"git+file://{paths.flake_dir.parents[1]}?dir=deployments/example"

    with (
        WorkspaceLock(paths.lock) as lock,
        NixClient(process, paths).build_manifest(lock) as manifest,
    ):
        descriptor = lock.descriptor_for(paths.lock)
        assert (paths.state / "deployment-manifest").readlink() == manifest_path
        assert manifest.hosts["runner-01"].resource_address == (
            "proxmox_virtual_environment_vm.host_runner_01"
        )
    assert not (paths.state / "deployment-manifest").is_symlink()

    assert process.calls == [
        (
            [
                "nix",
                "build",
                "--out-link",
                str(paths.state / "deployment-manifest"),
                "--print-out-paths",
                f"{flake}#deployment-manifest",
            ],
            {"pass_fds": (descriptor,)},
        )
    ]


@pytest.mark.parametrize("kind", ["unheld", "released", "other-workspace"])
def test_manifest_requires_the_held_workspace_lock(paths, tmp_path, kind):
    lock = WorkspaceLock(
        paths.lock if kind != "other-workspace" else tmp_path / "other.lock"
    )
    if kind == "released":
        with lock:
            pass
    process = RecordingProcess()
    if kind == "other-workspace":
        with (
            lock,
            pytest.raises(StateError),
            NixClient(process, paths).build_manifest(lock),
        ):
            pytest.fail("wrong workspace accepted")
    else:
        with pytest.raises(StateError), NixClient(process, paths).build_manifest(lock):
            pytest.fail("unheld lock accepted")
    assert process.calls == []
    assert not paths.manifest_root.is_symlink()


@pytest.mark.parametrize("failure", ["parse", "build", "interrupt"])
def test_manifest_build_failure_releases_created_root(paths, tmp_path, failure):
    manifest_path = tmp_path / "bad-manifest.json"
    manifest_path.write_text("{}")
    root = paths.state / "deployment-manifest"

    class FailedBuild(RecordingProcess):
        def run(self, argv, **kwargs):
            result = super().run(argv, **kwargs)
            assert root.is_symlink()
            if failure == "build":
                raise CommandError("failed after link creation")
            if failure == "interrupt":
                raise KeyboardInterrupt
            return result

    error = {"parse": ValueError, "build": CommandError, "interrupt": KeyboardInterrupt}
    with (
        WorkspaceLock(paths.lock) as lock,
        pytest.raises(error[failure]),
        NixClient(FailedBuild(str(manifest_path)), paths).build_manifest(lock),
    ):
        pytest.fail("invalid build was consumed")
    assert not root.is_symlink()


def test_manifest_build_replaces_one_crash_left_root(paths, tmp_path, manifest_data):
    paths.state.mkdir()
    root = paths.state / "deployment-manifest"
    root.symlink_to("/nix/store/stale-manifest")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest_data))
    with (
        WorkspaceLock(paths.lock) as lock,
        NixClient(RecordingProcess(str(manifest_path)), paths).build_manifest(lock),
    ):
        assert root.readlink() == manifest_path
        assert set(paths.state.iterdir()) == {root, paths.lock}
    assert list(paths.state.iterdir()) == [paths.lock]


@pytest.mark.parametrize("kind", ["file", "directory", "fifo"])
def test_manifest_root_rejects_foreign_leaf_before_build(paths, kind):
    paths.state.mkdir()
    root = paths.state / "deployment-manifest"
    if kind == "file":
        root.write_text("preserve")
    elif kind == "directory":
        root.mkdir()
    else:
        os.mkfifo(root)
    before = root.lstat()
    process = RecordingProcess()
    with (
        WorkspaceLock(paths.lock) as lock,
        pytest.raises(StateError),
        NixClient(process, paths).build_manifest(lock),
    ):
        pytest.fail("foreign leaf was replaced")
    assert process.calls == []
    assert root.lstat() == before


def test_manifest_root_rejects_symlinked_parent(paths, tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    paths.state.symlink_to(external)
    process = RecordingProcess()
    with (
        pytest.raises(StateError),
        WorkspaceLock(paths.lock) as lock,
        NixClient(process, paths).build_manifest(lock),
    ):
        pytest.fail("symlinked parent was followed")
    assert process.calls == []
    assert not list(external.iterdir())


@pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("nix-store") is None,
    reason="requires Git and Nix to inspect registered roots and store references",
)
def test_real_manifest_out_link_roots_all_referenced_artifacts(paths):
    repo = paths.flake_dir.parents[1]
    (paths.flake_dir / "flake.nix").write_text(
        """{
          outputs = { self }: {
            packages.x86_64-linux.deployment-manifest = builtins.toFile
              "deployment-manifest.json" (builtins.toJSON {
                bootstrapImage = builtins.toFile "bootstrap-image" "image";
                terraformConfig = builtins.toFile "terraform-config" "{}";
                hosts.runner-01 = {
                  closure = builtins.toFile "nixos-closure" "system";
                  resourceAddress = "proxmox_virtual_environment_vm.host_runner_01";
                };
              });
          };
        }"""
    )
    process = ProcessRunner()
    process.run(["git", "init", "-q", str(repo)])
    process.run(["git", "-C", str(repo), "add", "deployments/example/flake.nix"])
    root = paths.state / "deployment-manifest"
    paths.state.mkdir()
    # A killed predecessor can leave this one link; Nix must replace it safely.
    root.symlink_to("/nix/store/missing-old-manifest")

    with (
        WorkspaceLock(paths.lock) as lock,
        NixClient(process, paths).build_manifest(lock) as manifest,
    ):
        output = str(root.readlink())
        requisites = process.run(["nix-store", "--query", "--requisites", output])
        assert {
            manifest.bootstrap_image,
            manifest.terraform_config,
            manifest.hosts["runner-01"].closure,
        } <= set(requisites.stdout.splitlines())
        roots = process.run(["nix-store", "--query", "--roots", output]).stdout
        assert str(root) in roots
    assert not root.is_symlink()
    roots = process.run(["nix-store", "--query", "--roots", output]).stdout
    assert str(root) not in roots


@pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("git", "nix", "nix-store")),
    reason="requires Git and Nix for the surviving-build kill/restart probe",
)
@pytest.mark.parametrize("mode", ["kill", "interrupt", "exception"])
def test_surviving_nix_build_blocks_restart_until_it_exits(tmp_path, mode):
    process = ProcessRunner()
    for name in ("old", "new"):
        repo = tmp_path / name
        flake = repo / "deployments/example/flake.nix"
        flake.parent.mkdir(parents=True)
        flake.write_text(
            "{ outputs = { self }: { packages.x86_64-linux.deployment-manifest = "
            f'builtins.toFile "{name}-manifest.json" (builtins.toJSON {{ '
            f'bootstrapImage = builtins.toFile "{name}-image" "image"; '
            'terraformConfig = builtins.toFile "test-config" "{}"; hosts = {}; '
            "}); }; }"
        )
        process.run(["git", "init", "-q", str(repo)])
        process.run(["git", "-C", str(repo), "add", "deployments/example/flake.nix"])
    process.run(
        [
            sys.executable,
            str(Path(__file__).with_name("manifest_lock_probe.py")),
            str(tmp_path / "new"),
            str(tmp_path / "old"),
            mode,
        ],
        env={"PYTHONPATH": str(Path(__file__).parents[1])},
        timeout=40,
        capture_output=False,
    )


@pytest.mark.skipif(
    shutil.which("nix") is None, reason="requires the real Nix evaluator"
)
def test_nix_preserves_explicit_lock_descriptor_after_initialization(paths):
    with WorkspaceLock(paths.lock) as lock:
        descriptor = lock.descriptor_for(paths.lock)
        os.write(descriptor, b"explicitly inherited lock\n")
        result = ProcessRunner().run(
            [
                "nix",
                "eval",
                "--impure",
                "--raw",
                "--expr",
                f'builtins.readFile "/proc/self/fd/{descriptor}"',
            ],
            pass_fds=(descriptor,),
        )
        assert result.stdout == "explicitly inherited lock\n"


def test_validate_url_encodes_repository_paths_with_spaces(tmp_path):
    repo = tmp_path / "repo with spaces"
    (repo / ".git").mkdir(parents=True)
    flake_dir = repo / "deployments/example"
    flake_dir.mkdir(parents=True)
    (flake_dir / "flake.nix").write_text("{}\n", encoding="utf-8")
    paths = WorkspacePaths.from_flake_dir(repo / "deployments/example")
    process = RecordingProcess("", "{}")

    NixClient(process, paths).validate()

    assert process.calls[0][0][3] == (
        f"git+file://{str(repo).replace(' ', '%20')}?dir=deployments/example"
        "#checks.x86_64-linux.inventory"
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="requires Git")
@pytest.mark.parametrize("nested", [False, True], ids=["root", "nested"])
def test_sha256_flake_ref_snapshots_only_tracked_worktree(tmp_path, nested):
    repo = tmp_path / "sha256 repo with spaces"
    flake_dir = repo / "deployments/example" if nested else repo
    flake_dir.mkdir(parents=True)
    (repo / ".gitignore").write_text(".state/\n", encoding="utf-8")
    (flake_dir / "flake.nix").write_text(
        '{ description = "indexed"; outputs = { self }: { }; }\n',
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "init", "-q", "--object-format=sha256", str(repo)], check=True
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    (flake_dir / "flake.nix").write_text(
        '{ description = "tracked dirty"; outputs = { self }: { }; }\n',
        encoding="utf-8",
    )
    (repo / "untracked").write_text("exclude me\n", encoding="utf-8")
    private_dir = flake_dir / ".state"
    private_dir.mkdir()
    (private_dir / "private-marker").write_text("exclude me\n", encoding="utf-8")

    client = NixClient(RecordingProcess(), WorkspacePaths.from_flake_dir(flake_dir))
    with client._deployment_flake_ref() as flake_ref:
        parsed = urlsplit(flake_ref)
        snapshot = Path(unquote(parsed.path))
        assert parsed.scheme == "path"
        assert parse_qs(parsed.query) == (
            {"dir": ["deployments/example"]} if nested else {}
        )
        assert "tracked dirty" in (
            snapshot / flake_dir.relative_to(repo) / "flake.nix"
        ).read_text(encoding="utf-8")
        assert not (snapshot / "untracked").exists()
        assert not (snapshot / flake_dir.relative_to(repo) / ".state").exists()


@pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("nix") is None,
    reason="requires Git and Nix to inspect a synthetic flake source",
)
@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_git_flake_source_excludes_ignored_private_marker(tmp_path, object_format):
    repo = tmp_path / "synthetic repo with spaces"
    flake_dir = repo / "deployments/example"
    flake_dir.mkdir(parents=True)
    (flake_dir / "flake.nix").write_text(
        "{ outputs = { self }: { }; }\n", encoding="utf-8"
    )
    (flake_dir / ".gitignore").write_text(".state/\n", encoding="utf-8")
    subprocess.run(
        ["git", "init", "-q", f"--object-format={object_format}", str(repo)],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "add",
            "deployments/example/flake.nix",
            "deployments/example/.gitignore",
        ],
        check=True,
    )
    (flake_dir / "flake.nix").write_text(
        '{ description = "tracked dirty marker"; outputs = { self }: { }; }\n',
        encoding="utf-8",
    )
    private_dir = flake_dir / ".state"
    private_dir.mkdir()
    (private_dir / "private-marker").write_text(
        "synthetic private marker\n", encoding="utf-8"
    )
    paths = WorkspacePaths.from_flake_dir(repo / "deployments/example")
    process = RecordingProcess("", "{}")
    client = NixClient(process, paths)
    client.validate()
    command_flake_ref = process.calls[0][0][3].split("#", 1)[0]
    assert command_flake_ref.startswith(
        "path:" if object_format == "sha256" else "git+file:"
    )

    with client._deployment_flake_ref() as flake_ref:
        archived = subprocess.run(
            [
                "nix",
                "flake",
                "archive",
                "--json",
                "--offline",
                "--no-write-lock-file",
                flake_ref,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    source = Path(json.loads(archived.stdout)["path"])

    assert not (source / ".state/private-marker").exists()
    assert not (source / "deployments/example/.state/private-marker").exists()
    archived_flake = source / "deployments/example/flake.nix"
    assert "tracked dirty marker" in archived_flake.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "output", ["", "\n", "/nix/store/missing-manifest\n", "/one\n/two\n"]
)
def test_build_manifest_rejects_missing_or_ambiguous_output(paths, output):
    process = RecordingProcess(output)

    with (
        WorkspaceLock(paths.lock) as lock,
        pytest.raises(ValueError),
        NixClient(process, paths).build_manifest(lock),
    ):
        pytest.fail("invalid manifest was consumed")
    assert not (paths.state / "deployment-manifest").is_symlink()


def test_diff_closures_uses_exact_local_store_paths(paths):
    process = RecordingProcess("closure difference\n")

    diff = NixClient(process, paths).diff_closures(
        "/nix/store/old-system", "/nix/store/new-system"
    )

    assert diff == "closure difference\n"
    assert process.calls == [
        (
            [
                "nix",
                "store",
                "diff-closures",
                "/nix/store/old-system",
                "/nix/store/new-system",
            ],
            {},
        )
    ]


def test_plan_initial_host_needs_no_external_command(paths, state, manifest):
    process = RecordingProcess()

    entries = NixClient(process, paths).plan(manifest, state)

    assert entries == (NixPlanEntry("runner-01", "initial"),)
    assert process.calls == []


def test_plan_unchanged_host_needs_no_external_command(paths, state, manifest):
    state.advance("runner-01", "/nix/store/new-system", "192.0.2.10")
    process = RecordingProcess()

    entries = NixClient(process, paths).plan(manifest, state)

    assert entries == (NixPlanEntry("runner-01", "unchanged"),)
    assert process.calls == []


def test_plan_changed_host_uses_only_local_closure_diff(paths, state, manifest):
    state.advance("runner-01", "/nix/store/old-system", "192.0.2.10")
    process = RecordingProcess("changed paths\n")

    entries = NixClient(process, paths).plan(manifest, state)

    assert entries == (NixPlanEntry("runner-01", "changed", "changed paths\n"),)
    assert process.calls == [
        (
            [
                "nix",
                "store",
                "diff-closures",
                "/nix/store/old-system",
                "/nix/store/new-system",
            ],
            {},
        )
    ]


def test_plan_reports_removed_profile_without_external_command(paths, state):
    state.advance("retired-01", "/nix/store/old-system", "192.0.2.10")
    manifest = DeploymentManifest(
        "/nix/store/image-qcow2", "/nix/store/terraform-config", {}
    )
    process = RecordingProcess()

    entries = NixClient(process, paths).plan(manifest, state)

    assert entries == (NixPlanEntry("retired-01", "removed"),)
    assert process.calls == []


def test_plan_orders_desired_and_removed_hosts_deterministically(paths, state):
    state.advance("z-retired", "/nix/store/old-z", "192.0.2.10")
    state.advance("a-retired", "/nix/store/old-a", "192.0.2.11")
    state.advance("m-changed", "/nix/store/old-m", "192.0.2.12")
    manifest = DeploymentManifest(
        "/nix/store/image-qcow2",
        "/nix/store/terraform-config",
        {
            "z-initial": HostManifest(
                "/nix/store/new-z", "proxmox_virtual_environment_vm.host_z_initial"
            ),
            "m-changed": HostManifest(
                "/nix/store/new-m", "proxmox_virtual_environment_vm.host_m_changed"
            ),
            "b-initial": HostManifest(
                "/nix/store/new-b", "proxmox_virtual_environment_vm.host_b_initial"
            ),
        },
    )
    process = RecordingProcess("diff m")

    entries = NixClient(process, paths).plan(manifest, state)

    assert entries == (
        NixPlanEntry("b-initial", "initial"),
        NixPlanEntry("m-changed", "changed", "diff m"),
        NixPlanEntry("z-initial", "initial"),
        NixPlanEntry("a-retired", "removed"),
        NixPlanEntry("z-retired", "removed"),
    )
    assert process.calls == [
        (
            [
                "nix",
                "store",
                "diff-closures",
                "/nix/store/old-m",
                "/nix/store/new-m",
            ],
            {},
        )
    ]


def test_all_runner_commands_exclude_ssh_and_nixos_rebuild(paths, state, manifest):
    state.advance("runner-01", "/nix/store/old-system", "192.0.2.10")
    process = RecordingProcess("", "{}", "difference")
    client = NixClient(process, paths)

    client.validate()
    client.plan(manifest, state)

    commands = [part for argv, _ in process.calls for part in argv]
    assert "ssh" not in commands
    assert "nixos-rebuild" not in commands
