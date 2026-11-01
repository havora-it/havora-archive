#!/bin/sh
# Nur E2E (tests/vm/run-e2e.sh): Images von havora-archive, die
# freehold-images noch nicht veröffentlicht hat, liegen unsigniert in der
# Test-Registry unter archiv-e2e/…. Podman zieht sie dort statt unter dem
# kanonischen Namen; erzwingt policy.json Signaturen, gilt für genau diese
# eine Ausnahme. Ohne Argument: nichts tun (Images aus freehold-images).
set -eu
[ "${1:-}" = override ] || exit 0
names="havora-archive/piler havora-archive/mariadb havora-archive/manticore"
: >/etc/containers/registries.conf.d/98-e2e-archive.conf
for n in $names; do
	cat >>/etc/containers/registries.conf.d/98-e2e-archive.conf <<C
[[registry]]
prefix = "registry.havora-it.de/$n"
location = "registry.havora-it.de/archiv-e2e/$n"
insecure = true

C
done
# shellcheck disable=SC2086 # Namensliste
python3 - $names <<'PY'
import json, sys
path = "/etc/containers/policy.json"
p = json.load(open(path))
docker = p.setdefault("transports", {}).setdefault("docker", {})
if any(k.startswith("registry.havora-it.de") for k in docker):
    for name in sys.argv[1:]:
        for prefix in ("registry.havora-it.de/", "registry.havora-it.de/archiv-e2e/"):
            docker[prefix + name] = [{"type": "insecureAcceptAnything"}]
    json.dump(p, open(path, "w"), indent=2)
    print("policy.json: Ausnahme für die Test-Images")
else:
    print("policy.json: keine Signaturpflicht für registry.havora-it.de")
PY
