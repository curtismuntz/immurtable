{
  pkgs,
  terranix,
  mkTerraformModule,
}:
let
  inherit (pkgs) lib;
  bootstrapImage = {
    outPath = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bootstrap-image";
    config.image.filePath = "nixos.qcow2";
  };
  vm = {
    cores = 4;
    memoryMiB = 4096;
    diskGiB = 32;
    cpuType = "host";
    tags = [
      "immurtable"
      "ci"
      "ci"
    ];
    vmId = 101;
  };
  inventory = {
    proxmox = {
      endpoint = "https://pve:8006";
      tlsInsecure = false;
      node = "pve";
      poolId = null;
      vmDatastore = "local-lvm";
      imageDatastore = "local";
      bridge = "vmbr0";
      templateVmId = 9000;
    };
    deployment.sshPublicKey = ./fixtures/test_key.pub;
    hosts.runner-01 = {
      kind = "vm";
      quantity = null;
      configs = [ ];
      inherit vm;
    };
  };
  expandedHosts.runner-01 = {
    name = "runner-01";
    terraformName = "host_runner_01";
    inherit vm;
  };
  expandedHosts.runner-02 = {
    name = "runner-02";
    terraformName = "host_runner_02";
    vm = vm // {
      vmId = 102;
    };
  };
  pooledInventory = inventory // {
    proxmox = inventory.proxmox // {
      poolId = "immurtable-production";
    };
  };
  evalTerraform =
    {
      image ? bootstrapImage,
      sourceInventory ? inventory,
    }:
    (terranix.lib.evalTerranixConfiguration {
      inherit pkgs;
      modules = [
        (mkTerraformModule {
          inventory = sourceInventory;
          inherit expandedHosts;
          bootstrapImage = image;
          providerVersion = "0.89.0";
        })
      ];
    }).config;
  tf = evalTerraform { };
  pooledTf = evalTerraform { sourceInventory = pooledInventory; };
  revisedTf = evalTerraform {
    image = {
      outPath = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-bootstrap-image";
      config.image.filePath = "nixos.qcow2";
    };
  };
  file = tf.resource.proxmox_virtual_environment_file.bootstrap_image;
  template = tf.resource.proxmox_virtual_environment_vm.bootstrap_template;
  host = tf.resource.proxmox_virtual_environment_vm.host_runner_01;
  secondHost = tf.resource.proxmox_virtual_environment_vm.host_runner_02;
  pooledTemplate = pooledTf.resource.proxmox_virtual_environment_vm.bootstrap_template;
  pooledHost = pooledTf.resource.proxmox_virtual_environment_vm.host_runner_01;
  pooledSecondHost = pooledTf.resource.proxmox_virtual_environment_vm.host_runner_02;
  clone = builtins.elemAt host.clone 0;
  expectedNetworkDevice = {
    bridge = "vmbr0";
    disconnected = false;
    enabled = "\${null}";
    firewall = false;
    mac_address = "\${null}";
    model = "virtio";
    mtu = "\${null}";
    queues = "\${null}";
    rate_limit = "\${null}";
    trunks = "\${null}";
    vlan_id = "\${null}";
  };
  serialized = builtins.toJSON tf;
in
assert tf.terraform.required_providers.proxmox.source == "bpg/proxmox";
assert tf.terraform.required_providers.proxmox.version == "= 0.89.0";
assert tf.variable.proxmox_api_token.sensitive;
assert !(builtins.hasAttr "default" tf.variable.proxmox_api_token);
assert tf.provider.proxmox.api_token == "\${var.proxmox_api_token}";
assert file.content_type == "import";
assert (builtins.elemAt file.source_file 0).path == "${bootstrapImage}/nixos.qcow2";
assert
  (builtins.elemAt file.source_file 0).file_name
  == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bootstrap-image-nixos.qcow2";
assert template.vm_id == 9000;
assert template.name == "immurtable-bootstrap";
assert template.template;
assert !template.started;
assert !(builtins.hasAttr "pool_id" template);
assert !(builtins.hasAttr "pool_id" pooledTemplate);
assert !(builtins.hasAttr "pool_id" host);
assert !(builtins.hasAttr "pool_id" secondHost);
assert pooledHost.pool_id == "immurtable-production";
assert pooledSecondHost.pool_id == "immurtable-production";
assert
  (builtins.elemAt template.disk 0).import_from
  == "\${proxmox_virtual_environment_file.bootstrap_image.id}";
assert
  template.lifecycle.replace_triggered_by == [
    "proxmox_virtual_environment_file.bootstrap_image"
  ];
assert
  revisedTf.resource.proxmox_virtual_environment_file.bootstrap_image.source_file != file.source_file;
assert revisedTf.resource.proxmox_virtual_environment_vm.bootstrap_template.vm_id == 9000;
assert
  revisedTf.resource.proxmox_virtual_environment_vm.bootstrap_template.lifecycle.replace_triggered_by
  == template.lifecycle.replace_triggered_by;
assert clone.full;
assert clone.vm_id == "\${proxmox_virtual_environment_vm.bootstrap_template.vm_id}";
assert !(lib.hasInfix "bootstrap_image" clone.vm_id);
assert !(builtins.hasAttr "lifecycle" host);
assert revisedTf.resource.proxmox_virtual_environment_vm.host_runner_01.clone == host.clone;
assert
  !(builtins.hasAttr "lifecycle" revisedTf.resource.proxmox_virtual_environment_vm.host_runner_01);
assert (builtins.elemAt host.disk 0).size == 32;
assert host.network_device == [ expectedNetworkDevice ];
assert template.network_device == [ expectedNetworkDevice ];
assert (builtins.elemAt (builtins.elemAt host.agent 0).wait_for_ip 0).ipv4;
assert
  host.tags == [
    "ci"
    "immurtable"
  ];
assert host.on_boot;
assert !(builtins.hasAttr "initialization" host);
assert (builtins.elemAt (builtins.elemAt template.agent 0).wait_for_ip 0).ipv4;
assert
  tf.output.deployment_targets.value.runner-01.resourceAddress
  == "proxmox_virtual_environment_vm.host_runner_01";
assert
  tf.output.deployment_targets.value.runner-01.vmId
  == "\${proxmox_virtual_environment_vm.host_runner_01.vm_id}";
assert
  tf.output.deployment_targets.value.runner-01.ipv4Addresses
  == "\${proxmox_virtual_environment_vm.host_runner_01.ipv4_addresses}";
assert !(lib.hasInfix "id_ed25519" serialized);
assert !(lib.hasInfix "private_key" serialized);
pkgs.runCommand "terraform-tests" { } "touch $out"
