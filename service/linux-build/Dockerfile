# Cross-compiles for Linux x86-64 on an arm64 or x86-64 host.
FROM debian:12
RUN dpkg --add-architecture amd64 \
    && apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends clang-16 lld-16 libc6-dev:amd64 libgcc-12-dev:amd64 curl ca-certificates git >/dev/null
RUN curl -fsSL https://raw.githubusercontent.com/anomalyco/blood/v0.0.28/tools/install/install.sh -o /tmp/install.sh \
    && sh /tmp/install.sh --version 0.0.28 \
    && /root/.blood/bin/blood --version | grep -q '^blood 0\.0\.28 '
RUN printf '#!/bin/sh\nexec /usr/bin/clang-16 --target=x86_64-linux-gnu -fuse-ld=lld-16 -Wno-unused-command-line-argument "$@"\n' > /usr/local/bin/x86_64-linux-gnu-clang \
    && chmod +x /usr/local/bin/x86_64-linux-gnu-clang
ENV PATH=/root/.blood/bin:$PATH BLOOD_CC=/usr/local/bin/x86_64-linux-gnu-clang
