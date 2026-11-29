FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends build-essential git ca-certificates pkg-config libjson-c-dev iproute2 iputils-ping tcpdump python3 python3-venv && rm -rf /var/lib/apt/lists/*
COPY deps/libiec61850.commit /opt/libiec61850.commit
COPY deps/libiec61850-linux-goose-rt.patch /opt/libiec61850-linux-goose-rt.patch
RUN git init /opt/libiec61850 && cd /opt/libiec61850 && git remote add origin https://github.com/mz-automation/libiec61850.git && git fetch --depth 1 origin "$(cat /opt/libiec61850.commit)" && git checkout --detach FETCH_HEAD && test "$(git rev-parse HEAD)" = "$(cat /opt/libiec61850.commit)" && git apply /opt/libiec61850-linux-goose-rt.patch && make -j2
COPY requirements.txt /opt/requirements.txt
RUN python3 -m venv /opt/venv && /opt/venv/bin/python -m pip install --no-cache-dir -r /opt/requirements.txt
ENV PATH="/opt/venv/bin:${PATH}"
WORKDIR /opt/libiec61850/examples/goose_device
COPY src/device/ ./
COPY docker/Makefile.device ./Makefile
RUN make && cp goose-device /usr/local/bin/goose-device
ENV GOOSE_LOG_DIR=/opt/goose-device/artifacts/logs
WORKDIR /opt/goose-device
COPY . ./
RUN python -m unittest discover -s tests -v && python tools/verify_generated.py configs/project.json generated/base && python tools/verify_generated.py configs/project-multipub.json generated/multipub && cc -std=c11 -Wall -Wextra -Werror -Isrc/device tests/test_timers.c -o /tmp/test-timers && /tmp/test-timers && goose-device --check-config generated/base/uso-01.json && goose-device --check-config generated/base/uso-02.json && goose-device --check-config generated/base/kc-01.json && goose-device --check-config generated/multipub/uso-01.json && goose-device --check-config generated/multipub/uso-02.json && goose-device --check-config generated/multipub/kc-01.json
RUN cp scripts/run-device scripts/runtime-* /usr/local/bin/ && chmod 0755 /usr/local/bin/run-device /usr/local/bin/runtime-*
LABEL org.opencontainers.image.version="0.3.2-live.2" org.opencontainers.image.description="Unified GOOSE lab device with local DataSet control"
CMD ["/bin/bash"]
