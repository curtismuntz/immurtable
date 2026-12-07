# Standalone Immurtable Flake-Lock Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the public Immurtable repository authoritative and independently maintainable with native Nix flake inputs, a committed `flake.lock`, ordinary pull requests, and lock-only consumer updates.

**Architecture:** Replace the generated Tack resolver with direct flake inputs and adapt the existing module boundary to receive Nix's native `inputs` set. Consumers follow the public `main` archive and commit its NAR hash in their own lock file, accepting that old uncached locks may stop being downloadable after `main` advances. Publish this as a normal public pull request, remove the obsolete Copybara-only ruleset, and stop before changing Murtorepo.

**Tech Stack:** Nix flakes, flake-parts, Terranix, Python/pytest, GitHub Actions, GitHub CLI/API

**Spec:** `docs/superpowers/specs/2026-12-07-standalone-flake-lock-design.md`

## Global Constraints

- Work only on `murt/standalone-flake-lock` in `/home/murt/code/personal/immurtable`; do not create a worktree.
- Preserve the repository's SHA-256 Git object format and existing history.
- Use `path:.` for local Nix evaluation because this Nix/libgit2 installation cannot open the SHA-256 checkout as a Git flake.
- Remove Tack rather than retaining aliases, shims, packages, arguments, resolver files, or development dependencies.
- Preserve `flakeModules.default`, `packages.*.immurtable`, generated apps, NixOS configurations, inventory behavior, runner behavior, and deployment state behavior.
- The documented consumer URL is exactly `tarball+https://github.com/curtismuntz/immurtable/archive/refs/heads/main.tar.gz`.
- The documented targeted update command is exactly `nix flake update immurtable`.
- Public CI remains read-only and credential-free; it must not run `plan`, `apply`, or access Proxmox.
- Do not modify Murtorepo or begin phase 3 in this plan.
- Do not merge the public pull request on the user's behalf; hand it off after checks pass.

## Review Focus

- A SHA-256 checkout must evaluate through `path:.` without depending on Nix's broken GitHub/Git SHA-256 fetch paths; Task 3 runs metadata, check, build, and development-shell commands through that form.
- `flake-parts` and Terranix must follow the root nixpkgs input rather than silently adding an independent root pin; Task 1 asserts the exact follow edges in `flake.lock`.
- Removing Tack must not remove the runner package or OpenSSH/Python/pytest development tools; Tasks 1 and 3 assert the package set and shell commands while asserting Tack is absent.
- The reusable public module must still produce the example NixOS configuration, generated apps, descriptions, and library helpers; Task 1 keeps those assertions in `tests/nix/public-module.nix` and builds that check.
- The branch archive must produce a consumer lock node with the exact URL and a `narHash`, and a targeted Immurtable update must leave the consumer's nixpkgs revision unchanged; Task 4 exercises that flow against the pushed branch.

---

### Task 1: Replace Tack with the native flake graph

**Files:**
- Modify: `flake.nix:1-27`
- Create: `flake.lock`
- Modify: `modules/checks.nix:1-78`
- Modify: `modules/runner-package.nix:1-55`
- Modify: `tests/nix/public-module.nix:1-55`
- Delete: `.tack/.gitignore`
- Delete: `.tack/default.nix`
- Delete: `.tack/pins.lock.json`
- Delete: `.tack/pins.toml`

**Interfaces:**
- Consumes: Existing `immurtable.inventory`, modules under `modules/`, and the runner under `runner/`.
- Produces: Native inputs named `nixpkgs`, `flake-parts`, `import-tree`, and `terranix`; `_module.args.immurtableInputs = inputs`; `flakeModules.default`; `packages.x86_64-linux.immurtable`; a native `flake.lock`.

- [ ] **Step 1: Run the pre-change dependency audit and confirm it is red**

```sh
test -d .tack
test ! -f flake.lock
rg -n 'tackOverrides|packages\.tack|\.tack' flake.nix modules tests
```

Expected: the first two commands pass and `rg` reports the current Tack resolver, package, test, and Statix exclusion.

- [ ] **Step 2: Declare the native inputs and outputs in `flake.nix`**

Use these exact declarations:

```nix
nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
flake-parts.url = "github:hercules-ci/flake-parts";
flake-parts.inputs.nixpkgs-lib.follows = "nixpkgs";
import-tree.url = "github:denful/import-tree";
terranix.url = "github:terranix/terranix";
terranix.inputs.nixpkgs.follows = "nixpkgs";
```

Make `outputs = inputs: ...`, retain the Terranix and `import-tree ./modules` imports, pass the native set as `_module.args.immurtableInputs`, retain the example inventory, and continue exporting `flakeModules.default`. Remove `tackOverrides` and manual input recomposition.

- [ ] **Step 3: Remove Tack packaging from `modules/runner-package.nix`**

Delete the lock parsing and `mkTack` derivation. Retain `packages.immurtable` unchanged, retain OpenSSH/Python/pytest in `devShells.default`, retain `formatter = pkgs.nixfmt-tree`, and expose no `packages.tack`.

- [ ] **Step 4: Adapt checks and the public-module test to native inputs**

In `modules/checks.nix`, pass only `immurtable = immurtableInputs.self` to `tests/nix/public-module.nix` and change Statix to `statix check .`.

In `tests/nix/public-module.nix`, accept only `{ immurtable }`, construct the consumer with `immurtable.inputs.flake-parts`, and use `immurtable.inputs.nixpkgs`. Delete only the Tack-version assertion; retain all assertions covering the exported module, host, telemetry, `immurtable` and `validate` apps, app description, caller library, and `expandHosts`.

- [ ] **Step 5: Delete the four `.tack` resolver files**

Expected: `.tack` no longer exists and no generated resolver or pinset remains.

- [ ] **Step 6: Generate a fresh lock**

```sh
nix flake lock path:.
```

Expected: Nix creates `flake.lock` from the edited declarations. Do not restore or copy the lock from commit `21228b7`.

- [ ] **Step 7: Assert the topology and Tack-free outputs**

```sh
jq -e '
  .version == 7 and
  .root == "root" and
  .nodes.root.inputs == {
    "flake-parts": "flake-parts",
    "import-tree": "import-tree",
    "nixpkgs": "nixpkgs",
    "terranix": "terranix"
  } and
  .nodes["flake-parts"].inputs["nixpkgs-lib"] == ["nixpkgs"] and
  .nodes.terranix.inputs.nixpkgs == ["nixpkgs"]
' flake.lock
test ! -d .tack
! rg -n 'tackOverrides|packages\.tack|immurtable\.packages\..*\.tack|\.tack' \
  flake.nix modules tests
nix eval path:.#packages.x86_64-linux --apply builtins.attrNames --json | \
  jq -e 'index("immurtable") != null and index("tack") == null'
```

Expected: both `jq` checks return true, the negative audits pass, the runner
package remains present, and no Tack package exists. Other infrastructure
packages exported by existing modules remain unchanged.

- [ ] **Step 8: Build the reusable-module contract check**

```sh
nix build path:.#checks.x86_64-linux.public-module --print-build-logs
```

Expected: exit 0; all retained assertions in `tests/nix/public-module.nix` evaluate.

- [ ] **Step 9: Commit the native conversion**

```sh
git add flake.nix flake.lock modules/checks.nix modules/runner-package.nix \
  tests/nix/public-module.nix .tack
git commit -m "build: restore native flake locking"
```

### Task 2: Make documentation and CI authoritative

**Files:**
- Modify: `README.md:1-221`
- Modify: `CONTRIBUTING.md:1-17`
- Modify: `.github/workflows/ci.yml:1-18`

**Interfaces:**
- Consumes: The native inputs and consumer contract from Task 1.
- Produces: A public `main` archive example, direct contribution instructions, and `flake-check` on pull requests and pushes to `main`.

- [ ] **Step 1: Run the pre-change authority audit and confirm it is red**

```sh
rg -n --glob '!docs/superpowers/**' \
  '(?i)\b(tack|copybara)\b|generated (public )?mirror|authoritative source.*Murtorepo|imported for maintainer review|exports? the merged' \
  README.md CONTRIBUTING.md .github flake.nix modules tests
```

Expected: matches identify the mirror contribution flow and Tack instructions.

- [ ] **Step 2: Rewrite the README project and consumer sections**

Remove mirror language, Tack requirements, `.tack` setup, Tack lock instructions, and Tack-based adjacent development. State that this repository is authoritative.

The native consumer example must import `inputs.immurtable.flakeModules.default`, follow root nixpkgs, and use exactly:

```nix
immurtable.url =
  "tarball+https://github.com/curtismuntz/immurtable/archive/refs/heads/main.tar.gz";
immurtable.inputs.nixpkgs.follows = "nixpkgs";
```

Tell consumers to commit `flake.nix` and `flake.lock`, run `nix flake update immurtable`, and review the lock diff. Explain that `narHash` detects changes but an old uncached lock may stop downloading after `main` advances. Retain inventory, workflow, state/trust, and SHA-256 safety guidance. Restore adjacent development to:

For a SHA-256 consumer repository, replace the current standalone runner
example with a command that reads `.nodes.immurtable.locked.narHash` from the
consumer's `flake.lock` using `nix eval --raw --expr`, then runs:

```sh
nix run \
  "tarball+https://github.com/curtismuntz/immurtable/archive/refs/heads/main.tar.gz?narHash=${immurtable_hash}#immurtable" \
  -- --flake . validate
```

This must use the consumer's locked hash rather than silently running the
newest `main`, and it must retain the warning against `path:.` copying ignored
`.state` into the Nix store. Then restore adjacent development to:

```sh
nix run --override-input immurtable path:../immurtable \
  ./deployments/production#validate
```

Keep `nix flake check path:. --print-build-logs` as the project check.

- [ ] **Step 3: Replace mirror-oriented contribution instructions**

Describe this exact flow in `CONTRIBUTING.md`: branch or fork from public `main`, make focused changes, update `flake.lock` when declared inputs change, run the complete check, open a pull request to `main`, and merge directly after review and CI. Remove import/export, generated-commit, Murtorepo, and close-without-merge instructions.

- [ ] **Step 4: Run CI on pull requests and pushes to `main`**

Retain the name, `contents: read`, pinned actions, `persist-credentials: false`, job name, and exact check command. Extend `on` to:

```yaml
on:
  pull_request:
  push:
    branches:
      - main
```

- [ ] **Step 5: Assert the public contract and retired-concept removal**

```sh
rg -F 'tarball+https://github.com/curtismuntz/immurtable/archive/refs/heads/main.tar.gz' README.md
rg -F 'nix flake update immurtable' README.md
rg -F 'nix flake check path:. --print-build-logs' README.md CONTRIBUTING.md .github/workflows/ci.yml
rg -n '^  push:$|^    branches:$|^      - main$' .github/workflows/ci.yml
! rg -n --glob '!docs/superpowers/**' \
  '(?i)\b(tack|copybara)\b|generated (public )?mirror|authoritative source.*Murtorepo|imported for maintainer review|exports? the merged' \
  README.md CONTRIBUTING.md .github flake.nix modules tests
```

Expected: positive audits find the exact contract and the negative audit finds nothing.

- [ ] **Step 6: Commit the standalone workflow**

```sh
git add README.md CONTRIBUTING.md .github/workflows/ci.yml
git commit -m "docs: make Immurtable independently maintained"
```

### Task 3: Verify the complete local project

**Files:**
- Verify only: all tracked project files

**Interfaces:**
- Consumes: Tasks 1 and 2.
- Produces: Evidence that the branch preserves the runner, module, package, checks, shell, and repository boundary.

- [ ] **Step 1: Verify metadata through the SHA-256-safe entrypoint**

```sh
nix flake metadata path:. --json | jq -e '
  .locks.nodes.root.inputs | keys == ["flake-parts", "import-tree", "nixpkgs", "terranix"]
'
```

Expected: exit 0 with exactly the four native root inputs.

- [ ] **Step 2: Run the complete suite**

```sh
nix flake check path:. --print-build-logs
```

Expected: exit 0 for formatting, Statix, Python, public-module, secret-leakage, inventory, Terraform, bootstrap, module, and host checks.

- [ ] **Step 3: Build the runner and exercise the development shell**

```sh
nix build path:.#immurtable --print-build-logs
nix develop path:. -c python -m pytest -q runner/tests
nix develop --ignore-environment path:. -c sh -c \
  'command -v ssh && command -v python && command -v pytest && ! command -v tack'
```

Expected: build and tests pass; OpenSSH/Python/pytest are present and Tack is absent.

- [ ] **Step 4: Run final scope audits**

```sh
test ! -d .tack
git diff origin/main --check
git status --short
if git diff --name-only origin/main | \
  rg -v '^(\.github/workflows/ci\.yml|CONTRIBUTING\.md|README\.md|flake\.lock|flake\.nix|modules/checks\.nix|modules/runner-package\.nix|tests/nix/public-module\.nix)$|^(\.tack|docs/superpowers)/'; then
  echo 'unexpected path in phase-2 diff' >&2
  exit 1
fi
```

Expected: no `.tack`, no whitespace errors, clean status, and no output from the scope command. Confirm `git diff --stat origin/main` has no Murtorepo or deployment files.

### Task 4: Publish, validate the update path, and retire the ruleset

**Files:**
- Create temporarily outside the repository: a disposable consumer `flake.nix` and `flake.lock`
- External: push `murt/standalone-flake-lock`, open a pull request, and delete ruleset `28781644` (`Copybara-managed branches`)

**Interfaces:**
- Consumes: The locally verified branch and GitHub maintainer access.
- Produces: A passing public PR, verified lock-only archive update, and a `main` branch no longer restricted to the retired App.

- [ ] **Step 1: Reconfirm the remote and exact ruleset**

```sh
git remote get-url origin
gh api repos/curtismuntz/immurtable/rulesets/28781644 \
  --jq '{id, name, enforcement, conditions, rules, bypass_actors}'
```

Expected: the remote is `curtismuntz/immurtable`; ruleset `28781644` is `Copybara-managed branches`, targets `refs/heads/main`, and grants bypass to the retired integration.

- [ ] **Step 2: Push the implementation branch**

```sh
git push -u origin murt/standalone-flake-lock
```

Expected: the remote branch is created without changing `main`.

- [ ] **Step 3: Exercise a disposable consumer against the branch archive**

Create a fresh directory with `mktemp -d`. Add a native `flake.nix` with root nixpkgs, `immurtable.inputs.nixpkgs.follows = "nixpkgs"`, empty outputs, and this URL:

```text
tarball+https://github.com/curtismuntz/immurtable/archive/refs/heads/murt/standalone-flake-lock.tar.gz
```

Run `nix flake lock <temporary-directory>`, record `.nodes.nixpkgs.locked.rev`, then run:

```sh
nix flake update immurtable --flake <temporary-directory>
```

Assert with `jq` that the `immurtable` node has `type == "tarball"`, the exact branch URL, and a nonempty `narHash`; assert the recorded nixpkgs revision did not change. Run `nix flake metadata path:<temporary-directory> --json` and expect exit 0. Leave or safely remove only that exact disposable directory after recording results.

- [ ] **Step 4: Open the public pull request and wait for CI**

```sh
gh pr create \
  --repo curtismuntz/immurtable \
  --base main \
  --head murt/standalone-flake-lock \
  --title 'build: make Immurtable a standalone locked flake' \
  --body 'Make the public repository authoritative, replace Tack with native flake inputs and flake.lock, document lock-only consumer updates, and retain credential-free public CI.'
gh pr checks --repo curtismuntz/immurtable --watch
```

Expected: the PR opens against `main` and `flake-check` passes.

- [ ] **Step 5: Delete only the obsolete Copybara ruleset**

After the branch and PR exist, run:

```sh
gh api --method DELETE repos/curtismuntz/immurtable/rulesets/28781644
gh api repos/curtismuntz/immurtable/rulesets \
  --jq '.[] | [.id, .name, .enforcement]'
```

Expected: deletion succeeds and the list contains no `28781644` or `Copybara-managed branches`. Do not modify other settings, App installations, secrets, variables, webhooks, or branch policies.

- [ ] **Step 6: Hand the passing pull request to the user**

Report the PR URL, passing check, consumer smoke result, and ruleset deletion. Stop for the user to merge; do not begin phase 3.

### Task 5: Verify public `main` after the user merges

**Files:**
- No repository file changes

**Interfaces:**
- Consumes: The user-merged phase-2 pull request.
- Produces: A recorded SHA-256 commit and evidence that `main` exposes the native flake, clearing the prerequisite for a separate phase-3 plan.

- [ ] **Step 1: Confirm the merge and refresh the remote**

```sh
gh pr view <pr-number> --repo curtismuntz/immurtable \
  --json state,mergedAt,mergeCommit,url
git fetch --prune origin
git rev-parse origin/main
```

Expected: state `MERGED`, populated merge fields, and a 64-character SHA-256 `origin/main` ID. Record it.

- [ ] **Step 2: Evaluate the authoritative `main` archive**

```sh
nix flake metadata --json \
  'tarball+https://github.com/curtismuntz/immurtable/archive/refs/heads/main.tar.gz' \
  | jq -e '
      .locked.type == "tarball" and
      .locked.url == "https://github.com/curtismuntz/immurtable/archive/refs/heads/main.tar.gz" and
      (.locked.narHash | length > 0)
    '
```

Expected: exit 0; the merged archive evaluates and produces a NAR hash.

- [ ] **Step 3: Confirm retired governance remains absent and hand off phase 2**

```sh
gh api repos/curtismuntz/immurtable/rulesets \
  --jq '.[] | select(.name == "Copybara-managed branches")'
```

Expected: no output. Report phase 2 complete with the merge commit and archive hash. Note that uninstalling the now-unused dedicated GitHub App remains an explicit repository-owner cleanup because its installation scope may extend beyond this repository. Propose a separate phase-3 Murtorepo plan: consume the `main` archive, run `nix flake update immurtable`, verify deployment interfaces, then delete `src/public/immurtable`.
