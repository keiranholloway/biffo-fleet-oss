import json, os, stat, subprocess, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PW, TOKEN = "s3cret-pw-XYZ", "tok.en.SECRETVALUE"  # gitleaks:allow (test double, not a credential)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        self._send(200, {"userPoolId": "eu-west-2_abc", "clientId": "cid", "apiUrl": "https://api.example"})

    usernames: list = []

    def do_POST(self):
        d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        H.usernames.append(d["AuthParameters"]["USERNAME"])
        ok = d["AuthParameters"]["PASSWORD"] == PW and d["ClientId"] == "cid"
        self._send(200 if ok else 400, {"AuthenticationResult": {"IdToken": TOKEN}} if ok else {})


class LiveSignin(unittest.TestCase):
    def run_helper(self, pw=PW):
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_port}"
        env = dict(os.environ, BIFFO_DEV_URL=url, LIVE_SIGNIN_COGNITO_ENDPOINT=url,
                   BIFFO_DEV_FOUNDER_EMAIL="f@example.com", BIFFO_DEV_FOUNDER_PASSWORD=pw)
        try:
            return subprocess.run([str(ROOT / "consumer/extensions/biffo/bin/live-signin.sh"), "founder"], env=env, capture_output=True, text=True)
        finally:
            srv.shutdown()

    def test_success_mode_600_and_no_secrets(self):
        r = self.run_helper()
        self.assertEqual(r.returncode, 0, r.stderr)
        for secret in (PW, TOKEN):
            self.assertNotIn(secret, r.stdout + r.stderr)
        path = Path(r.stdout.splitlines()[0])
        self.addCleanup(path.unlink)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.read_text(), TOKEN)

    def test_failure_leaks_nothing(self):
        r = self.run_helper(pw="wrong-pw-ABC")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("wrong-pw-ABC", r.stdout + r.stderr)

    def test_settings_allow_helper_and_deny_posts(self):
        s = json.loads((ROOT / ".claude/settings/verifier.settings.json").read_text())["permissions"]
        self.assertIn("Bash(consumer/extensions/biffo/bin/live-signin.sh:*)", s["allow"])
        for pat in ("-X POST", "-d ", "--data", "-F ", "-T "):
            self.assertTrue(any(pat in d for d in s["deny"] if d.startswith("Bash(curl")), pat)

    def run_persona(self, who, **creds):
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_port}"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("E2E_PERSONA_", "BIFFO_DEV_"))}
        env.update(LIVE_SIGNIN_BASE_URL=url, LIVE_SIGNIN_COGNITO_ENDPOINT=url, **creds)
        H.usernames = []
        try:
            r = subprocess.run([str(ROOT / "consumer/extensions/biffo/bin/live-signin.sh"), who], env=env, capture_output=True, text=True)
        finally:
            srv.shutdown()
        if r.returncode == 0:
            self.addCleanup(Path(r.stdout.splitlines()[0]).unlink)
        return r

    PERSONA_ENV = {"E2E_PERSONA_PASSWORD_REGIONAL_HQ": PW, "E2E_PERSONA_EMAIL_REGIONAL_HQ": "regionalhq@example.com",
              "E2E_PERSONA_PASSWORD_UNIT_STAFF": "other-pw", "E2E_PERSONA_EMAIL_UNIT_STAFF": "unitstaff@example.com"}

    def test_persona_name_in_any_form_resolves_to_one_persona(self):
        """Personas such as "Regional HQ" and "unit-staff": the verifier names a persona the way the
        issue does; every spelling of the same id signs in as that persona, with its own email."""
        for who in ("Regional HQ", "regional-hq", "regional_hq", "REGIONAL_HQ", "regionalhq", "Regional  HQ",
                    "regionalhq@example.com"):
            r = self.run_persona(who, **self.PERSONA_ENV)
            self.assertEqual(r.returncode, 0, (who, r.stderr))
            self.assertEqual(H.usernames, ["regionalhq@example.com"], who)
            self.assertNotIn(PW, r.stdout + r.stderr)

    def test_unknown_persona_names_the_known_ones_and_leaks_nothing(self):
        r = self.run_persona("Brand HQ", **self.PERSONA_ENV)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("regional-hq", r.stderr)
        self.assertIn("unit-staff", r.stderr)
        self.assertNotIn(PW, r.stdout + r.stderr)
        self.assertEqual(H.usernames, [])

    def test_brief_mentions_helper(self):
        self.assertIn("consumer/extensions/biffo/bin/live-signin.sh", (ROOT / ".claude/agents/verifier.md").read_text())


if __name__ == "__main__":
    unittest.main()
