"""Политиката на сертификатния сървър — без Let's Encrypt (подменен с местен CA)."""

import json
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import issuer as m  # noqa: E402

BASE = "kasa1.baramski.erpnet.mcpworks.net"


class FakeCA:
    """Подписва CSR-а с местен корен — на мястото на lego/Let's Encrypt."""

    def __init__(self, days=90):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test CA")])
        self.days = days
        self.calls = 0
        self.other_key = None  # за грешка: сертификат за чужд ключ

    def __call__(self, csr_pem: bytes) -> bytes:
        self.calls += 1
        csr = x509.load_pem_x509_csr(csr_pem)
        now = datetime.now(timezone.utc)
        pub = self.other_key.public_key() if self.other_key else csr.public_key()
        cert = (x509.CertificateBuilder()
                .subject_name(csr.subject).issuer_name(self.name).public_key(pub)
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=self.days))
                .add_extension(csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value, False)
                .sign(self.key, hashes.SHA256()))
        return cert.public_bytes(serialization.Encoding.PEM)


def make_csr(names, key=None):
    key = key or ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]))
           .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), False)
           .sign(key, hashes.SHA256()))
    return csr.public_bytes(serialization.Encoding.PEM).decode(), key


class Clock:
    def __init__(self):
        self.t = datetime.now(timezone.utc).timestamp()

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    ca, clock = FakeCA(), Clock()
    iss = m.Issuer(tmp_path, ca, now=clock)
    secret = iss.add_till("baramski/kasa1")
    other = iss.add_till("packit/kasa1")
    return iss, ca, clock, secret, other


def test_registry_keeps_only_the_hash_and_the_fleet_names(env, tmp_path):
    iss, _, _, secret, _ = env
    raw = (tmp_path / "registry.json").read_text()
    assert secret not in raw
    assert json.loads(raw)["tills"]["baramski/kasa1"]["names"] == [BASE, "*." + BASE]
    assert oct((tmp_path / "registry.json").stat().st_mode)[-3:] == "600"


def test_signs_the_device_names_then_serves_from_cache(env):
    iss, ca, _, secret, _ = env
    csr, key = make_csr(["*." + BASE])
    r1 = iss.sign(secret, csr)
    assert r1["cached"] is False and ca.calls == 1
    leaf = x509.load_pem_x509_certificate(r1["chain"].encode())
    assert leaf.public_key().public_numbers() == key.public_key().public_numbers()
    r2 = iss.sign(secret, csr)
    assert r2 == {**r1, "cached": True} and ca.calls == 1


def test_a_till_cannot_get_names_of_another_till(env):
    iss, ca, _, _, other = env
    csr, _ = make_csr(["*." + BASE])
    with pytest.raises(m.Refused) as e:
        iss.sign(other, csr)
    assert e.value.status == 403 and ca.calls == 0


def test_a_name_outside_the_list_is_refused_even_with_good_ones(env):
    iss, ca, _, secret, _ = env
    csr, _ = make_csr([BASE, "mcpworks.net"])
    with pytest.raises(m.Refused) as e:
        iss.sign(secret, csr)
    assert e.value.status == 403 and "mcpworks.net" in e.value.detail and ca.calls == 0


def test_unknown_secret_is_401(env):
    iss, ca, _, _, _ = env
    csr, _ = make_csr([BASE])
    with pytest.raises(m.Refused) as e:
        iss.sign("nope", csr)
    assert e.value.status == 401 and ca.calls == 0


def test_tampered_csr_and_weak_key_are_refused(env):
    iss, ca, _, secret, _ = env
    csr, _ = make_csr([BASE])
    der = bytearray(x509.load_pem_x509_csr(csr.encode()).public_bytes(serialization.Encoding.DER))
    der[-5] ^= 0xFF  # подписът
    bad = x509.load_der_x509_csr(bytes(der)).public_bytes(serialization.Encoding.PEM).decode()
    with pytest.raises(m.Refused) as e:
        iss.sign(secret, bad)
    assert e.value.status == 422
    weak, _ = make_csr([BASE], key=rsa.generate_private_key(public_exponent=65537, key_size=1024))
    with pytest.raises(m.Refused) as e:
        iss.sign(secret, weak)
    assert e.value.status == 422 and ca.calls == 0


def test_renews_when_less_than_30_days_are_left(env):
    iss, ca, clock, secret, _ = env
    csr, _ = make_csr([BASE])
    iss.sign(secret, csr)
    clock.t += 61 * 86400  # 90 − 61 = 29 дни
    assert iss.sign(secret, csr)["cached"] is False and ca.calls == 2


def test_at_most_five_certificates_a_week(env):
    iss, ca, clock, secret, _ = env
    for _ in range(m.MAX_ISSUES_PER_WEEK):
        iss.sign(secret, make_csr([BASE])[0])  # нов ключ всеки път — без кеш
    with pytest.raises(m.Refused) as e:
        iss.sign(secret, make_csr([BASE])[0])
    assert e.value.status == 429 and ca.calls == m.MAX_ISSUES_PER_WEEK
    clock.t += 7 * 86400 + 1
    iss.sign(secret, make_csr([BASE])[0])
    assert ca.calls == m.MAX_ISSUES_PER_WEEK + 1


def test_a_certificate_for_another_key_is_not_handed_out(env):
    iss, ca, _, secret, _ = env
    ca.other_key = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(m.Refused) as e:
        iss.sign(secret, make_csr([BASE])[0])
    assert e.value.status == 502


def test_removed_till_is_locked_out(env):
    iss, _, _, secret, _ = env
    assert iss.remove_till("baramski/kasa1")
    with pytest.raises(m.Refused) as e:
        iss.sign(secret, make_csr([BASE])[0])
    assert e.value.status == 401


def test_bad_till_name():
    with pytest.raises(ValueError):
        m.Issuer.__new__(m.Issuer)._split("Baramski/kasa 1")


def test_http(env):
    iss, ca, _, secret, _ = env
    srv = ThreadingHTTPServer(("127.0.0.1", 0), m.make_handler(iss))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"

    def post(body, token=None):
        req = urllib.request.Request(url + "/v1/sign", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": "Bearer " + token} if token else {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        assert post({"csr": "x"})[0] == 401
        assert post({"nope": 1}, secret)[0] == 422
        st, body = post({"csr": make_csr([BASE])[0]}, secret)
        assert st == 200 and body["chain"].startswith("-----BEGIN CERTIFICATE-----") and ca.calls == 1
        with urllib.request.urlopen(url + "/healthz") as r:
            assert json.loads(r.read()) == {"ok": True}
    finally:
        srv.shutdown()


def test_a_device_under_the_till_wildcard_is_allowed_one_level_only(env):
    iss, ca, _, secret, _ = env
    assert iss.sign(secret, make_csr(["bluecash." + BASE])[0])["cached"] is False
    for bad in ["a.bluecash." + BASE, "*.bluecash." + BASE, "bluecash.kasa2.baramski.erpnet.mcpworks.net"]:
        with pytest.raises(m.Refused) as e:
            iss.sign(secret, make_csr([bad])[0])
        assert e.value.status == 403, bad


def test_the_csr_built_by_the_apk_is_accepted(env):
    """Ръчно сглобеният CSR на APK-то (Pkcs10.kt, 1.0.9) — същият формат, който касата носи."""
    iss, ca, _, secret, _ = env
    pem = (Path(__file__).parent / "fixtures" / "apk_csr.pem").read_text()
    csr = x509.load_pem_x509_csr(pem.encode())
    assert csr.is_signature_valid
    assert m._names_of_csr(csr) == ["bluecash." + BASE, BASE]
    r = iss.sign(secret, pem)
    assert r["cached"] is False and ca.calls == 1


def test_a_name_covered_by_a_wildcard_in_the_same_csr_is_refused_before_acme(env):
    """Let's Encrypt: „redundant with a wildcard domain in the same request“ (staging, 29.10.2026)."""
    iss, ca, _, secret, _ = env
    with pytest.raises(m.Refused) as e:
        iss.sign(secret, make_csr(["bluecash." + BASE, "*." + BASE])[0])
    assert e.value.status == 422 and "bluecash." + BASE in e.value.detail and ca.calls == 0
    assert iss.sign(secret, make_csr([BASE, "*." + BASE])[0])["cached"] is False  # различни нива — може
