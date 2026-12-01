{
  pkgs,
  mkNixosConfiguration,
  bootstrapSystem,
}:
let
  system = mkNixosConfiguration {
    name = "runner-01";
    host.configs = [
      { services.immurtable.telemetry.enable = true; }
    ];
  };
  withoutTelemetry = mkNixosConfiguration {
    name = "runner-02";
    host.configs = [ ];
  };
  dockerSystem = mkNixosConfiguration {
    name = "docker-runner";
    host.configs = [
      {
        services.immurtable.telemetry.enable = true;
        virtualisation.docker.enable = true;
      }
    ];
  };
  telemetryInputs = system.config.services.telegraf.extraConfig.inputs;
  dockerTelemetryInputs = dockerSystem.config.services.telegraf.extraConfig.inputs;
  immurtableSudoRules = builtins.filter (
    rule: rule.users == [ "immurtable" ]
  ) system.config.security.sudo.extraRules;
in
assert system.config.networking.hostName == "runner-01";
assert system.config.networking.useDHCP;
assert system.config.boot.loader.systemd-boot.enable;
assert system.config.boot.loader.efi.canTouchEfiVariables == false;
assert system.config.boot.growPartition;
assert system.config.fileSystems."/".device == "/dev/disk/by-label/nixos";
assert system.config.fileSystems."/".fsType == "ext4";
assert system.config.fileSystems."/".autoResize;
assert system.config.fileSystems."/boot".device == "/dev/disk/by-label/ESP";
assert system.config.fileSystems."/boot".fsType == "vfat";
assert system.config.services.qemuGuest.enable;
assert system.config.services.openssh.enable;
assert system.config.services.openssh.settings.PasswordAuthentication == false;
assert system.config.services.openssh.settings.KbdInteractiveAuthentication == false;
assert system.config.services.openssh.settings.PermitRootLogin == "no";
assert system.config.users.users.immurtable.isNormalUser;
assert builtins.length system.config.users.users.immurtable.openssh.authorizedKeys.keys == 1;
assert system.config.users.users.root.openssh.authorizedKeys.keys == [ ];
assert builtins.elem "immurtable" system.config.nix.settings.trusted-users;
assert builtins.length immurtableSudoRules == 1;
assert
  builtins.head immurtableSudoRules == {
    users = [ "immurtable" ];
    groups = [ ];
    host = "ALL";
    runAs = "ALL:ALL";
    commands = [
      {
        command = "ALL";
        options = [ "NOPASSWD" ];
      }
    ];
  };
assert system.config.services.immurtable.telemetry.enable;
assert system.config.services.telegraf.enable;
assert builtins.all (input: builtins.hasAttr input telemetryInputs) [
  "cpu"
  "disk"
  "diskio"
  "mem"
  "net"
  "system"
];
assert !(builtins.hasAttr "docker" telemetryInputs);
assert !(builtins.elem "docker" system.config.users.users.telegraf.extraGroups);
assert builtins.hasAttr "docker" dockerTelemetryInputs;
assert dockerTelemetryInputs.docker.endpoint == "unix:///var/run/docker.sock";
assert builtins.elem "docker" dockerSystem.config.users.users.telegraf.extraGroups;
assert builtins.elem "docker.service" dockerSystem.config.systemd.services.telegraf.after;
assert
  system.config.services.telegraf.extraConfig.outputs.influxdb.urls == [
    "http://telemetry-server:8086"
  ];
assert withoutTelemetry.config.services.telegraf.enable == false;
assert bootstrapSystem.config.networking.hostName == "immurtable-bootstrap";
assert
  bootstrapSystem.config.system.build.images.qemu-efi.passthru.config.image.baseName
  == "immurtable-bootstrap";
pkgs.runCommand "nixos-modules-tests" { } "touch $out"
