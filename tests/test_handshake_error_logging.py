"""Unit test untuk perbaikan 500 error pada konfirmasi handshake konsumen
dan sistem error logging ke data/error.log.

Termasuk skenario database lama (sebelum cb820df) yang perlu migrasi
CHECK constraint handshake_status agar CONFIRMATION_RESERVED bisa disimpan.

Jalankan dari root proyek:  python -m unittest discover -s tests -v
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from app import create_app  # noqa: E402
from pod_core import pod_service  # noqa: E402
from pod_core.database import connect, init_db, today_utc  # noqa: E402
from pod_core.pod_service import (  # noqa: E402
    MAX_SUPPLY_POD,
    PinLockedError,
    SupplyCapError,
    STATUS_AWAITING,
    STATUS_CONFIRMED,
    STATUS_CONFIRMATION_RESERVED,
)
from app import ERROR_LOG_FILE, log_error, read_last_errors  # noqa: E402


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

    def record_pod_memo(self, **kwargs):
        return self.record_pod_on_devnet(**kwargs)


class HandshakeErrorLoggingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_handshake.db"
        # Hapus error.log dari test sebelumnya jika ada
        self._error_log_backup = None
        if ERROR_LOG_FILE.exists():
            self._error_log_backup = ERROR_LOG_FILE.read_text(encoding="utf-8")
            ERROR_LOG_FILE.unlink()
        init_db(self.db)
        os.environ.pop("PODPAY_SESSION_SECRET", None)
        os.environ["POD_DEMO_LOGIN"] = "1"
        self.fake = FakeSolanaClient(mode="devnet")
        self.app = create_app(db_path=self.db, solana_client=self.fake,
                              session_secret="test-secret")
        self.client = TestClient(self.app)

    def tearDown(self):
        os.environ.pop("POD_DEMO_LOGIN", None)
        # Kembalikan error.log seperti sebelumnya
        if ERROR_LOG_FILE.exists():
            ERROR_LOG_FILE.unlink()
        if self._error_log_backup is not None:
            ERROR_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            ERROR_LOG_FILE.write_text(self._error_log_backup, encoding="utf-8")

    # -- helpers ---------------------------------------------------------
    def register(self, name, handle, role, shop_name=None, password="pass123456"):
        return pod_service.register_user(
            self.db, full_name=name, username_or_phone=handle, role=role,
            shop_name=shop_name, password=password,
        )

    def login_api(self, handle, password):
        r = self.client.post("/api/login", json={"handle": handle, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        return r

    def login_as_merchant(self):
        out = self.register("Merchant A", "merchant_a", "merchant", shop_name="Toko A")
        self.login_api("merchant_a", "pass123456")
        return out

    def login_as_customer(self):
        out = self.register("Cust A", "cust_a", "customer")
        self.login_api("cust_a", "pass123456")
        return out

    def _activate_gofood(self, mid):
        pod_service.upsert_integration(
            self.db, merchant_id=mid, platform="GoFood",
            outlet_id_or_name="OUT-1", is_active=True,
        )

    # ---- 1. Handshake konfirmasi Rp 1.000.000 -------------------------
    def test_consumer_confirm_1_000_000_idr(self):
        """Konfirmasi handshake konsumen untuk order Rp 1.000.000 (1000 POD)."""
        merchant = self.register("Merch Big", "merch_big", "merchant", shop_name="Toko Besar")
        cust = self.register("Cust Big", "cust_big", "customer")
        mid = merchant["merchant"]["id"]
        self._activate_gofood(mid)
        # Top-up staking agar kuota mencukupi Rp 1.000.000
        pod_service.topup_staking(
            self.db, merchant_id=mid, amount_idr=500_000,
        )
        res = pod_service.create_pod(
            self.db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-BIG-1", pickup_pin="4821", amount_idr=1_000_000,
            solana_client=self.fake,
        )
        order_total = sum(res["split"].values())
        self.assertGreaterEqual(order_total, 1000)  # 1.000.000 IDR = 1000 POD dasar
        claim_code = res["customer_claim"]["claim_code"]
        self.login_api("cust_big", "pass123456")
        outcome = pod_service.confirm_claim(
            self.db, claim_code,
            user_id=cust["user"]["id"], confirmation_pin="4821",
            solana_client=self.fake,
        )
        self.assertTrue(outcome["minted"])
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT handshake_status, chain_sync_status FROM pod_orders WHERE id = ?",
                (res["order"]["id"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["handshake_status"], STATUS_CONFIRMED)

    def test_consumer_confirm_1m_via_web_form(self):
        """Konfirmasi via form web /claim/{claim_code} (simulasi browser)."""
        merchant = self.register("Merch Web", "merch_web", "merchant", shop_name="Toko Web")
        cust = self.register("Cust Web", "cust_web", "customer")
        mid = merchant["merchant"]["id"]
        self._activate_gofood(mid)
        # Top-up staking agar kuota mencukupi Rp 1.000.000
        pod_service.topup_staking(
            self.db, merchant_id=mid, amount_idr=500_000,
        )
        res = pod_service.create_pod(
            self.db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-WEB-1M", pickup_pin="4821", amount_idr=1_000_000,
            solana_client=self.fake,
        )
        claim_code = res["customer_claim"]["claim_code"]
        # Login sebagai customer melalui API, lalu submit form konfirmasi
        self.login_api("cust_web", "pass123456")
        r = self.client.post(f"/claim/{claim_code}", data={
            "confirmation_pin": "4821",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 200, r.text)

    # ---- 2. Migrasi DB lama (check constraint tanpa CONFIRMATION_RESERVED) --
    def _create_legacy_db(self, db_path: Path):
        """Buat database dengan skema lama (sebelum cb820df): check constraint
        handshake_status TANPA CONFIRMATION_RESERVED, tanpa solana_outbox,
        tanpa supply_ledger."""
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            handle TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL CHECK (role IN ('merchant','courier','customer')),
            wallet_devnet TEXT,
            tx_count INTEGER NOT NULL DEFAULT 0,
            total_spend_idr INTEGER NOT NULL DEFAULT 0,
            referred_by_user_id INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS merchants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nama_toko TEXT NOT NULL,
            saldo_staking_idr INTEGER NOT NULL DEFAULT 0,
            kuota_harian_idr INTEGER NOT NULL DEFAULT 0,
            kuota_terpakai_idr INTEGER NOT NULL DEFAULT 0,
            kuota_date TEXT,
            user_id INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pod_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER NOT NULL REFERENCES merchants(id),
            tx_mode TEXT NOT NULL DEFAULT 'DELIVERY_APP'
                CHECK (tx_mode IN ('DELIVERY_APP','APP_SELF_PICKUP','DIRECT_WALKIN')),
            platform TEXT NOT NULL CHECK (platform IN ('GoFood','GrabFood','ShopeeFood','PODPAY_WALKIN')),
            order_id TEXT NOT NULL,
            pickup_pin TEXT NOT NULL,
            amount_idr INTEGER NOT NULL CHECK (amount_idr > 0),
            order_note TEXT,
            block_number INTEGER NOT NULL DEFAULT 0 UNIQUE,
            prev_hash TEXT NOT NULL DEFAULT '',
            pod_hash TEXT NOT NULL UNIQUE,
            hash_version INTEGER NOT NULL DEFAULT 2,
            handshake_status TEXT NOT NULL DEFAULT 'AWAITING_HANDSHAKE'
                CHECK (handshake_status IN ('AWAITING_HANDSHAKE','CONFIRMED_MINTED','EXPIRED')),
            expires_at TEXT,
            confirmed_at TEXT,
            customer_user_id INTEGER REFERENCES users(id),
            courier_user_id INTEGER REFERENCES users(id),
            solana_tx_sig TEXT,
            solana_mode TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (platform, order_id, pickup_pin)
        );
        CREATE TABLE IF NOT EXISTS claims (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pod_order_id INTEGER NOT NULL REFERENCES pod_orders(id) ON DELETE CASCADE,
            claim_code TEXT UNIQUE,
            role TEXT NOT NULL CHECK (role IN ('customer','courier','merchant','protocol')),
            user_id INTEGER REFERENCES users(id),
            token_amount INTEGER NOT NULL CHECK (token_amount > 0),
            status TEXT NOT NULL DEFAULT 'locked' CHECK (status IN ('locked','unlocked')),
            unlock_requirement TEXT NOT NULL,
            recipient_name_or_wallet TEXT,
            claimed_at TEXT,
            created_at TEXT NOT NULL
        );
        """)
        # Seed merchant demo + user demo
        now = pod_service.utcnow_iso()
        conn.execute(
            "INSERT INTO merchants (nama_toko, saldo_staking_idr, kuota_harian_idr, kuota_terpakai_idr, kuota_date, created_at) VALUES (?, ?, ?, 0, ?, ?)",
            ("Toko Demo Legacy", 100_000, 300_000, today_utc(), now),
        )
        conn.execute(
            "INSERT INTO users (name, handle, role, wallet_devnet, tx_count, total_spend_idr, created_at) VALUES (?, ?, ?, ?, 0, 0, ?)",
            ("Toko Demo Legacy", "tokodemo", "merchant", "legacywallet", now),
        )
        conn.execute(
            "UPDATE merchants SET user_id = (SELECT id FROM users WHERE handle = 'tokodemo') WHERE id = 1"
        )
        conn.commit()
        conn.close()

    def test_legacy_db_migration_then_confirm_1m(self):
        """DB lama (check constraint tanpa CONFIRMATION_RESERVED) bisa di-migrasi
        dan confirm_claim Rp 1.000.000 berhasil tanpa 500 error."""
        from pod_core.database import today_utc

        legacy_db = Path(self._tmp.name) / "legacy.db"
        self._create_legacy_db(legacy_db)

        # Verifikasi check constraint lama (tidak ada CONFIRMATION_RESERVED)
        conn = sqlite3.connect(legacy_db)
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='pod_orders'"
        ).fetchone()
        conn.close()
        self.assertNotIn("CONFIRMATION_RESERVED", row[0])

        # init_db seharusnya migrasi check constraint ke yang baru
        init_db(legacy_db)
        conn = sqlite3.connect(legacy_db)
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='pod_orders'"
        ).fetchone()
        conn.close()
        self.assertIn("CONFIRMATION_RESERVED", row[0])

        # Sekarang buat order dan konfirmasi
        merchant = self.register_legacy(legacy_db, "Merch Legacy", "merch_leg", "merchant", "Toko Legacy")
        cust = self.register_legacy(legacy_db, "Cust Legacy", "cust_leg", "customer")
        mid = merchant["merchant"]["id"]
        # Aktifkan GoFood di legacy DB (manual insert)
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            "INSERT INTO merchant_integrations (merchant_id, platform, outlet_id_or_name, is_active, connected_at) VALUES (?, 'GOFOOD', 'OUT-1', 1, ?)",
            (mid, pod_service.utcnow_iso()),
        )
        # Top-up staking legacy agar kuota mencukupi Rp 1.000.000
        conn.execute(
            "UPDATE merchants SET saldo_staking_idr = saldo_staking_idr + 500000, kuota_harian_idr = kuota_harian_idr + 1500000 WHERE id = ?",
            (mid,),
        )
        conn.commit()
        conn.close()

        res = pod_service.create_pod(
            legacy_db, merchant_id=mid, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-LEG-1M", pickup_pin="4821", amount_idr=1_000_000,
            solana_client=self.fake,
        )
        self.assertEqual(res["order"]["handshake_status"], STATUS_AWAITING)
        claim_code = res["customer_claim"]["claim_code"]
        outcome = pod_service.confirm_claim(
            legacy_db, claim_code,
            user_id=cust["user"]["id"], confirmation_pin="4821",
            solana_client=self.fake,
        )
        self.assertTrue(outcome["minted"])
        conn = sqlite3.connect(legacy_db)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT handshake_status FROM pod_orders WHERE id = ?",
                (res["order"]["id"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["handshake_status"], STATUS_CONFIRMED)

    def register_legacy(self, db_path, name, handle, role, shop_name=None):
        return pod_service.register_user(
            db_path, full_name=name, username_or_phone=handle, role=role,
            shop_name=shop_name, password="pass123456",
        )

    # ---- 3. Error logging ---------------------------------------------
    def test_error_log_written_on_exception(self):
        """Exception tak terduga ditulis ke data/error.log dengan error_id."""
        # Panggil log_error secara langsung
        try:
            raise RuntimeError("Test exception untuk error logging")
        except RuntimeError as exc:
            ref = log_error(exc, request=None, user=None)

        self.assertIsInstance(ref, str)
        self.assertEqual(len(ref), 12)
        self.assertTrue(ERROR_LOG_FILE.exists())
        content = ERROR_LOG_FILE.read_text(encoding="utf-8")
        self.assertIn("Test exception untuk error logging", content)
        self.assertIn(f"REF={ref}", content)
        self.assertIn("RuntimeError", content)

    def test_error_log_contains_wib_timestamp_and_traceback(self):
        """Entri log error memiliki timestamp WIB dan full traceback."""
        try:
            raise ValueError("Contoh value error")
        except ValueError as exc:
            ref = log_error(exc, request=None, user=None)

        content = ERROR_LOG_FILE.read_text(encoding="utf-8")
        self.assertIn("WIB", content)  # timestamp WIB
        self.assertIn("Traceback", content)  # full traceback
        self.assertIn("ValueError: Contoh value error", content)
        self.assertIn(f"REF={ref}", content)

    def test_read_last_errors(self):
        """read_last_errors mengembalikan entri log terbaru."""
        try:
            raise RuntimeError("Error log read test 1")
        except RuntimeError as exc:
            log_error(exc, request=None, user=None)
        try:
            raise RuntimeError("Error log read test 2")
        except RuntimeError as exc:
            log_error(exc, request=None, user=None)

        entries = read_last_errors(limit=5)
        self.assertGreaterEqual(len(entries), 2)
        self.assertIn("Error log read test 1", entries[-2])
        self.assertIn("Error log read test 2", entries[-1])

    def test_api_exception_handler_registered(self):
        """Exception handler untuk Exception terdaftar di FastAPI app."""
        self.assertIsNotNone(self.app.exception_handlers.get(Exception))


if __name__ == "__main__":
    unittest.main()
