{
  perSystem =
    { pkgs, ... }:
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

      devShells.default = pkgs.mkShell {
        packages = [
          pkgs.openssh
          pkgs.python3
          pkgs.python3Packages.pytest
        ];
      };

      formatter = pkgs.nixfmt-tree;
    };
}
