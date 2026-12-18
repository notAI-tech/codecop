"""Stock distro tools for local tests. The installer never sees the checkout."""
from __future__ import annotations

import copy
import hashlib
import re
import subprocess

from . import depinstall, exec as isolated

# Use only the image's signed sources. Disable configured hooks and download
# archives into bounded scratch without ever installing or running a package.
_DEB = r"""
set -eu
cd /tmp
mkdir -p lists/partial archives/partial root
if test -f /etc/apt/sources.list.d/debian.sources; then
    sources=/etc/apt/sources.list.d/debian.sources
else
    sources=/etc/apt/sources.list.d/ubuntu.sources
fi
sed 's|http://|https://|g' "$sources" >stock.sources
export APT_CONFIG=/tmp/apt.conf
cat >apt.conf <<'EOF'
Dir::Etc::parts "-";
Dir::Etc::main "-";
Dir::Etc::sourcelist "/tmp/stock.sources";
Dir::Etc::sourceparts "-";
Dir::State::lists "/tmp/lists";
Dir::Cache "/tmp";
APT::Sandbox::User "root";
Acquire::GzipIndexes "true";
Dir::Cache::pkgcache "";
Dir::Cache::srcpkgcache "";
Acquire::Languages "none";
APT::Update::Error-Mode "any";
EOF
if ! test -s /etc/ssl/certs/ca-certificates.crt; then
    node -p 'require("node:tls").rootCertificates.join("\n")' >roots.pem
    echo 'Acquire::https::CaInfo "/tmp/roots.pem";' >>apt.conf
fi
apt-get update
fetch() { apt-get -y --no-install-recommends --no-upgrade --no-remove --download-only "$@" ; }
fetch --print-uris install "$@" >plan
awk '$2 ~ /\.deb$/ {n++; bytes+=$3} END {exit !(n>0 && n<=32 && bytes<=33554432)}' plan
fetch install "$@"
for file in archives/*.deb; do
    dpkg-deb -f "$file" Package >>packages
    dpkg-deb -f "$file" Installed-Size >>sizes
done
awk '!/^[0-9]+$/ {exit 1} {total+=$1} END {if(total>131072) exit 1}' sizes
for name do grep -Fxq "$name" packages || exit 1; done
for file in archives/*.deb; do dpkg-deb -x "$file" root; done
"""

_APK = r"""
set -eu
cd /tmp
mkdir root archives
apk --no-cache fetch --recursive --output /tmp/archives "$@"
test "$(du -sk archives | cut -f1)" -le 32768
test "$(ls archives | wc -l)" -le 32
apk --root /tmp/root --initdb --root-tmpfs=no --no-scripts --no-commit-hooks --no-network \
    --keys-dir /etc/apk/keys add /tmp/archives/*.apk
for name do grep -Fxq "P:$name" root/lib/apk/db/installed || exit 1; done
"""

_PUBLISH = r"""
test "$(du -sk root | cut -f1)" -le 131072
for name do
    file="root/usr/bin/$name"
    if ! test -f "$file"; then file="root/bin/$name"; fi
    test -f "$file" && test -x "$file" && ! test -L "$file" || exit 1
done
for dir in usr bin lib; do
    if test -d "root/$dir"; then cp -R "root/$dir" /cache/; fi
done
"""


def prepare(ex, lang: str, image_id: str, tools: list[str]) -> str:
    """Return a read-only fixture volume, or leave the original setup gap intact."""
    if (isolated._hosted() or not isolated.allows(ex.level, "function")
            or lang not in ("python", "node", "rust", "java", "go")
            or not isinstance(image_id, str) or not re.fullmatch(r"(?:sha256:)?[a-f0-9]{64}", image_id)
            or not isinstance(tools, list) or not 1 <= len(tools) <= 4
            or not all(isinstance(n, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,39}", n)
                       and not n.endswith("-") for n in tools)):
        return ""
    key = "image" if lang == "python" else lang + "_image"
    st = ex.st
    if (st[key] != isolated.DEFAULTS[key] or ex.runs >= st["max_runs"] or ex.seconds >= st["max_seconds"]
            or st["install_timeout_s"] <= 0 or st["install_max_mb"] <= 0):
        return ""
    names = sorted(set(tools))
    script = (_APK if lang == "go" else _DEB) + _PUBLISH
    digest = hashlib.sha256("\0".join([script, st[key], image_id, *names]).encode()).hexdigest()
    volume = "codecop-review-tools-" + digest[:32]
    # Keep the installer scratch cap independent of larger language package budgets.
    installer = copy.copy(ex)
    installer.st = dict(st, install_max_mb=min(st["install_max_mb"], 256),
                        install_timeout_s=min(st["install_timeout_s"], st["max_seconds"] - ex.seconds, 120))
    try:
        rc, _, oom = depinstall.install(installer, volume, st[key], ["sh", "-c", script, "tools", *names],
                                       {}, "review-tools")
    except (ValueError, OSError, subprocess.SubprocessError):
        return ""
    return volume if rc == 0 and not oom else ""
