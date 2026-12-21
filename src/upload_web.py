"""One-page web front for the local-upload intake.

Serves a single drop-a-zip page and streams the POSTed file into
``UPLOAD_DIR`` — the same watched folder the poll loop in ``uploads.py``
consumes, so a browser upload and a Samba/scp drop are literally the same
thing to the pipeline. The body streams to ``UPLOAD_DIR/.incoming/<uuid>``
and is renamed into place only when complete, so the watcher can never grab
a half-received file.

Off by default: the server only starts when ``UPLOAD_HTTP_PORT`` is set.
The listener requires ``UPLOAD_HTTP_TOKEN``; uploads use Bearer authentication.
The public page contains only a token field and upload controls. Use HTTPS for
remote access so the token and audio remain private in transit.
"""

import asyncio
from datetime import datetime, timezone
import hmac
import logging
import os
import uuid
from urllib.parse import unquote

from aiohttp import web

import analytics
import config
from config import UPLOAD_DIR, UPLOAD_HTTP_TOKEN, UPLOAD_MAX_TOTAL_BYTES
from uploads import AUDIO_EXTS

logger = logging.getLogger(__name__)

_INCOMING = ".incoming"
_runner: web.AppRunner | None = None

INDEX_HTML = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>music drop</title>
<link rel="icon" href="data:,">
<style>
  :root { color-scheme: light dark; font-family: system-ui, sans-serif }
  body { display: grid; place-items: center; min-height: 100dvh; margin: 0;
         background: Canvas; color: CanvasText }
  main { width: min(420px, 92vw); text-align: center }
  h1 { font-size: 1.25rem; font-weight: 600 }
  #token { box-sizing: border-box; width: 100%; margin-bottom: 1rem; padding: .6rem }
  #drop { border: 2px dashed color-mix(in srgb, CanvasText 30%, transparent);
          border-radius: 14px; padding: 3rem 1rem; cursor: pointer;
          transition: border-color .15s, background .15s }
  #drop.hover { border-color: #7aa2f7;
                background: color-mix(in srgb, #7aa2f7 8%, transparent) }
  #bar { height: 6px; border-radius: 3px; margin-top: 1.2rem; overflow: hidden;
         background: color-mix(in srgb, CanvasText 12%, transparent);
         visibility: hidden }
  #fill { height: 100%; width: 0; background: #7aa2f7; transition: width .1s }
  #msg { min-height: 1.4em; margin-top: .8rem; font-size: .95rem; opacity: .85 }
  small { opacity: .55 }
</style>
<main>
  <h1>&#127925; drop an album</h1>
  <label for="token">Upload token</label>
  <input id="token" type="password" autocomplete="off" spellcheck="false" required>
  <div id="drop">drop a .zip here<br><small>or click to pick a file</small></div>
  <input id="file" type="file" hidden accept=".zip,audio/*">
  <div id="bar"><div id="fill"></div></div>
  <p id="msg"></p>
  <small>tagging &amp; status happen bot-side &mdash; watch Telegram</small>
</main>
<script>
  const drop = document.getElementById('drop'), pick = document.getElementById('file'),
        bar = document.getElementById('bar'), fill = document.getElementById('fill'),
        msg = document.getElementById('msg'), token = document.getElementById('token');
  drop.onclick = () => pick.click();
  pick.onchange = () => pick.files[0] && send(pick.files[0]);
  ['dragover', 'dragenter'].forEach(t => drop.addEventListener(t, e => {
    e.preventDefault(); drop.classList.add('hover');
  }));
  ['dragleave', 'drop'].forEach(t => drop.addEventListener(t, e => {
    e.preventDefault(); drop.classList.remove('hover');
  }));
  drop.addEventListener('drop', e => {
    const f = e.dataTransfer.files[0];
    if (f) send(f);
  });
  function send(file) {
    if (!token.value) {
      msg.textContent = 'Enter the upload token first.';
      token.focus();
      return;
    }
    const form = new FormData();
    form.append('file', file);
    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/upload');
    xhr.setRequestHeader('Authorization', 'Bearer ' + token.value);
    bar.style.visibility = 'visible';
    msg.textContent = 'uploading ' + file.name + '…';
    xhr.upload.onprogress = e => {
      if (e.lengthComputable) fill.style.width = (100 * e.loaded / e.total) + '%';
    };
    xhr.onload = () => {
      if (xhr.status === 200) {
        msg.textContent = '✓ received — processing status arrives in Telegram';
        fill.style.width = '100%';
      } else {
        msg.textContent = '✗ ' + (xhr.responseText || xhr.status);
      }
    };
    xhr.onerror = () => { msg.textContent = '✗ upload failed'; };
    xhr.send(form);
  }
</script>
</html>
"""


_INDEX_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


async def _index(_request: web.Request) -> web.Response:
    return web.Response(
        text=INDEX_HTML, content_type="text/html",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": _INDEX_CSP,
        },
    )


async def _upload(request: web.Request) -> web.Response:
    if not request.content_type.startswith("multipart/"):
        raise web.HTTPBadRequest(text="multipart form upload expected")
    part = None
    async for p in await request.multipart():
        if p.filename:
            part = p
            break
    if part is None:
        raise web.HTTPBadRequest(text="no file in request")

    # unquote: non-browser clients (aiohttp included) percent-encode the
    # Content-Disposition filename; basename after, so an encoded slash
    # can't reintroduce a path
    name = os.path.basename(unquote(part.filename))
    ext = os.path.splitext(name)[1].lower()
    if not name or (ext != ".zip" and ext not in AUDIO_EXTS):
        raise web.HTTPBadRequest(text="only .zip or a single audio file")

    incoming = os.path.join(UPLOAD_DIR, _INCOMING)
    os.makedirs(incoming, exist_ok=True)
    tmp = os.path.join(incoming, uuid.uuid4().hex)
    received = 0
    try:
        with open(tmp, "wb") as out:
            while chunk := await part.read_chunk(1 << 20):
                received += len(chunk)
                if received > UPLOAD_MAX_TOTAL_BYTES:
                    raise web.HTTPRequestEntityTooLarge(
                        max_size=UPLOAD_MAX_TOTAL_BYTES, actual_size=received)
                out.write(chunk)
        dest = os.path.join(UPLOAD_DIR, name)
        if os.path.exists(dest):  # same name again — keep both, let intake sort it
            dest = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex[:6]}-{name}")
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

    logger.info("Web upload received: %s (%d bytes)", os.path.basename(dest), received)
    return web.json_response({"ok": True, "name": os.path.basename(dest)})



_rewind_cache: dict[tuple[str, int], dict] = {}
_REWIND_CACHE_MAX = 32


def _normalize_rewind_period(raw: str | None) -> str:
    p = (raw or "").strip().lower()
    if not p:
        return f"year:{datetime.now(timezone.utc).year}"
    if p in {"week", "month", "all"}:
        return p
    if p.isdigit() and len(p) == 4:
        return f"year:{p}"
    if p.startswith("year:") and p[5:].isdigit() and len(p[5:]) == 4:
        return p
    raise web.HTTPBadRequest(text="invalid period (use week, month, all, or YYYY)")


async def _api_rewind_years(_request: web.Request) -> web.Response:
    if not analytics.is_configured():
        raise web.HTTPServiceUnavailable(text="navidrome analytics database not configured")
    years = await asyncio.to_thread(analytics.available_years)
    return web.json_response(
        {"version": 1, "years": years},
        headers={"Cache-Control": "no-store"},
    )


async def _api_rewind(request: web.Request) -> web.Response:
    if not analytics.is_configured():
        raise web.HTTPServiceUnavailable(text="navidrome analytics database not configured")
    period_key = _normalize_rewind_period(request.query.get("period"))
    latest_id = await asyncio.to_thread(analytics.latest_scrobble_id)
    cache_key = (period_key, latest_id)
    payload = _rewind_cache.get(cache_key)
    if payload is None:
        report = await asyncio.to_thread(analytics.build_report, period_key)
        payload = analytics.report_to_dict(report)
        if len(_rewind_cache) >= _REWIND_CACHE_MAX:
            _rewind_cache.clear()
        _rewind_cache[cache_key] = payload
    return web.json_response(payload, headers={"Cache-Control": "no-store"})


def make_app() -> web.Application:
    if not UPLOAD_HTTP_TOKEN.strip():
        raise ValueError("UPLOAD_HTTP_TOKEN is required when the upload page is enabled")
    expected_token = UPLOAD_HTTP_TOKEN.encode("utf-8")

    @web.middleware
    async def authenticate(request: web.Request, handler):
        # The static page lets the browser ask for the token. Every other
        # route is authenticated before multipart parsing or filesystem work.
        if request.path == "/" and request.method in {"GET", "HEAD"}:
            return await handler(request)
        scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
        supplied_bytes = supplied.encode("utf-8", errors="surrogateescape")
        rewind_tok = (config.REWIND_API_TOKEN or "").strip().encode("utf-8")
        allowed = [expected_token]
        if request.path.startswith("/api/rewind") and rewind_tok:
            allowed.append(rewind_tok)
        if scheme.lower() != "bearer" or not any(hmac.compare_digest(supplied_bytes, t) for t in allowed):
            raise web.HTTPUnauthorized(
                text="valid upload token required",
                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
            )
        return await handler(request)

    @web.middleware
    async def security_headers(request: web.Request, handler):
        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            exc.headers.setdefault("X-Content-Type-Options", "nosniff")
            exc.headers.setdefault("X-Frame-Options", "DENY")
            exc.headers.setdefault("Referrer-Policy", "no-referrer")
            raise
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    # our own streaming cap does the real limiting; client_max_size just must
    # not undercut it (aiohttp's default is 1 MiB)
    app = web.Application(
        client_max_size=UPLOAD_MAX_TOTAL_BYTES + (1 << 20),
        middlewares=[security_headers, authenticate],
    )
    app.add_routes([
        web.get("/", _index),
        web.post("/upload", _upload),
        web.get("/api/rewind", _api_rewind),
        web.get("/api/rewind/years", _api_rewind_years),
    ])
    return app


async def start(port: int) -> None:
    global _runner
    if not port:
        return
    app = make_app()  # Validate credentials before touching the intake folder.
    # partial files from a crashed session would sit in .incoming forever
    incoming = os.path.join(UPLOAD_DIR, _INCOMING)
    if os.path.isdir(incoming):
        for stale in os.listdir(incoming):
            try:
                os.remove(os.path.join(incoming, stale))
            except OSError:
                pass
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", port).start()
    except BaseException:
        await runner.cleanup()
        raise
    _runner = runner
    logger.info("Upload page listening on :%d", port)


async def stop() -> None:
    global _runner
    if _runner is not None:
        await _runner.cleanup()
        _runner = None
