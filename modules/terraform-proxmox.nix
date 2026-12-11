_:
let
  mkTerraformModule =
    {
      inventory,
      expandedHosts,
      bootstrapImage,
      providerVersion,
    }:
    { lib, ... }:
    let
      imagePath = "${bootstrapImage}/${bootstrapImage.config.image.filePath}";
      imageName = "${builtins.baseNameOf (toString bootstrapImage)}-${builtins.baseNameOf imagePath}";
      templateAddress = "proxmox_virtual_environment_vm.bootstrap_template";
      hostAddress = host: "proxmox_virtual_environment_vm.${host.terraformName}";
      waitForIpv4 = [
        {
          ipv4 = true;
          ipv6 = false;
        }
      ];
      agent = [
        {
          enabled = true;
          wait_for_ip = waitForIpv4;
        }
      ];
      networkDevice = [
        {
          bridge = inventory.proxmox.bridge;
          disconnected = false;
          enabled = lib.tf.ref "null";
          firewall = false;
          mac_address = lib.tf.ref "null";
          model = "virtio";
          mtu = lib.tf.ref "null";
          queues = lib.tf.ref "null";
          rate_limit = lib.tf.ref "null";
          trunks = lib.tf.ref "null";
          vlan_id = lib.tf.ref "null";
        }
      ];
      hosts = lib.mapAttrs' (
        name: host:
        lib.nameValuePair host.terraformName (
          {
            inherit name agent;
            node_name = inventory.proxmox.node;
            vm_id = host.vm.vmId;
            clone = [
              {
                vm_id = lib.tf.ref "${templateAddress}.vm_id";
                full = true;
              }
            ];
            cpu = [
              {
                cores = host.vm.cores;
                type = host.vm.cpuType;
              }
            ];
            memory = [ { dedicated = host.vm.memoryMiB; } ];
            disk = [
              {
                datastore_id = inventory.proxmox.vmDatastore;
                interface = "scsi0";
                size = host.vm.diskGiB;
              }
            ];
            network_device = networkDevice;
            tags = lib.sort builtins.lessThan (lib.unique host.vm.tags);
            on_boot = true;
          }
          // lib.optionalAttrs (inventory.proxmox.poolId != null) {
            pool_id = inventory.proxmox.poolId;
          }
        )
      ) expandedHosts;
      deploymentTargets = lib.mapAttrs (_: host: {
        resourceAddress = hostAddress host;
        vmId = lib.tf.ref "${hostAddress host}.vm_id";
        ipv4Addresses = lib.tf.ref "${hostAddress host}.ipv4_addresses";
      }) expandedHosts;
    in
    {
      terraform.required_providers.proxmox = {
        source = "bpg/proxmox";
        version = "= ${providerVersion}";
      };

      variable.proxmox_api_token = {
        type = "string";
        sensitive = true;
      };

      provider.proxmox = {
        endpoint = inventory.proxmox.endpoint;
        api_token = lib.tf.ref "var.proxmox_api_token";
        insecure = inventory.proxmox.tlsInsecure;
      };

      resource.proxmox_virtual_environment_file.bootstrap_image = {
        node_name = inventory.proxmox.node;
        datastore_id = inventory.proxmox.imageDatastore;
        content_type = "import";
        source_file = [
          {
            path = imagePath;
            file_name = imageName;
          }
        ];
      };

      resource.proxmox_virtual_environment_vm = hosts // {
        bootstrap_template = {
          name = "immurtable-bootstrap";
          node_name = inventory.proxmox.node;
          vm_id = inventory.proxmox.templateVmId;
          template = true;
          started = false;
          lifecycle.replace_triggered_by = [ "proxmox_virtual_environment_file.bootstrap_image" ];
          machine = "q35";
          bios = "ovmf";
          efi_disk = [ { datastore_id = inventory.proxmox.vmDatastore; } ];
          disk = [
            {
              datastore_id = inventory.proxmox.vmDatastore;
              interface = "scsi0";
              import_from = lib.tf.ref "proxmox_virtual_environment_file.bootstrap_image.id";
            }
          ];
          network_device = networkDevice;
          inherit agent;
        };
      };

      output.deployment_targets.value = deploymentTargets;
    };
in
{
  flake.lib.immurtable.mkTerraformModule = mkTerraformModule;
  immurtable.terraformModule =
    {
      lib,
      inventory,
      expandedHosts,
      bootstrapImage,
      providerVersion,
      ...
    }:
    (mkTerraformModule {
      inherit
        inventory
        expandedHosts
        bootstrapImage
        providerVersion
        ;
    })
      { inherit lib; };
}
