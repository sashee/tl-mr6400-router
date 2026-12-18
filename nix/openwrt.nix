# Thin wrapper around nix-openwrt-imagebuilder.
#
# Adds the QEMU malta target (missing from the upstream hash cache) and
# exposes a single `buildImage` function used for both the router image and
# the VM test image.
{ pkgs, lib, imagebuilder, release }:

let
  maltaCacheEntry = feeds:
    let
      m = release.malta;
      kmodsTarget = with m.linuxKernel; "${version}-${m.linuxKernel.release}-${vermagic}";
      index = name: prefix: sha256: {
        baseUrl = "${m.baseUrl}${prefix}";
        sourceInfo = {
          url = "${m.baseUrl}${prefix}packages.adb";
          inherit name sha256;
        };
        # null: the package list is generated from the index at evaluation
        # time instead of being committed to the repository.
        packages = null;
      };
    in
    {
      inherit (m) baseUrl sha256sums imagebuilder;
      profiles.extract = {
        arch_packages = "mipsel_24kc";
        linux_kernel = m.linuxKernel;
        kmods_target = kmodsTarget;
        default_packages = m.defaultPackages;
        profiles = { };
      };
      kmods.${kmodsTarget} =
        index "kmods-malta_le-packages.adb" "kmods/${kmodsTarget}/" m.kmodsIndexSha256;
      corePackages = index "malta_le-packages.adb" "packages/" m.coreIndexSha256;
      packagesArch = "mipsel_24kc";
      inherit feeds;
    };

  openwrtLib = imagebuilder.lib.extend (final: prev: {
    getCachedRelease = version: cachePath:
      let
        upstream = prev.getCachedRelease version cachePath;
        # malta shares the mipsel_24kc package feeds with the router.
        inherit (upstream.targets.ramips.mt76x8) feeds;
      in
      upstream // {
        targets = upstream.targets // {
          malta.le = maltaCacheEntry feeds;
        };
      };
  });
in
{
  # { target, variant, profile, packages, files, ... } -> image derivation
  buildImage = args:
    openwrtLib.build ({
      inherit pkgs;
      release = release.version;
    } // args);
}
