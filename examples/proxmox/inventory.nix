{
  proxmox = {
    endpoint = "https://proxmox.example.invalid:8006/";
    tlsInsecure = false;
    node = "example-node";
    vmDatastore = "example-vm-storage";
    imageDatastore = "example-image-storage";
    bridge = "vmbr0";
    templateVmId = 9000;
  };

  deployment.sshPublicKey = ../../tests/nix/fixtures/test_key.pub;

  hosts.example-host = {
    configs = [ ];
    vm = {
      cores = 2;
      memoryMiB = 2048;
      diskGiB = 20;
    };
  };
}
