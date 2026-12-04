{ immurtableInputs, ... }:
let
  tackLock = (builtins.fromJSON (builtins.readFile ../.tack/pins.lock.json)).tack;

  mkTack =
    pkgs:
    pkgs.stdenvNoCC.mkDerivation {
      pname = "tack";
      inherit (tackLock) version;
      src = immurtableInputs.tack;
      dontUnpack = true;
      nativeBuildInputs = [ pkgs.autoPatchelfHook ];
      buildInputs = [
        pkgs.zstd
        pkgs.stdenv.cc.cc.lib
      ];
      installPhase = ''
        runHook preInstall
        install -Dm755 "$src" "$out/bin/tack"
        runHook postInstall
      '';
    };
in
{
  perSystem =
    { pkgs, ... }:
    let
      tack = mkTack pkgs;
    in
    {
      packages.immurtable = pkgs.python3Packages.buildPythonApplication {
        pname = "immurtable";
        version = "0.1.0";
        src = ../runner;
        pyproject = true;
        build-system = [ pkgs.python3Packages.setuptools ];
        nativeCheckInputs = [
          pkgs.openssh
          pkgs.python3Packages.pytest
        ];
        checkPhase = ''
          pytest -q
        '';
      };
      packages.tack = tack;

      devShells.default = pkgs.mkShell {
        packages = [
          pkgs.openssh
          pkgs.python3
          pkgs.python3Packages.pytest
          tack
        ];
      };

      formatter = pkgs.nixfmt-tree;
    };
}
