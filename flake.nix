{
  description = "Seven-day delayed, unchanged upstream Nixpkgs channels";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
    flake-parts.url = "github:hercules-ci/flake-parts";
    nix-tooling.url = "github:adamcik/nix-tooling/c988da6686e37351371710d6f7e87ada3ba96e05";
    nix-tooling.inputs.nixpkgs.follows = "nixpkgs";
    pyproject-nix = {
      url = "github:pyproject-nix/pyproject.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    uv2nix = {
      url = "github:pyproject-nix/uv2nix";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    pyproject-build-systems = {
      url = "github:pyproject-nix/build-system-pkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.uv2nix.follows = "uv2nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    inputs@{ flake-parts, ... }:
    flake-parts.lib.mkFlake { inherit inputs; } {
      systems = [ "x86_64-linux" ];
      imports = [
        inputs.nix-tooling.flakeModules.formatting.common
        inputs.nix-tooling.flakeModules.formatting.python
      ];
      perSystem =
        { pkgs, self', ... }:
        let
          workspace = inputs.uv2nix.lib.workspace.loadWorkspace { workspaceRoot = ./.; };
          pythonSet =
            (pkgs.callPackage inputs.pyproject-nix.build.packages {
              python = pkgs.python3;
            }).overrideScope
              (
                pkgs.lib.composeManyExtensions [
                  inputs.pyproject-build-systems.overlays.wheel
                  (workspace.mkPyprojectOverlay { sourcePreference = "wheel"; })
                ]
              );
          pythonEnv = pythonSet.mkVirtualEnv "chilled-python-env" workspace.deps.default;
          testEnv = pythonSet.mkVirtualEnv "chilled-test-env" workspace.deps.all;
        in
        {
          devShells.default = pkgs.mkShell {
            packages = [
              testEnv
              pkgs.uv
              pkgs.git
              pkgs.gh
            ];
            env = {
              UV_NO_SYNC = "1";
              UV_PROJECT_ENVIRONMENT = "${testEnv}";
              UV_PYTHON = "${testEnv}/bin/python";
              UV_PYTHON_DOWNLOADS = "never";
            };
          };
          checks.package = self'.packages.default;
          checks.ty = pkgs.runCommand "chilled-types" { nativeBuildInputs = [ testEnv ]; } ''
            cd ${./.}
            ty check --python ${testEnv}
            touch "$out"
          '';
          checks.uv-lock =
            pkgs.runCommand "chilled-uv-lock"
              {
                nativeBuildInputs = [
                  pkgs.uv
                  pkgs.python3
                ];
              }
              ''
                cp -r ${./.} source
                chmod -R u+w source
                cd source
                export UV_PYTHON_DOWNLOADS=never UV_CACHE_DIR="$TMPDIR/uv-cache"
                uv lock --check --offline --python ${pkgs.python3}/bin/python
                touch "$out"
              '';
          checks.tests =
            pkgs.runCommand "chilled-tests"
              {
                nativeBuildInputs = [
                  testEnv
                ];
              }
              ''
                cp -r ${./.} source
                chmod -R u+w source
                cd source
                pytest
                touch "$out"
              '';
          packages.default = pkgs.writeShellApplication {
            name = "nixpkgs-chill";
            runtimeInputs = [
              pythonEnv
            ];
            text = ''
              exec python3 ${./chill.py} --channels ${./channels.json} \
                --approved-workflow-trees ${./approved-workflow-trees.json} "$@"
            '';
          };
        };
    };
}
