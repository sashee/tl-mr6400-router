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
  };

  lte = {
    apn = "net";
    pdptype = "ip";
    auth = "none";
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
