{ config, lib, ... }:
let
  sshPublicKey = lib.strings.trim (
    builtins.readFile config.immurtable.inventory.deployment.sshPublicKey
  );
  managedHostModule =
    key:
    { lib, ... }:
    {
      system.stateVersion = "26.05";
      networking.useDHCP = lib.mkForce true;
      services.qemuGuest.enable = lib.mkForce true;
      services.openssh = {
        enable = lib.mkForce true;
        settings = {
          PasswordAuthentication = false;
          KbdInteractiveAuthentication = false;
          PermitRootLogin = "no";
        };
      };
      users.users.immurtable = {
        isNormalUser = true;
        openssh.authorizedKeys.keys = [ key ];
      };
      nix.settings.trusted-users = [ "immurtable" ];
      security.sudo.extraRules = [
        {
          users = [ "immurtable" ];
          commands = [
            {
              command = "ALL";
              options = [ "NOPASSWD" ];
            }
          ];
        }
      ];
    };
in
{
  immurtable.nixosModule = managedHostModule sshPublicKey;
}
