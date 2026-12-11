"""Model catalog refresh uses the existing account session; no live requests."""

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

from app.core import account_pool as pool_module, gemini_client as gc
from app.core.account_pool import Account, AccountPool, AccountStatus


def _entry(model, name, caption, *, labeled=True):
    info = gc.GEMINI_MODELS[model]
    body = [None] * 20
    body[0], body[1], body[11], body[12], body[17], body[19] = (
        info["id"], name, caption, name, info["model_number"], name if labeled else caption,
    )
    return body


def _raw_entry(model_id, category, note, display, number):
    body = [None] * 20
    body[0], body[1], body[11], body[12], body[17], body[19] = (
        model_id, category, note, display, number, display,
    )
    return body


AUTO = _entry("gemini-3-flash-lite-advanced", "Auto", "Adapts to your needs")
HYDROGEN = _entry("gemini-3-flash-advanced", "4 Hydrogen", "Everyday Help", labeled=False)
NEON = _entry("gemini-3-pro-advanced", "4 Neon", "Deeper analysis")
CARBON = _entry("gemini-4-argon", "4 Carbon", "Code & complex work")
MENU = [AUTO, HYDROGEN, NEON, CARBON]
MODEL_IDS = ["gemini-auto", "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon"]
MODEL_NAMES = dict(zip(MODEL_IDS, ["Auto", "4 Hydrogen", "4 Neon", "4 Carbon"]))


def _catalog(entries, *, rpc="otAQ7b", tier_attrs=None, tier_caps=None):
    payload = [None] * 16
    payload[15] = entries
    if tier_attrs is not None or tier_caps is not None:
        payload.extend((tier_attrs, tier_caps))
    return SimpleNamespace(status_code=200, text=json.dumps([["wrb.fr", rpc, json.dumps(payload)]]))


class _Transport:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append(url)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    async def close(self):
        pass


@pytest.fixture
def make_client(monkeypatch):
    async def noop(*args):
        pass

    monkeypatch.setattr(gc, "apply_jitter", noop)

    def make(transport):
        client = gc.GeminiWebClient(psid="fake-psid", psidts="fake-psidts")
        client._healthy = True
        client._session_token = "fake-token"
        client._http = transport
        client._cookie_jar = SimpleNamespace(update_from_response=lambda r: None, set=lambda *args: None)
        monkeypatch.setattr(client, "_ensure_session_current", noop)
        monkeypatch.setattr(client, "_clear_session_cookies", lambda: None)
        monkeypatch.setattr(client, "_get_cookies", lambda url: {})
        monkeypatch.setattr(client, "_get_headers", lambda *args, **kw: {})
        return client

    return make


def test_probe_confirms_names_then_replaces_only_this_accounts_model_list(make_client):
    transport = _Transport(_catalog(MENU))
    client = make_client(transport)
    other = make_client(_Transport(_catalog([CARBON, AUTO])))

    async def exercise():
        snapshot = await client.probe_models()
        assert snapshot["status"] == "ok"
        assert snapshot["models"] == MODEL_IDS
        assert snapshot["model_names"] == MODEL_NAMES
        assert snapshot["last_success_at"] == snapshot["checked_at"]
        assert snapshot["last_success_at"] is not None

        await other.probe_models()
        transport.response = _catalog(MENU[:-1])
        changed = await client.probe_models(max_age=0)
        assert changed["models"] == MODEL_IDS[:-1]
        assert "gemini-4-carbon" not in changed["model_names"]
        assert other.model_probe_status()["models"] == ["gemini-4-carbon", "gemini-auto"]
        assert transport.calls == [gc.BATCHEXECUTE_URL] * 2

    asyncio.run(exercise())


@pytest.mark.parametrize("bad_response", [
    _catalog([]), _catalog(MENU, rpc="other"), SimpleNamespace(status_code=503, text=""), TimeoutError(),
])
def test_probe_failure_is_distinct_from_an_empty_fallback_and_keeps_last_success(make_client, bad_response):
    transport = _Transport(bad_response)
    client = make_client(transport)
    client._available_models = list(gc.PUBLIC_MODELS)  # legacy list for API compatibility

    async def exercise():
        assert client.model_probe_status()["status"] == "unknown"
        failed = await client.probe_models()
        assert failed["status"] == "failed"
        assert failed["models"] == [] and failed["last_success_at"] is None

        transport.response = _catalog(MENU)
        success = await client.probe_models(max_age=0)
        transport.response = bad_response
        stale = await client.probe_models(max_age=0)
        assert stale["status"] == "stale"
        assert stale["models"] == MODEL_IDS
        assert stale["model_names"] == MODEL_NAMES
        assert stale["last_success_at"] == success["last_success_at"]
        assert client.is_healthy  # catalog failure does not change session health

    asyncio.run(exercise())


def test_overlapping_probes_and_recent_heartbeat_reuse_one_catalog_request(make_client, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(gc, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        transport = _Transport(_catalog(MENU))
        original_post = transport.post

        async def slow_post(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original_post(*args, **kwargs)

        transport.post = slow_post
        client = make_client(transport)
        heartbeat = asyncio.create_task(client._send_heartbeat())
        await entered.wait()
        pending = asyncio.create_task(client.probe_models())
        await asyncio.sleep(0)
        clock[0] += 1.0
        release.set()
        assert await heartbeat
        assert (await pending)["models"] == MODEL_IDS

        clock[0] += 60.0
        assert (await client.probe_models(max_age=900))["status"] == "ok"
        assert len(transport.calls) == 1
        clock[0] += 900.0
        transport.response = _catalog([AUTO])
        assert (await client.probe_models(max_age=900))["models"] == ["gemini-auto"]
        assert len(transport.calls) == 2

    asyncio.run(exercise())


def test_auto_only_catalog_confirms_auto_but_does_not_imply_free(make_client):
    transport = _Transport(_catalog(MENU, tier_attrs=[16], tier_caps=[106]))
    client = make_client(transport)

    async def exercise():
        assert (await client.probe_models())["models"] == MODEL_IDS
        assert (client.account_tier, client.account_tier_code) == ("ultra", 3)

        # A successful probe can report a known model without proving the plan.
        transport.response = _catalog([AUTO], tier_attrs=[38], tier_caps=[82])
        snapshot = await client.probe_models(max_age=0)
        assert snapshot["status"] == "ok"
        assert snapshot["models"] == ["gemini-auto"]
        assert (client.account_tier, client.account_tier_code) == ("unknown", 0)

    asyncio.run(exercise())


def test_reduced_catalog_logs_diagnostics_without_cookie_values(make_client, caplog):
    caplog.set_level(logging.INFO, logger=gc.logger.name)
    client = make_client(_Transport(_catalog([AUTO], tier_attrs=[38], tier_caps=[82])))

    asyncio.run(client.probe_models())

    messages = [record.getMessage() for record in caplog.records]
    assert any("Reduced model catalog" in message for message in messages)
    assert not any("__Secure" in message or "PSID" in message for message in messages)


def test_real_ultra_catalog_yields_four_models_and_ultra_tier(make_client):
    entries = [
        _raw_entry("1d44b34bcaa1c04d", "Auto", "Auto", "Auto", 6),
        _raw_entry("56fdd199312815e2", "4 Hydrogen", "Everyday help", "4 Hydrogen", 1),
        _raw_entry("797f3d0293f288ad", "Neon", "Deeper analysis", "4 Neon", 3),
        _raw_entry("95a4c0abcba24364", "Carbon", "Code & complex work", "4 Carbon", 8),
    ]
    transport = _Transport(_catalog(entries, tier_attrs=[16, 17, 38],
                                    tier_caps=[2, 106]))
    client = make_client(transport)

    async def exercise():
        snapshot = await client.probe_models()
        assert snapshot["status"] == "ok"
        assert snapshot["models"] == [
            "gemini-auto", "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon",
        ]
        assert (client.account_tier, client.account_tier_code) == ("ultra", 3)

    asyncio.run(exercise())


def test_cookie_replacement_drops_previously_confirmed_models_if_new_status_is_unreadable(make_client, monkeypatch):
    client = make_client(_Transport(_catalog(MENU, tier_attrs=[16], tier_caps=[106])))

    async def renew():
        client._session_token = "fake-new-token"

    monkeypatch.setattr(client, "_obtain_session_token", renew)
    monkeypatch.setattr(client, "_ensure_refresh_task", lambda: None)
    monkeypatch.setattr(gc, "AsyncSession", lambda **kwargs: _Transport(_catalog([])))

    async def exercise():
        assert (await client.probe_models())["models"] == MODEL_IDS
        assert client.account_tier == "ultra"
        assert (await client.reload_cookies("different-account", "new-value"))["success"]
        snapshot = client.model_probe_status()
        assert snapshot["status"] == "failed"
        assert snapshot["models"] == [] and snapshot["model_names"] == {}
        assert snapshot["last_success_at"] is None
        assert client._route_model("gemini-4-carbon") is None
        assert (client.account_tier, client.account_tier_code, client.enterprise_tier) == ("", 0, 0)

    asyncio.run(exercise())


def test_late_response_from_replaced_http_session_is_discarded(make_client):
    client = make_client(None)

    async def exercise():
        class ReplacedTransport:
            async def post(self, url, **kwargs):
                client._http = _Transport(_catalog([AUTO]))
                return _catalog(MENU)

        client._http = ReplacedTransport()
        discarded = await client.probe_models()
        assert discarded["status"] == "unknown" and discarded["checked_at"] is None
        assert (await client.probe_models())["models"] == ["gemini-auto"]

    asyncio.run(exercise())


def test_background_model_probe_obeys_live_settings_and_skips_unavailable_accounts(monkeypatch):
    pool = AccountPool()
    calls = []

    class Client:
        def __init__(self, account_id, healthy=True):
            self.account_id = account_id
            self.is_healthy = healthy

        async def probe_models(self, *, max_age):
            calls.append((self.account_id, max_age))
            if self.account_id == "broken":
                raise RuntimeError("not a real connection")

    pools = [("broken", AccountStatus.ACTIVE, True), ("ready", AccountStatus.ACTIVE, True),
             ("expired", AccountStatus.EXPIRED, True), ("unhealthy", AccountStatus.ACTIVE, False)]
    pool._accounts = [Account(name, "p", "", status=status, client=Client(name, healthy))
                      for name, status, healthy in pools]
    rounds = iter([(False, 15), (True, 15), (True, 3), (False, 10)])

    async def fake_sleep(seconds):
        assert seconds > 0
        next_round = next(rounds, None)
        if next_round is None:
            raise asyncio.CancelledError
        monkeypatch.setattr(pool_module.settings, "model_probe_enabled", next_round[0])
        monkeypatch.setattr(pool_module.settings, "model_probe_interval", next_round[1])

    monkeypatch.setattr(pool_module, "asyncio", SimpleNamespace(sleep=fake_sleep))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(pool.model_probe_loop())
    assert calls == [("broken", 900), ("ready", 900), ("broken", 180), ("ready", 180)]


class _SeqTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs.get("params") or {}))
        if not self.responses:
            raise AssertionError("unexpected extra upstream call")
        return self.responses.pop(0)

    async def close(self):
        pass


def test_reduced_catalog_uses_usage_rpc_then_refetches_with_tier(make_client):
    """目录只剩 Auto 时，jSf9Qc 先补层级，再带层级重拉 otAQ7b —— Ultra 的完整目录才会回来。"""
    reduced = _catalog([AUTO], tier_attrs=[38], tier_caps=[82])
    usage = SimpleNamespace(
        status_code=200,
        text=json.dumps([["wrb.fr", "jSf9Qc", json.dumps([3, [], False])]]),
    )
    full = _catalog(MENU, tier_attrs=[16, 17, 38], tier_caps=[2, 106])
    transport = _SeqTransport([reduced, usage, full])
    client = make_client(transport)
    client._build_label = "boq_test"
    client._fsid = "fsid"

    snapshot = asyncio.run(client.probe_models())

    assert snapshot["status"] == "ok"
    assert (client.account_tier, client.account_tier_code) == ("ultra", 3)
    assert "gemini-4-neon" in snapshot["models"]
    assert len(transport.calls) == 3
    assert transport.calls[1][1].get("rpcids") == "jSf9Qc"
    assert transport.calls[2][1].get("rpcids") == "otAQ7b"
