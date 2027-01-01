"""Unit & integration test PODPAY (tanpa jaringan).

Jalankan dari root proyek:  python -m unittest discover -s tests -v

Mencakup: akun pengguna & seed demo, minimum Rp10.000, 3 mode transaksi,
Dynamic Counter PIN 30 menit, Unified Chained Hash, 2-step handshake,
kedaluwarsa EXPIRED, 4-way/3-way split + halving, Dual Milestone Unlock,
halaman /explorer, migrasi DB Fase 1, dan flows web/API.
"""
import hashlib
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from pod_core import pod_service  # noqa: E402
from pod_core.database import GENESIS_PREV_HASH, connect, init_db, today_utc  # noqa: E402
from pod_core.pod_service import (  # noqa: E402
    HALVING_INTERVAL,
    AlreadyClaimedError,
    ClaimNotFoundError,
    DuplicatePoDError,
    HandshakeExpiredError,
    QuotaExceededError,
    UserNotFoundError,
    ValidationError,
    compute_pod_hash,
    compute_split,
    compute_unified_hash,
    evaluate_unlock,
    generate_dynamic_pin,
    is_unlock_eligible,
    mint_total,
    unlock_progress,
)
from pod_core.solana_client import SolanaProofClient, simulated_signature  # noqa: E402


class FakeSolanaClient:
    def __init__(self):
        self.calls = []

    def record_pod_memo(self, **kwargs):
        self.calls.append(kwargs)
        return {"tx_sig": "FakeSig111", "mode": "simulated", "memo": "fake"}


class BrokenSolanaClient:
    def record_pod_memo(self, **kwargs):
        raise RuntimeError("429 Too Many Requests (simulated)")


class PodTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_pod.db"
        init_db(self.db)
        self.fake_solana = FakeSolanaClient()

    def create(self, **overrides):
        kwargs = dict(
            merchant_id=1, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-001", pickup_pin="4821", amount_idr=50_000,
            solana_client=self.fake_solana,
        )
        kwargs.update(overrides)
        return pod_service.create_pod(self.db, **kwargs)

    def merchant(self):
        return pod_service.get_merchant(self.db, 1)

    def count(self, table):
        conn = connect(self.db)
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        finally:
            conn.close()

    def user_by_handle(self, handle):
        for u in pod_service.list_users(self.db):
            if u["handle"] == handle:
                return u
        self.fail(f"user @{handle} tidak ada")

    def demo_customer(self):
        return self.user_by_handle("sari")

    def demo_courier(self):
        return self.user_by_handle("kurir_andi")

    def confirm_customer(self, result, pin="4821", user=None, **kw):
        user = user or self.demo_customer()
        return pod_service.confirm_claim(
            self.db, result["customer_claim"]["claim_code"],
            user_id=user["id"], confirmation_pin=pin,
            solana_client=self.fake_solana, **kw,
        )

    def order_row(self, order_id):
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT * FROM pod_orders WHERE id = (SELECT id FROM pod_orders WHERE order_id=?)",
                (order_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


class TestUsers(PodTestBase):
    def test_demo_accounts_seeded_for_all_roles(self):
        users = pod_service.list_users(self.db)
        by_role = {}
        for u in users:
            by_role.setdefault(u["role"], []).append(u)
        self.assertIn("merchant", by_role)
        self.assertIn("courier", by_role)
        self.assertIn("customer", by_role)
        m = self.user_by_handle("tokodemo")
        self.assertEqual(m["role"], "merchant")
        self.assertTrue(m["wallet_devnet"])
        customers = pod_service.list_users(self.db, role="customer")
        self.assertEqual(len(customers), 2)
        self.assertEqual(self.merchant()["user_id"], m["id"])

    def test_get_user_not_found(self):
        with self.assertRaises(UserNotFoundError):
            pod_service.get_user(self.db, 99999)

    def test_seed_is_idempotent(self):
        init_db(self.db)
        handles = [u["handle"] for u in pod_service.list_users(self.db)]
        self.assertEqual(len(handles), len(set(handles)))


class TestSplitHalvingMin(PodTestBase):
    def test_minimum_amount_10000(self):
        with self.assertRaises(ValidationError) as ctx:
            self.create(amount_idr=9_999)
        self.assertIn("10.000", str(ctx.exception))
        self.assertEqual(self.count("pod_orders"), 0)

        ok = self.create(amount_idr=10_000)
        self.assertEqual(ok["order"]["amount_idr"], 10_000)
        self.assertEqual(sum(ok["split"].values()), 10)

    def test_split_delivery_4way(self):
        self.assertEqual(
            compute_split(50_000, "DELIVERY_APP", 1),
            {"customer": 26, "courier": 15, "merchant": 7, "protocol": 2},
        )
        self.assertEqual(
            compute_split(100_000, "DELIVERY_APP", 1),
            {"customer": 50, "courier": 30, "merchant": 15, "protocol": 5},
        )

    def test_split_3way_pickup_and_walkin(self):
        expected = {"customer": 33, "merchant": 12, "protocol": 5}
        self.assertEqual(compute_split(50_000, "APP_SELF_PICKUP", 1), expected)
        self.assertEqual(compute_split(50_000, "DIRECT_WALKIN", 1), expected)

    def test_split_sums_to_total_and_zero_shares_skipped_on_create(self):
        for amount in (10_000, 15_000, 33_333, 50_000, 123_456):
            for mode in ("DELIVERY_APP", "APP_SELF_PICKUP", "DIRECT_WALKIN"):
                split = compute_split(amount, mode, 1)
                self.assertEqual(sum(split.values()), mint_total(amount, 1), (amount, mode))
        # 10.000 delivery: protokol 5% dari 10 = 0 -> tidak ada baris claim protokol
        result = self.create(amount_idr=10_000, order_id="GF-MIN")
        roles = {c["role"] for c in result["claims"]}
        self.assertNotIn("protocol", roles)
        self.assertEqual(sum(c["token_amount"] for c in result["claims"]), 10)

    def test_halving(self):
        self.assertEqual(mint_total(100_000, 1), 100)
        self.assertEqual(mint_total(100_000, HALVING_INTERVAL), 100)
        self.assertEqual(mint_total(100_000, HALVING_INTERVAL + 1), 50)
        self.assertEqual(mint_total(100_000, 2 * HALVING_INTERVAL + 1), 25)
        self.assertEqual(compute_split(100_000, "DELIVERY_APP", HALVING_INTERVAL + 1),
                         {"customer": 26, "courier": 15, "merchant": 7, "protocol": 2})


class TestThreeModes(PodTestBase):
    def test_delivery_4way_awaiting_and_quota_reserved(self):
        result = self.create()
        order = result["order"]
        self.assertEqual(order["tx_mode"], "DELIVERY_APP")
        self.assertEqual(order["handshake_status"], "AWAITING_HANDSHAKE")
        self.assertIsNone(order["solana_tx_sig"])
        self.assertEqual(len(self.fake_solana.calls), 0)  # Solana menunggu Tahap 2
        roles = {c["role"]: c["token_amount"] for c in result["claims"]}
        self.assertEqual(roles, {"customer": 26, "courier": 15, "merchant": 7, "protocol": 2})
        self.assertIsNotNone(result["customer_claim"]["claim_code"])
        self.assertIsNotNone(result["courier_claim"]["claim_code"])
        self.assertIsNone(result["merchant_claim"]["claim_code"])
        self.assertEqual(self.merchant()["kuota_terpakai_idr"], 50_000)

    def test_self_pickup_3way_no_courier(self):
        result = self.create(tx_mode="APP_SELF_PICKUP", platform="GrabFood",
                             order_id="G-PICK-1")
        self.assertIsNone(result["courier_claim"])
        roles = {c["role"] for c in result["claims"]}
        self.assertEqual(roles, {"customer", "merchant", "protocol"})
        self.assertEqual(result["split"], {"customer": 33, "merchant": 12, "protocol": 5})

    def test_walkin_dynamic_pin_and_30min_expiry(self):
        now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
        result = self.create(tx_mode="DIRECT_WALKIN", platform=None,
                             order_id=None, pickup_pin=None, now=now)
        order = result["order"]
        self.assertEqual(order["platform"], "PODPAY_WALKIN")
        self.assertTrue(order["order_id"].startswith("WALKIN-20261226-"))
        self.assertRegex(order["pickup_pin"], r"^\d{4}$")
        created = pod_service._parse_iso(order["created_at"])
        expires = pod_service._parse_iso(order["expires_at"])
        self.assertEqual((expires - created).total_seconds(), 1800)
        self.assertIsNone(result["courier_claim"])
        self.assertEqual(result["split"], {"customer": 33, "merchant": 12, "protocol": 5})

    def test_delivery_and_self_pickup_60min_expiry(self):
        now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
        delivery = self.create(tx_mode="DELIVERY_APP", platform="GoFood", order_id="GF-TTL-1", pickup_pin="1111", now=now)
        pickup = self.create(tx_mode="APP_SELF_PICKUP", platform="GoFood", order_id="GF-TTL-2", pickup_pin="2222", now=now)
        for result in (delivery, pickup):
            created = pod_service._parse_iso(result["order"]["created_at"])
            expires = pod_service._parse_iso(result["order"]["expires_at"])
            self.assertEqual((expires - created).total_seconds(), 3600)

    def test_dynamic_pin_format(self):
        for _ in range(100):
            self.assertRegex(generate_dynamic_pin(), r"^\d{4}$")

    def test_walkin_active_pins_unique(self):
        a = self.create(tx_mode="DIRECT_WALKIN")
        b = self.create(tx_mode="DIRECT_WALKIN")
        self.assertNotEqual(a["order"]["pickup_pin"], b["order"]["pickup_pin"])

    def test_invalid_mode_and_platform_for_mode(self):
        with self.assertRaises(ValidationError):
            self.create(tx_mode="TELEPORT")
        with self.assertRaises(ValidationError):
            self.create(platform="PODPAY_WALKIN")  # walk-in hanya lewat DIRECT_WALKIN
        with self.assertRaises(ValidationError):
            self.create(tx_mode="APP_SELF_PICKUP", platform=None, order_id="X", pickup_pin="1234")


class TestChainedHash(PodTestBase):
    def test_chain_links_and_genesis(self):
        r1 = self.create(order_id="GF-1")
        r2 = self.create(tx_mode="APP_SELF_PICKUP", platform="GrabFood", order_id="G-2", pickup_pin="1111")
        r3 = self.create(tx_mode="DIRECT_WALKIN")

        self.assertEqual(r1["order"]["block_number"], 1)
        self.assertEqual(r1["order"]["prev_hash"], GENESIS_PREV_HASH)
        self.assertEqual(r2["order"]["prev_hash"], r1["order"]["pod_hash"])
        self.assertEqual(r3["order"]["prev_hash"], r2["order"]["pod_hash"])
        self.assertEqual([r["order"]["block_number"] for r in (r1, r2, r3)], [1, 2, 3])

        expected = compute_unified_hash(
            prev_hash=r1["order"]["prev_hash"], tx_mode="DELIVERY_APP",
            platform="GoFood", order_id="GF-1", pickup_pin="4821",
            amount_idr=50_000, merchant_id=1, created_at=r1["order"]["created_at"],
        )
        self.assertEqual(r1["order"]["pod_hash"], expected)
        self.assertTrue(pod_service.verify_chain(self.db)["valid"])

    def test_tampering_breaks_chain(self):
        self.create(order_id="GF-1")
        self.create(order_id="GF-2", pickup_pin="9999")
        conn = connect(self.db)
        try:
            conn.execute("UPDATE pod_orders SET amount_idr = amount_idr + 1 WHERE block_number = 1")
        finally:
            conn.close()
        chain = pod_service.verify_chain(self.db)
        self.assertFalse(chain["valid"])
        self.assertEqual(chain["broken_at"], 1)

    def test_legacy_hash_formula_retained(self):
        expected = hashlib.sha256("GoFood|GF-001|4821".encode()).hexdigest()
        self.assertEqual(compute_pod_hash("GoFood", "GF-001", "4821"), expected)


class TestHandshake(PodTestBase):
    def test_customer_confirm_mints_and_records_solana(self):
        result = self.create()
        cust_before = self.demo_customer()
        outcome = self.confirm_customer(result)
        self.assertTrue(outcome["minted"])
        claim = outcome["claim"]
        self.assertEqual(claim["user_id"], cust_before["id"])
        self.assertIn("@sari", claim["recipient_name_or_wallet"])
        self.assertEqual(claim["status"], "locked")  # milestone belum tentu terpenuhi

        row = self.order_row("GF-001")
        self.assertEqual(row["handshake_status"], "CONFIRMED_MINTED")
        self.assertIsNotNone(row["confirmed_at"])
        self.assertEqual(row["solana_tx_sig"], "FakeSig111")
        self.assertEqual(row["customer_user_id"], cust_before["id"])

        self.assertEqual(len(self.fake_solana.calls), 1)  # Solana sekali, di Tahap 2
        call = self.fake_solana.calls[0]
        self.assertEqual(call["tx_mode"], "DELIVERY_APP")
        self.assertEqual(call["block_number"], 1)
        self.assertEqual(call["pod_hash"], row["pod_hash"])

        cust_after = self.demo_customer()
        self.assertEqual(cust_after["tx_count"], cust_before["tx_count"] + 1)
        self.assertEqual(cust_after["total_spend_idr"], cust_before["total_spend_idr"] + 50_000)

        # Bagian merchant/protokol ikut ter-mint (claimed_at terisi), kurir belum klaim.
        conn = connect(self.db)
        try:
            by_role = {r[0]: r[1] for r in conn.execute(
                "SELECT role, claimed_at FROM claims WHERE pod_order_id = ?", (row["id"],)
            ).fetchall()}
        finally:
            conn.close()
        self.assertIsNotNone(by_role["merchant"])
        self.assertIsNotNone(by_role["protocol"])
        self.assertIsNone(by_role["courier"])

    def test_wrong_pin_rejected_status_unchanged(self):
        result = self.create()
        with self.assertRaises(ValidationError):
            self.confirm_customer(result, pin="0000")
        self.assertEqual(self.order_row("GF-001")["handshake_status"], "AWAITING_HANDSHAKE")
        self.assertEqual(len(self.fake_solana.calls), 0)

    def test_role_mismatch_and_unknown_user_rejected(self):
        result = self.create()
        with self.assertRaises(ValidationError):
            self.confirm_customer(result, user=self.demo_courier())
        with self.assertRaises(UserNotFoundError):
            pod_service.confirm_claim(
                self.db, result["customer_claim"]["claim_code"],
                user_id=99999, confirmation_pin="4821", solana_client=self.fake_solana,
            )

    def test_second_confirm_rejected(self):
        result = self.create()
        self.confirm_customer(result)
        with self.assertRaises(AlreadyClaimedError):
            self.confirm_customer(result)

    def test_courier_confirm_before_and_after_customer(self):
        result = self.create()
        cour_before = self.demo_courier()
        out = pod_service.confirm_claim(
            self.db, result["courier_claim"]["claim_code"],
            user_id=cour_before["id"], confirmation_pin="4821",
            solana_client=self.fake_solana,
        )
        self.assertFalse(out["minted"])  # kurir tidak memicu minting
        self.assertEqual(self.order_row("GF-001")["handshake_status"], "AWAITING_HANDSHAKE")
        self.assertEqual(self.demo_courier()["tx_count"], cour_before["tx_count"] + 1)
        self.assertEqual(len(self.fake_solana.calls), 0)

        self.confirm_customer(result)  # konsumen menyelesaikan minting
        self.assertEqual(self.order_row("GF-001")["handshake_status"], "CONFIRMED_MINTED")
        self.assertEqual(len(self.fake_solana.calls), 1)

    def test_broken_solana_at_confirm_falls_back_simulated(self):
        result = self.create()
        outcome = pod_service.confirm_claim(
            self.db, result["customer_claim"]["claim_code"],
            user_id=self.demo_customer()["id"], confirmation_pin="4821",
            solana_client=BrokenSolanaClient(),
        )
        self.assertTrue(outcome["minted"])
        row = self.order_row("GF-001")
        self.assertEqual(row["solana_mode"], "simulated")
        self.assertTrue(row["solana_tx_sig"])

    def test_claim_page_data_has_split_users_progress(self):
        result = self.create()
        data = pod_service.claim_page_data(self.db, result["customer_claim"]["claim_code"])
        self.assertEqual({s["role"] for s in data["splits"]},
                         {"customer", "courier", "merchant", "protocol"})
        self.assertTrue(all(u["role"] == "customer" for u in data["users"]))
        self.assertIsNotNone(data["progress"])
        self.assertEqual(data["progress"]["spend_target"], 100_000)


class TestExpiry(PodTestBase):
    def _future_base(self):
        # Basis waktu injeksi harus di masa depan relatif jam mesin, agar
        # sweep real-time (get_merchant dsb.) tidak meng-expire lebih dulu.
        return datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)

    def test_walkin_expires_after_30_minutes_and_releases_quota(self):
        t0 = self._future_base()
        result = self.create(tx_mode="DIRECT_WALKIN", now=t0)
        pin = result["order"]["pickup_pin"]
        self.assertEqual(self.merchant()["kuota_terpakai_idr"], 50_000)

        # Masih valid sebelum 30 menit.
        still_valid = pod_service.expire_stale_orders(self.db, now=t0 + timedelta(seconds=1799))
        self.assertEqual(still_valid, [])

        with self.assertRaises(HandshakeExpiredError):
            pod_service.confirm_claim(
                self.db, result["customer_claim"]["claim_code"],
                user_id=self.demo_customer()["id"], confirmation_pin=pin,
                solana_client=self.fake_solana, now=t0 + timedelta(seconds=1801),
            )
        row = self.order_row(result["order"]["order_id"])
        self.assertEqual(row["handshake_status"], "EXPIRED")
        self.assertIsNone(row["solana_tx_sig"])
        self.assertEqual(len(self.fake_solana.calls), 0)
        self.assertEqual(self.merchant()["kuota_terpakai_idr"], 0)  # reservasi dilepas
        # Blok tetap ada di rantai (immutable) dan claim tak ter-mint.
        self.assertTrue(pod_service.verify_chain(self.db)["valid"])
        conn = connect(self.db)
        try:
            claimed = conn.execute(
                "SELECT COUNT(*) FROM claims WHERE pod_order_id=? AND claimed_at IS NOT NULL",
                (row["id"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(claimed, 0)

    def test_app_mode_sweep_expires_once(self):
        t0 = self._future_base()
        result = self.create(now=t0)
        # Belum kedaluwarsa sebelum 60 menit.
        self.assertEqual(pod_service.expire_stale_orders(self.db, now=t0 + timedelta(seconds=3599)), [])
        expired = pod_service.expire_stale_orders(self.db, now=t0 + timedelta(seconds=3601))
        self.assertEqual(expired, [result["order"]["id"]])
        again = pod_service.expire_stale_orders(self.db, now=t0 + timedelta(seconds=4000))
        self.assertEqual(again, [])  # idempoten: kuota tidak dilepas dua kali
        self.assertEqual(self.merchant()["kuota_terpakai_idr"], 0)

    def test_not_yet_expired_confirm_succeeds(self):
        t0 = self._future_base()
        result = self.create(tx_mode="DIRECT_WALKIN", now=t0)
        outcome = pod_service.confirm_claim(
            self.db, result["customer_claim"]["claim_code"],
            user_id=self.demo_customer()["id"], confirmation_pin=result["order"]["pickup_pin"],
            solana_client=self.fake_solana, now=t0 + timedelta(seconds=170),
        )
        self.assertTrue(outcome["minted"])


class TestDualMilestone(PodTestBase):
    def test_pure_unlock_rules(self):
        # Konsumen: 5x DAN Rp100.000, atau 30 hari
        self.assertFalse(is_unlock_eligible("customer", tx_count=4, total_spend_idr=200_000))
        self.assertFalse(is_unlock_eligible("customer", tx_count=5, total_spend_idr=99_999))
        self.assertTrue(is_unlock_eligible("customer", tx_count=5, total_spend_idr=100_000))
        self.assertTrue(is_unlock_eligible("customer", tx_count=0, total_spend_idr=0, days_since_issue=30))
        # Kurir: 10x atau 30 hari
        self.assertFalse(is_unlock_eligible("courier", tx_count=9))
        self.assertTrue(is_unlock_eligible("courier", tx_count=10))
        self.assertTrue(is_unlock_eligible("courier", tx_count=0, days_since_issue=30))
        # evaluate_unlock kompatibel
        self.assertTrue(evaluate_unlock("customer", tx_count=5, total_spend_idr=100_000))
        self.assertFalse(evaluate_unlock("customer", tx_count=5, total_spend_idr=1))

    def test_customer_unlocks_when_milestone_crossed(self):
        conn = connect(self.db)
        try:
            conn.execute(
                "UPDATE users SET tx_count=4, total_spend_idr=90000 WHERE handle='sari'"
            )
        finally:
            conn.close()
        result = self.create(amount_idr=15_000)
        outcome = self.confirm_customer(result)
        # Setelah konfirmasi: 5x & Rp105.000 -> claim langsung unlocked
        self.assertEqual(outcome["claim"]["status"], "unlocked")
        self.assertTrue(outcome["progress"]["eligible"])
        self.assertEqual(outcome["progress"]["tx_percent"], 100.0)

    def test_customer_stays_locked_below_milestone(self):
        result = self.create()
        outcome = self.confirm_customer(result)  # sari demo: 2->3x, 45k->95k
        self.assertEqual(outcome["claim"]["status"], "locked")
        self.assertFalse(outcome["progress"]["eligible"])

    def test_courier_unlocks_at_10_deliveries(self):
        conn = connect(self.db)
        try:
            conn.execute("UPDATE users SET tx_count=9 WHERE handle='kurir_andi'")
        finally:
            conn.close()
        result = self.create()
        outcome = pod_service.confirm_claim(
            self.db, result["courier_claim"]["claim_code"],
            user_id=self.demo_courier()["id"], confirmation_pin="4821",
            solana_client=self.fake_solana,
        )
        self.assertEqual(outcome["claim"]["status"], "unlocked")

    def test_unlock_progress_fields(self):
        user = {"tx_count": 3, "total_spend_idr": 60_000}
        p = unlock_progress(
            user, "customer", "2026-12-20T10:00:00+00:00",
            now=datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual((p["tx_count"], p["tx_target"]), (3, 5))
        self.assertEqual((p["total_spend_idr"], p["spend_target"]), (60_000, 100_000))
        self.assertEqual(p["days_since_issue"], 6)
        self.assertFalse(p["eligible"])


class TestQuotaDuplicateLegacy(PodTestBase):
    def test_duplicate_rejected_before_quota_and_solana(self):
        self.create()
        with self.assertRaises(DuplicatePoDError):
            self.create()
        self.assertEqual(self.merchant()["kuota_terpakai_idr"], 50_000)
        self.assertEqual(self.count("pod_orders"), 1)
        self.assertEqual(len(self.fake_solana.calls), 0)  # Tahap 1 tak pernah ke Solana

    def test_quota_exceeded(self):
        with self.assertRaises(QuotaExceededError):
            self.create(amount_idr=600_000)
        self.assertEqual(self.count("pod_orders"), 0)

    def test_daily_quota_reset(self):
        # Default demo baru: staking Rp100.000, kuota harian Rp300.000.
        self.create(amount_idr=300_000)
        conn = connect(self.db)
        try:
            conn.execute("UPDATE merchants SET kuota_date='2000-01-01' WHERE id=1")
        finally:
            conn.close()
        self.create(order_id="GF-NEWDAY", pickup_pin="7777", amount_idr=300_000)
        self.assertEqual(self.merchant()["kuota_terpakai_idr"], 300_000)
        self.assertEqual(self.merchant()["kuota_date"], today_utc())


LEGACY_SCHEMA = """
CREATE TABLE merchants (
    id INTEGER PRIMARY KEY AUTOINCREMENT, nama_toko TEXT NOT NULL,
    saldo_staking_idr INTEGER NOT NULL DEFAULT 0, kuota_harian_idr INTEGER NOT NULL DEFAULT 0,
    kuota_terpakai_idr INTEGER NOT NULL DEFAULT 0, kuota_date TEXT, created_at TEXT NOT NULL);
CREATE TABLE pod_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, merchant_id INTEGER NOT NULL REFERENCES merchants(id),
    platform TEXT NOT NULL CHECK (platform IN ('GoFood','GrabFood','ShopeeFood')),
    order_id TEXT NOT NULL, pickup_pin TEXT NOT NULL,
    amount_idr INTEGER NOT NULL CHECK (amount_idr > 0),
    pod_hash TEXT NOT NULL UNIQUE, solana_tx_sig TEXT, solana_mode TEXT,
    created_at TEXT NOT NULL, UNIQUE (platform, order_id, pickup_pin));
CREATE TABLE claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pod_order_id INTEGER NOT NULL REFERENCES pod_orders(id) ON DELETE CASCADE,
    claim_code TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL CHECK (role IN ('customer','courier')),
    token_amount INTEGER NOT NULL CHECK (token_amount > 0),
    status TEXT NOT NULL DEFAULT 'locked' CHECK (status IN ('locked','unlocked')),
    unlock_requirement TEXT NOT NULL, recipient_name_or_wallet TEXT,
    claimed_at TEXT, created_at TEXT NOT NULL);
"""


class TestMigration(PodTestBase):
    def test_legacy_db_migrates_and_chain_verifies(self):
        legacy_db = Path(self._tmp.name) / "legacy.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO merchants VALUES (1,'Toko Lama',1000000,500000,50000,'2026-01-01','2026-01-01T00:00:00+00:00')"
        )
        legacy_hash = compute_pod_hash("GoFood", "GF-OLD", "4821")
        conn.execute(
            "INSERT INTO pod_orders (merchant_id,platform,order_id,pickup_pin,amount_idr,pod_hash,solana_tx_sig,solana_mode,created_at) "
            "VALUES (1,'GoFood','GF-OLD','4821',50000,?,'OldSig','simulated','2026-01-01T01:00:00+00:00')",
            (legacy_hash,),
        )
        conn.execute(
            "INSERT INTO claims (pod_order_id,claim_code,role,token_amount,status,unlock_requirement,recipient_name_or_wallet,claimed_at,created_at) "
            "VALUES (1,'POD-CUST-OLD1234','customer',50,'locked','lama',NULL,NULL,'2026-01-01T01:00:00+00:00')"
        )
        conn.commit()
        conn.close()

        init_db(legacy_db)
        self.assertTrue(pod_service.list_users(legacy_db))
        chain = pod_service.verify_chain(legacy_db)
        self.assertTrue(chain["valid"], chain)

        conn = connect(legacy_db)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(pod_orders)").fetchall()}
            self.assertIn("prev_hash", cols)
            row = dict(conn.execute("SELECT * FROM pod_orders WHERE id=1").fetchone())
        finally:
            conn.close()
        self.assertEqual(row["hash_version"], 1)
        self.assertEqual(row["prev_hash"], GENESIS_PREV_HASH)
        self.assertEqual(row["handshake_status"], "CONFIRMED_MINTED")
        self.assertEqual(row["tx_mode"], "DELIVERY_APP")

        # Blok PODPAY baru (walk-in) bisa ditulis ke DB hasil migrasi dan rantainya nyambung.
        result = pod_service.create_pod(
            legacy_db, tx_mode="DIRECT_WALKIN", amount_idr=20_000,
            solana_client=FakeSolanaClient(),
        )
        self.assertEqual(result["order"]["prev_hash"], legacy_hash)
        self.assertTrue(pod_service.verify_chain(legacy_db)["valid"])


class TestSolanaClientOffline(PodTestBase):
    def test_keypair_created_reused_and_offline_memo(self):
        kp_path = Path(self._tmp.name) / "devnet_keypair.json"
        client = SolanaProofClient(keypair_path=kp_path, mode="offline")
        secret = json.loads(kp_path.read_text(encoding="utf-8"))
        self.assertEqual(len(secret), 64)
        again = SolanaProofClient(keypair_path=kp_path, mode="offline")
        self.assertEqual(again.wallet_address, client.wallet_address)

        pod_hash = compute_unified_hash(
            prev_hash=GENESIS_PREV_HASH, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id="GF-001", pickup_pin="4821", amount_idr=50_000,
            merchant_id=1, created_at="2026-12-26T10:00:00+00:00",
        )
        rec = client.record_pod_memo(
            pod_hash=pod_hash, platform="GoFood", order_id="GF-001",
            amount_idr=50_000, tx_mode="DELIVERY_APP", block_number=1,
        )
        self.assertEqual(rec["mode"], "simulated")
        self.assertEqual(rec["tx_sig"], simulated_signature(pod_hash))
        self.assertIn("PODPAY|DELIVERY_APP|GoFood|GF-001", rec["memo"])


class TestWebApp(PodTestBase):
    def setUp(self):
        super().setUp()
        kp_path = Path(self._tmp.name) / "devnet_keypair.json"
        client = SolanaProofClient(keypair_path=kp_path, mode="offline")
        self.http = TestClient(create_app(db_path=self.db, solana_client=client))

    def _create_delivery_api(self, **over):
        # API mutasi butuh sesi merchant.
        self._login_demo_merchant()
        payload = {"tx_mode": "DELIVERY_APP", "platform": "GoFood",
                   "order_id": "GF-WEB-1", "pickup_pin": "4821", "amount_idr": 50_000}
        payload.update(over)
        return self.http.post("/api/orders", json=payload)

    def _login_demo_merchant(self):
        merchant_user = self.user_by_handle("tokodemo")
        resp = self.http.post("/login", data={"user_id": merchant_user["id"]},
                              follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/merchant")

    def test_health_index_explorer_empty(self):
        health = self.http.get("/health").json()
        self.assertEqual(health["service"], "podpay")
        self.assertTrue(health["chain"]["valid"])

        # Halaman Depan terpadu: profil, 5 Pilar, statistik, login demo + daftar
        page = self.http.get("/")
        self.assertEqual(page.status_code, 200)
        for needle in ("PODPAY", "Peer-to-Peer Proof-of-Delivery",
                       "Mint-on-PoD", "Dynamic Mint Split", "Unified Chained",
                       "Handshake", "DELIVERY_APP", "DIRECT_WALKIN",
                       'name="full_name"', 'name="username_or_phone"',
                       'name="shop_name"', "@tokodemo", "@sari", "PODPAY Scan"):
            self.assertIn(needle, page.text)

        explorer = self.http.get("/explorer")
        self.assertEqual(explorer.status_code, 200)
        self.assertIn("PODPAY Scan", explorer.text)

    def test_users_api(self):
        users = self.http.get("/api/users?role=customer").json()["users"]
        self.assertTrue(all(u["role"] == "customer" for u in users))
        self.assertEqual(self.http.get("/api/users?role=alien").status_code, 400)
        one = self.http.get(f"/api/users/{users[0]['id']}").json()
        self.assertEqual(one["handle"], users[0]["handle"])
        self.assertEqual(self.http.get("/api/users/99999").status_code, 404)

    def test_form_delivery_awaiting_then_duplicate_409(self):
        self._login_demo_merchant()
        form = {"tx_mode": "DELIVERY_APP", "platform": "GoFood", "order_id": "GF-FORM-1",
                "pickup_pin": "4821", "amount_idr": "50000"}
        page = self.http.post("/orders", data=form, follow_redirects=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("AWAITING_HANDSHAKE", page.text)
        self.assertIn('id="qr-customer"', page.text)
        self.assertIn('id="qr-courier"', page.text)
        self.assertIn("POD-CUST-", page.text)

        # kirim ulang data bisnis yang sama tanpa idempotency key -> ditolak duplikat
        dup = self.http.post("/orders", data=form)
        self.assertEqual(dup.status_code, 409)
        self.assertEqual(self.count("pod_orders"), 1)

    def test_form_walkin_shows_dynamic_pin_countdown(self):
        self._login_demo_merchant()
        page = self.http.post("/orders", data={
            "tx_mode": "DIRECT_WALKIN", "platform": "", "order_id": "",
            "pickup_pin": "", "amount_idr": "25000",
        }, follow_redirects=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("PODPAY_WALKIN", page.text)
        self.assertIn('id="dynamic-pin"', page.text)
        self.assertIn('id="pin-countdown"', page.text)
        self.assertIn("data-expires-at", page.text)
        self.assertRegex(page.text, r'id="dynamic-pin"[^>]*>\s*\d{4}\s*<')

    def test_api_handshake_flow_and_claim_pages(self):
        created = self._create_delivery_api()
        self.assertEqual(created.status_code, 200)
        body = created.json()
        cust_code = body["customer_claim"]["claim_code"]
        cour_code = body["courier_claim"]["claim_code"]
        self.assertEqual(body["split"], {"customer": 26, "courier": 15, "merchant": 7, "protocol": 2})
        self.assertEqual(body["order"]["handshake_status"], "AWAITING_HANDSHAKE")

        # Halaman klaim konsumen: anonim melihat prompt login (hardening), bukan form PIN bebas.
        self.http.post("/logout", follow_redirects=False)
        page = self.http.get(f"/claim/{cust_code}")
        self.assertEqual(page.status_code, 200)
        for needle in ("Dual Milestone", "Tabungan Poin Loyalitas", "26 POD", "15 POD", "Login untuk Konfirmasi"):
            self.assertIn(needle, page.text)
        self.assertNotIn('name="user_id"', page.text)
        self.assertIn("Kurir", page.text)

        # Login sebagai customer (sesi wajib untuk konfirmasi API).
        self.http.post("/login", data={"user_id": self.demo_customer()["id"]}, follow_redirects=False)

        # PIN salah via API
        wrong = self.http.post(f"/api/claims/{cust_code}/confirm",
                               json={"confirmation_pin": "0000"})
        self.assertEqual(wrong.status_code, 400)

        ok = self.http.post(f"/api/claims/{cust_code}/confirm",
                            json={"confirmation_pin": "4821"})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.json()["minted"])
        self.assertEqual(ok.json()["claim"]["status"], "locked")

        again = self.http.post(f"/api/claims/{cust_code}/confirm",
                               json={"confirmation_pin": "4821"})
        self.assertEqual(again.status_code, 409)

        # Kurir mengonfirmasi sesudah minting (harus login sebagai kurir).
        self.http.post("/logout", follow_redirects=False)
        self.http.post("/login", data={"user_id": self.demo_courier()["id"]}, follow_redirects=False)
        cour = self.http.post(f"/claim/{cour_code}", data={"confirmation_pin": "4821"})
        self.assertEqual(cour.status_code, 200)
        self.assertIn("@kurir_andi", cour.text)

    def test_api_walkin_and_min_amount(self):
        self._login_demo_merchant()
        too_small = self.http.post("/api/orders", json={
            "tx_mode": "DIRECT_WALKIN", "amount_idr": 5_000})
        self.assertEqual(too_small.status_code, 400)
        self.assertIn("10.000", too_small.json()["detail"])

        walkin = self.http.post("/api/orders", json={
            "tx_mode": "DIRECT_WALKIN", "amount_idr": 20_000})
        self.assertEqual(walkin.status_code, 200)
        body = walkin.json()
        self.assertRegex(body["order"]["pickup_pin"], r"^\d{4}$")
        self.assertTrue(body["order"]["expires_at"])
        self.assertIsNone(body["courier_claim"])

    def test_explorer_lists_confirmed_block_with_solscan_link(self):
        created = self._create_delivery_api(order_id="GF-EXP-1")
        cust = created.json()["customer_claim"]["claim_code"]
        self.http.post("/logout", follow_redirects=False)
        self.http.post("/login", data={"user_id": self.demo_customer()["id"]}, follow_redirects=False)
        self.http.post(f"/api/claims/{cust}/confirm",
                       json={"confirmation_pin": "4821"})

        page = self.http.get("/explorer")
        self.assertEqual(page.status_code, 200)
        self.assertIn("GF-EXP-1", page.text)
        self.assertIn("CONFIRMED_MINTED", page.text)
        self.assertIn("Prev Hash", page.text)
        # Mode offline/simulated => harus jujur tampil SIMULATED_FALLBACK (bukan on-chain confirmed).
        self.assertIn("SIMULATED_FALLBACK", page.text)
        self.assertNotIn("ONCHAIN_CONFIRMED", page.text)
        self.assertIn("26 POD", page.text)

        api = self.http.get("/api/explorer").json()
        self.assertEqual(len(api["blocks"]), 1)
        self.assertEqual(api["blocks"][0]["chain_sync_status"], "SIMULATED_FALLBACK")
        self.assertTrue(api["chain"]["valid"])

    def test_expired_claim_page_shows_expired(self):
        created = self._create_delivery_api(order_id="GF-EXP-OLD")
        code = created.json()["customer_claim"]["claim_code"]
        conn = connect(self.db)
        try:
            conn.execute("UPDATE pod_orders SET expires_at='2000-01-01T00:00:00+00:00'")
        finally:
            conn.close()
        page = self.http.get(f"/claim/{code}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("EXPIRED", page.text)
        self.assertIn("kedaluwarsa", page.text)

    def test_unknown_claim_404(self):
        self.assertEqual(self.http.get("/claim/POD-CUST-NOPE").status_code, 404)
        self.assertEqual(self.http.get("/api/claims/POD-CUST-NOPE").status_code, 404)


if __name__ == "__main__":
    unittest.main()
