"""Test Integrasi Delivery App eksternal per merchant (tanpa jaringan).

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
from pod_core.database import connect, init_db  # noqa: E402
from pod_core.pod_service import (  # noqa: E402
    MerchantNotFoundError,
    PlatformNotActiveError,
    ValidationError,
)
from pod_core.solana_client import SolanaProofClient  # noqa: E402


class FakeSolanaClient:
    def __init__(self):
        self.calls = []

    def record_pod_memo(self, **kwargs):
        self.calls.append(kwargs)
        return {"tx_sig": "FakeSigINT", "mode": "simulated", "memo": "fake"}


class IntegrationBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_int.db"
        init_db(self.db)
        self.fake = FakeSolanaClient()

    def new_merchant(self, handle="toko_baru", shop="Toko Baru"):
        outcome = pod_service.register_user(
            self.db, full_name="Owner Baru", username_or_phone=handle,
            role="merchant", shop_name=shop, password='pass123456')
        return outcome["user"], outcome["merchant"]

    def create(self, merchant_id, **over):
        kwargs = dict(
            merchant_id=merchant_id, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-INT-1", pickup_pin="4821", amount_idr=50_000,
            solana_client=self.fake,
        )
        kwargs.update(over)
        return pod_service.create_pod(self.db, **kwargs)

    def count_orders(self, merchant_id=None):
        conn = connect(self.db)
        try:
            if merchant_id is None:
                return conn.execute("SELECT COUNT(*) FROM pod_orders").fetchone()[0]
            return conn.execute(
                "SELECT COUNT(*) FROM pod_orders WHERE merchant_id=?", (merchant_id,)
            ).fetchone()[0]
        finally:
            conn.close()


class TestIntegrationService(IntegrationBase):
    def test_demo_merchant_seeded_all_active(self):
        integrations = pod_service.list_integrations(self.db, 1)
        self.assertEqual([i["platform"] for i in integrations],
                         ["GOFOOD", "GRABFOOD", "SHOPEEFOOD"])
        self.assertTrue(all(i["is_active"] for i in integrations))
        self.assertTrue(all(i["outlet_id_or_name"] for i in integrations))
        self.assertTrue(all(i["connected_at"] for i in integrations))

    def test_new_merchant_defaults_inactive(self):
        _user, merchant = self.new_merchant()
        integrations = pod_service.list_integrations(self.db, merchant["id"])
        self.assertEqual(len(integrations), 3)
        self.assertTrue(all(not i["is_active"] for i in integrations))
        self.assertTrue(all(not i["outlet_id_or_name"] for i in integrations))
        self.assertIsNone(pod_service.get_integration(self.db, merchant["id"], "GOFOOD"))

    def test_upsert_activate_update_and_deactivate_preserves_outlet(self):
        _user, merchant = self.new_merchant()
        mid = merchant["id"]
        saved = pod_service.upsert_integration(
            self.db, merchant_id=mid, platform="gofood",
            outlet_id_or_name="GF-OUT-77", is_active=True,
        )
        self.assertEqual(saved["platform"], "GOFOOD")
        self.assertEqual(saved["platform_name"], "GoFood")
        self.assertTrue(saved["is_active"])
        self.assertIsNotNone(saved["connected_at"])
        connected_at = saved["connected_at"]

        # Perbarui outlet, connected_at tidak berubah.
        saved2 = pod_service.upsert_integration(
            self.db, merchant_id=mid, platform="GOFOOD",
            outlet_id_or_name="GF-OUT-78", is_active=True,
        )
        self.assertEqual(saved2["outlet_id_or_name"], "GF-OUT-78")
        self.assertEqual(saved2["connected_at"], connected_at)

        # Nonaktifkan tanpa outlet baru: outlet lama dipertahankan.
        saved3 = pod_service.upsert_integration(
            self.db, merchant_id=mid, platform="GoFood", outlet_id_or_name="",
            is_active=False,
        )
        self.assertFalse(saved3["is_active"])
        self.assertEqual(saved3["outlet_id_or_name"], "GF-OUT-78")
        row = pod_service.get_integration(self.db, mid, "GOFOOD")
        self.assertEqual(row["is_active"], 0)

    def test_activate_without_outlet_rejected(self):
        _user, merchant = self.new_merchant()
        with self.assertRaises(ValidationError):
            pod_service.upsert_integration(
                self.db, merchant_id=merchant["id"], platform="GRABFOOD",
                outlet_id_or_name="   ", is_active=True,
            )

    def test_invalid_platform_and_unknown_merchant(self):
        _user, merchant = self.new_merchant()
        with self.assertRaises(ValidationError):
            pod_service.upsert_integration(
                self.db, merchant_id=merchant["id"], platform="TOKOPEDIA",
                outlet_id_or_name="X", is_active=True,
            )
        with self.assertRaises(MerchantNotFoundError):
            pod_service.upsert_integration(
                self.db, merchant_id=99999, platform="GOFOOD",
                outlet_id_or_name="X", is_active=True,
            )
        with self.assertRaises(MerchantNotFoundError):
            pod_service.list_integrations(self.db, 99999)

    def test_integrations_isolated_per_merchant(self):
        _u1, m1 = self.new_merchant("toko_satu", "Toko Satu")
        _u2, m2 = self.new_merchant("toko_dua", "Toko Dua")
        pod_service.upsert_integration(
            self.db, merchant_id=m1["id"], platform="SHOPEEFOOD",
            outlet_id_or_name="S-OUT-1", is_active=True,
        )
        self.assertTrue(pod_service.is_integration_active(self.db, m1["id"], "ShopeeFood"))
        self.assertFalse(pod_service.is_integration_active(self.db, m2["id"], "ShopeeFood"))


class TestPlatformGating(IntegrationBase):
    def test_delivery_rejected_until_platform_activated(self):
        _user, merchant = self.new_merchant()
        mid = merchant["id"]

        with self.assertRaises(PlatformNotActiveError) as ctx:
            self.create(mid)
        self.assertIn("GoFood", str(ctx.exception))
        self.assertIn("belum diaktifkan", str(ctx.exception))
        self.assertEqual(self.count_orders(mid), 0)

        pod_service.upsert_integration(
            self.db, merchant_id=mid, platform="GOFOOD",
            outlet_id_or_name="GF-OUT-1", is_active=True,
        )
        result = self.create(mid)
        self.assertEqual(result["order"]["platform"], "GoFood")
        self.assertEqual(self.count_orders(mid), 1)

        # Platform lain tetap tertutup sampai diaktifkan sendiri.
        with self.assertRaises(PlatformNotActiveError):
            self.create(mid, platform="GrabFood", order_id="G-INT-2")
        # Self pick-up juga tergerbang integrasi yang sama.
        with self.assertRaises(PlatformNotActiveError):
            self.create(mid, tx_mode="APP_SELF_PICKUP", platform="ShopeeFood",
                        order_id="S-INT-3")

    def test_deactivation_blocks_further_delivery_but_not_existing(self):
        _user, merchant = self.new_merchant()
        mid = merchant["id"]
        pod_service.upsert_integration(
            self.db, merchant_id=mid, platform="GOFOOD",
            outlet_id_or_name="GF-OUT-9", is_active=True,
        )
        self.create(mid, order_id="GF-BEFORE-OFF")
        pod_service.upsert_integration(
            self.db, merchant_id=mid, platform="GOFOOD", is_active=False,
        )
        with self.assertRaises(PlatformNotActiveError):
            self.create(mid, order_id="GF-AFTER-OFF", pickup_pin="9999")
        self.assertEqual(self.count_orders(mid), 1)  # blok lama tetap ada

    def test_walkin_never_requires_integration(self):
        _user, merchant = self.new_merchant()
        result = self.create(
            merchant["id"], tx_mode="DIRECT_WALKIN", platform=None,
            order_id=None, pickup_pin=None, order_note="2x Nasi Goreng",
        )
        self.assertEqual(result["order"]["platform"], "PODPAY_WALKIN")
        self.assertEqual(result["order"]["order_note"], "2x Nasi Goreng")
        conn = connect(self.db)
        try:
            note = conn.execute(
                "SELECT order_note FROM pod_orders WHERE id=?", (result["order"]["id"],)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(note, "2x Nasi Goreng")

    def test_walkin_platform_value_rejected_for_delivery_mode(self):
        _user, merchant = self.new_merchant()
        pod_service.upsert_integration(
            self.db, merchant_id=merchant["id"], platform="GOFOOD",
            outlet_id_or_name="GF-OUT", is_active=True,
        )
        with self.assertRaises(ValidationError):
            self.create(merchant["id"], platform="PODPAY_WALKIN")


class TestWebIntegrations(IntegrationBase):
    def setUp(self):
        super().setUp()
        kp = Path(self._tmp.name) / "devnet_keypair.json"
        solana = SolanaProofClient(keypair_path=kp, mode="offline")
        self.http = TestClient(create_app(db_path=self.db, solana_client=solana,
                                          session_secret="test-secret"))

    def register_merchant_web(self, handle="web_toko"):
        resp = self.http.post("/register", data={
            "full_name": "Web Owner", "username_or_phone": handle,
            "role": "merchant", "shop_name": "Toko Web", "password": "pass123456"}, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        user = next(u for u in pod_service.list_users(self.db) if u["handle"] == handle)
        return user, pod_service.get_merchant_for_user(self.db, user["id"])

    def test_merchant_page_shows_integration_cards_and_no_active_alert(self):
        self.register_merchant_web()
        page = self.http.get("/merchant")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Integrasi Delivery App", page.text)
        for code in ("GOFOOD", "GRABFOOD", "SHOPEEFOOD"):
            self.assertIn(f'value="{code}"', page.text)
            self.assertIn(f'id="outlet-{code}"', page.text)
        self.assertIn("Belum ada platform delivery yang diaktifkan", page.text)
        # Belum ada pil platform aktif di form transaksi.
        self.assertNotIn('value="GoFood"', page.text)

    def test_form_activate_then_only_active_pill_and_order_allowed(self):
        _user, merchant = self.register_merchant_web()

        saved = self.http.post("/merchant/integrations", data={
            "platform": "GOFOOD", "outlet_id_or_name": "GF-WEB-OUT", "is_active": "on"})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertIn("GoFood diaktifkan", saved.text)

        page = self.http.get("/merchant")
        self.assertIn('value="GoFood"', page.text)          # pil aktif tampil
        self.assertNotIn('value="GrabFood"', page.text)     # yang nonaktif tidak tampil
        self.assertNotIn('value="ShopeeFood"', page.text)

        # Order dari platform nonaktif ditolak server meski form dimanipulasi.
        blocked = self.http.post("/orders", data={
            "tx_mode": "DELIVERY_APP", "platform": "GrabFood",
            "order_id": "G-BLOCKED", "pickup_pin": "1111", "amount_idr": "20000"})
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("belum diaktifkan", blocked.text)
        self.assertEqual(self.count_orders(merchant["id"]), 0)

        # Order GoFood (tanpa input menu apa pun) berhasil.
        ok = self.http.post("/orders", data={
            "tx_mode": "DELIVERY_APP", "platform": "GoFood",
            "order_id": "GF-OK-1", "pickup_pin": "4821", "amount_idr": "50000"},
            follow_redirects=True)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertIn("AWAITING_HANDSHAKE", ok.text)
        self.assertEqual(self.count_orders(merchant["id"]), 1)

        # Nonaktifkan lewat form (checkbox tidak dicentang) -> pil hilang.
        off = self.http.post("/merchant/integrations", data={
            "platform": "GOFOOD", "outlet_id_or_name": "GF-WEB-OUT"})
        self.assertEqual(off.status_code, 200)
        self.assertIn("GoFood dinonaktifkan", off.text)
        page2 = self.http.get("/merchant")
        self.assertNotIn('value="GoFood"', page2.text)

    def test_form_activate_without_outlet_rejected(self):
        self.register_merchant_web()
        resp = self.http.post("/merchant/integrations", data={
            "platform": "SHOPEEFOOD", "outlet_id_or_name": "", "is_active": "on"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("ID/Nama Outlet", resp.text)

    def test_cashier_form_has_no_menu_input_walkin_note_optional(self):
        self.register_merchant_web("web_toko2")
        page = self.http.get("/merchant").text
        # Form kasir: hanya Order ID, PIN, nominal (+catatan walk-in opsional).
        self.assertIn('name="order_id"', page)
        self.assertIn('name="pickup_pin"', page)
        self.assertIn('name="amount_idr"', page)
        self.assertIn('name="order_note"', page)
        self.assertNotIn('name="menu"', page)
        self.assertNotIn('name="items"', page)

        walkin = self.http.post("/orders", data={
            "tx_mode": "DIRECT_WALKIN", "platform": "", "order_id": "",
            "pickup_pin": "", "order_note": "1x Ayam Geprek, es teh 2",
            "amount_idr": "30000"}, follow_redirects=True)
        self.assertEqual(walkin.status_code, 200, walkin.text)
        self.assertIn("1x Ayam Geprek, es teh 2", walkin.text)  # tampil di hasil
        self.assertIn("Dynamic Counter PIN", walkin.text)

    def test_api_integrations_and_gating(self):
        _user, merchant = self.new_merchant("api_toko", "Toko API")
        mid = merchant["id"]
        # login as merchant (API mutasi wajib sesi)
        login = self.http.post("/api/login", json={"handle": "api_toko", "password": "pass123456"})
        self.assertEqual(login.status_code, 200, login.text)

        listing = self.http.get(f"/api/merchant/integrations?merchant_id={mid}")
        self.assertEqual(listing.status_code, 200)
        self.assertTrue(all(not i["is_active"] for i in listing.json()["integrations"]))

        bad = self.http.post("/api/merchant/integrations", json={
            "merchant_id": mid, "platform": "DOKU", "outlet_id_or_name": "X",
            "is_active": True})
        self.assertEqual(bad.status_code, 400)

        saved = self.http.post("/api/merchant/integrations", json={
            "merchant_id": mid, "platform": "shopeefood",
            "outlet_id_or_name": "S-API-OUT", "is_active": True})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["integration"]["platform"], "SHOPEEFOOD")
        self.assertTrue(saved.json()["integration"]["is_active"])

        created = self.http.post("/api/orders", json={
            "merchant_id": mid, "tx_mode": "APP_SELF_PICKUP", "platform": "ShopeeFood",
            "order_id": "S-API-1", "pickup_pin": "7777", "amount_idr": 40000})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertIsNone(created.json()["courier_claim"])  # self pick-up 3-way

        gofood_blocked = self.http.post("/api/orders", json={
            "merchant_id": mid, "tx_mode": "DELIVERY_APP", "platform": "GoFood",
            "order_id": "GF-API-BLOCK", "pickup_pin": "7777", "amount_idr": 40000})
        self.assertEqual(gofood_blocked.status_code, 400)
        self.assertIn("belum diaktifkan", gofood_blocked.json()["detail"])

    def test_api_integration_requires_merchant_context(self):
        # Tanpa sesi -> 401; sesi customer -> 403.
        resp = self.http.post("/api/merchant/integrations", json={
            "platform": "GOFOOD", "outlet_id_or_name": "X", "is_active": True})
        self.assertEqual(resp.status_code, 401)

        sari = next(u for u in pod_service.list_users(self.db) if u["handle"] == "sari")
        self.http.post("/login", data={"user_id": sari["id"]}, follow_redirects=False)
        forbidden = self.http.post("/api/merchant/integrations", json={
            "platform": "GOFOOD", "outlet_id_or_name": "X", "is_active": True})
        self.assertEqual(forbidden.status_code, 403)

    def test_demo_merchant_pills_all_present(self):
        tokodemo = next(u for u in pod_service.list_users(self.db)
                        if u["handle"] == "tokodemo")
        self.http.post("/login", data={"user_id": tokodemo["id"]}, follow_redirects=False)
        page = self.http.get("/merchant")
        self.assertEqual(page.status_code, 200)
        for name in ("GoFood", "GrabFood", "ShopeeFood"):
            self.assertIn(f'value="{name}"', page.text)


if __name__ == "__main__":
    unittest.main()
