{
  description = "OpenWrt for the TP-Link TL-MR6400 v5, built with Nix";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      inherit (pkgs) lib;

      release = import ./nix/release.nix;
      settings = import ./nix/settings.nix;
      uci = import ./nix/uci.nix { inherit lib; };
      routerConfig = import ./nix/router-config.nix { inherit pkgs lib uci settings; };
      sourceBuild = import ./nix/source-build.nix { inherit pkgs lib release; };
      images = import ./nix/images.nix {
        inherit pkgs settings routerConfig sourceBuild;
      };
      apps = import ./nix/apps.nix {
        inherit pkgs;
        image = images.router;
      };
      tests = import ./nix/tests.nix {
        inherit pkgs lib uci settings routerConfig release images apps;
        inherit (sourceBuild) dropbearOptions;
      };
    in
    {
      packages.${system} = {
        default = images.router;
        image = images.router;
        qemu-image = images.qemu;
        # The layers below the images (nix/source-build.nix).
        openwrt-toolchain = sourceBuild.toolchain;
        openwrt-platform-router = sourceBuild.platforms.router;
        openwrt-platform-qemu = sourceBuild.platforms.qemu;
      };

      apps.${system} = apps;

      checks.${system} = tests;
    };
}
