"""Tests for consolidated 5-command menu, /settings sub-menus, and live provider details."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot
import config
from flows import handlers
import navidrome
import providers


async def test_post_init_registers_five_top_level_commands(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [])
    monkeypatch.setattr(config, "UPLOAD_HTTP_PORT", 0)
    monkeypatch.setattr(providers, "check", AsyncMock(return_value=providers.ProviderStatus("disabled", "off")))
    monkeypatch.setattr(providers, "configured", lambda: False)

    fake_bot = SimpleNamespace(set_my_commands=AsyncMock())
    app = SimpleNamespace(bot=fake_bot)
    await bot._post_init(app)

    cmds = [c.command for c in fake_bot.set_my_commands.call_args.args[0]]
    assert cmds == ["tools", "stats", "releases", "settings", "help"]


def test_build_app_keeps_legacy_commands_as_hidden_shortcuts(monkeypatch):
    monkeypatch.setattr(config, "TG_TOKEN", "123456:TESTTOKEN")
    app = bot._build_app()
    registered = set()
    for group in app.handlers.values():
        for h in group:
            commands = getattr(h, "commands", None)
            if commands:
                registered.update(commands)
    for expected in (
        "library", "releases", "stats", "upload", "settings",
        "status", "scan", "cleanup", "retag", "maintain", "provider", "chat", "sharescan", "help",
    ):
        assert expected in registered


async def test_provider_details_fetches_live_shares_and_transfers(monkeypatch):
    monkeypatch.setattr(providers, "DOWNLOAD_PROVIDER", "soulseek")
    monkeypatch.setattr(providers, "SLSKD_HOST", "http://slskd.invalid")
    monkeypatch.setattr(providers, "SLSKD_API_KEY", "k")
    monkeypatch.setattr(providers, "SOULSEEK_SHARE_SCAN_ENABLED", True)
    monkeypatch.setattr(providers.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(providers, "check", AsyncMock(return_value=providers.ProviderStatus("ready", "ok")))

    payloads = {
        "/api/v0/shares": {"local": [{"directories": 12, "files": 140}]},
        "/api/v0/transfers/downloads": [
            {"directories": [{"files": [
                {"state": "InProgress"},
                {"state": "Completed, Succeeded"},
            ]}]},
        ],
        "/api/v0/transfers/uploads": [
            {"directories": [{"files": [
                {"state": "Queued, Locally"},
                {"state": "InProgress"},
            ]}]},
        ],
    }

    class Resp:
        def __init__(self, data):
            self._data = data
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        def raise_for_status(self):
            pass
        async def json(self):
            return self._data

    class Session:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is True
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        def get(self, url, headers):
            for path, data in payloads.items():
                if url.endswith(path):
                    return Resp(data)
            raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(providers.aiohttp, "ClientSession", Session)
    info = await providers.details()
    assert info.status.ready is True
    assert info.shared_files == 140
    assert info.shared_dirs == 12
    assert info.active_downloads == 1
    assert info.active_uploads == 2


async def test_settings_providers_shows_onboarding_when_disabled(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    monkeypatch.setattr(config, "UPLOAD_WEB_URL", "")
    monkeypatch.setattr(providers, "details", AsyncMock(return_value=providers.ProviderDetails(
        status=providers.ProviderStatus("disabled", "No download provider is configured."),
        provider_name="None",
        sharing_enabled=False,
        fallback_mode="Manual import only (local uploads)",
    )))

    query = SimpleNamespace(
        data="settings:providers",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1), callback_query=query)
    await handlers._handle_settings_callback(update, None)

    text = query.edit_message_text.call_args.args[0]
    assert "disabled" in text
    assert "provider setup guide" in text
    assert "Manual import only" in text
    buttons = [b for row in query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert any(b.url and "docs/providers" in b.url for b in buttons)


async def test_cmd_settings_and_status_callback(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    monkeypatch.setattr(config, "NAVI_LOGIN", "u")
    monkeypatch.setattr(config, "NAVI_PASS", "p")
    monkeypatch.setattr(providers, "check", AsyncMock(return_value=providers.ProviderStatus("ready", "ok")))
    monkeypatch.setattr(providers, "configured", lambda: True)
    monkeypatch.setattr(providers, "sharing_enabled", lambda: False)
    monkeypatch.setattr(navidrome, "get_scan_status", AsyncMock(return_value={"scanning": False}))

    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=msg)
    await handlers.cmd_settings(update, None)

    text = msg.reply_text.call_args.args[0]
    assert "Settings" in text
    assert "Soulseek" in text
    cbs = [b.callback_data for row in msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert cbs == ["settings:providers", "settings:library", "settings:help"]

    # Library tools sub-menu contains maintenance/scan/cleanup actions
    lib_q = SimpleNamespace(
        data="settings:library",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await handlers._handle_settings_callback(
        SimpleNamespace(effective_user=SimpleNamespace(id=1), callback_query=lib_q),
        None,
    )
    lib_cbs = [b.callback_data for row in lib_q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert lib_cbs == ["settings:scan", "settings:cleanup", "settings:retag", "settings:maintain", "settings:hygiene", "settings:wishlist", "settings:discover", "settings:stats", "settings:backup", "settings:import", "settings:home"]


async def test_settings_wishlist_and_providers_footer_back_buttons(monkeypatch, tmp_path):
    import store
    from flows import library_actions, wishlist as wishlist_flow

    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    monkeypatch.setattr(config, "STATE_DB_PATH", str(tmp_path / "state.db"))
    store.init_db()

    q = SimpleNamespace(
        data="settings:wishlist",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(chat_id=1, reply_text=AsyncMock()),
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=1),
        callback_query=q,
    )
    await handlers._handle_settings_callback(update, None)
    footer = q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[-1]
    assert [b.text for b in footer] == ["Back", "Refresh"]
    assert footer[0].callback_data == "settings:library"

    # Empty top-level artist folder is caught by cleanup, non-empty top-level user folder is skipped.
    music = tmp_path / "music"
    (music / "Taylor Swift").mkdir(parents=True)
    (music / "screenshots").mkdir(parents=True)
    (music / "screenshots" / "shot.png").write_bytes(b"PNG")
    found = library_actions.find_audioless_releases(str(music))
    assert found == [str(music / "Taylor Swift")]


async def test_authorized_decorator_forwards_kwargs(monkeypatch):
    from flows import common

    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    seen = {}

    @common.authorized
    async def sample(update, context, *, back_cb=None):
        seen["back_cb"] = back_cb

    await sample(SimpleNamespace(effective_user=SimpleNamespace(id=1)), None, back_cb="settings:library")
    assert seen["back_cb"] == "settings:library"
