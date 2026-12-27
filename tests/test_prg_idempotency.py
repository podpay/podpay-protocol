import sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import create_app
from fastapi.testclient import TestClient
from pod_core import pod_service
from pod_core.database import connect, init_db
from pod_core.solana_client import SolanaProofClient

class TestPRGIdempotency(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_prg.db"
        init_db(self.db)
        kp = Path(self._tmp.name) / "devnet_keypair.json"
        solana = SolanaProofClient(keypair_path=kp, mode="offline")
        self.http = TestClient(create_app(db_path=self.db, solana_client=solana, session_secret="test-secret"))
        user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "tokodemo")
        r = self.http.post("/login", data={"user_id": str(user["id"])}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)

    def order_count(self):
        conn = connect(self.db)
        try:
            return conn.execute("SELECT COUNT(*) FROM pod_orders").fetchone()[0]
        finally:
            conn.close()

    def test_post_orders_redirects_and_get_does_not_duplicate(self):
        key = "idem-key-001"
        resp = self.http.post("/orders", data={
            "merchant_id": "1", "tx_mode": "DELIVERY_APP", "platform": "GoFood",
            "order_id": "GF-PRG-1", "pickup_pin": "1234", "order_note": "",
            "amount_idr": "50000", "idempotency_key": key,
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        loc = resp.headers.get("location", "")
        self.assertIn("/merchant?created_order_id=", loc)
        self.assertEqual(self.order_count(), 1)

        # GET halaman hasil (simulasi redirect browser)
        page = self.http.get(loc)
        self.assertEqual(page.status_code, 200)
        self.assertIn("GF-PRG-1", page.text)
        self.assertIn("Blok #1", page.text)

        # Refresh GET berulang tidak menambah blok
        page2 = self.http.get(loc)
        self.assertEqual(page2.status_code, 200)
        self.assertIn("GF-PRG-1", page2.text)
        self.assertEqual(self.order_count(), 1)

        # GET /merchant polos juga tidak membuat order
        plain = self.http.get("/merchant")
        self.assertEqual(plain.status_code, 200)
        self.assertEqual(self.order_count(), 1)

    def test_same_idempotency_key_does_not_duplicate(self):
        payload = {
            "merchant_id": "1", "tx_mode": "DELIVERY_APP", "platform": "GoFood",
            "order_id": "GF-IDEM-1", "pickup_pin": "5678", "order_note": "",
            "amount_idr": "50000", "idempotency_key": "same-key-123",
        }
        r1 = self.http.post("/orders", data=payload, follow_redirects=False)
        self.assertEqual(r1.status_code, 303)
        loc1 = r1.headers.get("location")
        self.assertEqual(self.order_count(), 1)

        # Kirim ulang key yang sama (double-click / retry) -> redirect ke order yang sama, tanpa blok baru
        r2 = self.http.post("/orders", data=payload, follow_redirects=False)
        self.assertEqual(r2.status_code, 303)
        loc2 = r2.headers.get("location")
        self.assertEqual(loc2, loc1)
        self.assertEqual(self.order_count(), 1)

        # Bahkan jika payload order berbeda tapi key sama, jangan buat order baru.
        payload2 = dict(payload)
        payload2["order_id"] = "GF-IDEM-DIFFERENT"
        payload2["pickup_pin"] = "9999"
        r3 = self.http.post("/orders", data=payload2, follow_redirects=False)
        self.assertEqual(r3.status_code, 303)
        self.assertEqual(r3.headers.get("location"), loc1)
        self.assertEqual(self.order_count(), 1)

    def test_different_idempotency_key_creates_new_order(self):
        base = {
            "merchant_id": "1", "tx_mode": "DELIVERY_APP", "platform": "GoFood",
            "order_note": "", "amount_idr": "50000",
        }
        r1 = self.http.post("/orders", data={**base, "order_id":"GF-A1","pickup_pin":"1111","idempotency_key":"k1"}, follow_redirects=False)
        r2 = self.http.post("/orders", data={**base, "order_id":"GF-A2","pickup_pin":"2222","idempotency_key":"k2"}, follow_redirects=False)
        self.assertEqual(r1.status_code, 303)
        self.assertEqual(r2.status_code, 303)
        self.assertNotEqual(r1.headers.get("location"), r2.headers.get("location"))
        self.assertEqual(self.order_count(), 2)

    def test_get_orders_detail_redirects_safely(self):
        key = "idem-key-detail"
        resp = self.http.post("/orders", data={
            "merchant_id": "1", "tx_mode": "DELIVERY_APP", "platform": "GoFood",
            "order_id": "GF-DET-1", "pickup_pin": "3333", "order_note": "",
            "amount_idr": "50000", "idempotency_key": key,
        }, follow_redirects=False)
        order_id = resp.headers.get("location").split("created_order_id=")[-1]
        r = self.http.get(f"/orders/{order_id}", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn(f"created_order_id={order_id}", r.headers.get("location", ""))

if __name__ == "__main__":
    unittest.main()
