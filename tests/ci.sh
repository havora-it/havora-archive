#!/bin/sh
# Lint, Tests, Paketbau und Installationstest in Debian (als root, verändert
# das System: nur in einem Wegwerf-Container). Aufruf aus
# tests/run-in-container.sh (podman) oder direkt im CI-Container.
# $1: Quellverzeichnis (Standard: dieses Repo)
set -eu
src=$(cd "${1:-$(dirname "$0")/..}" && pwd)
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends \
	build-essential shellcheck pyflakes3 gitleaks python3-pytest python3-jinja2 python3-jsonschema \
	python3-yaml debhelper devscripts lintian fakeroot php-cli systemd >/dev/null
cp -a "$src" /build && cd /build
sh tests/lint.sh
# PHP-Syntax der gerenderten config-site.php (php -l)
python3 - <<'PY'
import sys
sys.path.insert(0, "tests")
import test_module
open("/tmp/config-site.php", "w").write(test_module.render("config-site.php.j2"))
PY
php -l /tmp/config-site.php
# havora.safefs aus havora-core (>= 0.79.0) für die Tests: Klon von
# freehold-core (HAVORA_CORE_SRC; der Workflow klont main, lokal
# tests/run-in-container.sh mit HAVORA_CORE_SRC)
PYTHONPATH="${HAVORA_CORE_SRC:?HAVORA_CORE_SRC fehlt: Klon von freehold-core (havora.safefs)}" \
	python3 -m pytest -q -p no:cacheprovider tests
dpkg-buildpackage -us -uc -b >/dev/null
lintian --fail-on error,warning ../havora-archive_*.deb
# Platzhalter für havora-core, havora-host, havora-identity, havora-mariadb, havora-proxy
# (eigene Repos) und podman (der Installationstest startet keinen
# Container). Version ist die Mindestversion aus debian/control
for p in havora-core havora-host havora-identity havora-mariadb havora-proxy podman; do
	v=$(sed -n "s/.*$p (>= \([^)]*\)).*/\1/p" debian/control | head -n1)
	mkdir -p /tmp/$p/DEBIAN
	printf "Package: %s\nVersion: %s\nArchitecture: all\nMaintainer: Test <test@example.org>\nDescription: Platzhalter\n" $p "${v:-0.0.0}" > /tmp/$p/DEBIAN/control
	dpkg-deb -b /tmp/$p /tmp/$p.deb >/dev/null
done
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y /tmp/havora-core.deb /tmp/havora-host.deb \
	/tmp/havora-identity.deb /tmp/havora-mariadb.deb /tmp/havora-proxy.deb /tmp/podman.deb >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y ../havora-archive_*.deb >/dev/null
m=/usr/share/havora/modules/archive
for f in module.yaml schema.json bin/status bin/retention bin/purge container/piler-start container/port-free container/schema container/journal.py \
	quadlet/havora-archive.pod quadlet/havora-archive-piler.container quadlet/havora-archive-schema.container quadlet/havora-archive-journal.container \
	templates/piler.conf.j2 templates/config-site.php.j2 templates/archive.nft.j2; do
	test -f "$m/$f"
done
test -x $m/bin/status && test -x $m/bin/retention && test -x $m/bin/purge && test -x $m/container/piler-start && test -x $m/container/port-free && test -x $m/container/journal.py && test -x $m/container/schema
test -x /usr/sbin/havora-archive
u=/usr/lib/systemd/system
systemd-analyze verify $u/havora-archive-setup.service $u/havora-archive-setup.timer \
	$u/havora-archive-setup-refresh.service $u/havora-archive-verify.service $u/havora-archive-verify.timer \
	$u/havora-archive-rundir.service
# Verzeichnis des WebUI-Sockets (ab 0.6.0): tmpfiles-Zeile ohne Syntaxfehler
test -f /usr/lib/tmpfiles.d/havora-archive.conf
grep -qx 'd /run/havora-proxy/archive 0750 hv-archive hv-proxy -' /usr/lib/tmpfiles.d/havora-archive.conf
# havora.safefs aus dem Klon von freehold-core (havora-core ist hier ein Platzhalter)
HAVORA_CORE_LIB="$HAVORA_CORE_SRC" havora-archive --help >/dev/null
echo "Installationstest OK"
