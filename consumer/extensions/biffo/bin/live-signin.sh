#!/bin/sh
# Sign in as a live-test persona/user and write the Cognito ID token to a mode-600 file.
# Usage: consumer/extensions/biffo/bin/live-signin.sh <persona-or-user> [base-url]
# Prints only the token file path (plus the API URL on stderr-free line 2). Never prints the
# token or password. Credentials come from the environment the verifier already receives:
#   persona <id>:  E2E_PERSONA_PASSWORD_<ID> + E2E_PERSONA_EMAIL_<ID>
#   biffo user founder|admin: BIFFO_DEV_<USER>_EMAIL / BIFFO_DEV_<USER>_PASSWORD
# <persona-or-user> is matched to one <ID> ignoring case and punctuation ("Regional HQ",
# "regional-hq", "regional_hq" -> REGIONAL_HQ), or is that persona's email. An issue names a
# persona as a person would ("Regional HQ", "unit-staff").
# Base URL: arg 2, else LIVE_SIGNIN_BASE_URL, else BIFFO_DEV_URL. Its
# /.well-known/biffo-identity.json supplies pool, client, region and API URL.
exec python3 - "$@" <<'PY'
import json, os, re, sys, tempfile, urllib.request, urllib.error

def die(msg):
    print(f"live-signin: {msg}", file=sys.stderr)
    sys.exit(1)

if len(sys.argv) < 2 or not sys.argv[1]:
    die("usage: live-signin.sh <persona-or-user> [base-url]")
who = sys.argv[1]
env = os.environ
# (id, email var, password var) for every persona/user whose password is in the environment.
known = []
for name in sorted(env):
    m = re.fullmatch(r"BIFFO_DEV_(.+)_PASSWORD|E2E_PERSONA_PASSWORD_(.+)", name)
    if m and env[name]:
        ident = m.group(1) or m.group(2)
        known.append((ident, f"BIFFO_DEV_{ident}_EMAIL" if m.group(1) else f"E2E_PERSONA_EMAIL_{ident}", name))

def squash(s):
    return re.sub(r"[^A-Za-z0-9]", "", s).upper()

if "@" in who:
    matches = [k for k in known if env.get(k[1], "").lower() == who.lower()]
else:
    matches = [k for k in known if squash(k[0]) == squash(who)]
names = ", ".join(k[0].lower().replace("_", "-") for k in known) or "none"
if len(matches) != 1:
    die(f"no single persona or user matches '{who}' (known: {names})")
key, e_name, p_name = matches[0]
password = env[p_name]
email = env.get(e_name) or (who if "@" in who else None)
if not email:
    die(f"no email known for '{who}' ({e_name} is not set)")
base = (sys.argv[2] if len(sys.argv) > 2 else "") or env.get("LIVE_SIGNIN_BASE_URL") or env.get("BIFFO_DEV_URL")
if not base:
    die("no base URL (pass as arg 2 or set LIVE_SIGNIN_BASE_URL / BIFFO_DEV_URL)")
base = base.rstrip("/")

try:
    with urllib.request.urlopen(base + "/.well-known/biffo-identity.json", timeout=20) as r:
        ident = json.load(r)
except Exception as e:
    die(f"could not read identity document at {base}: {type(e).__name__}")

def pick(*names):
    for n in names:
        v = ident.get(n)
        if isinstance(v, str) and v:
            return v
    for v in ident.values():
        if isinstance(v, dict):
            for n in names:
                if isinstance(v.get(n), str) and v[n]:
                    return v[n]
    return None

pool = pick("userPoolId", "user_pool_id", "poolId", "cognitoUserPoolId")
client = pick("clientId", "userPoolClientId", "client_id", "cognitoClientId")
api = pick("apiUrl", "api_url", "apiBaseUrl", "api")
region = pick("region", "awsRegion") or (pool.split("_", 1)[0] if pool and "_" in pool else None)
if not client or not region:
    die("identity document lacks client id or region")

endpoint = env.get("LIVE_SIGNIN_COGNITO_ENDPOINT") or f"https://cognito-idp.{region}.amazonaws.com/"
body = json.dumps({"AuthFlow": "USER_PASSWORD_AUTH", "ClientId": client,
                   "AuthParameters": {"USERNAME": email, "PASSWORD": password}}).encode()
req = urllib.request.Request(endpoint, data=body, method="POST", headers={
    "Content-Type": "application/x-amz-json-1.1",
    "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth"})
try:
    with urllib.request.urlopen(req, timeout=20) as r:
        out = json.load(r)
except urllib.error.HTTPError as e:
    die(f"Cognito InitiateAuth rejected the sign-in (HTTP {e.code})")
except Exception as e:
    die(f"Cognito InitiateAuth failed: {type(e).__name__}")
token = (out.get("AuthenticationResult") or {}).get("IdToken")
if not token:
    die("sign-in returned no ID token (challenge required?)")

fd, path = tempfile.mkstemp(prefix=f"live-token-{key.lower()}-", suffix=".jwt")
os.fchmod(fd, 0o600)
with os.fdopen(fd, "w") as f:
    f.write(token)
print(path)
if api:
    print(f"api: {api}")
PY
