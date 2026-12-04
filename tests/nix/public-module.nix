{
  flake-parts,
  immurtable,
  nixpkgs,
}:
let
  consumer =
    flake-parts.lib.mkFlake
      {
        inputs = {
          self = consumer;
          inherit nixpkgs;
        };
      }
      {
        imports = [ immurtable.flakeModules.default ];

        flake.lib.example = value: value + 1;

        immurtable = {
          flakePath = "deployments/example";
          inventory = {
            proxmox = {
              endpoint = "https://proxmox.example.invalid:8006/";
              node = "example-node";
              vmDatastore = "example-vm-storage";
              imageDatastore = "example-image-storage";
              bridge = "vmbr0";
              templateVmId = 9000;
            };
            deployment.sshPublicKey = ./fixtures/test_key.pub;
            hosts.example = {
              configs = [ { services.immurtable.telemetry.enable = true; } ];
              vm = {
                cores = 2;
                memoryMiB = 2048;
                diskGiB = 20;
              };
            };
          };
        };
      };
in
assert builtins.hasAttr "default" immurtable.flakeModules;
assert nixpkgs.lib.versionAtLeast immurtable.packages.x86_64-linux.tack.version "2.0.0";
assert builtins.hasAttr "example" consumer.nixosConfigurations;
assert consumer.nixosConfigurations.example.config.services.telegraf.enable;
assert builtins.hasAttr "immurtable" consumer.apps.x86_64-linux;
assert builtins.hasAttr "validate" consumer.apps.x86_64-linux;
assert consumer.apps.x86_64-linux.validate.meta.description == "Validate Immurtable configuration";
assert consumer.lib.example 1 == 2;
assert consumer.lib.immurtable.expandHosts { example.quantity = null; } != { };
"ok"
