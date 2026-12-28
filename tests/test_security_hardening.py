import os, tempfile, unittest
from pathlib import Path

from fastapi.testclient import TestClient

from pod_core import pod_service
from pod_core.database import connect, init_db
from pod_core.pod_service import PinLockedError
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

    # backward compat
    def record_pod_memo(self, **kwargs):
        return self.record_pod_on_devnet(**kwargs)


class SecurityHardeningTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "podpay.db"
        os.environ.pop("PODPAY_SESSION_SECRET", None)
        os.environ["POD_DEMO_LOGIN"] = "1"
        init_db(self.db)
        self.fake = FakeSolanaClient(mode="devnet")
        self.app = create_app(db_path=self.db, solana_client=self.fake, session_secret="test-secret")
        self.client = TestClient(self.app)

    def tearDown(self):
        os.environ.pop("POD_DEMO_LOGIN", None)

    def register(self, name, handle, role, shop_name=None, password="pass123456"):
        return pod_service.register_user(self.db, full_name=name, username_or_phone=handle, role=role, shop_name=shop_name, password=password)

    def login(self, handle, password):
        r = self.client.post("/api/login", json={"handle": handle, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        return r

    def login_as_merchant(self):
        out = self.register("Merchant A", "merchant_a", "merchant", shop_name="Toko A")
        self.login("merchant_a", "pass123456")
        return out

    # 1) 401/403 unauth API
    def test_unauthenticated_mutation_apis_rejected(self):
        # no session
        r = self.client.post("/api/orders", json={"tx_mode":"DIRECT_WALKIN","amount_idr":10000})
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/merchant/integrations", json={"platform":"GoFood","outlet_id_or_name":"X","is_active":True})
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/merchant/staking/topup", json={"amount_idr":50000})
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/courier/integrations", json={"platform":"GoFood","driver_code_or_plate":"D1","is_active":True})
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/claims/NOPE/confirm", json={"confirmation_pin":"1234"})
        self.assertEqual(r.status_code, 401)

    def test_wrong_role_gets_403(self):
        # login as customer then hit merchant endpoints
        self.register("Cust A", "cust_a", "customer")
        self.login("cust_a", "pass123456")
        r = self.client.post("/api/orders", json={"tx_mode":"DIRECT_WALKIN","amount_idr":10000})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/api/merchant/integrations", json={"platform":"GoFood","outlet_id_or_name":"X","is_active":True})
        self.assertEqual(r.status_code, 403)

    # 2) PBKDF2 auth
    def test_password_hash_pbkdf2_and_login_requires_password(self):
        out = self.register("User B", "user_b", "customer", password="secret123")
        conn = connect(self.db)
        try:
            row = conn.execute("SELECT password_hash FROM users WHERE id=?", (out["user"]["id"],)).fetchone()
        finally:
            conn.close()
        ph = row["password_hash"]
        self.assertTrue(ph.startswith("pbkdf2_sha256$"))
        self.assertNotIn("secret123", ph)
        # wrong password rejected
        r = self.client.post("/api/login", json={"handle":"user_b","password":"wrongpass"})
        self.assertEqual(r.status_code, 400)
        # correct password ok
        r = self.client.post("/api/login", json={"handle":"user_b","password":"secret123"})
        self.assertEqual(r.status_code, 200)

    def test_register_requires_password_min_6(self):
        r = self.client.post("/api/register", json={
            "full_name":"User Pendek","username_or_phone":"shortpw","role":"customer","password":"123"
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("minimal 6", r.text.lower())

    # 3) canonical JSON hash v2
    def test_canonical_json_hash_v2_and_verify(self):
        merchant = self.register("Merch C", "merch_c", "merchant", shop_name="Toko C")
        # create walkin order directly
        res = pod_service.create_pod(self.db, merchant_id=merchant["merchant"]["id"], tx_mode="DIRECT_WALKIN", amount_idr=10000)
        order = res["order"]
        # recompute using canonical json formula
        expected = pod_service.compute_unified_hash(
            prev_hash=order["prev_hash"], tx_mode=order["tx_mode"], platform=order["platform"],
            order_id=order["order_id"], pickup_pin=order["pickup_pin"], amount_idr=order["amount_idr"],
            merchant_id=order["merchant_id"], created_at=order["created_at"],
        )
        self.assertEqual(order["pod_hash"], expected)
        # ensure it's not pipe-format by checking pipe formula differs (very likely) and verify_chain passes
        pipe = pod_service.compute_unified_hash_legacy_pipe(
            prev_hash=order["prev_hash"], tx_mode=order["tx_mode"], platform=order["platform"],
            order_id=order["order_id"], pickup_pin=order["pickup_pin"], amount_idr=order["amount_idr"],
            merchant_id=order["merchant_id"], created_at=order["created_at"],
        )
        self.assertNotEqual(expected, pipe)
        chain = pod_service.verify_chain(self.db)
        self.assertTrue(chain["valid"])

    # 4) max hard cap
    def test_max_hard_cap_stops_minting(self):
        # simulate minted_so_far near cap
        self.assertEqual(pod_service.mint_total(10000, 1, minted_so_far=100_000_000), 0)
        self.assertEqual(pod_service.mint_total(10000, 1, minted_so_far=99_999_995), 5)
        # halving to zero
        # block far away: halvings make amount 0
        big_block = 1 + (200 * pod_service.HALVING_INTERVAL)  # way beyond
        self.assertEqual(pod_service.mint_total(10000, big_block, minted_so_far=0), 0)

    # 5) 128-bit claim code
    def test_claim_code_is_128bit(self):
        code = pod_service.generate_claim_code("customer")
        # POD-CUST- + 32 hex chars = 40 chars total
        self.assertTrue(code.startswith("POD-CUST-"))
        hexpart = code.split("-", 2)[-1]
        self.assertEqual(len(hexpart), 32)
        int(hexpart, 16)  # valid hex

    # 6) wrong-pin rate limit
    def test_wrong_pin_rate_limit_locks_claim(self):
        merchant = self.register("Merch D", "merch_d", "merchant", shop_name="Toko D")
        cust = self.register("Cust D", "cust_d", "customer")
        res = pod_service.create_pod(self.db, merchant_id=merchant["merchant"]["id"], tx_mode="DIRECT_WALKIN", amount_idr=10000)
        claim_code = res["customer_claim"]["claim_code"]
        # 5 wrong attempts -> PinLockedError after 5th
        for i in range(5):
            with self.assertRaises((pod_service.ValidationError, PinLockedError)):
                pod_service.confirm_claim(self.db, claim_code, user_id=cust["user"]["id"], confirmation_pin="0000", solana_client=self.fake)
        # now locked even with correct PIN
        with self.assertRaises(PinLockedError) as ctx:
            pod_service.confirm_claim(self.db, claim_code, user_id=cust["user"]["id"], confirmation_pin=res["order"]["pickup_pin"], solana_client=self.fake)
        self.assertIn("terkunci", str(ctx.exception).lower())

    # 7) ONCHAIN_CONFIRMED vs SIMULATED_FALLBACK
    def test_chain_sync_status_onchain_vs_simulated(self):
        merchant = self.register("Merch E", "merch_e", "merchant", shop_name="Toko E")
        cust = self.register("Cust E", "cust_e", "customer")
        res = pod_service.create_pod(self.db, merchant_id=merchant["merchant"]["id"], tx_mode="DIRECT_WALKIN", amount_idr=10000)
        claim_code = res["customer_claim"]["claim_code"]
        pod_service.confirm_claim(self.db, claim_code, user_id=cust["user"]["id"], confirmation_pin=res["order"]["pickup_pin"], solana_client=self.fake)
        order = pod_service.get_claim(self.db, claim_code)
        # order details via list
        conn = connect(self.db)
        try:
            row = conn.execute("SELECT chain_sync_status, solana_mode FROM pod_orders WHERE id=?", (order["pod_order_id"],)).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["chain_sync_status"], "ONCHAIN_CONFIRMED")
        self.assertEqual(row["solana_mode"], "devnet")

    def test_chain_sync_status_simulated_fallback(self):
        fake = FakeSolanaClient(mode="simulated")
        app = create_app(db_path=self.db, solana_client=fake, session_secret="test-secret2")
        # new app same db; use service directly with fake
        merchant = self.register("Merch F", "merch_f", "merchant", shop_name="Toko F")
        cust = self.register("Cust F", "cust_f", "customer")
        res = pod_service.create_pod(self.db, merchant_id=merchant["merchant"]["id"], tx_mode="DIRECT_WALKIN", amount_idr=10000)
        claim_code = res["customer_claim"]["claim_code"]
        pod_service.confirm_claim(self.db, claim_code, user_id=cust["user"]["id"], confirmation_pin=res["order"]["pickup_pin"], solana_client=fake)
        conn = connect(self.db)
        try:
            row = conn.execute("SELECT chain_sync_status FROM pod_orders WHERE id=?", (res["order"]["id"],)).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["chain_sync_status"], "SIMULATED_FALLBACK")


if __name__ == "__main__":
    unittest.main()
