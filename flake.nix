{
  description = "OpenWrt for the TP-Link TL-MR6400 v5, built with Nix";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
    # The newest commit of the newest OpenWrt release branch whose YY.MM.0
    # is out (spec/requirements.md), which carries the fixes since its last
    # point release. Moved by `nix flake update`; the nightly CI switches it
    # to the next release branch (.github/scripts/release-bump.sh).
    openwrt = {
      url = "github:openwrt/openwrt/openwrt-25.12";
      flake = false;
    };
    # Where mcp-register comes from: the newest commit of the master branch.
    # Moved by `nix flake update`.
    dotfiles = {
      url = "github:sashee/dotfiles";
      flake = false;
    };
  };

  outputs = { self, nixpkgs, openwrt, dotfiles }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      inherit (pkgs) lib;

      # This repository's commit, which the image records in /etc/build-info.
      # A build with uncommitted changes records the last commit followed by
      # "-dirty". A source without git history has no commit to record.
      revision = self.rev or self.dirtyRev
        or (throw "no commit to record in /etc/build-info: build from a git checkout of this repository");

      release = import ./nix/release.nix;
      hardware = import ./nix/hardware.nix;
      settings = import ./nix/settings.nix;
      uci = import ./nix/uci.nix { inherit lib; };
      routerConfig = import ./nix/router-config.nix { inherit pkgs lib uci settings; };
      sourceBuild = import ./nix/source-build.nix { inherit pkgs lib release openwrt; };
      rustRouter = import ./nix/rust-router.nix {
        inherit pkgs lib;
        inherit (sourceBuild) toolchain;
      };
      mcpRegister = import ./nix/mcp-register.nix { inherit pkgs lib dotfiles rustRouter; };
      routerControl = import ./nix/router-control.nix {
        inherit pkgs lib settings rustRouter;
        # The earliest time the control program believes: nixpkgs' last commit.
        floor = nixpkgs.lastModified;
      };
      images = import ./nix/images.nix {
        inherit pkgs settings routerConfig sourceBuild revision routerControl;
        mcpRegister = mcpRegister.binary;
      };
      apps = import ./nix/apps.nix {
        inherit pkgs;
        image = images.router;
      };
      tests = import ./nix/tests.nix {
        inherit pkgs lib uci settings routerConfig release hardware images apps revision routerControl;
        inherit (sourceBuild) dropbearOptions;
        mcpLaptop = mcpRegister.laptop;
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
        mcp-register = mcpRegister.binary;
        router-control = routerControl.binary;
      };

      apps.${system} = apps;

      checks.${system} = tests;
    };
}
