#!/bin/sh
# Run on GNS3 VM Dev after copying the release files under /opt/gns3-lab-panel.
set -eu
root=/opt/gns3-lab-panel
image=${1:-goose-device:0.3.2-live.2}
temporary=$(mktemp -d)
container=
cleanup() {
    if [ -n "$container" ]; then docker rm "$container" >/dev/null; fi
    rm -f "$temporary/goose-device"
    rmdir "$temporary"
}
trap cleanup EXIT

image_id=$(docker image inspect --format '{{.Id}}' "$image")
container=$(docker create --network none "$image_id")
docker cp "$container:/usr/local/bin/goose-device" "$temporary/goose-device"
install -d "$root/runtime"
install -m 0755 "$temporary/goose-device" "$root/runtime/goose-device-live.2"
install -m 0644 "$root/scripts/gns3-goose-autostart.service" /etc/systemd/system/gns3-goose-autostart.service
systemctl daemon-reload
systemctl enable gns3-goose-autostart
systemctl restart gns3-goose-autostart
printf 'GOOSE_AUTOSTART_IMAGE=%s\n' "$image_id"
