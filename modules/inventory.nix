{ lib, config, ... }:
let
  inherit (lib) mkOption types;
  positiveInt = types.ints.positive;

  inventorySchema = {
    options = {
      proxmox = {
        endpoint = mkOption { type = types.str; };
        tlsInsecure = mkOption {
          type = types.bool;
          default = false;
        };
        node = mkOption { type = types.str; };
        poolId = mkOption {
          type = types.nullOr types.str;
          default = null;
          description = "Name of an existing Proxmox resource pool for managed guests.";
        };
        vmDatastore = mkOption { type = types.str; };
        imageDatastore = mkOption { type = types.str; };
        bridge = mkOption { type = types.str; };
        templateVmId = mkOption { type = positiveInt; };
      };

      deployment.sshPublicKey = mkOption { type = types.path; };

      hosts = mkOption {
        type = types.attrsOf (
          types.submodule {
            options = {
              kind = mkOption {
                type = types.enum [ "vm" ];
                default = "vm";
              };
              quantity = mkOption {
                type = types.nullOr positiveInt;
                default = null;
              };
              configs = mkOption {
                type = types.listOf types.deferredModule;
                default = [ ];
              };
              vm = mkOption {
                type = types.submodule {
                  options = {
                    cores = mkOption { type = positiveInt; };
                    memoryMiB = mkOption { type = positiveInt; };
                    diskGiB = mkOption { type = positiveInt; };
                    cpuType = mkOption {
                      type = types.str;
                      default = "host";
                    };
                    tags = mkOption {
                      type = types.listOf types.str;
                      default = [ ];
                      apply = tags: lib.sort builtins.lessThan (lib.unique ([ "immurtable" ] ++ tags));
                    };
                    vmId = mkOption {
                      type = types.nullOr positiveInt;
                      default = null;
                    };
                  };
                };
              };
            };
          }
        );
        default = { };
      };
    };
  };

  evalInventory =
    raw:
    let
      typed =
        (lib.evalModules {
          modules = [
            inventorySchema
            raw
          ];
        }).config;
      isDnsLabel =
        name:
        builtins.stringLength name <= 63 && builtins.match "^[a-z0-9]([-a-z0-9]*[a-z0-9])?$" name != null;
      expandedHostNames = builtins.attrNames (expandHosts typed.hosts);
      invalidNames = lib.filter (name: !(isDnsLabel name)) (
        lib.unique ((builtins.attrNames typed.hosts) ++ expandedHostNames)
      );
      reservedNames = lib.filter (name: name == "immurtable-bootstrap") expandedHostNames;
      hosts = builtins.attrValues typed.hosts;
      explicitVmIds = lib.filter (id: id != null) (map (host: host.vm.vmId) hosts);
      multipliedVmIds = lib.filter (
        host: host.quantity != null && host.quantity > 1 && host.vm.vmId != null
      ) hosts;
    in
    if invalidNames != [ ] then
      throw "invalid DNS host labels: ${lib.concatStringsSep ", " invalidNames}"
    else if reservedNames != [ ] then
      throw "reserved host names: ${lib.concatStringsSep ", " reservedNames}"
    else if multipliedVmIds != [ ] then
      throw "explicit vmId requires a singleton host"
    else if builtins.length explicitVmIds != builtins.length (lib.unique explicitVmIds) then
      throw "duplicate explicit VM IDs"
    else if builtins.elem typed.proxmox.templateVmId explicitVmIds then
      throw "explicit VM ID collides with templateVmId"
    else
      typed;

  expandHosts =
    hosts:
    let
      expandOne =
        sourceName: host:
        let
          count = if host.quantity == null then 1 else host.quantity;
          mkName =
            ordinal:
            if host.quantity == null then sourceName else "${sourceName}-${lib.fixedWidthNumber 2 ordinal}";
        in
        lib.genList (
          index:
          let
            ordinal = index + 1;
            name = mkName ordinal;
          in
          {
            inherit name sourceName ordinal;
            terraformName = "host_${lib.replaceStrings [ "-" ] [ "_" ] name}";
            inherit (host) kind configs vm;
          }
        ) count;
      concrete = lib.concatLists (lib.mapAttrsToList expandOne hosts);
      grouped = lib.groupBy (host: host.name) concrete;
      collisions = lib.attrNames (lib.filterAttrs (_: values: builtins.length values > 1) grouped);
    in
    if collisions != [ ] then
      throw "expanded host name collision: ${lib.concatStringsSep ", " collisions}"
    else
      lib.listToAttrs (map (host: lib.nameValuePair host.name host) concrete);
in
{
  options.immurtable.inventory = mkOption {
    type = types.attrs;
    apply = evalInventory;
    description = "Immurtable infrastructure inventory.";
  };

  config = {
    flake.lib.immurtable.expandHosts = expandHosts;
    immurtable.expandedHosts = expandHosts config.immurtable.inventory.hosts;

    perSystem = { pkgs, ... }: {
      checks.inventory = import ../tests/nix/inventory.nix {
        inherit pkgs expandHosts evalInventory;
      };
    };
  };
}
