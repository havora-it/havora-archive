#!/bin/sh
# Befehle für die Gegenseite werden bewusst lokal zusammengesetzt
# shellcheck disable=SC2029,SC2086
# E2E havora-archive auf dem Proxmox der Sandbox (als root dort): frische VM
# mit bashclub OS aus der ISO, Minimalausstattung (core/host, firewall,
# crowdsec, identity, proxy, vault, antivirus, mariadb) aus havora-testing
# (apt über den apt-Cache), dazu havora-mail und havora-archive (und
# havora-core, falls in <eingabe>) aus <eingabe>. Images aus der
# Test-Registry (signiert; IMAGES=override: archiv-e2e/…, images.sh).
#
# Geprüft: Einrichtung in einem apply, Container healthy, Schutz der
# Datenbank; Mail eingehend (25), ausgehend, intern (587, 465, Webmailer per
# JMAP) und mit Bcc im Archiv samt
# Envelope-Empfängern, intern Byte für Byte; Systemmails der Module
# (havora-smtp-<modul>) nur mit archive.system_mail; Nutzer sieht nur seine Mails,
# Prüfer alle (über Caddy und Authelia mit 2FA, Bcc nur für Prüfer
# sichtbar); keine lokale Anmeldung, gefälschter Remote-User wirkungslos,
# Ports nur für die vorgesehenen Dienstnutzer; Löschen vor Ablauf nicht
# möglich (piler, WebUI, pilerpurge, Frist verkürzen); Integritätsprüfung
# erkennt ein geändertes Bit; Kennzahlen (stats); Export (Z3); Spool bei ausgefallenem piler
# und bei hängendem piler (Freezer: Einlieferung über 587 unter 15 s, Zeitbudget der Brücke;
# Folgemails ohne Wartezeit dank Kurzschluss),
# Socket-Aktivierung (Neustart der Brücke ohne 451), 451 und CRIT ohne
# Socket, danach WARN (Milter-Fehler bei Stalwart); purge verweigert
# (Aufbewahrungspflicht); fehlender Journal-Milter: CRIT, havora apply stellt
# ihn wieder her (Ist-Abgleich), Quittung (havora archive ack) gilt nur für
# die bekannten Fehlfälle; Wiederherstellung aus einem Snapshot (archive*
# und mariadb/data auf denselben Snapshot, verify OK); sichtbarer Name
# archiv.<domain> (domain.hostnames.archive); Neustart. Danach VM löschen
# (--keep: behalten).
#
# Aufruf: run-e2e.sh <eingabe> [--keep]
# <eingabe>: aus tests/vm/eingabe.sh
# VMID, IP, MAC, PORT: Test-VM (Standard 9280, 10.91.0.180) und Port des
#   Antwortdatei-Servers
# IMAGES=override: Images aus registry.havora-it.de/archiv-e2e/… (vor der
#   Veröffentlichung durch freehold-images)
# HAVORA_APT, APT_PROXY: Quelle der übrigen Havora-Pakete (havora-testing)
# SKIP_SETUP=1: VM aus einem früheren Lauf (--keep) weiterverwenden, nur die
#   Pakete aus <eingabe> neu installieren (Fehlersuche)
set -u
input=$(cd "$1" && pwd)
keep=${2:-}
vmid=${VMID:-9280}
ip=${IP:-10.91.0.180}
mac=${MAC:-52:54:00:91:01:80}
infra=10.91.0.20
domain=e2e.example.org
havora_apt=${HAVORA_APT:-http://192.168.221.6:8080/pulp/content/havora/testing}
apt_proxy=${APT_PROXY:-http://10.91.0.20:3142}
packages="havora-host havora-firewall havora-crowdsec havora-identity havora-proxy havora-vault havora-antivirus havora-mariadb"
failed=0
out=/tmp/e2e-archive-$vmid
ssh_opts="-o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5"
sut() { timeout 3600 ssh $ssh_opts "root@$ip" "cd /; $*"; }
infra() { timeout 300 ssh $ssh_opts "debian@$infra" "$@"; }
check() {
	name=$1
	shift
	if "$@" >"$out-check.txt" 2>&1; then
		echo "OK     $name"
		grep '^OK ' "$out-check.txt" | sed 's/^OK /       /'
	else
		echo "FEHLER $name"
		sed 's/^/       /' "$out-check.txt" | tail -15
		failed=$((failed + 1))
	fi
}
wait_sut() {
	sleep 15
	for _ in $(seq 60); do sut true 2>/dev/null && return 0; sleep 5; done
	return 1
}
# Plan leer (auf dem Testserver, in sut "…"): sonst den Plan ohne Warnungen
# und Hinweise ausgeben (grep -q verschluckte ihn bisher)
plan_empty="{ havora apply -n >/tmp/plan-n.txt 2>&1; grep -qx 'Keine Änderungen.' /tmp/plan-n.txt || { grep -v '^WARNUNG \\|^HINWEIS ' /tmp/plan-n.txt; false; }; }"
pc() { sut "E2E_DOMAIN=$domain bash /root/e2e/checks.sh $*"; }
ae() { sut "python3 /root/archive-e2e.py $*"; }
ext() { sut "ip netns exec extern env MAIL_ADDR=192.0.2.1 python3 /root/archive-e2e.py $*"; }
id_e2e() { sut "python3 /root/identity-e2e.py $*"; }
me() { sut "MAIL_ADDR=127.0.0.1 python3 /root/mail-e2e.py $*"; }
healthy() {
	sut "havora status --json" | python3 -c '
import json, sys
for c in json.load(sys.stdin)["containers"]:
    if c["service"] == sys.argv[1] and not c["oneshot"]:
        print(c["component"], c["active_state"], c["health"], c["image"])' "$1" >"$out-containers.txt" || return 1
	cat "$out-containers.txt"
	for c in $2; do
		grep -q "^$c active healthy " "$out-containers.txt" || return 1
	done
	[ "$(wc -l <"$out-containers.txt")" -eq "$(echo $2 | wc -w)" ]
}
healthy_wait() {
	for _ in $(seq 60); do healthy "$@" >/dev/null 2>&1 && break; sleep 10; done
	healthy "$@"
}
# Nach dem Ausfalltest zählt Archiv Journal 15 min lang die Milter-Fehler
# von Stalwart (WARN); das ist gewollt und hier erlaubt. $1: weitere
# erlaubte Zeile (Muster), z. B. CRIT für die Mail nach dem Snapshot
status_ok() {
	sut "/usr/lib/check_mk_agent/local/havora" | grep '"Havora Archiv' | tee /dev/stderr >"$out-status.txt"
	[ "$(wc -l <"$out-status.txt")" -eq 4 ] && ! grep -E '^[123] ' "$out-status.txt" | grep -v '^1 "Havora Archiv Journal" .*Milter-Fehler im Log von Stalwart' | grep -qv "${1:-^$}"
}

if [ -z "${SKIP_SETUP:-}" ]; then
	echo "== VM $vmid ($ip) mit bashclub OS aus der ISO (12 GB RAM)"
	MEMORY=12288 DISK=30 PORT=${PORT:-8180} sh "$input/bashclub-os-sut.sh" "$vmid" "$ip" "$mac" || { echo "Installation gescheitert"; exit 1; }
	wait_sut || { echo "Testserver nicht erreichbar"; exit 1; }

	thp=$(infra "sudo tang-show-keys" | head -1)
	disk=$(sut "ls /dev/disk/by-id/ | grep -m1 'drive-scsi1$'")
	sut "mkdir -p /root/e2e"
	scp $ssh_opts -q "$input"/* "root@$ip:/root/e2e/"
	sut "cd /root/e2e && cp crowdsec-apt-source.sh havora-thirdparty.asc identity-e2e.py smtp-sink.py mail-e2e.py archive-e2e.py milter_client.py /root/"
	sut "cat /root/e2e/staende.txt" | sed 's/^/       Stand: /'
	check "Installer-Ersatz (rpool/hv, Tang, Test-Registry)" sut "sh /root/e2e/sut-prepare.sh /dev/disk/by-id/$disk http://$infra $thp $infra"
	check "Paketquellen: havora-testing ($havora_apt)" sut "APT_PROXY=$apt_proxy sh /root/e2e/quelle.sh $havora_apt"
	check "Testnetz: Pebble, Knot, Namespace extern" pc testnetz
	sut "systemctl stop e2e-backend.service" 2>/dev/null
	sut "printf 'smtp_password: e2e-platzhalter-smtp\n' >>/root/secrets.yaml && sed 's/__TANG_THP__/$thp/' /root/e2e/havora.yaml >/root/havora.yaml"
	check "Antwortdatei mit Wurzel der ACME-CA" pc antwortdatei
	check "Pakete: Minimalausstattung aus havora-testing, havora-mail und havora-archive aus der Eingabe" sut "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y $packages \$(ls /root/e2e/havora-core_*.deb /root/e2e/havora-host_*.deb 2>/dev/null) /root/e2e/havora-mail_*.deb /root/e2e/havora-archive_*.deb"
	sut "dpkg-query -W 'havora-*'" | sed 's/^/       Stand: /'
	check "Images des Archivs (${IMAGES:-freehold-images})" sut "sh /root/e2e/images.sh ${IMAGES:-}"
else
	echo "== VM $vmid aus einem früheren Lauf: nur havora-mail und havora-archive aus der Eingabe neu"
	scp $ssh_opts -q "$input"/* "root@$ip:/root/e2e/"
	sut "cd /root/e2e && cp archive-e2e.py milter_client.py /root/"
	check "Pakete aus der Eingabe" sut "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y --reinstall \$(ls /root/e2e/havora-core_*.deb /root/e2e/havora-host_*.deb 2>/dev/null) /root/e2e/havora-mail_*.deb /root/e2e/havora-archive_*.deb"
fi
[ "$failed" -eq 0 ] || { echo "== Abbruch: Aufbau gescheitert ($failed Fehler)"; exit 1; }

echo "== Einrichtung"
check "havora validate" sut "havora validate"
check "havora apply" sut "havora apply >/tmp/apply.txt 2>&1 || { grep -v -e '^  ' -e WARNUNG /tmp/apply.txt | tail -40; exit 1; }"
check "Idempotenz: apply -n leer" sut "$plan_empty"
check "havora-mail intake: Zählung der angenommenen Mails beginnt" sut "havora-mail intake"
check "Archiv: Pod mit piler, Manticore, Journal-Brücke healthy" healthy_wait archive "index piler journal"
check "MariaDB (havora-mariadb) healthy" healthy_wait mariadb "mariadb"
check "Mail healthy" healthy mail "stalwart bulwark sso clamav"
check "Datasets (index 16K, export 1M ohne Snapshots, kein archive/db), Konfiguration 0600, Quadlets ohne Secrets" sut "zfs get -H -o value recordsize rpool/hv/archive/index | grep -qx 16K && zfs get -H -o value recordsize rpool/hv/archive/export | grep -qx 1M && zfs get -H -o value com.sun:auto-snapshot rpool/hv/archive/export | grep -qx false && ! zfs list rpool/hv/archive/db >/dev/null 2>&1 && test \"\$(stat -c '%a %U' /srv/hv/archive/conf/piler.conf)\" = '600 hv-archive' && test \"\$(stat -c '%a %U' /srv/hv/archive/schema/schema.env)\" = '600 hv-archive' && ! test -e /etc/havora/archive-db.env && ! grep -rqF \"\$(sed -n 's/^MYSQL_PASSWORD=//p' /srv/hv/archive/schema/schema.env)\" /etc/containers/systemd/ /srv/hv/archive/conf /srv/hv/archive/etc"
check "Ports: 7358 nur 127.0.0.1, kein 18090 (WebUI nur Unix-Socket), piler-smtp nicht auf dem Host" sut "ss -Htln | awk '{print \$4}' >/tmp/ports.txt; test \"\$(grep -E ':(18090|7358)\$' /tmp/ports.txt | sort -u | tr '\\n' ' ')\" = '127.0.0.1:7358 ' && ! grep -qE ':(25|12525)\$' /tmp/ports.txt"
check "Schema-Container: Schema und Trigger vor piler (Eigentümer), piler mit Laufzeitkonto" sut "test \"\$(systemctl --user -M hv-archive@ show -P Result havora-archive-schema.service)\" = success && test \"\$(systemctl --user -M hv-archive@ show -P ExecMainStartTimestampMonotonic havora-archive-schema.service)\" != 0 && grep -qx 'mysqluser=piler_runtime' /srv/hv/archive/conf/piler.conf"
check "setup: CA des DC, AD-Gruppen (gekennzeichnet), Trigger, lokale Konten gesperrt" sut "havora-archive setup --strict --timeout 1200 && havora-archive info | tee /dev/stderr | python3 -c 'import json,sys; d=json.load(sys.stdin); assert len(d[\"triggers\"]) == 5 and d[\"local_accounts_open\"] == 0 and not d[\"purge_enabled\"]' && samba-tool group show havora-archive-auditors --attributes=adminDescription | grep -qx 'adminDescription: havora-archive' && test -s /srv/hv/archive/tls/dc-ca.pem"
check "Stalwart: Journal-Milter 127.0.0.1:7358 eingetragen" sut "/usr/share/havora/modules/mail/bin/stalwart-config --env-file /srv/hv/mail/stalwart.env get MtaMilter | tee /dev/stderr | grep -q '\"port\": 7358'"
check "Zertifikat *.$domain von der ACME-CA" pc zertifikat
check "Wurzel der Test-CA im Host, certsync" sut "cp /root/e2e-acme-root.pem /usr/local/share/ca-certificates/e2e-acme.crt && update-ca-certificates >/dev/null && havora-mail certsync && systemctl --user -M hv-mail@ restart havora-mail-bulwark.service && systemctl --user -M hv-identity@ restart havora-identity-authelia.service"
sut "systemd-run --unit=e2e-smtp-sink python3 /root/smtp-sink.py 10.77.0.1 1025 /root/smtp-sink" >/dev/null 2>&1

echo "== Nutzer"
check "AD-Nutzer e2e-anna, e2e-bert" id_e2e users
check "AD-Nutzer e2e-carl (Bcc-Empfänger), e2e-anna in havora-archive-auditors" sut "samba-tool user add e2e-carl --random-password --mail-address=e2e-carl@$domain >/dev/null && samba-tool group addmembers havora-archive-auditors e2e-anna"
check "Geräte-Passwörter e2e-anna, e2e-bert" sh -c "ssh $ssh_opts root@$ip 'MAIL_ADDR=127.0.0.1 python3 /root/mail-e2e.py device e2e-anna' && ssh $ssh_opts root@$ip 'MAIL_ADDR=127.0.0.1 python3 /root/mail-e2e.py device e2e-bert'"
check "TOTP e2e-anna (Prüferin) und e2e-bert" sh -c "ssh $ssh_opts root@$ip 'python3 /root/identity-e2e.py totp' && ssh $ssh_opts root@$ip 'python3 /root/identity-e2e.py totp-bert'"

echo "== Mails ins Archiv"
# Testnetz absichern (Lauf 2026-11-15: Namespace extern und Wurzel der
# ACME-CA fehlten hier, nicht reproduzierbar): fehlt etwas, neu anlegen
check "Testnetz vor den Mails: Namespace extern, Wurzel der ACME-CA" sut "uptime; ip netns list | grep -q '^extern' || E2E_DOMAIN=$domain bash /root/e2e/checks.sh externnetz; grep -q 'BEGIN CERTIFICATE' /root/e2e-acme-root.pem || curl -sk https://127.0.0.1:15000/roots/0 >/root/e2e-acme-root.pem; grep -q 'BEGIN CERTIFICATE' /root/e2e-acme-root.pem && ip netns list | grep -q '^extern'"
check "Senden: intern, nach außen, mit Bcc (587, e2e-anna)" ae send
check "Senden: eingehend über 25 von außen (Namespace extern)" ext send-inbound
check "Senden: 465 (TLS) und Webmailer (JMAP-EmailSubmission) an e2e-bert" ae send-paths
check "Senden: Systemmails der Module (havora-smtp-identity, havora-smtp-vault über 4587)" ae send-system
check "Alle Nutzermails im Archiv (587, 465, Webmailer, 25)" ae wait
check "Systemmails nur mit archive.system_mail im Archiv (ADR 0028)" ae system-check
check "Envelope-Empfänger (auch Bcc) im Archiv" ae envelope
check "havora-archive stats: plausible Zahlen, keine Adressen oder Betreffs" ae stats
check "Interne Mail Byte für Byte unverändert" ae unchanged intern
check "Ausgehende Mail beim Test-SMTP angekommen (Archiv hält nichts auf)" sut "timeout 120 sh -c 'until grep -rlq archiv-aussen /root/smtp-sink; do sleep 5; done'"

echo "== Zugriff"
check "e2e-bert (Nutzer, Caddy + Authelia 2FA): eigene Mails, nicht die von anna nach außen" ae web e2e-bert intern,bcc,eingang,submissions,webmail aussen
check "e2e-anna (Prüferin, Caddy + Authelia 2FA): alle" ae web e2e-anna intern,aussen,bcc,eingang,submissions,webmail
check "e2e-carl (nur Bcc-Empfänger, Remote-User direkt): nur die Bcc-Mail" ae web e2e-carl bcc intern,aussen,eingang direct
check "Prüferin: Mail mit Envelope (Bcc)" ae headers e2e-anna bcc envelope
check "Nutzer: Mail ohne Envelope und Bcc" ae headers e2e-bert bcc no-envelope
check "Nutzer: fremde Mail per ID verweigert" ae headers e2e-bert aussen denied
check "Keine lokale Anmeldung (admin/pilerrocks)" ae local-login
check "Gefälschter Remote-User über Caddy wirkungslos" ae forged-remote-user
check "WebUI-Socket nur für hv-proxy, 127.0.0.1:7358 nur für hv-mail (nftables)" ae ports

echo "== Unveränderbarkeit und Aufbewahrung"
check "Löschen vor Ablauf: piler, Frist verkürzen, pilerpurge" ae delete-denied
check "Löschen im WebUI (Prüferin) wirkungslos" ae webui-delete e2e-anna
check "Laufzeitkonto: Rechte, Statistik, pilerstats, Indexer, Purge-Lauf ohne Rechtefehler" ae runtime-rights
check "Integrität: geändertes Bit erkannt, danach wieder OK" ae tamper
check "Export für die Betriebsprüfung (Z3)" ae export
check "purge verweigert (Aufbewahrungspflicht, retention.check)" ae retention
check "Legal Hold: anlegen und anzeigen" sut "havora-archive legal-hold add e2e-bert@$domain && havora-archive legal-hold list | grep -qx e2e-bert@$domain"
check "Frist 11 Jahre: apply, Schema-Container erneuert Trigger, Frist der Mails angehoben" sut "sed -i 's/^  retention_years: 10\$/  retention_years: 11/' /var/lib/havora/havora.yaml && havora apply >/tmp/apply-frist.txt 2>&1 && python3 /root/archive-e2e.py retention-change 11 && $plan_empty"

echo "== Ausfälle"
check "piler gestoppt: Spool, WARN, Nachlieferung" ae spool
check "piler angehalten: Einlieferung 587 unter 15 s, Folgemails ohne Wartezeit (Kurzschluss), Spool, nach dem Fortsetzen im Archiv" ae piler-hang
check "Socket-Aktivierung: Brücke gestoppt bzw. im Neustart, Stalwart nimmt an" ae journal-restart
check "Socket und Brücke gestoppt: Stalwart 451, CRIT; danach WARN (Milter-Fehler)" ae journal-down
check "Angenommen gegen übergeben: Archiv OK (alle angenommenen Mails übergeben), Mail Eingang OK" ae intake-ok
check "Status: Archiv, Journal, Integrität, Aufbewahrung OK" status_ok
check "Idempotenz nach den Prüfungen: apply -n leer" sut "$plan_empty"
sut "echo MESSUNG Speicher: piler \$(systemctl --user -M hv-archive@ show -P MemoryCurrent havora-archive-piler.service), MariaDB gesamt \$(systemctl --user -M hv-mariadb@ show -P MemoryCurrent havora-mariadb.service), Manticore \$(systemctl --user -M hv-archive@ show -P MemoryCurrent havora-archive-index.service), Brücke \$(systemctl --user -M hv-archive@ show -P MemoryCurrent havora-archive-journal.service) Byte" | sed 's/^/       /'

echo "== Wiederherstellung aus einem Snapshot"
check "Snapshot rpool/hv (rekursiv, atomar)" ae snapshot
check "Mail nach dem Snapshot im Archiv" sh -c "ssh $ssh_opts root@$ip 'MAIL_ADDR=127.0.0.1 python3 /root/archive-e2e.py send-one restore e2e-anna e2e-bert@$domain' && ssh $ssh_opts root@$ip 'python3 /root/archive-e2e.py wait restore'"
check "Mail-Datei gelöscht, archive* und mariadb/data zurück auf den Snapshot, Stand und verify OK" ae restore
check "Archiv nach der Wiederherstellung healthy" healthy_wait archive "index piler journal"
check "Prüferin nach der Wiederherstellung über Caddy und Authelia" ae web e2e-anna intern,aussen,bcc,eingang
check "apply -n nach der Wiederherstellung leer" sut "$plan_empty"
check "Nach der Wiederherstellung: Mail nach dem Snapshot fehlt im Archiv, Archiv CRIT" ae intake-missing 1

echo "== Neustart"
sut "systemctl reboot" 2>/dev/null
check "Testserver wieder erreichbar" wait_sut
# Namespaces extern und lan sind nach dem Neustart weg; ohne sie fehlen
# 192.0.2.1 bzw. 192.168.77.1 und das Caddyfile änderte sich (apply -n
# nicht leer)
check "Testnetz nach dem Neustart: Namespaces extern und lan" sh -c "ssh $ssh_opts root@$ip 'E2E_DOMAIN=$domain bash /root/e2e/checks.sh externnetz' && ssh $ssh_opts root@$ip 'E2E_DOMAIN=$domain bash /root/e2e/checks.sh lannetz'"
check "rpool/hv entsperrt" sut "timeout 120 sh -c 'until test \$(zfs get -H -o value keystatus rpool/hv) = available; do sleep 3; done'"
check "Archiv nach Neustart healthy" healthy_wait archive "index piler journal"
check "Mail nach Neustart healthy" healthy_wait mail "stalwart bulwark sso clamav"
check "Archiv nach Neustart vollständig, Integrität OK" sh -c "ssh $ssh_opts root@$ip 'python3 /root/archive-e2e.py count' && ssh $ssh_opts root@$ip 'havora-archive verify'"
check "Neue Mail nach Neustart im Archiv" sh -c "ssh $ssh_opts root@$ip 'MAIL_ADDR=127.0.0.1 python3 /root/archive-e2e.py send-one neustart e2e-anna e2e-bert@$domain' && ssh $ssh_opts root@$ip 'python3 /root/archive-e2e.py wait neustart'"
check "Prüferin nach Neustart über Caddy und Authelia" ae web e2e-anna intern,aussen,bcc,eingang,neustart
check "Status nach Neustart OK bis auf die Mail nach dem Snapshot (setup ausstehend erst nach 30 min eine Warnung)" status_ok '^2 "Havora Archiv" .*1 von [0-9]* Mails, die Stalwart'
check "apply -n nach Neustart leer" sut "$plan_empty"

echo "== Milter fehlt in Stalwart"
check "Journal-Milter entfernt: Mail angenommen, nicht bei der Brücke" ae milter-off
check "Archiv CRIT: zwei angenommene Mails fehlen (Snapshot, ohne Milter)" ae intake-missing 2
# Ist-Abgleich (hooks.reconcile, havora-mail ab 0.41.0, havora-core ab
# 0.141.0): apply -n zeigt die Abweichung, apply stellt den Milter wieder her
check "apply -n zeigt den fehlenden Milter (Ist-Abgleich)" sut "havora apply -n | tee /dev/stderr | grep -q 'Ist-Abgleich: Stalwart: MtaMilter 7358: fehlt'"
check "havora apply stellt den Milter wieder her, danach apply -n leer" sut "havora apply >/tmp/apply-reconcile.txt 2>&1 && grep 'Ist-Abgleich\\|wiederhergestellt' /tmp/apply-reconcile.txt && /usr/share/havora/modules/mail/bin/stalwart-config --env-file /srv/hv/mail/stalwart.env get MtaMilter | grep -q '\"port\": 7358' && $plan_empty"
check "Archiv CRIT nennt havora apply" sut "/usr/share/havora/modules/archive/bin/status | grep '^2 \"Archiv\"' | grep -q 'havora apply'"

echo "== Quittung (havora archive ack)"
check "Vervollständigung: havora archive a<Tab> → ack, ack --<Tab> → --reason" sut "bash -c 'source /usr/share/bash-completion/completions/havora; COMP_WORDS=(havora archive a); COMP_CWORD=2; _havora; echo \${COMPREPLY[*]}; COMP_WORDS=(havora archive ack --r); COMP_CWORD=3; _havora; echo \${COMPREPLY[*]}' | tee /dev/stderr | tr '\\n' ' ' | grep -q '^ack --reason'"
check "CRIT quittiert: Archiv OK mit Hinweis, Protokoll und Journal" ae ack
check "Neue fehlende Mail nach der Quittung" ae milter-off
check "Archiv wieder CRIT: 1 Mail seit der Quittung" ae intake-missing 1
check "havora apply stellt den Milter wieder her, apply -n leer" sut "havora apply >/tmp/apply-reconcile2.txt 2>&1 && /usr/share/havora/modules/mail/bin/stalwart-config --env-file /srv/hv/mail/stalwart.env get MtaMilter | grep -q '\"port\": 7358' && $plan_empty"

if [ "$keep" != --keep ]; then
	qm stop "$vmid" >/dev/null 2>&1
	qm destroy "$vmid" --purge >/dev/null
	echo "== VM $vmid gelöscht"
fi
echo "== Ergebnis: $failed Fehler"
[ "$failed" -eq 0 ]
