{
  pkgs,
  expandHosts,
  evalInventory,
}:
let
  mkHost =
    overrides:
    {
      kind = "vm";
      quantity = null;
      configs = [ ];
      vm = {
        cores = 2;
        memoryMiB = 2048;
        diskGiB = 20;
        tags = [ ];
        vmId = null;
      };
    }
    // overrides;

  baseInventory = {
    proxmox = {
      endpoint = "https://pve:8006";
      tlsInsecure = false;
      node = "pve";
      vmDatastore = "local-lvm";
      imageDatastore = "local";
      bridge = "vmbr0";
      templateVmId = 9000;
    };
    deployment.sshPublicKey = ./fixtures/test_key.pub;
    hosts = { };
  };
  withHosts = hosts: baseInventory // { inherit hosts; };
  invalid = inventory: !(builtins.tryEval (builtins.deepSeq (evalInventory inventory) true)).success;

  singleton = expandHosts {
    example-host = mkHost { quantity = null; };
  };
  oneRunner = expandHosts {
    runner = mkHost { quantity = 1; };
  };
  threeRunners = expandHosts {
    runner = mkHost { quantity = 3; };
  };
  collision = builtins.tryEval (
    builtins.deepSeq (expandHosts {
      runner = mkHost { quantity = 1; };
      runner-01 = mkHost { quantity = null; };
    }) true
  );

  tagged = evalInventory (withHosts {
    tagged = mkHost {
      vm = (mkHost { }).vm // {
        tags = [
          "zeta"
          "alpha"
        ];
      };
    };
  });
  defaulted = evalInventory baseInventory;
  pooled = evalInventory (
    baseInventory
    // {
      proxmox = baseInventory.proxmox // {
        poolId = "immurtable-production";
      };
    }
  );
in
assert defaulted.proxmox.poolId == null;
assert pooled.proxmox.poolId == "immurtable-production";
assert invalid (
  baseInventory
  // {
    proxmox = baseInventory.proxmox // {
      poolId = 42;
    };
  }
);
assert builtins.attrNames singleton == [ "example-host" ];
assert builtins.attrNames oneRunner == [ "runner-01" ];
assert
  builtins.attrNames threeRunners == [
    "runner-01"
    "runner-02"
    "runner-03"
  ];
assert singleton.example-host.sourceName == "example-host";
assert singleton.example-host.ordinal == 1;
assert oneRunner.runner-01.terraformName == "host_runner_01";
assert threeRunners.runner-03.ordinal == 3;
assert collision.success == false;
assert invalid (withHosts {
  "Bad.Name" = mkHost { };
});
assert invalid (withHosts {
  "" = mkHost { };
});
assert invalid (withHosts {
  "bad-" = mkHost { };
});
assert invalid (withHosts {
  immurtable-bootstrap = mkHost { };
});
assert invalid (withHosts {
  "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" = mkHost { };
});
assert invalid (withHosts {
  "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" = mkHost { quantity = 1; };
});
assert invalid (withHosts {
  runner = mkHost { quantity = 0; };
});
assert invalid (withHosts {
  runner = mkHost {
    quantity = 2;
    vm = (mkHost { }).vm // {
      vmId = 100;
    };
  };
});
assert invalid (withHosts {
  runner = mkHost {
    vm = (mkHost { }).vm // {
      vmId = 0;
    };
  };
});
assert invalid (withHosts {
  runner = mkHost {
    vm = (mkHost { }).vm // {
      cores = 0;
    };
  };
});
assert invalid (withHosts {
  runner = mkHost {
    vm = (mkHost { }).vm // {
      memoryMiB = 0;
    };
  };
});
assert invalid (withHosts {
  runner = mkHost {
    vm = (mkHost { }).vm // {
      diskGiB = 0;
    };
  };
});
assert invalid (withHosts {
  first = mkHost {
    vm = (mkHost { }).vm // {
      vmId = 100;
    };
  };
  second = mkHost {
    vm = (mkHost { }).vm // {
      vmId = 100;
    };
  };
});
assert invalid (withHosts {
  runner = mkHost {
    vm = (mkHost { }).vm // {
      vmId = 9000;
    };
  };
});
assert invalid (
  baseInventory
  // {
    proxmox = baseInventory.proxmox // {
      templateVmId = 0;
    };
  }
);
assert
  tagged.hosts.tagged.vm.tags == [
    "alpha"
    "immurtable"
    "zeta"
  ];
pkgs.runCommand "inventory-tests" { } "touch $out"
