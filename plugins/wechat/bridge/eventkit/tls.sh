#!/bin/bash
# A dedicated trust anchor installed inside the bridge only, never in system stores.
set -eu
umask 077
root="$HOME/.config/beeper-personal"
dest="$root/eventkit-tls"
mkdir -p "$dest"
chmod 700 "$dest"
cd "$dest"
ip=$(/usr/bin/python3 -I -c 'import json,ipaddress,sys;ip=ipaddress.ip_address(json.load(open(sys.argv[1]))["local"]);assert ip in ipaddress.ip_network("100.64.0.0/10");print(ip)' "$root/eventkit.json")
if [[ ! -s ca.pem && ! -e ca.key ]]; then
 openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 -sha256 \
  -subj "/CN=WeChat Preview Private Anchor" -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" -keyout ca.key -out ca.pem
fi
if [ -s server.pem ] && openssl x509 -in server.pem -noout -checkend 2592000 >/dev/null && openssl verify -CAfile ca.pem -verify_ip "$ip" server.pem >/dev/null; then
 exit 0
fi
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -subj "/CN=WeChat Preview" -keyout server.key -out server.csr
printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectAltName=IP:%s\n' "$ip" > server.ext
openssl x509 -req -in server.csr -CA "$dest/ca.pem" -CAkey "$dest/ca.key" -CAcreateserial -sha256 -days 360 -extfile server.ext -out server.pem
openssl verify -purpose sslserver -CAfile "$dest/ca.pem" -verify_ip "$ip" server.pem
mv server.key server.pem "$dest/"
