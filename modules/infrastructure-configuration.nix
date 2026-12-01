{
  config,
  immurtableInputs,
  inputs,
  lib,
  ...
}:
let
  project = config.immurtable;
in
{
  perSystem =
    { config, pkgs, ... }:
    let
      tofu = pkgs.opentofu.withPlugins (plugins: [ plugins.bpg_proxmox ]);
      bootstrapImage = config.packages.bootstrap-image // {
        config = config.packages.bootstrap-image.passthru.config;
      };
      inherit (project) inventory expandedHosts;
      providerVersion = pkgs.terraform-providers.bpg_proxmox.version;
      terraformConfig =
        config.terranix.terranixConfigurations.infrastructure.result.terraformConfiguration;
      manifest = {
        bootstrapImage = toString bootstrapImage;
        terraformConfig = toString terraformConfig;
        hosts = lib.mapAttrs (name: host: {
          closure = toString inputs.self.nixosConfigurations.${name}.config.system.build.toplevel;
          resourceAddress = "proxmox_virtual_environment_vm.${host.terraformName}";
        }) expandedHosts;
      };
    in
    {
      terranix = {
        exportDevShells = false;
        terranixConfigurations.infrastructure = {
          workdir = ".state/opentofu";
          terraformWrapper.package = tofu;
          modules = [ project.terraformModule ];
          extraArgs = {
            inherit
              bootstrapImage
              inventory
              expandedHosts
              providerVersion
              ;
          };
        };
      };

      packages = {
        opentofu = tofu;
        terraform-config = terraformConfig;
        deployment-manifest = pkgs.writeText "deployment-manifest.json" (builtins.toJSON manifest);
      };
      legacyPackages.terraformConfig = terraformConfig.config;

      checks.terraform = import ../tests/nix/terraform.nix {
        inherit pkgs;
        inherit (immurtableInputs) terranix;
        mkTerraformModule = inputs.self.lib.immurtable.mkTerraformModule;
      };
    };
}
