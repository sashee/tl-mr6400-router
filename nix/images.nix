# The router image and the image of the QEMU machine the VM tests boot.
#
# Both are built from source (nix/source-build.nix), with the same
# configuration script and package removals. The QEMU image differs where the
# hardware differs (board network layout) and adds a test SSH key and the
# test tooling.
{ pkgs, settings, routerConfig, sourceBuild }:

let
  removals = map (p: "-${p}");
  inherit (sourceBuild) platforms;

  # Throwaway key that lets the VM tests log in. Only in the QEMU image.
  testKey = pkgs.runCommand "openwrt-test-ssh-key" { nativeBuildInputs = [ pkgs.openssh ]; } ''
    mkdir $out
    ssh-keygen -q -t ed25519 -N "" -C openwrt-vm-test -f $out/id_ed25519
  '';
in
{
  inherit testKey;

  router = sourceBuild.mkImage {
    name = "router";
    platform = platforms.router;
    packages = removals settings.removedPackages;
    files = routerConfig.files { board = "tl-mr6400-v5"; };
  };

  qemu = sourceBuild.mkImage {
    name = "qemu";
    platform = platforms.qemu;
    packages =
      # procd-ujail is a malta default but is not on the router (its kernel
      # lacks namespaces); leave it out so services run the same way.
      removals (settings.removedPackages ++ [ "procd-ujail" ])
      ++ platforms.qemu.testPackages;
    files = routerConfig.files {
      board = "qemu";
      extraAuthorizedKeyFiles = [ "${testKey}/id_ed25519.pub" ];
    };
  };
}
