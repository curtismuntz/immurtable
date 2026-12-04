{
  description = "Nix-defined Proxmox infrastructure and NixOS deployment";

  outputs =
    { self, ... }@args:
    let
      inputs = (import ./.tack) { overrides = args.tackOverrides or { }; } // {
        inherit self;
      };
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
