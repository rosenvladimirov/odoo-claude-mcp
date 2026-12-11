# Changelog

All notable changes to the Odoo RPC MCP Server will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [3.3.22] — 2026-12-11 — An unreadable model answer is not a gateway error

### Fixed
- `POST /api/ai/extract-raw` answered **502** when the model returned text that is not a JSON object
  (logs of 11.12.2026: one-page bills with 16–19 lines, `claude-haiku-5-5`, `Unterminated string`,
  `Expecting ',' delimiter`, `Expecting value` — the answer was cut at `max_tokens` 2000). Odoo
  (`l10n_bg_ai_invoice_glue`) treats 502 as transient and retried up to 12 times, ~5 min apart, and
  every retry made the same paid calls twice (the "fast path" and then the identical fallback path).
  Now an unreadable answer gets **one** more attempt: cut at `max_tokens` → the same model with the
  16 000 cap; malformed otherwise → the next stronger configured model (`AI_MODEL_SCAN`,
  `AI_MODEL_POOR_SCAN`). The retry runs only if at least 20 s remain of a 110 s budget
  (`MCP_EXTRACT_RAW_BUDGET_S`), because Odoo waits 120 s and counts a timeout as "MCP unreachable".
  If that fails too the endpoint answers **422** `{"error": "unparseable_model_output", ...}` — not
  transient for Odoo, the bill goes to review. 502 stays for real upstream/network errors only.

### Changed
- One code path: the seller hint (our VAT is the buyer) moved into `ai_vision_service.extract_invoice`
  (`buyer_vat=`), so the endpoint no longer keeps its own copy of the HTTP call and JSON parsing.
  `parse_model_json` tolerates a fence, a preface and trailing text. Each attempt logs `stop_reason`,
  output length, output tokens and `max_tokens`. A failed attempt that was followed by another one is
  written to `ai_usage_log` without `move_id` (the move is in `extra`), so it does not take the move's
  single unique row. The 200 response also carries `attempts`, and `cost_eur_millicents` is the sum.

## [3.3.21] — 2026-11-18 — The TOTP code survives the way from the phone to the tool call

### Changed
- The accepted TOTP step window is **±2** instead of ±1, in one place (`totp_core.WINDOW`, which
  `admin_ui` already used by default and `server._TOTP_WINDOW` now reads), and it is tunable with
  `MCP_TOTP_WINDOW` (never below 1). A code is therefore good for about 2,5 minutes.
  Why: measured on 18.11.2026, the audit of profile `rosen` held **606 successes against 66 failures,
  every one of them `invalid_code` — zero `replay`, zero `locked`**, while the gateway clock was
  NTP-synced and only one secret existed. With ±1 a code lives 60–90 s, which the path
  phone → chat → model answer → tool call regularly exceeds. Replay protection does not depend on the
  window: a step already used cannot be used again (`last_step`), so the wider window costs 60 s more
  life for an observed code and nothing else.

### Fixed
- A session authenticated by the unified-auth headers now gets the connection it logged in WITH as its
  active one. Until now only the `identify` paths activated a connection, so a header-authenticated
  session answered `MCP_NO_CONNECTION` on every Odoo tool until it called `user_connection_activate`
  (measured 18.11.2026 on the live gateway). Only a descriptor is stored — no secrets and no XMLRPC in
  the session path; `_conn()` rehydrates it from the principal's `connections.json` on first use, an
  unusable alias refuses exactly as before, and a connection the session already chose is never
  overwritten.

## [3.3.20] — 2026-10-22 — Work timers of o-experts in odoo_timesheet_timer

### Added
- `odoo_timesheet_timer` uses `oexperts.work.timer` (module `oexperts_work_timer`) when the database has
  it: it works on Community, several timers run at once (AI and the phone each on their tasks, nothing
  is interrupted), start needs no confirm and is marked as AI with an optional `ref` (the session), stop
  proposes the real minutes and logs with `confirm=true`, stop/cancel pick by `timer_id` or `task_id`.
  The o-experts app shows the same running work. Without the module: Enterprise `timer.timer` as before.

## [3.3.19] — 2026-10-21 — Invoice model by document quality

### Changed
- `/api/ai/extract-raw` and `extract_invoice` choose the model by the document
  (`doc_quality.classify_document`, no new dependencies): a PDF with a text layer →
  `AI_MODEL_DIGITAL` (claude-haiku-5-5); a scan or photo → `AI_MODEL_SCAN`
  (claude-sonnet-5-5); a poor scan (short side < 1000 px, < 150 dpi, or < 0.06 bytes/px)
  → `AI_MODEL_POOR_SCAN` (claude-opus-5-5). A model sent by the caller still wins.
  Checked on 8 scanned bills of one company: Haiku 4.5 read 1/8 right (it took the buyer
  for the seller), Haiku 5.5 5/8 (invented a document on one scan), Sonnet 5.5 6/8.
- Prices of the 5.5 models (claude.com/pricing, 21.10.2026).
- The response carries `doc_class`.

### Fixed
- The fast path of `/api/ai/extract-raw` returned `cost_eur_millicents: 0` although it
  logged the real cost; and it did not drop the seller when it was our own VAT number,
  as the fallback path does.

## [3.3.15] — 2026-10-03 — Supervisor dispatch (renamed from the Klaudcho provisioner)

### Changed
- `klaudcho_provisioner.py` → `supervisor_dispatch.py`; Odoo model `supervisor.service`,
  methods `supervisor_pending` / `supervisor_report`; wake `POST /supervisor/wake`
  (`X-Supervisor-Wake`, `SUPERVISOR_WAKE_TOKEN`); env `KLAUDCHO_PROV_*` → `SUPERVISOR_*`;
  admin tool `supervisor_job_status`; the Docker runner image `odoo-supervisor-agent`.
- Agent principals: own methods are now `ai.agent` / `ai_agent_*` (the Odoo modules
  `ai_agent_console` / `ai_agent_discuss`).
- The job journal key carries the order (`<order>:<service>:<step>`) and lives in a new file —
  service ids restart after a module reinstall and must not reuse an old Telegram group.

### Fixed
- `/supervisor/wake` compares the secret as bytes: a non-ASCII header gave 500 instead of 401.

## [3.3.14] — 2026-10-03 — Klaudcho provisioner

### Added — services from sale orders start by themselves (ADR telegram-consult-bot/0009)
- `klaudcho_provisioner.py`: a background thread runs the external steps of the Odoo model
  `klaudcho.service` — the Telegram group (only through the eager publisher: a second
  Telethon client on the same phone revokes its key), the agent stack in Portainer from
  `klaudcho_stack.template.yml` (waits until the container runs) and its teardown.
- Takes jobs with `klaudcho_provision_pending`, reports with `klaudcho_provision_report`.
  Every external result is journaled before the report, so a lost report never makes a
  second group or stack.
- `POST /klaudcho/wake` (secret `KLAUDCHO_PROV_WAKE_TOKEN`): Odoo only wakes the cycle,
  no data; plus a poll every `KLAUDCHO_PROV_POLL` seconds. No websocket to Docker
  (ADR mcp-supervisor-remote/0001).
- DRY RUN by default; real groups and stacks only with `KLAUDCHO_PROV_LIVE=1`.
- Admin tool `klaudcho_provision_status` (admin principal only, hidden from USER role).

## [3.3.13] — 2026-10-02 — Agents activate their own connection

### Fixed — agent sessions had no Odoo connection
- With unified auth the session gets the principal but no active Odoo connection
  (`_conn` → `MCP_NO_CONNECTION`); a client activates it with `user_connection_activate`.
  That tool was not in the agent allowlist, so an agent could not reach Odoo at all.
- `tool_security.AGENT_SESSION_TOOLS = {"user_connection_activate"}` — allowed in both agent
  modes. The server activates only the principal's own saved connections. Found on the first
  live run of the Klaudcho agent (www.odoo-shell.dev).

## [3.3.12] — 2026-10-01 — Agent principals (Klaudcho): fixed allowlist, no elevation

Decision: ADR `telegram-consult-bot/0008` (claude.ai/specs), item 5.

### Added — agent profile per principal (`tool_security.py`)
- `MCP_AGENT_PRINCIPALS="klaudcho-bot:read,client-x:full"` marks principals as agents. An agent
  gets an allowlist instead of the USER denylist, and cannot elevate (`mcp_elevate` is not in it).
- `read`: data read tools + `odoo_execute` with read-only methods. `full`: also
  `odoo_create/write/unlink/message_post/attachment_upload` and business methods through
  `odoo_execute`. Both: the agent's own transport methods on `klaudcho.agent`
  (`klaudcho_push`, `klaudcho_inbox_pull/ack`, `klaudcho_post`, `klaudcho_notify`).
- Never for agents: writing `res.*` (partners, users, companies — read stays allowed) or the
  system/credential models (`ir.*`, `auth.*`, `base.*`, `fetchmail.*`); reading shared credential
  stores; SQL, shell, infrastructure, sessions, proxies; private and dangerous methods.
- `server.py`: the agent gate runs right after the session is resolved — before the elevation,
  session and other control tools, so none of them can bypass it; `list_tools` shows an agent
  only its allowlist. Non-agent principals are unchanged.
- Tests: `tests/test_agent_security.py` (15); 5 mutations, each caught.

## [3.3.11] — 2026-09-30 — Telegram groups from the human's account

Decision: `specs/mcp-telegram-create-group/adr/0001`.

### Added — `telegram_create_group` (`telegram_group.py`)
- Creates a supergroup from the identified principal's Telegram account (Bot API cannot
  create groups), adds a bot as admin and the members, exports an invite link and returns
  the Bot API chat id (`-100…`). Members blocked by privacy are returned in `failed`
  (error or `missing_invitees`) instead of failing the call.
- `request_id` serves `l10n_bg_telegram_consult`: title, bot and members come from
  `l10n_bg_consult_payload`; Odoo is asked first, so a request that is not approved fails
  before any group exists; the group is linked back with `l10n_bg_set_group` and the bot
  sends the invitation to the client.
- `telegram_*` tools stay connection-free; the Odoo connection is resolved only for
  `request_id`. `Dockerfile` copies `telegram_group.py`.

## [3.3.10] — 2026-09-29 — the timesheet timer is Odoo's own

Decision and rejected alternatives: `specs/mcp-timesheet-timer/adr/0001`.

### Added — `odoo_timesheet_timer` (`timesheet_timer.py`)
- One tool, `action` = `start` / `status` / `stop` / `cancel`, driving the native
  Enterprise timer (`timer.timer`, `timesheet_grid`, Odoo 17–19). The MCP keeps no
  timer state: a timer started here is the one Odoo's web and mobile clients show.
- `start` creates a timesheet line for `task_id` (or `project_id`) and calls the
  native `action_timer_start`. If a timer already runs it returns what Odoo would
  stop or pause and asks for `confirm=true`.
- `stop` proposes the hours rounded by the company settings, measured on the
  server clock; it writes only with `confirm=true`. Odoo 18 task timers are closed
  through the native `project.task.create.timesheet` wizard.
- `cancel` discards a timer (and its empty line) without logging time, `confirm=true`.
- Availability is detected by `timer_start` on `account.analytic.line`: Community
  and Odoo 20 get a clear error, not a fallback.
- Methods returning `None`/a recordset fail over XML-RPC *after* commit
  ("cannot marshal"); only that fault is tolerated and the state is re-read.
- `Dockerfile` copies `timesheet_timer.py`.

## [3.3.8] — 2026-09-04 — the admin console gets a second factor, and the revision it forced

Decisions and the alternatives they beat are in ADR-0001…0004 under
`specs/mcp-admin-totp/adr/`.

### Added — TOTP for the admin console (`admin_ui.py`, `totp_core.py`)
- A user enrols from the new **Security** page (`/admin/security`): password
  re-challenge → QR / secret → confirming code → eight one-time recovery codes.
  The secret becomes active only once a code from the phone has proven it
  arrived — an unscanned QR cannot lock anyone out.
- Every path that issues a session now goes through one door (`_finish_login`):
  MCP password, Odoo re-authentication (the "forgot password" route) and
  one-time API-key redemption. With a factor enrolled the password alone
  yields a 5-minute pre-auth cookie and `/admin/totp`; the intent's side
  effects (setup flag, burning the key, the `default` connection autosave)
  wait for the code. Without that gate the Odoo password by itself would have
  reset the MCP password and walked around TOTP.
- Storage is the same file and encryption as MCP name-identify (3.3.0):
  `/data/users/<login>/totp.json`, Fernet off `MCP_KEY_PEPPER`. The RFC 6238
  maths moved into `totp_core.py`; `server.py` delegates to it with
  byte-for-byte identical output, so already-enrolled MCP secrets keep
  working. Recovery codes are stored as HMACs off the same pepper. The
  console's user directory keeps `@` in the name while the MCP principal
  drops it, so an e-mail login and a principal are separate profiles.
- Replay guard per step, lockout after 5 wrong codes (300 s); failed codes
  also count toward the login lockout.
- `MCP_ADMIN_REQUIRE_TOTP=admins|all` — users in scope without a factor are
  held on the Security page (pages redirect, APIs answer 403
  `totp_enrollment_required`) until they enrol; disabling is refused. Off by
  default. Enforced by a middleware over **all** routes under the prefix,
  including the backup and filestore extensions.
- Users page: 2FA column; an admin can reset a user's factor (lost phone, no
  recovery codes). Recovery for the last admin is server-side: delete
  `/data/users/<login>/totp.json` on the volume.
- New audit events (`admin_audit.log`): `login_totp_pending`, `totp_fail`,
  `totp_enroll_begin`, `totp_enroll`, `totp_disable`, `recovery_code_used`,
  `recovery_codes_regenerated`, `user_totp_reset`, `password_change`,
  `sessions_revoke_others`; `login_ok` now carries `second_factor`. Never the
  secret or a code.

### Fixed — admin console revision
- One-time API keys claimed "valid 7 days" but `api_key_expires` was written
  and never read — they were valid forever. Refused after expiry now (the
  failed attempt does not burn the key; the admin issues a new one).
- A session obtained by redeeming a key could already use `/api/connections`
  before any password was set. `setup_pending` sessions now reach only the
  setup page and its API (403 `setup_required` elsewhere).
- The console mounted with the built-in placeholder session secret when
  neither `MCP_SECRET_TOKEN` nor `MCP_ADMIN_SESSION_SECRET` was set — anyone
  who read the source could sign a session cookie. It now refuses to register
  its routes and logs why.
- `DATA_DIR` was hard-coded to `/data` while `server.py` honours the env var;
  the two could write to different roots. Same env var now.
- Login lockout counted only per IP: behind a shared NAT/proxy one attacker
  locked everybody, while rotating addresses locked nobody. The per-account
  lockout is checked alongside.
- Connection URL / DB / alias were injected into the dashboard and the
  connections page unescaped (self-XSS via an imported `connections.json`).
  Escaped on both sides.
- "Change password" was an `alert()` stub. Real change now (current password,
  plus the code when enrolled) that revokes the other sessions; active sessions
  are listed on the Security page with "close the others".
- `datetime.utcnow()` deprecation in the audit writer.

### Changed
- `Dockerfile` copies `totp_core.py`. No new dependencies — `cryptography`,
  `segno`, `itsdangerous` and `argon2-cffi` were already required.
- 21 new tests: `tests/test_admin_ui_totp.py` (20) drives the console through
  Starlette's TestClient on a frozen clock; `tests/test_totp.py` pins the
  server helpers to `totp_core`.

### Found, not changed
- `_client_ip` trusts `X-Forwarded-For` unconditionally. Behind cloudflared
  that is the only source, but a caller reaching port 8084 directly can spoof
  it to dodge the IP lockout / allowlist. Needs a trusted-proxy list.
- `admin_backup` / `admin_filestore` accept `MCP_ADMIN_TOKEN` in place of the
  password for the destructive re-challenge, compared with `==`.
- `_validate_odoo` disables TLS verification (the documented TOFU gap).
- `is_admin` is frozen in the session at login for up to 7 days.


## [3.3.7] — 2026-08-16 — the server's landing page carries the right owner

Cosmetic only; no behaviour, API or auth change. The landing page served on `/`
still introduced itself as BL Consulting in the `<title>`, the navbar brand and
the footer, and linked to `bl-consulting.net`. BL Consulting holds no rights to
this code — the rights holder is Терарос Комерс ЕООД — so the page now says so.
The `Website` link is replaced by the author's GitHub profile.

The hero background is still fetched from `bl-consulting.net` (the image is
live). Replacing it needs a new address; a broken URL would silently leave the
hero without a background.

Same pass fixed the `LABEL maintainer` on nine Dockerfiles, `gateway/landing.html`,
`tools.html`, the READMEs, the docs and the Windows installer's `Publisher`.

## [3.3.6] — 2026-08-10 — close the anonymous OAuth bypass; stop leaking credentials

The 2026-08-02 authN audit found a chain that worked from the bare internet with
no credentials at all: `POST /oauth/register` is public and hands out a
`client_id`/`client_secret`, `POST /oauth/token` with
`grant_type=client_credentials` turns that pair into a minted Bearer, and
`_check_auth` accepts that Bearer on `/mcp`. The strict per-tool session gate
kept the blast radius to non-connection tools plus `identify` bootstrap — the
attacker got the door, not the safe — but the whole class closes here.

The fix is **hardening, not a kill switch**: the claude.ai native connector needs
OAuth and must keep working. Its live flow (captured 2026-08-09) uses
`authorization_code` with PKCE `S256` and never touches `client_credentials`, so
both locks below leave it untouched. 30 days of logs showed zero legitimate
`client_credentials` use. See ADR-0001 in `specs/mcp-oauth-hardening/`.

- **`client_credentials` is refused by default.** `MCP_OAUTH_ALLOW_CLIENT_CREDENTIALS=1`
  restores the old behaviour without a rebuild. This alone breaks register→token→`/mcp`.
- **PKCE S256 is mandatory on `/oauth/authorize`.** A request with no
  `code_challenge` is rejected (`MCP_OAUTH_REQUIRE_PKCE=0` to opt out), and
  anything other than `S256` is refused rather than silently downgraded.
  `/oauth/token` now verifies `code_verifier` against the challenge bound at
  issuance, so an intercepted code is useless on its own.
- **OAuth metadata tells the truth.** `/.well-known/oauth-authorization-server`
  and `/oauth/register` advertise `client_credentials` only when it is actually
  enabled, so clients negotiate correctly instead of failing at `/token`.
- **`/metrics` now requires auth.** It was anonymously readable and exposed tool
  names, call counts and tenant codes — free reconnaissance.
- **`who_am_i` no longer returns live secrets.** It echoed `active_details`
  verbatim, including the Odoo `api_key` and the nested `portainer.token` in
  cleartext, into every caller's context, transcript and log. Secrets are masked
  as `<set>`; an empty value stays empty, so "no key" and "key present" remain
  distinguishable. Redaction is a deep copy — the connection store is untouched.

## [3.3.5] — 2026-07-21 — publisher isolation keyed by phone, not principal

The publisher-isolation guard added in 3.3.x only protected the publisher's *own*
principal. A **different** principal could still call `telegram_auth` with the
publisher's phone — which logs the account in a second time and makes Telegram
revoke one of the two auth keys. Observed live on 2026-07-21: principal `teolino`
had bound its own Telethon session to `rosen`'s `+359886100204`, and at 08:38:42
UTC that key died with `RpcError(401, AUTH_KEY_UNREGISTERED)`. The reported
symptom — "Telethon on the server is down, restart the send client" — was wrong
on every count: Telethon kept streaming throughout, and a restart cannot revive a
server-side-revoked key. See ADR-0001 in `specs/mcp-telegram-publisher-isolation/`.

- `telegram_auth` now refuses a phone that is another principal's eager publisher.
  **No `force` escape** on this path: a tenant principal has no legitimate reason
  to log in someone else's Telegram account, and the session file would land in
  the caller's user dir (tenancy breach). Matching is on the sanitized tag, so
  `+359…` and `359…` are the same account.
- `telegram_configure` now refuses to change `api_id` under a running publisher
  of the same principal (an auth key is bound to its api_id — rewriting it kills
  the key instantly, with no login and no warning). `force=True` for the operator.
- The pre-existing own-principal re-auth block is unchanged.
- Both blocks log a `WARNING` naming the caller, so the next occurrence is
  greppable instead of surfacing as "Telethon is broken".

Not covered: this does **not** grant Telegram to a principal without a publisher
(`MCP_NO_TELEGRAM_PHONE` stays) — that is a separate access decision.

## [3.3.4] — 2026-07-20 — supervisor sidecar transport (Cloudflare-fronted hosts)

Adds a second transport to `supervisor_deploy` that `exec`s into an **already
running** toolbox container instead of creating a one-shot one. Needed for hosts
whose Portainer sits behind a Cloudflare tunnel: the bodyless
`POST /containers/{id}/start` gets re-chunked in transit, so Docker >= 29 reads
`ContentLength=-1` as a non-empty body and rejects it with HTTP 400
(`non-empty request body removed in v1.24`). Every bodied request — create, exec,
archive — passes cleanly. See ADR-0002. The 400 was diagnosed live on
`mozu`/ic-intracom.bg (Docker 29.6.2 in Proxmox LXC CT20010); the sidecar path
itself is not yet exercised against that host.

- `supervisor.transport` on the alias: `auto` (default) | `sidecar` | `oneshot`.
  Under `auto`, the presence of `supervisor.sidecar` selects the sidecar path, so
  existing aliases (e.g. `odoo-dev-server`) keep the proven one-shot behaviour.
- `supervisor_sidecar_status(target)` — read-only liveness check for the alias's
  sidecar; returns the one-time `docker run` bootstrap line when it is missing or
  stopped. The sidecar is deliberately **not** started from the MCP: starting a
  container is the very operation the tunnel blocks, so it stays a one-off manual
  step by the operator.
- One-shot path now pins `LogConfig: json-file`; on hosts using another log driver
  `GET /containers/{id}/logs` returned 0 bytes and runs looked silent.
- Op ledger records now carry `transport`.

The one-shot transport is retained for this release and will be removed once the
sidecar path has proven itself in production.

## [3.3.3] — 2026-07-18 — supervisor_deploy reads per-user connections

`supervisor_deploy._load_entry` now also scans the per-user connection store
(`/data/users/*/connections.json`) after the static global candidates, matching
how the deployed gateway actually stores connections (there is no global
`/data/connections.json` in the multi-tenant deployment). Admin-gated, so scanning
all users for the alias is acceptable. Also tolerates both flat `{alias:{}}` and
wrapped `{connections:{alias:{}}}` shapes. Unblocks `supervisor_status(target)` for
aliases that live only in a per-user store (e.g. `mozu`).

## [3.3.2] — 2026-07-17 — Supervisor remote control (Portainer one-shot)

New admin tool group `supervisor_deploy` (`supervisor_status`, `supervisor_run`,
`supervisor_history`) for remotely driving the Odoo addons orchestrator
(`supervisor.py`) via the **Portainer Docker API** — for hosts reachable only
through Portainer (no outbound SSH). Runs the `supervisor-19.0-slim` toolbox image
as a one-shot container (pull → create → start → wait → logs → remove).

- `supervisor_status(target)` — read-only git drift report (`--github-status`;
  supervisor returns before any symlink/pip/chown, verified).
- `supervisor_run(target, mode, dry_run)` — modes status|github_update|github_sync|
  oca|ee|force|init; destructive modes are **DRY-RUN by default** (plan only) unless
  `dry_run=false` + `MCP_SUPERVISOR_DRY_RUN=0`.
- Admin-principal gated (server.py) + USER-blocked (tool_security). Per-alias config
  via a `supervisor` block (image, conf_path, binds, endpoint_id) in connections.json,
  Portainer creds from the alias `portainer` block. Audit ledger
  `supervisor_deploy_ops.jsonl`.
- Note: no per-action TOTP exists in the codebase; DRY-RUN-default + admin gate +
  the alias `read_only` flag are the guard for destructive modes.

## [3.3.1] — 2026-07-11 — TOTP enrol returns a QR code

`identify_totp_enroll` now renders the `otpauth://` URI as a scannable QR so any
client can display it — no manual QR generation. Two new result fields (best-effort):
- `qr_ascii` — plain-text unicode half-block QR (terminal / text chat; scans best on
  a light background).
- `qr_svg` — `data:image/svg+xml;base64,…` for web clients to render inline/in an artifact.

`otpauth_uri` + `secret` remain for manual entry. Uses `segno` (pure-Python, no system
deps, now pinned in requirements); if segno is ever missing the QR fields are simply
omitted and enrol still works. No change to verification, storage, replay/rate-limit,
or the identify flow.

## [3.3.0] — 2026-07-11 — TOTP two-factor for name-identify

Makes `identify(name=...)` safe for a profile that holds real credentials by
gating it behind an authenticator-app second factor (TOTP, RFC 6238). Previously
a name-only identify on a profile with saved connections was refused outright
(unless `MCP_ALLOW_NAME_IDENTIFY=1`); now a principal can opt in per-profile and
name-identify becomes: `identify(name)` → `totp_required` → `identify_verify_totp(code)`.

- New tool `identify_verify_totp(code, name?)` — second step of name-identify.
  Verifies the 6-digit code and binds THIS session to the principal
  (`principal_src="identify"`, satisfying the session-store CHECK constraint).
  Reachable by a `not_identified` session and dispatched **before** the security
  gate, like `identify_with_token` (it must be, to bootstrap identity). The target
  name is remembered from the prior `identify(name)` via a `session_state` pending
  intent (namespace `web`, key `totp_pending`); pass `name` explicitly to override.
- New tools `identify_totp_enroll(force?)`, `identify_totp_status`,
  `identify_totp_disable` — manage the factor for YOUR already-identified profile
  (enrolment requires an already-authenticated session, so nobody can arm a factor
  on a profile they don't control). Enrol returns an `otpauth://` provisioning URI
  + base32 secret shown ONCE.
- `identify(name)` change: when the named profile is TOTP-enrolled, a name-only
  identify no longer binds — it returns `status:"totp_required"` and stashes the
  pending intent. Non-enrolled profiles are unchanged (impersonation guard /
  `MCP_ALLOW_NAME_IDENTIFY` behave exactly as before). Unified-auth identify is
  unaffected (identity comes from the Bearer key, not the name).
- Security: TOTP secrets stored per-principal at `/data/users/<principal>/totp.json`
  (0600, atomic write), **Fernet-encrypted** off `MCP_KEY_PEPPER` (reuses
  `secrets_registry` crypto) — **fail-closed** when the pepper is unset/weak.
  Verification accepts ±1 step (±30s) clock skew, guards against replay
  (a used step can't be reused) and rate-limits (5 consecutive fails → 5-min
  lockout). Codes/secrets are never logged; enrol/verify/disable audited to
  `/data/totp.audit.log`. Gated by `MCP_DISABLE_FEATURES=totp`.
- Deps: `cryptography` is now pinned in requirements (was optional/unpinned).

## [3.2.1] — 2026-07-08 — Fix: identify_with_token session-store constraint

`identify_with_token` (3.2.0) bound the session with `principal_src="session_link_token"`,
which violates the session-store CHECK constraint (`principal_src IN ('unified_auth',
'identify')`) → the bind raised and the session stayed `not_identified`. Caught by an
end-to-end OAuth simulation (the offline unit test used a stub store without the
constraint). Fix: bind as `principal_src="identify"` (token-identify is an identify
variant); the token channel is still recorded via `bound_via` in the result and as the
audit `via` field.

## [3.2.0] — 2026-07-08 — Token-based identify (no URL/header change)

Follow-up to 3.1.0: some headless clients (claude.ai Cowork connectors) connect
via the shared OAuth/secret_token and land `not_identified` — and their connector
URL cannot be changed to a `/l/<token>/mcp` link (OAuth discovery normalizes to
the origin). This adds a second delivery channel for the SAME session-link token
that keeps the existing connector untouched.

- New tool `identify_with_token(token)` — binds THIS session to the token's
  principal (persisted on the session row, like `identify`) and activates the
  bound connection (like `user_connection_activate`), so Telegram/Google resolve
  to the principal and `odoo_*` target its Odoo. The api_key never leaves the
  server. Reuses the 3.1.0 token store, so one token works both as a `/l/<token>`
  URL and via this tool. Exposed to `not_identified` sessions and dispatched
  before the role gate (it must be, to bootstrap identity); still only reachable
  by a session already authenticated at the HTTP layer (unauth → 401 upstream).
  Refuses to rebind a session already bound to a different principal. Audited to
  `session_links.audit.log` as an `identify` event (never the raw token).
- Usage (Cowork): keep the existing connector; add one line at task start —
  `identify_with_token("<token>")` — then proceed with Telegram/Odoo.

## [3.1.0] — 2026-07-08 — Pre-authenticated session links

Enables headless MCP clients that cannot attach custom request headers —
notably scheduled/cloud "Cowork" sessions on claude.ai — to authenticate as a
chosen principal. Such clients previously landed unauthenticated, so the
Telegram morning-brief delivery (bound to principal `rosen`) never fired.

- New URL scheme `https://<host>/l/<token>/mcp`: the ASGI layer resolves the
  token server-side to a stored binding `{principal, connection}` and injects
  that connection's unified-auth headers (`Authorization: Bearer <api_key>` +
  `X-Odoo-Url/Db/Login`), then rewrites the path to `/mcp` and proceeds through
  the normal auth path. The client never holds the Odoo api_key — it stays in
  the principal's server-side `connections.json`; only the URL travels.
- New tools (any authenticated principal; owner-scoped, admins may target
  others): `session_link_provision(connection, label?, ttl_days?, principal?)`,
  `session_link_list`, `session_link_revoke(id)`, `session_link_rotate(id)`.
- Security: token is 256-bit (`secrets.token_urlsafe(32)`), stored only as a
  sha256 hash in `/data/session_links.json` (0600) and shown ONCE at provision.
  Every use is audited to `/data/session_links.audit.log` (0600) by link id +
  resolved principal + source ip — the raw token is never written to any log.
  Only `/mcp`, `/sse`, `/messages*` suffixes are honoured (no path smuggling);
  invalid/expired tokens return an opaque 404. Rotate invalidates the old URL.

## [3.0.7] — 2026-06-13 — Telegram file transfer

Closes the gap that the Telegram MCP could only send/read text — no way to
deliver a config ZIP or document, forcing out-of-band workarounds.

- `telegram_send_file(chat, path, caption?, reply_to?)` — send a file/document.
  The source path is confined to `MCP_DOWNLOAD_ROOT` (default /data/downloads)
  via `_safe_save_path`, so arbitrary host files can't be exfiltrated.
- `telegram_download_media(chat, message_id, filename)` — download a message's
  media into `MCP_DOWNLOAD_ROOT` (same TOCTOU-safe confinement as other
  file-writing tools).
- Service layer: `TelegramService.send_file` / `download_media` (Telethon
  `send_file` / `download_media`).

## [3.0.6] — 2026-06-12 — SINGLE_CONNECTION activation guard

Fixes the silent wrong-target incident (2026-06-12): on a stack with
`SINGLE_CONNECTION=true`, `user_connection_activate` returned "activated"
while `_conn()` kept routing every `odoo_*` call to the global `default`
connection — writes could land on a different client's production.

- `user_connection_activate` now refuses with `MCP_SINGLE_CONNECTION` on
  single-connection deployments instead of lying "activated".
- `identify` skips the (meaningless) session auto-activate under
  `SINGLE_CONNECTION`, and an auto-activate failure is now reported to the
  caller (`activation_failed` + hint) instead of only a server-side WARNING.

Ops note (master, 2026-06-12): removed `SINGLE_CONNECTION=true` and
`MCP_ALLOW_NAME_IDENTIFY=1` from the multi-user master compose; archived the
stale global `/data/connections.json` (default → twbulgaria).

## [3.0.0] — 2026-06-10 — integrator platform GA

Promotes the v3 integrator track to GA. Security GA-gate (B.0: 6 catastrophic
multi-tenant holes closed — fail-closed role default, odoo_execute read-only
allowlist, SQL data-modifying-CTE full-AST scan, per-session tenant + elevation,
provision_* admin-principal gate, credential-read tier) plus the full
implementator suite: fleet manager (B.1), secrets registry (B.4), module deploy
pipeline (B.2), client onboarding wizard (B.3), backup/DR (B.5), health monitor
(B.6), session handoff (A/B.8), tenant migration assess (B.7), and the
tg_listen runbook helper. All admin-mutating tools DRY-RUN by default +
admin-principal gated. Merged with the parallel Centrifugo + claude-terminal
2.26.0a security line. 449 tests passing. Caveat: live-infra paths
(Portainer/ssh/S3/Centrifugo) unit-mocked, not yet validated in production.

## [3.0.0-alpha.6] — 2026-05-04 — QA T3 batch + T4-4 leak tightening

Closes the T3 set surfaced by the alpha.3+alpha.4 QA review,
plus T4-4 (audit log key prefix). Test suite expanded from 112
to 121 cases.

### Fixed
- **T3-1: OAuth open-redirect → code leak.** `/oauth/authorize`
  now validates `redirect_uri` against `MCP_OAUTH_REDIRECT_URIS`
  (CSV; entries ending `/` match by prefix, others by exact).
  Empty allowlist + `MCP_OAUTH_REDIRECT_URIS_STRICT=1` rejects
  all (production stance). Empty + non-strict accepts with a
  one-time warning (dev legacy). Previously any third-party
  redirect_uri received a one-shot code in `code=` query — even
  with the redirect_uri-binding check at `/token`, an attacker
  controlling both authorize-time and token-time hops could pull
  the code.
- **T3-2: `_safe_save_path` symlink TOCTOU window.** New
  `_open_for_write_nofollow()` helper opens with
  `os.O_WRONLY|O_CREAT|O_TRUNC|O_NOFOLLOW` so a symlink swap
  between `_safe_save_path` resolution and the actual write
  raises `ELOOP`. Applied to all 8 `save_path` callsites.
- **T3-3: `record_backup` `include_related` cardinality cap.**
  Pre-flight `search_count` per related model; reject if it
  exceeds `MCP_RECORD_BACKUP_MAX_RELATED` (default 5000). Pass
  `limit=cap` to the actual `search`/`search_read` as a second
  guard. Closes memory blowup vector via permissive related
  domains.
- **T3-6: `oauth_client_secret` startup warning.** When
  `MCP_OAUTH_CLIENT_SECRET` is unset and inherits
  `MCP_SECRET_TOKEN`, log a `[OAuth]` warning at startup —
  `client_credentials` grant otherwise provides no isolation.
- **T4-4: audit log key-prefix leak.** `_truncate_key()` helper
  replaces `api_key[:18]+"…"` with `api_key[:8]+"…"+api_key[-4:]`.
  Previous form leaked the entire `mcpv3_<key_id>_` prefix —
  enough to look up specific key records if the audit log is
  exfiltrated. Applied at both `_provision_handler` and
  `_destroy_handler` invalid-key paths.

### Tests
- 9 new pytest cases (T3-1 allowlist semantics, T3-2 NOFOLLOW
  symlink rejection, T4-4 truncation forensics + leak proof)
- Total: 121/121 PASS

### New env flags
- `MCP_OAUTH_REDIRECT_URIS` — CSV allowlist (prefix or exact)
- `MCP_OAUTH_REDIRECT_URIS_STRICT` — `1` rejects empty allowlist
- `MCP_RECORD_BACKUP_MAX_RELATED` (default 5000)

### Still deferred
- T3-4: OAuth code dict cleanup contention (non-issue at scale)
- T3-5: HIBP k-anonymity password check (Phase 2; needs
  external API integration)
- Phase B provisioning: `/provision/resume`, `Idempotency-Key`,
  reaper cron

## [3.0.0-alpha.5] — 2026-05-04 — QA review fixes (T2 batch)

Internal QA review of alpha.3 + alpha.4 commits surfaced six T2
issues. No T1 deploy-blockers; primitives (hmac.compare_digest,
atomic OAuth code consumption, body cap, regex validation, rate
limiter math) confirmed correct. This batch closes the T2 set.

### Fixed
- **T2-1: async event loop blocking** — `provisioning_engine.provision`
  and `.destroy` are sync httpx calls (Portainer + Cloudflare API)
  that previously blocked the uvicorn event loop for 5–60 s while
  `/health`, `/mcp`, OAuth requests stalled. Wrapped in
  `asyncio.to_thread(...)` (mirrors the `sql_executor` pattern at
  `server.py:4536`).
- **T2-2: `tool_security` substring false positives** — dropped the
  `DANGEROUS_METHOD_SUBSTRINGS = ("upgrade","install","uninstall")`
  scanner that blocked legitimate methods like `pre_install_hook`,
  `action_install_check`, `_uninstall` callbacks. Expanded
  `DANGEROUS_METHOD_EXACT` with explicit allowlist of the actual
  module-lifecycle methods on `ir.module.module` (button_install,
  button_immediate_*, module_install/upgrade/uninstall/download,
  search_modules) plus method-invocation chain (`execute`,
  `execute_kw`).
  - 15/15 verification cases pass (false positives cleared, true
    positives preserved, admin bypass intact).
- **T2-4: internal-host substring confusion** — replaced
  `"qdrant:" in url` / `"localhost" in url` substring checks in
  `_check_internal_services_auth` with `urlparse(url).hostname`
  exact match against `{qdrant, ollama, localhost, 127.0.0.1, ::1}`.
  Closes the false-positive `http://qdrant:6333.evil.com` and
  `http://localhost.attacker.com` cases.
- **T2-5: audit-log rotation race** — concurrent `_audit()` callers
  could race on `_rotate_audit_log` rename, leaving `.log.{i}`
  shifted twice. Added module-level `_audit_lock` (and parallel
  `_ledger_lock`) serializing rotate+write atomically. Multi-worker
  deployments would still need `fcntl.flock`; single-worker uvicorn
  default is now safe.
- **T2-6: trusted-internal bypass + reverse proxy** — when CF
  tunnel / nginx forwards `X-Forwarded-For`, attacker on public
  internet appears as `127.0.0.1` (proxy loopback) and bypasses
  rate limit + lockout. New `_client_ip_for()` helper honours
  XFF **only** when the immediate hop (`req.client.host`) is
  itself in `_TRUSTED_NETS`. Takes the leftmost XFF entry as the
  original client. Fixes the production-behind-proxy threat model.

### Notes
- T2-3 (cookie redaction in debug log not affecting Starlette session
  resolution) confirmed safe by QA — no code change. Cookie header
  reads happen via `Request.headers.get(...)` from raw scope, not
  the redacted log dict.

### Deferred (T3 batch — next iteration)
- T3-1: OAuth `redirect_uri` allowlist (open-redirect → code leak)
- T3-2: `_safe_save_path` symlink TOCTOU (`O_NOFOLLOW`)
- T3-3: `record_backup.include_related` cardinality cap
- T3-4: OAuth code dict cleanup contention (non-issue at scale)
- T3-5: HIBP k-anonymity password check
- T3-6: startup warning when `oauth_client_secret == secret_token`

## [3.0.0-alpha.4] — 2026-05-04 — Provisioning hardening

### Security (provisioning surface)
- **Rate limiting** per-IP token bucket on `/provision` (5/min) and
  `/destroy` (10/min). Failed-auth lockout: 20 fails in 1h trips a
  1h IP block. Internal Docker networks (RFC 1918 minus 192.168/16)
  bypass via `ipaddress` module + `MCP_TRUSTED_INTERNAL_NETS` env
  override. 192.168.0.0/16 is **deliberately excluded** — that range
  is residential LAN, common source of unintended public traffic.
- **Body size cap** of 4 KB on both endpoints (env:
  `MCP_PROVISION_BODY_MAX`). Rejects declared `Content-Length`
  exceeding cap before reading; streams with hard cap as defence
  against chunked-encoding bypass. Mitigates memory DoS via huge
  JSON payloads.
- **Strict input validation**: regex + length caps for
  `email` (RFC 5322 lite, ≤254), `slug` (alphanumeric + dash/
  underscore, ≤50), `vat` (2-letter country prefix + alphanumeric,
  ≤14), `anthropic_api_key` (`sk-ant-` prefix, 27-207 chars),
  `client_id`. Rejects shell injection in slug, path traversal in
  email, malformed VATs.
- **NIST 800-63B password policy**: length-only (≥14, ≤256), reject
  zero-entropy degenerates (`<4 distinct chars`). Composition rules
  (force upper+lower+digit+symbol) **removed** — industry-deprecated
  pattern that increases user burden without measurable strength gain.
  Future: HIBP k-anonymity check.
- **Atomic state — Stripe-pattern roll-forward**: when Stage 2
  (tenant key issuance) fails after Stage 1 (stack provisioned), now
  returns **HTTP 409** with structured `{status: "partial",
  request_id, client_id, mcp_url, retry_endpoint:
  "/provision/resume"}` instead of 500. Auto-rollback was rejected
  per AWS Step Functions saga + brandur.org idempotency guidance —
  unsafe when Stage 1 is idempotent on `client_id` and may be a
  re-use of a legitimate prior provision. Caller should retry only
  Stage 2 via `/provision/resume` (Phase B endpoint).
- **Append-only provisioning ledger** at
  `/data/provisioning_ledger.jsonl`. One JSONL row per stage
  transition (`started`, `stage1_done`, `stage2_done`, `complete`,
  `partial`, `failed`). This is the recovery-state store that
  `/provision/resume` and the reaper cron will read. Tail-friendly,
  operator-readable.
- **Audit log size-based rotation**: at 50 MB, rotates to `.log.1`
  through `.log.5` (env: `MCP_AUDIT_LOG_MAX_BYTES`,
  `MCP_AUDIT_LOG_KEEP`). Closes audit log unbounded growth gap.
- **`request_id` propagation**: every audit + ledger row tagged with
  16-byte hex token. End-to-end correlation for operator debugging.

### Deferred to Phase B
- `/provision/resume?request_id=` endpoint (read ledger, retry only
  failed stage)
- `Idempotency-Key` request header (RFC draft / Stripe-style 24h
  response cache, race-free for concurrent VAT calls)
- Reaper cron for `status=partial AND age >24h` (alert / destroy)

### New env flags
- `MCP_TRUSTED_INTERNAL_NETS` — CSV of CIDRs to bypass rate limit
- `MCP_PROVISION_BODY_MAX` (default 4096)
- `MCP_PROVISION_FAIL_THRESHOLD` (default 20)
- `MCP_PROVISION_FAIL_WINDOW_SEC` (default 3600)
- `MCP_PROVISION_LOCKOUT_SEC` (default 3600)
- `MCP_PROVISION_MIN_PASSWORD_LEN` (default 14)
- `MCP_PROVISION_MAX_PASSWORD_LEN` (default 256)
- `MCP_AUDIT_LOG_MAX_BYTES` (default 50 MB)
- `MCP_AUDIT_LOG_KEEP` (default 5)
- `PROVISIONING_LEDGER_FILE` (default /data/provisioning_ledger.jsonl)

## [3.0.0-alpha.3] — 2026-05-04 — Phase 1 RPC hardening (audit T1+T2+T3)

(VERSION file backfill — commit `027ded2` shipped this bump in the
message but did not update the VERSION file. Recorded here for
release-history completeness.)

### Security
- **Sensitive header redaction** on `/mcp` and `/oauth/*` debug log
  (Authorization, X-Api-Token, X-Odoo-Api-Key, cookie,
  x-admin-rechallenge, X-Bridge-Token): first/last 4 chars only.
- **`hmac.compare_digest`** replaces `==` in Bearer / admin token
  comparison at 4 sites (`/mcp` Bearer fallback, `/admin/memory`,
  filestore, customs).
- **`_safe_save_path()`** helper confines all `save_path` tool
  operations under `MCP_DOWNLOAD_ROOT` (default `/data/downloads`);
  rejects `..` traversal and absolute paths outside root. Applied to
  8 callsites (attachment_download, web_report, public_access_*).
- **`record_backup` ids cap** (default 1000, env
  `MCP_RECORD_BACKUP_MAX_IDS`).
- **`_xmlrpc_validate`** enforces TLS verify when URL is in
  `ALLOWED_ODOO_URLS` or `MCP_TLS_VERIFY_ALWAYS=1`. Self-signed dev
  servers stay lax by default.
- **One-shot OAuth authorization codes** (60s TTL, redirect_uri-
  bound, single-use) replace `code=secret_token` leak.
  `client_credentials` grant uses `hmac.compare_digest` on both
  client_id and client_secret.
- **Startup security checks**: `_check_secrets_perms` refuses
  group/world readable secret files (strict mode);
  `_check_internal_services_auth` warns/fails when Qdrant/Ollama
  appear external without auth.

### Tool security
- **`DEFAULT_PROTECTED_FROM_WRITE`**: 21 system models
  (res.users/groups, ir.module.module, ir.config_parameter,
  ir.actions.server, ir.cron, ir.mail_server, account.* core).
- **`DANGEROUS_METHOD_SUBSTRINGS`**: upgrade/install/uninstall.
- **`DANGEROUS_METHOD_EXACT`**: execute/execute_kw/module_*.
- **`is_protected_execute`** extended with 5 deny reasons.
- **`is_protected_write_create`** gates `odoo_write`/`odoo_create`
  on PROTECTED_FROM_WRITE for non-admin role.

### Production override
- New `docker-compose.prod-secure.yml`: `ports: []` for Qdrant and
  Ollama (backend-only); strict env flags
  (`MCP_TLS_VERIFY_ALWAYS=1`, `MCP_CHMOD_BOOT_CHECK=strict`,
  `MCP_INTERNAL_SERVICES_STRICT=1`).

## [3.0.0-alpha.2] — 2026-05-04 — RBAC API keys

### Security (BREAKING for legacy keys)
- `api_key_manager.py` — RBAC schema: every key now carries `role`
  (admin/tenant), `scope` (`["*"]` for admin, list of `client_id` for
  tenant), and `capabilities` (`provision/destroy/read/issue_keys`).
- Plaintext key format changed to `mcpv3_<key_id_hex>_<random>` — the
  prefix permits **O(1) lookup** on verify (no scan over all records,
  no DoS surface from argon2-on-every-call).
- Replaced argon2id with **HMAC-SHA256 + server-side pepper** (env var
  `MCP_KEY_PEPPER`, ≥32 chars). Without the pepper, all verifies fail
  closed. Argon2 is intended for low-entropy passwords; for 256-bit
  random tokens HMAC is the correct primitive and orders of magnitude
  faster.
- Legacy argon2 records are **rejected on verify** (no silent
  back-compat). Operators must run `migrate_legacy_keys.py` (force
  revoke) and re-issue replacements via `provision_issue_api_key`.
  Auto-promotion was deliberately not implemented — it would convert
  a leaked old key into max privilege.

### Provisioning API
- `/provision` requires the caller's key to have the `provision`
  capability. On success, the response now also includes a freshly
  issued `tenant_api_key` scoped to the new `client_id` with
  `destroy`-only capability. The client stack stores this for future
  teardown without needing the operator's admin key.
- `/destroy` requires the `destroy` capability. **Tenant-role keys
  must include `client_id` in the body** and that id must match the
  key's bound scope; admin-role keys may pass any of `slug`/`vat`/
  `client_id`. Successful destroy from a tenant key auto-revokes the
  key (one-shot teardown).

### Tooling
- `provision_issue_api_key` admin tool gains optional `role`,
  `scope_csv`, `capabilities_csv` parameters. Default still issues an
  admin key (back-compatible at the call site).
- New file: `migrate_legacy_keys.py` — one-shot operator script.

### Added — Memory-driven weekly timesheet tools (2026-05-02)
- New `timesheet_engine.py` module — scans memory progress files
  (`project_*`, `session_*`, `qa_plan_*`, `roadmap_*`) within a week,
  resolves each to an Odoo `project.project` via frontmatter
  (`project_id` / `project_name`), filename keyword, or body keyword
  scan against a built-in keyword map (Алпинтер, Теолино, Tri-Wall,
  Полигруп, СОЛИД 55, MRP Design Matrix, …), estimates hours from
  explicit time markers (`Xh`, `Xч`) or content density (1h base + 0.5/1h
  bonus for long entries, capped at 4h/file/day), and proposes missing
  `account.analytic.line` entries. Idempotent — already-logged hours
  are subtracted before proposing.
- New tool `odoo_timesheet_from_memory` — proposes (and optionally
  creates with `dry_run=False`) timesheet entries for the configured
  week. Returns per-day per-project breakdown and the list of
  unresolved memory files (no project match).
- New tool `odoo_timesheet_weekly_report` — read-only weekly summary
  combining logged hours (per-day, per-project, raw lines) with the
  unresolved-file list and missing proposals from the engine.

## [3.0.0-alpha.1] — 2026-04-29 — `/destroy` endpoint LIVE

Released and deployed to `mcp.odoo-shell.space`. Image:
`vladimirovrosen/odoo-rpc-mcp:3.0.0-alpha.1` + `:next` (also `:latest` if
adopted by main).

### Added — v3 self-service tear-down (`POST /destroy`)
- New HTTP endpoint `POST /destroy` (companion to `/provision`) — invoked
  by lifecycle automation (try-shop expiry cron, manual ops) to remove
  a previously provisioned stack. Same per-tenant API key auth as
  `/provision` (`api_key_manager.verify`).
- New `provisioning_engine.destroy(slug_hint=..., vat=..., client_id=...)`
  orchestrator:
  - Resolves the target via VAT (preferred) → client_id → slug_hint.
  - Best-effort Cloudflare cleanup: `remove_tunnel_ingress(hostname)`
    first (so a stranded host can't 502), then `delete_dns_record`
    using the `record_id` saved in state.
  - Portainer DELETE by `stack_id` (saved in state since this release)
    or by name lookup as fallback for legacy state records.
  - Idempotent — second call returns `{"status": "already_destroyed"}`.
  - `not_found` for unknown slug returns HTTP 404; engine crashes 500.
  - DRY_RUN preserved for safe testing — same env-var contract as
    `provision()`.
- `provision()` now persists `portainer_stack_id` in the state record
  so future `/destroy` calls don't need a stack-list lookup.
- Audit log records emitted as `DESTROY_STARTED / DESTROY_COMPLETED /
  DESTROY_NOOP / DESTROY_FAILED / DESTROY_REJECTED` in
  `/data/provisioning_audit.log`.
- ASGI dispatch widened from `path == "/provision"` to
  `path in ("/provision", "/destroy")`.
- Smoke-tested DRY_RUN: provision → destroy → second-destroy
  (idempotent) → ghost-destroy (404). All four scenarios pass.

### Fixed — `mcp_terminal_get_config` (port от v2.25.1+v2.25.2)
- Tool четеше несъществуващи env vars (`MCP_CLIENT_TOKEN`, `MCP_API_KEY`,
  `MCP_PUBLIC_URL`) → ZIP-овете излизаха с празни ключове за всеки tenant.
- Сега чете реалните deployment env names (`MCP_SECRET_TOKEN`,
  `MCP_ADMIN_TOKEN`, `MCP_OAUTH_CLIENT_ID`), с legacy per-tenant overrides
  като escape hatch и Cloudflare DNS (`mcp-{slug}.mcpworks.net` /
  `terminal-{slug}.mcpworks.net`) като auto-derived default.
- Нов `_env_chain()` helper различава "env unset" (`None`) от "explicitly
  empty" (`""`) — позволява `CLAUDE_TERMINAL_URL=` в compose да потуши
  auto-derive (за VPN-only deploy-и без публичен terminal host).
- `include_anthropic` default `True → False` (privacy: Anthropic API key
  е per-user/sensitive, не се embedva автоматично в onboarding ZIP).
- Vendored е същият fix както в v2.25.2 (commits `612b6aa` + `501ffbc`
  на 2.0 branch). v3 endpoint все още не е в production usage.

### Added — v3 active tenant routing
- New module `odoo-rpc-mcp/tenant_router.py`:
  - 4 control plane tools: `tenant_list`, `tenant_use`, `tenant_current`,
    `tenant_refresh`
  - Persistent state: `/data/active_tenant.json` (atomic replace + 0o600,
    same pattern as `admin_ui.py` ADMIN_CONFIG)
  - Lazy per-tenant discovery cache + health snapshot
  - Always-on tenants via `TENANT_ALWAYS_ON` env (default: `main`)
- `server.py` integration:
  - `_discover_one(name)` helper for targeted discovery
  - `list_tools()` filters proxy tools to `always_on` + `active_tenant` +
    control plane (~278 tools instead of 1028)
  - `call_tool()` dispatches `tenant_*` tools before generic proxy
  - `_startup_discover()` eager only for always-on; restores active tenant
    from disk on boot
  - SSE init declares `NotificationOptions(tools_changed=True)` for
    explicit capability advertisement
- `tenant_use(name)` emits `notifications/tools/list_changed` so Claude Code
  re-fetches the tool list without reconnect
- 9/9 standalone unit tests pass for `tenant_router` in isolation

## [3.0.0-alpha] — 2026-04-28 — v3 kickoff: developer/integrator gateway

v3 е изцяло dev/integration ориентиран. Целта: един MCP endpoint, който
прозрачно проксира към всички runtime v2.x stacks, плюс по-късно собствени
client install/lifecycle tools и skills bundle.

### Added
- `proxy_services.v3.example.json` — 7 remote v2.x targets (main + 6 client стака)
  с `${MCP_TOKEN_*}` env expansion. Exploits existing `transport: http` +
  `streamablehttp_client` proxy без нов код.
- `V3_TRANSPARENT_PROXY.md` — bootstrap workflow (SSH еднократно за tokens)
  + tenant config през `mcp_terminal_get_config` proxy chain.

### Removed (v3 scope cleanup)
- `claude-terminal/` — v3 е dev tool, не end-user web терминал.
- `teams-mcp/` — Microsoft Teams не е integration scope.
- Свързани services/volumes от `docker-compose.yml` + `docker-compose.prod-pins.yml`.

### Notes
- `odoo-rpc-mcp/server.py` references към `l10n_bg_claude_terminal` (Odoo
  модул, който генерира config bundle) са запазени — ползват се от
  `mcp_terminal_get_config`.
- Validated на 2026-04-28: 7 remote endpoints (122 + 6×151 = 1028 prefixed
  tools). Active tenant routing предстои за token cost reduction.
## [2.26.0a] — 2026-05-06 — claude-terminal Phase 2.0a/b: hashed dirs + multi-tenant disclosure

Stop-the-bleeding hardening of `claude-terminal` against cross-tenant
filesystem enumeration, while the proper per-session container model
(Phase 2.2) is being built.

### Security
- **Per-user workspace directories now use HMAC-SHA256(odoo_url|db|login)
  keyed by `MCP_TENANT_SECRET`** — replaces the legacy `${db}__${login}`
  layout which let any tenant who knew a colleague's email guess that
  colleague's `/data/users/...` path. New paths are 32-hex characters and
  unguessable without the host-side secret.
- **`/data/users` now owned `root:claude` with mode 711** in the Docker
  image baseline. `ls /data/users` returns `Permission denied` to the
  shared `claude` uid; only `cd` into a known-hash path is allowed.
- **`chmod 700 $USER_DIR` enforced every session start** as defence in
  depth, in case a previous process loosened permissions.
- **One-time migration** of existing `${db}__${login}` workspaces to the
  new hashed name — runs idempotently on first login under the new
  scheme; `.claude/`, `workspace/` and conversation history preserved.
- **Multi-tenant disclosure banner** printed before every Claude CLI
  launch warning users not to run `gh`, `gcloud`, `aws`, `npm login` in
  the shared terminal — the same `$HOME` exposure pattern reported to
  Odoo.sh as `intigriti ODOO-4U82VQ7M`.

### Files
- `claude-terminal/Dockerfile` — chown/chmod baseline for `/data/users`.
- `claude-terminal/start-session.sh` — HMAC hash, legacy migration,
  workspace chmod, multi-tenant banner.

### Operator action required
- Set `MCP_TENANT_SECRET` in production `.env` (any high-entropy string).
  Without it the script falls back to `/etc/machine-id` which is stable
  per host but root-readable only — functional but not preferred.

### What this DOES NOT close
- Same-uid `/proc/<pid>/environ` reads still expose `USER_DIR` and
  `API_KEY` to peer sessions running as the same `claude` uid. This is
  the architectural limit of a shared container and requires kernel
  namespace separation to close. Phase 2.2 (per-session ephemeral
  container with bind-mounted `/home/claude` from
  `/shared/users/${PROFILE}/`) is being built in parallel as
  `claude-terminal-session` image (v3).

## [2.25.2] — 2026-04-28 — `mcp_terminal_get_config` empty env != unset

### Fixed
- `_env_chain()` helper distinguishes "env var unset" (`None`) from "explicitly
  empty" (`""`). Previously a `CLAUDE_TERMINAL_URL=` line in compose was
  silently ignored — falsy empty string fell through `or` chain to the
  `mcp-{slug}.mcpworks.net` auto-derive default. Now an explicit empty
  override is respected as "no terminal", matching operator intent.
- All env-var resolutions (`MCP_PUBLIC_URL`, `MCP_SECRET_TOKEN`, `MCP_ADMIN_TOKEN`,
  `QDRANT_URL`, `OLLAMA_URL`, etc.) routed through the new helper for consistent
  semantics.

### Verified live
- All 7 stacks (6 poligroup tenants + Konex VPN-internal) on v2.25.2,
  including Konex with custom `konex-tiva.space` MCP_PUBLIC_URL override.

## [2.25.1] — 2026-04-28 — `mcp_terminal_get_config` real env names + DNS auto-derive

### Fixed
- `mcp_terminal_get_config` previously read non-existent env vars
  (`MCP_CLIENT_TOKEN`, `MCP_API_KEY`, `MCP_PUBLIC_URL`) and returned blank
  ZIP keys for all tenants. Now reads the actual deployment env names set
  by `provisioning_engine` / compose templates:
  - `claude_mcp_token` ← `MCP_SECRET_TOKEN`
  - `claude_mcp_api_key` ← `MCP_ADMIN_TOKEN`
  - `claude_mcp_client_id` ← `MCP_OAUTH_CLIENT_ID`
- Auto-derive `claude_mcp_url` and `claude_terminal_url` from Cloudflare DNS
  pattern (`mcp-{slug}.mcpworks.net` / `terminal-{slug}.mcpworks.net`) when
  no env override is set. Slug taken from `MCP_OAUTH_CLIENT_ID` (stripped
  of the `odoo-rpc-mcp-` prefix), matching the deployed hostname pattern.

### Changed
- `include_anthropic` default flipped from `True` → `False`. Anthropic API
  key is privacy-sensitive and per-user — onboarding ZIPs should not
  auto-embed it. Callers who need it must opt in explicitly.

## [2.24.0] — 2026-04-24 — Final 2.x polish: admin managers, HTTP auth, metrics scaffold

This is the **final minor on the 2.x track** before production freeze.
Six phases shipped together.

### Added — Phase 1: Backup Manager (`/admin/backups`)
- New module `admin_backup.py` wired into `admin_ui.get_routes()` via an
  extension mechanism. Nav links added to `admin_ui.py`.
- Per-tenant scope: main admin sees every `mcp-backup-*` bucket; client
  admins see only their own `mcp-backup-<CLIENT_ID>`.
- UI: tabbed bucket switcher, stats bar, day-grouped file list, inline
  JSON viewer, bulk delete-prefix, ZIP export, retention editor modal.
- Destructive ops require the `X-Admin-Rechallenge` header with the
  admin's password (re-verified against the user auth store).
- Auto-rotation:
  - Config in `/shared-data/backup_rotation.json` (or
    `BACKUP_ROTATION_CONFIG` env override). Per-bucket `keep_days` +
    `min_objects`, daily `run_at`, IANA `timezone`, defaults.
  - `rotate_once(dry_run=False)` applies policy across allowed buckets.
  - `start_scheduler()` installs an APScheduler cron (silent no-op if
    APScheduler missing — manual rotation stays functional).
  - Log file at `/shared-data/backup_rotation.log` + audit table.

### Added — Phase 2: Filestore Manager (`/admin/filestore`)
- New module `admin_filestore.py` — browse/edit the `/shared-data`
  volume (sandbox root configurable via `SHARED_DATA_ROOT`). Tree +
  detail UI, breadcrumbs, inline textarea editor for common extensions
  (`.md .json .yml .yaml .xml .py .sh .html .css .js .csv .ini .toml
  .conf .log`), image preview for PNG/JPG/WEBP/GIF/SVG/BMP.
- Full CRUD: list, read, write, upload (multipart, `ADMIN_FS_MAX_UPLOAD_MB`
  default 50), rm, mkdir, mv. Path-traversal protection via
  `Path.resolve()` + `relative_to(SANDBOX_ROOT)` guard.
- `ADMIN_FS_READONLY=1` env flag disables all destructive ops; readonly
  badge shown in UI.
- Destructive ops require `X-Admin-Rechallenge` (same pattern as Phase 1).

### Security — Phase 3: HTTP auth on `/mcp`
- Today's discovery: `http://poligroup:8084/mcp` accepted every request
  with no auth header, because the old enforcement skipped requests that
  didn't carry `X-Odoo-*` when `MCP_SECRET_TOKEN` was empty.
- Now: new env var `MCP_REQUIRE_AUTH` (default `1`). When set the server
  rejects protected paths unconditionally if the caller presents no
  credentials — regardless of whether `MCP_SECRET_TOKEN` is configured.
- Startup warning if `MCP_REQUIRE_AUTH=1` and `MCP_SECRET_TOKEN` is
  empty (every request will 401 until the token is set).
- `/health` and `/metrics` stay open (load balancer probes, scrape).

### Added — Phase 4: plugin version pins (no `:latest` in production)
- Built + pushed 1.0.0 semver tags to Docker Hub:
  - `vladimirovrosen/odoo-filesystem-mcp:1.0.0`
  - `vladimirovrosen/odoo-portainer-mcp:1.0.0`
  - `vladimirovrosen/odoo-oca-mcp:1.0.0`
  - `vladimirovrosen/odoo-ee-mcp:1.0.0`
- External images pinned by digest (captured 2026-04-24):
  - `vladimirovrosen/odoo-claude-terminal@sha256:047e865131e1afd86eb…`
  - `ghcr.io/github/github-mcp-server@sha256:26db03408086a99cf1916348…`
- New overlay `docker-compose.prod-pins.yml` documents the production
  `image:` lines so any fresh stack deploy is reproducible.
- `:latest` tags remain as an emergency-downgrade pointer.

### Added — Phase 5: Prometheus `/metrics` scaffold
- New module `metrics.py` with Counters/Gauges:
  - `mcp_tool_calls_total{tool, status}` Counter
  - `mcp_proxy_discoveries_total{service, outcome}` Counter
  - `mcp_backup_writes_total{operation, tenant}` Counter
  - `mcp_active_sessions` Gauge
  - `mcp_http_requests_total{method, path_group, status}` Counter
  - `mcp_build_info{version}` Gauge (always 1, version label)
- Hooked at call sites: `call_tool`, `_discover_proxy_tools`,
  `_backup_write`. Gracefully no-ops when `prometheus-client` is not
  installed.
- Public `/metrics` endpoint — text/plain Prometheus format, no auth
  (convention). **Intended to be reachable from backend network only**
  — full scraping config + Grafana dashboards live in 3.x.
- New env `MCP_METRICS_ENABLED=1` (default) toggles emission.

### Dependencies (requirements.txt)
- Added: `boto3>=1.34.0`, `prometheus-client>=0.20.0`,
  `APScheduler>=3.10.0` (optional — scheduler is best-effort).

### Release — Phase 6
- `__version__` and `VERSION` bumped to 2.24.0.
- Docker: `vladimirovrosen/odoo-rpc-mcp:2.24.0` + `:latest` + `:stable`
  (re-points from 2.19.0).
- Memory/docs updated: `project_mcp_v2_24_0_plan.md`, MEMORY index entry.

### Known follow-ups (explicitly deferred to 3.x)
- Prometheus scraping config + Grafana dashboards + alerting.
- Portainer proxy tools absent from main's `tools/list` today — investigate.
- SSH bridge server deployment on poligroup (today only on odoo-dev-server).
- `ssh_execute` tool: `/home/mcp/.ssh/id_ed25519` perm denial; add
  SSH-agent-forward support so no bind-mounted key is required.
- Monaco editor (instead of plain textarea) in the filestore manager.
- Alerting integration (webhook/Slack/email) triggered from `/metrics`.

## [2.23.0] — 2026-04-24 — Stock initial-balance toolkit + backup plugin + feature flags

### Added — backup-mcp plugin
- New container `mcp-backup` (port 8092, backend network), cloned from `filesystem-mcp`
  pattern. Shared volume `mcp-backups` mounted rw at `/backups` in both `mcp-backup`
  (exposes list/read/delete via MCP filesystem protocol) and `mcp-odoo-rpc` (writes
  JSON snapshots before destructive stock ops). Future track: own UI + S3 Contabo
  sync + archive rotation.
- `proxy_services.json` entry `backup` → `http://backup-mcp:8092/sse`.
- Helper `_backup_write(operation, connection, payload)` in `server.py` — writes
  `/backups/<YYYY-MM-DD>/<op>_<HHMMSSfff>_<conn>.json`. Override path via
  `MCP_BACKUP_DIR` env var.

### Added — tz helpers (mandatory tz on all new datetime-sensitive tools)
- `_resolve_tz(tz_name)` — strict IANA validation via `zoneinfo`. Raises if missing.
- `_local_eod_to_utc(date, tz)` — converts caller-local 23:59:59 → UTC datetime
  for end-of-year opening-balance timestamps.
- Design rule: every new tool that writes dates to Odoo REQUIRES a `tz` parameter
  from the caller (the user's timezone) — no silent UTC fallback.

### Added — 3 stock initial-balance tools (v18 + v19 version-aware)
- `odoo_stock_initial_import` — SQL INSERT of opening stock balances, bypasses ORM
  overrides (e.g. custom `stock.move.create` that nulls `name`). Creates
  `stock.move` + `stock.move.line` + `stock.quant`; v14-v18 also inserts
  `stock.valuation.layer`; v19 stores value/price_unit/remaining_qty/remaining_value/
  is_valued/is_in directly on `stock.move` (SVL model doesn't exist). Refuses
  if any target `stock.quant` already has non-zero on-hand. Auto-resolves virtual
  inventory location (`usage=inventory`). Writes backup before INSERT.
- `odoo_stock_initial_delete` — cascade delete of wrong opening balances
  (`stock.move.is_inventory=TRUE`). v18: DELETE SVL → SML → SM + UPDATE quants.
  v19: DELETE SML → SM + UPDATE quants. Pre-flight guard: refuses if any affected
  SVL/stock.move has `account_move_id` set (would orphan journal entries). Full
  pre-delete snapshot written to `/backups` ALWAYS — even for dry_run previews.
- `odoo_stock_initial_opening_journal` — creates ONE `account.move` (MISC journal,
  posted) for the initial-balance value: DR per-category stock valuation accounts,
  CR contra (default `122000` Retained earnings). Duplicate guard scans for
  posted `account.move.line` on the target accounts + date before create
  (Alpinter lesson — comprehensive openings often already include stock lines).
  v18 sums `stock.valuation.layer.value`; v19 sums `stock.move.value` for
  `is_inventory=TRUE AND is_valued=TRUE`.

### Added — `MCP_DISABLE_FEATURES` env var (client-stack hardening)
- Comma-separated feature groups: `ssh, portainer, github, google, telegram,
  memory, ai, public, website, web, proxy`. Tools with matching prefixes are
  hidden from `list_tools` and blocked in `call_tool`. Proxy service names
  also accepted — they skip discovery entirely. Used on client stacks
  (mcp-115572378, -115353345, -203709674, -130931201, -208609891) to expose
  only core Odoo RPC + chosen plugins.
- `_tool_disabled()` predicate + filter in `list_tools`, `call_tool`, and
  `_discover_proxy_tools`.

## [2.19.0] — 2026-04-21 — AI OCR gap-closure set (Trust Foundation + 13 gaps)

### Trust Foundation (P0 — confidence-based auto-post)
- **Gap 1.1** — per-field confidence in vision prompt v2 (`_confidence` dict).
  `ExtractionResult.field_confidence` + `_extract_field_confidence` helper.
- **Gap 1.2** — arithmetic reconciliation (`_check_arithmetic`): sum(lines)
  vs amount_untaxed, untaxed+tax vs total, 2-cent tolerance.
- **Gap 3.1** — `ai_review_reason` rejection taxonomy Selection (9 codes).
- **Gap 3.2** — weighted per-field thresholds via `ai_field_thresholds_json`
  on res.company; hard gates that block auto-post independent of score.

### Circuit breakers & scaling (P0/P1)
- **Gap 4.2** — monthly budget cap: `res.company.ai_monthly_budget_eur` +
  `_step_guard_monthly_budget` (seq=15) + `ai_usage_log.monthly_cost_eur_mc`.
  New tool `ai_usage_budget_status`.
- **Gap 4.1** — attachment auto-trigger: `ir.attachment.create` hook + flag
  `ai_pipeline_requested` + `scan_pending(requested_only=True)`.
- **Gap 2.1** (Phase 1) — few-shot RAG: `_step_retrieve_few_shot_examples`
  (direct Odoo query on posted past bills, same partner, top 3) + injection
  in leading cached user message.
- **Gap 2.2** — partner→account coding memory:
  `_collect_partner_account_histogram` (last 30 posted lines) +
  `_format_partner_account_hints` inline with few-shot block.

### Bulgarian domain (P1)
- **Gap 1.3** — `bg_validators.py` (EIK/VAT/MRN regex + normalise), prompt
  v3 with `partner_eik`, `customs_mrn`, art.117 guidance. New pipeline step
  `normalize_bg_fields` (seq=150).
- **Gap 1.4** — prompt v4: explicit multi-page total guidance (last page,
  "Continued…" markers, rounding rows).

### Quality & cost (P1/P2)
- **Gap 1.6** — two-pass escalation: haiku→sonnet when critical fields
  confidence < 0.75. Opt-in via `res.company.ai_two_pass_escalation`.
- **Gap 1.7** — `count_pdf_pages` uses pypdf authoritative count (byte
  heuristic fallback). Fixes over-routing to sonnet on trivial PDFs.
- **Gap 4.3** — `pdf_sanitizer.py` strips /JS /OpenAction /AA /EmbeddedFiles
  before routing to vision API. Graceful fallback on malformed PDFs.
- **Gap 4.5** — friendly chatter table: `_render_extraction_chatter` with
  confidence badges, lines table, arithmetic status, collapsible raw JSON.
- **Gap 4.6** — Qdrant cross-company isolation guard in `ai.qdrant.client`.
- **Gap 4.7** — API key rotation: `claude_keys_rotated_at` + 90-day nag.

### Active learning (P1/P3)
- **Gap 3.3** — duplicate detection: `account.move._ai_check_duplicate`
  (same partner+ref OR same partner+date+total).
- **Gap 3.4** — `ai.correction` model (append-only) + `ai_extracted_snapshot`
  field + `write()` override captures field changes as training signal.
- **Gap 3.6** — ai.correction immutable write/unlink guards;
  `ai_usage_log.mark_billed(reason=...)` audit logging.
- **Gap 3.7** — reviewer dashboard: `severity` computed (high/medium/low/
  unknown) + graph + pivot views + "Prompt Tuning Queue" pre-filtered action.

### Infrastructure
- Dockerfile: +COPY `bg_validators.py` and `pdf_sanitizer.py`.
  `requirements.txt` +`pypdf>=4.0.0`. Maintainer updated.
- 156 pytest tests across 11 files covering all new code paths.

### Adjacent MCP fix
- **Odoo 19 MCP 403** — jsonrpc+api_key auto-fallback to xmlrpc on data ops
  (`effective_protocol` property + one-time warning log). Glue-side
  `claude_anthropic_api_key` field removal also landed in this cycle.

### Added — Context-aware translation tool (simple + HTML/XML)
- `odoo_translate_context_aware` — translate Odoo records using Claude with domain
  context for natural, fluent results (not literal). **Auto-detects field kind** and
  handles both paths in one call:
  - **Simple char/text** (e.g. ir.ui.menu.name, account.account.name): batch translate
    via `update_field_translations`. Context: Odoo model, parent chain (for menus:
    "Sales > Orders > Quotations"), existing translations, user domain hint.
  - **HTML/XML** (e.g. ir.ui.view.arch_db, website.page, product.template.website_description):
    extracts canonical terms via `get_field_translations`, translates each term preserving
    inline HTML tags (<strong>, <a>, <span>...), writes back in terms mode. Per-record,
    per-field Claude call (HTML payloads are large).
  Validates target language is active, fields are translatable, Odoo ≥ 16.
  Uses `_ai_tenant_credentials()` for ANTHROPIC_API_KEY resolution (per-tenant override
  supported). Recommended models: haiku-4-5 (menu labels), sonnet-4-6 (balanced, website
  pages), opus-4-7 (complex terminology). Supports `dry_run=True`.

### Added — 4 stock operation tools (BG workflows, v14-v19 compatible)
- `odoo_stock_mo_delete_draft` — safely DELETE a draft/cancelled mrp.production with
  cascade (raw + finished stock.moves, procurement.group if orphaned). Bypasses Odoo's
  "cannot be deleted" constraint via raw SQL + ir.actions.server. Refuses if MO has
  any SVL / valued stock.move / qty_produced > 0. Checks for account.move records
  matching name (warns, doesn't delete). Version-aware SVL lookup.
- `odoo_record_backup` — utility: reads full field snapshot of any records (excluding
  binary fields) + optional related-record queries. Returns structured JSON. Use
  BEFORE destructive ops to capture state for rollback. Does NOT write to disk —
  caller decides where to persist (recommended: `~/.claude/clients/<conn>/backup_<op>_<date>.json`).

### Added — 2 stock operation tools (BG workflows, v14-v19 compatible)
- `odoo_stock_product_flip_to_storable` — flip a product from consu (is_storable=false)
  to storable when it already has stock.move records. Bypasses Odoo's ORM constraint
  via raw SQL in an ir.actions.server (atomic flip + quant INSERT in one transaction),
  so no duplicate SVL/valuation is created. Supports `dry_run=True` (default) with
  preview, warnings for edge cases (already storable, existing quant, lot tracking),
  location↔company validation, ISO datetime parsing for `in_date`.
  Works on Odoo 18 and 19 (`is_storable` + `stock.quant` are identical across versions).
- `odoo_stock_close_unaccounted_value` — create an Inventory Valuation journal entry
  (Dr stock valuation / Cr GRNI) for a stocked record that has `account_move_id=false`,
  then bind the new account.move back. **Version-aware**: auto-detects whether to
  operate on `stock.valuation.layer` (v14-18) or `stock.move` (v19+, since SVL was
  merged into stock.move). GRNI account auto-detect order: (a) v14-18
  `property_stock_account_input_categ_id`, (b) v19 + `l10n_bg_stock_account`
  `l10n_bg_stock_input_account_id`, (c) v19 vanilla fallback `account_stock_variation_id`.
  User can override via `grni_account_id`. Validates journal type='general' and
  company match. Supports `dry_run=True`.

Both tools read accounts from `product.category` properties — no hardcoded account IDs.
Recipe derived from 2026-04-21 Alpinter Bulgaria prod session.

## [2.10.0] — 2026-04-19

### Added — 4 translate tools (multi-language field writes/reads)
- `odoo_list_translatable_fields(model)` — discovers which fields on a
  model are translatable; classifies each as `simple` (translate=True),
  `html` (html_translate), `xml` (xml_translate), `callable` (other
  truthy), or `none`. Field type + name heuristic compensates for
  XML-RPC flattening callable values to `True`.
- `odoo_get_field_translations(model, res_id, field_name)` — reads
  current per-lang translations. Auto-detects kind and uses the right
  API surface (`get_field_translations` on 16+, `ir.translation`
  fallback pre-16).
- `odoo_translate_field` — writes translations for simple
  `translate=True` fields. Validates field + lang activation + refuses
  HTML/XML kinds with an actionable error pointing to the right tool.
  Version-oriented: 16+ native, <16 ir.translation fallback.
- `odoo_translate_html` — writes translations for `html_translate` /
  `xml_translate` fields. Three modes:
  - `extract` — read-only; returns canonical terms as Odoo's engine
    sees them (HTML blocks preserving inline tags).
  - `terms` — direct `{lang: {src_term: tr_term}}` map.
  - `replace` — `{lang: full_html_string}`; delegated to Odoo ORM via
    `write(..., context={'lang': lg})` so the native
    `html_translate`/`xml_translate` engine aligns terms — same path
    the Website editor uses.

### Added — 5 website snippet tools (widgets + banners)
- `odoo_website_list_snippets` — list available Odoo snippet templates
  (ir.ui.view with key containing `.s_`). Categorises: structure /
  content / dynamic / effect / unknown. Filters by category, module,
  search keyword.
- `odoo_website_list_page_snippets(target)` — lxml-parses a target HTML
  field (blog.post.content, ir.ui.view.arch_db, product.template.
  website_description, etc.), returns all snippets with index, xpath,
  data-name, text preview, background URL. Detection via both
  `data-snippet` attr AND first `s_*` class (Odoo strips data-snippet
  on some saves).
- `odoo_website_add_snippet` — fetches snippet arch from
  `ir.ui.view`, extracts root element (skips `<template>` / `<t>`
  wrappers), applies optional pre-insertion substitutions, inserts at
  position (`end`, `begin`, `after`, `before`, `replace`) relative to
  optional anchor_xpath.
- `odoo_website_update_snippet` — locates snippet by xpath, applies
  substitutions. Syntax:
  - `{'.//h2': 'Title'}` — text replace
  - `{'.//img/@src': 'url'}` — attribute set
  - `{'./div/@style:background-image': 'url(...)'}` — CSS property
    (preserves other style props)
- `odoo_website_remove_snippet` — removes snippet at xpath.

### Fixed — auto-ZWSP to mark identical translations as translated
- Odoo's `update_field_translations` silently drops `(lang, term)`
  entries where value == source; the website translation editor then
  flags those as "untranslated" even when the translator intentionally
  kept them identical (URLs, brand names, code refs).
- Both `odoo_translate_field` and `odoo_translate_html` now
  transparently prefix identical values with U+200B (zero-width space),
  so Odoo keeps them as explicit "translated, kept identical" entries.
  Opt-out via `mark_identical_as_translated=false`.
- Response includes `zwsp_filled_identical: {lang: count}`.

### Fixed — earlier translate tool regressions
- `_field_translate_kind` now uses field type + name heuristic as
  fallback because XML-RPC flattens callable translate values to True.
- `odoo_translate_html(mode='extract')` now correctly parses the flat
  per-term-per-lang list structure of `get_field_translations()` for
  html_translate fields (was assuming nested dict).
- `odoo_translate_html(mode='replace')` rewritten to delegate to
  Odoo's native engine via `write()` + lang context (previous stdlib
  HTMLParser approach mismatched term counts for nested HTML).

### Added — lxml dependency
- `requirements.txt`: `lxml>=5.2.0` for snippet HTML parsing/mutation.

### Verified
- E2E test against BL Consulting blog.post id=180 (Odoo 19.0+e):
  51 terms extracted, BG translations intact, banner image swap +
  CTA card add/remove round-trip clean.

## [2.9.x] — 2026-04-18 (intermediate rebuilds)

Development iterations during 2.10 feature work. Use 2.10.0 for
production.

## [2.8.0] — 2026-04-18

### Added — verify_ssl + cert pinning (TOFU)
- Per-connection `verify_ssl` flag on OdooConnection. When disabled,
  the first HTTPS call fetches + pins the peer cert under
  `/data/ssl_certs/<alias>.pem`; subsequent calls verify against the
  pinned cert (trust-on-first-use). New tools: `odoo_cert_info`,
  `odoo_cert_refresh`.
- `MCP_ADMIN_TOKEN` env + `/admin/memory/{upload,remove,list}`
  endpoints for memory pack management.

## [2.7.0] — 2026-04-18

### Added — Licensed memory scope
- Per-tenant memory storage with `memory_share` scope `licensed`.

### Fixed — Cloudflare Bot Fight Mode false positives
- `odoo-rpc-mcp/server.py:_xmlrpc_validate` used the default
  `xmlrpc.client.ServerProxy` transport, which sends
  `User-Agent: Python-xmlrpc/3.x`. Cloudflare Bot Fight Mode blocks
  this UA on Free-tier zones, so Odoo instances behind CF returned
  `authenticate() == False` even with a valid key. Added
  `_UATransport` / `_UASafeTransport` subclasses that send
  `OdooMcpAuth/1.0 (+https://mcp.odoo-shell.space)` instead.
  HTTP/HTTPS split is explicit — `SafeTransport` only for `https://`.
- `claude-terminal/start-session.sh` register-connection request now
  sends `User-Agent: ClaudeTerminalStartSession/1.0`. Without it, the
  register call fails with 403 when MCP is fronted by Cloudflare
  (identified during 13-connection batch test — all POSTs returned
  Cloudflare 403 before any logic ran).

### Added — Integration test suite + plan completion (tasks 8–10)
- `odoo-rpc-mcp/tests/test_unified_auth.sh` — 10 scenario bash test:
  register negative/positive/conflict, identify stdio-compat vs
  unified-auth spoof defense, cache hit latency, whitelist
  enforcement, full register→identify cycle. 9/10 passing, 1 skipped
  when `ALLOWED_ODOO_URLS` is empty (whitelist verified manually
  with `ALLOWED_ODOO_URLS=https://ussmed.odoo.com` → non-whitelisted
  URL → 401).
- **Task 8** (stdio backwards compat): ToDo-state already satisfied
  in tasks 2/3/4 — when no HTTP auth context exists (no
  `X-Odoo-Url` header), `_get_current_user()` falls back to
  `identify()`-set session slot. Test T5 asserts this.
- **Task 9** (whitelist enforcement): `ALLOWED_ODOO_URLS` env wired
  into `docker-compose.yml` for the `odoo-rpc-mcp` service.
  Non-whitelisted URL with valid key → 401 (test T9).
- **Task 10** (integration tests): the full suite above.

### Added — Web login for terminal gateway (task 7 от unified auth plan)
- `claude-terminal/landing.html` вече съдържа login форма (Display name,
  Odoo URL, Database, Login, Alias, API Key). При submit прави
  `POST /api/user/register-connection`. Успех → redirect към terminal
  с URL args, които start-session.sh обработва.
- Non-secret полета се cache-ват в `localStorage` (`mcp_web_login_v1`),
  API ключът винаги се въвежда ръчно за да не виси в browser storage.
- `gateway.js` добавя whitelist proxy за избрани MCP endpoints
  (`/api/user/register-connection`, `/health`) за да може landing-ът
  да се обръща към MCP без CORS. `X-Forwarded-For` се пренася.
- Env vars `MCP_HOST` (default `odoo-rpc-mcp`) и `MCP_PORT` (default
  `8084`) конфигурират upstream-а на proxy-то.

### Changed — External terminal flow (task 5 от unified auth plan)
- `claude-terminal/start-session.sh` вече регистрира Odoo връзката в MCP
  през новия `POST /api/user/register-connection` endpoint (бивш
  `/api/identify` call е премахнат — unified-auth headers правят
  identify-а автоматичен при първата tool call).
- `.mcp.json` за всяка терминална сесия се генерира динамично с
  `Authorization: Bearer`, `X-Odoo-Url`, `X-Odoo-Db`, `X-Odoo-Login`
  заглавки за `odoo-rpc` MCP service. Всеки tool call от Claude CLI
  носи валидиращата се 4-ка, middleware-ът я resolve-ва към profile.
- JSON payload-и за register и `.mcp.json` се build-ват през Python
  (`json.dumps`), не през bash heredoc — избягва escaping проблеми
  при UTF-8 имена, кавички, интервали.
- Reference `claude-terminal/.mcp.json` обновен с `<...>` placeholders
  за документация.

### Security — Lock memory / user_connection to validated user (task 4)
- `_get_current_user()` docstring enforces invariant: identity never
  reads from `args`, only from ContextVar or per-session identify state.
- `identify` tool no longer writes to `_session_users` when a
  validated caller is present — ContextVar is authoritative; stale
  session state would only confuse later non-HTTP tool calls.
- `memory_*` and `user_connection_*` tools were already passing
  identity through `_get_current_user`, so they are now transparently
  locked to the validated caller without additional per-tool changes.

### Security — `identify()` refactor (task 3 от unified auth plan)
- MCP tool `identify` и HTTP `POST /api/identify` вече използват валидирания
  caller от `_odoo_caller_ctx` (HTTP middleware). `args["name"]` / `body.name`
  се чете само като fallback за stdio/dev (когато няма HTTP auth context).
  При валидна unified-auth сесия име от клиента се **игнорира** — profile
  spoofing през `identify(name="somebody_else")` вече не е възможен.
- Response съдържа ново поле `validated: bool` — true когато identity
  идва от XMLRPC-валидиран key, false в legacy mode.
- При unified-auth се авто-активира alias-ът, който caller-ът е използвал
  (не само последно-записаният `active_connection`).

### Added — Unified Auth middleware (task 2 от MCP unified auth plan)
- **`get_caller_odoo_user(headers)`** middleware: валидира `Authorization:
  Bearer <api_key>` + `X-Odoo-Url` + `X-Odoo-Db` + `X-Odoo-Login` срещу
  Odoo XMLRPC `common.authenticate(db, login, api_key, {})` → uid. Cache
  5 мин (TTL през env `AUTH_CACHE_TTL`).
- **`_resolve_mcp_user(url, db, login, api_key)`** — сканира
  `data/users/*/connections.json` и връща MCP user profile който съдържа
  точно тази 4-ка. Идентичността се определя от регистрираните
  connections, не от arbitrary client claim.
- **ContextVar `_odoo_caller_ctx`** — per-async-task validated caller,
  set от ASGI middleware-а, четен от `_get_current_user()` с приоритет
  над per-session identify().
- **Нов endpoint `POST /api/user/register-connection`** — self-register
  (alias → url/db/login/api_key) под MCP profile. Auth-ът е built-in:
  XMLRPC validate на body-то. Ownership proof: ако profile вече съдържа
  connections, новата трябва да дели (url, db, login) с поне една
  съществуваща — иначе 403. Conflict (същата 4-ка в друг profile) → 409.
- **Whitelist `ALLOWED_ODOO_URLS`** (env) — preview за task 9.

### Security
- **Fix `existing_profiles` information leak in `identify()`** — премахнато изложено поле
  `existing_profiles` (и от MCP tool, и от HTTP `/api/identify`) което връщаше
  списък с ВСИЧКИ съществуващи potребителски profiles на каещия се caller.
  Това позволяваше enumeration на чужди профили. `is_new` вече се изчислява
  директно през `os.path.isdir` без листване. Hint за нов profile също не
  изброява съществуващи. Спойка за task 1 от unified-auth плана.

## [2.4.1] - 2026-04-15

### Added — Kubernetes deployment (k3s / Rancher)
Нова папка `k3s/` с Kustomize манифести за deploy на целия стак върху k3s
клъстер управляван от Rancher.

- `k3s/base/` — всички ресурси (10 Deployments, 10 Services, 5 PVC-та, 2 Traefik
  IngressRoute-а, ConfigMaps + Secret template). Namespace `odoo-mcp`.
  Мрежовата сегментация public/backend от docker-compose се пази през label
  `tier` + Ingress само за двата public workload-а (claude-terminal, odoo-rpc-mcp).
- `k3s/overlays/prod/` — deploy с Ingress + TLS (за Cloudflare Tunnel или
  certResolver). secretGenerator от `.env`, configMapGenerator за
  `proxy_services.json` и claude-terminal templates. Images override-ване.
- `k3s/overlays/direct/` — deploy БЕЗ Cloudflare. Експозиция през NodePort
  (30080 за claude-terminal, 30084 за odoo-rpc-mcp), Ingress патчнат на
  plain HTTP. Включва `cert-manager-example.yaml` за Let's Encrypt HTTP-01
  challenge. Алтернатива: k3s Klipper LoadBalancer на портове 80/443.
- `k3s/README.md` — deployment guide с два варианта (kubectl / Rancher UI),
  Rancher-специфични бележки (project binding, Monitoring/Logging/Backup/RBAC,
  Fleet GitOps), TODO list.

### Added — Docker Compose: Qdrant + Ollama
Добавени са двете backend услуги за AI Tokenizer стак-а (companion на
`ai_tokenizer` модул-а в `l10n_bg_claude_terminal`):

- `qdrant` (REST 6333, gRPC 6334, volume `qdrant-storage`)
- `ollama` (port 11434, volume `ollama-data`) — pull-ва `nomic-embed-text`

### Changed
- `claude-terminal/CLAUDE.md` — startup sequence на български с 4 стъпки:
  `~/.odoo_session.json` → `identify()` → `memory_pull('*')` →
  `user_connection_list()`. Добавени правила за multi-user изолация.

## [2.4.0] - 2026-04-15

### Added — AI Tokenizer tools (5 new MCP tools)
Companion to `l10n_bg_claude_terminal` v18.0.1.23.0 / v19.0.1.18.0.
All tools delegate to Odoo (which talks to Qdrant + Ollama / OpenAI / Voyage).

- `ai_tokenize_record(model, id, view_type='form')` — synchronous tokenize-and-index
  of a single record. Returns `{ok, document_id, state, token_count, error}`.
  Calls `ai.view.registry.tokenize_record()`.
- `ai_tokenize_collection(model, view_type='form')` — bulk tokenize all records
  of a model. Auto-creates the registry entry if missing, ensures it's active,
  returns indexed count.
- `ai_search_similar(query, model='', view_type='', company_id=0, limit=10,
  score_threshold=0.0)` — semantic search via Qdrant. Embeds the query with
  the configured provider, returns ranked hits with `model`, `res_id`,
  `display_name`, `score`, `snippet`, `view_type`, `qdrant_point_id`.
  Filters: model/view_type/company_id; `db_name` is auto-applied for
  multi-DB Qdrant isolation.
- `ai_list_documents(model='', state='', limit=50)` — list `ai.composite.document`
  rows; useful for monitoring / debugging which records are indexed, stale,
  or in error.
- `ai_collection_info()` — returns Qdrant collection stats: vector size,
  distance, points count, plus Odoo-side indexed-document count for cross-check.

## [2.3.0] - 2026-04-08

### Added
- **OCA MCP plugin** (14 tools): OCA maintainer-tools wrapper for addon repo management
  - `oca_clone_all`, `oca_clone_repo`, `oca_update`, `oca_status`, `oca_search`
  - `oca_deploy` (buffered mode), `oca_link` (symlink to addons_path)
  - `oca_gen_readme`, `oca_gen_table`, `oca_gen_icon`, `oca_gen_requirements`
  - `oca_changelog`, `oca_migrate`, `oca_fix_website`
  - Dual mode: direct (/opt/odoo) or buffered (/repos/{instance})
  - Docker image: `vladimirovrosen/odoo-oca-mcp:latest`
- **EE MCP plugin** (12 tools): Odoo Enterprise module management
  - `ee_clone`, `ee_update`, `ee_modules`, `ee_search`, `ee_link`, `ee_unlink`
  - `ee_depends` (full dependency tree CE+EE), `ee_deploy`
  - `ee_token_check` (validate GitHub access to odoo/enterprise)
  - `ee_license_status` (read expiration from Odoo instance)
  - `ee_oca_conflicts` (name collision + model overlap detection)
  - `ee_oca_recommend` (compare and recommend EE vs OCA version)
  - Docker image: `vladimirovrosen/odoo-ee-mcp:latest`
- **Web Session tools** (7): Cookie-based HTTP access to Odoo web controllers
  - `odoo_web_login` — authenticate with user/password, persistent session
  - `odoo_web_call` — JSON-RPC call_kw via web session
  - `odoo_web_read` — web_search_read (frontend format)
  - `odoo_web_export` — export_data via web session
  - `odoo_web_report` — download PDF report via web session
  - `odoo_web_request` — raw HTTP request to any controller URL
  - `odoo_web_logout` — destroy session
  - Auto-reads credentials from connection config (web.login/password)
  - CSRF token auto-extraction for HTTP controller routes
- **Public Access tools** (15): Direct controller route access via web session
  - Export: `public_access_export_xlsx`, `public_access_export_csv` (with CSRF)
  - Reports: `public_access_report_pdf`, `public_access_report_html`, `public_access_report_xlsx`
  - Downloads: `public_access_download`, `public_access_image`, `public_access_barcode`
  - Portal: `public_access_portal_home/invoices/orders/purchases/tickets`
  - Website: `public_access_shop`, `public_access_sitemap`
- **`odoo_module_info`**: Cross-reference module RPC state + filesystem locations (OCA/EE/custom)
- **`odoo_attachment_download`**: Download ir.attachment by ID (base64 or save to disk)
- **Web session config**: `web.login/password` section in connections.json
- **GUI**: Web Session expander in GTK4 Connection Manager (login, password, test button)

### Security
- **Per-session user isolation**: `identify()` uses `id(ServerSession)` to isolate concurrent users
  - Each MCP client (claude.ai, PyCharm, terminal) gets unique session key
  - Prevents cross-user data leakage on shared public server
- **Cyrillic transliteration**: User names converted to Latin for directory names

### Changed
- Total tools: 188 (83 native + 105 proxied)
- Proxied breakdown: portainer 39 + github 26 + filesystem 14 + oca 14 + ee 12
- `user_connection_add` supports `web_login`/`web_password` parameters
- `_get_current_user()` uses MCP request_context for per-session resolution

### Docker Hub Images (7)
- `vladimirovrosen/odoo-rpc-mcp:latest`
- `vladimirovrosen/odoo-claude-terminal:latest`
- `vladimirovrosen/odoo-filesystem-mcp:latest`
- `vladimirovrosen/odoo-github-mcp:latest`
- `vladimirovrosen/odoo-portainer-mcp:latest`
- `vladimirovrosen/odoo-oca-mcp:latest` (NEW)
- `vladimirovrosen/odoo-ee-mcp:latest` (NEW)

## [2.1.0] - 2026-04-08

### Added
- **Filesystem MCP plugin**: Isolated file/folder management service
  - Official `@modelcontextprotocol/server-filesystem` + supergateway (SSE)
  - 14 tools: read_file, write_file, edit_file, create_directory, list_directory, move_file, delete_file, search_files, get_file_info, list_allowed_directories, read_multiple_files, read_media_file, search_within_files, tree
  - Sandboxed in `/repos` volume — all operations restricted to allowed directories
  - Docker image: `vladimirovrosen/odoo-filesystem-mcp:latest`
- **GitHub MCP plugin** (rebuilt): Switched from HTTP to SSE transport
  - Official `@modelcontextprotocol/server-github` + supergateway
  - 26 tools: repos, issues, PRs, code search, file operations, branches
  - Docker image: `vladimirovrosen/odoo-github-mcp:latest`
- **Terminal theme support**: Per-user color themes via URL parameter
  - 19 themes (9 light + 10 dark): github, dracula, monokai, solarized, gruvbox, atom, etc.
  - `themes.json` — shared theme definitions
  - OSC escape sequences applied per-session in `start-session.sh`
  - Odoo module: `claude_theme` Selection field in user preferences
  - URL parameter: `&arg=CLAUDE_THEME=dracula`
- **`/api/identify` REST endpoint**: Terminal auto-identifies with MCP server on login
  - Returns profile name, data directories, existing profiles list
  - Creates symlinks in terminal HOME to shared MCP data (`mcp-data`, `mcp-memory`)
- **`odoo_attachment_download` tool**: Download `ir.attachment` by ID
  - Returns base64 content, filename, mimetype, size
  - Optional `save_path` to save file directly to disk
- **Cyrillic transliteration**: User names properly converted to Latin for directory names
  - `Росен` → `rosen`, `Иван Петров` → `ivan_petrov`
  - Supports Bulgarian, Ukrainian, Russian Cyrillic + accented Latin (NFKD)
- **Lazy directory creation**: User/memory directories created only on write, not on read
  - `identify()` no longer creates empty directories
  - Returns `existing_profiles` list and `new_profile` status for unknown users

### Changed
- Total tools on single endpoint: 139 (60 native + 79 proxied)
- Proxied breakdown: portainer 39 + github 26 + filesystem 14
- `entrypoint.sh`: reads theme from `themes.json` instead of bash associative array
- `docker-compose.yml`: added `filesystem-mcp` service, `mcp-repos` volume, fixed `CLAUDE_THEME` default
- `Dockerfile`: added `themes.json`, `gateway.js`, `landing.html` to image build

### Fixed
- `portainer-mcp` compatibility with Portainer 2.33.x (`-disable-version-check` flag)
- `proxy_services.json` Docker mount conflict (directory vs file)
- Odoo module: defensive `getattr()` for `claude_theme` field (prevents crash before module upgrade)

### Docker Hub Images
- `vladimirovrosen/odoo-rpc-mcp:latest`
- `vladimirovrosen/odoo-claude-terminal:latest`
- `vladimirovrosen/odoo-filesystem-mcp:latest` (NEW)
- `vladimirovrosen/odoo-github-mcp:latest` (NEW)
- `vladimirovrosen/odoo-portainer-mcp:latest`

## [2.0.0] - 2026-04-07

### Added
- **Proxy gateway architecture**: odoo-rpc-mcp acts as single public endpoint, proxying to backend services
  - Dynamic tool discovery at startup — sub-service tools registered with prefix (`portainer__listStacks`, `github__get_me`)
  - `proxy_call` — manual proxy forwarding to any backend service
  - `proxy_discover` — list tools on a specific backend service
  - `proxy_refresh` — re-discover tools after adding/restarting services
  - SSE backends proxied via subprocess for supergateway compatibility
  - HTTP backends proxied via async MCP client
- **Plugin architecture**: `proxy_services.json` config file for adding new MCP backends
  - No code changes needed — edit JSON, restart, refresh
  - Headers support `${ENV_VAR}` expansion
  - Also configurable via `PROXY_SERVICES_JSON` env var
- **Dual-network Docker architecture**: `public` + `backend` networks
  - Backend services (portainer, github, teams) have NO host port mappings
  - Only odoo-rpc-mcp (8084) and claude-terminal (8080) are publicly accessible
  - Services communicate by hostname on internal Docker network
- **Microsoft Teams MCP**: InditexTech server with supergateway wrapper
  - 6 tools: start_thread, update_thread, read_thread, list_threads, get_member_by_name, list_members
  - Azure AD OAuth 2.0 authentication
  - Custom Dockerfile with supergateway on port 8087

### Changed
- Total tools on single endpoint: 116 (60 native + 39 portainer + 20 github - 3 proxy meta)
- Architecture: from 4 independent services to gateway + backend plugins
- README fully rewritten for proxy gateway architecture

## [1.4.0] - 2026-04-07

### Added
- **Memory storage system**: Shared and per-user memory file storage via MCP tools
  - `memory_list` — List personal and/or shared memory files with metadata
  - `memory_read` — Read a memory file (searches personal first, then shared)
  - `memory_write` — Save/update memory files to personal or shared storage
  - `memory_delete` — Delete memory files
  - `memory_share` — Copy personal memory to shared storage for colleagues
  - `memory_pull` — Pull shared memory into personal storage
- Storage structure: `/data/memory/shared/` (team) + `/data/memory/users/{name}/` (personal)
- Frontmatter parsing for file descriptions and types in `memory_list`

### Changed
- Total MCP tools in odoo-rpc-mcp: 49 → 55
- Total tools across all services: 107 → 113

## [1.3.0] - 2026-04-07

### Added
- **Per-user identity system**: `identify`, `who_am_i` — each Claude session identifies its user
- **Per-user connections**: `user_connection_add`, `user_connection_list`, `user_connection_activate`, `user_connection_delete` — personal connection storage per user
- **OAuth 2.0 authentication** for cloud-hosted MCP (claude.ai remote connectors)
- **API token authentication** for public-facing deployments (`X-Api-Token` / `?token=`)
- **SSH agent forwarding** for `git_remote` and `ssh_execute` tools
- **Landing page** with Odoo-style design, cover image, setup guide, and glassmorphism UI

### Changed
- Total MCP tools in odoo-rpc-mcp: 38 → 49
- Total tools across all services: 96 → 107
- Docker images published to Docker Hub: `vladimirovrosen/odoo-rpc-mcp`, `vladimirovrosen/odoo-portainer-mcp`, `vladimirovrosen/odoo-claude-terminal`
- README fully rewritten with complete tool reference and authentication docs

## [1.2.0] - 2026-04-04

### Added
- **Telegram integration**: Personal account messaging via Telethon client API
  - `telegram_configure` — Set API credentials (api_id + api_hash from my.telegram.org)
  - `telegram_auth` — Two-step phone + code authentication, 2FA support
  - `telegram_auth_status` — Check authentication status
  - `telegram_get_dialogs` — List recent chats (users, groups, channels)
  - `telegram_search_contacts` — Search contacts by name/username
  - `telegram_get_messages` — Read messages from any chat with text search
  - `telegram_send_message` — Send messages and replies
- New file `telegram_service.py` — TelegramServiceManager with session persistence
- Telethon dependency added to requirements.txt
- Docker environment variables: `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_SESSION_PATH`

### Changed
- Total MCP tools: 30 → 38

## [1.1.0] - 2026-04-04

### Added
- **Google Gmail integration**: OAuth2 authentication, search, read, send/reply emails, list labels
  - `google_auth` — OAuth2 flow with saved tokens (credentials.json from Google Cloud Console)
  - `google_auth_status` — Check authentication status
  - `google_gmail_search` — Full Gmail search syntax support
  - `google_gmail_read` — Read message with full body extraction (plain text + HTML, nested multipart)
  - `google_gmail_send` — Send new emails or reply to existing threads
  - `google_gmail_labels` — List all Gmail labels/folders
- **Google Calendar integration**: List calendars, CRUD events, timezone support
  - `google_calendar_list` — List available calendars
  - `google_calendar_events` — List upcoming events with time range and text search
  - `google_calendar_create_event` — Create events with attendees, location, description
  - `google_calendar_update_event` — Partial update of existing events
  - `google_calendar_delete_event` — Delete events
- New file `google_service.py` — GoogleServiceManager class with OAuth2 token persistence
- Google API dependencies added to requirements.txt
- Docker environment variables: `GOOGLE_CREDENTIALS_FILE`, `GOOGLE_TOKEN_FILE`

### Changed
- Server now initializes GoogleServiceManager at startup (auto-loads saved token)
- Dockerfile updated to include `google_service.py`
- Total MCP tools: 19 → 30

## [1.0.0] - 2026-03-30

### Added
- Initial release with 19 Odoo RPC tools
- Connection management: `odoo_connect`, `odoo_disconnect`, `odoo_connections`
- Introspection: `odoo_version`, `odoo_list_models`, `odoo_fields_get`
- CRUD: `odoo_search`, `odoo_read`, `odoo_search_read`, `odoo_search_count`, `odoo_create`, `odoo_write`, `odoo_unlink`
- Advanced: `odoo_execute`, `odoo_report`
- View refresh: `odoo_refresh` (push reload to browser via l10n_bg_claude_terminal)
- Fiscal position configuration (Bulgarian localization): `odoo_fp_list`, `odoo_fp_details`, `odoo_fp_configure`, `odoo_fp_remove_action`, `odoo_fp_types`
- Multi-connection support with named aliases
- XML-RPC (Odoo 8+) and JSON-RPC (Odoo 14+) protocols
- Streamable HTTP + SSE transport
- Docker deployment with claude-terminal and odoo-rpc-mcp services
- Standalone tools: odoo_connect.py (GTK4 GUI), odoo_module_analyzer.py, glb_viewer.py
