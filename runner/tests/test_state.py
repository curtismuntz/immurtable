"""Filesystem transaction tests for the local deployment workspace."""

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from immurtable.models import DeploymentRecord, PlanChanges
from immurtable.process import CommandError, ProcessRunner
from immurtable.state import (
    ApplyJournal,
    DeploymentState,
    LockHeldError,
    NixStoreRoots,
    StateError,
    WorkspaceLock,
    WorkspacePaths,
    validate_dns_label,
)


class FakeRoots:
    """Creates only the link that nix-store would create."""

    def __init__(self):
        self.calls = []
        self.fail = False

    def add(self, closure: str, root: Path) -> None:
        self.calls.append((closure, root))
        if self.fail:
            raise CommandError("nix-store exited with status 1")
        root.unlink(missing_ok=True)
        root.symlink_to(closure)


def test_manifest_root_prepares_private_parents_and_preserves_stale_link(tmp_path):
    from immurtable.state import ManifestRoot

    root = ManifestRoot(tmp_path / ".state/nix/deployment-manifest")
    root.prepare()
    assert (tmp_path / ".state").stat().st_mode & 0o777 == 0o700
    assert root.path.parent.stat().st_mode & 0o777 == 0o700
    root.path.symlink_to("/nix/store/stale")
    root.prepare()
    assert root.path.readlink() == Path("/nix/store/stale")


def test_manifest_root_cleanup_syncs_unlink_and_missing_retry(tmp_path, monkeypatch):
    from immurtable.state import ManifestRoot

    root = ManifestRoot(tmp_path / ".state/deployment-manifest")
    root.prepare()
    root.path.symlink_to("/nix/store/stale")
    sync = os.fsync
    events = []

    def observe_sync(descriptor):
        assert not root.path.is_symlink()
        assert Path(os.readlink(f"/proc/self/fd/{descriptor}")) == root.path.parent
        events.append("sync")
        if len(events) == 1:
            raise OSError("interrupted unlink sync")
        sync(descriptor)

    monkeypatch.setattr(os, "fsync", observe_sync)
    with pytest.raises(OSError, match="interrupted unlink sync"):
        root.clear()
    root.clear()
    assert events == ["sync", "sync"]


def test_manifest_root_missing_cleanup_never_creates_state(tmp_path):
    from immurtable.state import ManifestRoot

    ManifestRoot(tmp_path / ".state/deployment-manifest").clear()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("kind", ["file", "directory", "fifo", "ancestor"])
def test_manifest_root_cleanup_preserves_foreign_files(tmp_path, kind):
    from immurtable.state import ManifestRoot

    root = ManifestRoot(tmp_path / ".state/deployment-manifest")
    if kind == "ancestor":
        external = tmp_path / "external"
        external.mkdir()
        leaf = external / root.path.name
        leaf.symlink_to("/nix/store/external")
        root.path.parent.symlink_to(external)
    else:
        root.prepare()
        leaf = root.path
        if kind == "directory":
            leaf.mkdir()
        elif kind == "fifo":
            os.mkfifo(leaf)
        else:
            leaf.write_text("preserve")
    before = leaf.lstat()
    with pytest.raises(StateError):
        root.clear()
    assert leaf.lstat() == before


def test_nix_store_root_uses_absolute_generation_path(tmp_path):
    class RecordingRunner:
        def __init__(self):
            self.argv = None

        def run(self, argv):
            self.argv = argv

    runner = RecordingRunner()
    root = tmp_path / "profiles/.example-host-1-link"

    NixStoreRoots(runner).add("/nix/store/new-system", root)

    assert runner.argv == [
        "nix-store",
        "--realise",
        "/nix/store/new-system",
        "--add-root",
        str(root),
    ]


@pytest.fixture
def fake_roots():
    return FakeRoots()


def test_register_existing_roots_preserves_all_generations_without_metadata(
    tmp_path, fake_roots
):
    state = DeploymentState(tmp_path, fake_roots)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    generations = {
        ".app-1-link": "/nix/store/old",
        ".app-2-link": "/nix/store/current",
        ".app-1-link-1-link": "/nix/store/other-host",
        ".abandoned-1-link": "/nix/store/abandoned",
    }
    for name, closure in generations.items():
        (profiles / name).symlink_to(closure)
    (profiles / "app").symlink_to(".app-2-link")
    # No readable JSON is necessary, including for unselected generations.
    os.mkfifo(profiles / ".app-1.json")
    (profiles / ".app-2.json").write_text("not JSON")
    ignored = [".app.current.tmp", ".UPPER-1-link", ".app-0-link", ".app-01-link"]
    for name in ignored:
        (profiles / name).symlink_to("/nix/store/ignored")

    state.register_existing_roots()

    assert set(fake_roots.calls) == {
        (closure, profiles / name) for name, closure in generations.items()
    }
    assert (profiles / "app").readlink() == Path(".app-2-link")
    assert (profiles / ".app-2.json").read_text() == "not JSON"
    assert all((profiles / name).is_symlink() for name in ignored)


def test_register_existing_roots_does_not_create_missing_profiles(tmp_path, fake_roots):
    DeploymentState(tmp_path, fake_roots).register_existing_roots()

    assert not fake_roots.calls
    assert not (tmp_path / "profiles").exists()


@pytest.mark.parametrize("kind", ["file", "directory", "fifo", "ancestor"])
def test_register_existing_roots_rejects_foreign_files(tmp_path, fake_roots, kind):
    profiles = tmp_path / "profiles"
    if kind == "ancestor":
        external = tmp_path / "external"
        external.mkdir()
        profiles.symlink_to(external)
        root = external / ".app-1-link"
        root.symlink_to("/nix/store/old")
    else:
        profiles.mkdir()
        root = profiles / ".app-1-link"
        if kind == "file":
            root.write_text("preserve")
        elif kind == "directory":
            root.mkdir()
        else:
            os.mkfifo(root)
    before = root.lstat()

    with pytest.raises(StateError):
        DeploymentState(tmp_path, fake_roots).register_existing_roots()

    assert root.lstat() == before
    assert not fake_roots.calls


def test_failed_root_registration_keeps_retained_generation(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("app", "/nix/store/retained", "192.0.2.10")
    fake_roots.fail = True
    root = tmp_path / "profiles/.app-1-link"
    before = root.lstat()

    with pytest.raises(CommandError):
        state.register_existing_roots()

    # Reading a symlink may update its atime; failure must preserve its inode
    # and target, not prevent read-only metadata inspection.
    assert root.lstat().st_ino == before.st_ino
    assert root.readlink() == Path("/nix/store/retained")
    assert state.current("app").closure == "/nix/store/retained"


@pytest.mark.parametrize(
    "target",
    ["relative", "/tmp/foreign", "/nix/store/recipe.drv", "/nix/store/output/nested"],
)
def test_register_existing_roots_rejects_nonclosure_targets(
    tmp_path, fake_roots, target
):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    root = profiles / ".app-1-link"
    root.symlink_to(target)

    with pytest.raises(StateError):
        DeploymentState(tmp_path, fake_roots).register_existing_roots()

    assert root.readlink() == Path(target)
    assert not fake_roots.calls


@pytest.mark.skipif(
    shutil.which("nix-store") is None,
    reason="requires Nix to inspect real generation root registrations",
)
def test_real_roots_are_registered_at_current_paths_after_workspace_relocation(
    tmp_path,
):
    process = ProcessRunner()
    source = tmp_path / "synthetic-system"
    source.write_text("synthetic deployment closure")
    closure = process.run(["nix-store", "--add", str(source)]).stdout.strip()
    old = tmp_path / "old-workspace"
    state = DeploymentState(old)
    state.advance("app", closure, "192.0.2.10")
    state.advance("app", closure, "192.0.2.11")
    old_roots = [old / f"profiles/.app-{generation}-link" for generation in (1, 2)]
    roots = process.run(["nix-store", "--query", "--roots", closure]).stdout
    assert all(f"{root} -> {closure}" in roots.splitlines() for root in old_roots)
    current = tmp_path / "moved-workspace"
    old.rename(current)
    current_roots = [
        current / f"profiles/.app-{generation}-link" for generation in (1, 2)
    ]
    roots = process.run(["nix-store", "--query", "--roots", closure]).stdout
    assert all(
        f"{root} -> {closure}" not in roots.splitlines() for root in current_roots
    )
    # Re-registration must not depend on complete/readable deployment records.
    (current / "profiles/.app-1.json").unlink()
    (current / "profiles/.app-2.json").write_text("not JSON")

    for _ in range(2):
        with WorkspaceLock(current / "workflow.lock"):
            DeploymentState(current).register_existing_roots()
        roots = process.run(["nix-store", "--query", "--roots", closure]).stdout
        assert all(
            f"{root} -> {closure}" in roots.splitlines() for root in current_roots
        )
        assert all(root.resolve(strict=True) == Path(closure) for root in current_roots)
        assert (current / "profiles/app").readlink() == Path(".app-2-link")


def test_advance_commits_after_gc_root_and_metadata(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("example-host", "/nix/store/new-system", "192.0.2.10")

    assert state.current("example-host") == DeploymentRecord(
        "/nix/store/new-system", "192.0.2.10"
    )
    assert fake_roots.calls == [
        ("/nix/store/new-system", tmp_path / "profiles/.example-host-1-link")
    ]
    assert (tmp_path / "profiles/example-host").readlink() == Path(
        ".example-host-1-link"
    )


def test_failed_root_creation_preserves_current(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("example-host", "/nix/store/old-system", "192.0.2.9")
    fake_roots.fail = True

    with pytest.raises(CommandError):
        state.advance("example-host", "/nix/store/new-system", "192.0.2.10")

    assert state.current("example-host") == DeploymentRecord(
        "/nix/store/old-system", "192.0.2.9"
    )


@pytest.mark.parametrize("failed_name", [".example-host-2.json", "example-host"])
def test_failed_commit_step_preserves_current(
    tmp_path, fake_roots, monkeypatch, failed_name
):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("example-host", "/nix/store/old-system", "192.0.2.9")
    replace = os.replace

    def fail_selected_replace(source, destination):
        if Path(destination).name == failed_name:
            raise OSError("simulated interrupted commit")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_selected_replace)
    with pytest.raises(OSError, match="interrupted commit"):
        state.advance("example-host", "/nix/store/new-system", "192.0.2.10")

    assert state.current("example-host") == DeploymentRecord(
        "/nix/store/old-system", "192.0.2.9"
    )


def test_failed_metadata_write_preserves_current_and_discards_temporary(
    tmp_path, fake_roots, monkeypatch
):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("example-host", "/nix/store/old", "192.0.2.9")
    original_sync = os.fsync
    injected = []

    def fail_sync(descriptor):
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        if path.name.startswith("..example-host-2.json.") and path.suffix == ".tmp":
            injected.append(path)
            raise OSError("disk full")
        original_sync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_sync)
        with pytest.raises(OSError, match="disk full"):
            state.advance("example-host", "/nix/store/new", "192.0.2.10")

    assert state.current("example-host").closure == "/nix/store/old"
    assert len(injected) == 1
    assert not list((tmp_path / "profiles").glob("..example-host-2.json.*.tmp"))


def test_failed_selector_staging_preserves_current(tmp_path, fake_roots, monkeypatch):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("example-host", "/nix/store/old", "192.0.2.9")
    original = Path.symlink_to

    def fail_selector_symlink(path, target, *args, **kwargs):
        if path.name == ".example-host.current.tmp":
            raise OSError("cannot stage selector")
        return original(path, target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "symlink_to", fail_selector_symlink)
        with pytest.raises(OSError, match="cannot stage selector"):
            state.advance("example-host", "/nix/store/new", "192.0.2.10")

    assert state.current("example-host").closure == "/nix/store/old"
    state.advance("example-host", "/nix/store/retry", "192.0.2.11")
    assert (tmp_path / "profiles/example-host").readlink() == Path(
        ".example-host-3-link"
    )


def test_stale_temporary_files_do_not_become_current(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / ".example-host.current.tmp").symlink_to("stale-link")
    (profiles / "..example-host-1.json.tmp").write_text("stale")

    state.advance("example-host", "/nix/store/new-system", "192.0.2.10")

    assert state.current("example-host").closure == "/nix/store/new-system"
    assert (profiles / "example-host").readlink() == Path(".example-host-1-link")


def test_generation_increases_past_abandoned_generation(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("example-host", "/nix/store/one", "192.0.2.9")
    profiles = tmp_path / "profiles"
    (profiles / ".example-host-2-link").symlink_to("/nix/store/abandoned")
    (profiles / ".example-host-2.json").write_text("{}")

    state.advance("example-host", "/nix/store/three", "192.0.2.10")

    assert (profiles / "example-host").readlink() == Path(".example-host-3-link")
    assert state.current("example-host").closure == "/nix/store/three"


def test_invalidate_retains_generation_for_diagnosis(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("example-host", "/nix/store/one", "192.0.2.9")

    state.invalidate("example-host")

    profiles = tmp_path / "profiles"
    assert state.current("example-host") is None
    assert not (profiles / "example-host").exists()
    assert (profiles / ".example-host-1-link").is_symlink()
    assert (profiles / ".example-host-1.json").exists()
    assert state.list_hosts() == ()


def test_remove_unlinks_only_validated_hosts_generations(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("example-host", "/nix/store/one", "192.0.2.9")
    state.advance("example-host", "/nix/store/two", "192.0.2.10")
    state.advance("other-host", "/nix/store/other", "192.0.2.11")
    (tmp_path / "profiles/example-host-note").write_text("keep")

    state.remove("example-host")

    assert state.current("example-host") is None
    assert state.current("other-host").closure == "/nix/store/other"
    assert (tmp_path / "profiles/example-host-note").read_text() == "keep"
    assert not list((tmp_path / "profiles").glob(".example-host-*-link"))
    assert not list((tmp_path / "profiles").glob(".example-host-*.json"))
    assert state.list_hosts() == ("other-host",)


@pytest.mark.parametrize("host", ["", "UPPER", "-bad", "bad-", "../escape", "a" * 64])
def test_host_validation_precedes_any_file_operation(tmp_path, fake_roots, host):
    state = DeploymentState(tmp_path, fake_roots)
    for operation in (
        lambda: state.current(host),
        lambda: state.advance(host, "/nix/store/one", "192.0.2.9"),
        lambda: state.invalidate(host),
        lambda: state.remove(host),
    ):
        with pytest.raises(ValueError, match="invalid DNS label"):
            operation()
    assert not (tmp_path / "profiles").exists()


def test_dns_label_allows_valid_single_and_hyphenated_names():
    assert validate_dns_label("a") == "a"
    assert validate_dns_label("example-host") == "example-host"


def test_metadata_is_private_and_json_is_complete(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("example-host", "/nix/store/one", "192.0.2.9")
    metadata = tmp_path / "profiles/.example-host-1.json"

    assert json.loads(metadata.read_text()) == {
        "closure": "/nix/store/one",
        "target": "192.0.2.9",
    }
    assert metadata.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "profiles").stat().st_mode & 0o777 == 0o700


def test_nested_workspace_directories_are_private(tmp_path, fake_roots):
    (tmp_path / ".git").mkdir()
    (tmp_path / "deployments/example").mkdir(parents=True)
    (tmp_path / "deployments/example/flake.nix").write_text("{}")
    paths = WorkspacePaths.from_flake_dir(tmp_path / "deployments/example")

    DeploymentState(paths, fake_roots).advance(
        "example-host", "/nix/store/one", "192.0.2.9"
    )

    for directory in (paths.state, paths.state / "nixos", paths.profiles):
        assert directory.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    "contents", ["{", '{"closure": 1, "target": "x"}', '{"closure": "x"}']
)
def test_malformed_current_metadata_is_not_silently_ignored(
    tmp_path, fake_roots, contents
):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("example-host", "/nix/store/one", "192.0.2.9")
    (tmp_path / "profiles/.example-host-1.json").write_text(contents)

    with pytest.raises(StateError):
        state.current("example-host")


def test_list_hosts_ignores_generation_and_temporary_files(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("z-host", "/nix/store/z", "192.0.2.9")
    state.advance("a-host", "/nix/store/a", "192.0.2.10")
    (tmp_path / "profiles/.other.current.tmp").symlink_to(".a-host-1-link")

    assert state.list_hosts() == ("a-host", "z-host")


def test_journal_round_trip_and_private_mode(tmp_path):
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    changes = PlanChanges(
        created=frozenset({"z-host", "a-host"}),
        replaced=frozenset({"b-host"}),
        updated=frozenset({"c-host"}),
        deleted=frozenset({"d-host"}),
    )

    assert journal.load() is None
    journal.save(changes)

    assert journal.load() == changes
    assert json.loads(journal.path.read_text())["created"] == ["a-host", "z-host"]
    assert journal.path.stat().st_mode & 0o777 == 0o600
    assert journal.path.parent.stat().st_mode & 0o777 == 0o700
    journal.clear()
    assert journal.load() is None


@pytest.mark.parametrize(
    "contents",
    [
        "{",
        "[]",
        '{"created": ["x"], "unknown": []}',
        '{"created": "x"}',
        '{"created": [3]}',
    ],
)
def test_journal_rejects_malformed_data(tmp_path, contents):
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    journal.path.write_text(contents)

    with pytest.raises(StateError):
        journal.load()


def test_journal_failed_replace_preserves_previous_value(tmp_path, monkeypatch):
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    old = PlanChanges(created=frozenset({"old"}))
    journal.save(old)
    replace = os.replace

    def fail_journal_replace(source, destination):
        if Path(destination) == journal.path:
            raise OSError("simulated interrupted journal")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_journal_replace)
    with pytest.raises(OSError, match="interrupted journal"):
        journal.save(PlanChanges(created=frozenset({"new"})))

    assert journal.load() == old


def test_journal_ignores_stale_temporary_file(tmp_path):
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    (tmp_path / ".apply-journal.json.tmp").write_text("stale")

    assert journal.load() is None
    journal.save(PlanChanges(created=frozenset({"a-host"})))
    assert journal.load().created == frozenset({"a-host"})


def test_second_nonblocking_lock_is_rejected(tmp_path):
    path = tmp_path / "workflow.lock"
    with WorkspaceLock(path), pytest.raises(LockHeldError), WorkspaceLock(path):
        pass

    with WorkspaceLock(path):
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700


def test_workspace_paths_stay_under_selected_flake(tmp_path):
    (tmp_path / ".git").mkdir()
    flake = tmp_path / "deployments/primary"
    flake.mkdir(parents=True)
    (flake / "flake.nix").write_text("{}")

    paths = WorkspacePaths.from_flake_dir(flake)

    assert paths.git_root == tmp_path
    assert paths.flake_dir == flake
    assert paths.state == flake / ".state"
    assert paths.opentofu == paths.state / "opentofu"
    assert paths.profiles == paths.state / "nixos/profiles"
    assert paths.known_hosts == paths.state / "ssh/known_hosts"
    assert paths.journal == paths.state / "apply-journal.json"
    assert paths.lock == paths.state / "workflow.lock"


def test_state_symlink_cannot_redirect_mutations(tmp_path, fake_roots):
    (tmp_path / ".git").mkdir()
    (tmp_path / "deployments/example").mkdir(parents=True)
    (tmp_path / "deployments/example/flake.nix").write_text("{}")
    paths = WorkspacePaths.from_flake_dir(tmp_path / "deployments/example")
    outside = tmp_path / "outside"
    outside.mkdir()
    paths.state.symlink_to(outside, target_is_directory=True)

    with pytest.raises(StateError):
        DeploymentState(paths, fake_roots).advance(
            "example-host", "/nix/store/one", "192.0.2.9"
        )
    with pytest.raises(StateError):
        DeploymentState(paths, fake_roots).remove("example-host")
    with pytest.raises(StateError):
        ApplyJournal(paths.journal).save(PlanChanges())
    with pytest.raises(StateError), WorkspaceLock(paths.lock):
        pass
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("missing", [".git", "flake.nix"])
def test_workspace_paths_reject_invalid_deployment_flake(tmp_path, missing):
    (tmp_path / ".git").mkdir()
    flake = tmp_path / "deployments/primary"
    flake.mkdir(parents=True)
    (flake / "flake.nix").write_text("{}")
    target = tmp_path / missing if missing == ".git" else flake / missing
    if target.is_dir():
        target.rmdir()
    else:
        target.unlink()

    with pytest.raises(ValueError):
        WorkspacePaths.from_flake_dir(flake)
    assert not (flake / ".state").exists()


def test_process_runner_uses_argv_and_copied_environment():
    result = ProcessRunner().run(
        [sys.executable, "-c", "import os; print(os.environ['RUNNER_TEST_VALUE'])"],
        env={"RUNNER_TEST_VALUE": "value with spaces"},
    )

    assert result.stdout.strip() == "value with spaces"
    assert "RUNNER_TEST_VALUE" not in os.environ


@pytest.mark.parametrize("exit_kind", ["normal", "exception", "interrupt"])
def test_lock_exit_keeps_inherited_description_locked(tmp_path, exit_kind):
    path = tmp_path / "workflow.lock"
    lock = WorkspaceLock(path)
    inherited = None
    try:
        try:
            with lock:
                inherited = os.dup(lock.descriptor_for(path))
                if exit_kind == "exception":
                    raise RuntimeError("owner failed")
                if exit_kind == "interrupt":
                    raise KeyboardInterrupt
        except (RuntimeError, KeyboardInterrupt):
            pass
        with pytest.raises(LockHeldError), WorkspaceLock(path):
            pytest.fail("parent exit unlocked the inherited description")
        with pytest.raises(StateError):
            lock.descriptor_for(path)
    finally:
        if inherited is not None:
            os.close(inherited)
    with WorkspaceLock(path):
        pass


def test_lock_descriptor_requires_held_matching_inode(tmp_path):
    path = tmp_path / "workflow.lock"
    lock = WorkspaceLock(path)
    with pytest.raises(StateError):
        lock.descriptor_for(path)
    with lock:
        descriptor = lock.descriptor_for(path)
        assert not os.get_inheritable(descriptor)
        with pytest.raises(StateError):
            lock.descriptor_for(tmp_path / "other.lock")
        path.rename(tmp_path / "old.lock")
        path.touch()
        with pytest.raises(StateError):
            lock.descriptor_for(path)


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_failed_lock_acquisition_never_exposes_a_descriptor(
    tmp_path, monkeypatch, failure
):
    from immurtable import state

    lock = WorkspaceLock(tmp_path / "workflow.lock")
    flock = state.fcntl.flock

    def fail(*args):
        raise failure

    monkeypatch.setattr(state.fcntl, "flock", fail)
    with pytest.raises(failure), lock:
        pytest.fail("lock acquisition succeeded")
    with pytest.raises(StateError):
        lock.descriptor_for(lock.path)
    monkeypatch.setattr(state.fcntl, "flock", flock)
    with lock:
        assert os.fstat(lock.descriptor_for(lock.path)) == lock.path.stat()


def test_process_passes_only_explicit_descriptors(tmp_path):
    with (
        (tmp_path / "selected").open("w+") as selected,
        (tmp_path / "private").open("w+") as private,
    ):
        selected.write("selected contents")
        selected.flush()
        selected.seek(0)
        # Even an accidentally inheritable descriptor must not leak.
        os.set_inheritable(private.fileno(), True)
        result = ProcessRunner().run(
            [
                sys.executable,
                "-c",
                (
                    "import os, sys; "
                    "print(os.read(int(sys.argv[1]), 100).decode()); "
                    "print(os.path.exists('/proc/self/fd/' + sys.argv[2]))"
                ),
                str(selected.fileno()),
                str(private.fileno()),
            ],
            pass_fds=(selected.fileno(),),
        )
        assert result.stdout.splitlines() == ["selected contents", "False"]
        result = ProcessRunner().run(
            [
                sys.executable,
                "-c",
                "import os, sys; print(os.path.exists('/proc/self/fd/' + sys.argv[1]))",
                str(selected.fileno()),
            ],
        )
        assert result.stdout.strip() == "False"


@pytest.mark.parametrize(
    "descriptors",
    [None, [3], (True,), (-1,), (0,), (3, 3), (999999,), ("secret-marker",)],
)
def test_process_rejects_invalid_pass_fds_without_logging_values(descriptors):
    with pytest.raises(ValueError) as caught:
        ProcessRunner().run(
            [sys.executable, "-c", "raise AssertionError"], pass_fds=descriptors
        )
    assert "secret-marker" not in str(caught.value)


def test_process_failure_reports_executable_and_code_without_environment():
    with pytest.raises(CommandError) as error:
        ProcessRunner().run(
            [sys.executable, "-c", "import sys; sys.exit(7)"],
            env={"SECRET_MARKER": "never-show-me"},
        )

    assert sys.executable in str(error.value)
    assert "7" in str(error.value)
    assert "never-show-me" not in str(error.value)


def test_process_timeout_kills_command_without_exposing_output_or_environment():
    with pytest.raises(CommandError) as error:
        ProcessRunner().run(
            [
                sys.executable,
                "-c",
                "import time; print('captured-secret', flush=True); time.sleep(5)",
            ],
            env={"SECRET_MARKER": "environment-secret"},
            timeout=0.1,
        )

    assert "timed out" in str(error.value)
    assert "captured-secret" not in str(error.value)
    assert "environment-secret" not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__context__ is None


@pytest.mark.parametrize(
    "deployment_order",
    [("app", "app-1-link"), ("app-1-link", "app")],
)
@pytest.mark.parametrize(
    "removal_order",
    [("app", "app-1-link"), ("app-1-link", "app")],
)
def test_valid_colliding_names_keep_independent_state_in_both_orders(
    tmp_path, fake_roots, deployment_order, removal_order
):
    state = DeploymentState(tmp_path, fake_roots)
    closures = {"app": "/nix/store/app", "app-1-link": "/nix/store/other"}
    for host in deployment_order:
        state.advance(host, closures[host], "192.0.2.10")

    assert state.current("app").closure == "/nix/store/app"
    assert state.current("app-1-link").closure == "/nix/store/other"
    assert state.list_hosts() == ("app", "app-1-link")
    assert (tmp_path / "profiles/app").readlink() == Path(".app-1-link")
    assert (tmp_path / "profiles/app-1-link").readlink() == Path(".app-1-link-1-link")

    first, second = removal_order
    state.remove(first)
    assert state.current(first) is None
    assert state.current(second).closure == closures[second]
    state.remove(second)
    assert state.list_hosts() == ()
    assert list((tmp_path / "profiles").iterdir()) == []


@pytest.mark.parametrize("damage", ["missing", "regular", "wrong-closure"])
def test_current_rejects_missing_or_contradictory_generation_root(
    tmp_path, fake_roots, damage
):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("app", "/nix/store/expected", "192.0.2.10")
    root = tmp_path / "profiles" / (tmp_path / "profiles/app").readlink()
    root.unlink()
    if damage == "regular":
        root.write_text("/nix/store/expected")
    elif damage == "wrong-closure":
        root.symlink_to("/nix/store/other")

    with pytest.raises(StateError):
        state.current("app")


def test_current_rejects_metadata_leaf_symlink(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("app", "/nix/store/expected", "192.0.2.10")
    root_name = (tmp_path / "profiles/app").readlink().name
    metadata = tmp_path / "profiles" / f"{root_name.removesuffix('-link')}.json"
    external = tmp_path / "external.json"
    external.write_text(metadata.read_text())
    metadata.unlink()
    metadata.symlink_to(external)

    with pytest.raises(StateError):
        state.current("app")


def test_state_reads_reject_symlinked_parent(tmp_path, fake_roots):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("app", "/nix/store/expected", "192.0.2.10")
    profiles = tmp_path / "profiles"
    external = tmp_path / "external"
    external.mkdir()
    profiles.rename(external / "profiles")
    profiles.symlink_to(external / "profiles", target_is_directory=True)

    with pytest.raises(StateError):
        state.current("app")
    with pytest.raises(StateError):
        state.list_hosts()


def test_journal_dangling_symlink_is_invalid_pending_state(tmp_path):
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    journal.path.symlink_to(tmp_path / "missing.json")

    with pytest.raises(StateError):
        journal.load()


def test_journal_read_rejects_external_leaf_and_parent_symlinks(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    real = ApplyJournal(external / "apply-journal.json")
    real.save(PlanChanges(created=frozenset({"app"})))
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    journal.path.symlink_to(real.path)

    with pytest.raises(StateError):
        journal.load()

    journal.path.unlink()
    parent = tmp_path / "state"
    parent.symlink_to(external, target_is_directory=True)
    with pytest.raises(StateError):
        ApplyJournal(parent / "apply-journal.json").load()


def test_same_lock_object_reentry_cannot_release_outer_lock(tmp_path):
    path = tmp_path / "workflow.lock"
    lock = WorkspaceLock(path)

    with lock:
        with pytest.raises(LockHeldError), lock:
            pass
        with pytest.raises(LockHeldError), WorkspaceLock(path):
            pass

    with WorkspaceLock(path):
        pass


@pytest.mark.parametrize(
    "bad_field, bad_value",
    [
        ("created", "app"),
        ("replaced", [3]),
        ("updated", ["../escape"]),
        ("deleted", ["UPPER"]),
    ],
)
def test_journal_rejects_malformed_values_with_complete_schema(
    tmp_path, bad_field, bad_value
):
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    data = {"created": [], "replaced": [], "updated": [], "deleted": []}
    data[bad_field] = bad_value
    journal.path.write_text(json.dumps(data))

    with pytest.raises(StateError):
        journal.load()


def test_journal_rejects_unknown_key_with_complete_schema(tmp_path):
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    data = {
        "created": [],
        "replaced": [],
        "updated": [],
        "deleted": [],
        "unknown": [],
    }
    journal.path.write_text(json.dumps(data))

    with pytest.raises(StateError):
        journal.load()


def test_new_state_directories_are_fsynced_before_root_creation(
    tmp_path, fake_roots, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / "deployments/example").mkdir(parents=True)
    (tmp_path / "deployments/example/flake.nix").write_text("{}")
    paths = WorkspacePaths.from_flake_dir(tmp_path / "deployments/example")
    events = []
    original_sync = os.fsync
    original_add = fake_roots.add

    def record_sync(descriptor):
        events.append(("sync", Path(os.readlink(f"/proc/self/fd/{descriptor}"))))
        original_sync(descriptor)

    def record_add(closure, root):
        events.append(("add", root))
        original_add(closure, root)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", record_sync)
        patch.setattr(fake_roots, "add", record_add)
        DeploymentState(paths, fake_roots).advance(
            "app", "/nix/store/app", "192.0.2.10"
        )

    add_index = events.index(("add", paths.profiles / ".app-1-link"))
    assert events.index(("sync", tmp_path / "deployments/example")) < add_index
    assert events.index(("sync", paths.state)) < add_index
    assert events.index(("sync", paths.state / "nixos")) < add_index


def test_advance_fsyncs_root_metadata_and_selector_in_commit_order(
    tmp_path, fake_roots, monkeypatch
):
    events = []
    original_sync = os.fsync
    original_replace = os.replace
    original_add = fake_roots.add

    def record_sync(descriptor):
        events.append(("sync", Path(os.readlink(f"/proc/self/fd/{descriptor}"))))
        original_sync(descriptor)

    def record_replace(source, destination):
        events.append(("replace", Path(destination)))
        original_replace(source, destination)

    def record_add(closure, root):
        events.append(("add", root))
        original_add(closure, root)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", record_sync)
        patch.setattr(os, "replace", record_replace)
        patch.setattr(fake_roots, "add", record_add)
        DeploymentState(tmp_path, fake_roots).advance(
            "app", "/nix/store/app", "192.0.2.10"
        )

    profiles = tmp_path / "profiles"
    root = profiles / ".app-1-link"
    metadata = profiles / ".app-1.json"
    selector = profiles / "app"
    root_index = events.index(("add", root))
    metadata_index = events.index(("replace", metadata))
    selector_index = events.index(("replace", selector))
    profile_syncs = [
        index for index, event in enumerate(events) if event == ("sync", profiles)
    ]
    assert root_index < profile_syncs[0] < metadata_index
    assert metadata_index < profile_syncs[1] < selector_index
    assert selector_index < profile_syncs[2]


def test_invalidation_and_removal_fsync_their_directory_entries(
    tmp_path, fake_roots, monkeypatch
):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("app", "/nix/store/app", "192.0.2.10")
    events = []
    original_sync = os.fsync
    original_unlink = Path.unlink

    def record_sync(descriptor):
        events.append(("sync", Path(os.readlink(f"/proc/self/fd/{descriptor}"))))
        original_sync(descriptor)

    def record_unlink(path, *args, **kwargs):
        events.append(("unlink", path))
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", record_sync)
        patch.setattr(Path, "unlink", record_unlink)
        state.invalidate("app")

    profiles = tmp_path / "profiles"
    assert events.index(("unlink", profiles / "app")) < events.index(("sync", profiles))
    events.clear()
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", record_sync)
        patch.setattr(Path, "unlink", record_unlink)
        state.remove("app")

    last_unlink = max(
        index for index, event in enumerate(events) if event[0] == "unlink"
    )
    last_sync = max(
        index for index, event in enumerate(events) if event == ("sync", profiles)
    )
    assert last_unlink < last_sync


def test_journal_publication_and_clear_fsync_parent_after_change(tmp_path, monkeypatch):
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    events = []
    original_sync = os.fsync
    original_replace = os.replace
    original_unlink = Path.unlink

    def record_sync(descriptor):
        events.append(("sync", Path(os.readlink(f"/proc/self/fd/{descriptor}"))))
        original_sync(descriptor)

    def record_replace(source, destination):
        events.append(("replace", Path(destination)))
        original_replace(source, destination)

    def record_unlink(path, *args, **kwargs):
        events.append(("unlink", path))
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", record_sync)
        patch.setattr(os, "replace", record_replace)
        patch.setattr(Path, "unlink", record_unlink)
        journal.save(PlanChanges(created=frozenset({"app"})))
        save_events = events.copy()
        events.clear()
        journal.clear()

    assert save_events.index(("replace", journal.path)) < save_events.index(
        ("sync", tmp_path)
    )
    assert events.index(("unlink", journal.path)) < events.index(("sync", tmp_path))


def test_invalidation_retry_syncs_missing_selector_before_journal_clear(
    tmp_path, fake_roots, monkeypatch
):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("app", "/nix/store/app", "192.0.2.10")
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    journal.save(PlanChanges(replaced=frozenset({"app"})))
    profiles = tmp_path / "profiles"
    events = []
    fail_once = True
    original_sync = os.fsync

    def interrupt_sync(descriptor):
        nonlocal fail_once
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        events.append(path)
        if path == profiles and fail_once:
            fail_once = False
            raise OSError("interrupted profile sync")
        original_sync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupt_sync)
        with pytest.raises(OSError, match="interrupted profile sync"):
            state.invalidate("app")
        assert state.current("app") is None
        assert journal.load().replaced == frozenset({"app"})
        events.clear()
        state.invalidate("app")
        journal.clear()

    assert events.index(profiles) < events.index(tmp_path)
    assert journal.load() is None


def test_invalidate_is_noop_when_profiles_directory_is_absent(
    tmp_path, fake_roots, monkeypatch
):
    state = DeploymentState(tmp_path, fake_roots)

    def unexpected_sync(descriptor):
        raise AssertionError("no directory exists to sync")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", unexpected_sync)
        state.invalidate("app")

    assert not (tmp_path / "profiles").exists()


def test_remove_retry_syncs_profiles_after_failed_final_sync(
    tmp_path, fake_roots, monkeypatch
):
    state = DeploymentState(tmp_path, fake_roots)
    state.advance("app", "/nix/store/app", "192.0.2.10")
    profiles = tmp_path / "profiles"
    original_sync = os.fsync
    profile_sync_count = 0

    def interrupt_last_sync(descriptor):
        nonlocal profile_sync_count
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        if path == profiles:
            profile_sync_count += 1
            if profile_sync_count == 2:
                raise OSError("interrupted removal sync")
        original_sync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupt_last_sync)
        with pytest.raises(OSError, match="interrupted removal sync"):
            state.remove("app")

    assert list(profiles.iterdir()) == []
    assert profile_sync_count == 2
    retried_syncs = []

    def record_retry_sync(descriptor):
        retried_syncs.append(Path(os.readlink(f"/proc/self/fd/{descriptor}")))
        original_sync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", record_retry_sync)
        state.remove("app")

    assert profiles in retried_syncs


def test_journal_clear_retry_syncs_parent_after_failed_sync(tmp_path, monkeypatch):
    journal = ApplyJournal(tmp_path / "apply-journal.json")
    journal.save(PlanChanges(created=frozenset({"app"})))
    original_sync = os.fsync
    fail_once = True
    synced = []

    def interrupt_sync(descriptor):
        nonlocal fail_once
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        synced.append(path)
        if path == tmp_path and fail_once:
            fail_once = False
            raise OSError("interrupted journal sync")
        original_sync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupt_sync)
        with pytest.raises(OSError, match="interrupted journal sync"):
            journal.clear()
        assert journal.load() is None
        synced.clear()
        journal.clear()

    assert synced == [tmp_path]


def test_journal_clear_is_noop_when_parent_directory_is_absent(tmp_path, monkeypatch):
    journal = ApplyJournal(tmp_path / "missing/apply-journal.json")

    def unexpected_sync(descriptor):
        raise AssertionError("no directory exists to sync")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", unexpected_sync)
        journal.clear()

    assert not journal.path.parent.exists()


@pytest.mark.parametrize("interrupted_directory", ["state", "nixos", "profiles"])
def test_advance_retry_syncs_previously_created_ancestor_before_root(
    tmp_path, fake_roots, monkeypatch, interrupted_directory
):
    (tmp_path / ".git").mkdir()
    (tmp_path / "deployments/example").mkdir(parents=True)
    (tmp_path / "deployments/example/flake.nix").write_text("{}")
    paths = WorkspacePaths.from_flake_dir(tmp_path / "deployments/example")
    directories = {
        "state": paths.state,
        "nixos": paths.state / "nixos",
        "profiles": paths.profiles,
    }
    directory = directories[interrupted_directory]
    interrupted_parent = directory.parent
    original_sync = os.fsync
    interrupted = []

    def interrupt_sync(descriptor):
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        if path == interrupted_parent and not interrupted:
            interrupted.append(path)
            raise OSError("interrupted ancestor sync")
        original_sync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupt_sync)
        with pytest.raises(OSError, match="interrupted ancestor sync"):
            DeploymentState(paths, fake_roots).advance(
                "app", "/nix/store/app", "192.0.2.10"
            )

    assert interrupted == [interrupted_parent]
    assert directory.is_dir()
    events = []
    original_add = fake_roots.add

    def record_sync(descriptor):
        events.append(("sync", Path(os.readlink(f"/proc/self/fd/{descriptor}"))))
        original_sync(descriptor)

    def record_add(closure, root):
        events.append(("add", root))
        original_add(closure, root)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", record_sync)
        patch.setattr(fake_roots, "add", record_add)
        retried_state = DeploymentState(paths, fake_roots)
        retried_state.advance("app", "/nix/store/app", "192.0.2.10")

    assert events.index(("sync", interrupted_parent)) < events.index(
        ("add", paths.profiles / ".app-1-link")
    )
    assert retried_state.current("app").closure == "/nix/store/app"


def test_journal_retry_syncs_existing_state_ancestor_before_publication(
    tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / "deployments/example").mkdir(parents=True)
    (tmp_path / "deployments/example/flake.nix").write_text("{}")
    paths = WorkspacePaths.from_flake_dir(tmp_path / "deployments/example")
    state_parent = paths.state.parent
    original_sync = os.fsync
    original_replace = os.replace
    interrupted = []

    def interrupt_sync(descriptor):
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        if path == state_parent and not interrupted:
            interrupted.append(path)
            raise OSError("interrupted state sync")
        original_sync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupt_sync)
        with pytest.raises(OSError, match="interrupted state sync"):
            ApplyJournal(paths.journal).save(PlanChanges(created=frozenset({"app"})))

    assert paths.state.is_dir()
    assert interrupted == [state_parent]
    events = []

    def record_sync(descriptor):
        events.append(("sync", Path(os.readlink(f"/proc/self/fd/{descriptor}"))))
        original_sync(descriptor)

    def record_replace(source, destination):
        events.append(("replace", Path(destination)))
        original_replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", record_sync)
        patch.setattr(os, "replace", record_replace)
        retried_journal = ApplyJournal(paths.journal)
        retried_journal.save(PlanChanges(created=frozenset({"app"})))

    assert events.index(("sync", state_parent)) < events.index(
        ("replace", paths.journal)
    )
    assert retried_journal.load().created == frozenset({"app"})
