# Router settings, taken from spec/requirements.md.
{
  hostname = "TP-Link-674C";
  timezone = "UTC";

  ssh = {
    port = 22;
    authorizedKeys = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMLL9PCVcxgn98HQPQWNR618rPF0uxnGDQaUNeDCxumI sashee@sashee-laptop"
    ];
  };

  wifi = {
    ssid = "TP-Link_674C";
    country = "HU";
    # WPA2/WPA3 mixed mode.
    encryption = "sae-mixed";
    # The access point's interface, pinned: the Wi-Fi LED follows it by name.
    ifname = "phy0-ap0";
  };

  lte = {
    apn = "net";
    pdptype = "ip";
    auth = "none";
  };

  mcpRegister = {
    # In the shell history of every interactive SSH session (nix/router-config.nix).
    historyCommand = "mcp-register --prefix sh -c";
  };

  # The providers of the control program's time sync (spec/providers.md). Built into the
  # program (nix/router-control.nix); the timesync test impersonates all of them.
  timeSync = {
    doh = [
      { host = "cloudflare-dns.com"; path = "/dns-query"; operator = "cloudflare"; addresses = [ "1.1.1.1" "2606:4700:4700::1111" ]; }
      { host = "dns10.quad9.net"; path = "/dns-query"; operator = "quad9"; addresses = [ "9.9.9.10" "2620:fe::10" ]; }
      { host = "dns.google"; path = "/dns-query"; operator = "google"; addresses = [ "8.8.8.8" "2001:4860:4860::8888" ]; }
      { host = "unfiltered.joindns4.eu"; path = "/dns-query"; operator = "dns4eu"; addresses = [ "86.54.11.100" "2a13:1001::86:54:11:100" ]; }
      { host = "odvr.nic.cz"; path = "/dns-query"; operator = "odvr"; addresses = [ "193.17.47.1" "2001:148f:ffff::1" ]; }
      { host = "anycast.uncensoreddns.org"; path = "/dns-query"; operator = "uncensoreddns"; addresses = [ "91.239.100.100" "2001:67c:28a4::" ]; }
      { host = "dns.digitale-gesellschaft.ch"; path = "/dns-query"; operator = "digitalgesellschaft"; addresses = [ "185.95.218.42" "2a05:fc84::42" ]; }
      { host = "wikimedia-dns.org"; path = "/dns-query"; operator = "wikimedia"; addresses = [ "185.71.138.138" "2001:67c:930::1" ]; }
      { host = "doh.ffmuc.net"; path = "/dns-query"; operator = "ffmuc"; addresses = [ "5.1.66.255" "2001:678:e68:f000::" ]; }
    ];
    nts = [
      { host = "time.cloudflare.com"; operator = "cloudflare"; }
      { host = "nts.netnod.se"; operator = "netnod"; }
      { host = "ptbtime1.ptb.de"; operator = "ptb"; }
      { host = "ptbtime2.ptb.de"; operator = "ptb"; }
      { host = "ptbtime3.ptb.de"; operator = "ptb"; }
      { host = "ptbtime4.ptb.de"; operator = "ptb"; }
      { host = "any.time.nl"; operator = "timenl"; }
      { host = "nts.meta.com"; operator = "meta"; }
    ];
  };

  # Where the control program's upgrade finds the newest build (spec/control-script.md):
  # the commit of `branch` (git's ls-refs), and the file of that commit's release
  # build-<commit>, which .github/workflows/publish.yml uploads under this name. Built into
  # the program (nix/router-control.nix); the upgrade tests impersonate this host.
  upgrade = {
    host = "github.com";
    repository = "sashee/tl-mr6400-router";
    branch = "main";
    file = "sysupgrade.bin";
  };

  # Packages from the default package set that must not be in the image.
  removedPackages = [
    "apk-mbedtls" # package management
    "ppp"
    "ppp-mod-pppoe"
    "uclient-fetch" # no outgoing HTTPS connections
    "ca-bundle"
    "libustream-mbedtls"
    # The router never connects to Wi-Fi as a client: hostapd alone instead
    # of hostapd + wpa_supplicant (nix/images.nix).
    "wpad-basic-mbedtls"
  ];

  # Packages that must never end up in the image, whatever pulls them in.
  forbiddenPackages = [
    "luci"
    "luci-base"
    "uhttpd"
    "rpcd"
    "apk-mbedtls"
    "apk-openssl"
    "opkg"
    "ppp"
    "ppp-mod-pppoe"
    "uclient-fetch"
    "ca-bundle"
    "libustream-mbedtls"
    # wpa_supplicant, alone or with hostapd
    "wpad-basic-mbedtls"
    "wpa-supplicant-mbedtls"
  ];
}
