"""Modul archive: Vertrag, Schema, Templates und Quadlets.

Rendert wie havora-core (Jinja2, StrictUndefined, gleiche Globals), aber
ohne dessen Paket: Die CI darf das private freehold-core nicht lesen.
"""
import configparser
import copy
import json
import re
from pathlib import Path

import jinja2
import jsonschema
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "module"
META = yaml.safe_load((MODULE / "module.yaml").read_text())
SCHEMA = json.loads((MODULE / "schema.json").read_text())
ARCHIVE_DEFAULTS = {"retention_years": 10, "purge_expired": False, "system_mail": False,
                    "auditor_group": "havora-archive-auditors", "admin_group": "havora-archive-admins",
                    "max_message_size_mb": 100, "monitoring": {"max_quiet_hours": 72}, "log_level": "info"}
CONFIG = {
    "storage": {"snapshots": {"frequent": 48, "hourly": 96, "daily": 14, "weekly": 8, "monthly": 12, "datasets": {}}},
    "customer": {"id": "muster", "name": "Muster & Söhne", "timezone": "Europe/Berlin", "locale": "de_DE"},
    "domain": {"primary": "muster.de", "hostnames": {}},
    "access": {"wireguard": {"address": "10.77.0.1/24"}, "internal_networks": ["192.168.10.0/24"]},
    "identity": {"realm": "AD.MUSTER.DE"},
    "proxy": {},
    "mail": {},
    "archive": dict(ARCHIVE_DEFAULTS),
}
RULES = ("Notify=healthy", "HealthOnFailure=kill", "Restart=on-failure", "RestartSec=10s", "MemoryHigh=",
         "MemoryMax=", "HealthCmd=")
CONTAINERS = ["havora-archive-index.container", "havora-archive-piler.container",
              "havora-archive-journal.container"]
# Einmal-Container (Type=oneshot) ohne Healthcheck-Pflicht: Schema und Trigger vor piler
ONESHOT = "havora-archive-schema.container"


def env(directory, config):
    def hostname(name):
        return f"{config['domain']['hostnames'].get(name, name)}.{config['domain']['primary']}"

    def ldap_account(name=None):
        realm = config["identity"]["realm"].lower()
        base = ",".join(f"DC={p}" for p in realm.split("."))
        return {"user": "havora-ldap-archive", "dn": f"CN=havora-ldap-archive,CN=Users,{base}",
                "password": "geheim-ldap_archive", "uri": f"ldaps://dc.{realm}"}

    e = jinja2.Environment(loader=jinja2.FileSystemLoader(str(directory)), undefined=jinja2.StrictUndefined,
                           keep_trailing_newline=True, autoescape=False)
    def database(name):
        # wie havora-core: Eigentümer gleichnamig, Passwort db_<name>;
        # Laufzeitkonto <name>_runtime (databases: runtime_account, ab 0.51.0)
        return {"name": name, "user": name, "password": f"geheim-db_{name}", "engine": "mariadb",
                "host": "127.0.0.1", "port": 3306, "runtime_user": f"{name}_runtime",
                "runtime_password": f"geheim-db_{name}_runtime"}

    e.globals.update(config=config, module=META, home="/srv/hv/archive", hostname=hostname,
                     secret=lambda name: f"geheim-{name}", ldap_account=ldap_account,
                     database=database, visibility=fake_visibility(config),
                     # Nachbau von directory_ou() (havora-core >= 0.165.0), alter Baum
                     directory_ou=lambda role, layout=None: {"groups": "CN=Users"}[role] + "," + ",".join(
                         f"DC={p}" for p in config["identity"]["realm"].lower().split(".")))
    return e


def fake_visibility(config):
    """Nachbau von visibility() (havora-core >= 0.109.0): archive.web, Standard intern."""
    def visibility(label):
        assert label == "archive", label
        return ((config.get("access") or {}).get("exposure") or {}).get("archive.web", "internal")
    return visibility


def render(name, config=None, quadlet=False):
    return env(MODULE / ("quadlet" if quadlet else "templates"), config or CONFIG).get_template(name).render()


def condition(text, config):
    return bool(env(MODULE, config).compile_expression(text)())


def configured(**archive):
    config = copy.deepcopy(CONFIG)
    config["archive"].update(archive)
    return config


def ini(text):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string(text)
    return parser


def piler_conf(config=None):
    values = {}
    for line in render("piler.conf.j2", config).splitlines():
        if not line or line.startswith(";"):
            continue
        key, sep, value = line.partition("=")
        assert sep and key not in values, line
        values[key] = value
    return values


def test_module_contract():
    assert META["name"] == "archive" and META["package"] == "havora-archive" and META["tier"] == "standard"
    assert META["user"] == "hv-archive"
    # nicht mail: havora-mail nennt archive in requires (sonst Zyklus)
    assert META["requires"] == ["host", "identity", "proxy", "mariadb"]
    assert META["databases"] == [{"name": "piler", "engine": "mariadb", "runtime_account": True}]
    assert META["retention"]["check"] == "bin/retention" and "147 AO" in META["retention"]["reason"]
    assert META["hooks"] == {"purge": "bin/purge"}
    for program in ("bin/retention", "bin/purge", "bin/status"):
        assert (MODULE / program).stat().st_mode & 0o111, program
    # Namen nur unter exposure (ADR 0042); archive.public entfällt
    assert "hostnames" not in META and "internal_hostnames" not in META
    # Immer nur intern (Entscheidung 2026-11-10): Klasse internal, kein Schalter
    assert [(e["id"], e["class"], e["hostnames"]) for e in META["exposure"]] == [("web", "internal", ["archive"])]
    (web,) = META["exposure"]
    assert "default" not in web and "needs" not in web
    for key in ("label", "reason", "if_internal"):
        assert web[key]["de"] and web[key]["en"]
    assert "public" not in SCHEMA["properties"]["archive"]["properties"]
    assert META["ldap_accounts"] == [{"name": "archive"}]
    datasets = {d["name"]: d.get("properties", {}) for d in META["datasets"]}
    assert datasets == {"archive": {}, "archive/store": {}, "archive/index": {"recordsize": "16K"},
                        "archive/export": {"recordsize": "1M", "com.sun:auto-snapshot": "false"}}
    # Datenbank-Passwörter erzeugt havora (databases); piler.key ist kein Secret
    assert META["secrets"] == [{"name": "archive_journal", "type": "token", "rotate": "restart"}]
    assert META["healthchecks"] == [c.removesuffix(".container") for c in CONTAINERS]
    templates = MODULE / "templates"
    assert {e["template"] for e in META["files"]} == {p.name for p in templates.iterdir()}
    assert [q["file"] for q in META["quadlets"]] == ["havora-archive.pod", "havora-archive-index.container",
                                                     "havora-archive-schema.container",
                                                     "havora-archive-piler.container",
                                                     "havora-archive-journal.container"]
    assert {p.name for p in (MODULE / "quadlet").iterdir()} == {"havora-archive.pod", ONESHOT, *CONTAINERS}
    assert META["enable"] == ["havora-archive-rundir.service", "havora-archive-setup.service",
                              "havora-archive-setup.timer", "havora-archive-verify.timer"]
    assert META["status_checks"] == [{"run": "bin/status"}]


def test_module_yaml_fields():
    allowed = {"name", "package", "tier", "user", "subids", "datasets", "requires", "publish", "hostnames", "exposure",
               "ldap_accounts", "secrets", "healthchecks", "notices", "files", "quadlets", "enable",
               "status_checks", "sockets", "databases", "retention", "hooks", "portal", "directory",
               "restart", "reload", "busy", "who"}
    assert set(META) <= allowed
    for notice in META["notices"]:
        assert set(notice) <= {"when", "path", "message", "level"} and re.fullmatch(r"[a-z0-9_/-]+", notice["path"])
    for entry in META["files"]:
        assert set(entry) <= {"template", "dest", "mode", "owner", "when", "reload", "check", "restart"}


def test_schema_defaults_and_limits():
    validator = jsonschema.Draft202012Validator(SCHEMA["properties"]["archive"])
    props = SCHEMA["properties"]["archive"]["properties"]
    assert {k: v["default"] for k, v in props.items()} == {**ARCHIVE_DEFAULTS, "monitoring": {}}
    assert props["monitoring"]["properties"]["max_quiet_hours"]["default"] == 72
    # Veraltet (0.9.0), bleibt gültig, bis die Migration von havora-mail ihn übernimmt
    validator.validate({"monitoring": {"max_quiet_hours": 24}})
    assert "Veraltet" in props["monitoring"]["properties"]["max_quiet_hours"]["description"]
    validator.validate({})
    for bad in ({"retention_years": 5}, {"retention_years": 31}, {"auditor_group": "a,b"}, {"unbekannt": 1},
                {"max_message_size_mb": 5}):
        with pytest.raises(jsonschema.ValidationError):
            validator.validate(bad)


def test_files_secrets_only_in_private_files():
    files = {e["template"]: e for e in META["files"]}
    for name in ("piler.conf.j2", "config-site.php.j2", "piler.env.j2", "journal.env.j2"):
        assert files[name]["mode"] == "0600" and files[name]["owner"] == "hv-archive", name
        assert "geheim-" in render(name), name
    # Eigentümer der Datenbank nur für havora-archive-schema, in schema/ (nicht im Container von piler)
    owner = files["schema.env.j2"]
    assert owner["dest"] == "{{ home }}/schema/schema.env" and owner["mode"] == "0600"
    assert owner["owner"] == "hv-archive" and owner["reload"] == ["havora-archive-piler.service"]
    text = render("schema.env.j2")
    assert "MYSQL_USER=piler\n" in text and "MYSQL_PASSWORD=geheim-db_piler\n" in text
    assert "ARCHIVE_RETENTION_YEARS=10" in text and "runtime" not in text
    for name in ("piler-nginx.conf.j2", "ldap.conf.j2", "manticore.conf.j2", "archive.json.j2",
                 "proxy.caddy.j2", "archive.nft.j2"):
        assert "geheim-" not in render(name), name
    for q in ["havora-archive.pod", ONESHOT] + CONTAINERS:
        assert "geheim-" not in render(q, quadlet=True), "Quadlets sind für alle lesbar"
    assert files["proxy.caddy.j2"]["dest"] == "/etc/havora/proxy.d/archive.caddy"
    assert files["archive.nft.j2"]["dest"] == "/etc/havora/firewall.d/50-archive.nft"
    assert files["archive.json.j2"]["restart"] is True


def test_quadlet_rules():
    for name in CONTAINERS:
        text = render(name, quadlet=True)
        for rule in RULES:
            assert rule in text, f"{name}: {rule} fehlt"
        c = ini(text)["Container"]
        assert c["ContainerName"] == name.removesuffix(".container")
        assert c["Pod"] == "havora-archive.pod"
        assert c["AutoUpdate"] == "registry" and c["LogDriver"] == "journald"
        assert c["DropCapability"] == "all"
        # piler: setuid pilerget/pileraget für das WebUI, deshalb ohne NoNewPrivileges
        assert c.get("NoNewPrivileges") == (None if name == "havora-archive-piler.container" else "true"), name
        assert re.fullmatch(r"registry\.havora-it\.de/havora-archive/(piler|manticore):\d+\.\d+", c["Image"])
        assert "PublishPort" not in text, "Ports nur am Pod"
    pod = render("havora-archive.pod", quadlet=True)
    ports = re.findall(r"^PublishPort=(.*)$", pod, re.MULTILINE)
    # Milter 7358 nicht am Pod: das Socket hält systemd (Socket-Aktivierung);
    # WebUI nur über den Unix-Socket (ab 0.6.0, ADR 0037)
    assert ports == []
    assert "AddHost=dc.ad.muster.de:169.254.1.3" in pod
    # Pod bleibt, wenn alle Container zugleich neu starten (Quadlet: stop)
    assert re.findall(r"^PodmanArgs=(.*)$", pod, re.MULTILINE) == ["--share=net --exit-policy=continue"]
    assert ini(render("havora-archive-journal.container", quadlet=True))["Container"]["ReadOnly"] == "true"


def test_piler_conf_gobd():
    c = piler_conf()
    assert c["process_rcpt_to_addresses"] == "1", "Envelope-Empfänger (Bcc)"
    assert c["archive_emails_not_having_message_id"] == "1" and c["min_message_size"] == "1"
    assert c["encrypt_messages"] == "1"
    assert c["security_header"] == "X-Havora-Journal-Token: geheim-archive_journal"
    assert c["default_retention_days"] == "3650"
    # gemeinsames MariaDB auf dem Host (im Pod 169.254.1.3)
    assert c["mysqlhost"] == "169.254.1.3" and c["mysqlport"] == "3306" and c["mysqlsocket"] == ""
    assert c["mysqluser"] == "piler_runtime" and c["mysqlpwd"] == "geheim-db_piler_runtime" and c["mysqldb"] == "piler"
    assert c["max_message_size"] == "100000000" and c["rtindex"] == "1"
    assert c["hostid"].endswith(".invalid")
    assert piler_conf(configured(retention_years=6))["default_retention_days"] == "2190"


def test_config_site_sso_only():
    php = render("config-site.php.j2")
    assert php.startswith("<?php\n")
    expect = {"ENABLE_SSO_LOGIN": "1", "ENABLE_LDAP_AUTH": "0", "ENABLE_IMAP_AUTH": "0", "ENABLE_DELETE": "0",
              "ENABLE_GOOGLE_AUTHENTICATOR": "0", "PASSWORD_CHANGE_ENABLED": "0", "ADMIN_CAN_POWER_SEARCH": "0",
              "LDAP_MAIL_ATTR": "'mail'", "LDAP_HOST": "'ldaps://dc.ad.muster.de:10636'",
              "LDAP_BASE_DN": "'DC=ad,DC=muster,DC=de'", "HEADER_LINE_TO_HIDE": "'X-Havora-Journal'",
              "LDAP_AUDITOR_MEMBER_DN": "'CN=havora-archive-auditors,CN=Users,DC=ad,DC=muster,DC=de'",
              "LDAP_ADMIN_MEMBER_DN": "'CN=havora-archive-admins,CN=Users,DC=ad,DC=muster,DC=de'",
              "SITE_URL": "'https://' . $config[SITE_NAME_CONST] . $config['PATH_PREFIX']",
              "DB_HOSTNAME": "'169.254.1.3'", "DB_USERNAME": "'piler_runtime'",
              "DB_PASSWORD": "'geheim-db_piler_runtime'", "LDAP_HELPER_PASSWORD": "'geheim-ldap_archive'"}
    for key, value in expect.items():
        assert f"$config['{key}'] = {value};" in php, key
    assert "$config[SITE_NAME_CONST] = 'archive.muster.de';" in php
    # Wirkliche DNs der Rollen-Gruppen schreibt havora-archive setup (ADR 0052)
    assert "include '/etc/piler/havora-groups.php';" in php
    assert php.index("$config['LDAP_ADMIN_MEMBER_DN']") < php.index("include '/etc/piler/havora-groups.php'")
    assert "$config['PROVIDED_BY'] = 'Muster & Söhne';" in php
    # Sitzung an Remote-User gebunden
    assert "$_SESSION['havora_sso'] !== $havora_sso" in php and "session_regenerate_id(true)" in php
    # Wiederherstellen über Stalwart nur mit havora-mail
    assert "$config['SMARTHOST'] = '169.254.1.3';" in php
    without = copy.deepcopy(CONFIG)
    del without["mail"]
    assert "$config['SMARTHOST'] = '';" in render("config-site.php.j2", without)


def test_nginx_remote_user_and_no_local_login():
    conf = render("piler-nginx.conf.j2")
    assert "fastcgi_param REMOTE_USER $http_remote_user;" in conf
    assert 'location = /login.php { return 403' in conf
    assert 'if ($arg_route = "login/login") { return 403' in conf
    assert "rewrite /login.php" not in conf and "rewrite /google.php" not in conf
    assert re.findall(r"^\s*listen\s+(.*);", conf, re.MULTILINE) == [
        "unix:/run/havora-archive-web/piler.sock default_server"]


def test_proxy_route_with_authelia():
    sock = "unix//run/havora-proxy/archive/piler.sock"
    # Immer intern (2026-11-10), auch wenn access.exposure etwas anderes sagte
    assert f"import havora-route-auth archive.muster.de internal {sock}\n" in render("proxy.caddy.j2")
    config = copy.deepcopy(CONFIG)
    config["access"]["exposure"] = {"archive.web": "public"}
    assert f"import havora-route-auth archive.muster.de internal {sock}\n" in render("proxy.caddy.j2", config)
    config = copy.deepcopy(CONFIG)
    config["domain"]["hostnames"] = {"archive": "archiv"}
    assert "archiv.muster.de" in render("proxy.caddy.j2", config)


def test_firewall_restricts_local_ports():
    nft = render("archive.nft.j2")
    # WebUI nur noch über den Unix-Socket (ab 0.6.0): keine Regel für 18090
    assert "18090" not in nft
    assert 'tcp dport 7358 ct state new meta skuid != { "hv-mail", "root" }' in nft
    without = copy.deepcopy(CONFIG)
    del without["mail"]
    assert 'tcp dport 7358 ct state new meta skuid != "root"' in render("archive.nft.j2", without)
    rules = [l for l in nft.splitlines() if l.startswith("add rule")]
    assert len(rules) == 1 and all(r.startswith('add rule inet host output oifname "lo"') for r in rules)


def test_env_files_format():
    for name in ("schema.env.j2", "piler.env.j2", "journal.env.j2"):
        for line in render(name).splitlines():
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            assert sep and re.fullmatch(r"[A-Z][A-Z0-9_]*", key) and value == value.strip(), line
    assert "HAVORA_JOURNAL_PILER=127.0.0.1:25" in render("journal.env.j2")


def test_archive_json():
    data = json.loads(render("archive.json.j2"))
    assert data == {"retention_years": 10, "purge_expired": False, "auditor_group": "havora-archive-auditors",
                    "admin_group": "havora-archive-admins",
                    "realm": "ad.muster.de", "hostname": "archive.muster.de"}


def test_notices():
    notices = {n["path"]: n for n in META["notices"]}
    assert condition(notices["archive"]["when"], {k: v for k, v in CONFIG.items() if k != "mail"})
    assert not condition(notices["archive"]["when"], CONFIG)
    assert condition(notices["archive/purge_expired"]["when"], configured(purge_expired=True))
    assert not condition(notices["archive/purge_expired"]["when"], CONFIG)
    assert "archive/public" not in notices
    # F5: mindestens 12 monatliche Snapshots für archive bzw. archive/store
    snap = notices["storage/snapshots"]["when"]
    assert not condition(snap, CONFIG)
    low = copy.deepcopy(CONFIG)
    low["storage"]["snapshots"]["monthly"] = 6
    assert condition(snap, low)
    low["storage"]["snapshots"]["datasets"] = {"archive": {"monthly": 24}}
    assert not condition(snap, low)
    high = copy.deepcopy(CONFIG)
    high["storage"]["snapshots"]["datasets"] = {"archive/store": {"monthly": 3}}
    assert condition(snap, high)
    assert not condition(snap, {k: v for k, v in CONFIG.items() if k != "storage"})


def test_runtime_account_only():
    """F2: mailpiler (piler.conf, WebUI, .my.cnf) nur mit dem Laufzeitkonto, nie mit dem Eigentümer."""
    c = piler_conf()
    assert c["mysqluser"] == "piler_runtime" and c["mysqlpwd"] == "geheim-db_piler_runtime"
    env = render("piler.env.j2")
    assert "MYSQL_USER=piler_runtime\n" in env and "MYSQL_PASSWORD=geheim-db_piler_runtime\n" in env
    site = render("config-site.php.j2")
    assert "$config['DB_USERNAME'] = 'piler_runtime';" in site
    for text in (env, site, render("piler.conf.j2")):
        assert "geheim-db_piler\n" not in text and "geheim-db_piler'" not in text


def test_schema_oneshot():
    """Schema und Trigger per Einmal-Container vor piler, mit dem Eigentümer aus schema/."""
    unit = ini(render(ONESHOT, quadlet=True))
    assert unit["Service"]["Type"] == "oneshot" and "RemainAfterExit" not in unit["Service"]
    assert unit["Unit"]["Before"] == "havora-archive-piler.service"
    c = unit["Container"]
    assert c["Pod"] == "havora-archive.pod" and c["EnvironmentFile"] == "%h/schema/schema.env"
    assert c["Entrypoint"] == "/havora/bin/schema" and c["Image"].endswith("/havora-archive/piler:1.4")
    assert c["DropCapability"] == "all" and c["NoNewPrivileges"] == "true"
    assert "MemoryMax" in unit["Service"]
    assert (MODULE / "container" / "schema").stat().st_mode & 0o111
    piler = ini(render("havora-archive-piler.container", quadlet=True))
    assert piler["Unit"]["Requires"] == "havora-archive-schema.service"
    assert "havora-archive-schema.service" in piler["Unit"]["After"].split()
    # schema/ (Passwort des Eigentümers) hängt piler nicht ein
    volumes = re.findall(r"^Volume=([^:]+):", render("havora-archive-piler.container", quadlet=True), re.M)
    assert volumes and not any(v.startswith("%h/schema") or v == "%h" for v in volumes)
    for other in CONTAINERS:
        assert "%h/schema" not in render(other, quadlet=True)
    # piler-start legt kein Schema mehr an, es wartet nur
    start = (MODULE / "container" / "piler-start").read_text()
    assert "db-mysql.sql" not in start and "havora-archive-schema" in start


def test_manticore_only_loopback():
    conf = render("manticore.conf.j2")
    listens = re.findall(r"^\s*listen\s*=\s*(\S+)", conf, re.MULTILINE)
    assert listens and all(l.startswith("127.0.0.1:") for l in listens)
    assert {"piler1", "tag1", "note1", "audit1"} <= set(re.findall(r"^index (\w+)", conf, re.MULTILINE))


def test_journal_socket_activation():
    """ADR 0028, A2: systemd hält 127.0.0.1:7358, die Brücke übernimmt es (LISTEN_FDS)."""
    assert META["sockets"] == [{"file": "havora-archive-journal.socket"}]
    text = (MODULE / "systemd" / "havora-archive-journal.socket").read_text()
    socket = ini(text)
    assert socket["Socket"]["ListenStream"] == "127.0.0.1:7358"
    assert socket["Socket"].get("Accept", "no") == "no"
    assert socket["Install"]["WantedBy"] == "sockets.target"
    unit = ini(render("havora-archive-journal.container", quadlet=True))["Unit"]
    assert "havora-archive-journal.socket" in unit["Requires"] and "havora-archive-journal.socket" in unit["After"]
    assert "HAVORA_JOURNAL_LISTEN=systemd" in (MODULE / "templates" / "journal.env.j2").read_text()
    # Firewall nach UID bleibt: nur hv-mail und root an 7358
    nft = (MODULE / "templates" / "archive.nft.j2").read_text()
    assert 'tcp dport 7358 ct state new meta skuid != { "hv-mail", "root" }' in nft


def test_webui_unix_socket():
    """WebUI nur über /run/havora-proxy/archive/piler.sock (ab 0.6.0, ADR 0037).

    Verzeichnis 0750 hv-archive:hv-proxy: nur Caddy (und root) erreichen
    nginx, das Remote-User glaubt; kein TCP-Port mehr auf dem Host."""
    tmpfiles = (ROOT / "share" / "tmpfiles" / "havora-archive.conf").read_text()
    lines = [l for l in tmpfiles.splitlines() if l and not l.startswith("#")]
    assert lines == ["d /run/havora-proxy/archive 0750 hv-archive hv-proxy -"]
    assert "share/tmpfiles/havora-archive.conf usr/lib/tmpfiles.d" in (ROOT / "debian" / "havora-archive.install").read_text()
    rundir = ini((ROOT / "debian" / "havora-archive.havora-archive-rundir.service").read_text())
    assert rundir["Service"]["Type"] == "oneshot" and rundir["Service"]["RemainAfterExit"] == "yes"
    assert rundir["Service"]["ExecStart"] == "/usr/bin/systemd-tmpfiles --create havora-archive.conf"
    assert "--name=havora-archive-rundir --no-enable" in (ROOT / "debian" / "rules").read_text()
    piler = render("havora-archive-piler.container", quadlet=True)
    assert "/run/havora-proxy/archive:/run/havora-archive-web" in re.findall(r"^Volume=(.*)$", piler, re.MULTILINE)
    health = ini(piler)["Container"]["HealthCmd"]
    assert "curl -fsS -o /dev/null --unix-socket /run/havora-archive-web/piler.sock http://archive/ok.txt" in health
    assert "http://127.0.0.1/" not in health
    # Ein übrig gebliebener Socket (Container hart beendet) ließe nginx
    # nicht starten (bind: Address already in use)
    start = (MODULE / "container" / "piler-start").read_text()
    assert start.index("rm -f /run/havora-archive-web/piler.sock") < start.index("service nginx start")
    # Caddy hängt /run/havora-proxy ab havora-proxy 0.20.0 ein
    assert "havora-proxy (>= 0.20.0)" in (ROOT / "debian" / "control").read_text()
    for text in (render("havora-archive.pod", quadlet=True), piler, render("piler-nginx.conf.j2"),
                 render("proxy.caddy.j2"), render("archive.nft.j2")):
        assert "18090" not in text


def test_module_lint_with_core():
    modules = pytest.importorskip("havora.modules")
    assert modules.lint_module(MODULE) == []


def test_directory_groups():
    """Rollen-Gruppen nur deklariert (ADR 0052), havora-identity legt sie an."""
    groups = META["directory"]["groups"]
    assert [g["name"] for g in groups] == [{"config": "archive.auditor_group"}, {"config": "archive.admin_group"}]
    for g in groups:
        assert g["kind"] == "access" and g["initial_members"] == "none"
        assert g["description"].startswith("Havora: ")
        assert CONFIG["archive"][g["name"]["config"].split(".")[1]]
    text = (ROOT / "sbin/havora-archive").read_text()
    assert "group add" not in text and "group delete" not in text and "ldbmodify" not in text
