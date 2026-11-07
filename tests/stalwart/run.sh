#!/bin/bash
# Einlieferungswege ins Journal gegen ein echtes Stalwart (lokal, podman, ohne
# VM, ca. 10 s): Stalwart v1.0.1 (Konten im internen Verzeichnis, Listener
# 25/587/465 auf 2525/4587/4465), die echte Journal-Brücke (journal.py aus
# diesem Repo) und eine SMTP-Senke statt piler-smtp in einem Pod. Den Milter,
# MtaStageAuth und die Sendekonten der Module legt das echte stalwart-config
# aus havora-mail an (Werte wie plan.json.j2). Geprüft je Weg, ob die Mail
# mit ihren Envelope-Empfängern bei der Senke ankommt: 25 von außen, 587,
# 465, JMAP-EmailSubmission (Webmailer), Systemmails havora-smtp-identity
# und havora-smtp-vault (nur mit archive.system_mail).
#
# Aufruf: MAIL_SRC=<freehold-mail> tests/stalwart/run.sh [true|false]
#   true|false: archive.system_mail (Standard false)
# EXPECT=all: jede Mail muss ins Archiv, auch Systemmails (zeigt rot, was
#   ohne archive.system_mail fehlt)
# Nicht in der CI (braucht podman und die Images stalwartlabs/stalwart:v1.0.1,
# python:3.13-slim-trixie).
set -u
here=$(cd "$(dirname "$0")" && pwd)
arch=$(cd "$here/../.." && pwd)
mail=$(cd "${MAIL_SRC:?MAIL_SRC=<Klon von freehold-mail> fehlt}" && pwd)
sm=${1:-false}
w=$(mktemp -d); mkdir -p "$w/st" "$w/work"; cp "$here/stalwart-boot.sh" "$w/st/"; chmod -R a+rwX "$w"
pod=havora-archive-paths-$$
py=docker.io/library/python:3.13-slim-trixie
podman pod create --userns=keep-id:uid=2000,gid=2000 --name "$pod" >/dev/null
podman run -d --pod "$pod" --name "$pod-st" --user 2000:2000 --entrypoint /bin/bash \
	-v "$w/st:/scratch/st:Z" docker.io/stalwartlabs/stalwart:v1.0.1 /scratch/st/stalwart-boot.sh >/dev/null
podman run -d --pod "$pod" --name "$pod-sink" -v "$w/work:/work:Z" -v "$here:/t:ro,Z" \
	"$py" python3 -I /t/piler-sink.py 2526 /work/sink >/dev/null
podman run -d --pod "$pod" --name "$pod-journal" -v "$w/work:/work:Z" -v "$arch/module/container:/a:ro,Z" \
	-e HAVORA_JOURNAL_LISTEN=127.0.0.1:7358 -e HAVORA_JOURNAL_PILER=127.0.0.1:2526 \
	-e HAVORA_JOURNAL_TOKEN=paths -e HAVORA_JOURNAL_STATE=/work/state "$py" python3 -I /a/journal.py >/dev/null
for _ in $(seq 1 60); do [ -e "$w/st/ready-b" ] && break; sleep 1; done
podman run --rm --pod "$pod" -v "$w/work:/work:Z" -v "$here:/t:ro,Z" -v "$mail:/mail:ro,Z" \
	-e STALWART_RECOVERY_ADMIN=havora:Test-Recovery-1234567890 \
	"$py" python3 -I /t/journal_paths.py "$sm" "${EXPECT:-design}"
rc=$?
podman logs "$pod-st" >"$w/stalwart.log" 2>&1
podman logs "$pod-journal" >"$w/journal.log" 2>&1
podman pod rm -f -t 0 "$pod" >/dev/null
echo "Logs: $w"
exit $rc
