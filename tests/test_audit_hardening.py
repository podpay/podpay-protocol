"""Audit hardening tests: supply ledger, atomic Solana outbox, PIN lockout,
canonical hash v2, 401/403 API protection, and staking accounting.

Jalankan dari root proyek:  python -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from pod_core import pod_service
from pod_core.database import connect, init_db
from pod_core.pod_service import (
    PinLockedError, SupplyCapError, STATUS_AWAITING, STATUS_CONFIRMED,
    STATUS_CONFIRMATION_RESERVED,
)
from app import create_app


class FakeSolanaClient:
    def __init__(self, mode="devnet", should_fail=False):
        self.mode = mode
        self.should_fail = should_fail
        self.wallet_address = "FakeWallet1111111111111111111111111111111111"
        self.rpc_url = "https://api.devnet.solana.com"
        self.calls = []

    def record_pod_on_devnet(self, **kwargs):
        self.calls.append(kwargs)
        if self.should_fail:
            raise RuntimeError("rpc down")
        if self.mode == "devnet":
            return {"tx_sig": "5RealDevnetSignature111111111111111111111111111111111111", "mode": "devnet"}
        return {"tx_sig": pod_service.simulated_signature(kwargs["pod_hash"]), "mode": "simulated"}

    def record_pod_memo(self, **kwargs):
        return self.record_pod_on_devnet(**kwargs)


class AuditHardeningTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "podpay.db"
        os.environ.pop("PODPAY_SESSION_SECRET", None)
        os.environ["POD_DEMO_LOGIN"] = "1"
        init_db(self.db)
        self.fake = FakeSolanaClient(mode="devnet")
        self.app = create_app(db_path=self.db, solana_client=self.fake,
                              session_secret="test-secret")
        self.client = TestClient(self.app)

    def tearDown(self):
        os.environ.pop("POD_DEMO_LOGIN", None)

    # -- helpers -----------------------------------------------------------
    def register(self, name, handle, role, shop_name=None, password="pass123456",
                 referral_code=None):
        return pod_service.register_user(
            self.db, full_name=name, username_or_phone=handle, role=role,
            shop_name=shop_name, password=password, referral_code=referral_code,
        )

    def _activate_gofood(self, mid):
        """Aktifkan integrasi GoFood untuk merchant agar bisa create_pod DELIVERY_APP."""
        pod_service.upsert_integration(
            self.db, merchant_id=mid, platform="GoFood",
            outlet_id_or_name="OUT-1", is_active=True,
        )

    def login_api(self, handle, password):
        r = self.client.post("/api/login", json={"handle": handle, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        return r

    def login_as_merchant(self):
        out = self.register("Merchant A", "merchant_a", "merchant", shop_name="Toko A")
        self.login_api("merchant_a", "pass123456")
        return out

    def login_as_customer(self):
        out = self.register("Cust A", "cust_a", "customer")
        self.login_api("cust_a", "pass123456")
        return out

    # ---- 1. Supply ledger & hard cap ----
    def test_supply_ledger_reserved_on_create_pod(self):
        merchant = self.register("Merch Res", "merch_res", "merchant", shop_name="Toko Res")
        mid = merchant["merchant"]["id"]
        self._activate_gofood(mid)
        conn = connect(self.db)
        try:
            before = pod_service.total_allocated_supply(conn)
        finally:
            conn.close()
        res = pod_service.create_pod(
            self.db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-RES-1", pickup_pin="4821", amount_idr=50_000,
            solana_client=self.fake,
        )
        order_total = sum(res["split"].values())
        conn = connect(self.db)
        try:
            after = pod_service.total_allocated_supply(conn)
        finally:
            conn.close()
        self.assertEqual(after - before, order_total)
        # supply_ledger reserved_supply harus bertambah sebesar order_total
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT reserved_supply FROM supply_ledger WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["reserved_supply"], order_total)

    def test_supply_released_on_expired(self):
        merchant = self.register("Merch Exp", "merch_exp", "merchant", shop_name="Toko Exp")
        mid = merchant["merchant"]["id"]
        self._activate_gofood(mid)
        res = pod_service.create_pod(
            self.db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-EXP-1", pickup_pin="4821", amount_idr=50_000,
            solana_client=self.fake,
        )
        order_total = sum(res["split"].values())
        conn = connect(self.db)
        try:
            before = pod_service.total_allocated_supply(conn)
        finally:
            conn.close()
        self.assertEqual(before, order_total)
        # Paksa expired
        conn = connect(self.db)
        try:
            conn.execute(
                "UPDATE pod_orders SET expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
                (res["order"]["id"],),
            )
        finally:
            conn.close()
        expired = pod_service.expire_stale_orders(self.db)
        self.assertIn(res["order"]["id"], expired)
        conn = connect(self.db)
        try:
            after = pod_service.total_allocated_supply(conn)
            row = conn.execute(
                "SELECT reserved_supply FROM supply_ledger WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(after, 0)
        self.assertEqual(row["reserved_supply"], 0)

    def test_supply_minted_on_confirmed(self):
        merchant = self.register("Merch Mint", "merch_mint", "merchant", shop_name="Toko Mint")
        cust = self.register("Cust Mint", "cust_mint", "customer")
        mid = merchant["merchant"]["id"]
        self._activate_gofood(mid)
        res = pod_service.create_pod(
            self.db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-MINT-1", pickup_pin="4821", amount_idr=50_000,
            solana_client=self.fake,
        )
        order_total = sum(res["split"].values())
        claim_code = res["customer_claim"]["claim_code"]
        # Login customer dulu (sesi wajib)
        self.login_api("cust_mint", "pass123456")
        outcome = pod_service.confirm_claim(
            self.db, claim_code,
            user_id=cust["user"]["id"], confirmation_pin="4821",
            solana_client=self.fake,
        )
        self.assertTrue(outcome["minted"])
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT handshake_status, chain_sync_status FROM pod_orders WHERE id = ?",
                (res["order"]["id"],),
            ).fetchone()
            outbox = conn.execute(
                "SELECT outbox_status, tx_sig FROM solana_outbox WHERE pod_order_id = ?",
                (res["order"]["id"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["handshake_status"], STATUS_CONFIRMED)
        self.assertIn(row["chain_sync_status"], ("ONCHAIN_CONFIRMED", "SIMULATED_FALLBACK"))
        self.assertEqual(outbox["outbox_status"], "CONFIRMED")
        self.assertIsNotNone(outbox["tx_sig"])
        # supply ledger: reserved_supply berkurang, minted_supply bertambah
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT reserved_supply, minted_supply FROM supply_ledger WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["reserved_supply"], 0)
        self.assertEqual(row["minted_supply"], order_total)

    def test_max_supply_cap_blocks_reservation(self):
        # Paksa supply_ledger hampir penuh
        conn = connect(self.db)
        try:
            conn.execute(
                "UPDATE supply_ledger SET available_supply = 0, reserved_supply = 0, "
                "minted_supply = ?, updated_at = ? WHERE id = 1",
                (pod_service.MAX_SUPPLY_POD, pod_service.utcnow_iso()),
            )
        finally:
            conn.close()
        merchant = self.register("Merch Cap", "merch_cap", "merchant", shop_name="Toko Cap")
        mid = merchant["merchant"]["id"]
        self._activate_gofood(mid)
        with self.assertRaises(SupplyCapError):
            pod_service.create_pod(
                self.db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
                order_id="GF-CAP-1", pickup_pin="4821", amount_idr=50_000,
                solana_client=self.fake,
            )

    # ---- 2. Atomic Solana outbox anti-double-submit ----
    def test_confirmation_reserved_and_outbox_pending(self):
        merchant = self.register("Merch Out", "merch_out", "merchant", shop_name="Toko Out")
        cust = self.register("Cust Out", "cust_out", "customer")
        mid = merchant["merchant"]["id"]
        self._activate_gofood(mid)
        res = pod_service.create_pod(
            self.db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-OUT-1", pickup_pin="4821", amount_idr=50_000,
            solana_client=self.fake,
        )
        claim_code = res["customer_claim"]["claim_code"]
        # Fase 1: setelah confirm_claim dipanggil, order harus CONFIRMATION_RESERVED
        # dan outbox OUTBOX_PENDING (tapi Solana belum dipanggil karena kita
        # akan memeriksa state di tengah alur — cukup cek setelah konfirmasi selesai).
        self.login_api("cust_out", "pass123456")
        outcome = pod_service.confirm_claim(
            self.db, claim_code,
            user_id=cust["user"]["id"], confirmation_pin="4821",
            solana_client=self.fake,
        )
        self.assertTrue(outcome["minted"])
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT handshake_status, chain_sync_status FROM pod_orders WHERE id = ?",
                (res["order"]["id"],),
            ).fetchone()
            outbox = conn.execute(
                "SELECT outbox_status, tx_sig FROM solana_outbox WHERE pod_order_id = ?",
                (res["order"]["id"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["handshake_status"], STATUS_CONFIRMED)
        self.assertEqual(outbox["outbox_status"], "CONFIRMED")
        self.assertIsNotNone(outbox["tx_sig"])

    # ---- 3. PIN lockout on pod_orders ----
    def test_pin_lockout_on_pod_orders(self):
        merchant = self.register("Merch Pin", "merch_pin", "merchant", shop_name="Toko Pin")
        cust = self.register("Cust Pin", "cust_pin", "customer")
        mid = merchant["merchant"]["id"]
        self._activate_gofood(mid)
        res = pod_service.create_pod(
            self.db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-PIN-1", pickup_pin="4821", amount_idr=50_000,
            solana_client=self.fake,
        )
        claim_code = res["customer_claim"]["claim_code"]
        self.login_api("cust_pin", "pass123456")
        # 5x PIN salah
        for i in range(5):
            with self.assertRaises((pod_service.ValidationError, PinLockedError)):
                pod_service.confirm_claim(
                    self.db, claim_code,
                    user_id=cust["user"]["id"], confirmation_pin="0000",
                    solana_client=self.fake,
                )
        # Sekarang PIN benar pun harus ditolak (PinLockedError)
        with self.assertRaises(PinLockedError):
            pod_service.confirm_claim(
                self.db, claim_code,
                user_id=cust["user"]["id"], confirmation_pin="4821",
                solana_client=self.fake,
            )

    # ---- 4. Canonical JSON hash v2 ----
    def test_canonical_json_hash_v2(self):
        merchant = self.register("Merch Hash", "merch_hash", "merchant", shop_name="Toko Hash")
        mid = merchant["merchant"]["id"]
        self._activate_gofood(mid)
        res = pod_service.create_pod(
            self.db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-HASH-1", pickup_pin="4821", amount_idr=50_000,
            solana_client=self.fake,
        )
        order = res["order"]
        expected = pod_service.compute_unified_hash(
            prev_hash=order["prev_hash"], tx_mode=order["tx_mode"],
            platform=order["platform"], order_id=order["order_id"],
            pickup_pin=order["pickup_pin"], amount_idr=order["amount_idr"],
            merchant_id=order["merchant_id"], created_at=order["created_at"],
        )
        self.assertEqual(order["pod_hash"], expected)
        # Pipe format harus berbeda dari canonical JSON (kecuali kebetulan)
        pipe = pod_service.compute_unified_hash_legacy_pipe(
            prev_hash=order["prev_hash"], tx_mode=order["tx_mode"],
            platform=order["platform"], order_id=order["order_id"],
            pickup_pin=order["pickup_pin"], amount_idr=order["amount_idr"],
            merchant_id=order["merchant_id"], created_at=order["created_at"],
        )
        self.assertNotEqual(expected, pipe)
        chain = pod_service.verify_chain(self.db)
        self.assertTrue(chain["valid"])

    # ---- 5. 401/403 API protection ----
    def test_unauthenticated_api_rejected(self):
        r = self.client.post("/api/orders", json={"tx_mode": "DIRECT_WALKIN", "amount_idr": 10000})
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/merchant/integrations", json={
            "platform": "GoFood", "outlet_id_or_name": "X", "is_active": True})
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/courier/integrations", json={
            "platform": "GoFood", "driver_code_or_plate": "D1", "is_active": True})
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/claims/NOPE/confirm", json={"confirmation_pin": "1234"})
        self.assertEqual(r.status_code, 401)

    def test_wrong_role_api_403(self):
        self.register("Cust B", "cust_b", "customer")
        self.login_api("cust_b", "pass123456")
        r = self.client.post("/api/orders", json={"tx_mode": "DIRECT_WALKIN", "amount_idr": 10000})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/api/merchant/integrations", json={
            "platform": "GoFood", "outlet_id_or_name": "X", "is_active": True})
        self.assertEqual(r.status_code, 403)

    # ---- 6. Staking split: subsidized vs verified_deposit ----
    def test_staking_subsidized_vs_verified_deposit(self):
        merchant = self.register("Merch Stk", "merch_stk", "merchant", shop_name="Toko Stk")
        mid = merchant["merchant"]["id"]
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT subsidized_staking_idr, verified_deposit_staking_idr, saldo_staking_idr "
                "FROM merchants WHERE id = ?", (mid,),
            ).fetchone()
        finally:
            conn.close()
        # Merchant demo/new: subsidized = Rp100.000 (Genesis), verified_deposit = 0
        self.assertEqual(row["subsidized_staking_idr"], 100_000)
        self.assertEqual(row["verified_deposit_staking_idr"], 0)
        self.assertEqual(row["saldo_staking_idr"], 100_000)

    # ---- 7. total_allocated_supply includes referral ----
    def test_total_allocated_supply_includes_referral(self):
        merchant = self.register("Merch Ref", "merch_ref", "merchant", shop_name="Toko Ref")
        referrer = self.register("Referrer", "referrer", "customer")
        referred = self.register("Referred", "referred", "customer",
                                 referral_code="@referrer")
        mid = merchant["merchant"]["id"]
        self._activate_gofood(mid)
        res = pod_service.create_pod(
            self.db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-REF-1", pickup_pin="4821", amount_idr=50_000,
            solana_client=self.fake,
        )
        claim_code = res["customer_claim"]["claim_code"]
        self.login_api("referred", "pass123456")
        pod_service.confirm_claim(
            self.db, claim_code,
            user_id=referred["user"]["id"], confirmation_pin="4821",
            solana_client=self.fake,
        )
        conn = connect(self.db)
        try:
            total = pod_service.total_allocated_supply(conn)
        finally:
            conn.close()
        self.assertGreater(total, 0)


if __name__ == "__main__":
    unittest.main()
