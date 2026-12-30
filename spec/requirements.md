# Requirements

* must be buildable with Nix
* unnecessary things that are not included:
    * web interface
    * package management
    * ppp and ppp-mod-pppoe
        * no PPP
    * uclient-fetch, ca-bundle, libustream-mbedtls
        * no outgoing connections, except for `dnsmasq` and the [control script](#control-script)
    * wpa_supplicant
        * router never connects to wifi
* ssh login works with:
    * `ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMLL9PCVcxgn98HQPQWNR618rPF0uxnGDQaUNeDCxumI sashee@sashee-laptop`
    * password authentication is disabled
* all configuration is statically embedded in the image
    * except for the wifi password
    * there should be no extra setup needed after flashing the system except for setting the wifi pw, even if there was no previous setting

## Wifi config

* regulatory domain: `HU`
* SSID: `TP-Link_674C`
* WPA2/WPA3 mixed mode
* interface name: `phy0-ap0`

## System

* hostname: `TP-Link-674C`
* OpenWRT: latest version of the `openwrt-YY.MM` branch where the `vYY.MM.0` tag exists
* timezone is UTC
* carrier DNS
* `/etc/build-info` contains this repo's commit hash that was used to build the image
* built-in NTP is disabled

## Hardening

* `hostapd`, `dnsmasq` use the OpenWrt provided sandboxes

## Firewall

* nothing allowed in from the LTE except what IPv6 needs (ICMPv6, DHCPv6) and return traffic
* uses software flow offloading
    * https://openwrt.org/docs/guide-user/perf_and_log/flow_offloading

## LAN

* ipv6 and ipv4 are supported

## SSH

* reachable only from the LAN (wifi and wired), port 22
* has to support Ed25519 keys
* has to support post-quantum key exchange

## LTE

* apn: `net`
* pdptype: `ip`
    * this needs to be updated once ipv6 becomes supported by carrier
* auth: `none`

## LEDs

* wlan LED: on when the Wi-Fi interface is up
    * trigger: `netdev`
    * dev: `phy0-ap0`
    * mode: `link`

## mcp-register

* the `mcp-register` binary coming from `https://github.com/sashee/dotfiles`
    * follows the master branch
* on the PATH
* usable through `ssh-mcp` from the same repo
* optimized for flash size
    * stays PIE executable
    * keeps its error messages
    * panic can abort immediately

* in every new interactive SSH session the `mcp-register --prefix sh -c` command is in the shell history
    * added only if not present already

## Control script

* [control script](./control-script.md)

## mt7603 wifi driver fixes (temporary, needs to be removed with openwrt release > 25.12)

* backport the mt76 fixes around how the mt7603 handles frames
