#!/bin/sh
set -eu
image=${1:-goose-device:0.3.2-live.2}
for profile in base multipub; do
 for device in uso-01 uso-02 kc-01; do
  docker run --rm --network none --entrypoint /usr/local/bin/goose-device "$image" --check-config "/opt/goose-device/generated/$profile/$device.json"
 done
done
