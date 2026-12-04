import hashlib
import hmac
import unittest

from consumer.signature import verify

SECRET = "test-secret"
BODY = b'{"action": "opened"}'


def real_signature(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class VerifyTest(unittest.TestCase):
    def test_correct_signature_verifies(self):
        self.assertTrue(verify(SECRET, BODY, real_signature(SECRET, BODY)))

    def test_wrong_secret_fails(self):
        self.assertFalse(verify("wrong-secret", BODY, real_signature(SECRET, BODY)))

    def test_tampered_body_fails(self):
        sig = real_signature(SECRET, BODY)
        self.assertFalse(verify(SECRET, b'{"action": "closed"}', sig))

    def test_missing_header_fails_not_raises(self):
        self.assertFalse(verify(SECRET, BODY, None))

    def test_empty_header_fails(self):
        self.assertFalse(verify(SECRET, BODY, ""))

    def test_missing_sha256_prefix_fails(self):
        # A signature computed correctly but presented without GitHub's own "sha256="
        # prefix must still fail -- accepting a bare hex digest would accept a header an
        # attacker crafted to skip the prefix check entirely.
        raw_hex = hmac.new(SECRET.encode(), BODY, hashlib.sha256).hexdigest()
        self.assertFalse(verify(SECRET, BODY, raw_hex))

    def test_garbage_header_fails(self):
        self.assertFalse(verify(SECRET, BODY, "sha256=not-actually-hex-at-all"))


if __name__ == "__main__":
    unittest.main()
