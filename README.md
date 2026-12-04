# Immurtable

This public repository is a generated mirror. Murtorepo is the authoritative
source for Immurtable; public contributions are imported for maintainer review
and exported here after the internal merge. See [Contributing](CONTRIBUTING.md)
for the public pull request workflow.

Immurtable defines infrastructure and its NixOS configuration in one Nix
inventory. It currently provisions Proxmox QEMU virtual machines through
Terranix and OpenTofu, then deploys exact NixOS closures with a stateful,
fail-closed runner.

The repository exports a reusable flake-parts module. Your deployment stays in
your own Git repository with its inventory, host modules, public SSH key, Tack
pinset, and private mutable state.

## Requirements

- An `x86_64-linux` operator with Nix flakes enabled.
- Tack 2.0 or later for dependency updates.
- A reachable Proxmox node, an API token, and DHCP on the selected bridge.
- A Proxmox image datastore with the **Import** content type enabled and a VM
  datastore that supports disks.
- An SSH agent containing the private key corresponding to the public key in
  the deployment inventory.

The Proxmox token needs permission to upload an import image, create and
replace the bootstrap template, clone and configure VMs, allocate storage,
read guest-agent addresses, and delete managed resources. Scope permissions
to the relevant node, storage, and VMs where possible.

## Tack-native consumer flake

Run `tack init` in the directory that will own the deployment state, then
declare the consumer pins in `.tack/pins.toml`:

```toml
[inputs.nixpkgs]
url = "github:NixOS/nixpkgs/nixos-unstable"

[inputs.flake-parts]
url = "github:hercules-ci/flake-parts"

[inputs.flake-parts.follows]
nixpkgs-lib = "nixpkgs"

[inputs.immurtable]
url = "https://github.com/curtismuntz/immurtable/archive/<commit-sha256>.tar.gz"

[inputs.immurtable.follows]
nixpkgs = "nixpkgs"
```

Lock those pins with `tack update`, then create `flake.nix`:

```nix
{
  description = "My Immurtable deployment";

  outputs =
    { self, ... }@args:
    let
      inputs = (import ./.tack) { overrides = args.tackOverrides or { }; } // {
        inherit self;
      };
    in
    inputs.flake-parts.lib.mkFlake { inherit inputs; } {
      imports = [ inputs.immurtable.flakeModules.default ];

      immurtable.inventory = import ./inventory.nix;
    };
}
```

If the deployment flake is nested and commands run from the Git repository
root, set the runtime path explicitly:

```nix
immurtable.flakePath = "deployments/production";
```

Commit `flake.nix` and the Tack-managed `.tack/.gitignore`, `.tack/pins.toml`,
`.tack/pins.lock.json`, and `.tack/default.nix` together. Do not create a native
`flake.lock`: Tack is the authoritative dependency lock. The immutable archive
URL identifies the engine commit, while Tack records its content hash and
recomposes Immurtable to use the consumer's nixpkgs pin. The archive form is
required because this repository uses Git SHA-256 object IDs while Nix's
`github:` fetcher still expects SHA-1 revisions.

## Inventory

An inventory supplies Proxmox connection metadata, the deployment public key,
and host definitions. See [`examples/proxmox/inventory.nix`](examples/proxmox/inventory.nix)
for a complete example.

```nix
{
  proxmox = {
    endpoint = "https://proxmox.example.invalid:8006/";
    node = "example-node";
    vmDatastore = "example-vm-storage";
    imageDatastore = "example-image-storage";
    bridge = "vmbr0";
    templateVmId = 9000;
  };

  deployment.sshPublicKey = ./keys/deployment.pub;

  hosts.example-host = {
    configs = [ ./hosts/example-host.nix ];
    vm = {
      cores = 2;
      memoryMiB = 2048;
      diskGiB = 20;
    };
  };
}
```

`kind` currently accepts only `"vm"`. `cores`, `memoryMiB`, and `diskGiB`
must be positive integers. `cpuType` defaults to `"host"`, `tags` includes an
automatic `immurtable` tag, and `vmId` is optional for a singleton host.

Omitting `quantity` creates an unsuffixed host. Setting `quantity = 1` creates
`example-host-01`; higher quantities add stable numbered instances. Changing
an existing host between unsuffixed and numbered naming changes its resource
identity and can replace it. An explicit `vmId` is valid only for a singleton.

Each `configs` value is an ordinary NixOS module. Managed hosts receive SSH,
the QEMU guest agent, DHCP, the `immurtable` deployment account, and the
hardware configuration required by the generated bootstrap image. Optional
telemetry is available through:

```nix
services.immurtable.telemetry = {
  enable = true;
  server = "telemetry.internal";
};
```

## Workflow

Run from the working directory used by `immurtable.flakePath`:

```sh
ssh-add ~/.ssh/id_ed25519
export TF_VAR_proxmox_api_token='user@realm!token=secret'
nix run .#validate
nix run .#plan
nix run .#apply
```

Those generated apps are appropriate when Nix can open the consumer as a Git
flake, which is currently the normal case for SHA-1 repositories. If the
consumer repository itself uses Git SHA-256, do not substitute `path:.`: a
plain path input copies ignored files, including `.state`, into the Nix store.
Instead, run the standalone app from the same immutable engine archive pinned
by the consumer:

```sh
nix run \
  'tarball+https://github.com/curtismuntz/immurtable/archive/<commit-sha256>.tar.gz#immurtable' \
  -- --flake . validate
```

Replace `validate` with `plan` or `apply` as needed. The standalone runner
creates a temporary snapshot from Git's tracked file list for nested Nix
commands, preserving tracked working-tree edits while excluding untracked and
ignored state. For a nested deployment, pass its repository-relative path to
`--flake`.

- `validate` evaluates the inventory and generated NixOS and Terraform
  configuration, runs formatting, lint, and tests, and calls `tofu validate`
  in disposable state. It needs no Proxmox credential.
- `plan` shows the infrastructure plan and local NixOS closure differences. It
  does not SSH into guests.
- `apply` creates a saved OpenTofu plan and requires the exact response `yes`
  before applying it. It then waits for SSH, deploys each exact closure,
  reboots, verifies the running system and hostname, and advances local state
  only after success.

Review every deletion and replacement before confirming. New or replaced VMs
are deployed even when their desired NixOS closure matches a prior VM.

## State and trust

Mutable state lives in `.state/` beside the consumer flake: OpenTofu state and
saved plans, NixOS profiles and GC roots, the apply journal, the workspace
lock, and the dedicated SSH trust database. Add `.state/` to the consumer's
`.gitignore`, keep it mode 0700, back it up to protected storage, and never
commit or share it.

Use one writer and one state copy. At the start of `plan` and `apply`, retained
Nix generations are re-registered as GC roots at the workspace's current
absolute path. Keep their closures in the local Nix store until that repair
completes after moving a checkout.

SSH host keys are accepted only during a recorded first-trust or reviewed
replacement flow. An unexpected changed key fails closed. Inspect the guest
through the Proxmox console; do not clear `.state` or `known_hosts` to bypass a
warning.

## Adjacent development

To test a consumer against an adjacent checkout, temporarily change its Tack
pin and relock only Immurtable:

```toml
[inputs.immurtable]
url = "path:../immurtable"
```

```sh
tack update immurtable
nix run ./deployments/production#validate
```

The generated app carries that exact engine source into the runner's nested
Nix commands, so validation, planning, and manifest builds all use the local
checkout. Restore the immutable archive URL and run `tack update immurtable`
again before committing.

Run the complete public suite with:

```sh
nix flake check path:. --print-build-logs
```

An explicit `path:` reference is needed for local development when the Git
checkout uses SHA-256 Git objects and the installed Nix/libgit2 cannot open
that object format directly.
