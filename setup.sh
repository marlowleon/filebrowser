#!/bin/sh
# Initialize an empty workspace. Never overwrite credentials, TLS keys or user settings.
set -eu
cd "$(dirname "$0")"
umask 077
ip=${1:-127.0.0.1}
python3 -c 'import ipaddress,sys; ip=ipaddress.IPv4Address(sys.argv[1]); assert not ip.is_unspecified and not ip.is_multicast' "$ip"
if [ "$(id -u)" = 0 ]; then echo 'Run as your normal Docker user.' >&2; exit 1; fi
if [ ! -e files ]; then mkdir -p files/Documents files/Photos files/Projects files/Scans; fi
mkdir -p files private/socket private/preview private/tls private/auth
if [ ! -e .env ]; then
    sed -e "s/127\.0\.0\.1/$ip/g" -e "s/^RUN_UID=.*/RUN_UID=$(id -u)/" \
        -e "s/^RUN_GID=.*/RUN_GID=$(id -g)/" .env.example >.env
fi
if [ ! -e private/tls/key.pem ] && [ ! -e private/tls/cert.pem ]; then
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -sha256 -days 365 \
        -keyout private/tls/key.pem -out private/tls/cert.pem -subj "/CN=$ip" \
        -addext "subjectAltName=IP:$ip" -addext "basicConstraints=critical,CA:FALSE" \
        -addext "extendedKeyUsage=serverAuth"
fi
openssl x509 -in private/tls/cert.pem -noout -fingerprint -sha256
docker compose build --pull
if [ ! -e private/auth/hash ]; then
    if [ ! -e private/initial-password ]; then openssl rand -base64 24 >private/initial-password; fi
    docker compose run --rm --no-deps -T filebrowser python -c '
from argon2 import PasswordHasher
from pathlib import Path
import sys,os
os.umask(0o077)
password=sys.stdin.readline().strip()
if len(password)<20: raise SystemExit("Invalid initial password")
with Path("/auth/hash").open("x") as output:
    output.write(PasswordHasher().hash(password))
' <private/initial-password
    echo 'Initial password saved to private/initial-password. Change it and remove the file after sign-in.'
fi
echo 'Start the service with docker compose up -d --wait'
