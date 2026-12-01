# Immurtable

Immurtable defines infrastructure and its NixOS configuration in one Nix
inventory. It currently provisions Proxmox QEMU virtual machines through
Terranix and OpenTofu, then deploys exact NixOS closures with a stateful,
fail-closed runner.

The repository exports a reusable flake-parts module. Your deployment stays in
your own Git repository with its inventory, host modules, public SSH key, lock
file, and private mutable state.

## Requirements

- An `x86_64-linux` operator with Nix flakes enabled.
- A reachable Proxmox node, an API token, and DHCP on the selected bridge.
- A Proxmox image datastore with the **Import** content type enabled and a VM
  datastore that supports disks.
- An SSH agent containing the private key corresponding to the public key in
  the deployment inventory.

The Proxmox token needs permission to upload an import image, create and
replace the bootstrap template, clone and configure VMs, allocate storage,
read guest-agent addresses, and delete managed resources. Scope permissions
to the relevant node, storage, and VMs where possible.

## Consumer flake

Create a flake in the directory that will own the deployment state:

```nix
{
  description = "My Immurtable deployment";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-parts.url = "github:hercules-ci/flake-parts";
    flake-parts.inputs.nixpkgs-lib.follows = "nixpkgs";
    immurtable.url = "tarball+https://github.com/curtismuntz/immurtable/archive/<commit-sha256>.tar.gz";
    immurtable.inputs.nixpkgs.follows = "nixpkgs";
  };

  outputs =
    inputs:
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

Commit both `flake.nix` and `flake.lock`. The immutable archive URL pins the
engine commit, while the lock records its content hash and pins nixpkgs,
OpenTofu, and the Proxmox provider. The archive form is required because this
repository uses Git SHA-256 object IDs while Nix's `github:` fetcher still
expects SHA-1 revisions.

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

To test a consumer against an adjacent checkout without changing its declared
GitHub input:

```sh
nix run --override-input immurtable path:../immurtable \
  ./deployments/production#validate
```

The generated app carries that exact engine source into the runner's nested
Nix commands, so validation, planning, and manifest builds all use the local
checkout. The consumer `flake.lock` remains the production pin.

Run the complete public suite with:

```sh
nix flake check path:. --print-build-logs
```

An explicit `path:` reference is needed for local development when the Git
checkout uses SHA-256 Git objects and the installed Nix/libgit2 cannot open
that object format directly.
