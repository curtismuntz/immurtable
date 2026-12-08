# Standalone Immurtable Flake-Lock Design

## Intent

Make `curtismuntz/immurtable` the authoritative Immurtable project and end its
remaining dependency on the retired Murtorepo-to-public Copybara model. The
project will declare native flake inputs, commit `flake.lock`, accept normal
pull requests directly, and run its own public CI.

The repository keeps its existing SHA-256 Git object format. Consumers can
follow the `main` branch through a GitHub archive input and use their own
`flake.lock` to record the archive's exact NAR content hash. This gives
consumers the requested `nix flake update immurtable` upgrade path without
rewriting the repository or manually editing a commit URL. The user accepts
the historical-availability limitation described below because lock-only
updates are the priority.

This is roadmap phase 2. Murtorepo's deployment remains on its retained local
snapshot until this phase is merged and verified. Repointing the deployment and
deleting that snapshot are phase 3.

## Current State

Public `main` ends at the final Copybara-generated import. It contains the
current engine source, a Tack resolver and pinset, a Tack-based `flake.nix`, a
Tack package output, mirror-oriented contribution instructions, and a
pull-request flake check. It deliberately has no native `flake.lock`.

The commit immediately before the final import contains the already-tested
native-flake representation produced by the former export transform. That
state provides a precise reference for the native input declarations and
module adaptations, but its old lock will not be copied blindly: the new
branch generates and verifies a fresh lock from the declared inputs.

The Git repository uses SHA-256 objects. Current Nix fails both
`github:curtismuntz/immurtable` and `git+https://github.com/...` inputs because
those fetch paths still assume SHA-1 object IDs. GitHub archive inputs work and
produce stable NAR hashes suitable for `flake.lock`.

## Accepted Availability Tradeoff

Nix locks the branch archive as its mutable URL plus a `narHash`; it does not
record a commit-addressed archive URL. The hash detects unexpected content,
but after `main` advances, a fresh machine without the old source in its Nix
store or a binary cache may fetch the new archive and fail with a hash
mismatch. Thus option 1 provides integrity and a lock-only update command, but
not durable historical source availability by itself.

The user explicitly accepts that limitation in exchange for updating solely
through `nix flake update immurtable`. If durable fresh-machine availability of
historical locks becomes a requirement later, consumers can move to a
commit-addressed archive or the project can introduce a durable
content-addressed source cache.

The repository also has an active `Copybara-managed branches` ruleset on
`main`. Its only bypass actor is the retired GitHub App integration, and the
current maintainer cannot bypass it. The ruleset must be removed before this
phase's pull request can merge normally.

## Ordered Roadmap

1. Completed: remove private Copybara automation and dependencies from
   Murtorepo while retaining the local engine snapshot and deployment.
2. This design: make the standalone repository authoritative, native-flake
   based, directly reviewable, and independently tested.
3. Later: update `infra/immurtable` in Murtorepo to consume the standalone
   `main` archive pinned by its deployment `flake.lock`, verify the live
   deployment interface, and delete `src/public/immurtable`.

Phase 3 does not begin until phase 2 is merged to public `main`.

## Goals

- Replace `.tack` and the Tack-specific flake composition with explicit native
  flake inputs.
- Generate and commit the authoritative project `flake.lock`.
- Remove the project-level Tack package and Tack development dependency.
- Preserve all Immurtable engine, runner, module, application, and deployment
  interfaces unrelated to dependency locking.
- Describe the standalone repository as authoritative in `README.md` and
  `CONTRIBUTING.md`.
- Document the branch-archive consumer input and the exact
  `nix flake update immurtable` upgrade command.
- Run the complete public flake check on pull requests and pushes to `main`.
- Retire the active Copybara-only ruleset so maintainers can merge ordinary
  reviewed pull requests.
- Leave Murtorepo and its deployment untouched during this phase.

## Non-goals

- Do not rewrite or recreate the repository as SHA-1.
- Do not squash, force-push, or replace public history.
- Do not repoint `infra/immurtable` or delete Murtorepo's retained snapshot.
- Do not change runner behavior, Terraform generation, NixOS modules,
  inventory semantics, state layout, SSH trust, or deployment commands.
- Do not add a release/tag process merely to version consumers.
- Do not retain Tack compatibility shells, packages, arguments, aliases, or
  resolver files.
- Do not create a new Copybara or mirroring compatibility path.
- Do not add deployment credentials to public CI.

## Anti-goals

- The authoritative project must not tell contributors that changes are
  imported into or exported from Murtorepo.
- A routine Immurtable consumer update must not require editing `flake.nix`.
- The consumer must not follow mutable `main` without an exact lock-file hash.
- Public CI must not run `plan`, `apply`, or require Proxmox access.
- Removing Tack must not accidentally change the reusable flake module or
  generated application interface.

## Approaches

### Selected: restore the proven native representation and generate a new lock

Use the pre-import native state as the reference for `flake.nix`,
`modules/checks.nix`, `modules/runner-package.nix`, and
`tests/nix/public-module.nix`. Remove `.tack`, generate a fresh `flake.lock`,
then layer the new authoritative documentation and CI behavior on top.

Consumers declare a mutable `main` archive URL and rely on `flake.lock` for
immutability:

```nix
immurtable.url =
  "tarball+https://github.com/curtismuntz/immurtable/archive/refs/heads/main.tar.gz";
immurtable.inputs.nixpkgs.follows = "nixpkgs";
```

`nix flake update immurtable` refetches `main` and records the new NAR hash.
Normal evaluation uses the old locked store path while it remains available;
on a fresh machine after `main` moves, fetching that old lock can fail because
the URL no longer serves the content matching the recorded hash.

This approach preserves history, reuses a previously exercised native design,
and makes the lock file the only consumer version change.

### Rejected: immutable commit archive in `flake.nix`

Embedding the 64-character commit object ID in the archive URL makes the Git
revision visible, but `nix flake update immurtable` cannot advance it. Every
upgrade would require coordinated edits to both `flake.nix` and `flake.lock`,
which conflicts with the requested lock-driven update flow.

### Rejected: recreate the repository as SHA-1

A SHA-1 repository would support the concise `github:` input and expose a
revision in `flake.lock`, but conversion requires replacing or rewriting the
public repository and its history. That disruption is not justified when
archive inputs already provide reproducibility and straightforward updates.

Release-tag archives were also rejected for this phase because they add a
release ceremony without improving the requested `flake update` workflow.

## Native Flake Boundary

`flake.nix` declares `nixpkgs`, `flake-parts`, `import-tree`, and `terranix`
directly. `flake-parts.inputs.nixpkgs-lib` and `terranix.inputs.nixpkgs`
follow the root `nixpkgs` input so a single lock node controls nixpkgs.

The output function receives the native `inputs` set and passes it to the
existing flake module through `_module.args.immurtableInputs`. The reusable
module remains exported as `flakeModules.default`.

The runner package module retains:

- `packages.immurtable`;
- the default development shell with OpenSSH, Python, and pytest; and
- `formatter = pkgs.nixfmt-tree`.

It removes the locally packaged Tack binary, `packages.tack`, and Tack from the
development shell. The public-module test consumes the authoritative flake's
native `inputs` instead of receiving separately recomposed Tack inputs.

`modules/checks.nix` stops excluding `.tack` from Statix and retains every
existing formatting, lint, Python, Nix, secret-leakage, inventory, Terraform,
bootstrap, module, and host evaluation check.

The new `flake.lock` is generated by Nix from the declared input graph and is
committed alongside `flake.nix`. Dependency updates use:

```sh
nix flake update
```

or a named input such as:

```sh
nix flake update nixpkgs
```

## Consumer Contract

The README's consumer example uses the `main` archive URL. A consumer commits
both its `flake.nix` and `flake.lock`; its lock entry records the archive URL,
`lastModified`, and exact `narHash`. The lock does not expose the underlying
SHA-256 Git commit, and historical availability is subject to the accepted
tradeoff above.

Consumers update only Immurtable with:

```sh
nix flake update immurtable
```

They review and commit the resulting `flake.lock` diff. A full
`nix flake update` intentionally advances all consumer inputs.

The existing adjacent-checkout workflow remains available through
`--override-input immurtable path:../immurtable`, and local project checks
continue to use `path:.` because Nix cannot open this SHA-256 checkout as a Git
flake.

## Contribution and CI Model

`CONTRIBUTING.md` describes ordinary direct development:

1. create a branch or fork from public `main`;
2. make focused changes and update `flake.lock` when inputs change;
3. run `nix flake check path:. --print-build-logs`;
4. open a pull request against `main`; and
5. merge the reviewed pull request directly after CI succeeds.

No document mentions imports, exports, Murtorepo review, generated commits, or
closing public pull requests without merging.

The existing `Public flake check` workflow remains credential-free and uses
read-only contents permission. It runs on both pull requests and pushes to
`main` so the merge result receives the same complete check. Its build command
remains:

```sh
nix flake check path:. --print-build-logs
```

The action versions remain pinned to immutable commit IDs. CI does not access
deployment state, Proxmox credentials, or the private Murtorepo.

## External Repository Settings

The active GitHub ruleset named `Copybara-managed branches` must be deleted or
disabled after the phase-2 branch is pushed and before its pull request is
merged. It currently prevents maintainer updates to `main` while allowing only
the retired App integration to bypass the rule.

No public Actions secrets, Actions variables, or canary branch currently
exist. The dedicated Copybara GitHub App installation becomes unnecessary
after both repositories no longer use it; uninstalling that App remains an
explicit owner cleanup action because installation scope can extend beyond
this repository.

This design does not silently replace the Copybara ruleset with a new branch
protection policy. A conventional rule requiring pull requests and the
`flake-check` job may be added later as a separately reviewed repository
governance decision.

## Compatibility

This intentionally removes the Tack maintenance interface:

- `.tack/` and all Tack pins;
- `tackOverrides` output overrides;
- `packages.*.tack`; and
- Tack from `devShells.*.default`.

There are no compatibility aliases or shims. This is acceptable because the
user explicitly chose the native `flake.lock` contract.

The reusable `flakeModules.default`, `packages.*.immurtable`, generated apps,
NixOS configurations, checks, runner CLI, inventory schema, and deployment
state contract remain unchanged.

Consumers using the documented Tack-native example must migrate to the native
flake example. Murtorepo's private deployment migrates separately in phase 3.

## Verification

- A tree audit finds no `.tack` directory or active Tack, Copybara, generated
  mirror, import, or export instructions outside the phase design and plan.
- `flake.lock` exists, is valid JSON, and contains the declared native input
  graph with shared nixpkgs follows.
- `nix flake metadata path:. --json` evaluates the SHA-256 checkout through the
  supported local path form.
- `nix flake check path:. --print-build-logs` passes the complete project
  suite.
- `nix build path:.#immurtable` builds the runner package.
- `nix develop path:. -c python -m pytest -q runner/tests` passes the runner
  tests from the retained development shell.
- A disposable consumer smoke test using the branch-archive form produces a
  lock entry with a `narHash`; after phase 2 merges, the same form against
  `main` evaluates the authoritative flake.
- The GitHub pull request's `flake-check` job passes without secrets.
- `git diff --check` passes and the diff contains no Murtorepo or deployment
  changes.

## Phase-2 Handoff

After the public pull request merges, record its SHA-256 commit ID and confirm
that the `main` archive evaluates with the merged native flake. Only then begin
phase 3 in Murtorepo: change the deployment input to the `main` archive, run
`nix flake update immurtable`, verify deployment, and delete the in-tree
snapshot.
