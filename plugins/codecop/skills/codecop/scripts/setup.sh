#!/bin/sh
# Run only after the user approves a private uv installation.
set -eu
[ "${1:-}" = --yes ] || { echo "Approve setup first, then run with --yes." >&2; exit 2; }
plugin=$(cd "$(dirname "$0")/../../.." && pwd)
umask 077
bin="${HOME:?}/.codecop/plugin/bin"
version=0.13.17
case "$(uname -s)-$(uname -m)" in
  Darwin-arm64) target=aarch64-apple-darwin; digest=12d7e5283a4107716389940d8b7b9eff3e5e8152edf3cf51b26d3a7b6736b4ab ;;
  Darwin-x86_64) target=x86_64-apple-darwin; digest=eb37547e938896bcaa35fb0d7e52b41cb5f62cf4e41f5ea5cc676216e8ef25ff ;;
  Linux-aarch64) target=aarch64-unknown-linux-gnu; digest=2eefc2d3869caf3d37b709ac7c06b5edf41fedae286a0c0d98f62ee20f8980b4 ;;
  Linux-x86_64) target=x86_64-unknown-linux-gnu; digest=aed32e5d7f83da8d91dc5cd266791282eb2c4d0393ae825d26786d1cf72ac55c ;;
  *) echo "Unsupported platform. Install uv manually." >&2; exit 1 ;;
esac
mkdir -p "$bin"
tmp=$(mktemp -d "$bin/setup.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
curl -q -fsSL --proto '=https' --max-time 120 -o uv.tar.gz \
  "https://github.com/astral-sh/uv/releases/download/$version/uv-$target.tar.gz"
if command -v sha256sum >/dev/null; then
  printf '%s  uv.tar.gz\n' "$digest" | sha256sum -c -
else
  printf '%s  uv.tar.gz\n' "$digest" | shasum -a 256 -c -
fi
tar -xzf uv.tar.gz "uv-$target/uv" "uv-$target/uvx"
"uv-$target/uvx" --version
mv "uv-$target/uv" "$bin/uv"
mv "uv-$target/uvx" "$bin/uvx"
# Finish the slow first download outside the MCP client's startup deadline.
CODECOP_PLUGIN_UPDATE=1 sh "$plugin/bin/codecop" mcp --help </dev/null >/dev/null
echo "CodeCop is ready. Restart your agent."
