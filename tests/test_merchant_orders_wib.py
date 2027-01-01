"""Test batas hari WIB & order pending anti-hilang pada dashboard merchant."""
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from pod_core import pod_service  # noqa: E402
from pod_core.database import init_db  # noqa: E402
from pod_core.solana_client import SolanaProofClient  # noqa: E402


class FakeSolana:
    def record_pod_memo(self, **kwargs):
        return {"tx_sig": "FakeSigWIB", "mode": "simulated", "memo": "fake"}


class TestMerchantOrdersWibAndPending(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_wib.db"
        init_db(self.db)
        self.fake = FakeSolana()

    def test_order_at_0642_wib_still_visible_after_0700_wib(self):
        # 2030-12-31 23:42 UTC = 2031-01-01 06:42 WIB
        created_at = datetime(2030, 12, 31, 23, 42, 0, tzinfo=timezone.utc)
        created = pod_service.create_pod(
            self.db, merchant_id=1, tx_mode="DIRECT_WALKIN", platform=None,
            order_id="WALKIN-WIB-1", pickup_pin=None, amount_idr=12_000,
            solana_client=self.fake, now=created_at,
        )
        # 2031-01-01 00:05 UTC = 2031-01-01 07:05 WIB (lewat tengah malam UTC, masih hari WIB sama!)
        check_pending = datetime(2031, 1, 1, 0, 5, 0, tzinfo=timezone.utc)
        pending = pod_service.list_pending_orders(self.db, 1, now=check_pending)
        today = pod_service.list_today_orders(self.db, 1, now=check_pending)
        self.assertEqual([o["id"] for o in pending], [created["order"]["id"]])
        self.assertEqual([o["id"] for o in today], [created["order"]["id"]])

        # 2031-01-01 00:20 UTC = 2031-01-01 07:20 WIB (sudah expired, tapi masih hari WIB yg sama!)
        check_expired = datetime(2031, 1, 1, 0, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(pod_service.list_pending_orders(self.db, 1, now=check_expired), [])
        today_after = pod_service.list_today_orders(self.db, 1, now=check_expired)
        self.assertEqual(len(today_after), 1)
        self.assertEqual(today_after[0]["handshake_status"], "EXPIRED")

    def test_pending_order_survives_wib_midnight_until_expired(self):
        # 2030-12-31 16:50 UTC = 2030-12-31 23:50 WIB
        created_at = datetime(2030, 12, 31, 16, 50, 0, tzinfo=timezone.utc)
        created = pod_service.create_pod(
            self.db, merchant_id=1, tx_mode="DIRECT_WALKIN", platform=None,
            order_id="WALKIN-MIDNIGHT", pickup_pin=None, amount_idr=25_000,
            solana_client=self.fake, now=created_at,
        )
        # 2030-12-31 17:05 UTC = 2031-01-01 00:05 WIB (sudah ganti hari WIB, tapi masih pending!)
        after_midnight = datetime(2030, 12, 31, 17, 5, 0, tzinfo=timezone.utc)
        pending = pod_service.list_pending_orders(self.db, 1, now=after_midnight)
        today = pod_service.list_today_orders(self.db, 1, now=after_midnight)
        self.assertEqual([o["id"] for o in pending], [created["order"]["id"]])
        self.assertEqual([o["id"] for o in today], [created["order"]["id"]])

        # Setelah expired di hari baru, tetap ada di list_recent_orders.
        next_day = datetime(2030, 12, 31, 18, 0, 0, tzinfo=timezone.utc)
        recent = pod_service.list_recent_orders(self.db, 1, limit=15, now=next_day)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["handshake_status"], "EXPIRED")

    def test_live_status_api_tracks_pending_to_confirmed_with_merchant_pod(self):
        kp = Path(self._tmp.name) / "kp.json"
        sol = SolanaProofClient(keypair_path=kp, mode="offline")
        http = TestClient(create_app(db_path=self.db, solana_client=sol, session_secret="s"))

        # Anonim ditolak 401
        self.assertEqual(http.get("/api/merchant/orders/live-status?ids=1").status_code, 401)

        # Login sebagai merchant demo (@tokodemo)
        login = http.post("/api/login", json={"handle": "tokodemo", "password": "demo123"})
        self.assertEqual(login.status_code, 200)

        # Buat walk-in Rp50.000 (merchant dapat 25% = 12 POD)
        created = pod_service.create_pod(
            self.db, merchant_id=1, tx_mode="DIRECT_WALKIN", platform=None,
            order_id="WALKIN-LIVE-1", pickup_pin=None, amount_idr=50_000,
            solana_client=sol,
        )
        oid = created["order"]["id"]

        # Sebelum konfirmasi -> AWAITING_HANDSHAKE, pending_count=1
        r1 = http.get(f"/api/merchant/orders/live-status?ids={oid}")
        self.assertEqual(r1.status_code, 200)
        body1 = r1.json()
        self.assertEqual(body1["pending_count"], 1)
        self.assertEqual(body1["watched"][0]["handshake_status"], "AWAITING_HANDSHAKE")
        self.assertEqual(body1["watched"][0]["merchant_pod"], 12)

        # Konsumen (@sari) konfirmasi Handshake 2
        sari = next(u for u in pod_service.list_users(self.db) if u["handle"] == "sari")
        pod_service.confirm_claim(
            self.db, created["customer_claim"]["claim_code"],
            user_id=sari["id"], confirmation_pin=created["order"]["pickup_pin"],
            solana_client=sol,
        )

        # Polling berikutnya -> CONFIRMED_MINTED, pending_count=0, merchant_pod=12, customer_handle=sari
        r2 = http.get(f"/api/merchant/orders/live-status?ids={oid}")
        self.assertEqual(r2.status_code, 200)
        body2 = r2.json()
        self.assertEqual(body2["pending_count"], 0)
        self.assertEqual(body2["watched"][0]["handshake_status"], "CONFIRMED_MINTED")
        self.assertEqual(body2["watched"][0]["merchant_pod"], 12)
        self.assertEqual(body2["watched"][0]["customer_handle"], "sari")

        # Halaman /merchant memuat kontrol suara koin (tanpa TTS speechSynthesis) & script auto-confirm
        page = http.get("/merchant")
        self.assertEqual(page.status_code, 200)
        self.assertIn("/static/podpay-sound.js", page.text)
        self.assertIn('id="sound-toggle-btn"', page.text)
        self.assertIn('id="sound-test-btn"', page.text)
        self.assertIn("/api/merchant/orders/live-status", page.text)
        self.assertNotIn("speechSynthesis", page.text)

        # Static podpay-sound.js tersedia (HTTP 200)
        js = http.get("/static/podpay-sound.js")
        self.assertEqual(js.status_code, 200)
        self.assertIn("playCoinBell", js.text)

        # Test notifikasi konsumen (+POD masuk + suara koin) di /customer/confirm
        order2 = pod_service.create_pod(
            self.db, merchant_id=1, tx_mode="DIRECT_WALKIN", platform=None,
            order_id="WALKIN-CUST-NOTIF", pickup_pin=None, amount_idr=50_000,
            solana_client=sol,
        )
        http.post("/logout", follow_redirects=False)
        http.post("/api/login", json={"handle": "sari", "password": "demo123"})
        c_res = http.post("/customer/confirm", data={
            "claim_code": order2["customer_claim"]["claim_code"],
            "confirmation_pin": order2["order"]["pickup_pin"],
        })
        self.assertEqual(c_res.status_code, 200)
        self.assertIn('id="customer-confirm-trigger"', c_res.text)
        self.assertIn('data-confirmed-pod="33"', c_res.text)
        self.assertIn("PODPAYSound", c_res.text)
        self.assertIn("showPopup", js.text)


if __name__ == "__main__":
    unittest.main()
