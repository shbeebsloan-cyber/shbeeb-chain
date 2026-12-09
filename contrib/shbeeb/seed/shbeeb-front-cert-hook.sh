#!/bin/sh
# Installs a new or renewed certificate (sloanshbeeb.com / shbeebcoin.com) for shbeeb-front and restarts it.
set -e
L=${RENEWED_LINEAGE:?}
D=$(basename "$L")
install -d -o ubuntu -g ubuntu -m 700 /home/ubuntu/tls/sites/$D
install -o ubuntu -g ubuntu -m 644 $L/fullchain.pem /home/ubuntu/tls/sites/$D/fullchain.pem
install -o ubuntu -g ubuntu -m 600 $L/privkey.pem /home/ubuntu/tls/sites/$D/privkey.pem
systemctl restart shbeeb-front
