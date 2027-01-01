"""`biffo-fleet init`: create the GitHub App through the manifest flow and write the operator config.

1. A loopback server serves a page that POSTs the manifest (permissions and events from
   consumer.app_spec, the one declared list) to GitHub; the operator approves it in the browser.
2. GitHub redirects back with a one-time code, which is exchanged for the App's id, slug, private key and
   webhook secret.
3. The key and the secret are written at mode 0600 (never overwritten without --force) as soon as GitHub
   returns them, because it returns them only once. Then the bot user id is looked up and config.toml is
   written with the app id, slug and bot user id.

The network and browser steps are injectable (`Flow`) so the tests run against fakes.
"""
from __future__ import annotations

import argparse
import html
import http.client
import http.server
import json
import os
import re
import secrets
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from consumer import app_spec, config

GITHUB = "https://github.com"
API = "https://api.github.com"
DEFAULT_PORT = 8765
WAIT_SECONDS = 600
CONNECTION_SECONDS = 10  # a connection that sends no request is dropped after this


class InitError(RuntimeError):
    pass


def manifest_url(org: str | None, state: str) -> str:
    base = f"{GITHUB}/organizations/{org}/settings/apps/new" if org else f"{GITHUB}/settings/apps/new"
    return f"{base}?state={state}"


def start_page(manifest: dict, post_url: str) -> str:
    """The page the browser opens: a form that submits the manifest to GitHub on load."""
    return (
        "<!doctype html><html><body><p>Redirecting to GitHub to create the App...</p>"
        f'<form id="f" method="post" action="{html.escape(post_url, quote=True)}">'
        f'<input type="hidden" name="manifest" value="{html.escape(json.dumps(manifest), quote=True)}">'
        '<noscript><button type="submit">Continue to GitHub</button></noscript></form>'
        '<script>document.getElementById("f").submit()</script></body></html>'
    )


def parse_pasted(text: str, state: str) -> str:
    """The code in what the operator pasted: the address GitHub redirected to, or the bare code."""
    text = text.strip()
    shape = r"(?=.*\d)[A-Za-z0-9_.-]{8,}"  # a bare code: long, with a digit, so a stray word is not taken for one
    if "code=" in text:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(text).query or text.lstrip("?"))
        if q.get("state", [""])[0] != state:
            raise InitError("that address belongs to another attempt (state mismatch); use the one from this run")
        text, shape = q.get("code", [""])[0], r"[A-Za-z0-9_.-]+"
    if not re.fullmatch(shape, text):
        raise InitError("that is neither the redirect address nor a code")
    return text


def wait_for_code(manifest: dict, post_url: str, state: str, port: int, timeout: float = WAIT_SECONDS,
                  announce: Callable[[str], None] = print, bind: str = "127.0.0.1", open_browser: bool = True,
                  read_paste: Callable[[float], str | None] | None = None) -> str:
    """Serve the start page on bind:port and return the `code` GitHub redirects back with.

    `read_paste(seconds)` is the way in when the redirect cannot reach this server: it returns a line the
    operator typed, None if there is none yet, and raises EOFError when no input can ever come."""
    got: dict = {}
    done = threading.Event()
    page = start_page(manifest, post_url).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = CONNECTION_SECONDS

        def log_message(self, *a):  # quiet
            pass

        def _send(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            u = urllib.parse.urlparse(self.path)
            if u.path == "/callback":
                q = urllib.parse.parse_qs(u.query)
                if q.get("state", [""])[0] != state or not q.get("code"):
                    self._send(400, b"state mismatch or no code")
                    return
                got["code"] = q["code"][0]
                self._send(200, b"The App was created. You can close this tab and return to the terminal.")
                done.set()
            else:
                self._send(200, page)

    # One thread per connection: a browser's pre-connection that sends nothing must not hold up /callback, nor the
    # shutdown after a pasted code.
    server = http.server.ThreadingHTTPServer((bind, port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}/"
        announce(f"open {url} in a browser and approve the App on GitHub")
        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001 -- the printed URL is enough
                pass
        deadline = time.monotonic() + timeout
        while not done.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                raise InitError("timed out waiting for GitHub to redirect back")
            if read_paste is None:
                done.wait(left)
                continue
            try:
                line = read_paste(min(left, 0.5))
            except EOFError:
                read_paste = None
                continue
            if line and line.strip():
                try:
                    got["code"] = parse_pasted(line, state)
                    done.set()
                except InitError as e:
                    announce(f"{e}; try again")
    finally:
        server.shutdown()
        server.server_close()
    return got["code"]


def _http_json(url: str, method: str = "GET") -> dict:
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "biffo-fleet")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except (OSError, ValueError, urllib.error.HTTPError, http.client.HTTPException) as e:
        raise InitError(f"{method} {url} failed: {e}") from e


def convert_code(code: str) -> dict:
    return _http_json(f"{API}/app-manifests/{code}/conversions", "POST")


def bot_user_id(slug: str) -> int:
    got = _http_json(f"{API}/users/{slug}%5Bbot%5D")
    try:
        return int(got["id"])
    except (KeyError, TypeError, ValueError) as e:
        raise InitError(f"no bot user id for {slug}[bot]") from e


@dataclass
class Flow:
    """The external steps of init; tests replace them."""
    wait_for_code: Callable[..., str] = wait_for_code
    convert: Callable[[str], dict] = convert_code
    bot_user_id: Callable[[str], int] = bot_user_id


def write_secret_file(path: Path, data: str, force: bool) -> None:
    """Create `path` at mode 0600 (the mode is set at creation: the content is never readable by others)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise InitError(f"{path} exists; use --force to replace it") from None
    with os.fdopen(fd, "w") as fh:
        fh.write(data)
    os.chmod(path, 0o600)


def render_config(*, app_id: str, slug: str, bot_id: int, key_path: Path, owners: list[str],
                  event_source: str | None = None, ingress_url: str | None = None) -> str:
    q = json.dumps
    text = (
        "# Written by `biffo-fleet init`. See config.example.toml for every key.\n\n"
        "[app]\n"
        f"id = {q(app_id)}\nslug = {q(slug)}\nbot_user_id = {bot_id}\nkey_path = {q(str(key_path))}\n\n"
        "[owners]\n"
        f"logins = {q(owners)}\n\n"
        "[repos]\nenabled = []\n"
    )
    if event_source:
        text += f"\n[events]\nsource = {q(event_source)}\n"
    if ingress_url:
        text += f"\n[aws]\ningress_url = {q(ingress_url)}\n"
    config.from_dict(tomllib.loads(text))  # never write a config the loader would reject
    return text


def _unfinished(error: InitError, *, org: str | None, app_id: str, slug: str, key_path: Path,
                cfg_path: Path) -> InitError:
    """`error` from a step after the App was created and its key saved, with what the operator must do."""
    owner = f"/organizations/{org}" if org else ""
    stale = (f" The old {cfg_path} is unchanged and still names the previous App, whose key --force replaced."
             if cfg_path.exists() else "")
    return InitError(
        f"{error}\n"
        f"the App {slug} (id {app_id}) WAS created and its key is saved in {key_path}, but {cfg_path} was not "
        f"written.{stale}\n"
        f"Before running again, delete that App at {GITHUB}{owner}/settings/apps/{slug} (App names are unique "
        f"on GitHub) and remove {key_path} and any webhook-secret beside it.\n"
        f"To keep the App instead, write {cfg_path} by hand (see config.example.toml); its bot_user_id is the "
        f"`id` at {API}/users/{slug}%5Bbot%5D")


def run(args: argparse.Namespace, flow: Flow | None = None) -> int:
    flow = flow or Flow()
    cfg_path = config.config_path()
    if cfg_path.exists() and not args.force:
        print(f"{cfg_path} already exists; use --force to replace it", file=sys.stderr)
        return 1
    key_path, secret_path = cfg_path.parent / "app.pem", cfg_path.parent / "webhook-secret"
    for path in (key_path, secret_path):  # found now, not after an App exists whose key could not be saved
        if path.exists() and not args.force:
            print(f"init: {path} exists; use --force to replace it. If an unfinished run left it, delete that "
                  f"run's App on GitHub first", file=sys.stderr)
            return 1
    port = args.port
    state = secrets.token_urlsafe(16)
    manifest = app_spec.manifest(
        args.name, args.homepage, f"http://127.0.0.1:{port}/callback", args.webhook_url)
    try:
        code = flow.wait_for_code(manifest, manifest_url(args.org, state), state, port)
        app = flow.convert(code)
        for key in ("id", "slug", "pem"):
            if not app.get(key):
                raise InitError(f"GitHub's response has no {key!r}")
        slug = str(app["slug"])
        write_secret_file(key_path, str(app["pem"]), args.force)  # first: GitHub never returns it again
        if app.get("webhook_secret"):
            write_secret_file(secret_path, str(app["webhook_secret"]), args.force)
        try:
            bot_id = flow.bot_user_id(slug)
        except InitError as e:
            raise _unfinished(e, org=args.org, app_id=str(app["id"]), slug=slug, key_path=key_path,
                              cfg_path=cfg_path) from e
        text = render_config(app_id=str(app["id"]), slug=slug, bot_id=bot_id, key_path=key_path,
                             owners=list(args.owner or []),
                             event_source=getattr(args, "event_source", None),  # set by `biffo-fleet setup`
                             ingress_url=getattr(args, "ingress_url", None))
    except InitError as e:
        print(f"init: {e}", file=sys.stderr)
        return 1
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    partial = cfg_path.with_name(cfg_path.name + ".tmp")
    partial.write_text(text)
    os.replace(partial, cfg_path)  # whole or absent: an interrupted run leaves no half-written config
    print(f"wrote {cfg_path} and {key_path} (mode 0600)")
    if not getattr(args, "guided", False):
        print(f"next: install the App ({GITHUB}/apps/{slug}) on your account, then run `biffo-fleet doctor`")
    return 0
