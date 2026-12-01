"""OpenTofu workspace commands and strict deployment output parsing."""

import ipaddress
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from immurtable.models import DeploymentTarget, PlanChanges
from immurtable.nix import DeploymentManifest
from immurtable.process import ProcessRunner
from immurtable.state import (
    WorkspacePaths,
    _private_parent,
    _reject_symlink_parents,
    _sync_directory,
    validate_dns_label,
)

_HOST_PREFIX = "proxmox_virtual_environment_vm.host_"
_DELETED_HOST = re.compile(
    r"proxmox_virtual_environment_vm\.host_([a-z0-9](?:[a-z0-9_]*[a-z0-9])?)\Z"
)
_ACTION_STATUS = {
    ("create",): "created",
    ("delete", "create"): "replaced",
    ("create", "delete"): "replaced",
    ("update",): "updated",
    ("delete",): "deleted",
    ("no-op",): "unchanged",
}


class OpenTofuError(RuntimeError):
    """OpenTofu returned invalid deployment data or lacks credentials."""


def _json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise OpenTofuError("OpenTofu returned duplicate JSON fields")
        result[key] = value
    return result


def _load_json(output: str) -> object:
    if not output.strip():
        raise OpenTofuError("OpenTofu returned empty JSON output")
    try:
        return json.loads(output, object_pairs_hook=_json_object)
    except json.JSONDecodeError as error:
        raise OpenTofuError("OpenTofu returned invalid JSON output") from error


def parse_plan_changes(
    plan_json: Mapping[str, object], resource_map: Mapping[str, str]
) -> PlanChanges:
    """Classifies managed VM changes, including removed inventory hosts."""
    if not isinstance(plan_json, Mapping):
        raise OpenTofuError("OpenTofu plan must be an object")
    resource_changes = plan_json.get("resource_changes", [])
    if not isinstance(resource_changes, list):
        raise OpenTofuError("OpenTofu plan changes must be an array")
    address_to_host = {address: host for host, address in resource_map.items()}
    changes: dict[str, set[str]] = {
        "created": set(),
        "replaced": set(),
        "updated": set(),
        "deleted": set(),
    }
    for resource in resource_changes:
        if not isinstance(resource, Mapping):
            raise OpenTofuError("OpenTofu plan resource must be an object")
        address = resource.get("address")
        if not isinstance(address, str):
            raise OpenTofuError("OpenTofu plan resource address must be text")
        if not address.startswith(_HOST_PREFIX):
            continue
        change = resource.get("change")
        actions = change.get("actions") if isinstance(change, Mapping) else None
        if not isinstance(actions, list) or not all(
            isinstance(action, str) for action in actions
        ):
            raise OpenTofuError("OpenTofu host actions must be an array of text")
        status = _ACTION_STATUS.get(tuple(actions))
        if status is None:
            raise OpenTofuError("OpenTofu host has unsupported actions")
        if status == "unchanged":
            continue
        host = address_to_host.get(address)
        if host is None:
            if status != "deleted":
                raise OpenTofuError("OpenTofu changed an unknown manifest host")
            match = _DELETED_HOST.fullmatch(address)
            if match is None:
                raise OpenTofuError("OpenTofu deleted an invalid host address")
            host = match.group(1).replace("_", "-")
            try:
                validate_dns_label(host)
            except ValueError as error:
                raise OpenTofuError("OpenTofu deleted an invalid host name") from error
        changes[status].add(host)
    return PlanChanges(**{name: frozenset(hosts) for name, hosts in changes.items()})


def select_ipv4(addresses: Sequence[Sequence[str]]) -> str:
    """Returns the first usable IPv4 address in guest-agent order."""
    for interface in addresses:
        for text in interface:
            try:
                address = ipaddress.ip_address(text)
            except ValueError:
                continue
            if (
                address.version == 4
                and not address.is_unspecified
                and not address.is_loopback
                and not address.is_link_local
                and not address.is_multicast
            ):
                return str(address)
    raise OpenTofuError("guest agent returned no usable IPv4 address")


def _valid_recovery_target_type(type_description: object) -> bool:
    """Checks the identity-bearing type of one deployment target."""
    if (
        not isinstance(type_description, list)
        or len(type_description) != 2
        or type_description[0] != "object"
        or not isinstance(type_description[1], Mapping)
    ):
        return False
    attributes = type_description[1]
    return (
        set(attributes) == {"resourceAddress", "vmId", "ipv4Addresses"}
        and attributes["resourceAddress"] == "string"
        and attributes["vmId"] == "number"
        and attributes["ipv4Addresses"] == ["list", ["list", "string"]]
    )


class OpenTofuClient:
    """Runs exact OpenTofu commands against the private workspace."""

    def __init__(self, process: ProcessRunner, paths: WorkspacePaths):
        self.process = process
        self.paths = paths
        self.resource_map: Mapping[str, str] = {}

    @property
    def saved_plan(self) -> Path:
        return self.paths.opentofu / "apply.tfplan"

    def _require_token(self) -> None:
        if not os.environ.get("TF_VAR_proxmox_api_token"):
            raise OpenTofuError("TF_VAR_proxmox_api_token is required")

    def validate(self, terraform_json: str) -> None:
        """Validates generated Terraform offline in a disposable directory."""
        with tempfile.TemporaryDirectory(prefix="immurtable-validate-") as directory:
            cwd = Path(directory)
            (cwd / "config.tf.json").write_text(terraform_json, encoding="utf-8")
            self.process.run(
                ["tofu", "init", "-backend=false", "-input=false"],
                cwd=cwd,
                capture_output=False,
            )
            self.process.run(["tofu", "validate"], cwd=cwd, capture_output=False)

    def materialize(self, manifest: DeploymentManifest) -> None:
        """Atomically selects the immutable Terraform config in private state."""
        link = self.paths.opentofu / "config.tf.json"
        _private_parent(link)
        os.chmod(self.paths.opentofu, 0o700)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".config.tf.json.", dir=self.paths.opentofu
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            temporary.unlink()
            temporary.symlink_to(manifest.terraform_config)
            os.replace(temporary, link)
            _sync_directory(self.paths.opentofu)
        finally:
            temporary.unlink(missing_ok=True)
        self.resource_map = {
            host: entry.resource_address for host, entry in manifest.hosts.items()
        }

    def initialize(self, backend: bool = True) -> None:
        argv = ["tofu", "init"]
        if not backend:
            argv.append("-backend=false")
        argv.append("-input=false")
        self.process.run(argv, cwd=self.paths.opentofu, capture_output=False)

    def plan(self) -> None:
        self._require_token()
        self.process.run(
            ["tofu", "plan", "-input=false"],
            cwd=self.paths.opentofu,
            capture_output=False,
        )

    def create_saved_plan(self) -> PlanChanges:
        """Creates one plan; callers discard it if confirmation is declined."""
        self._require_token()
        self.discard_saved_plan()
        completed = False
        try:
            self.process.run(
                ["tofu", "plan", "-input=false", f"-out={self.saved_plan}"],
                cwd=self.paths.opentofu,
                capture_output=False,
            )
            shown = self.process.run(
                ["tofu", "show", "-json", str(self.saved_plan)],
                cwd=self.paths.opentofu,
            )
            changes = parse_plan_changes(_load_json(shown.stdout), self.resource_map)
            completed = True
            return changes
        finally:
            if not completed:
                self.discard_saved_plan()

    def apply_saved_plan(self) -> None:
        """Applies once and discards the sensitive saved plan in every case."""
        try:
            self._require_token()
            self.process.run(
                ["tofu", "apply", "-input=false", str(self.saved_plan)],
                cwd=self.paths.opentofu,
                capture_output=False,
            )
        finally:
            self.discard_saved_plan()

    def discard_saved_plan(self) -> None:
        """Removes a regular saved plan and durably records its removal."""
        plan = self.saved_plan
        _reject_symlink_parents(plan)
        try:
            mode = plan.lstat().st_mode
        except FileNotFoundError:
            if plan.parent.is_dir():
                _sync_directory(plan.parent)
            return
        if not stat.S_ISREG(mode):
            raise OpenTofuError("saved OpenTofu plan is not a regular file")
        plan.unlink()
        _sync_directory(plan.parent)

    def _expected_resource_address(self, host: str) -> str:
        try:
            validate_dns_label(host)
        except ValueError:
            raise OpenTofuError(
                "OpenTofu returned an invalid deployment host"
            ) from None
        return self.resource_map.get(host, _HOST_PREFIX + host.replace("-", "_"))

    def recovery_target_hosts(self) -> frozenset[str] | None:
        """Reads persisted host membership, or None before output exists.

        Recovery needs VM identity but does not need a ready guest address.
        """
        self._require_token()
        output = self.process.run(["tofu", "output", "-json"], cwd=self.paths.opentofu)
        data = _load_json(output.stdout)
        if not isinstance(data, Mapping):
            raise OpenTofuError("OpenTofu outputs must be an object")
        for metadata in data.values():
            if (
                not isinstance(metadata, Mapping)
                or not {"sensitive", "type", "value"}.issubset(metadata)
                or not set(metadata).issubset(
                    {"sensitive", "type", "value", "deprecated"}
                )
                or type(metadata["sensitive"]) is not bool
                or not isinstance(metadata["type"], (str, list))
                or not metadata["type"]
                or (
                    "deprecated" in metadata
                    and not isinstance(metadata["deprecated"], str)
                )
            ):
                raise OpenTofuError("OpenTofu output metadata is invalid")
        target_output = data.get("deployment_targets")
        if target_output is None:
            return None
        target_type = target_output["type"]
        targets = target_output["value"]
        if not isinstance(targets, Mapping):
            raise OpenTofuError("OpenTofu deployment_targets must be an object")
        if (
            not isinstance(target_type, list)
            or len(target_type) != 2
            or target_type[0] not in ("object", "map")
        ):
            raise OpenTofuError("OpenTofu deployment_targets type is invalid")
        if target_type[0] == "map":
            valid_type = _valid_recovery_target_type(target_type[1])
        else:
            attributes = target_type[1]
            valid_type = (
                isinstance(attributes, Mapping)
                and set(attributes) == set(targets)
                and all(
                    _valid_recovery_target_type(attribute_type)
                    for attribute_type in attributes.values()
                )
            )
        if not valid_type:
            raise OpenTofuError("OpenTofu deployment_targets type is inconsistent")
        for host, value in targets.items():
            if not isinstance(host, str) or not isinstance(value, Mapping):
                raise OpenTofuError("OpenTofu returned an invalid recovery target")
            if (
                "resourceAddress" not in value
                or not set(value).issubset({"resourceAddress", "vmId", "ipv4Addresses"})
                or value["resourceAddress"] != self._expected_resource_address(host)
            ):
                raise OpenTofuError("OpenTofu returned an invalid recovery target")
            vm_id = value.get("vmId")
            if "vmId" in value and (type(vm_id) is not int or vm_id <= 0):
                raise OpenTofuError("OpenTofu returned an invalid recovery target")
            addresses = value.get("ipv4Addresses")
            if addresses is not None and (
                not isinstance(addresses, list)
                or not all(
                    isinstance(interface, list)
                    and all(isinstance(address, str) for address in interface)
                    for interface in addresses
                )
            ):
                raise OpenTofuError("OpenTofu returned invalid recovery addresses")
        return frozenset(targets)

    def deployment_targets(self) -> Mapping[str, DeploymentTarget]:
        """Reads current VM IDs and guest-agent addresses from one output."""
        self._require_token()
        output = self.process.run(
            ["tofu", "output", "-json", "deployment_targets"],
            cwd=self.paths.opentofu,
        )
        data = _load_json(output.stdout)
        if not isinstance(data, Mapping):
            raise OpenTofuError("OpenTofu deployment_targets must be an object")
        targets = {}
        for host, value in data.items():
            if not isinstance(host, str):
                raise OpenTofuError("OpenTofu returned an unknown deployment host")
            if not isinstance(value, Mapping) or set(value) != {
                "resourceAddress",
                "vmId",
                "ipv4Addresses",
            }:
                raise OpenTofuError("OpenTofu returned an invalid deployment target")
            expected_address = self._expected_resource_address(host)
            vm_id = value["vmId"]
            addresses = value["ipv4Addresses"]
            if (
                value["resourceAddress"] != expected_address
                or type(vm_id) is not int
                or vm_id <= 0
                or not isinstance(addresses, list)
                or not all(
                    isinstance(interface, list)
                    and all(isinstance(address, str) for address in interface)
                    for interface in addresses
                )
            ):
                raise OpenTofuError("OpenTofu returned an invalid deployment target")
            targets[host] = DeploymentTarget(vm_id, select_ipv4(addresses))
        return targets
