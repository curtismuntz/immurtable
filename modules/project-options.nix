{ lib, ... }:
{
  options.immurtable = {
    flakePath = lib.mkOption {
      type = lib.types.str;
      default = ".";
      description = "Deployment flake path relative to the command working directory.";
    };
    expandedHosts = lib.mkOption {
      type = lib.types.attrsOf lib.types.attrs;
      readOnly = true;
    };
    nixosModule = lib.mkOption {
      type = lib.types.deferredModule;
      default = { };
    };
    hardwareModule = lib.mkOption {
      type = lib.types.deferredModule;
      default = { };
    };
    terraformModule = lib.mkOption {
      type = lib.types.deferredModule;
      default = { };
    };
  };
}
