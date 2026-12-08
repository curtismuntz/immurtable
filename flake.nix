{
  description = "Nix-defined Proxmox infrastructure and NixOS deployment";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-parts.url = "github:hercules-ci/flake-parts";
    flake-parts.inputs.nixpkgs-lib.follows = "nixpkgs";
    import-tree.url = "github:denful/import-tree";
    terranix.url = "github:terranix/terranix";
    terranix.inputs.nixpkgs.follows = "nixpkgs";
  };

  outputs =
    inputs:
    let
      flakeModule = {
        imports = [
          inputs.terranix.flakeModule
          (inputs.import-tree ./modules)
        ];
        _module.args.immurtableInputs = inputs;
        perSystem =
          { system, ... }:
          {
            _module.args.pkgs = inputs.nixpkgs.legacyPackages.${system};
          };
      };
    in
    inputs.flake-parts.lib.mkFlake { inherit inputs; } {
      imports = [ flakeModule ];

      immurtable.inventory = import ./examples/proxmox/inventory.nix;

      flake.flakeModules.default = flakeModule;
    };
}
