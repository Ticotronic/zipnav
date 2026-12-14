{
  description = "zipnav – TUI zum Durchsuchen und Bearbeiten von ZIP-Archiven";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in {
      packages = forAllSystems (pkgs:
        let python = pkgs.python3.withPackages (ps: [ ps.textual ]);
        in {
          default = pkgs.writeShellScriptBin "zipnav" ''
            exec ${python}/bin/python3 ${./zipnav.py} "$@"
          '';
        });

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = [ (pkgs.python3.withPackages (ps: [ ps.textual ps.pytest ])) pkgs.zip ];
        };
      });
    };
}
