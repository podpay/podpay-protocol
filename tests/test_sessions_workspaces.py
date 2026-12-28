"""Test sesi, pendaftaran, dan 3 Ruang Kerja PODPAY (tanpa jaringan).

Jalankan dari root proyek:  python -m unittest discover -s tests -v
"""
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from pod_core import pod_service  # noqa: E402
from pod_core.database import connect, init_db  # noqa: E402
from pod_core.pod_service import UsernameTakenError, ValidationError  # noqa: E402
from pod_core.solana_client import SolanaProofClient  # noqa: E402


class FakeSolanaClient:
    def __init__(self):
        self.calls = []

    def record_pod_memo(self, **kwargs):
        self.calls.append(kwargs)
        return {"tx_sig": "FakeSigWS", "mode": "simulated", "memo": "fake"}


class WorkspaceBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_ws.db"
        init_db(self.db)
        self.fake = FakeSolanaClient()
        kp = Path(self._tmp.name) / "devnet_keypair.json"
        solana = SolanaProofClient(keypair_path=kp, mode="offline")
        self.http = TestClient(
            create_app(db_path=self.db, solana_client=solana, session_secret="test-secret")
        )

    # -- helper ------------------------------------------------------------
    def user(self, handle):
        for u in pod_service.list_users(self.db):
            if u["handle"] == handle:
                return u
        self.fail(f"user @{handle} tidak ada")

    def login(self, handle):
        resp = self.http.post("/login", data={"user_id": self.user(handle)["id"]},
                              follow_redirects=False)
        self.assertEqual(resp.status_code, 303, resp.text)
        return resp

    def logout(self):
        return self.http.post("/logout", follow_redirects=False)

    def register(self, **over):
        data = {"full_name": "Dina Rahmawati", "username_or_phone": "dina_new",
                "role": "customer", "shop_name": "", "password": "pass123456"}
        data.update(over)
        return self.http.post("/register", data=data, follow_redirects=False)


class TestRegistration(WorkspaceBase):
    def test_register_customer_creates_wallet_and_logs_in(self):
        resp = self.register()
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/customer")
        cookie = resp.headers.get("set-cookie", "")
        self.assertIn("podpay_session=", cookie)
        self.assertIn("HttpOnly", cookie)

        user = self.user("dina_new")
        self.assertEqual(user["role"], "customer")
        self.assertTrue(user["wallet_devnet"])
        self.assertEqual((user["tx_count"], user["total_spend_idr"]), (0, 0))

        page = self.http.get("/customer")
        self.assertEqual(page.status_code, 200)
        self.assertIn("@dina_new", page.text)
        self.assertIn("Dual Milestone", page.text)
        self.assertIn("Katalog Penukaran Voucher", page.text)
        me = self.http.get("/api/me").json()
        self.assertEqual(me["handle"], "dina_new")

    def test_register_with_phone_number(self):
        resp = self.register(full_name="Hotliner Paket", username_or_phone="0812-3456-7890",
                             role="courier")
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/courier")
        user = self.user("081234567890")
        self.assertEqual(user["role"], "courier")

    def test_register_merchant_creates_shop_profile_with_demo_staking(self):
        resp = self.register(full_name="Warung Owner", username_or_phone="warung_baru",
                             role="merchant", shop_name="Warung Maju Jaya")
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/merchant")
        user = self.user("warung_baru")
        profile = pod_service.get_merchant_for_user(self.db, user["id"])
        self.assertIsNotNone(profile)
        self.assertEqual(profile["nama_toko"], "Warung Maju Jaya")
        # Default UMKM ramah-pemula: staking Rp100.000, kuota 3x = Rp300.000.
        self.assertEqual(profile["saldo_staking_idr"], 100_000)
        self.assertEqual(profile["kuota_harian_idr"], 300_000)
        self.assertEqual(profile["user_id"], user["id"])

    def test_register_merchant_requires_shop_name(self):
        resp = self.register(role="merchant", shop_name="")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Nama Toko", resp.text)

    def test_register_duplicate_username_409(self):
        with self.assertRaises(UsernameTakenError):
            pod_service.register_user(self.db, full_name="Nama Duplikat",
                                      username_or_phone="SARI", role="customer", password='pass123456')
        resp = self.register(username_or_phone="sari")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("sudah terdaftar", resp.text)

    def test_register_invalid_inputs(self):
        self.assertEqual(self.register(username_or_phone="ab").status_code, 400)
        self.assertEqual(self.register(role="hacker").status_code, 400)
        with self.assertRaises(ValidationError):
            pod_service.register_user(self.db, full_name=" ", username_or_phone="valid_name",
                                      role="customer", password='pass123456')

    def test_wallets_unique_per_user(self):
        users = pod_service.list_users(self.db)
        self.register(username_or_phone="wallet_baru")
        wallets = [u["wallet_devnet"] for u in pod_service.list_users(self.db)]
        self.assertEqual(len(wallets), len(set(wallets)))
        self.assertEqual(len(users) + 1, len(wallets))


class TestLoginGuards(WorkspaceBase):
    def test_anonymous_redirected_from_all_workspaces(self):
        for path in ("/merchant", "/courier", "/customer"):
            resp = self.http.get(path, follow_redirects=False)
            self.assertEqual(resp.status_code, 303, path)
            self.assertTrue(resp.headers["location"].startswith("/?next="), path)
        self.assertEqual(self.http.get("/api/me").status_code, 401)

    def test_demo_login_redirects_to_own_workspace(self):
        cases = {"tokodemo": "/merchant", "kurir_andi": "/courier", "sari": "/customer"}
        for handle, workspace in cases.items():
            resp = self.login(handle)
            self.assertEqual(resp.headers["location"], workspace)
            page = self.http.get(workspace)
            self.assertEqual(page.status_code, 200, handle)
            self.assertIn(f"@{handle}", page.text)
            self.logout()

    def test_wrong_role_forbidden_403(self):
        matrix = {
            "sari": ["/merchant", "/courier"],
            "kurir_andi": ["/merchant", "/customer"],
            "tokodemo": ["/courier", "/customer"],
        }
        for handle, forbidden_paths in matrix.items():
            self.login(handle)
            for path in forbidden_paths:
                resp = self.http.get(path)
                self.assertEqual(resp.status_code, 403, (handle, path))
                self.assertIn("403", resp.text)
            self.logout()

    def test_workspace_pages_are_role_tailored(self):
        self.login("tokodemo")
        merchant = self.http.get("/merchant").text
        for needle in ("Ruang Kerja", 'name="tx_mode"', "Saldo Token $POD", "POD dari Transaksi", "Kuota"):
            self.assertIn(needle, merchant)
        self.logout()

        self.login("kurir_andi")
        courier = self.http.get("/courier").text
        for needle in ("Ruang Kerja Kurir", "POD dari Transaksi", "bagian kurir 30%", "10x Pengantaran", "Riwayat Pengantaran"):
            self.assertIn(needle, courier)
        # Scanner QR kamera/galeri tersedia di ruang kurir.
        for needle in ("Scan QR via Kamera", "qr-reader", "qr-file-input", "html5-qrcode", "Scan dari Gambar/Galeri"):
            self.assertIn(needle, courier)
        self.logout()

        self.login("sari")
        customer = self.http.get("/customer").text
        for needle in ("Ruang Kerja Konsumen", "POD dari Transaksi", "porsi konsumen 50%/65%",
                       "Dual Milestone", "ES-TEH-GRATIS", "MENU-GRATIS-1"):
            self.assertIn(needle, customer)
        # Scanner QR kamera/galeri tersedia di ruang konsumen.
        for needle in ("Scan QR via Kamera", "qr-reader", "qr-file-input", "html5-qrcode", "Scan dari Gambar/Galeri"):
            self.assertIn(needle, customer)
        self.logout()

    def test_logout_clears_session(self):
        self.login("sari")
        self.assertEqual(self.http.get("/customer").status_code, 200)
        resp = self.logout()
        self.assertEqual(resp.status_code, 303)
        resp = self.http.get("/customer", follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        landing = self.http.get("/")
        self.assertIn("Daftar Akun Baru", landing.text)

    def test_tampered_cookie_rejected(self):
        self.login("sari")
        self.http.cookies.clear()
        self.http.cookies.set("podpay_session", "eyJ1aWQiOjN9.bogus-signature")
        resp = self.http.get("/customer", follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(self.http.get("/api/me").status_code, 401)

    def test_api_register_and_login(self):
        resp = self.http.post("/api/register", json={
            "full_name": "Api User", "username_or_phone": "apiuser",
            "role": "courier", "password": "pass123456"})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["workspace"], "/courier")
        self.assertEqual(self.http.get("/api/me").json()["handle"], "apiuser")
        self.logout()

        # login dengan password (hardening) juga didukung
        resp = self.http.post("/api/login", json={"handle": "sari", "password": "demo123"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["workspace"], "/customer")
        self.assertIn("HttpOnly", resp.headers.get("set-cookie", ""))


class TestEndToEndThreePortals(WorkspaceBase):
    def test_merchant_customer_courier_flow(self):
        # 1) Merchant baru mendaftar -> langsung di Ruang Kerja Toko.
        resp = self.register(full_name="Owner Baru", username_or_phone="owner_baru",
                             role="merchant", shop_name="Toko Baru PODPAY")
        self.assertEqual(resp.headers["location"], "/merchant")
        owner = self.user("owner_baru")
        own_profile = pod_service.get_merchant_for_user(self.db, owner["id"])
        self.assertNotEqual(own_profile["id"], 1)

        # Merchant baru mulai tanpa integrasi aktif: aktifkan GrabFood dulu.
        activated = self.http.post("/merchant/integrations", data={
            "platform": "GRABFOOD", "outlet_id_or_name": "TOKO-BARU-GRAB-001",
            "is_active": "on"})
        self.assertEqual(activated.status_code, 200, activated.text)
        self.assertIn("GrabFood diaktifkan", activated.text)

        # Kasir membuat DELIVERY_APP; merchant_id form sengaja salah (1):
        # server wajib memakai profil toko milik sesi.
        page = self.http.post("/orders", data={
            "merchant_id": "1", "tx_mode": "DELIVERY_APP", "platform": "GrabFood",
            "order_id": "G-E2E-1", "pickup_pin": "1357", "amount_idr": "50000",
        }, follow_redirects=True)
        self.assertEqual(page.status_code, 200, page.text)
        self.assertIn("AWAITING_HANDSHAKE", page.text)
        conn = connect(self.db)
        try:
            order = dict(conn.execute(
                "SELECT * FROM pod_orders WHERE order_id='G-E2E-1'"
            ).fetchone())
            codes = {r[0]: r[1] for r in conn.execute(
                "SELECT role, claim_code FROM claims WHERE pod_order_id=?", (order["id"],)
            ).fetchall()}
        finally:
            conn.close()
        self.assertEqual(order["merchant_id"], own_profile["id"])
        cust_code, cour_code = codes["customer"], codes["courier"]

        # 2) Konsumen baru mendaftar -> konfirmasi Langkah ke-2 di workspace.
        self.logout()
        resp = self.register(full_name="Pembeli Baru", username_or_phone="pembeli_baru",
                             role="customer")
        self.assertEqual(resp.headers["location"], "/customer")
        buyer = self.user("pembeli_baru")

        # Halaman QR mengenali sesi: banner + akun terpilih otomatis.
        claim_page = self.http.get(f"/claim/{cust_code}")
        self.assertEqual(claim_page.status_code, 200)
        self.assertIn("dipilih otomatis", claim_page.text)
        self.assertIn("@pembeli_baru", claim_page.text)

        done = self.http.post("/customer/confirm", data={
            "claim_code": cust_code, "confirmation_pin": "1357"})
        self.assertEqual(done.status_code, 200, done.text)
        self.assertIn("Langkah ke-2 selesai", done.text)
        buyer_after = pod_service.get_user(self.db, buyer["id"])
        self.assertEqual((buyer_after["tx_count"], buyer_after["total_spend_idr"]), (1, 50_000))
        summary = pod_service.user_token_summary(self.db, buyer["id"])
        self.assertEqual(summary["confirmed_total"], 26)  # 50% dari 50 POD (rounding)
        self.assertEqual(summary["locked"], 26)

        # 3) Kurir (demo) konfirmasi di workspace-nya; riwayat & saldo bergerak.
        self.logout()
        self.login("kurir_andi")
        wrong_pin = self.http.post("/courier/confirm", data={
            "claim_code": cour_code, "confirmation_pin": "0000"})
        self.assertEqual(wrong_pin.status_code, 400)

        done_c = self.http.post("/courier/confirm", data={
            "claim_code": cour_code, "confirmation_pin": "1357"})
        self.assertEqual(done_c.status_code, 200, done_c.text)
        self.assertIn("G-E2E-1", done_c.text)  # muncul di riwayat pengantaran
        courier_summary = pod_service.user_token_summary(
            self.db, self.user("kurir_andi")["id"])
        self.assertGreaterEqual(courier_summary["confirmed_total"], 15)

        # Saldo toko baru ikut ter-mint (15%) dan blok tampil di Scan.
        merchant_summary = pod_service.user_token_summary(self.db, owner["id"])
        self.assertEqual(merchant_summary["confirmed_total"], 7)
        explorer = self.http.get("/explorer")
        self.assertIn("G-E2E-1", explorer.text)
        self.assertIn("CONFIRMED_MINTED", explorer.text)

        # 4) Claim QR tetap berfungsi untuk sesi yang sudah konfirmasi.
        claim_again = self.http.get(f"/claim/{cust_code}")
        self.assertEqual(claim_again.status_code, 200)
        self.assertIn("Sudah dikonfirmasi", claim_again.text)

    def test_customer_workspace_walkin_handshake(self):
        # Merchant demo membuat walk-in; konsumen demo menyelesaikan via workspace.
        self.login("tokodemo")
        page = self.http.post("/orders", data={
            "tx_mode": "DIRECT_WALKIN", "platform": "", "order_id": "",
            "pickup_pin": "", "amount_idr": "20000"}, follow_redirects=True)
        self.assertEqual(page.status_code, 200)
        pin = re.search(r'id="dynamic-pin"[^>]*>\s*(\d{4})\s*<', page.text).group(1)
        conn = connect(self.db)
        try:
            code = conn.execute(
                "SELECT claim_code FROM claims WHERE role='customer' ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
        finally:
            conn.close()

        self.logout()
        self.login("sari")
        done = self.http.post("/customer/confirm", data={
            "claim_code": code, "confirmation_pin": pin})
        self.assertEqual(done.status_code, 200, done.text)
        self.assertIn("Langkah ke-2 selesai", done.text)

    def test_claim_page_anonymous_still_works(self):
        created = pod_service.create_pod(
            self.db, merchant_id=1, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-ANON", pickup_pin="4821", amount_idr=50_000,
            solana_client=self.fake,
        )
        code = created["customer_claim"]["claim_code"]
        page = self.http.get(f"/claim/{code}")
        self.assertEqual(page.status_code, 200)
        # Hardening: konfirmasi klaim butuh sesi login (tidak ada form PIN anonim).
        self.assertNotIn('name="confirmation_pin"', page.text)
        self.assertIn("Login untuk Konfirmasi", page.text)
        self.assertNotIn("dipilih otomatis", page.text)


if __name__ == "__main__":
    unittest.main()
