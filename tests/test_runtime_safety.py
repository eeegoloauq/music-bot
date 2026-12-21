"""Tests for runtime safety, redaction, shutdown, heartbeat, and web headers."""

import asyncio
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
import pytest

import bot
import config
from flows import common
import llm
import log_util
import upload_web


def test_redact_secrets_masks_configured_values(monkeypatch):
    monkeypatch.setattr(config, "TG_TOKEN", "123456:SECRET-TG-TOKEN")
    monkeypatch.setattr(config, "NAVI_PASS", "super-secret-navi-pass")
    monkeypatch.setattr(config, "LLM_API_KEY", "sk-secret-llm-key-9999")
    monkeypatch.setattr(config, "SLSKD_API_KEY", "slsk-secret-key")
    raw = "boom url=https://api.telegram.org/bot123456:SECRET-TG-TOKEN pass=super-secret-navi-pass key=sk-secret-llm-key-9999"
    redacted = log_util.redact_secrets(raw)
    assert "SECRET-TG-TOKEN" not in redacted
    assert "super-secret-navi-pass" not in redacted
    assert "sk-secret-llm-key-9999" not in redacted
    assert "***" in redacted
    assert log_util.redact_secrets("normal log line") == "normal log line"


def test_llm_log_buffer_redacts_secrets(monkeypatch):
    monkeypatch.setattr(config, "TG_TOKEN", "999999:TOP-SECRET-BOT-TOKEN")
    handler = llm.RecentLogHandler(maxlen=5)
    record = logging.LogRecord(
        "test", logging.ERROR, __file__, 1,
        "request failed for token %s", ("999999:TOP-SECRET-BOT-TOKEN",), None,
    )
    handler.emit(record)
    entries = handler.recent(5)
    assert len(entries) == 1
    assert "TOP-SECRET-BOT-TOKEN" not in entries[0]
    assert "***" in entries[0]


def test_log_context_filter_sets_ctx():
    flt = log_util.LogContextFilter()
    rec_empty = logging.LogRecord("test", logging.INFO, __file__, 1, "hi", (), None)
    assert flt.filter(rec_empty) is True
    assert rec_empty.ctx == ""

    tok = log_util.set_log_context(42, "cmd_stats")
    try:
        rec = logging.LogRecord("test", logging.INFO, __file__, 1, "hi", (), None)
        assert flt.filter(rec) is True
        assert rec.ctx == " [u=42 act=cmd_stats]"
    finally:
        log_util.reset_log_context(tok)


@pytest.mark.asyncio
async def test_cancel_background_tasks_drains_running_tasks():
    cancelled = asyncio.Event()

    async def worker():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = common._spawn_background(worker())
    await asyncio.sleep(0)
    await common.cancel_background_tasks(timeout=2.0)
    assert cancelled.is_set()
    assert task.done()
    assert task not in common._background_tasks


def test_heartbeat_touch_and_remove(tmp_path):
    hb = tmp_path / "musicbot.heartbeat"
    bot._touch_heartbeat(str(hb))
    assert hb.is_file()
    assert hb.read_text(encoding="utf-8").strip().isdigit()
    bot._remove_heartbeat(str(hb))
    assert not hb.exists()


@pytest.mark.asyncio
async def test_error_handler_sends_throttled_redacted_owner_alert(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [111])
    monkeypatch.setattr(config, "TG_TOKEN", "777:ALERT-SECRET-TOKEN")
    bot._last_error_alerts.clear()

    sent = []

    class FakeBot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)

    ctx = SimpleNamespace(
        error=RuntimeError("failed with 777:ALERT-SECRET-TOKEN"),
        bot=FakeBot(),
        application=SimpleNamespace(bot=SimpleNamespace(_request=())),
    )
    await bot._error_handler(None, ctx)
    await bot._error_handler(None, ctx)  # throttled duplicate
    assert len(sent) == 1
    assert sent[0]["chat_id"] == 111
    assert "ALERT-SECRET-TOKEN" not in sent[0]["text"]
    assert "RuntimeError" in sent[0]["text"]


@pytest.mark.asyncio
async def test_upload_web_sets_security_headers(monkeypatch):
    monkeypatch.setattr(upload_web, "UPLOAD_HTTP_TOKEN", "test-upload-token")
    app = upload_web.make_app()
    async with TestClient(TestServer(app)) as client:
        r_index = await client.get("/")
        assert r_index.status == 200
        assert r_index.headers["X-Content-Type-Options"] == "nosniff"
        assert r_index.headers["X-Frame-Options"] == "DENY"
        assert r_index.headers["Referrer-Policy"] == "no-referrer"
        assert "default-src 'none'" in r_index.headers["Content-Security-Policy"]

        r_unauth = await client.post("/upload")
        assert r_unauth.status == 401
        assert r_unauth.headers["X-Content-Type-Options"] == "nosniff"
        assert r_unauth.headers["X-Frame-Options"] == "DENY"


@pytest.mark.asyncio
async def test_track_background_job_reports_running_and_failure():
    common._bg_running.clear()
    common._bg_last.clear()
    assert common.format_background_jobs_summary() == "idle"

    async with common.track_background_job("backup"):
        assert "running: backup" in common.format_background_jobs_summary()
    assert common.format_background_jobs_summary() == "idle"

    with pytest.raises(RuntimeError, match="disk full"):
        async with common.track_background_job("hygiene"):
            raise RuntimeError("disk full")
    assert common.format_background_jobs_summary() == "idle (last failed: hygiene)"


@pytest.mark.asyncio
async def test_scheduled_backup_shows_start_status_and_handles_failure(monkeypatch):
    from flows import backup

    events = []

    class FakeStatus:
        async def delete(self):
            events.append("delete")

        async def edit_text(self, text, **kwargs):
            events.append(("edit", text))

    class FakeBot:
        async def send_message(self, **kwargs):
            events.append(("send", kwargs["text"], kwargs.get("disable_notification")))
            return FakeStatus()

    async def ok_backup(b, chat_id):
        events.append(("run", chat_id))

    monkeypatch.setattr(backup, "send_backup", ok_backup)
    await backup._run_scheduled_backup_once(FakeBot(), 42)
    assert events == [
        ("send", "Building scheduled catalog backup…", True),
        ("run", 42),
        "delete",
    ]

    events.clear()

    async def bad_backup(b, chat_id):
        raise RuntimeError("navidrome timeout")

    monkeypatch.setattr(backup, "send_backup", bad_backup)
    await backup._run_scheduled_backup_once(FakeBot(), 42)
    assert events[0][0] == "send"
    assert events[1][0] == "edit"
    assert "Scheduled backup failed" in events[1][1]
    assert "navidrome timeout" in events[1][1]


@pytest.mark.asyncio
async def test_wait_for_provider_ready_runs_cleanup_and_resume_once(monkeypatch):
    from flows import downloads
    import providers

    statuses = iter([
        providers.ProviderStatus("unavailable", "starting"),
        providers.ProviderStatus("ready", "ok"),
    ])
    spawned = []
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def fake_check():
        return next(statuses)

    monkeypatch.setattr(bot, "_PROVIDER_BOOT_RETRY_DELAYS", (0.1, 0.2, 0.3))
    monkeypatch.setattr(bot.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(providers, "check", fake_check)
    monkeypatch.setattr(providers, "cleanup_orphan_staging", lambda: "cleanup")
    monkeypatch.setattr(downloads, "_resume_pending", lambda app: "resume")
    monkeypatch.setattr(common, "_spawn_background", spawned.append)

    await bot._wait_for_provider_ready(SimpleNamespace())
    assert sleeps == [0.1, 0.2]
    assert spawned == ["cleanup", "resume"]


@pytest.mark.asyncio
async def test_wait_for_provider_ready_stops_on_misconfigured(monkeypatch):
    import providers

    spawned = []

    async def fake_sleep(delay):
        return None

    async def fake_check():
        return providers.ProviderStatus("misconfigured", "missing host")

    monkeypatch.setattr(bot, "_PROVIDER_BOOT_RETRY_DELAYS", (0.1, 0.2))
    monkeypatch.setattr(bot.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(providers, "check", fake_check)
    monkeypatch.setattr(common, "_spawn_background", spawned.append)

    await bot._wait_for_provider_ready(SimpleNamespace())
    assert spawned == []


