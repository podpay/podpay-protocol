"""Regresi keamanan: password_hash tidak boleh bocor lewat API/konteks klaim.

Sebelum perbaikan, ``GET /api/users``, ``/api/users/{id}``, dan
``/api/claims/{code}`` mengembalikan baris user utuh (``SELECT *``) sehingga
``password_hash`` PBKDF2 ikut ter-serialisasi ke klien. Hash PBKDF2 (terutama
untuk PIN 6 digit yang lemah) bisa di-crack offline bila bocor.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import create_app  # noqa: E402
from pod_core import pod_service  # noqa: E402
from pod_core.database import init_db  # noqa: E402
from pod_core.solana_client import SolanaProofClient  # noqa: E402


class _FakeSolana:
    def record_pod_memo(self, **kw):
        return {"tx_sig": "FakeSigHash", "mode": "simulated", "memo": "x"}


class PasswordHashExposureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "hash_exposure.db"
        init_db(self.db)
        kp = Path(self._tmp.name) / "kp.json"
        sol = SolanaProofClient(keypair_path=kp, mode="offline")
        self.app = create_app(db_path=self.db, solana_client=sol, session_secret="x")
        self.http = TestClient(self.app)

    def _assert_no_hash(self, text: str):
        self.assertNotIn("password_hash", text)
        self.assertNotIn("pbkdf2_sha256", text)

    def test_public_users_list_and_detail_hide_hash(self):
        r = self.http.get("/api/users")
        self.assertEqual(r.status_code, 200)
        self._assert_no_hash(r.text)
        # Detail user demo (id=1) juga bersih.
        r1 = self.http.get("/api/users/1")
        self.assertEqual(r1.status_code, 200)
        self._assert_no_hash(r1.text)
        self.assertNotIn("password_hash", r1.json())

    def test_register_login_me_responses_hide_hash(self):
        reg = self.http.post("/api/register", json={
            "full_name": "Hash User", "username_or_phone": "hashuser",
            "role": "customer", "password": "pass123456",
        })
        self.assertEqual(reg.status_code, 201, reg.text)
        self._assert_no_hash(reg.text)

        me = self.http.get("/api/me")
        self.assertEqual(me.status_code, 200)
        self._assert_no_hash(me.text)

        self.http.post("/logout")
        login = self.http.post("/api/login", json={
            "handle": "hashuser", "password": "pass123456"})
        self.assertEqual(login.status_code, 200, login.text)
        self._assert_no_hash(login.text)

    def test_claim_api_hides_all_role_user_hashes(self):
        # Siapkan order delivery merchant demo + klaim konsumen.
        pod_service.upsert_integration(
            self.db, merchant_id=1, platform="GoFood",
            outlet_id_or_name="OUT", is_active=True)
        created = pod_service.create_pod(
            self.db, merchant_id=1, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-HASH-1", pickup_pin="4821", amount_idr=50_000,
            solana_client=_FakeSolana())
        code = created["customer_claim"]["claim_code"]

        r = self.http.get(f"/api/claims/{code}")
        self.assertEqual(r.status_code, 200)
        self._assert_no_hash(r.text)
        data = r.json()
        for u in data.get("users", []):
            self.assertNotIn("password_hash", u)
        self.assertNotIn("password_hash", data.get("selected_user") or {})

    def test_service_helpers_strip_hash(self):
        u = pod_service.get_user(self.db, 1)
        self.assertNotIn("password_hash", u)
        h = pod_service.get_user_by_handle(self.db, "tokodemo")
        self.assertNotIn("password_hash", h)
        for row in pod_service.list_users(self.db):
            self.assertNotIn("password_hash", row)


if __name__ == "__main__":
    unittest.main()
