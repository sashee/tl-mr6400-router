#!/usr/bin/env bash
# The certificates the impersonated internet of the timesync and flash tests presents.
#
#   ca.pem                    the root the router is told to trust (--ca)
#   doh-good.{pem,key}        leaf for every DoH server name, valid 2020-2100; the chain also
#                             carries the intermediate and an expired certificate no path uses
#   doh-expired.{pem,key}     the same names, valid 2020-2021
#   doh-untrusted.{pem,key}   the same names, from a CA the router does not trust
#   nts-good.{pem,key}        leaf for every NTS server name, valid 2020-2100
#   nts-expired.{pem,key}     the same names, valid 2020-2021
#   github-good.{pem,key}     leaf for the repository's host and its file host, valid 2020-2100
#   github-expired.{pem,key}  the same names, valid 2020-2021
#
# Usage: pki.sh OUT "doh names" "nts names" "github names"
set -euo pipefail
out=$1
doh_names=$2
nts_names=$3
github_names=$4
mkdir -p "$out"
cd "$out"

key() { openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$1" 2>/dev/null; }
sans() { local s=""; for n in $1; do s="$s${s:+,}DNS:$n"; done; echo "$s"; }

# ca NAME SUBJECT [ISSUER]: a CA certificate valid 2019-2150 (older than the leaves, as real
# CAs are), self-signed or issued by ISSUER.
ca() {
  key "$1.key"
  if [ $# -eq 2 ]; then
    openssl req -x509 -new -key "$1.key" -subj "/CN=$2" -out "$1.pem" \
      -not_before 20190101000000Z -not_after 21500101000000Z \
      -addext "basicConstraints=critical,CA:true" -addext "keyUsage=critical,keyCertSign,cRLSign"
  else
    openssl req -new -key "$1.key" -subj "/CN=$2" -out "$1.csr"
    openssl x509 -req -in "$1.csr" -CA "$3.pem" -CAkey "$3.key" -out "$1.pem" \
      -not_before 20190101000000Z -not_after 21500101000000Z \
      -extfile <(printf 'basicConstraints=critical,CA:true,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign\n')
  fi
}

# leaf NAME ISSUER NAMES NOT_BEFORE NOT_AFTER EXTRA...: a server certificate, followed in
# NAME.pem by the EXTRA certificates.
leaf() {
  local name=$1 issuer=$2 names=$3 from=$4 until=$5
  shift 5
  key "$name.key"
  openssl req -new -key "$name.key" -subj "/CN=${names%% *}" -out "$name.csr"
  openssl x509 -req -in "$name.csr" -CA "$issuer.pem" -CAkey "$issuer.key" \
    -not_before "$from" -not_after "$until" -out "$name.leaf.pem" \
    -extfile <(printf 'basicConstraints=CA:false\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectAltName=%s\n' "$(sans "$names")")
  cat "$name.leaf.pem" "$@" > "$name.pem"
}

ca ca "timesync test root"
ca intermediate "timesync test intermediate" ca
ca other "another CA"
ca stray-ca "stray CA"
leaf stray stray-ca "stray.invalid" 20100101000000Z 20110101000000Z
leaf doh-good intermediate "$doh_names" 20200101000000Z 21000101000000Z intermediate.pem stray.leaf.pem
leaf doh-expired intermediate "$doh_names" 20200101000000Z 20210101000000Z intermediate.pem
leaf doh-untrusted other "$doh_names" 20200101000000Z 21000101000000Z other.pem
leaf nts-good intermediate "$nts_names" 20200101000000Z 21000101000000Z intermediate.pem
leaf nts-expired intermediate "$nts_names" 20200101000000Z 20210101000000Z intermediate.pem
leaf github-good intermediate "$github_names" 20200101000000Z 21000101000000Z intermediate.pem
leaf github-expired intermediate "$github_names" 20200101000000Z 20210101000000Z intermediate.pem
rm -f ./*.csr ./*.srl
