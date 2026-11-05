#!/bin/sh
# Eingabe für tests/vm/run-e2e.sh zusammenstellen (lokal, mit podman):
# havora-archive aus diesem Repo und havora-mail (Journal-Milter) aus
# MAIL_SRC bauen (debian:trixie); alle anderen Pakete kommen auf dem
# Testserver aus havora-testing (apt). Dazu die Testdateien.
#
# Aufruf: eingabe.sh <arbeitsbereich> <ziel>
#   <arbeitsbereich>: Verzeichnis mit freehold-proxy, freehold-identity,
#     freehold-crowdsec, freehold-mail und freehold-vm (Git-Repos);
#     Testdateien je REF (Standard origin/main)
#   MAIL_SRC: Verzeichnis von freehold-mail für das Paket (Standard: das aus
#     dem Arbeitsbereich im aktuellen Stand), bis der Journal-Milter auf main ist
#   CORE_SRC: Verzeichnis von freehold-core, dessen havora-core/-host statt
#     der aus havora-testing installiert werden (z. B. sockets vor 0.29.0)
set -eu
ws=$(cd "$1" && pwd)
mkdir -p "$2"
out=$(cd "$2" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
ref=${REF:-origin/main}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
rm -f "$out"/*.deb

build() {
	mkdir -p "$work/$1"
	podman run --rm -v "$2:/src:ro,Z" -v "$work/$1:/out:Z" docker.io/library/debian:trixie sh -c '
		set -e
		apt-get update -qq >/dev/null
		DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends build-essential debhelper fakeroot dh-python python3 python3-jinja2 python3-jsonschema python3-yaml >/dev/null
		cp -a /src /b && cd /b && dpkg-buildpackage -us -uc -b >/tmp/bau.log 2>&1 || { tail -20 /tmp/bau.log; exit 1; }; cp ../*.deb /out/'
	cp "$work/$1"/*.deb "$out/"
}
build archive "$repo"
build mail "${MAIL_SRC:-$ws/freehold-mail}"
if [ -n "${CORE_SRC:-}" ]; then
	build core "$CORE_SRC"
fi

take() {
	git -C "$ws/freehold-$1" show "$ref:$2" >"$out/${3:-$(basename "$2")}"
}
take proxy tests/vm/checks.sh checks.sh
take proxy tests/vm/backend.py
take identity tests/vm/identity-e2e.py
take identity tests/vm/smtp-sink.py
take crowdsec upstream/apt-source.sh crowdsec-apt-source.sh
take crowdsec share/keyrings/havora-thirdparty.asc
take mail tests/vm/mail-e2e.py
take vm proxmox/sut-prepare.sh
take vm proxmox/bashclub-os-sut.sh
take vm proxmox/full/quelle.sh
for r in proxy identity crowdsec mail vm; do
	echo "freehold-$r $(git -C "$ws/freehold-$r" rev-parse --short "$ref") (Testdateien)" >>"$out/staende.txt"
done
echo "freehold-archive $(git -C "$repo" rev-parse --short HEAD 2>/dev/null || echo Arbeitsstand) (Paket)" >>"$out/staende.txt"
cp "$here/havora.yaml" "$here/archive-e2e.py" "$here/images.sh" "$repo/tests/milter_client.py" "$out/"
ls "$out"
