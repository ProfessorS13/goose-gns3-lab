# Compile the project's pinned libIEC61850 and the device on the destination.
FROM debian:bookworm-slim@sha256:311f7a192fd9a92b165a86b32fa3aae9005b11849bfb1db2d4fd784559ee464f AS build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential git ca-certificates pkg-config libjson-c-dev && rm -rf /var/lib/apt/lists/*
COPY deps/ /opt/deps/
RUN git init /opt/libiec61850 && cd /opt/libiec61850 && git remote add origin https://github.com/mz-automation/libiec61850.git && git fetch --depth 1 origin "$(cat /opt/deps/libiec61850.commit)" && git checkout --detach FETCH_HEAD && test "$(git rev-parse HEAD)" = "$(cat /opt/deps/libiec61850.commit)" && git apply /opt/deps/libiec61850-linux-goose-rt.patch && make -j2
WORKDIR /opt/libiec61850/examples/goose_device
COPY src/device/ ./
COPY docker/Makefile.device ./Makefile
RUN make

FROM debian:bookworm-slim@sha256:311f7a192fd9a92b165a86b32fa3aae9005b11849bfb1db2d4fd784559ee464f
RUN apt-get update && apt-get install -y --no-install-recommends libjson-c5 iproute2 iputils-ping python3 util-linux tcpdump && rm -rf /var/lib/apt/lists/*
COPY --from=build /opt/libiec61850/examples/goose_device/goose-device /usr/local/bin/goose-device
WORKDIR /opt/goose-device
COPY generated/ ./generated/
COPY scripts/ /usr/local/bin/
RUN chmod 0755 /usr/local/bin/run-device /usr/local/bin/runtime-* && goose-device --check-config generated/base/kc-01.json && test -x /bin/bash && test -x /bin/sleep && command -v ip && command -v tc && command -v flock && command -v taskset && command -v python3
ENV GOOSE_LOG_DIR=/opt/goose-device/artifacts/logs
CMD ["/bin/bash"]
