{
  config,
  inputs,
  lib,
  ...
}:
let
  cfg = config.immurtable;
  mkNixosConfiguration =
    { name, host }:
    inputs.nixpkgs.lib.nixosSystem {
      system = "x86_64-linux";
      modules = [
        cfg.hardwareModule
        cfg.nixosModule
        ({ lib, ... }: {
          networking.hostName = lib.mkForce name;
        })
      ]
      ++ host.configs;
    };
in
{
  options.flake.lib.immurtable = lib.mkOption {
    type = lib.types.lazyAttrsOf lib.types.raw;
    default = { };
  };

  config = {
    flake.lib.immurtable.mkNixosConfiguration = mkNixosConfiguration;
    flake.nixosConfigurations = lib.mapAttrs (
      name: host: mkNixosConfiguration { inherit name host; }
    ) cfg.expandedHosts;

    perSystem = { pkgs, ... }: {
      checks.nixos-modules = import ../tests/nix/nixos-modules.nix {
        inherit pkgs;
        mkNixosConfiguration = inputs.self.lib.immurtable.mkNixosConfiguration;
        bootstrapSystem = inputs.self.nixosConfigurations.immurtable-bootstrap;
      };
      checks.hosts-eval =
        assert lib.all (host: host.config.system.build.toplevel.drvPath != "") (
          builtins.attrValues inputs.self.nixosConfigurations
        );
        pkgs.runCommand "immurtable-hosts-eval" { } "touch $out";
    };
  };
}
