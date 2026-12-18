{
  description = "OpenWrt for the TP-Link TL-MR6400 v5, built with Nix";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    openwrt-imagebuilder = {
      url = "github:astro/nix-openwrt-imagebuilder";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = { self, nixpkgs, openwrt-imagebuilder }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      inherit (pkgs) lib;

      release = import ./nix/release.nix;
      settings = import ./nix/settings.nix;
      uci = import ./nix/uci.nix { inherit lib; };
      openwrt = import ./nix/openwrt.nix {
        inherit pkgs lib release;
        imagebuilder = openwrt-imagebuilder;
      };
      routerConfig = import ./nix/router-config.nix { inherit pkgs lib uci settings; };
      dropbear = import ./nix/dropbear.nix { inherit pkgs lib release; };
      images = import ./nix/images.nix {
        inherit pkgs lib openwrt release settings routerConfig dropbear;
      };
      apps = import ./nix/apps.nix {
        inherit pkgs;
        image = images.router;
      };
      tests = import ./nix/tests.nix {
        inherit pkgs lib uci settings routerConfig release images dropbear apps;
      };
    in
    {
      packages.${system} = {
        default = images.router;
        image = images.router;
        qemu-image = images.qemu;
        inherit dropbear;
      };

      apps.${system} = apps;

      checks.${system} = tests;
    };
}
