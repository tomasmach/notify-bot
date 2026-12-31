#!/bin/bash
# Builds the binaries into build/. Usage: ./build.sh [Darwin-arm64 | Linux-x86_64 ...]   (default: this machine)
set -euo pipefail
cd "$(dirname "$0")"
PATH="$HOME/.blood/bin:$PATH"
targets=("$@")
[ $# -gt 0 ] || targets=("$(uname -sm | tr ' ' -)")

version=$(find src package.blood package.lock notify-bot.py -type f ! -name version.blood | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256 | cut -c1-12)
mkdir -p build
printf 'namespace notify_bot\n\npub const VERSION: str = "%s"\n' "$version" >src/version.blood
echo "$version" >build/version

for target in "${targets[@]}"; do
    out="build/notify-bot-$target"
    if [ "$target" = "$(uname -sm | tr ' ' -)" ]; then
        blood build -o "$out"
    elif [ "$target" = Linux-x86_64 ]; then
        docker build -q -t notify-bot-linux service/linux-build >/dev/null
        docker run --rm -v "$PWD:/source:ro" -v "$PWD/build:/out" notify-bot-linux \
            sh -c "mkdir /work && cd /work && cp -R /source/src /source/package.blood /source/package.lock . && blood build --target linux-x64 -o /out/notify-bot-$target"
    else
        echo "cannot build for $target here" >&2
        exit 1
    fi
    echo "$out $version"
done
