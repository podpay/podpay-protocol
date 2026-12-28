"""Test integrasi aplikasi driver per kurir (GoFood/Grab/Shopee Driver).

Mencakup: penyimpanan/upsert integrasi driver per akun kurir, seed demo,
penolakan klaim kurir DELIVERY_APP bila platform driver belum aktif, serta
alur end-to-end sukses setelah diaktifkan. Tanpa jaringan Solana (fake/offline).

Jalankan: python -m unittest discover -s tests -v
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
from pod_core.solana_client import SolanaProofClient  # noqa: E402


class FakeSolanaClient:
    def record_pod_memo(self, **kwargs):
        return {"tx_sig": "FakeSigCourierINT", "mode": "simulated", "memo": "fake"}


def make_delivery_order(db, *, order_id="GF-DRV-1", platform="GoFood", pin="1234", amount=20_000):
    """Buat tiket DELIVERY_APP AWAITING_HANDSHAKE (merchant demo sudah aktif)."""
    fake = FakeSolanaClient()
    return pod_service.create_pod(
        db, merchant_id=1, tx_mode="DELIVERY_APP", platform=platform,
        order_id=order_id, pickup_pin=pin, amount_idr=amount,
        solana_client=fake,
    )


class CourierIntegrationBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_courier_int.db"
        init_db(self.db)
        self.fake = FakeSolanaClient()

    def demo_courier(self):
        return next(u for u in pod_service.list_users(self.db) if u["handle"] == "kurir_andi")

    def new_courier(self, name="Budi Kurir", handle="budi_kurir"):
        res = pod_service.register_user(self.db, full_name=name,
                                        username_or_phone=handle, role="courier", password='pass123456')
        return res["user"]


class TestCourierIntegrationStorage(CourierIntegrationBase):
    def test_demo_courier_seeded_active_for_all_three(self):
        courier = self.demo_courier()
        rows = pod_service.list_courier_integrations(self.db, courier["id"])
        self.assertEqual([r["platform"] for r in rows], ["GOFOOD", "GRABFOOD", "SHOPEEFOOD"])
        self.assertTrue(all(r["is_active"] for r in rows))
        self.assertTrue(all(r["driver_code_or_plate"] for r in rows))
        self.assertTrue(all(r["connected_at"] for r in rows))
        self.assertTrue(all(r["driver_app_name"].endswith("Driver") for r in rows))

    def test_new_courier_starts_with_all_inactive(self):
        courier = self.new_courier()
        rows = pod_service.list_courier_integrations(self.db, courier["id"])
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["is_active"] is False for r in rows))
        self.assertTrue(all(r["driver_code_or_plate"] == "" for r in rows))

    def test_upsert_activate_deactivate_and_persist_code(self):
        courier = self.new_courier()
        saved = pod_service.upsert_courier_integration(
            self.db, user_id=courier["id"], platform="GOFOOD",
            driver_code_or_plate="BUDI-GO-77 / B 1234 XX", is_active=True,
        )
        self.assertTrue(saved["is_active"])
        self.assertEqual(saved["platform"], "GOFOOD")
        self.assertEqual(saved["driver_app_name"], "GoFood Driver")
        self.assertEqual(saved["driver_code_or_plate"], "BUDI-GO-77 / B 1234 XX")
        self.assertIsNotNone(saved["connected_at"])

        # Nonaktifkan tanpa kode baru -> kode lama dipertahankan.
        off = pod_service.upsert_courier_integration(
            self.db, user_id=courier["id"], platform="GOFOOD",
            driver_code_or_plate="", is_active=False,
        )
        self.assertFalse(off["is_active"])
        self.assertEqual(off["driver_code_or_plate"], "BUDI-GO-77 / B 1234 XX")

        # Aktifkan lagi dengan kode baru.
        on = pod_service.upsert_courier_integration(
            self.db, user_id=courier["id"], platform="GOFOOD",
            driver_code_or_plate="BUDI-GO-99", is_active=True,
        )
        self.assertTrue(on["is_active"])
        self.assertEqual(on["driver_code_or_plate"], "BUDI-GO-99")

        # Persisten di DB.
        row = pod_service.get_courier_integration(self.db, courier["id"], "GOFOOD")
        self.assertTrue(bool(row["is_active"]))
        self.assertEqual(row["driver_code_or_plate"], "BUDI-GO-99")

    def test_reject_non_courier_user(self):
        merchant_user = next(u for u in pod_service.list_users(self.db) if u["role"] == "merchant")
        with self.assertRaises(pod_service.ValidationError):
            pod_service.list_courier_integrations(self.db, merchant_user["id"])
        with self.assertRaises(pod_service.ValidationError):
            pod_service.upsert_courier_integration(
                self.db, user_id=merchant_user["id"], platform="GOFOOD", is_active=True,
            )

    def test_reject_invalid_platform(self):
        courier = self.new_courier()
        with self.assertRaises(pod_service.ValidationError):
            pod_service.upsert_courier_integration(
                self.db, user_id=courier["id"], platform="GOJEK", is_active=True,
            )


class TestCourierIntegrationClaimGate(CourierIntegrationBase):
    def test_claim_rejected_when_driver_platform_not_active(self):
        courier = self.new_courier()  # semua nonaktif
        result = make_delivery_order(self.db, order_id="GF-GATE-1", platform="GoFood")
        code = result["courier_claim"]["claim_code"]

        with self.assertRaises(pod_service.CourierIntegrationInactiveError) as ctx:
            pod_service.confirm_claim(
                self.db, code, user_id=courier["id"], confirmation_pin="1234",
                solana_client=self.fake,
            )
        msg = str(ctx.exception)
        self.assertIn("GoFood Driver", msg)
        self.assertIn("belum aktif", msg.lower())
        self.assertIn("/courier", msg)

        # Klaim tetap belum diklaim (tidak ada mutasi samping).
        claim = pod_service.get_claim(self.db, code)
        self.assertIsNone(claim["claimed_at"])
        # Order tetap AWAITING_HANDSHAKE.
        conn = connect(self.db)
        order = dict(conn.execute("SELECT * FROM pod_orders WHERE id=?", (result["order"]["id"],)).fetchone())
        conn.close()
        self.assertEqual(order["handshake_status"], "AWAITING_HANDSHAKE")

    def test_other_platform_active_does_not_allow_different_platform(self):
        courier = self.new_courier()
        # Aktifkan GRABFOOD saja, tapi pesanannya GoFood.
        pod_service.upsert_courier_integration(
            self.db, user_id=courier["id"], platform="GRABFOOD",
            driver_code_or_plate="BUDI-GRAB", is_active=True,
        )
        result = make_delivery_order(self.db, order_id="GF-GATE-2", platform="GoFood")
        code = result["courier_claim"]["claim_code"]
        with self.assertRaises(pod_service.CourierIntegrationInactiveError):
            pod_service.confirm_claim(
                self.db, code, user_id=courier["id"], confirmation_pin="1234",
                solana_client=self.fake,
            )

    def test_success_after_activation_end_to_end(self):
        courier = self.new_courier()
        # Awalnya ditolak.
        result = make_delivery_order(self.db, order_id="GF-E2E-1", platform="GoFood", pin="4321")
        code = result["courier_claim"]["claim_code"]
        with self.assertRaises(pod_service.CourierIntegrationInactiveError):
            pod_service.confirm_claim(
                self.db, code, user_id=courier["id"], confirmation_pin="4321",
                solana_client=self.fake,
            )

        # Aktifkan GoFood Driver lalu klaim sukses.
        pod_service.upsert_courier_integration(
            self.db, user_id=courier["id"], platform="GOFOOD",
            driver_code_or_plate="BUDI-GO-01", is_active=True,
        )
        outcome = pod_service.confirm_claim(
            self.db, code, user_id=courier["id"], confirmation_pin="4321",
            solana_client=self.fake,
        )
        self.assertFalse(outcome["minted"])  # kurir saja, konsumen belum
        claim = outcome["claim"]
        self.assertIsNotNone(claim["claimed_at"])
        self.assertEqual(claim["user_id"], courier["id"])

        conn = connect(self.db)
        order = dict(conn.execute("SELECT * FROM pod_orders WHERE id=?", (result["order"]["id"],)).fetchone())
        conn.close()
        self.assertEqual(order["handshake_status"], "AWAITING_HANDSHAKE")
        self.assertEqual(order["courier_user_id"], courier["id"])

    def test_demo_courier_can_claim_delivery_app(self):
        # kurir demo ter-seed aktif -> tidak terblokir.
        courier = self.demo_courier()
        result = make_delivery_order(self.db, order_id="GF-DEMO-1", platform="GoFood", pin="9999")
        code = result["courier_claim"]["claim_code"]
        outcome = pod_service.confirm_claim(
            self.db, code, user_id=courier["id"], confirmation_pin="9999",
            solana_client=self.fake,
        )
        self.assertEqual(outcome["claim"]["user_id"], courier["id"])


class TestCourierIntegrationApiAndWeb(CourierIntegrationBase):
    def setUp(self):
        super().setUp()
        kp = Path(self._tmp.name) / "devnet_keypair.json"
        solana = SolanaProofClient(keypair_path=kp, mode="offline")
        self.http = TestClient(create_app(db_path=self.db, solana_client=solana,
                                          session_secret="test-secret"))

    def login(self, handle):
        user = next(u for u in pod_service.list_users(self.db) if u["handle"] == handle)
        resp = self.http.post("/login", data={"user_id": str(user["id"])}, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        return user

    def test_api_list_and_upsert(self):
        courier = self.new_courier(handle="api_kurir")
        self.login("api_kurir")
        # list
        listed = self.http.get(f"/api/courier/integrations?user_id={courier['id']}")
        self.assertEqual(listed.status_code, 200)
        body = listed.json()
        self.assertEqual(body["user_id"], courier["id"])
        self.assertEqual(len(body["integrations"]), 3)
        self.assertTrue(all(i["is_active"] is False for i in body["integrations"]))

        # upsert aktifkan
        up = self.http.post("/api/courier/integrations", json={
            "user_id": courier["id"], "platform": "SHOPEEFOOD",
            "driver_code_or_plate": "API-SP-1", "is_active": True,
        })
        self.assertEqual(up.status_code, 200)
        saved = up.json()["integration"]
        self.assertEqual(saved["platform"], "SHOPEEFOOD")
        self.assertTrue(saved["is_active"])
        self.assertEqual(saved["driver_code_or_plate"], "API-SP-1")

    def test_api_rejects_non_courier_session(self):
        # login sebagai customer lalu coba kelola integrasi driver (tanpa user_id) -> 403
        self.login("sari")
        resp = self.http.get("/api/courier/integrations")
        self.assertEqual(resp.status_code, 403)
        resp2 = self.http.post("/api/courier/integrations", json={
            "platform": "GOFOOD", "is_active": True,
        })
        self.assertEqual(resp2.status_code, 403)

    def test_web_form_toggle_and_page_badge(self):
        courier = self.new_courier(handle="web_kurir")
        # login sebagai kurir baru
        user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "web_kurir")
        self.http.post("/login", data={"user_id": str(user["id"])}, follow_redirects=False)

        page = self.http.get("/courier")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Integrasi Aplikasi Driver", page.text)
        self.assertIn("Belum ada aplikasi driver yang terhubung", page.text)
        self.assertIn("GoFood Driver", page.text)

        # aktifkan GOFOOD
        resp = self.http.post("/courier/integrations", data={
            "platform": "GOFOOD", "driver_code_or_plate": "WEB-GO-1", "is_active": "on",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("diaktifkan", resp.text)
        self.assertIn("WEB-GO-1", resp.text)
        # badge aktif muncul
        self.assertIn("GoFood Driver", resp.text)

        # state persisted
        row = pod_service.get_courier_integration(self.db, courier["id"], "GOFOOD")
        self.assertTrue(bool(row["is_active"]))

    def test_web_claim_blocked_then_success_after_activation(self):
        courier = self.new_courier(handle="claim_kurir")
        # login sebagai kurir ini
        user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "claim_kurir")
        self.http.post("/login", data={"user_id": str(user["id"])}, follow_redirects=False)

        # buat order GoFood
        result = make_delivery_order(self.db, order_id="GF-WEB-1", platform="GoFood", pin="5555")
        code = result["courier_claim"]["claim_code"]

        # klaim ditolak (belum aktif)
        blocked = self.http.post("/courier/confirm", data={
            "claim_code": code, "confirmation_pin": "5555",
        })
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("belum aktif", blocked.text)
        self.assertIn("GoFood Driver", blocked.text)

        # aktifkan lewat form web lalu klaim sukses
        self.http.post("/courier/integrations", data={
            "platform": "GOFOOD", "driver_code_or_plate": "CK-01", "is_active": "on",
        })
        ok = self.http.post("/courier/confirm", data={
            "claim_code": code, "confirmation_pin": "5555",
        })
        self.assertEqual(ok.status_code, 200)
        self.assertIn("Pengantaran terkonfirmasi", ok.text)
        claim = pod_service.get_claim(self.db, code)
        self.assertIsNotNone(claim["claimed_at"])
        self.assertEqual(claim["user_id"], courier["id"])


if __name__ == "__main__":
    unittest.main()
