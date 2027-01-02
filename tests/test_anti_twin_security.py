import os
import sys
import json
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock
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


class FakeJoinRequest:
    def __init__(self, user_id, payload):
        self.user = {"id": user_id, "first_name": "Test"}
        self.payload = payload
        self.headers = {"X-Real-IP": "198.51.100.40"}
        self.remote = "198.51.100.40"
        self.app = {"bot": object()}

    def __getitem__(self, key):
        if key == "tg_user":
            return self.user
        raise KeyError(key)

    async def json(self):
        return self.payload


def make_installation_proof(gid, uid, device_id, installation_id, private_key=None):
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    private = private_key or ec.generate_private_key(ec.SECP256R1())
    numbers = private.public_key().public_numbers()
    jwk = {
        "kty": "EC", "crv": "P-256",
        "x": b64u(numbers.x.to_bytes(32, "big")),
        "y": b64u(numbers.y.to_bytes(32, "big")),
    }
    signed_at, nonce = bot.now_ts(), secrets.token_hex(24)
    message = "|".join([str(gid), str(uid), device_id, installation_id,
                        str(signed_at), nonce]).encode()
    der = private.sign(message, ec.ECDSA(hashes.SHA256()))
    r, sig_s = decode_dss_signature(der)
    return {
        "public_key": jwk,
        "signature": b64u(r.to_bytes(32, "big") + sig_s.to_bytes(32, "big")),
        "signed_at": signed_at,
        "nonce": nonce,
    }


class AntiTwinSecurityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.db.execute("DELETE FROM installation_key_nonces")
        bot.db.execute("DELETE FROM channel_installation_key_accounts")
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

    async def _create_active_giveaway(self, gid):
        bot.db.execute(
            "INSERT INTO giveaways(id,channel_id,kind,text,button,winners_cnt,status,created_by,end_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (gid, "@test_channel", "normal", "Test giveaway", "Join", 1, "active", 123, bot.now_ts()+3600),
        )
        bot.db.commit()

    async def _web_join(self, gid, uid, device_id, installation_id, step_up_token=None,
                        device_metadata=None, installation_private_key=None):
        payload = {
            "giveaway_id": gid,
            "device_id": device_id,
            "installation_id": installation_id,
            "device_metadata": device_metadata or {},
            "installation_proof": make_installation_proof(
                gid, uid, device_id, installation_id, private_key=installation_private_key
            ),
        }
        if step_up_token:
            payload["step_up_token"] = step_up_token
        with patch.object(bot, "resolve_channel_scope",
                          new=AsyncMock(return_value=("@test_channel", "Test channel"))):
            return await bot.web_join(FakeJoinRequest(uid, payload))

    async def test_web_join_records_participant_and_blocks_second_account_on_same_device(self):
        gid = 876541
        device_id = "11111111-1111-4111-8111-111111111111"
        installation_id = "22222222-2222-4222-8222-222222222222"
        await self._create_active_giveaway(gid)

        with patch.object(bot, "CHECK_SUBSCRIPTION", False), patch.object(bot, "log_giveaway_event"):
            first = await self._web_join(gid, 700001, device_id, installation_id)
            self.assertEqual(first.status, 200)
            self.assertEqual(bot.db.execute(
                "SELECT COUNT(*) AS n FROM participants WHERE giveaway_id=?", (gid,)
            ).fetchone()["n"], 1)

            second = await self._web_join(gid, 700002, device_id, installation_id)
            self.assertEqual(second.status, 200)
            rows = bot.db.execute(
                "SELECT user_id FROM participants WHERE giveaway_id=?", (gid,)
            ).fetchall()
            self.assertEqual([int(row["user_id"]) for row in rows], [700001])
            self.assertGreaterEqual(bot.db.execute(
                "SELECT COUNT(*) AS n FROM anti_twin_account_links WHERE giveaway_id=?", (gid,)
            ).fetchone()["n"], 2)

    async def test_shared_ip_alone_does_not_block_different_devices(self):
        gid = 876543
        await self._create_active_giveaway(gid)
        phone_metadata = {
            "user_agent": "telegram android webview test",
            "platform": "linux armv8",
            "language": "ru",
        }
        desktop_metadata = {
            "user_agent": "desktop chrome test",
            "platform": "win32",
            "language": "ru",
        }

        with patch.object(bot, "CHECK_SUBSCRIPTION", False), patch.object(bot, "log_giveaway_event"):
            first = await self._web_join(
                gid, 700011,
                "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                device_metadata=phone_metadata,
            )
            self.assertEqual(first.status, 200)

            # Общий IP сам по себе не доказывает, что это один человек.
            second = await self._web_join(
                gid, 700012,
                "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
                device_metadata=phone_metadata,
            )
            self.assertEqual(second.status, 200)
            third = await self._web_join(
                gid, 700013,
                "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
                "ffffffff-ffff-4fff-8fff-ffffffffffff",
                device_metadata=desktop_metadata,
            )
            self.assertEqual(third.status, 200)
            rows = bot.db.execute(
                "SELECT user_id FROM participants WHERE giveaway_id=? ORDER BY user_id", (gid,)
            ).fetchall()
            self.assertEqual([int(row["user_id"]) for row in rows], [700011, 700012, 700013])


    async def test_device_is_reserved_across_all_giveaways_in_same_channel(self):
        first_gid, second_gid = 876550, 876551
        device_id = "12121212-1212-4121-8121-121212121212"
        installation_id = "34343434-3434-4343-8343-343434343434"
        await self._create_active_giveaway(first_gid)
        await self._create_active_giveaway(second_gid)

        with patch.object(bot, "CHECK_SUBSCRIPTION", False), patch.object(bot, "log_giveaway_event"):
            first = await self._web_join(first_gid, 700051, device_id, installation_id)
            self.assertEqual(first.status, 200)
            second = await self._web_join(second_gid, 700052, device_id, installation_id)
            self.assertEqual(second.status, 200)
            self.assertEqual(
                bot.db.execute("SELECT COUNT(*) AS n FROM participants WHERE giveaway_id=?",
                               (second_gid,)).fetchone()["n"], 0
            )

    async def test_installation_key_cannot_be_reused_by_another_account_in_same_channel(self):
        gid = 876552
        await self._create_active_giveaway(gid)
        from cryptography.hazmat.primitives.asymmetric import ec
        shared_key = ec.generate_private_key(ec.SECP256R1())

        with patch.object(bot, "CHECK_SUBSCRIPTION", False), patch.object(bot, "log_giveaway_event"):
            first = await self._web_join(
                gid, 700061,
                "abababab-abab-4bab-8bab-abababababab",
                "cdcdcdcd-cdcd-4dcd-8dcd-cdcdcdcdcdcd",
                installation_private_key=shared_key,
            )
            self.assertEqual(first.status, 200)
            second = await self._web_join(
                gid, 700062,
                "efefefef-efef-4fef-8fef-efefefefefef",
                "01010101-0101-4101-8101-010101010101",
                installation_private_key=shared_key,
            )
            self.assertEqual(second.status, 200)
            self.assertEqual(
                bot.db.execute("SELECT COUNT(*) AS n FROM participants WHERE giveaway_id=?",
                               (gid,)).fetchone()["n"], 1
            )

    async def test_stepup_retry_requires_fresh_installation_proof_nonce(self):
        gid = 876542
        uid = 700003
        device_id = "33333333-3333-4333-8333-333333333333"
        installation_id = "44444444-4444-4444-8444-444444444444"
        await self._create_active_giveaway(gid)
        bot.db.execute(
            "INSERT INTO anti_twin_passkeys(credential_id,user_id,public_key,sign_count,transports_json,created_at,last_used) "
            "VALUES(?,?,?,?,?,?,NULL)",
            ("eligible-test-passkey", uid, b64u(b"public"), 0, "[]", bot.now_ts()-90000),
        )
        bot.db.commit()

        with patch.object(bot, "CHECK_SUBSCRIPTION", False), \
             patch.object(bot, "resolve_channel_scope", new=AsyncMock(return_value=("@test_channel", "Test channel"))), \
             patch.object(bot, "anti_twin_risk_for_join", return_value={"score": 90, "linked_accounts": [700001]}), \
             patch.object(bot, "_stepup_consume", side_effect=[False, True]), \
             patch.object(bot, "log_giveaway_event"):
            first_payload = {
                "giveaway_id": gid, "device_id": device_id, "installation_id": installation_id,
                "installation_proof": make_installation_proof(gid, uid, device_id, installation_id),
            }
            first = await bot.web_join(FakeJoinRequest(uid, first_payload))
            self.assertEqual(first.status, 428)
            first_body = json.loads(first.text)
            self.assertTrue(first_body["verification_required"])

            # The browser must sign again after Passkey: the first nonce was consumed
            # while the server evaluated risk and returned HTTP 428.
            retry_payload = {
                **first_payload,
                "installation_proof": make_installation_proof(gid, uid, device_id, installation_id),
                "step_up_token": "one-time-step-up-token",
            }
            retry = await bot.web_join(FakeJoinRequest(uid, retry_payload))
            self.assertEqual(retry.status, 200)
            self.assertEqual(bot.db.execute(
                "SELECT COUNT(*) AS n FROM participants WHERE giveaway_id=? AND user_id=?", (gid, uid)
            ).fetchone()["n"], 1)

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
