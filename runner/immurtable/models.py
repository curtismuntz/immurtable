"""Immutable values shared by the Immurtable runner."""

import dataclasses


@dataclasses.dataclass(frozen=True)
class DeploymentRecord:
    closure: str
    target: str


@dataclasses.dataclass(frozen=True)
class PlanChanges:
    created: frozenset[str] = frozenset()
    replaced: frozenset[str] = frozenset()
    updated: frozenset[str] = frozenset()
    deleted: frozenset[str] = frozenset()


@dataclasses.dataclass(frozen=True)
class DeploymentTarget:
    vm_id: int
    address: str
