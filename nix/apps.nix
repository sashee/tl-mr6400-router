# Commands for operating the router from the laptop.
#
#   nix run .#deploy [-- root@192.168.1.1]
#     copies the image to the router and upgrades, keeping the settings
#     (the Wi-Fi password survives; everything else comes from the image)
#
#   nix run .#set-wifi-password [-- root@192.168.1.1]
#     sets the Wi-Fi password and turns the access point on
#
# Extra ssh options can be passed in ROUTER_SSH_OPTIONS, for example
# ROUTER_SSH_OPTIONS="-i $HOME/.ssh/router".
{ pkgs, image }:

let
  sshSetup = ''
    read -r -a extra_ssh_options <<< "''${ROUTER_SSH_OPTIONS:-}"
    router_ssh() { ssh -o ConnectTimeout=10 "''${extra_ssh_options[@]}" "$target" "$@"; }
  '';

  deploy = pkgs.writeShellApplication {
    name = "deploy";
    runtimeInputs = [ pkgs.openssh pkgs.coreutils ];
    text = ''
      target="''${1:-root@192.168.1.1}"
      ${sshSetup}
      image="$(echo ${image}/*-squashfs-sysupgrade.bin)"
      checksum="$(sha256sum "$image" | cut -d' ' -f1)"

      echo "Image:  $image"
      echo "Router: $target"
      if [ -t 0 ]; then
        read -r -p "Upgrade the router, keeping its settings? [y/N] " answer
        [ "$answer" = y ] || { echo "Aborted."; exit 1; }
      fi

      # dropbear has no SFTP server, so copy over a plain SSH stream.
      router_ssh 'cat > /tmp/sysupgrade.bin' < "$image"
      remote="$(router_ssh 'sha256sum /tmp/sysupgrade.bin' | cut -d' ' -f1)"
      if [ "$remote" != "$checksum" ]; then
        echo "Checksum mismatch after copying ($remote != $checksum)." >&2
        exit 1
      fi
      router_ssh 'sysupgrade -T /tmp/sysupgrade.bin'

      echo "Upgrading. The router reboots; the SSH connection will drop."
      # No -n: the settings (and with them the Wi-Fi password) are kept, and
      # the image's configuration script re-applies everything else.
      router_ssh 'sysupgrade /tmp/sysupgrade.bin' || true
    '';
  };

  setWifiPassword = pkgs.writeShellApplication {
    name = "set-wifi-password";
    runtimeInputs = [ pkgs.openssh ];
    text = ''
      target="''${1:-root@192.168.1.1}"
      ${sshSetup}
      if [ -t 0 ]; then
        read -r -s -p "Wi-Fi password: " password; echo
        read -r -s -p "Again: " again; echo
        if [ "$password" != "$again" ]; then
          echo "The passwords differ." >&2
          exit 1
        fi
      else
        # e.g. pass show router/wifi | nix run .#set-wifi-password
        IFS= read -r password || [ -n "$password" ]
      fi
      printf '%s\n' "$password" | router_ssh wifi-password
      echo "Wi-Fi password set."
    '';
  };

  app = drv: {
    type = "app";
    program = "${drv}/bin/${drv.name}";
  };
in
{
  deploy = app deploy;
  set-wifi-password = app setWifiPassword;
}
