#!/bin/sh
# Gets the first Let's Encrypt certificate for each public domain as soon as its DNS points here
# (sloanshbeeb.com = Shbeeb AI, shbeebcoin.com = Shbeeb Coin), then turns itself off once all exist.
# Renewals are certbot.timer's job; the deploy hook installs each cert for shbeeb-front.
IP=16.58.177.144
missing=0
for D in sloanshbeeb.com shbeebcoin.com; do
  [ -e /etc/letsencrypt/live/$D/fullchain.pem ] && continue
  missing=1
  getent ahostsv4 $D | grep -q "^$IP " || { echo "$D does not point to $IP yet"; continue; }
  N="-d $D"
  getent ahostsv4 www.$D | grep -q "^$IP " && N="$N -d www.$D"
  certbot certonly --webroot -w /home/ubuntu/acme --cert-name $D $N --non-interactive --agree-tos \
    --register-unsafely-without-email --deploy-hook /etc/letsencrypt/renewal-hooks/deploy/shbeeb-front.sh
done
[ $missing = 0 ] && systemctl disable --now shbeeb-get-cert.timer
exit 0
