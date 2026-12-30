"""GitHub, faked at the network boundary, for scripts/container_install_ci.py.

Put on PYTHONPATH, Python imports this at start-up, so the image's own entrypoint and the fleet's real code
run unchanged and only `urllib.request.urlopen` answers differently. Any address it does not know is refused:
nothing reaches GitHub. What GitHub would remember between containers (the App, its installation, the repo's
labels) is kept in $HOME/fake-github.json, written only when it changes.
"""
import io
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

OWNER, REPO, CODE, SLUG = "acme", "acme/widgets", "fakecode1234", "acme-fleet"
STATE = Path(os.environ["HOME"]) / "fake-github.json"
_announced = set()


def say(text: str) -> None:
    print(f"fake-github: {text}", flush=True)


def load() -> dict:
    try:
        return json.loads(STATE.read_text())
    except FileNotFoundError:
        return {"installed": False, "labels": []}


def save(state: dict) -> None:
    STATE.write_text(json.dumps(state))


class Answer(io.BytesIO):
    status = 200
    headers: dict = {}


def throwaway_key() -> str:
    """A key made for this run: `openssl` signs the App's JWTs with it for real."""
    return subprocess.run(["openssl", "genrsa", "2048"], capture_output=True, text=True, check=True,
                          timeout=60).stdout


def answer(method: str, path: str, body: dict):
    state = load()
    if (method, path) == ("POST", f"/app-manifests/{CODE}/conversions"):
        return {"id": 42, "slug": SLUG, "pem": throwaway_key(), "webhook_secret": "fake-webhook-secret"}
    if (method, path) == ("GET", f"/users/{SLUG}%5Bbot%5D"):
        return {"id": 777}
    if (method, path) == ("GET", f"/users/{OWNER}"):
        return {"id": 1, "login": OWNER}
    if (method, path) == ("GET", "/app/installations"):
        if not state["installed"]:  # not yet on the first look; the operator installs the App right after it
            save({**state, "installed": True})
            return []
        return [{"id": 1, "account": {"login": OWNER}}]
    if (method, path) == ("GET", "/app/installations/1"):
        from consumer import app_spec

        return {"permissions": dict(app_spec.PERMISSIONS)}
    if (method, path) == ("POST", "/app/installations/1/access_tokens"):
        return {"token": "fake-token", "expires_at": "2099-01-01T00:00:00Z"}
    if (method, path) == ("GET", "/installation/repositories"):
        return {"repositories": [{"full_name": REPO, "private": True}]}
    if path == f"/repos/{REPO}/labels":
        if method == "POST":
            save({**state, "labels": [*state["labels"], body["name"]]})
            return {"name": body["name"]}
        return [{"name": name} for name in state["labels"]]
    if (method, path) == ("GET", "/app/hook/deliveries"):
        if path not in _announced:
            _announced.add(path)
            say("the delivery log was read")
        return []
    return None


def urlopen(request, data=None, timeout=None, **_):
    if isinstance(request, str):
        request = urllib.request.Request(request, data=data)
    url = urllib.parse.urlsplit(request.full_url)
    method = request.get_method()
    path = re.sub(r"/+$", "", url.path)
    got = None
    if url.netloc == "api.github.com":
        got = answer(method, path, json.loads(request.data) if request.data else {})
    if got is None:
        say(f"refused {method} {request.full_url}")
        raise urllib.error.URLError("not part of the fake GitHub")
    return Answer(json.dumps(got).encode())


urllib.request.urlopen = urlopen
say("active")
