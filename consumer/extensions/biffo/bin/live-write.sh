#!/bin/sh
# A write against DEV only, as a test persona (owner-approved: the live verifier may write on dev).
# Usage: consumer/extensions/biffo/bin/live-write.sh <token-file> <POST|PUT|PATCH|DELETE> <path-or-url> [json-file | json]
#   <token-file>  the file consumer/extensions/biffo/bin/live-signin.sh printed (the ID token is read from it, never printed)
#   <path-or-url> a path (/api/v1/...) on the dev API, or a full URL on the dev site or the dev API
#   [json-file | json]  the request body: a JSON file, or the JSON itself (`{...}`); omitted: no body
# Dev is the environment the verifier already has: LIVE_SIGNIN_BASE_URL, else BIFFO_DEV_URL (the site), and the API
# from BIFFO_DEV_API_URL, else the site's /.well-known/biffo-identity.json. Any other origin is refused: the
# verifier's curl writes stay denied, so this is its only write path. Prints the status line and the response body.
exec python3 - "$@" <<'PY'
import json, os, sys, urllib.error, urllib.parse, urllib.request

def die(msg):
    print(f"live-write: {msg}", file=sys.stderr)
    sys.exit(1)

if len(sys.argv) < 4:
    die("usage: live-write.sh <token-file> <POST|PUT|PATCH|DELETE> <path-or-url> [json-file | json]")
token_file, method, target = sys.argv[1], sys.argv[2].upper(), sys.argv[3]
body_file = sys.argv[4] if len(sys.argv) > 4 else None
if method not in ("POST", "PUT", "PATCH", "DELETE"):
    die(f"method must be POST, PUT, PATCH or DELETE (read with curl GET), not {method!r}")
site = (os.environ.get("LIVE_SIGNIN_BASE_URL") or os.environ.get("BIFFO_DEV_URL") or "").rstrip("/")
if not site:
    die("no dev site (LIVE_SIGNIN_BASE_URL / BIFFO_DEV_URL is not set)")
api = (os.environ.get("BIFFO_DEV_API_URL") or "").rstrip("/")
if not api:
    try:
        with urllib.request.urlopen(site + "/.well-known/biffo-identity.json", timeout=20) as r:
            ident = json.load(r)
        found = [ident.get(k) for k in ("apiUrl", "api_url", "apiBaseUrl", "api")]
        found += [v.get(k) for v in ident.values() if isinstance(v, dict) for k in ("apiUrl", "api_url", "apiBaseUrl", "api")]
        api = next((str(v).rstrip("/") for v in found if isinstance(v, str) and v), "")
    except Exception as e:
        die(f"could not read the dev identity document at {site}: {type(e).__name__}")
base = api or site

def origin(url):
    u = urllib.parse.urlsplit(url)
    return (u.scheme.lower(), (u.hostname or "").lower(), u.port)

url = target if "://" in target else base + "/" + target.lstrip("/")
allowed = {origin(site)} | ({origin(api)} if api else set())
if origin(url) not in allowed or not urllib.parse.urlsplit(url).hostname:
    die(f"{url} is not on dev ({', '.join(sorted(o[1] for o in allowed))}): writes are allowed on dev only")
try:
    token = open(token_file).read().strip()
except OSError as e:
    die(f"could not read the token file: {type(e).__name__}")
data = None
headers = {"Authorization": f"Bearer {token}"}
if body_file:
    try:
        # the script itself is python's stdin, so a body comes as a file or inline
        data = body_file.encode() if body_file.lstrip()[:1] in ("{", "[") else open(body_file, "rb").read()
        json.loads(data)
    except (OSError, ValueError) as e:
        die(f"the body is not readable JSON: {type(e).__name__}")
    headers["Content-Type"] = "application/json"
req = urllib.request.Request(url, data=data, method=method, headers=headers)
try:
    with urllib.request.urlopen(req, timeout=60) as r:
        status, out = r.status, r.read()
except urllib.error.HTTPError as e:
    status, out = e.code, e.read()
except Exception as e:
    die(f"{method} {url} failed: {type(e).__name__}")
print(f"{status} {method} {url}")
print(out.decode("utf-8", "replace")[:20000])
sys.exit(0 if status < 400 else 2)
PY
