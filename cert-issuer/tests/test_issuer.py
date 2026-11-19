"""cert-issuer: един сертификат (`*.erpnet…` + `*.<клиент>.erpnet…`), сървърът го държи, машините го дърпат.

Let's Encrypt е подменен с местен CA (`FakeACME`)."""

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import issuer as m  # noqa: E402

WILD = "*.erpnet.mcpworks.net"
NAMES = [WILD, "*.shop1.erpnet.mcpworks.net", "*.shop2.erpnet.mcpworks.net"]


class FakeACME:
    def __init__(self, days=90):
        self.days = days
        self.calls = []
        self.wrong_name = None
        self.ca = ec.generate_private_key(ec.SECP256R1())

    def __call__(self, domains):
        self.calls.append(list(domains))
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domains[0])]))
                .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fake")]))
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now).not_valid_after(now + timedelta(days=self.days))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(self.wrong_name or d) for d in domains]), False)
                .sign(self.ca, hashes.SHA256()))
        return (cert.public_bytes(serialization.Encoding.PEM),
                key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    acme, clock = FakeACME(), Clock()
    iss = m.Issuer(tmp_path, acme, now=clock, extra_zones=("example-shell.space",))
    s1 = iss.add_till("shop1/kasa1")
    s2 = iss.add_till("shop2/kasa1")
    return iss, acme, clock, s1, s2


def test_only_the_hash_of_the_secret_is_kept(env, tmp_path):
    iss, _, _, s1, _ = env
    raw = (tmp_path / "registry.json").read_text()
    assert s1 not in raw and oct((tmp_path / "registry.json").stat().st_mode)[-3:] == "600"


def test_one_certificate_for_every_machine(env, tmp_path):
    iss, acme, _, s1, s2 = env
    assert iss.ensure() is True
    a, b = iss.for_till(s1, "1.2.3.4"), iss.for_till(s2, "5.6.7.8")
    assert a[0] == b[0] == 200 and a[1] == b[1] and acme.calls == [NAMES]
    leaf = x509.load_pem_x509_certificate(a[1]["chain"].encode())
    assert leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName) == NAMES
    assert a[1]["key"].startswith("-----BEGIN PRIVATE KEY-----")
    assert oct((tmp_path / "certs" / "wildcard.key").stat().st_mode)[-3:] == "600"


def test_every_pull_is_recorded(env):
    iss, _, clock, s1, _ = env
    iss.ensure()
    serial = iss.current()["serial"]
    iss.for_till(s1, "10.0.0.5")
    clock.t += 3600
    iss.for_till(s1, "10.0.0.6")
    o = iss.overview()
    assert [(p["till"], p["address"], p["serial"]) for p in o["pulls"]] == [
        ("shop1/kasa1", "10.0.0.5", serial), ("shop1/kasa1", "10.0.0.6", serial)]
    assert o["machines"]["shop1/kasa1"]["last_address"] == "10.0.0.6"
    assert o["machines"]["shop2/kasa1"]["last_pull"] is None
    assert "kasa1" in iss.overview_html() and "never" in iss.overview_html()


def test_unknown_or_removed_machine_gets_nothing_and_is_not_recorded(env):
    iss, _, _, s1, _ = env
    iss.ensure()
    assert iss.for_till("nope")[0] == 401
    iss.remove_till("shop1/kasa1")
    assert iss.for_till(s1)[0] == 401
    assert iss.overview()["pulls"] == []


def test_no_certificate_yet_is_503_and_starts_issuing(env):
    iss, acme, _, s1, _ = env
    st, body = iss.for_till(s1)
    assert st == 503 and "key" not in body
    for _ in range(100):
        if iss.current():
            break
        time.sleep(0.02)
    assert acme.calls == [NAMES] and iss.for_till(s1)[0] == 200


def test_renewed_only_when_30_days_or_less_are_left(env):
    iss, acme, clock, *_ = env
    assert iss.ensure() is True
    assert iss.ensure() is False
    clock.t += 59 * 86400
    assert iss.ensure() is False
    clock.t += 86400 + 1
    assert iss.ensure() is True and acme.calls == [NAMES, NAMES]


def test_a_certificate_for_another_name_is_not_stored(env):
    iss, acme, *_ = env
    acme.wrong_name = "*.evil.example"
    with pytest.raises(RuntimeError):
        iss.ensure()
    assert iss.current() is None


def test_bad_machine_name():
    with pytest.raises(ValueError):
        m.Issuer._check_name("Shop1/kasa 1")


def test_http(env, monkeypatch):
    iss, _, _, s1, _ = env
    iss.ensure()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), m.make_handler(iss))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"

    def get(path, headers=None):
        req = urllib.request.Request(url + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    try:
        assert get("/v1/cert")[0] == 401
        assert get("/v1/cert", {"Authorization": "Bearer nope"})[0] == 401
        st, body = get("/v1/cert", {"Authorization": "Bearer " + s1, "CF-Connecting-IP": "203.0.113.7"})
        assert st == 200 and json.loads(body)["names"] == NAMES
        assert iss.overview()["pulls"][-1]["address"] == "203.0.113.7"
        assert get("/")[0] == 403 and get("/v1/overview")[0] == 403
        # без Access пред нас заглавката не значи нищо (може да се подправи)
        assert get("/", {"Cf-Access-Authenticated-User-Email": "x@example.com"})[0] == 403
        monkeypatch.setenv("ACCESS_ENABLED", "1")
        st, body = get("/", {"Cf-Access-Authenticated-User-Email": "rosen@example.com"})
        assert st == 200 and b"shop1/kasa1" in body
        monkeypatch.delenv("ACCESS_ENABLED")
        monkeypatch.setenv("OVERVIEW_TOKEN", "ov-tok")
        assert get("/v1/overview", {"Authorization": "Bearer nope"})[0] == 403
        assert get("/v1/overview", {"Authorization": "Bearer ov-tok"})[0] == 200
        assert get("/healthz") == (200, b'{"ok": true}')
    finally:
        srv.shutdown()


def test_a_new_client_is_added_to_the_one_certificate(env):
    iss, acme, _, s1, _ = env
    iss.ensure()
    old = iss.current()
    s3 = iss.add_till("shop3/kasa1")
    assert iss.wanted_names() == NAMES + ["*.shop3.erpnet.mcpworks.net"] and iss.needs_issue()
    # машината на стар клиент си тегли стария, докато новият се издава
    assert iss.for_till(s1)[1]["serial"] == old["serial"]
    st, _ = iss.for_till(s3)                 # новият клиент още го няма в сертификата
    assert st == 503
    for _ in range(100):
        if iss.current()["serial"] != old["serial"]:
            break
        time.sleep(0.02)
    st, body = iss.for_till(s3)
    assert st == 200 and "*.shop3.erpnet.mcpworks.net" in body["names"] and WILD in body["names"]


def test_a_second_till_of_the_same_client_does_not_reissue(env):
    iss, acme, *_ = env
    iss.ensure()
    iss.add_till("shop1/kasa2")
    assert not iss.needs_issue() and iss.ensure() is False and len(acme.calls) == 1


def _wait(cond):
    for _ in range(100):
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_extra_names_go_only_to_their_machine(env):
    iss, acme, _, s1, s2 = env
    iss.ensure()
    iss.set_extra("shop1/kasa1", ["shop1.example-shell.space", "shop1-v19.example-shell.space"])
    iss.for_till(s1)
    assert _wait(lambda: iss.extra_of("shop1/kasa1") is not None)
    st, body = iss.for_till(s1)
    assert st == 200 and sorted(body["extra"]["names"]) == ["shop1-v19.example-shell.space", "shop1.example-shell.space"]
    assert body["extra"]["key"] != body["key"]                 # отделен ключ
    assert "extra" not in iss.for_till(s2)[1]                  # другата машина не го получава
    assert not any("example-shell" in n for n in iss.current()["names"])  # общият не ги носи


def test_extra_names_only_in_allowed_zones(env):
    iss, *_ = env
    for bad in (["evil.example.com"], ["x.shop1.erpnet.mcpworks.net"], ["a b.example-shell.space"]):
        with pytest.raises(ValueError):
            iss.set_extra("shop1/kasa1", bad)
    with pytest.raises(ValueError):
        iss.set_extra("nobody/kasa1", ["a.example-shell.space"])


def test_rotating_the_secret_keeps_the_extra_names(env):
    iss, *_ = env
    iss.set_extra("shop1/kasa1", ["shop1.example-shell.space"])
    new = iss.add_till("shop1/kasa1")
    assert iss.overview()["machines"]["shop1/kasa1"]["extra"] == ["shop1.example-shell.space"]
    assert iss.for_till(new)[0] in (200, 503)


def test_extra_is_renewed_on_its_own(env):
    iss, acme, clock, s1, _ = env
    iss.ensure()
    iss.set_extra("shop1/kasa1", ["shop1.example-shell.space"])
    iss.ensure_all()
    n = len(acme.calls)
    iss.ensure_all()
    assert len(acme.calls) == n                                # нищо за подновяване
    clock.t += 61 * 86400
    iss.ensure_all()
    assert ["shop1.example-shell.space"] in acme.calls[n:] and len(acme.calls) == n + 2


# ─── ключът за регистъра на образите (ADR odoo-k8s-cluster/0004) ──────────


def test_registry_credential_needs_all_three(monkeypatch, tmp_path):
    for var in ("TILL_REGISTRY", "TILL_REGISTRY_USER", "TILL_REGISTRY_PASSWORD",
                "TILL_REGISTRY_PASSWORD_FILE"):
        monkeypatch.delenv(var, raising=False)
    assert m.registry_credential() is None               # нищо не е настроено
    monkeypatch.setenv("TILL_REGISTRY", "registry.example.net")
    assert m.registry_credential() is None               # адрес без парола не върши работа
    pw = tmp_path / "pw"
    pw.write_text("tajna\n", encoding="utf-8")
    monkeypatch.setenv("TILL_REGISTRY_PASSWORD_FILE", str(pw))
    assert m.registry_credential() == {"registry": "registry.example.net",
                                       "username": "till", "password": "tajna"}
    monkeypatch.setenv("TILL_REGISTRY_PASSWORD_FILE", str(tmp_path / "nema"))
    assert m.registry_credential() is None               # пътят лъже → никакъв ключ


def test_the_machine_takes_the_registry_key_with_its_own_secret(env, monkeypatch, tmp_path):
    iss, _, clock, s1, _ = env
    monkeypatch.setenv("TILL_REGISTRY", "registry.example.net")
    monkeypatch.setenv("TILL_REGISTRY_USER", "till")
    pw = tmp_path / "pw"
    pw.write_text("tajna", encoding="utf-8")
    monkeypatch.setenv("TILL_REGISTRY_PASSWORD_FILE", str(pw))

    assert iss.registry_for_till("nope")[0] == 401        # чужда тайна — нищо
    st, body = iss.registry_for_till(s1, "203.0.113.7")
    assert st == 200 and body["username"] == "till" and body["password"] == "tajna"
    # тегленето е записано, за да се вижда кой кога си е взел ключа
    assert iss.overview()["machines"]["shop1/kasa1"]["last_registry_pull"] == int(clock())
    # сертификатните тегления не се смесват с това
    assert iss.overview()["pulls"] == []

    iss.remove_till("shop1/kasa1")
    assert iss.registry_for_till(s1)[0] == 401            # махната машина не взема нищо


def test_registry_is_503_until_it_is_configured(env, monkeypatch):
    iss, _, _, s1, _ = env
    for var in ("TILL_REGISTRY", "TILL_REGISTRY_PASSWORD", "TILL_REGISTRY_PASSWORD_FILE"):
        monkeypatch.delenv(var, raising=False)
    st, body = iss.registry_for_till(s1)
    assert st == 503 and "not configured" in body["detail"]


def test_registry_over_http(env, monkeypatch, tmp_path):
    iss, _, _, s1, _ = env
    monkeypatch.setenv("TILL_REGISTRY", "registry.example.net")
    pw = tmp_path / "pw"
    pw.write_text("tajna", encoding="utf-8")
    monkeypatch.setenv("TILL_REGISTRY_PASSWORD_FILE", str(pw))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), m.make_handler(iss))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"

    def get(path, headers=None):
        req = urllib.request.Request(url + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    try:
        assert get("/v1/registry")[0] == 401
        assert get("/v1/registry", {"Authorization": "Bearer nope"})[0] == 401
        st, body = get("/v1/registry", {"Authorization": "Bearer " + s1})
        assert st == 200 and json.loads(body)["registry"] == "registry.example.net"
        assert get("/v1/registryX", {"Authorization": "Bearer " + s1})[0] == 404
    finally:
        srv.shutdown()
