{
  immurtable.nixosModule =
    { config, lib, ... }:
    let
      cfg = config.services.immurtable.telemetry;
    in
    {
      options.services.immurtable.telemetry = {
        enable = lib.mkEnableOption "the managed Telegraf telemetry agent";
        server = lib.mkOption {
          type = lib.types.str;
          default = "telemetry-server";
        };
        port = lib.mkOption {
          type = lib.types.port;
          default = 8086;
        };
      };

      config = lib.mkIf cfg.enable {
        services.telegraf = {
          enable = true;
          extraConfig = {
            inputs = {
              cpu = {
                percpu = true;
                totalcpu = true;
                collect_cpu_time = false;
                report_active = true;
              };
              disk.ignore_fs = [
                "tmpfs"
                "devtmpfs"
                "devfs"
                "iso9660"
                "overlay"
                "aufs"
                "squashfs"
              ];
              diskio.skip_serial_number = true;
              mem.collect_extended = false;
              net = { };
              system.include = [ "legacy" ];
            }
            // lib.optionalAttrs config.virtualisation.docker.enable {
              docker = {
                endpoint = "unix:///var/run/docker.sock";
                gather_services = false;
                perdevice_include = [ ];
                total_include = [
                  "cpu"
                  "network"
                ];
              };
            };
            outputs.influxdb = {
              urls = [ "http://${cfg.server}:${toString cfg.port}" ];
              database = "telegraf";
            };
          };
        };
        users.users.telegraf.extraGroups = lib.optionals config.virtualisation.docker.enable [ "docker" ];
        systemd.services.telegraf.after = lib.optionals config.virtualisation.docker.enable [
          "docker.service"
        ];
      };
    };
}
