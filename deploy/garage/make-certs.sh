#!/bin/sh
# Issue the internal CA and one key pair per identity for the garage tier.
#
# Rule 5 of ARCHITECTURE.md section 7 says devices authenticate to the broker
# with mTLS client certificates from the internal CA, and the broker ACL is
# keyed on the common name each certificate carries. This script is the garage
# tier's internal CA: one laptop, one compose file, no PKI to stand up first.
#
# Nothing this writes is committed. *.pem and *.key are already gitignored, and
# a private key in a repository is a compromised private key. Rerun the script
# on any machine that needs the stack.
#
# Usage:
#
#   sh deploy/garage/make-certs.sh
#
# Needs openssl on PATH.

set -eu

# Git Bash on Windows rewrites an argument that starts with a slash into a
# Windows path, and a certificate subject starts with one.
export MSYS2_ARG_CONV_EXCL=/O=

here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd) # docs-lint-ok DASH-02 the POSIX end-of-options marker, not a transliterated dash
out="$here/certs"

if ! command -v openssl >/dev/null 2>&1; then
  echo "BLOCKED: openssl is not on PATH, and this script is the internal CA" >&2
  exit 1
fi

# 30 days. A garage-tier certificate that outlives the demo it was made for is a
# credential nobody is tracking.
days=30

# The containers run as users of their own, and a bind mount keeps the mode of
# the host file, so each service directory and the key in it are readable by any
# user. What keeps the keys from other users of this machine is `certs` itself,
# which only its owner can enter. A bind mount does not pass through it.
mkdir -p "$out/ca"
chmod 700 "$out" "$out/ca"

# Python 3.13 and later check a chain strictly, and refuse a CA with no key
# usage. One issued without it is replaced.
if [ ! -f "$out/ca/ca.key" ] ||
  ! openssl x509 -in "$out/ca/ca.crt" -noout -text | grep -q "Certificate Sign"; then
  openssl req -x509 -newkey rsa:4096 -sha256 -days 3650 -nodes \
    -addext keyUsage=critical,keyCertSign,cRLSign \
    -keyout "$out/ca/ca.key" \
    -out "$out/ca/ca.crt" \
    -subj "/O=twinflow/OU=internal-ca/CN=twinflow internal CA"
  echo "issued the internal CA at $out/ca/ca.crt"
fi

# The broker, plus every identity the ACL file names. The common name here is
# the username the ACL is keyed on, so these strings and deploy/garage/mosquitto/acl
# have to agree.
#
# The file names are the ones each side opens. mosquitto.conf names ca.crt,
# broker.crt, and broker.key. A `twinflow.*` process opens ca.pem, cert.pem, and
# key.pem in its certificate directory.
issue() {
  name=$1
  role=$2
  dir="$out/$name"
  if [ "$role" = "broker" ]; then
    ca=ca.crt cert=broker.crt key=broker.key
  else
    ca=ca.pem cert=cert.pem key=key.pem
  fi
  mkdir -p "$dir"
  chmod 755 "$dir"

  openssl req -newkey rsa:2048 -sha256 -nodes \
    -keyout "$dir/$key" \
    -out "$dir/request.csr" \
    -subj "/O=twinflow/OU=$role/CN=$name"

  # The broker needs a subjectAltName, because a client verifies the hostname it
  # dialed. A client certificate does not: the ACL reads the common name.
  {
    printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n'
    printf 'subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n'
    if [ "$role" = "broker" ]; then
      printf 'subjectAltName=DNS:broker,DNS:localhost\nextendedKeyUsage=serverAuth\n'
    else
      printf 'extendedKeyUsage=clientAuth\n'
    fi
  } > "$dir/ext.cnf"

  openssl x509 -req -sha256 -days "$days" \
    -in "$dir/request.csr" \
    -CA "$out/ca/ca.crt" -CAkey "$out/ca/ca.key" -CAcreateserial \
    -extfile "$dir/ext.cnf" \
    -out "$dir/$cert"

  cp "$out/ca/ca.crt" "$dir/$ca"
  chmod 644 "$dir/$key" "$dir/$cert" "$dir/$ca"
  rm -f "$dir/request.csr" "$dir/ext.cnf"
  echo "issued $name as $role"
}

issue broker broker
issue portal-03 client
issue temp-01 client
issue inbound-line-01 client
issue historian client
issue twin-sync client
issue twinflow-host client

echo
echo "certificates are under $out and are not tracked by git."
echo "next: docker compose -f deploy/garage/docker-compose.yaml up"
