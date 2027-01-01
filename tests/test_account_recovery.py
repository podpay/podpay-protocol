"""Test Pemulihan Akun: Kode Pemulihan 1x tampil, /forgot-password, rotasi kode, & anti-bocor hash."""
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
    UserNotFoundError,
    ValidationError,
    authenticate_user,
    normalize_recovery_code,
    regenerate_recovery_code,
    register_user,
    reset_password_with_recovery_code,
)
from pod_core.solana_client import SolanaProofClient  # noqa: E402


class TestAccountRecovery(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_recovery.db"
        init_db(self.db)
        kp = Path(self._tmp.name) / "kp.json"
        solana = SolanaProofClient(keypair_path=kp, mode="offline")
        self.http = TestClient(
            create_app(db_path=self.db, solana_client=solana, session_secret="test-secret")
        )

    def test_register_creates_recovery_code_and_never_exposes_hash(self):
        outcome = register_user(
            self.db,
            full_name="Dina Pembeli",
            username_or_phone="081299887766",
            role="customer",
            password="pinlama123",
        )
        code = outcome["recovery_code"]
        self.assertTrue(code.startswith("POD-"))
        self.assertEqual(len(code), 18)  # POD-XXXX-XXXX-XXXX
        self.assertNotIn("recovery_code_hash", outcome["user"])
        self.assertNotIn("password_hash", outcome["user"])

        # API /api/users juga tidak membocorkan hash.
        api_users = self.http.get("/api/users").json()["users"]
        for u in api_users:
            self.assertNotIn("recovery_code_hash", u)
            self.assertNotIn("password_hash", u)

    def test_reset_password_rotates_code_and_accepts_flexible_format(self):
        outcome = register_user(
            self.db,
            full_name="Budi Pembeli",
            username_or_phone="budi_reset",
            role="customer",
            password="pinlama123",
        )
        old_code = outcome["recovery_code"]
        # Input huruf kecil tanpa tanda strip & tanpa prefix POD tetap diterima.
        stripped = old_code.replace("POD-", "").replace("-", "").lower()
        self.assertEqual(normalize_recovery_code(stripped), old_code)

        res = reset_password_with_recovery_code(
            self.db,
            handle="budi_reset",
            recovery_code=stripped,
            new_password="pinbaru999",
        )
        new_code = res["recovery_code"]
        self.assertNotEqual(new_code, old_code)

        # Login dengan password baru berhasil; password lama ditolak.
        user = authenticate_user(self.db, handle="budi_reset", password="pinbaru999")
        self.assertEqual(user["handle"], "budi_reset")
        with self.assertRaises(ValidationError):
            authenticate_user(self.db, handle="budi_reset", password="pinlama123")

        # Kode pemulihan lama tidak bisa dipakai ulang (sudah dirotasi).
        with self.assertRaises(ValidationError):
            reset_password_with_recovery_code(
                self.db,
                handle="budi_reset",
                recovery_code=old_code,
                new_password="pinlain888",
            )

    def test_reset_errors(self):
        register_user(
            self.db,
            full_name="Sari Reset",
            username_or_phone="sari_reset",
            role="customer",
            password="pinlama123",
        )
        with self.assertRaises(UserNotFoundError):
            reset_password_with_recovery_code(
                self.db,
                handle="tidak_ada_user",
                recovery_code="POD-AAAA-BBBB-CCCC",
                new_password="pinbaru123",
            )
        with self.assertRaises(ValidationError):
            reset_password_with_recovery_code(
                self.db,
                handle="sari_reset",
                recovery_code="POD-AAAA-BBBB-CCCC",
                new_password="pinbaru123",
            )

    def test_web_register_shows_onetime_banner_and_forgot_password_flow(self):
        # Daftar lewat web -> redirect ke /customer + cookie flash recovery 1x tampil.
        reg = self.http.post(
            "/register",
            data={
                "full_name": "Asep Web",
                "username_or_phone": "081355667788",
                "role": "customer",
                "password": "passwordawal",
            },
            follow_redirects=False,
        )
        self.assertEqual(reg.status_code, 303)
        self.assertEqual(reg.headers["location"], "/customer")

        # Kunjungan pertama menampilkan banner Kode Pemulihan 1x.
        first = self.http.get("/customer")
        self.assertEqual(first.status_code, 200)
        self.assertIn('id="recovery-code-banner"', first.text)
        self.assertIn("POD-", first.text)

        # Ekstrak kode pemulihan dari banner.
        import re
        match = re.search(r"POD-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}", first.text)
        self.assertIsNotNone(match)
        code = match.group(0)

        # Kunjungan kedua: banner otomatis hilang (hanya tampil sekali).
        second = self.http.get("/customer")
        self.assertNotIn('id="recovery-code-banner"', second.text)

        # Logout lalu buka /forgot-password dan reset PIN.
        self.http.post("/logout", follow_redirects=False)
        fp_get = self.http.get("/forgot-password")
        self.assertEqual(fp_get.status_code, 200)
        self.assertIn("Lupa Password / PIN?", fp_get.text)

        fp_post = self.http.post(
            "/forgot-password",
            data={
                "handle": "081355667788",
                "recovery_code": code,
                "new_password": "passwordbaru2026",
            },
        )
        self.assertEqual(fp_post.status_code, 200)
        self.assertIn("Password / PIN Baru Sudah Aktif", fp_post.text)
        self.assertIn("Kode Pemulihan Baru Anda", fp_post.text)

        # Login dengan password baru sukses.
        login = self.http.post(
            "/login",
            data={"handle": "081355667788", "password": "passwordbaru2026"},
            follow_redirects=False,
        )
        self.assertEqual(login.status_code, 303)
        self.assertEqual(login.headers["location"], "/customer")

    def test_regenerate_recovery_code_requires_current_password(self):
        outcome = register_user(
            self.db,
            full_name="Toko Regen",
            username_or_phone="toko_regen",
            role="merchant",
            shop_name="Warung Regen",
            password="passawal123",
        )
        uid = outcome["user"]["id"]
        with self.assertRaises(ValidationError):
            regenerate_recovery_code(self.db, user_id=uid, current_password="salahpassword")
        regen = regenerate_recovery_code(self.db, user_id=uid, current_password="passawal123")
        self.assertNotEqual(regen["recovery_code"], outcome["recovery_code"])


if __name__ == "__main__":
    unittest.main()
