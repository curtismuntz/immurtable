{
  config,
  immurtableInputs,
  ...
}:
let
  project = config.immurtable;
  descriptions = {
    validate = "Validate Immurtable configuration";
    plan = "Plan Immurtable infrastructure and NixOS changes";
    apply = "Apply Immurtable infrastructure and NixOS changes";
  };
in
{
  perSystem =
    {
      config,
      lib,
      pkgs,
      ...
    }:
    let
      runtimeInputs = [
        config.packages.immurtable
        pkgs.git
        pkgs.nix
        config.packages.opentofu
        pkgs.openssh
        pkgs.nixos-rebuild
      ];
      runner = pkgs.writeShellApplication {
        name = "immurtable";
        inherit runtimeInputs;
        text = ''
          exec immurtable \
            --engine-source ${lib.escapeShellArg "path:${immurtableInputs.self}"} \
            --engine-nar-hash ${lib.escapeShellArg immurtableInputs.self.narHash} \
            "$@"
        '';
      };
    in
    {
      apps =
        lib.genAttrs [ "validate" "plan" "apply" ] (
          command:
          let
            wrapper = pkgs.writeShellApplication {
              name = "immurtable-${command}";
              inherit runtimeInputs;
              text = ''
                exec immurtable \
                  --flake ${lib.escapeShellArg project.flakePath} \
                  --engine-source ${lib.escapeShellArg "path:${immurtableInputs.self}"} \
                  --engine-nar-hash ${lib.escapeShellArg immurtableInputs.self.narHash} \
                  ${command} "$@"
              '';
            };
          in
          {
            type = "app";
            program = "${wrapper}/bin/immurtable-${command}";
            meta.description = descriptions.${command};
          }
        )
        // {
          immurtable = {
            type = "app";
            program = "${runner}/bin/immurtable";
            meta.description = "Run Immurtable for an explicit deployment flake";
          };
        };
    };
}
