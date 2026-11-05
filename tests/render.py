#!/usr/bin/python3
"""Rendert Dateien und Quadlet des Moduls archive mit dem echten havora-core.

Für Prüfungen außerhalb der CI (die die privaten Repos freehold-core,
freehold-identity und freehold-proxy nicht lesen darf): Antwortdatei samt
Standardwerten, OIDC-Client in der Authelia-Konfiguration, quadlet -dryrun.
Secrets werden zufällig erzeugt, Fakten fest vorgegeben.

Aufruf: render.py <arbeitsbereich> <ausgabe> [antwortdatei]
  <arbeitsbereich>: Verzeichnis mit freehold-core, freehold-identity,
  freehold-proxy, freehold-crowdsec, freehold-mail und freehold-mariadb
  (jeweils Stand im Verzeichnis)
"""
import shutil
import sys
import tempfile
from pathlib import Path

here = Path(__file__).resolve().parent
ws = Path(sys.argv[1]).resolve()
out = Path(sys.argv[2])
answers_file = Path(sys.argv[3]) if len(sys.argv) > 3 else here / "fixtures-answers.yaml"
sys.path.insert(0, str(ws / "freehold-core"))

import yaml  # noqa: E402

from havora import secretgen  # noqa: E402
from havora.check import active_modules, check  # noqa: E402
from havora.modules import load_modules  # noqa: E402
from havora.plan import databases, ldap_accounts, oidc_clients  # noqa: E402
from havora.render import Renderer, smtp_clients  # noqa: E402
from havora.schema import compose  # noqa: E402
from havora.secretstore import SecretStore  # noqa: E402

FACTS = {"service_ip": "10.91.0.170", "wireguard_ip": "10.77.0.1", "internal_addresses": ["10.91.0.170"],
         "resolved": False, "networkmanager": True}

work = Path(tempfile.mkdtemp())
modules_dir = work / "modules"
shutil.copytree(ws / "freehold-core" / "modules" / "host", modules_dir / "host")
for name, repo in (("identity", "freehold-identity"), ("proxy", "freehold-proxy"), ("crowdsec", "freehold-crowdsec"),
                   ("mail", "freehold-mail"), ("mariadb", "freehold-mariadb")):
    shutil.copytree(ws / repo / "module", modules_dir / name)
shutil.copytree(here.parent / "module", modules_dir / "archive")
modules = load_modules(modules_dir)
schema, owners = compose(modules)
answers = yaml.safe_load(answers_file.read_text())
secrets = {"smtp_password": "smtp-test", "desec_token": "x"}
result = check(answers, secrets, schema, owners, modules)
for finding in result.findings:
    print(finding, file=sys.stderr)
if not result.ok:
    sys.exit(1)
active = active_modules(result.config, modules)
store = SecretStore(work / "state", secrets)
clients = oidc_clients(active, result.config, FACTS, store)
for db in databases(active):
    if store.get(db["secret"]) is None:
        store.put(db["secret"], secretgen.generate("password"))
for module in active.values():
    wanted = module.meta["secrets"] + [{"name": c["secret"], "type": "password"}
                                       for c in clients if c["module"] == module.name]
    for s in wanted:
        if store.get(s["name"]) is None:
            store.put(s["name"], secretgen.generate(s["type"], s.get("bits")))
out.mkdir(parents=True, exist_ok=True)
for name in ("archive", "mail"):
    module = modules[name]
    renderer = Renderer(module, result.config, FACTS, store, clients,
                        ldap_accounts(active, result.config, FACTS, store),
                        smtp_clients=smtp_clients(active, result.config))
    for entry in module.meta["files"]:
        if "when" in entry and not renderer.condition(entry["when"]):
            continue
        target = out / name / "files" / renderer.expression(entry["dest"]).lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(renderer.template(entry["template"]))
    for entry in module.meta["quadlets"]:
        if "when" in entry and not renderer.condition(entry["when"]):
            continue
        target = out / name / "quadlet" / entry["file"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(renderer.quadlet(entry["file"]))
(out / "config.yaml").write_text(yaml.safe_dump(result.config, allow_unicode=True, sort_keys=False))
print(f"gerendert nach {out}")
