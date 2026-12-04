{ immurtableInputs, ... }:
{
  perSystem =
    { config, pkgs, ... }:
    let
      source = ../.;
      mkCheck =
        name: inputs: command:
        pkgs.runCommand name { nativeBuildInputs = inputs; } ''
          export PYTHONDONTWRITEBYTECODE=1
          cp -r ${source} source
          chmod -R u+w source
          cd source
          ${command}
          touch $out
        '';
    in
    {
      checks = {
        public-module =
          assert
            import ../tests/nix/public-module.nix {
              inherit (immurtableInputs) flake-parts nixpkgs;
              immurtable = immurtableInputs.self;
            } == "ok";
          pkgs.runCommand "immurtable-public-module" { } "touch $out";
        nix-format = mkCheck "immurtable-nix-format" [ pkgs.nixfmt pkgs.findutils ] ''
          find . -name '*.nix' -print0 | xargs -0 nixfmt --check
        '';
        statix = mkCheck "immurtable-statix" [ pkgs.statix ] ''
          statix check --ignore '.tack/**' .
        '';
        python-format = mkCheck "immurtable-python-format" [ pkgs.ruff ] ''
          ruff format --check --no-cache runner
        '';
        python-lint = mkCheck "immurtable-python-lint" [ pkgs.ruff ] ''
          ruff check --no-cache runner
        '';
        python-tests =
          mkCheck "immurtable-python-tests"
            [
              pkgs.git
              pkgs.openssh
              pkgs.python3
              pkgs.python3Packages.pytest
            ]
            ''
              cd runner
              pytest -q -p no:cacheprovider
            '';
        secret-leakage =
          let
            terraformConfig = config.legacyPackages.terraformConfig;
            generatedJson = pkgs.writeText "immurtable-generated-config.tf.json" (
              builtins.toJSON terraformConfig
            );
          in
          assert terraformConfig.variable.proxmox_api_token.sensitive == true;
          assert !(builtins.hasAttr "default" terraformConfig.variable.proxmox_api_token);
          assert terraformConfig.provider.proxmox.api_token == "\${var.proxmox_api_token}";
          pkgs.runCommand "immurtable-secret-leakage"
            {
              nativeBuildInputs = [
                pkgs.gnugrep
                pkgs.jq
              ];
            }
            ''
              sentinel=immurtable-sentinel-token-do-not-store

              sentinel_is_absent() {
                if grep -Fq -- "$sentinel" "$1"; then
                  return 1
                else
                  result=$?
                  test "$result" -eq 1
                fi
              }

              jq -e . ${generatedJson} > /dev/null
              if ! sentinel_is_absent ${generatedJson}; then
                echo "generated Terraform JSON contains the synthetic sentinel" >&2
                exit 1
              fi

              jq -n --arg sentinel "$sentinel" \
                '{provider:{proxmox:{api_token:$sentinel}}}' > deliberately-leaky.tf.json
              jq -e --arg sentinel "$sentinel" \
                '.provider.proxmox.api_token == $sentinel' deliberately-leaky.tf.json > /dev/null
              if sentinel_is_absent deliberately-leaky.tf.json; then
                echo "secret detector missed a deliberate sentinel leak" >&2
                exit 1
              fi
              touch $out
            '';
      };
    };
}
