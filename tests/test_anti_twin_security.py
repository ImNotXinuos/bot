import os
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import base64
import hashlib
import secrets

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("DB_PATH", ":memory:")

import bot


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class FakeRequest:
    def __init__(self, user_id, payload):
        self.user = {"id": user_id}
        self.payload = payload

    def __getitem__(self, key):
        if key == "tg_user":
            return self.user
        raise KeyError(key)

    async def json(self):
        return self.payload


class AntiTwinSecurityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.db.execute("DELETE FROM installation_key_nonces")
        bot.db.execute("DELETE FROM installation_key_registry")
        bot.db.execute("DELETE FROM anti_twin_passkey_challenges")
        bot.db.execute("DELETE FROM anti_twin_passkeys")
        bot.db.execute("DELETE FROM anti_twin_stepup_tokens")
        bot.db.commit()

    def test_installation_proof_nonce_is_single_use(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        private = ec.generate_private_key(ec.SECP256R1())
        public = private.public_key().public_numbers()
        x = public.x.to_bytes(32, "big")
        y = public.y.to_bytes(32, "big")
        gid, uid = 42, 9001
        device_id = "device-test"
        installation_id = "install-test"
        signed_at = bot.now_ts()
        nonce = secrets.token_hex(24)
        message = "|".join([str(gid), str(uid), device_id, installation_id,
                            str(signed_at), nonce]).encode()
        der = private.sign(message, ec.ECDSA(hashes.SHA256()))
        r, sig_s = decode_dss_signature(der)
        raw_signature = r.to_bytes(32, "big") + sig_s.to_bytes(32, "big")
        proof = {
            "public_key": {"kty": "EC", "crv": "P-256", "x": b64u(x), "y": b64u(y)},
            "signature": b64u(raw_signature),
            "signed_at": signed_at,
            "nonce": nonce,
        }

        first = bot.verify_installation_proof(gid, uid, device_id, installation_id, proof)
        second = bot.verify_installation_proof(gid, uid, device_id, installation_id, proof)

        self.assertTrue(first[0], first)
        self.assertEqual(second, (False, "replayed_nonce"))

    def test_missing_installation_proof_is_rejected(self):
        self.assertEqual(
            bot.verify_installation_proof(1, 2, "device", "installation", None),
            (False, "missing_proof"),
        )

    def test_installation_proof_is_bound_to_account_giveaway_and_ids(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        private = ec.generate_private_key(ec.SECP256R1())
        numbers = private.public_key().public_numbers()
        jwk = {
            "kty": "EC", "crv": "P-256",
            "x": b64u(numbers.x.to_bytes(32, "big")),
            "y": b64u(numbers.y.to_bytes(32, "big")),
        }
        gid, uid = 42, 9001
        device_id, installation_id = "device-test", "install-test"
        signed_at, nonce = bot.now_ts(), secrets.token_hex(24)
        message = "|".join([str(gid), str(uid), device_id, installation_id,
                            str(signed_at), nonce]).encode()
        der = private.sign(message, ec.ECDSA(hashes.SHA256()))
        r, sig_s = decode_dss_signature(der)
        proof = {
            "public_key": jwk,
            "signature": b64u(r.to_bytes(32, "big") + sig_s.to_bytes(32, "big")),
            "signed_at": signed_at,
            "nonce": nonce,
        }

        self.assertEqual(
            bot.verify_installation_proof(gid, uid, device_id, installation_id, proof)[0],
            True,
        )
        self.assertEqual(
            bot.verify_installation_proof(gid + 1, uid, device_id, installation_id, proof),
            (False, "invalid_signature"),
        )
        self.assertEqual(
            bot.verify_installation_proof(gid, uid + 1, device_id, installation_id, proof),
            (False, "invalid_signature"),
        )
        self.assertEqual(
            bot.verify_installation_proof(gid, uid, device_id, "different-install", proof),
            (False, "invalid_signature"),
        )

    def test_ip_is_only_rate_limit_fallback_without_client_ids(self):
        gid = 987654
        self.assertTrue(bot.allow_registration_attempt(gid, None, None, "203.0.113.10", limit=1))
        self.assertFalse(bot.allow_registration_attempt(gid, None, None, "203.0.113.10", limit=1))
        # Наличие клиентского ID означает, что IP не используется как общий лимитер.
        self.assertTrue(bot.allow_registration_attempt(gid, "device-a", None, "203.0.113.10", limit=1))
        self.assertTrue(bot.allow_registration_attempt(gid, "device-b", None, "203.0.113.10", limit=1))

    async def test_passkey_auth_challenge_cannot_be_replayed(self):
        uid = 777
        credential_id = "credential-test"
        bot.db.execute(
            "INSERT INTO anti_twin_passkeys(credential_id,user_id,public_key,sign_count,transports_json,created_at,last_used) "
            "VALUES(?,?,?,?,?,?,NULL)",
            (credential_id, uid, b64u(b"public-key"), 0, "[]", bot.now_ts()),
        )
        bot.db.execute(
            "INSERT INTO anti_twin_passkey_challenges(user_id,purpose,challenge,expires_at) VALUES(?,?,?,?)",
            (uid, "authenticate", b64u(b"challenge"), bot.now_ts() + 300),
        )
        bot.db.commit()

        fake_webauthn = types.ModuleType("webauthn")
        fake_webauthn.verify_authentication_response = lambda **kwargs: SimpleNamespace(new_sign_count=1)
        request = FakeRequest(uid, {"id": credential_id, "rawId": credential_id, "response": {}})

        with patch.dict(sys.modules, {"webauthn": fake_webauthn}), \
             patch.object(bot, "_webauthn_config", return_value=("example.com", "https://example.com")):
            response = await bot.web_passkey_auth_verify(request)
            self.assertEqual(response.status, 200)
            token_count = bot.db.execute(
                "SELECT COUNT(*) AS n FROM anti_twin_stepup_tokens WHERE user_id=?", (uid,)
            ).fetchone()["n"]
            self.assertEqual(token_count, 1)
            with self.assertRaises(bot.web.HTTPBadRequest):
                await bot.web_passkey_auth_verify(request)

    async def test_registration_cannot_take_over_existing_credential(self):
        owner_uid, attacker_uid = 111, 222
        credential_id = b64u(b"already-owned-credential")
        bot.db.execute(
            "INSERT INTO anti_twin_passkeys(credential_id,user_id,public_key,sign_count,transports_json,created_at,last_used) "
            "VALUES(?,?,?,?,?,?,NULL)",
            (credential_id, owner_uid, b64u(b"owner-key"), 3, "[]", bot.now_ts()),
        )
        bot.db.execute(
            "INSERT INTO anti_twin_passkey_challenges(user_id,purpose,challenge,expires_at) VALUES(?,?,?,?)",
            (attacker_uid, "register", b64u(b"register-challenge"), bot.now_ts() + 300),
        )
        bot.db.commit()

        fake_webauthn = types.ModuleType("webauthn")
        fake_webauthn.verify_registration_response = lambda **kwargs: SimpleNamespace(
            credential_id=b"already-owned-credential",
            credential_public_key=b"attacker-key",
            sign_count=0,
        )
        request = FakeRequest(attacker_uid, {"id": credential_id, "response": {"transports": []}})

        with patch.dict(sys.modules, {"webauthn": fake_webauthn}), \
             patch.object(bot, "_webauthn_config", return_value=("example.com", "https://example.com")):
            with self.assertRaises(bot.web.HTTPConflict):
                await bot.web_passkey_register_verify(request)

        row = bot.db.execute(
            "SELECT user_id,public_key FROM anti_twin_passkeys WHERE credential_id=?", (credential_id,)
        ).fetchone()
        self.assertEqual(row["user_id"], owner_uid)
        self.assertEqual(row["public_key"], b64u(b"owner-key"))


if __name__ == "__main__":
    unittest.main()
