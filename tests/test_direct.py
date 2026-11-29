"""The fallback, signature handoff and budget use offline fixtures only."""
import json
import io
from unittest.mock import MagicMock
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from direct_chat import configured_miners
from flop_chat import Chat, ChatError, identity, parse_identity
from test_chat import FakeGateway, IDENTITY, KEY, MODEL, NOW, receipt

MINER = {"name": "Offline miner", "address": identity(bytes(range(32)))["address"], "endpoint": "https://miner.example.org"}
REQUEST = "chat-" + "a" * 32
CHANNEL = "0x" + "b" * 64
TX = "0x" + "c" * 64


class DirectTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "ledger.json"
        self.gateway = FakeGateway()
        self.chat = Chat(self.path, self.gateway, expected_did=IDENTITY["did"], clock=lambda: NOW)
        self.direct = self.chat.direct
        self.direct.available = True
        self.assertEqual(self.direct.miners, [])
        self.direct.miners = [MINER]
        self.body = {"request_id": REQUEST, "model": MODEL, "messages": [{"role": "user", "content": "Fixture"}]}
        self.choice = {"request_id": REQUEST, "miner": MINER["address"]}
        self.sign()

    def sign(self):
        challenge = self.chat.new_challenge({"address": IDENTITY["address"]})
        self.chat.enroll({"signature": "0x" + KEY.sign(challenge["message"].encode()).hex()})

    def paid_calls(self):
        return [call for call in self.gateway.calls if call[0] == "/chat/completions"]

    def test_only_explicit_https_miners_are_available(self):
        path = self.path.with_name("direct-miners.json")
        rows = [{**MINER, "endpoint": url} for url in ("http://miner.example.org", "https://127.0.0.1", "https://x.local", "https://[::1]", "https://user@miner.example.org")]
        path.write_text(json.dumps(rows))
        self.assertEqual(configured_miners(path, parse_identity, ChatError), [])
        path.write_text(json.dumps(rows + [MINER, MINER]))
        self.assertEqual(configured_miners(path, parse_identity, ChatError), [MINER])

    def test_manual_direct_quote_uses_requested_escrow_and_token_cap(self):
        body = {**self.body, "route":"direct", "max_tokens":1024}
        self.assertTrue(self.chat.chat(body)["direct_offer"])
        with patch("direct_chat.threading.Thread") as worker:
            self.direct.prepare({**self.choice, "escrow":"0.072"})
        params = worker.call_args.kwargs["args"][1]
        self.assertEqual((params["escrow"], params["duration"], params["maxTokens"]),
                         ("72000000000000000", 1200, 1024))
        self.assertEqual(self.paid_calls(), [])

    def test_bad_direct_slug_does_not_fall_through_to_gateway(self):
        with self.assertRaisesRegex(ChatError, "DIRECT_NOT_ALLOWED"):
            self.chat.chat({**self.body, "route":"direct", "model":MODEL.upper()})
        self.assertEqual(self.paid_calls(), [])

    def test_gateway_success_does_not_offer_direct(self):
        result = self.chat.chat(self.body)
        self.assertTrue(result["completion"]["text"])
        self.assertIsNone(result["state"]["direct"]["request_id"])
        with self.assertRaisesRegex(ChatError, "DIRECT_NOT_ALLOWED"):
            self.direct.prepare(self.choice)

    def test_429_with_released_receipt_offers_same_message_only(self):
        self.gateway.mode = "429"
        result = self.chat.chat(self.body)
        self.assertEqual(result["state"]["direct"]["request_id"], REQUEST)
        self.assertEqual(len(self.paid_calls()), 1)
        with self.assertRaisesRegex(ChatError, "DIRECT_NOT_ALLOWED"):
            self.direct.prepare({**self.choice, "request_id": "chat-" + "e" * 32})
        with self.assertRaisesRegex(ChatError, "DIRECT_MINER_INVALID"):
            self.direct.prepare({**self.choice, "miner": IDENTITY["address"]})
        with patch("direct_chat.threading.Thread") as worker:
            snapshot = self.direct.prepare(self.choice)
            worker.return_value.start.assert_called_once()
            self.assertEqual(worker.call_args.kwargs["args"][1]["messages"], self.body["messages"])
        self.assertEqual(snapshot["direct"]["job"]["phase"], "checking")
        self.assertNotIn("Fixture", json.dumps(snapshot))

    def test_runtime_rejection_stops_before_signature_and_redacts_raw_errors(self):
        self.chat.auth["expires_at"] = NOW * 1000
        self.chat.chat(self.body)
        with patch("direct_chat.threading.Thread"):
            self.direct.prepare(self.choice)
        process = MagicMock()
        process.stdout = io.StringIO(json.dumps({"phase": "not_submitted",
            "error_code": "DIRECT_RUNTIME_UNSUPPORTED", "runtime": 1014015,
            "message": "private RPC details"}) + "\n")
        process.poll.return_value = 0
        with patch.object(self.direct, "start_process", return_value=process):
            self.direct.run(self.direct.job, {"fixture": True})
        job = self.direct.snapshot()["job"]
        self.assertEqual(job["phase"], "stopped")
        self.assertEqual(job["error_code"], "DIRECT_RUNTIME_UNSUPPORTED")
        self.assertEqual(job["runtime"], 1014015)
        self.assertNotIn("private RPC", json.dumps(job))
        self.assertNotIn("payload", job)
        self.assertNotIn(self.direct.job["id"], self.chat.ledger.rows)
        self.assertEqual(self.paid_calls(), [])

    def test_timeout_and_nonterminal_receipt_block_fallback(self):
        self.gateway.mode = "timeout"
        self.gateway.receipts[REQUEST] = receipt(REQUEST, "reserved", 429)
        result = self.chat.chat(self.body)
        self.assertIn(REQUEST, result["state"]["unresolved"])
        self.assertIsNone(result["state"]["direct"]["request_id"])
        with self.assertRaisesRegex(ChatError, "DIRECT_NOT_ALLOWED"):
            self.direct.prepare(self.choice)

    def test_expired_gateway_does_not_submit_or_bypass_external_receipt(self):
        self.chat.auth["expires_at"] = NOW * 1000
        self.assertEqual(self.chat.chat(self.body)["state"]["direct"]["request_id"], REQUEST)
        self.assertEqual(self.paid_calls(), [])
        self.chat.reconcile_request = "chat-" + "f" * 32
        self.assertIsNone(self.chat.snapshot()["direct"]["request_id"])
        with self.assertRaisesRegex(ChatError, "DIRECT_NOT_ALLOWED"):
            self.direct.prepare(self.choice)

    def test_offline_gateway_login_uses_separate_signed_challenge(self):
        original = self.gateway.request

        def unavailable(path, *args):
            if path.startswith("/enroll/wallet/challenge?"):
                raise ChatError("GATEWAY_UNREACHABLE", 502)
            return original(path, *args)

        with patch.object(self.gateway, "request", side_effect=unavailable):
            self.chat.disconnect()
            self.sign()
        self.assertEqual(self.chat.account, IDENTITY)
        self.assertFalse(self.chat.connected())
        self.assertEqual(self.chat.chat(self.body)["state"]["direct"]["request_id"], REQUEST)
        self.assertEqual(self.paid_calls(), [])

    def test_enrollment_expiry_offers_direct_after_same_wallet_login(self):
        original = self.gateway.request

        def expired(path, *args):
            if path == "/enroll/wallet":
                raise ChatError("devnet_enrollment_expired", 403, "This devnet allowance expired.")
            return original(path, *args)

        self.chat.disconnect()
        with patch.object(self.gateway, "request", side_effect=expired):
            self.sign()

        self.assertEqual(self.chat.account, IDENTITY)
        self.assertEqual(self.chat.snapshot()["gateway_block"], "devnet_enrollment_expired")
        self.assertFalse(self.chat.connected())
        self.assertIsNone(self.chat.key)
        self.assertEqual(self.chat.chat(self.body)["state"]["direct"]["request_id"], REQUEST)
        self.assertEqual(self.paid_calls(), [])

    def test_durable_intent_precedes_signature_handoff_and_blocks_replay(self):
        self.gateway.mode = "429"
        self.chat.chat(self.body)
        with patch("direct_chat.threading.Thread"):
            self.direct.prepare(self.choice)
        job = self.direct.job
        job.update(phase="review", payload={"fixture": "public"}, preview={"expires_at": 4e12,
                   "channel_id": CHANNEL, "scan_from": 42, "max_tokens": 48, "fee": "5000000000000000"})
        self.assertEqual(self.direct.sign({"id": job["id"]})["payload"], {"fixture": "public"})
        self.assertFalse(any(r.get("route") == "direct" for r in self.chat.ledger.rows.values()))
        signature = "0x" + "12" * 64

        def write(line):
            journal = json.loads(self.path.read_text(encoding="utf-8"))
            row = journal["requests"][job["id"]]
            self.assertEqual(row["channel_id"], CHANNEL)
            self.assertEqual(row["state"], "unknown")
            self.assertNotIn(signature, json.dumps(journal))
            self.assertEqual(json.loads(line)["signature"], signature)

        job["process"] = SimpleNamespace(stdin=SimpleNamespace(write=write, flush=lambda: None))
        snapshot = self.direct.submit({"id": job["id"], "signature": signature})
        self.assertIn(job["id"], snapshot["unresolved"])
        self.assertIsNone(snapshot["direct"]["request_id"])
        self.assertNotIn(signature, json.dumps(snapshot))
        with self.assertRaisesRegex(ChatError, "DIRECT_PREVIEW_EXPIRED"):
            self.direct.submit({"id": job["id"], "signature": signature})
        job["phase"] = "reconcile"
        self.direct.apply_final(job["row"], {"phase": "settled", "tx": TX,
                                            "miner_paid_raw": "48000000000000000",
                                            "aggregate_gn": "27", "burned_raw": "2000000000000000"})
        self.assertEqual(self.chat.ledger.rows[job["id"]]["terminal_event"], TX)
        self.assertEqual(str(self.chat.session_commitment()), "0.07")
        self.assertIsNone(self.chat.snapshot()["direct"]["request_id"])

    def test_discover_and_add_miner_respect_exclusions_and_ready_filter(self):
        other = identity(bytes(range(1, 33)))["address"]
        blocked = identity(bytes(range(2, 34)))["address"]
        self.path.with_name("excluded-miners.json").write_text(json.dumps([blocked]))
        probe_out = {"ok": True, "block": 380000, "miners": [
            {"name": "LiveReady", "address": other, "endpoint": "https://live.example.org", "status": "ready",
             "ready": True, "model": MODEL, "registry_model": "Qwen/Qwen3-4B", "worker_version": "0.1.537",
             "free_balance_raw": str(250 * 10**18), "min_balance_ok": True},
            {"name": "BlockedOwn", "address": blocked, "endpoint": "https://blocked.example.org", "status": "ready",
             "ready": True, "model": MODEL, "registry_model": "Qwen/Qwen3-4B", "worker_version": "0.1.513",
             "free_balance_raw": str(150 * 10**18), "min_balance_ok": True},
            {"name": "SelfMiner", "address": IDENTITY["address"], "endpoint": "https://self.example.org", "status": "ready",
             "ready": True, "model": MODEL, "registry_model": "Qwen/Qwen3-4B", "worker_version": "0.1.513",
             "free_balance_raw": str(50 * 10**18), "min_balance_ok": True},
        ]}
        with patch("direct_chat.fetch_community_endpoints", return_value=[{"name": "live", "endpoint": "https://live.example.org"}]), \
             patch.object(self.direct, "run_probe", return_value=probe_out):
            snap = self.direct.discover({"include_community": True})
        live = snap["direct"]["live_miners"]
        self.assertEqual([m["address"] for m in live], [other])
        self.assertEqual(snap["direct"]["probed_block"], 380000)
        # Excluded miner stays blocked before any active job.
        self.chat.chat({**self.body, "route": "direct"})
        with self.assertRaisesRegex(ChatError, "DIRECT_MINER_INVALID"):
            self.direct.prepare({"request_id": REQUEST, "miner": blocked, "escrow": "0.2"})
        # Can prepare directly against a verified live ready miner without editing direct-miners.json.
        with patch("direct_chat.threading.Thread") as worker:
            self.direct.prepare({"request_id": REQUEST, "miner": other, "escrow": "0.2"})
        self.assertEqual(worker.call_args.kwargs["args"][1]["endpoint"], "https://live.example.org")
        # add_miner rejects non-HTTPS/local origins and persists verified miners.
        with self.assertRaisesRegex(ChatError, "DIRECT_MINER_INVALID"):
            self.direct.add_miner({"endpoint": "http://bad.example.org"})
        with patch.object(self.direct, "run_probe", return_value={"ok": True, "block": 380001, "miners": [probe_out["miners"][0]]}):
            added = self.direct.add_miner({"endpoint": "https://live.example.org", "name": "LiveReady"})
        self.assertTrue(any(m["address"] == other for m in added["direct"]["miners"]))

    def test_refund_expired_channel_releases_existing_row_without_duplicate(self):
        row_id = "direct-" + "a" * 32
        self.chat.ledger.rows[row_id] = {
            "request_id": row_id, "gateway_request_id": REQUEST, "route": "direct",
            "address": IDENTITY["address"], "model": MODEL, "escrow_raw": str(2 * 10**17),
            "miner": MINER["address"], "channel_id": CHANNEL, "scan_from": 100,
            "created_at": int(NOW * 1000), "state": "unknown", "local_state": "needs_receipt",
            "response_received": False, "reserved_spend": 0.2, "settled_spend": None,
            "settled_spend_raw": None, "terminal_event": None, "max_cost_flop": "0.22",
            "max_tokens": 256, "opening_fee_estimate_raw": "9000000000000000", "opening_fee_cap_raw": "20000000000000000",
        }
        self.chat.ledger.save()
        # Reconcile reports pending + refundable=True
        rec_proc = MagicMock()
        rec_proc.__enter__.return_value = rec_proc
        rec_proc.communicate.return_value = (json.dumps({
            "phase": "pending", "chain_state": "Open", "refundable": True, "refund_method": "timeout", "blocks_remaining": 0,
        }) + "\n", "")
        with patch.object(self.direct, "start_process", return_value=rec_proc):
            snap = self.direct.reconcile({"id": row_id})
        self.assertIn(row_id, snap["unresolved"])
        self.assertTrue(self.chat.ledger.rows[row_id]["refundable"])
        # Prepare refund + sign + submit
        with patch("direct_chat.threading.Thread"):
            snap2 = self.direct.refund_prepare({"id": row_id})
        job = self.direct.job
        self.assertEqual(job["kind"], "refund")
        job.update(phase="review", payload={"fixture": "refund"}, preview={"action": "refund", "method": "timeout",
                   "expires_at": 4e12, "channel_id": CHANNEL, "fee": "9448040700000000", "fee_cap": "20000000000000000",
                   "escrow": str(2 * 10**17)})
        self.assertEqual(self.direct.sign({"id": job["id"]})["payload"], {"fixture": "refund"})
        sig = "0x" + "34" * 64
        sent = []
        job["process"] = SimpleNamespace(stdin=SimpleNamespace(write=sent.append, flush=lambda: None))
        snap3 = self.direct.submit({"id": job["id"], "signature": sig})
        self.assertEqual(list(self.chat.ledger.rows.keys()), [row_id])
        self.assertEqual(self.chat.ledger.rows[row_id]["local_state"], "refunding")
        self.assertEqual(json.loads(sent[0])["signature"], sig)
        # Finalized released event unlocks the chat
        self.direct.apply_final(self.chat.ledger.rows[row_id], {"phase": "released", "tx": TX})
        self.assertEqual(self.chat.ledger.rows[row_id]["state"], "released")
        self.assertEqual(self.chat.ledger.rows[row_id]["terminal_event"], TX)
        self.assertEqual(self.chat.unresolved(), [])
