#!/bin/sh
# Run by the nginx image's entrypoint before nginx starts: a self-signed certificate for
# localhost, made in the container so that no key is kept in the repository. The tests'
# browsers accept it as it is.
set -eu
mkdir -p /etc/nginx/certs
openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj /CN=localhost \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
    -keyout /etc/nginx/certs/localhost.key -out /etc/nginx/certs/localhost.crt 2>/dev/null
