"""Regresi untuk akuntansi staking & migrasi index.

Bug yang dikunci di sini:
1. Backfill ``_ensure_merchant_staking_split_columns`` dulu berjalan tanpa guard
   pada SETIAP ``init_db()`` dan menimpa ``verified_deposit_staking_idr`` menjadi
   0 serta mengisi ``subsidized_staking_idr`` dengan seluruh saldo. Akibatnya
   top-up staking tidak pernah tercatat sebagai deposit terverifikasi setelah
   panggilan layanan berikutnya.
2. Rebuild tabel ``pod_orders`` oleh
   ``_ensure_handshake_status_check_constraint`` (migrasi CHECK constraint)
   menghapus index sekunder termasuk ``idx_walkin_pin_active`` (unik parsial
   untuk PIN walk-in aktif) tanpa membuatnya ulang.
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pod_core import pod_service  # noqa: E402
from pod_core.database import connect, init_db  # noqa: E402


class StakingSplitAccountingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "reg_staking.db"
        init_db(self.db)

    def _row(self, merchant_id):
        conn = connect(self.db)
        try:
            return dict(conn.execute(
                "SELECT saldo_staking_idr, subsidized_staking_idr, "
                "verified_deposit_staking_idr FROM merchants WHERE id=?",
                (merchant_id,),
            ).fetchone())
        finally:
            conn.close()

    def test_registered_merchant_split_initialized(self):
        out = pod_service.register_user(
            self.db, full_name="Owner Reg", username_or_phone="owner_reg",
            role="merchant", shop_name="Toko Reg", password="pass123456",
        )
        mid = out["merchant"]["id"]
        # Profil yang dikembalikan register sudah benar (tidak menunggu backfill).
        self.assertEqual(out["merchant"]["subsidized_staking_idr"], 100_000)
        self.assertEqual(out["merchant"]["verified_deposit_staking_idr"], 0)
        row = self._row(mid)
        self.assertEqual(row["subsidized_staking_idr"], 100_000)
        self.assertEqual(row["verified_deposit_staking_idr"], 0)
        self.assertEqual(row["saldo_staking_idr"], 100_000)

    def test_topup_split_persists_across_repeated_init_db(self):
        # Merchant demo id=1 (tanpa perlu registrasi/password).
        mid = 1
        pod_service.topup_staking(self.db, merchant_id=mid, amount_idr=500_000)
        # Sentuh init_db lewat beberapa jalur layanan (dulu memicu backfill rusak).
        pod_service.get_merchant(self.db, mid)
        pod_service.list_users(self.db)
        pod_service.list_integrations(self.db, mid)

        row = self._row(mid)
        self.assertEqual(row["saldo_staking_idr"], 600_000)
        self.assertEqual(row["subsidized_staking_idr"], 100_000)
        self.assertEqual(row["verified_deposit_staking_idr"], 500_000)

        # Top-up kedua: akumulasi deposit terverifikasi harus bertambah.
        pod_service.topup_staking(self.db, merchant_id=mid, amount_idr=100_000)
        pod_service.get_merchant_for_user(self.db, 1)  # user tokodemo id=1
        row = self._row(mid)
        self.assertEqual(row["saldo_staking_idr"], 700_000)
        self.assertEqual(row["subsidized_staking_idr"], 100_000)
        self.assertEqual(row["verified_deposit_staking_idr"], 600_000)

    def test_repeated_init_db_does_not_clobber_split(self):
        pod_service.topup_staking(self.db, merchant_id=1, amount_idr=250_000)
        for _ in range(5):
            init_db(self.db)
        row = self._row(1)
        self.assertEqual(row["subsidized_staking_idr"], 100_000)
        self.assertEqual(row["verified_deposit_staking_idr"], 250_000)
        self.assertEqual(row["saldo_staking_idr"], 350_000)


LEGACY_ORDERS_SQL = """
CREATE TABLE pod_orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  merchant_id INTEGER NOT NULL REFERENCES merchants(id),
  tx_mode TEXT NOT NULL DEFAULT 'DELIVERY_APP'
    CHECK (tx_mode IN ('DELIVERY_APP','APP_SELF_PICKUP','DIRECT_WALKIN')),
  platform TEXT NOT NULL CHECK (platform IN ('GoFood','GrabFood','ShopeeFood','PODPAY_WALKIN')),
  order_id TEXT NOT NULL, pickup_pin TEXT NOT NULL, amount_idr INTEGER NOT NULL CHECK (amount_idr > 0),
  order_note TEXT, block_number INTEGER NOT NULL DEFAULT 0 UNIQUE,
  prev_hash TEXT NOT NULL DEFAULT '', pod_hash TEXT NOT NULL UNIQUE,
  hash_version INTEGER NOT NULL DEFAULT 2,
  handshake_status TEXT NOT NULL DEFAULT 'AWAITING_HANDSHAKE'
    CHECK (handshake_status IN ('AWAITING_HANDSHAKE','CONFIRMED_MINTED','EXPIRED')),
  expires_at TEXT, confirmed_at TEXT, customer_user_id INTEGER, courier_user_id INTEGER,
  solana_tx_sig TEXT, solana_mode TEXT, created_at TEXT NOT NULL,
  UNIQUE (platform, order_id, pickup_pin));
"""


class LegacyConstraintMigrationIndexesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "legacy_idx.db"

    def _build_legacy(self):
        conn = sqlite3.connect(self.db)
        conn.executescript("""
        CREATE TABLE users (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, handle TEXT NOT NULL UNIQUE,
          role TEXT NOT NULL CHECK (role IN ('merchant','courier','customer')),
          wallet_devnet TEXT, tx_count INTEGER NOT NULL DEFAULT 0,
          total_spend_idr INTEGER NOT NULL DEFAULT 0, referred_by_user_id INTEGER,
          password_hash TEXT, created_at TEXT NOT NULL);
        CREATE TABLE merchants (
          id INTEGER PRIMARY KEY AUTOINCREMENT, nama_toko TEXT NOT NULL,
          saldo_staking_idr INTEGER NOT NULL DEFAULT 0, kuota_harian_idr INTEGER NOT NULL DEFAULT 0,
          kuota_terpakai_idr INTEGER NOT NULL DEFAULT 0, kuota_date TEXT,
          user_id INTEGER, created_at TEXT NOT NULL);
        CREATE TABLE claims (
          id INTEGER PRIMARY KEY AUTOINCREMENT, pod_order_id INTEGER NOT NULL,
          claim_code TEXT UNIQUE, role TEXT NOT NULL
            CHECK (role IN ('customer','courier','merchant','protocol')),
          user_id INTEGER, token_amount INTEGER NOT NULL, status TEXT DEFAULT 'locked',
          unlock_requirement TEXT NOT NULL, recipient_name_or_wallet TEXT,
          claimed_at TEXT, failed_pin_attempts INTEGER DEFAULT 0, created_at TEXT NOT NULL);
        """ + LEGACY_ORDERS_SQL + """
        INSERT INTO merchants (id,nama_toko,saldo_staking_idr,kuota_harian_idr,
          kuota_terpakai_idr,kuota_date,created_at)
          VALUES (1,'Toko Legacy',100000,300000,0,'2026-01-01','2026-01-01T00:00:00+00:00');
        INSERT INTO users (id,name,handle,role,created_at)
          VALUES (1,'Toko Legacy','tokodemo','merchant','2026-01-01T00:00:00+00:00');
        UPDATE merchants SET user_id=1 WHERE id=1;
        """)
        conn.commit()
        conn.close()

    def test_walkin_unique_index_recreated_after_constraint_migration(self):
        self._build_legacy()
        init_db(self.db)  # harus memicu rebuild constraint + buat ulang index

        conn = sqlite3.connect(self.db)
        try:
            indexes = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='pod_orders'"
                ).fetchall()
            }
        finally:
            conn.close()
        self.assertIn("idx_walkin_pin_active", indexes)
        self.assertIn("idx_pod_orders_merchant_created", indexes)

        # Index parsial unik benar-benar menolak dua PIN walk-in aktif yang sama.
        c = connect(self.db)
        try:
            c.execute(
                "INSERT INTO pod_orders (merchant_id, tx_mode, platform, order_id, pickup_pin, "
                "amount_idr, block_number, prev_hash, pod_hash, handshake_status, created_at) "
                "VALUES (1,'DIRECT_WALKIN','PODPAY_WALKIN','W1','1234',10000,1,'0','h1','AWAITING_HANDSHAKE','2026-01-01T00:00:00+00:00')"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute(
                    "INSERT INTO pod_orders (merchant_id, tx_mode, platform, order_id, pickup_pin, "
                    "amount_idr, block_number, prev_hash, pod_hash, handshake_status, created_at) "
                    "VALUES (1,'DIRECT_WALKIN','PODPAY_WALKIN','W2','1234',10000,2,'h1','h2','AWAITING_HANDSHAKE','2026-01-01T00:00:00+00:00')"
                )
        finally:
            c.close()


class SupplyLedgerInvariantTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "reg_supply.db"
        init_db(self.db)

    def test_release_without_reserve_does_not_create_supply(self):
        from pod_core.database import MAX_SUPPLY_POD
        conn = connect(self.db)
        try:
            # Drift: order lama tidak punya reservasi di ledger (reserved=0),
            # tetapi sweep expiry tetap memanggil release.
            pod_service.release_reserved_supply(conn, 10)
            row = dict(conn.execute(
                "SELECT available_supply a, reserved_supply r, minted_supply m "
                "FROM supply_ledger WHERE id=1").fetchone())
            self.assertEqual(row["r"], 0)
            self.assertEqual(row["a"], MAX_SUPPLY_POD)
            self.assertEqual(row["a"] + row["r"] + row["m"], MAX_SUPPLY_POD)

            # Pelepasan sebagian tidak pernah melebihi reserved aktual.
            pod_service.reserve_supply(conn, 30)
            pod_service.release_reserved_supply(conn, 50)
            row = dict(conn.execute(
                "SELECT available_supply a, reserved_supply r, minted_supply m "
                "FROM supply_ledger WHERE id=1").fetchone())
            self.assertEqual(row["r"], 0)
            self.assertEqual(row["a"], MAX_SUPPLY_POD)

            # Finalize juga dibatasi reserved aktual.
            pod_service.reserve_supply(conn, 20)
            pod_service.finalize_reserved_supply(conn, 999)
            row = dict(conn.execute(
                "SELECT available_supply a, reserved_supply r, minted_supply m "
                "FROM supply_ledger WHERE id=1").fetchone())
            self.assertEqual(row["r"], 0)
            self.assertEqual(row["m"], 20)
            self.assertEqual(row["a"] + row["r"] + row["m"], MAX_SUPPLY_POD)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
