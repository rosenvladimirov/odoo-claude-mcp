"""Сертификатният сървър за касите (ADR erpnet-kasi-fleet/0005).

Касата (проксито Odoo.ErpNet.FP) носи CSR от устройство в магазина (APK-то на
BlueCash) и получава истински сертификат от Let's Encrypt за частните имена на
касата (`*.kasa1.baramski.erpnet.mcpworks.net`), без публичен DNS запис —
проверката е DNS-01 с временен TXT. Само този сървър държи токена за DNS на
зоната; ключът на устройството никога не идва тук — само CSR-ът.

    POST /v1/sign     Authorization: Bearer <тайната на касата>
                      {"csr": "<PEM>"}  →  {"chain": "<PEM>", "notAfter": <unix>, "cached": bool}
    GET  /healthz

Проверки преди Let's Encrypt:
  - касата е в регистъра (sha256 на тайната, сравнение с постоянно време);
  - подписът на CSR-а е верен; ключът е EC P-256/P-384 или RSA ≥ 2048;
  - всяко име в CSR-а е от имената на ТАЗИ каса и под ALLOWED_SUFFIX;
  - кеш: валиден сертификат за същия ключ и имена с > RENEW_DAYS дни → връща се той;
  - не повече от MAX_ISSUES_PER_WEEK издавания на каса за 7 дни.

ACME-то го прави `lego` (`--csr`, `--dns cloudflare`); тук е само политиката.

    python -m issuer serve
    python -m issuer add-till <клиент>/<каса>        # печата тайната веднъж
    python -m issuer rotate-till <клиент>/<каса>
    python -m issuer remove-till <клиент>/<каса>

Env: CERT_ISSUER_DATA (/data), CLOUDFLARE_DNS_API_TOKEN, ACME_EMAIL,
ACME_SERVER (по подразбиране staging — production се пуска изрично),
ALLOWED_SUFFIX (.erpnet.mcpworks.net), PORT (8095).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

log = logging.getLogger("cert-issuer")

LE_STAGING = "https://acme-staging-v02.api.letsencrypt.org/directory"
LE_PRODUCTION = "https://acme-v02.api.letsencrypt.org/directory"
RENEW_DAYS = 30
MAX_ISSUES_PER_WEEK = 5
MAX_BODY = 16 * 1024


class Refused(Exception):
    """Отказ с HTTP код — без да стигаме до Let's Encrypt."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _names_of_csr(csr: x509.CertificateSigningRequest) -> list[str]:
    names: list[str] = []
    try:
        san = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = [n.lower() for n in san.get_values_for_type(x509.DNSName)]
    except x509.ExtensionNotFound:
        pass
    cn = [a.value.lower() for a in csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
    for c in cn:
        if c not in names:
            names.append(c)
    return names


def _covered(name: str, allowed: list[str]) -> bool:
    """Името е от касата: точно от списъка или устройство под нейната маска
    (`bluecash.kasa1…` под `*.kasa1…` — едно ниво, както в ADR-0002)."""
    if name in allowed:
        return True
    for w in allowed:
        if w.startswith("*.") and name.endswith(w[1:]):
            label = name[: -len(w) + 1]
            if label and "." not in label and "*" not in label:
                return True
    return False


def _key_ok(key) -> bool:
    if isinstance(key, ec.EllipticCurvePublicKey):
        return isinstance(key.curve, (ec.SECP256R1, ec.SECP384R1))
    if isinstance(key, rsa.RSAPublicKey):
        return key.key_size >= 2048
    return False


def _spki_sha256(key) -> str:
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()


class Issuer:
    """Политиката и състоянието; ACME-то е в `acme` (подменя се в тестовете)."""

    def __init__(self, data_dir: Path, acme: Callable[[bytes], bytes],
                 allowed_suffix: str = ".erpnet.mcpworks.net",
                 now: Callable[[], float] = time.time):
        self.data = Path(data_dir)
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "certs").mkdir(exist_ok=True)
        self.acme = acme
        self.suffix = allowed_suffix.lower()
        self.now = now
        self._lock = threading.Lock()

    # ─── регистърът на касите ─────────────────────────────────────────

    @property
    def _registry_path(self) -> Path:
        return self.data / "registry.json"

    def _load(self) -> dict:
        try:
            return json.loads(self._registry_path.read_text())
        except FileNotFoundError:
            return {"tills": {}}

    def _save(self, reg: dict) -> None:
        tmp = self._registry_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(reg, indent=2, sort_keys=True))
        os.chmod(tmp, 0o600)
        tmp.replace(self._registry_path)

    def add_till(self, till: str) -> str:
        """`<клиент>/<каса>` → нова тайна (показва се веднъж). Имената — по ADR-0002."""
        client, kasa = self._split(till)
        base = f"{kasa}.{client}{self.suffix}"
        secret = secrets.token_urlsafe(32)
        with self._lock:
            reg = self._load()
            reg["tills"][till] = {
                "secret_sha256": _sha256(secret),
                "names": [base, f"*.{base}"],
                "issued": [],
                "created": int(self.now()),
            }
            self._save(reg)
        return secret

    def remove_till(self, till: str) -> bool:
        with self._lock:
            reg = self._load()
            gone = reg["tills"].pop(till, None) is not None
            self._save(reg)
        return gone

    def _split(self, till: str) -> tuple[str, str]:
        parts = till.split("/")
        ok = len(parts) == 2 and all(p and p.replace("-", "").isalnum() and p == p.lower() for p in parts)
        if not ok:
            raise ValueError("till must be '<client>/<kasa>' in lower case, letters/digits/dash")
        return parts[0], parts[1]

    def _till_by_secret(self, reg: dict, secret: str) -> tuple[str, dict]:
        h = _sha256(secret)
        found = None
        for name, t in reg["tills"].items():
            if hmac.compare_digest(t["secret_sha256"], h):
                found = (name, t)
        if not found:
            raise Refused(401, "unknown till")
        return found

    # ─── подписването ─────────────────────────────────────────────────

    def sign(self, secret: str, csr_pem: str) -> dict:
        try:
            csr = x509.load_pem_x509_csr(csr_pem.encode())
        except Exception as e:  # noqa: BLE001
            raise Refused(422, f"not a PEM CSR: {e}") from None
        if not csr.is_signature_valid:
            raise Refused(422, "CSR signature is not valid")
        if not _key_ok(csr.public_key()):
            raise Refused(422, "key must be EC P-256/P-384 or RSA >= 2048")
        names = _names_of_csr(csr)
        if not names:
            raise Refused(422, "CSR has no DNS names")
        # Let's Encrypt отказва поръчка, в която име е покрито от wildcard в
        # същата поръчка (malformed, 29.10.2026) — отказваме тук, без да харчим опит.
        redundant = [n for n in names if not n.startswith("*.")
                     and any(_covered(n, [w]) for w in names if w.startswith("*."))]
        if redundant:
            raise Refused(422, "names already covered by a wildcard in the same CSR: " + ", ".join(redundant))

        with self._lock:
            reg = self._load()
            till, t = self._till_by_secret(reg, secret)
            outside = [n for n in names if not _covered(n, t["names"]) or not n.endswith(self.suffix)]
            if outside:
                raise Refused(403, f"names not allowed for {till}: {', '.join(outside)}")

            key_id = _spki_sha256(csr.public_key())
            cached = self._cached(till, key_id, names)
            if cached:
                return {"chain": cached[0], "notAfter": cached[1], "cached": True}

            week_ago = self.now() - 7 * 86400
            recent = [i for i in t.get("issued", []) if i >= week_ago]
            if len(recent) >= MAX_ISSUES_PER_WEEK:
                raise Refused(429, f"{till}: {MAX_ISSUES_PER_WEEK} certificates in 7 days already")

        # Let's Encrypt — извън ключалката (до минута за DNS-01).
        chain = self.acme(csr.public_bytes(serialization.Encoding.PEM)).decode()
        leaf = x509.load_pem_x509_certificate(chain.encode())
        if _spki_sha256(leaf.public_key()) != key_id:
            raise Refused(502, "ACME returned a certificate for another key")
        not_after = int(leaf.not_valid_after_utc.timestamp())

        with self._lock:
            reg = self._load()
            if till in reg["tills"]:
                reg["tills"][till].setdefault("issued", []).append(int(self.now()))
                reg["tills"][till]["issued"] = reg["tills"][till]["issued"][-20:]
                self._save(reg)
            self._store(till, key_id, names, chain, not_after)
        log.info("issued %s for %s until %s", ",".join(names), till,
                 datetime.fromtimestamp(not_after, timezone.utc).date())
        return {"chain": chain, "notAfter": not_after, "cached": False}

    def _cert_path(self, till: str, key_id: str) -> Path:
        return self.data / "certs" / f"{till.replace('/', '__')}__{key_id[:16]}.json"

    def _cached(self, till: str, key_id: str, names: list[str]) -> Optional[tuple[str, int]]:
        p = self._cert_path(till, key_id)
        try:
            rec = json.loads(p.read_text())
        except FileNotFoundError:
            return None
        if sorted(rec["names"]) != sorted(names):
            return None
        if rec["notAfter"] - self.now() <= RENEW_DAYS * 86400:
            return None
        return rec["chain"], rec["notAfter"]

    def _store(self, till: str, key_id: str, names: list[str], chain: str, not_after: int) -> None:
        p = self._cert_path(till, key_id)
        p.write_text(json.dumps({"names": names, "chain": chain, "notAfter": not_after}))


# ─── ACME през lego ────────────────────────────────────────────────────

def lego_acme(csr_pem: bytes) -> bytes:
    """`lego --csr` с Cloudflare DNS-01. Токенът е в CLOUDFLARE_DNS_API_TOKEN."""
    if not os.environ.get("CLOUDFLARE_DNS_API_TOKEN"):
        raise Refused(503, "issuer has no DNS token")
    email = os.environ.get("ACME_EMAIL") or ""
    if not email:
        raise Refused(503, "issuer has no ACME_EMAIL")
    server = os.environ.get("ACME_SERVER", LE_STAGING)
    data = Path(os.environ.get("CERT_ISSUER_DATA", "/data")) / "lego"
    with tempfile.TemporaryDirectory() as tmp:
        csr_file = Path(tmp) / "req.pem"
        csr_file.write_bytes(csr_pem)
        cmd = ["lego", "--accept-tos", "--email", email, "--server", server,
               "--dns", "cloudflare", "--dns.resolvers", "1.1.1.1:53",
               "--path", str(data), "--csr", str(csr_file), "run"]
        # lego пише сертификата под --path/certificates; копираме веригата и
        # чистим, за да не се трупат файлове по имената.
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            log.error("lego failed: %s", r.stderr[-2000:])
            raise Refused(502, "ACME failed: " + " ".join((r.stderr.strip().splitlines() or ["?"])[-1].split())[-700:])
        certs = sorted((data / "certificates").glob("*.crt"), key=lambda p: p.stat().st_mtime)
        certs = [c for c in certs if not c.name.endswith(".issuer.crt")]
        if not certs:
            raise Refused(502, "ACME produced no certificate")
        chain = certs[-1].read_bytes()
        for c in (data / "certificates").glob("*"):
            c.unlink()
        return chain


# ─── HTTP ──────────────────────────────────────────────────────────────

def make_handler(issuer: Issuer):
    class Handler(BaseHTTPRequestHandler):
        server_version = "cert-issuer/1"

        def _json(self, status: int, body: dict) -> None:
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):  # без тайни в лога — само пътя и кода
            log.info("%s %s", self.address_string(), fmt % args)

        def do_GET(self):  # noqa: N802
            if self.path == "/healthz":
                return self._json(200, {"ok": True})
            return self._json(404, {"detail": "Not Found"})

        def do_POST(self):  # noqa: N802
            if self.path != "/v1/sign":
                return self._json(404, {"detail": "Not Found"})
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return self._json(401, {"detail": "missing bearer token"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self._json(413 if n > MAX_BODY else 422, {"detail": "bad body size"})
            try:
                body = json.loads(self.rfile.read(n))
                csr = body["csr"]
            except Exception:  # noqa: BLE001
                return self._json(422, {"detail": "body must be JSON with 'csr'"})
            try:
                return self._json(200, issuer.sign(auth[7:].strip(), csr))
            except Refused as e:
                return self._json(e.status, {"detail": e.detail})
            except Exception as e:  # noqa: BLE001
                log.exception("sign failed")
                return self._json(500, {"detail": f"internal error: {type(e).__name__}"})

    return Handler


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    data = Path(os.environ.get("CERT_ISSUER_DATA", "/data"))
    issuer = Issuer(data, lego_acme, os.environ.get("ALLOWED_SUFFIX", ".erpnet.mcpworks.net"))
    cmd = argv[0] if argv else "serve"
    if cmd == "serve":
        port = int(os.environ.get("PORT", "8095"))
        srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(issuer))
        log.info("listening on :%d, ACME %s", port, os.environ.get("ACME_SERVER", LE_STAGING))
        srv.serve_forever()
        return 0
    if cmd in ("add-till", "rotate-till") and len(argv) == 2:
        secret = issuer.add_till(argv[1])
        print(secret)
        print(f"# names: {issuer._load()['tills'][argv[1]]['names']}", file=sys.stderr)
        return 0
    if cmd == "remove-till" and len(argv) == 2:
        return 0 if issuer.remove_till(argv[1]) else 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
