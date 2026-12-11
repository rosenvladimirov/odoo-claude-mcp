"""Неразчетим изход на модела в /api/ai/extract-raw: разчитане, резервен опит, код.

Теолино, 11.12.2026: Haiku 5.5 реже JSON-а на едностранични фактури с 16–19
реда (max_tokens 2000); endpoint-ът връщаше 502 и Odoo повтаряше до 12 пъти.
Тук: parse_model_json, плана за резервния опит, extract_invoice с подменен
httpx (stop_reason, дължина, вид грешка, подсказката за купувача) и
extract_with_fallback с подменено обаждане и часовник.

Run: pytest tests/test_extract_raw_fallback.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_TMP_ROOT = Path("/tmp/mcp-test-extract-raw")
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("MCP_STORAGE_DIR", str(_TMP_ROOT))
os.environ.setdefault("MCP_SSL_CERTS_DIR", str(_TMP_ROOT / "ssl_certs"))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ai_vision_service as avs  # noqa: E402


# ── parse_model_json ─────────────────────────────────────────

class TestParseModelJson:
    def test_plain(self):
        assert avs.parse_model_json('{"a": 1}') == {"a": 1}

    def test_fenced(self):
        assert avs.parse_model_json('```json\n{"a": {"b": 2}}\n```') == {"a": {"b": 2}}

    def test_preface_and_trailing_text(self):
        txt = 'Here is the data:\n{"a": 1, "lines": [{"x": "}"}]}\nHope it helps.'
        assert avs.parse_model_json(txt) == {"a": 1, "lines": [{"x": "}"}]}

    @pytest.mark.parametrize("bad", [
        '{"partner_name": "Хилти', '{"a": 1 "b": 2}', "", "   ",
        "Sorry, I cannot read this document.", "[1, 2]",
    ])
    def test_unparseable_raises_valueerror(self, bad):
        with pytest.raises(ValueError):
            avs.parse_model_json(bad)


# ── план за резервния опит ───────────────────────────────────

class TestFallbackPlan:
    def test_truncated_same_model_cap(self):
        assert avs.fallback_for_unparseable("claude-haiku-5-5", 2000, "max_tokens") == (
            "claude-haiku-5-5", avs.MAX_TOKENS_CAP)

    def test_truncated_at_cap_no_retry(self):
        assert avs.fallback_for_unparseable(
            "claude-haiku-5-5", avs.MAX_TOKENS_CAP, "max_tokens") is None

    def test_malformed_goes_stronger(self):
        assert avs.fallback_for_unparseable("claude-haiku-5-5", 2000, "end_turn") == (
            avs.MODEL_SCAN, avs.MAX_TOKENS_CAP)
        assert avs.fallback_for_unparseable("claude-sonnet-5-5", 2000, None) == (
            avs.MODEL_POOR_SCAN, avs.MAX_TOKENS_CAP)

    def test_malformed_on_opus_no_retry(self):
        assert avs.fallback_for_unparseable("claude-opus-5-5", 2000, "end_turn") is None

    def test_stronger_model_uses_configured_ids(self):
        assert avs.stronger_model("claude-haiku-5-5") == avs.MODEL_SCAN
        assert avs.stronger_model("claude-sonnet-5-5") == avs.MODEL_POOR_SCAN
        assert avs.stronger_model("claude-opus-5-5") is None
        assert avs.stronger_model(None) is None


# ── extract_invoice с подменен httpx ─────────────────────────

class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _FakeClient:
    """Връща подадените отговори по ред и пази заявките."""
    calls: list = []
    replies: list = []

    def __init__(self, timeout=None):
        self.timeout = timeout

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, json=None, headers=None):
        _FakeClient.calls.append({"url": url, "json": json, "timeout": self.timeout})
        return _FakeClient.replies.pop(0)


def _msg(text, stop="end_turn", out_tokens=100):
    return {"content": [{"type": "text", "text": text}], "stop_reason": stop,
            "usage": {"input_tokens": 1500, "output_tokens": out_tokens}}


@pytest.fixture
def fake_http(monkeypatch):
    _FakeClient.calls = []
    _FakeClient.replies = []
    monkeypatch.setattr(avs.httpx, "Client", _FakeClient)
    monkeypatch.setattr(avs, "choose_model_for_document",
                        lambda b, m, pages, routing_enabled=True:
                        ("claude-haiku-5-5", {"kind": "digital"}))
    return _FakeClient


def _extract(**kw):
    return avs.extract_invoice(file_bytes=b"\x89PNG fake", mimetype="image/png",
                               api_key="k", **kw)


class TestExtractInvoice:
    def test_truncated_is_unparseable_with_stop_reason(self, fake_http):
        cut = '{"partner_name": "Хилти", "lines": [{"name": "Анкер'
        fake_http.replies.append(_Resp(200, _msg(cut, "max_tokens", 2000)))
        res = _extract()
        assert res.state == "error"
        assert res.error_kind == avs.UNPARSEABLE
        assert res.stop_reason == "max_tokens"
        assert res.output_chars == len(cut)
        assert res.max_tokens == 2000
        assert res.output_tokens == 2000
        assert res.cost_usd_millicents > 0  # платено е
        assert "max_tokens=2000" in res.error_message

    def test_upstream_http_error(self, fake_http):
        fake_http.replies.append(_Resp(529, {"error": "overloaded"}))
        res = _extract()
        assert res.state == "error" and res.error_kind == avs.UPSTREAM

    def test_success_and_buyer_hint(self, fake_http):
        fake_http.replies.append(_Resp(200, _msg('```json\n{"partner_vat": "BG1"}\n```')))
        res = _extract(buyer_vat="BG999", model_override="claude-sonnet-5-5",
                       max_tokens=16000, timeout=42)
        assert res.state == "success" and res.extracted_data == {"partner_vat": "BG1"}
        assert res.prompt_version.endswith(avs.SELLER_HINT_SUFFIX)
        sent = fake_http.calls[0]
        assert sent["json"]["model"] == "claude-sonnet-5-5"
        assert sent["json"]["max_tokens"] == 16000
        assert sent["timeout"] == 42
        msgs = sent["json"]["messages"]
        # подсказката е точно преди документа
        assert "BG999" in msgs[-3]["content"][0]["text"]
        assert msgs[-1]["content"][0]["type"] == "image"


# ── extract_with_fallback с подменено обаждане ───────────────

def _res(state="success", kind=None, model="claude-haiku-5-5", max_tokens=2000,
         stop="end_turn"):
    return avs.ExtractionResult(state=state, model=model, pages=1, duration_ms=1,
                                error_kind=kind, max_tokens=max_tokens, stop_reason=stop,
                                extracted_data={} if state == "success" else None)


class _Call:
    def __init__(self, *results):
        self.results = list(results)
        self.args = []

    def __call__(self, model, max_tokens, timeout):
        self.args.append((model, max_tokens, timeout))
        return self.results.pop(0)


class TestExtractWithFallback:
    def test_success_single_call(self):
        call = _Call(_res())
        out = avs.extract_with_fallback(call, model=None, budget_s=110)
        assert len(out) == 1 and call.args == [(None, None, 110)]

    def test_upstream_error_no_retry(self):
        call = _Call(_res("error", avs.UPSTREAM))
        out = avs.extract_with_fallback(call, budget_s=110)
        assert len(out) == 1 and out[-1].error_kind == avs.UPSTREAM

    def test_truncated_retries_same_model_with_cap(self):
        call = _Call(_res("error", avs.UNPARSEABLE, stop="max_tokens"), _res())
        out = avs.extract_with_fallback(call, budget_s=110)
        assert len(out) == 2 and out[-1].state == "success"
        assert call.args[1][:2] == ("claude-haiku-5-5", avs.MAX_TOKENS_CAP)

    def test_malformed_retries_stronger_model(self):
        call = _Call(_res("error", avs.UNPARSEABLE), _res(model=avs.MODEL_SCAN))
        avs.extract_with_fallback(call, budget_s=110)
        assert call.args[1][0] == avs.MODEL_SCAN

    def test_both_fail_final_unparseable(self):
        call = _Call(_res("error", avs.UNPARSEABLE, stop="max_tokens"),
                     _res("error", avs.UNPARSEABLE, max_tokens=avs.MAX_TOKENS_CAP,
                          stop="max_tokens"))
        out = avs.extract_with_fallback(call, budget_s=110)
        assert len(out) == 2 and out[-1].error_kind == avs.UNPARSEABLE

    def test_no_retry_when_budget_spent(self):
        # първият опит изяжда 100 от 110 s — повторението би надхвърлило Odoo
        ticks = iter([0.0, 100.0])
        call = _Call(_res("error", avs.UNPARSEABLE, stop="max_tokens"))
        out = avs.extract_with_fallback(call, budget_s=110, min_retry_s=20,
                                        clock=lambda: next(ticks))
        assert len(out) == 1 and len(call.args) == 1

    def test_retry_gets_remaining_budget_as_timeout(self):
        ticks = iter([0.0, 30.0])
        call = _Call(_res("error", avs.UNPARSEABLE, stop="max_tokens"), _res())
        avs.extract_with_fallback(call, budget_s=110, clock=lambda: next(ticks))
        assert call.args[1][2] == pytest.approx(80.0)

    def test_opus_malformed_no_retry(self):
        call = _Call(_res("error", avs.UNPARSEABLE, model="claude-opus-5-5"))
        out = avs.extract_with_fallback(call, budget_s=110)
        assert len(out) == 1


# ── endpoint-ът: кодът на отговора ───────────────────────────
#
# Odoo (l10n_bg_ai_invoice_glue, _AI_TRANSIENT) повтаря при 502/503/504/529 и
# маркира фактурата за преглед при всичко друго. Неразчетим изход → 422.

@pytest.fixture(scope="module")
def client(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("extract-raw-app")
    for k, v in {"DATA_DIR": tmp, "MCP_SESSIONS_DB": tmp / "s.db",
                 "SESSIONS_DB": tmp / "w.db", "CONNECTIONS_FILE": tmp / "c.json"}.items():
        os.environ.setdefault(k, str(v))
    import server
    from starlette.testclient import TestClient
    # server може да е внесен от друг тест с други пътища — насочваме ги тук
    mp = pytest.MonkeyPatch()
    mp.setattr(server._ss, "DEFAULT_DB_PATH", str(tmp / "s.db"))
    mp.setattr(server, "SESSIONS_DB", tmp / "w.db")
    mp.setattr(server, "CONNECTIONS_FILE", tmp / "c.json")
    try:
        yield server, TestClient(server.create_app())
    finally:
        mp.undo()


@pytest.fixture
def endpoint(client, monkeypatch):
    server, tc = client
    monkeypatch.setenv("MCP_ADMIN_TOKEN", "tok")
    monkeypatch.setattr(server, "_ai_tenant_credentials",
                        lambda code: ("k", "https://api.anthropic.com"))
    logged = []
    monkeypatch.setattr(server.ai_usage_log, "log_extraction",
                        lambda **kw: logged.append(kw) or 1)
    calls = []

    def post(*results):
        seq = list(results)

        def fake_extract(**kw):
            calls.append(kw)
            return seq.pop(0)
        monkeypatch.setattr(server.ai_vision_service, "extract_invoice", fake_extract)
        return tc.post("/api/ai/extract-raw", headers={"Authorization": "Bearer tok"},
                       json={"file_b64": "aGVsbG8=", "mimetype": "image/png",
                             "company_vat": "BG999", "move_id": 7})
    return post, calls, logged


class TestEndpointStatus:
    def test_unparseable_twice_is_422_not_502(self, endpoint):
        post, calls, logged = endpoint
        r = post(_res("error", avs.UNPARSEABLE, stop="max_tokens"),
                 _res("error", avs.UNPARSEABLE, max_tokens=avs.MAX_TOKENS_CAP,
                      stop="max_tokens"))
        assert r.status_code == 422
        body = r.json()
        assert body["error"] == avs.UNPARSEABLE
        assert len(body["attempts"]) == 2
        # нито един от низовете, по които Odoo решава „временно“
        for t in ("502", "503", "504", "529", "Bad gateway"):
            assert t not in r.text
        assert calls[0]["buyer_vat"] == "BG999"
        assert calls[1]["max_tokens"] == avs.MAX_TOKENS_CAP
        # и двата опита са в дневника; само крайният заема реда на фактурата
        assert [kw["move_id"] for kw in logged] == [None, 7]

    def test_fallback_success_is_200(self, endpoint):
        post, calls, logged = endpoint
        ok = _res()
        ok.extracted_data = {"partner_vat": "BG999", "partner_name": "Ние",
                             "_confidence": {"x": 1}}
        r = post(_res("error", avs.UNPARSEABLE, stop="max_tokens"), ok)
        assert r.status_code == 200
        body = r.json()
        assert body["attempts"] == 2
        # продавачът не може да е нашата фирма; _confidence не е в данните
        assert body["data"]["partner_vat"] is None
        assert "_confidence" not in body["data"]

    def test_upstream_error_stays_502(self, endpoint):
        post, calls, logged = endpoint
        r = post(_res("error", avs.UPSTREAM))
        assert r.status_code == 502
        assert len(calls) == 1
