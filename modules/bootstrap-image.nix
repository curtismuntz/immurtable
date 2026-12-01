{ config, inputs, ... }:
let
  cfg = config.immurtable;
  bootstrapModule = {
    networking.hostName = "immurtable-bootstrap";
    image.modules.qemu-efi = {
      image.baseName = "immurtable-bootstrap";
    };
    systemd.network.wait-online.enable = false;
  };
  bootstrapSystem = inputs.self.nixosConfigurations.immurtable-bootstrap;
  bootstrapImage = bootstrapSystem.config.system.build.images.qemu-efi;
  imageConfig = bootstrapImage.passthru.config;
in
{
  flake.nixosConfigurations.immurtable-bootstrap = inputs.nixpkgs.lib.nixosSystem {
    system = "x86_64-linux";
    modules = [
      cfg.hardwareModule
      cfg.nixosModule
      bootstrapModule
    ];
  };

  perSystem = { pkgs, ... }: {
    packages.bootstrap-image = bootstrapImage;

    checks.bootstrap-eval =
      assert imageConfig.boot.growPartition;
      assert imageConfig.fileSystems."/".autoResize;
      assert imageConfig.image.format == "qcow2";
      assert imageConfig.image.efiSupport;
      pkgs.runCommand "immurtable-bootstrap-eval" { } "touch $out";

    checks.bootstrap-vm = pkgs.testers.runNixOSTest {
      name = "immurtable-bootstrap-vm";
      nodes.machine = { ... }: {
        imports = [
          cfg.hardwareModule
          cfg.nixosModule
          bootstrapModule
        ];
        virtualisation.qemu.options = [
          "-chardev socket,path=/tmp/qga.sock,server=on,wait=off,id=qga0"
          "-device virtio-serial"
          "-device virtserialport,chardev=qga0,name=org.qemu.guest_agent.0"
        ];
      };
      testScript = ''
        machine.wait_for_unit("multi-user.target")
        machine.wait_for_unit("sshd.service")
        machine.wait_for_unit("qemu-guest-agent.service")
        machine.succeed("getent passwd immurtable")
        machine.succeed("test -s /etc/machine-id")
        machine.succeed("test -s /etc/ssh/ssh_host_ed25519_key")
        machine.succeed("${bootstrapSystem.config.services.openssh.package}/bin/sshd -T -f /etc/ssh/sshd_config | grep -Fxi 'passwordauthentication no'")
      '';
    };
  };
}
