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

    def test_merchant_page_is_clean_and_links_to_dedicated_level_page(self):
        self.register_web_merchant()
        # Halaman utama /merchant hanya tampil ringkas: status level aktif + tombol ke /merchant/level.
        page = self.http.get("/merchant")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Level 1 — Mitra Baru · Aktif", page.text)
        self.assertIn('href="/merchant/level"', page.text)
        # Tidak menumpuk info 3 level / form verifikasi / staking di dashboard utama.
        self.assertNotIn("Level 2 — Warung Terverifikasi", page.text)
        self.assertNotIn("Level 3 — Warung Terpercaya", page.text)
        self.assertNotIn('action="/merchant/verify"', page.text)
        self.assertNotIn("Top-Up Staking", page.text)
        self.assertNotIn("Saldo Staking", page.text)

        # Halaman khusus /merchant/level menampilkan seluruh syarat, progres & form verifikasi.
        level_page = self.http.get("/merchant/level")
        self.assertEqual(level_page.status_code, 200)
        for needle in (
            "Cara &amp; Syarat Kenaikan Level Mitra",
            "Level 1 — Mitra Baru",
            "Level 2 — Warung Terverifikasi",
            "Level 3 — Warung Terpercaya",
            "Bonus Kuota dari Poin POD Toko",
            'action="/merchant/verify"',
            'name="store_address"',
            'name="store_profile_link"',
            'href="/merchant"',
        ):
            self.assertIn(needle, level_page.text)

    def test_merchant_level_page_requires_merchant_session(self):
        anon = self.http.get("/merchant/level", follow_redirects=False)
        self.assertEqual(anon.status_code, 303)
        self.assertTrue(anon.headers["location"].startswith("/?next=/merchant"))

    def test_free_store_verification_raises_quota_to_1m_and_unblocks_order(self):
        _user, merchant = self.register_web_merchant("warung_verif")
        mid = merchant["id"]
        # Sebelum verifikasi: kuota dasar Rp300rb, order Rp500rb ditolak.
        with self.assertRaises(QuotaExceededError):
            self.walkin(mid, 500_000)

        resp = self.http.post("/merchant/verify", data={
            "store_address": "Jl. Merdeka No. 12, dekat Kampus",
            "store_profile_link": "https://maps.app.goo.gl/warungverif",
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("Warung terverifikasi (Gratis Rp0)", resp.text)

        updated = pod_service.get_merchant(self.db, mid)
        self.assertTrue(updated["store_verified"])
        self.assertEqual(updated["partner_level"]["level"], 2)
        self.assertEqual(updated["effective_kuota_harian_idr"], 1_000_000)
        self.assertEqual(updated["sisa_kuota_harian_idr"], 1_000_000)

        # Kini order Rp500rb langsung lolos tanpa setor uang sepeser pun.
        created = self.walkin(mid, 500_000)
        self.assertEqual(created["order"]["amount_idr"], 500_000)

    def test_earned_pod_from_confirmed_orders_boosts_daily_quota(self):
        _user, merchant = self.new_merchant("warung_pod", "Warung Poin")
        mid = merchant["id"]
        sari = next(u for u in pod_service.list_users(self.db) if u["handle"] == "sari")

        order = self.walkin(mid, 100_000)  # 100 POD total -> merchant gets 25 POD
        pod_service.confirm_claim(
            self.db, order["customer_claim"]["claim_code"],
            user_id=sari["id"], confirmation_pin=order["order"]["pickup_pin"],
            solana_client=self.fake,
        )
        updated = pod_service.get_merchant(self.db, mid)
        self.assertEqual(updated["reputation"]["earned_pod"], 25)
        self.assertEqual(updated["reputation"]["earned_pod_quota_bonus_idr"], 75_000)
        self.assertEqual(updated["effective_kuota_harian_idr"], 375_000)
        self.assertEqual(updated["sisa_kuota_harian_idr"], 275_000)

    def test_api_merchant_verify(self):
        _user, merchant = self.new_merchant("api_verif", "Toko API Verif")
        # Anonim -> 401
        self.assertEqual(
            self.http.post("/api/merchant/verify", json={
                "store_address": "Jl. Asia Afrika No. 1",
                "store_profile_link": "https://maps.google.com/?q=toko",
            }).status_code,
            401,
        )
        self.http.post("/api/login", json={"handle": "api_verif", "password": "pass123456"})
        ok = self.http.post("/api/merchant/verify", json={
            "store_address": "Jl. Asia Afrika No. 1",
            "store_profile_link": "https://maps.google.com/?q=toko",
        })
        self.assertEqual(ok.status_code, 200, ok.text)
        m = ok.json()["merchant"]
        self.assertTrue(m["store_verified"])
        self.assertEqual(m["effective_kuota_harian_idr"], 1_000_000)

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
