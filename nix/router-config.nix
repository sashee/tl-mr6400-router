# The files overlay of the image: a helper to set the Wi-Fi password, the
# uci-defaults script that applies the router configuration, and the login
# script that puts the mcp-register command into the shell history.
#
# The uci-defaults script runs on the first boot after every flash and every
# sysupgrade, after OpenWrt generated its board defaults and after a kept
# configuration was restored. It re-applies every managed setting, so the
# image is the source of truth. The only value carried over from a previous
# configuration is the Wi-Fi password.
{ pkgs, lib, uci, settings }:

let
  # Board specific parts. Everything else is shared between the router and
  # the QEMU test machine.
  boards = {
    # TP-Link TL-MR6400 v5: switch ports 0-3 are the four Ethernet jacks,
    # port 6 is the CPU. OpenWrt's default puts port 3 into VLAN 2 (WAN).
    tl-mr6400-v5 = {
      lanCommands = [
        "# All four Ethernet jacks are LAN ports."
        "for s in $(uci -X show network | sed -n 's/^network\\.\\([^.=]*\\)=switch_vlan$/\\1/p'); do"
        "  if [ \"$(uci -q get \"network.$s.vlan\")\" = 1 ]; then"
        "    uci set \"network.$s.ports=0 1 2 3 6t\""
        "  else"
        "    uci delete \"network.$s\""
        "  fi"
        "done"
      ];
      wan = {
        proto = "qmi";
        device = "/dev/cdc-wdm0";
        inherit (settings.lte) apn pdptype auth;
      };
      # The MT7628 radio is 2.4 GHz only; OpenWrt's generated defaults fit.
      radioOptions = { };
      # LED sections of /etc/config/system, beyond the LAN and WAN ones OpenWrt generates
      # from the board. The Wi-Fi LED is on while the access point's interface is up. The
      # signal LEDs belong to the control program.
      leds = [
        {
          type = "led";
          name = "led_wlan";
          options = {
            name = "wlan";
            sysfs = "white:wlan";
            trigger = "netdev";
            dev = settings.wifi.ifname;
            mode = "link";
          };
        }
      ];
    };

    # QEMU malta test machine: eth0 and eth2 are LAN ports, eth1 stands in
    # for the LTE modem.
    qemu = {
      lanCommands = [
        "for s in $(uci -X show network | sed -n 's/^network\\.\\([^.=]*\\)=device$/\\1/p'); do"
        "  [ \"$(uci -q get \"network.$s.name\")\" = br-lan ] || continue"
        "  uci -q delete \"network.$s.ports\" || true"
        "  uci add_list \"network.$s.ports=eth0\""
        "  uci add_list \"network.$s.ports=eth2\""
        "done"
      ];
      wan = {
        proto = "dhcp";
        device = "eth1";
      };
      # mac80211_hwsim radios support every band and OpenWrt picks 6 GHz for
      # them. Make them look like the router's radio.
      radioOptions = {
        band = "2g";
        htmode = "HT20";
      };
      # The machine has no LEDs.
      leds = [ ];
    };
  };

  # Fully managed config files, written as a whole on every run.
  managedFiles = {
    firewall = uci.renderConfig firewall;
    dropbear = uci.renderConfig dropbear;
  };

  dropbear = [
    {
      type = "dropbear";
      name = "main";
      options = {
        enable = true;
        PasswordAuth = "off";
        RootPasswordAuth = "off";
        Port = settings.ssh.port;
        # Only listen on the LAN (wired and Wi-Fi).
        Interface = "lan";
      };
    }
  ];

  # The built-in NTP client and server (sysntpd), without servers and off.
  ntp = {
    type = "timeserver";
    name = "ntp";
    options = {
      enabled = false;
      enable_server = false;
    };
  };

  icmpv6Common = [
    "echo-request"
    "echo-reply"
    "destination-unreachable"
    "packet-too-big"
    "time-exceeded"
    "bad-header"
    "unknown-header-type"
  ];

  # OpenWrt's default firewall without the rules that accept traffic from
  # the LTE side which IPv6 does not need (DHCP renew, ping, IGMP, IPsec).
  firewall = [
    {
      type = "defaults";
      options = {
        syn_flood = 1;
        input = "REJECT";
        output = "ACCEPT";
        forward = "REJECT";
        # Packets of established connections skip most of the routing and
        # firewall code. The CPU limits LTE downloads over Wi-Fi: this cut its
        # work per megabyte by 39-47% on the router (31-33 -> 48-59 Mbps).
        flow_offloading = 1;
      };
    }
    {
      type = "zone";
      options = {
        name = "lan";
        network = [ "lan" ];
        input = "ACCEPT";
        output = "ACCEPT";
        forward = "ACCEPT";
      };
    }
    {
      type = "zone";
      options = {
        name = "wan";
        network = [ "wan" "wan6" ];
        input = "REJECT";
        output = "ACCEPT";
        forward = "DROP";
        masq = 1;
        mtu_fix = 1;
      };
    }
    {
      type = "forwarding";
      options = {
        src = "lan";
        dest = "wan";
      };
    }
    {
      type = "rule";
      options = {
        name = "Allow-DHCPv6";
        src = "wan";
        proto = "udp";
        dest_port = 546;
        family = "ipv6";
        target = "ACCEPT";
      };
    }
    {
      type = "rule";
      options = {
        name = "Allow-MLD";
        src = "wan";
        proto = "icmp";
        src_ip = "fe80::/10";
        icmp_type = [ "130/0" "131/0" "132/0" "143/0" ];
        family = "ipv6";
        target = "ACCEPT";
      };
    }
    {
      type = "rule";
      options = {
        name = "Allow-ICMPv6-Input";
        src = "wan";
        proto = "icmp";
        icmp_type = icmpv6Common ++ [
          "router-solicitation"
          "neighbour-solicitation"
          "router-advertisement"
          "neighbour-advertisement"
        ];
        limit = "1000/sec";
        family = "ipv6";
        target = "ACCEPT";
      };
    }
    {
      type = "rule";
      options = {
        name = "Allow-ICMPv6-Forward";
        src = "wan";
        dest = "*";
        proto = "icmp";
        icmp_type = icmpv6Common;
        limit = "1000/sec";
        family = "ipv6";
        target = "ACCEPT";
      };
    }
  ];

  writeManagedFile = name: content: [
    "uci -q revert ${name} || true"
    "cat > /etc/config/${name} <<'EOF_${name}'"
    (lib.removeSuffix "\n" content)
    "EOF_${name}"
  ];

  # Lines of the uci-defaults script.
  scriptLines = { board, authorizedKeys }:
    let b = boards.${board}; in
    [
      "#!/bin/sh"
      "# Generated by Nix (nix/router-config.nix). Do not edit on the router."
      "set -e"
      ""
      "# --- Managed files"
    ]
    ++ lib.concatLists (lib.mapAttrsToList writeManagedFile managedFiles)
    ++ [
      ""
      "# --- SSH keys"
      "mkdir -p /etc/dropbear"
      "chmod 0700 /etc/dropbear"
      "cat > /etc/dropbear/authorized_keys <<'EOF_keys'"
    ]
    ++ authorizedKeys
    ++ [
      "EOF_keys"
      "chmod 0600 /etc/dropbear/authorized_keys"
      ""
      "# --- System"
    ]
    ++ uci.setOptions "system.@system[0]" {
      inherit (settings) hostname timezone;
      zonename = settings.timezone;
    }
    ++ [ "# The control program synchronizes the clock; the built-in NTP is off." ]
    ++ uci.replaceSection "system" ntp
    ++ lib.concatMap (uci.replaceSection "system") b.leds
    ++ [
      "uci commit system"
      ""
      "# --- Network"
    ]
    ++ b.lanCommands
    ++ uci.setOptions "network.lan" {
      proto = "static";
      ipaddr = "192.168.1.1";
      netmask = "255.255.255.0";
      ip6assign = 60;
    }
    ++ [ "uci -q delete network.wan6 || true" ]
    ++ uci.replaceSection "network" {
      type = "interface";
      name = "wan";
      options = b.wan;
    }
    ++ [
      "uci commit network"
      ""
      "# --- Wi-Fi: keep the password, replace everything else."
      "# `wifi config` writes this file only for a radio it found. Without"
      "# one (the driver failed) the access point is still configured, and"
      "# the password can be set, for when the radio is back."
      "touch /etc/config/wireless"
      "key=\"$(uci -q get wireless.ap.key || true)\""
      "for s in $(uci -X show wireless | sed -n 's/^wireless\\.\\([^.=]*\\)=wifi-iface$/\\1/p'); do"
      "  uci delete \"wireless.$s\""
      "done"
      "# The regulatory domain is global: set it on every radio, otherwise"
      "# hostapd may pick another radio's (invalid) default."
      "for s in $(uci -X show wireless | sed -n 's/^wireless\\.\\([^.=]*\\)=wifi-device$/\\1/p'); do"
      "  uci set \"wireless.$s.country=${settings.wifi.country}\""
      "  uci -q delete \"wireless.$s.disabled\" || true"
    ]
    ++ map (l: "  " + l) (uci.setOptions "wireless.$s" b.radioOptions)
    ++ [
      "done"
    ]
    ++ uci.replaceSection "wireless" {
      type = "wifi-iface";
      name = "ap";
      options = {
        device = "radio0";
        network = "lan";
        mode = "ap";
        inherit (settings.wifi) ssid encryption ifname;
      };
    }
    ++ [
      "if [ -n \"$key\" ]; then"
      "  uci set wireless.ap.key=\"$key\""
      "  uci set wireless.ap.disabled=0"
      "else"
      "  # No password yet: keep the access point off."
      "  uci set wireless.ap.disabled=1"
      "fi"
      "uci commit wireless"
      ""
      "exit 0"
    ];

  # Sets the Wi-Fi password read from stdin and enables the access point.
  wifiPassword = pkgs.writeText "wifi-password" ''
    #!/bin/sh
    # Usage: wifi-password < file-containing-the-password
    IFS= read -r key || [ -n "$key" ] || { echo "wifi-password: no password on stdin" >&2; exit 1; }
    len=''${#key}
    if [ "$len" -lt 8 ] || [ "$len" -gt 63 ]; then
      echo "wifi-password: the password must be 8 to 63 characters long" >&2
      exit 1
    fi
    uci set wireless.ap.key="$key"
    uci set wireless.ap.disabled=0
    uci commit wireless
    wifi reload
  '';
  # Path of the uci-defaults script inside the image. "99" makes it run after
  # the uci-defaults scripts of all packages.
  scriptPath = "/etc/uci-defaults/99-router-config";

  # Puts the mcp-register command into the shell history at every login,
  # unless it is there already. OpenWrt keeps the history in /tmp (busybox's
  # /etc/profile.d/busybox-history-file.sh sets HISTFILE), which every boot
  # empties. /etc/profile sources the profile.d scripts in alphabetical order,
  # so "zz_" comes after the one that sets HISTFILE; without HISTFILE, ash uses
  # ~/.ash_history. ash reads the history file only after the profile.
  # The script is sourced into the login shell: no variables of its own.
  historySeedPath = "/etc/profile.d/zz_history-seed.sh";
  historySeed =
    let command = lib.escapeShellArg settings.mcpRegister.historyCommand; in
    pkgs.writeText "zz_history-seed.sh" ''
      # Generated by Nix (nix/router-config.nix). Sourced by /etc/profile.
      grep -qxF -e ${command} "''${HISTFILE:-$HOME/.ash_history}" 2>/dev/null ||
        printf '%s\n' ${command} >> "''${HISTFILE:-$HOME/.ash_history}"
    '';
in
{
  inherit boards firewall dropbear ntp scriptPath historySeedPath;

  # Files overlay for the image.
  # board: one of the attribute names of `boards`.
  # extraAuthorizedKeyFiles: public key files added to the configured keys
  # (used for the test key of the VM tests).
  files = { board, extraAuthorizedKeyFiles ? [ ] }:
    let
      script = pkgs.writeText "99-router-config" (lib.concatStringsSep "\n" (scriptLines {
        inherit board;
        authorizedKeys = settings.ssh.authorizedKeys
          ++ lib.optional (extraAuthorizedKeyFiles != [ ]) "@extraAuthorizedKeys@";
      }) + "\n");
    in
    pkgs.runCommand "openwrt-files-${board}" { } ''
      install -Dm0644 ${script} $out${scriptPath}
      ${lib.optionalString (extraAuthorizedKeyFiles != [ ]) ''
        substituteInPlace $out${scriptPath} \
          --replace-fail @extraAuthorizedKeys@ "$(cat ${lib.escapeShellArgs extraAuthorizedKeyFiles})"
      ''}
      install -Dm0755 ${wifiPassword} $out/usr/sbin/wifi-password
      install -Dm0644 ${historySeed} $out${historySeedPath}
    '';
}
