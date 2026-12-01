"""Locked infrastructure transactions and recoverable NixOS deployment."""

from collections.abc import Callable, Collection
from pathlib import Path

from immurtable.deploy import KnownHosts, NixosDeployer, SshWaiter
from immurtable.models import PlanChanges
from immurtable.nix import NixClient, NixPlanEntry
from immurtable.process import ProcessRunner
from immurtable.state import (
    ApplyJournal,
    DeploymentState,
    NixStoreRoots,
    WorkspaceLock,
    WorkspacePaths,
)
from immurtable.tofu import OpenTofuClient


class WorkflowError(RuntimeError):
    """Infrastructure outputs cannot satisfy the selected deployment."""


def format_nix_plan_entry(entry: NixPlanEntry) -> str:
    """Formats an offline closure comparison without external commands."""
    heading = f"{entry.host}: {entry.status}"
    return heading if entry.diff is None else f"{heading}\n{entry.diff.rstrip()}"


class Workflow:
    """Coordinates services with explicit journal and profile commit points."""

    def __init__(
        self,
        *,
        nix: NixClient,
        tofu: OpenTofuClient,
        state: DeploymentState,
        journal: ApplyJournal,
        lock: WorkspaceLock,
        known_hosts: KnownHosts,
        waiter: SshWaiter,
        deployer: NixosDeployer,
    ):
        self.nix = nix
        self.tofu = tofu
        self.state = state
        self.journal = journal
        self.lock = lock
        self.known_hosts = known_hosts
        self.waiter = waiter
        self.deployer = deployer

    @classmethod
    def from_flake_dir(
        cls,
        flake_dir: Path,
        engine_source: str | None = None,
        engine_nar_hash: str | None = None,
    ) -> "Workflow":
        """Wires services without creating workspace state or running commands."""
        paths = WorkspacePaths.from_flake_dir(flake_dir)
        process = ProcessRunner()
        return cls(
            nix=NixClient(process, paths, engine_source, engine_nar_hash),
            tofu=OpenTofuClient(process, paths),
            state=DeploymentState(paths, NixStoreRoots(process)),
            journal=ApplyJournal(paths.journal),
            lock=WorkspaceLock(paths.lock),
            known_hosts=KnownHosts(process, paths),
            waiter=SshWaiter(process, paths),
            deployer=NixosDeployer(process, paths),
        )

    def validate(self) -> int:
        """Checks Nix and Terraform in disposable state without credentials."""
        terraform_json = self.nix.validate()
        self.tofu.validate(terraform_json)
        return 0

    def plan(self) -> int:
        """Displays infrastructure and offline NixOS plans without SSH."""
        with self.lock:
            self.state.register_existing_roots()
            self.validate()
            with self.nix.build_manifest(self.lock) as manifest:
                self.tofu.materialize(manifest)
                self.tofu.initialize()
                self.tofu.plan()
                entries = self.nix.plan(manifest, self.state)
                for entry in sorted(entries, key=lambda item: item.host):
                    print(format_nix_plan_entry(entry))
        return 0

    def recover_pending_actions(self, current_targets: Collection[str] | None) -> None:
        """Cleans known actions, retaining deletions without confirmed absence.

        None means outputs have not established membership yet. Key cleanup
        must finish durably before profiles or their journal intent are consumed.
        """
        changes = self.journal.load()
        if changes is None:
            return
        for host in sorted(changes.created | changes.replaced):
            record = self.state.current(host)
            self.known_hosts.remove_host(
                host, additional_targets=() if record is None else (record.target,)
            )
            self.state.invalidate(host)
        unresolved = set()
        for host in sorted(changes.deleted):
            if current_targets is None or host in current_targets:
                unresolved.add(host)
                continue
            record = self.state.current(host)
            self.known_hosts.remove_host(
                host, additional_targets=() if record is None else (record.target,)
            )
            self.state.remove(host)
        if unresolved:
            self.journal.save(PlanChanges(deleted=frozenset(unresolved)))
        else:
            self.journal.clear()

    def apply(self, input_fn: Callable[[str], str]) -> int:
        """Applies one approved infrastructure plan, then exact host closures."""
        with self.lock:
            self.state.register_existing_roots()
            self.validate()
            with self.nix.build_manifest(self.lock) as manifest:
                self.tofu.materialize(manifest)
                self.tofu.initialize()

                if self.journal.load() is not None:
                    self.recover_pending_actions(self.tofu.recovery_target_hosts())

                changes = self.tofu.create_saved_plan()
                # Until apply takes ownership, every exit must discard the plan.
                handed_to_apply = False
                try:
                    nix_entries = self.nix.plan(manifest, self.state)
                    for entry in sorted(nix_entries, key=lambda item: item.host):
                        print(format_nix_plan_entry(entry))
                    if input_fn("Apply this plan? Type yes: ") != "yes":
                        return 1
                    # Persist unresolved cleanup alongside the newly approved plan.
                    pending = self.journal.load() or PlanChanges()
                    changes = PlanChanges(
                        created=changes.created | pending.created,
                        replaced=changes.replaced | pending.replaced,
                        updated=changes.updated | pending.updated,
                        deleted=changes.deleted | pending.deleted,
                    )
                    self.journal.save(changes)
                    handed_to_apply = True
                    self.tofu.apply_saved_plan()
                finally:
                    if not handed_to_apply:
                        self.tofu.discard_saved_plan()

                targets = self.tofu.deployment_targets()
                self.recover_pending_actions(targets)

                deploy_hosts = (
                    changes.created
                    | changes.replaced
                    | {
                        entry.host
                        for entry in nix_entries
                        if entry.status in {"initial", "changed"}
                    }
                )
                for host in sorted(deploy_hosts):
                    if host not in manifest.hosts or host not in targets:
                        raise WorkflowError(
                            f"missing deployment manifest or target for {host}"
                        )
                    desired = manifest.hosts[host]
                    target = targets[host].address
                    self.known_hosts.remember(host, target)
                    authorization = self.known_hosts.begin_trust_attempt(host, target)
                    try:
                        self.waiter.wait(host, target, accept_new=authorization)
                    except Exception:
                        # A finalization safety failure takes precedence, preserving
                        # the readiness error as context. Interruptions stay attempted.
                        self.known_hosts.finalize_failed_trust_attempt(
                            host, target, accept_new_authorized=authorization
                        )
                        raise
                    self.known_hosts.commit_accepted_trust(host, target)
                    self.deployer.deploy(host, desired.closure, target)
                    self.known_hosts.retain(host, target)
                    self.state.advance(host, desired.closure, target)
        return 0
