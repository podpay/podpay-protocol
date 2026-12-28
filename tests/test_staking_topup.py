"""Test Progressive Staking: default Rp100rb (kuota 3x) & Top-Up (tanpa jaringan).

Jalankan dari root proyek:  python -m unittest discover -s tests -v
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from pod_core import pod_service  # noqa: E402
from pod_core.database import init_db  # noqa: E402
from pod_core.pod_service import (  # noqa: E402
    MerchantNotFoundError,
    QuotaExceededError,
    ValidationError,
    tier_for_staking,
    topup_staking,
)
from pod_core.solana_client import SolanaProofClient  # noqa: E402


class FakeSolanaClient:
    def record_pod_memo(self, **kwargs):
        return {"tx_sig": "FakeSigTOP", "mode": "simulated", "memo": "fake"}


class StakingBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_topup.db"
        init_db(self.db)
        self.fake = FakeSolanaClient()

    def new_merchant(self, handle="topup_toko", shop="Toko Topup"):
        outcome = pod_service.register_user(
            self.db, full_name="Owner Topup", username_or_phone=handle,
            role="merchant", shop_name=shop, password='pass123456')
        return outcome["user"], outcome["merchant"]

    def walkin(self, merchant_id, amount, pin_note=None, **over):
        kwargs = dict(
            merchant_id=merchant_id, tx_mode="DIRECT_WALKIN", platform=None,
            order_id=None, pickup_pin=None, amount_idr=amount,
            order_note=pin_note, solana_client=self.fake,
        )
        kwargs.update(over)
        return pod_service.create_pod(self.db, **kwargs)


class TestDefaultStakingAndTiers(StakingBase):
    def test_new_merchant_default_100k_quota_300k_tier1(self):
        _user, merchant = self.new_merchant()
        self.assertEqual(merchant["saldo_staking_idr"], 100_000)
        self.assertEqual(merchant["kuota_harian_idr"], 300_000)
        self.assertEqual(merchant["staking_tier"]["level"], 1)
        self.assertEqual(merchant["staking_tier"]["name"], "Starter")

    def test_demo_merchant_fresh_db_uses_same_default(self):
        demo = pod_service.get_merchant(self.db, 1)
        self.assertEqual(demo["saldo_staking_idr"], 100_000)
        self.assertEqual(demo["kuota_harian_idr"], 300_000)
        self.assertEqual(demo["staking_tier"]["label"], "Tier 1 — Starter")

    def test_tier_boundaries(self):
        cases = [
            (0, 0), (99_999, 0),
            (100_000, 1), (499_999, 1),
            (500_000, 2), (999_999, 2),
            (1_000_000, 3), (2_500_000, 3),
        ]
        for saldo, level in cases:
            self.assertEqual(tier_for_staking(saldo)["level"], level, saldo)
        self.assertEqual(tier_for_staking(500_000)["name"], "Growing")
        self.assertEqual(tier_for_staking(1_000_000)["label"], "Tier 3 — Super")


class TestTopupService(StakingBase):
    def test_topup_quick_amounts_raise_quota_3x(self):
        _user, merchant = self.new_merchant()
        mid = merchant["id"]

        out = topup_staking(self.db, merchant_id=mid, amount_idr=100_000)
        self.assertEqual(out["topup_amount_idr"], 100_000)
        self.assertEqual(out["quota_added_idr"], 300_000)
        self.assertEqual(out["merchant"]["saldo_staking_idr"], 200_000)
        self.assertEqual(out["merchant"]["kuota_harian_idr"], 600_000)
        self.assertEqual(out["merchant"]["sisa_kuota_harian_idr"], 600_000)
        self.assertEqual(out["tier_before"]["level"], 1)
        self.assertEqual(out["tier_after"]["level"], 1)

        out2 = topup_staking(self.db, merchant_id=mid, amount_idr=500_000)
        self.assertEqual(out2["quota_added_idr"], 1_500_000)
        self.assertEqual(out2["merchant"]["saldo_staking_idr"], 700_000)
        self.assertEqual(out2["merchant"]["kuota_harian_idr"], 2_100_000)
        self.assertEqual(out2["tier_after"]["level"], 2)

    def test_topup_custom_minimum_and_tier3_crossing(self):
        _user, merchant = self.new_merchant()
        mid = merchant["id"]
        out = topup_staking(self.db, merchant_id=mid, amount_idr=50_000)
        self.assertEqual(out["quota_added_idr"], 150_000)
        self.assertEqual(out["merchant"]["saldo_staking_idr"], 150_000)

        out2 = topup_staking(self.db, merchant_id=mid, amount_idr=900_000)
        self.assertEqual(out2["merchant"]["saldo_staking_idr"], 1_050_000)
        self.assertEqual(out2["tier_after"]["label"], "Tier 3 — Super")
        self.assertEqual(out2["tier_before"]["level"], 1)

    def test_topup_below_minimum_rejected(self):
        _user, merchant = self.new_merchant()
        for amount in (0, 1, 10_000, 49_999):
            with self.assertRaises(ValidationError, msg=str(amount)):
                topup_staking(self.db, merchant_id=merchant["id"], amount_idr=amount)
        with self.assertRaises(ValidationError) as ctx:
            topup_staking(self.db, merchant_id=merchant["id"], amount_idr=49_999)
        self.assertIn("50.000", str(ctx.exception))
        # Saldo tidak berubah sama sekali.
        after = pod_service.get_merchant(self.db, merchant["id"])
        self.assertEqual((after["saldo_staking_idr"], after["kuota_harian_idr"]),
                         (100_000, 300_000))

    def test_topup_unknown_merchant_and_invalid_amount(self):
        with self.assertRaises(MerchantNotFoundError):
            topup_staking(self.db, merchant_id=99999, amount_idr=100_000)
        _user, merchant = self.new_merchant()
        with self.assertRaises(ValidationError):
            topup_staking(self.db, merchant_id=merchant["id"], amount_idr="banyak")
        with self.assertRaises(ValidationError):
            topup_staking(self.db, merchant_id=merchant["id"], amount_idr=True)

    def test_topup_unblocks_quota_exceeded_order(self):
        _user, merchant = self.new_merchant()
        mid = merchant["id"]
        self.walkin(mid, 250_000)  # sisa kuota 50rb
        with self.assertRaises(QuotaExceededError):
            self.walkin(mid, 100_000)

        topup_staking(self.db, merchant_id=mid, amount_idr=100_000)  # +300rb kuota
        result = self.walkin(mid, 100_000)
        self.assertEqual(result["order"]["amount_idr"], 100_000)
        profile = pod_service.get_merchant(self.db, mid)
        self.assertEqual(profile["kuota_terpakai_idr"], 350_000)
        self.assertEqual(profile["sisa_kuota_harian_idr"], 250_000)


class TestWebTopup(StakingBase):
    def setUp(self):
        super().setUp()
        kp = Path(self._tmp.name) / "devnet_keypair.json"
        solana = SolanaProofClient(keypair_path=kp, mode="offline")
        self.http = TestClient(create_app(db_path=self.db, solana_client=solana,
                                          session_secret="test-secret"))

    def register_web_merchant(self, handle="web_topup"):
        resp = self.http.post("/register", data={
            "full_name": "Web Topup", "username_or_phone": handle,
            "role": "merchant", "shop_name": "Toko Web Topup", "password": "pass123456"}, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        user = next(u for u in pod_service.list_users(self.db) if u["handle"] == handle)
        return user, pod_service.get_merchant_for_user(self.db, user["id"])

    def test_merchant_page_shows_topup_form_and_tiers(self):
        self.register_web_merchant()
        page = self.http.get("/merchant")
        self.assertEqual(page.status_code, 200)
        for needle in ("Top-Up Staking &amp; Tier Mitra", "Tier 1 — Starter",
                       "Tier 2 — Growing", "Tier 3 — Super",
                       'value="100000"', 'value="500000"',
                       'name="custom_amount_idr"', 'min="50000"'):
            self.assertIn(needle, page.text)

    def test_form_quick_topup_and_custom_topup(self):
        _user, merchant = self.register_web_merchant()
        mid = merchant["id"]

        quick = self.http.post("/merchant/staking/topup", data={"topup_amount": "100000"})
        self.assertEqual(quick.status_code, 200, quick.text)
        self.assertIn("Kuota harian bertambah +Rp300.000", quick.text)
        profile = pod_service.get_merchant(self.db, mid)
        self.assertEqual((profile["saldo_staking_idr"], profile["kuota_harian_idr"]),
                         (200_000, 600_000))

        custom = self.http.post("/merchant/staking/topup", data={
            "topup_amount": "custom", "custom_amount_idr": "75000"})
        self.assertEqual(custom.status_code, 200, custom.text)
        profile = pod_service.get_merchant(self.db, mid)
        self.assertEqual((profile["saldo_staking_idr"], profile["kuota_harian_idr"]),
                         (275_000, 825_000))

        too_small = self.http.post("/merchant/staking/topup", data={
            "topup_amount": "custom", "custom_amount_idr": "10000"})
        self.assertEqual(too_small.status_code, 400)
        self.assertIn("50.000", too_small.text)

    def test_api_topup_and_context_rules(self):
        _user, merchant = self.new_merchant("api_topup", "Toko API Topup")
        mid = merchant["id"]

        no_context = self.http.post("/api/merchant/staking/topup",
                                    json={"amount_idr": 100_000})
        self.assertEqual(no_context.status_code, 401)

        login = self.http.post("/api/login", json={"handle": "api_topup", "password": "pass123456"})
        self.assertEqual(login.status_code, 200, login.text)

        ok = self.http.post("/api/merchant/staking/topup", json={
            "merchant_id": mid, "amount_idr": 400_000})
        self.assertEqual(ok.status_code, 200, ok.text)
        body = ok.json()
        self.assertEqual(body["quota_added_idr"], 1_200_000)
        self.assertEqual(body["merchant"]["saldo_staking_idr"], 500_000)
        self.assertEqual(body["tier_after"]["level"], 2)

        too_small = self.http.post("/api/merchant/staking/topup", json={
            "merchant_id": mid, "amount_idr": 49_999})
        self.assertEqual(too_small.status_code, 400)

        # Sesi customer tidak boleh top-up (403).
        self.http.post("/logout", follow_redirects=False)
        sari = next(u for u in pod_service.list_users(self.db) if u["handle"] == "sari")
        self.http.post("/login", data={"user_id": sari["id"]}, follow_redirects=False)
        forbidden = self.http.post("/api/merchant/staking/topup", json={
            "merchant_id": mid, "amount_idr": 100_000})
        self.assertEqual(forbidden.status_code, 403)

    def test_anonymous_form_topup_redirected(self):
        resp = self.http.post("/merchant/staking/topup",
                              data={"topup_amount": "100000"}, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertTrue(resp.headers["location"].startswith("/?next=/merchant"))


if __name__ == "__main__":
    unittest.main()
