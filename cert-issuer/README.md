# cert-issuer — сертификатите на касите

Решение: ADR erpnet-kasi-fleet/0005 (`claude.ai/specs/erpnet-kasi-fleet/adr/`).

Касата (проксито Odoo.ErpNet.FP) носи CSR от устройство в магазина и получава
сертификат от Let's Encrypt за частните имена на касата. Ключът на устройството не
идва тук — само CSR-ът. Токенът за DNS на `mcpworks.net` е само тук.

```
устройство (APK) ──CSR──▶ касата ──POST /v1/sign (Bearer <тайната на касата>)──▶ cert-issuer
                                                                          │ lego --csr, DNS-01
устройство ◀──верига── касата ◀───────────────────────────────── {chain, notAfter, cached}
```

## Какво подписва

- Само имена на касата: `<каса>.<клиент>.erpnet.mcpworks.net`, `*.<каса>.…` и
  устройство едно ниво под тях (`bluecash.<каса>.…`).
- Ключ EC P-256/P-384 или RSA ≥ 2048; подписът на CSR-а се проверява.
- Кеш: същият ключ и имена с > 30 дни → старият сертификат, без Let's Encrypt.
- До 5 издавания на каса за 7 дни (лимитът на LE е 50 на седмица за `mcpworks.net`).

## Пускане

```
CERT_ISSUER_CF_DNS_TOKEN=…   # Cloudflare токен: Zone → Zone → Read + Zone → DNS → Edit, само за зоната mcpworks.net
CERT_ISSUER_ACME_EMAIL=…
# staging по подразбиране; production — изрично:
CERT_ISSUER_ACME_SERVER=https://acme-v02.api.letsencrypt.org/directory
docker compose up -d cert-issuer
```

Касите:

```
docker exec cert-issuer python /app/issuer.py add-till baramski/kasa1   # тайната се печата веднъж → в кода EFP1. (поле crt)
docker exec cert-issuer python /app/issuer.py rotate-till baramski/kasa1
docker exec cert-issuer python /app/issuer.py remove-till baramski/kasa1
```

## Тестове

```
python3 -m pytest -q cert-issuer/tests
```

Let's Encrypt е подменен с местен CA; `tests/fixtures/apk_csr.pem` е CSR, сглобен
от APK-то (BlueCash.PluClient 1.0.9, `Pkcs10.kt`) — проверява, че двете страни
говорят един формат.
