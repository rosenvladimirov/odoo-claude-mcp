"""Обединеният вход активира връзката, с която се е влязло (ADR mcp-admin-totp/0005).

Пътят `identify` активираше запазената връзка, а пътят със заглавки — не: всяка
сесия трябваше да вика `user_connection_activate`, иначе всеки Odoo тул отказваше
с `MCP_NO_CONNECTION`. Тук се проверява само писането на описателя — без Odoo,
без XMLRPC.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SKEY = "mcp:test-unified-auth"
CALLER = {"mcp_user": "rosen", "alias": "terraros-commerce",
          "url": "https://example.invalid", "db": "odoo-2026",
          "login": "someone@example.invalid", "uid": 7}


@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_KEY_PEPPER", "p" * 40)
    import server
    importlib.reload(server)
    # Хранилището се вдига при пускането на сървъра; тук го правим наум, в tmp.
    import session_store as ss
    server.session_store_inst = ss.SessionStore(tmp_path / "sessions.db")
    server.session_runtime = ss.SessionRuntime()
    server.session_store_inst.create(SKEY, "streamable_http",
                                     principal="rosen", principal_src="unified_auth")
    return server


def _desc(srv):
    return srv.session_store_inst.get_state(SKEY, "connection", "active")


def test_the_connection_used_to_log_in_becomes_the_active_one(srv):
    assert _desc(srv) is None
    srv._unified_auth_default_connection(SKEY, CALLER)
    d = _desc(srv)
    # точно формата, която `_rehydrate_session_conn` може да възстанови
    assert d == {"source": "user_profile", "user": "rosen", "alias": "terraros-commerce"}


def test_no_secret_is_written(srv):
    srv._unified_auth_default_connection(SKEY, CALLER)
    assert "api_key" not in _desc(srv) and "password" not in _desc(srv)


def test_a_connection_the_session_already_chose_is_kept(srv):
    srv.session_store_inst.set_state(SKEY, "connection", "active",
                                     {"source": "user_profile", "user": "rosen", "alias": "ussmed"})
    srv._unified_auth_default_connection(SKEY, CALLER)
    assert _desc(srv)["alias"] == "ussmed"       # изборът на сесията не се прегазва


@pytest.mark.parametrize("caller", [
    None,
    {},
    {"mcp_user": "rosen"},                               # без псевдоним
    {"alias": "terraros-commerce"},                      # без профил
    {"mcp_user": "rosen", "alias": "?"},                 # кешираният отговор без резолюция
])
def test_half_an_answer_writes_nothing(srv, caller):
    srv._unified_auth_default_connection(SKEY, caller)
    assert _desc(srv) is None


def test_a_broken_store_does_not_break_the_request(srv, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("store is down")
    monkeypatch.setattr(srv.session_store_inst, "set_state", boom)
    srv._unified_auth_default_connection(SKEY, CALLER)   # не хвърля
    assert _desc(srv) is None
