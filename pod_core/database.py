"""Skema SQLite PODPAY (upgrade dari PoD Protocol Fase 1).

Database default: ``data/pod_mvp.db`` (path bisa dioverride lewat env
``POD_DB_PATH`` / parameter ``db_path``).

Upgrade ini menambahkan:
* tabel ``users`` (merchant/courier/customer) + akun demo ter-seed,
* kolom rantai & handshake di ``pod_orders`` (``prev_hash``, ``block_number``,
  ``tx_mode``, ``handshake_status``, ``expires_at``, ``confirmed_at``, ...),
* peran claim ``merchant``/``protocol`` untuk Dynamic Mint Split.

Database Fase 1 yang sudah ada dimigrasi otomatis (rebuild tabel dengan
data lama dipertahankan sebagai blok ``hash_version=1``) — lihat
:func:`_migrate_legacy`.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "pod_mvp.db"

GENESIS_PREV_HASH = "0" * 64

# Hard cap suplai terprogram PODPAY (0% alokasi pendiri).
MAX_SUPPLY_POD = 100_000_000

# Aturan Staking UMKM ramah-pemula: merchant baru mulai dari staking
# Rp100.000 dengan Kuota Harian = 3x staking (Rp300.000/hari). Nilai ini
# dipakai merchant demo pada DB baru maupun setiap Merchant yang mendaftar.
# DB lama yang sudah terisi tidak diubah oleh seed (nilai existing dipertahankan).
DEFAULT_STAKING_IDR = 100_000
DAILY_QUOTA_MULTIPLIER = 3

DEFAULT_MERCHANT = {
    "nama_toko": "Toko Demo PODPAY",
    "saldo_staking_idr": DEFAULT_STAKING_IDR,
    "kuota_harian_idr": DEFAULT_STAKING_IDR * DAILY_QUOTA_MULTIPLIER,
}

# Akun demo siap pakai. Statistik awal customer/courier adalah riwayat demo
# agar bar progres Dual Milestone langsung terlihat hidup di halaman klaim.
DEMO_USERS = [
    {"name": "Toko Demo PODPAY", "handle": "tokodemo", "role": "merchant",
     "tx_count": 0, "total_spend_idr": 0},
    {"name": "Andi Kurir", "handle": "kurir_andi", "role": "courier",
     "tx_count": 3, "total_spend_idr": 0},
    {"name": "Sari Konsumen", "handle": "sari", "role": "customer",
     "tx_count": 2, "total_spend_idr": 45_000},
    {"name": "Budi Konsumen", "handle": "budi", "role": "customer",
     "tx_count": 0, "total_spend_idr": 0},
    {"name": "Rina Kurir", "handle": "kurir_rina", "role": "courier",
     "tx_count": 0, "total_spend_idr": 0},
]

_POD_ORDERS_COLUMNS = """
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    merchant_id    INTEGER NOT NULL REFERENCES merchants(id),
    tx_mode        TEXT    NOT NULL DEFAULT 'DELIVERY_APP'
                           CHECK (tx_mode IN ('DELIVERY_APP', 'APP_SELF_PICKUP', 'DIRECT_WALKIN')),
    platform       TEXT    NOT NULL CHECK (platform IN ('GoFood', 'GrabFood', 'ShopeeFood', 'PODPAY_WALKIN', 'PODPAY_DELIVERY')),
    order_id       TEXT    NOT NULL,
    pickup_pin     TEXT    NOT NULL,
    amount_idr     INTEGER NOT NULL CHECK (amount_idr > 0),
    order_note     TEXT,
    block_number   INTEGER NOT NULL DEFAULT 0 UNIQUE,
    prev_hash      TEXT    NOT NULL DEFAULT '',
    pod_hash       TEXT    NOT NULL UNIQUE,
    hash_version   INTEGER NOT NULL DEFAULT 2,
    handshake_status TEXT  NOT NULL DEFAULT 'AWAITING_HANDSHAKE'
                           CHECK (handshake_status IN ('AWAITING_HANDSHAKE', 'CONFIRMATION_RESERVED', 'CONFIRMED_MINTED', 'EXPIRED')),
    expires_at     TEXT,
    confirmed_at   TEXT,
    customer_user_id INTEGER REFERENCES users(id),
    courier_user_id  INTEGER REFERENCES users(id),
    solana_tx_sig  TEXT,
    solana_mode    TEXT,
    chain_sync_status TEXT,
    failed_pin_attempts INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT    NOT NULL,
    UNIQUE (platform, order_id, pickup_pin)
"""

_CLAIMS_COLUMNS = """
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    pod_order_id              INTEGER NOT NULL REFERENCES pod_orders(id) ON DELETE CASCADE,
    claim_code                TEXT    UNIQUE,
    role                      TEXT    NOT NULL CHECK (role IN ('customer', 'courier', 'merchant', 'protocol')),
    user_id                   INTEGER REFERENCES users(id),
    token_amount              INTEGER NOT NULL CHECK (token_amount > 0),
    status                    TEXT    NOT NULL DEFAULT 'locked'
                                     CHECK (status IN ('locked', 'unlocked')),
    unlock_requirement        TEXT    NOT NULL,
    recipient_name_or_wallet  TEXT,
    claimed_at                TEXT,
    failed_pin_attempts       INTEGER NOT NULL DEFAULT 0,
    created_at                TEXT    NOT NULL
"""

INTEGRATION_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS merchant_integrations (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    merchant_id         INTEGER NOT NULL REFERENCES merchants(id) ON DELETE CASCADE,
    platform            TEXT    NOT NULL CHECK (platform IN ('GOFOOD', 'GRABFOOD', 'SHOPEEFOOD')),
    outlet_id_or_name   TEXT,
    is_active           INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
    connected_at        TEXT,
    UNIQUE (merchant_id, platform)
);
"""

COURIER_INTEGRATION_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS courier_integrations (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id              INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    platform             TEXT    NOT NULL CHECK (platform IN ('GOFOOD', 'GRABFOOD', 'SHOPEEFOOD')),
    driver_code_or_plate TEXT,
    is_active            INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
    connected_at         TEXT,
    UNIQUE (user_id, platform)
);
"""

REFERRAL_REWARD_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS referral_rewards (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_user_id  INTEGER NOT NULL REFERENCES users(id),
    referred_user_id  INTEGER NOT NULL REFERENCES users(id),
    order_id          INTEGER NOT NULL REFERENCES pod_orders(id),
    token_amount      INTEGER NOT NULL CHECK (token_amount > 0),
    status            TEXT    NOT NULL DEFAULT 'LOCKED' CHECK (status IN ('LOCKED', 'UNLOCKED')),
    created_at        TEXT    NOT NULL
);
"""

ORDER_IDEMPOTENCY_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS order_idempotency_keys (
    idempotency_key TEXT    NOT NULL,
    merchant_id     INTEGER NOT NULL REFERENCES merchants(id),
    order_id        INTEGER,
    created_at      TEXT    NOT NULL,
    PRIMARY KEY (merchant_id, idempotency_key)
);
"""

SUPPLY_LEDGER_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS supply_ledger (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    available_supply INTEGER NOT NULL DEFAULT 0 CHECK (available_supply >= 0),
    reserved_supply  INTEGER NOT NULL DEFAULT 0 CHECK (reserved_supply >= 0),
    minted_supply    INTEGER NOT NULL DEFAULT 0 CHECK (minted_supply >= 0),
    updated_at       TEXT    NOT NULL
);
"""

SOLANA_OUTBOX_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS solana_outbox (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    pod_order_id      INTEGER NOT NULL REFERENCES pod_orders(id) ON DELETE CASCADE,
    claim_code        TEXT    NOT NULL,
    tx_sig            TEXT,
    mode              TEXT,
    chain_sync_status TEXT,
    outbox_status     TEXT    NOT NULL DEFAULT 'OUTBOX_PENDING'
                           CHECK (outbox_status IN ('OUTBOX_PENDING', 'SENT', 'CONFIRMED', 'FAILED')),
    created_at        TEXT    NOT NULL,
    updated_at        TEXT
);
"""

ANNOUNCEMENT_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS announcements (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    category    TEXT    NOT NULL,
    title       TEXT    NOT NULL,
    body        TEXT    NOT NULL,
    is_pinned   INTEGER NOT NULL DEFAULT 0 CHECK (is_pinned IN (0, 1)),
    created_at  TEXT    NOT NULL
);
"""

# Pengumuman awal Mading Digital (PODPAY Bulletin) di halaman depan.
DEMO_ANNOUNCEMENTS = [
    {
        "category": "Program Ekosistem",
        "title": "Program Mitra UMKM Gratis — Kuota Harian & Level Mitra Tanpa Deposit",
        "body": (
            "Daftar toko gratis (Rp0) langsung aktif di Level 1 Mitra Baru "
            "dengan Kuota Harian Rp300.000/hari. Lengkapi verifikasi warung "
            "(alamat & link Google Maps/GoFood/GrabFood) untuk naik ke Level 2 "
            "(Rp1.000.000/hari), dan kumpulkan transaksi serta poin POD hasil "
            "jualan sendiri untuk naik ke Level 3 (Rp3.000.000/hari+) — tanpa "
            "deposit uang di awal."
        ),
        "is_pinned": 0,
    },
    {
        "category": "Panduan Kurir",
        "title": "Panduan Klaim Bonus Pengantaran Kurir",
        "body": (
            "Pindai QR penjemputan dari kasir, buka Ruang Kerja Kurir, lalu "
            "masukkan Kode Klaim dan PIN aplikasi yang sama. Bagian kurir "
            "sebesar 30% akan ter-mint begitu konsumen mengonfirmasi, dan "
            "bertambah sebagai pengantaran tervalidasi menuju unlock 10x "
            "pengantaran (atau 30 hari). Semakin konsisten mengantar, "
            "semakin cepat tokenmu terbuka."
        ),
        "is_pinned": 0,
    },
    {
        "category": "Panduan Protokol",
        "title": "Cara Kerja 2-Step Handshake",
        "body": (
            "Tahap 1: kasir memasukkan PIN aplikasi (atau Dynamic PIN walk-in) "
            "sehingga blok berstatus AWAITING_HANDSHAKE dan kuota staking toko "
            "ter-reservasi. Tahap 2: konsumen memindai QR, memilih akun, dan "
            "memasukkan PIN yang sama — blok berubah menjadi CONFIRMED_MINTED, "
            "token terbagi (split) dan buktinya dicatat ke Solana Devnet. "
            "Tanpa konfirmasi sampai batas waktu (30 menit walk-in, 60 menit "
            "aplikasi), blok otomatis EXPIRED."
        ),
        "is_pinned": 1,
    },
]

USER_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS users (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT    NOT NULL,
    handle           TEXT    NOT NULL UNIQUE,
    role             TEXT    NOT NULL CHECK (role IN ('merchant', 'courier', 'customer')),
    wallet_devnet    TEXT,
    tx_count         INTEGER NOT NULL DEFAULT 0 CHECK (tx_count >= 0),
    total_spend_idr  INTEGER NOT NULL DEFAULT 0 CHECK (total_spend_idr >= 0),
    referred_by_user_id INTEGER REFERENCES users(id),
    password_hash    TEXT,
    recovery_code_hash TEXT,
    session_version  INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT    NOT NULL
);
"""

INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_pod_orders_merchant_created
    ON pod_orders (merchant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_claims_pod_order ON claims (pod_order_id);
"""

DELIVERY_V2_TABLES_DDL = """
CREATE TABLE IF NOT EXISTS menu_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    merchant_id     INTEGER NOT NULL REFERENCES merchants(id) ON DELETE CASCADE,
    name            TEXT    NOT NULL,
    price_idr       INTEGER NOT NULL CHECK (price_idr > 0),
    description     TEXT    NOT NULL DEFAULT '',
    is_available    INTEGER NOT NULL DEFAULT 1 CHECK (is_available IN (0, 1)),
    created_at      TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_orders (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    order_code        TEXT    NOT NULL UNIQUE,
    merchant_id       INTEGER NOT NULL REFERENCES merchants(id),
    customer_user_id  INTEGER NOT NULL REFERENCES users(id),
    courier_user_id   INTEGER REFERENCES users(id),
    fulfillment_type  TEXT    NOT NULL DEFAULT 'DELIVERY'
                              CHECK (fulfillment_type IN ('DELIVERY', 'PICKUP')),
    payment_method    TEXT    NOT NULL DEFAULT 'COD'
                              CHECK (payment_method IN ('COD', 'QRIS_DIRECT')),
    subtotal_idr      INTEGER NOT NULL CHECK (subtotal_idr > 0),
    distance_km       REAL,
    delivery_fee_idr  INTEGER NOT NULL DEFAULT 0 CHECK (delivery_fee_idr >= 0),
    total_idr         INTEGER NOT NULL CHECK (total_idr > 0),
    delivery_address  TEXT    NOT NULL DEFAULT '',
    delivery_lat      REAL,
    delivery_lng      REAL,
    delivery_notes    TEXT    NOT NULL DEFAULT '',
    customer_whatsapp TEXT    NOT NULL DEFAULT '',
    status            TEXT    NOT NULL DEFAULT 'PENDING_MERCHANT'
                              CHECK (status IN (
                                'PENDING_MERCHANT', 'PREPARING', 'READY_FOR_PICKUP',
                                'ON_DELIVERY', 'COMPLETED', 'CANCELLED'
                              )),
    pickup_pin        TEXT    NOT NULL,
    delivery_pin      TEXT    NOT NULL,
    pod_order_id      INTEGER REFERENCES pod_orders(id),
    cancelled_reason  TEXT    NOT NULL DEFAULT '',
    payment_status    TEXT    NOT NULL DEFAULT 'UNPAID',
    pg_provider       TEXT,
    pg_transaction_id TEXT,
    pg_qr_url         TEXT,
    pg_qr_string      TEXT,
    paid_at           TEXT,
    refunded_at       TEXT,
    failed_pin_attempts INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT    NOT NULL,
    accepted_at       TEXT,
    picked_up_at      TEXT,
    completed_at      TEXT
);

CREATE TABLE IF NOT EXISTS delivery_order_items (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_order_id INTEGER NOT NULL REFERENCES delivery_orders(id) ON DELETE CASCADE,
    menu_item_id      INTEGER REFERENCES menu_items(id) ON DELETE SET NULL,
    item_name         TEXT    NOT NULL,
    unit_price_idr    INTEGER NOT NULL CHECK (unit_price_idr > 0),
    qty               INTEGER NOT NULL CHECK (qty > 0),
    line_total_idr    INTEGER NOT NULL CHECK (line_total_idr > 0)
);

CREATE INDEX IF NOT EXISTS idx_menu_items_merchant ON menu_items (merchant_id, is_available);
CREATE INDEX IF NOT EXISTS idx_delivery_orders_merchant ON delivery_orders (merchant_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_delivery_orders_customer ON delivery_orders (customer_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_delivery_orders_courier ON delivery_orders (courier_user_id, status, created_at DESC);
"""

# Indeks ini hanya dibuat setelah migrasi (kolom user_id belum tentu ada
# pada DB Fase 1), lihat init_db.
USER_INDEX_DDL = "CREATE INDEX IF NOT EXISTS idx_claims_user ON claims (user_id)"


def _schema_sql() -> str:
    return (
        USER_TABLE_DDL
        + """
CREATE TABLE IF NOT EXISTS merchants (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    nama_toko           TEXT    NOT NULL,
    saldo_staking_idr   INTEGER NOT NULL DEFAULT 0 CHECK (saldo_staking_idr >= 0),
    subsidized_staking_idr  INTEGER NOT NULL DEFAULT 0 CHECK (subsidized_staking_idr >= 0),
    verified_deposit_staking_idr INTEGER NOT NULL DEFAULT 0 CHECK (verified_deposit_staking_idr >= 0),
    kuota_harian_idr    INTEGER NOT NULL DEFAULT 0 CHECK (kuota_harian_idr >= 0),
    kuota_terpakai_idr  INTEGER NOT NULL DEFAULT 0 CHECK (kuota_terpakai_idr >= 0),
    kuota_date          TEXT,
    user_id             INTEGER REFERENCES users(id),
    store_verified      INTEGER NOT NULL DEFAULT 0 CHECK (store_verified IN (0, 1)),
    store_address       TEXT,
    store_profile_link  TEXT,
    verified_at         TEXT,
    created_at          TEXT    NOT NULL
);
"""
        + f"CREATE TABLE IF NOT EXISTS pod_orders ({_POD_ORDERS_COLUMNS});\n"
        + f"CREATE TABLE IF NOT EXISTS claims ({_CLAIMS_COLUMNS});\n"
        + INTEGRATION_TABLE_DDL
        + COURIER_INTEGRATION_TABLE_DDL
        + REFERRAL_REWARD_TABLE_DDL
        + ORDER_IDEMPOTENCY_TABLE_DDL
        + SUPPLY_LEDGER_TABLE_DDL
        + SOLANA_OUTBOX_TABLE_DDL
        + ANNOUNCEMENT_TABLE_DDL
        + INDEX_DDL
    )


SCHEMA = _schema_sql()


def utcnow_iso() -> str:
    """Timestamp ISO-8601 UTC tanpa mikrodetik, mis. 2026-12-26T10:00:00+00:00."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


WIB_TZ = timezone(timedelta(hours=7))


def today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def today_wib() -> str:
    return datetime.now(WIB_TZ).date().isoformat()


def default_db_path() -> Path:
    env = os.getenv("POD_DB_PATH")
    return Path(env) if env else DEFAULT_DB_PATH


_INITIALIZED_DBS: dict[tuple[str, bool], tuple[int, int]] = {}


def reset_init_cache() -> None:
    _INITIALIZED_DBS.clear()


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.OperationalError:
        pass
    return conn


def _demo_wallet() -> str:
    """Alamat Devnet demo (pubkey acak; secret dibuang — demo saja)."""
    try:
        from solders.keypair import Keypair

        return str(Keypair().pubkey())
    except Exception:  # pragma: no cover
        return "PODPAYdemoWallet1111111111111111111111111"


def _table_sql(conn: sqlite3.Connection, table: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return (row[0] or "") if row else ""


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_legacy(conn: sqlite3.Connection) -> None:
    """Rebuild pod_orders/claims lama menjadi skema PODPAY bila terdeteksi.

    Baris lama dipertahankan apa adanya sebagai blok ``hash_version=1``
    (formula hash Fase 1) dengan status ``CONFIRMED_MINTED``, lalu dijahit
    ke rantai berurutan berdasarkan ``id`` lama. Aman dipanggil berulang:
    hanya berjalan bila skema lama (tanpa PODPAY_WALKIN/merchant) terdeteksi.
    """
    orders_sql = _table_sql(conn, "pod_orders")
    claims_sql = _table_sql(conn, "claims")
    if not orders_sql:
        return
    if "PODPAY_WALKIN" in orders_sql and "'merchant'" in claims_sql:
        return  # sudah skema baru

    old_orders = [dict(r) for r in conn.execute("SELECT * FROM pod_orders ORDER BY id").fetchall()]
    old_claims = [dict(r) for r in conn.execute("SELECT * FROM claims ORDER BY id").fetchall()]

    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("DROP TABLE IF EXISTS pod_orders_new")
        conn.execute("DROP TABLE IF EXISTS claims_new")
        conn.execute(f"CREATE TABLE pod_orders_new ({_POD_ORDERS_COLUMNS})")
        conn.execute(f"CREATE TABLE claims_new ({_CLAIMS_COLUMNS})")

        prev_hash = GENESIS_PREV_HASH
        for idx, o in enumerate(old_orders, start=1):
            legacy_mode = o.get("solana_mode")
            legacy_chain = "ONCHAIN_CONFIRMED" if legacy_mode == "devnet" else ("SIMULATED_FALLBACK" if legacy_mode else None)
            conn.execute(
                """
                INSERT INTO pod_orders_new
                    (id, merchant_id, tx_mode, platform, order_id, pickup_pin,
                     amount_idr, block_number, prev_hash, pod_hash, hash_version,
                     handshake_status, expires_at, confirmed_at, customer_user_id,
                     courier_user_id, solana_tx_sig, solana_mode, chain_sync_status, created_at)
                VALUES (?, ?, 'DELIVERY_APP', ?, ?, ?, ?, ?, ?, ?, 1,
                        'CONFIRMED_MINTED', ?, ?, NULL, NULL, ?, ?, ?, ?)
                """,
                (
                    o["id"], o["merchant_id"], o["platform"], o["order_id"], o["pickup_pin"],
                    o["amount_idr"], idx, prev_hash, o["pod_hash"],
                    o["created_at"], o["created_at"],
                    o.get("solana_tx_sig"), legacy_mode, legacy_chain, o["created_at"],
                ),
            )
            prev_hash = o["pod_hash"]

        for c in old_claims:
            conn.execute(
                """
                INSERT INTO claims_new
                    (id, pod_order_id, claim_code, role, user_id, token_amount,
                     status, unlock_requirement, recipient_name_or_wallet,
                     claimed_at, failed_pin_attempts, created_at)
                VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    c["id"], c["pod_order_id"], c.get("claim_code"), c["role"],
                    c["token_amount"], c["status"], c["unlock_requirement"],
                    c.get("recipient_name_or_wallet"), c.get("claimed_at"), c["created_at"],
                ),
            )

        conn.execute("DROP TABLE claims")
        conn.execute("DROP TABLE pod_orders")
        conn.execute("ALTER TABLE pod_orders_new RENAME TO pod_orders")
        conn.execute("ALTER TABLE claims_new RENAME TO claims")
        conn.executescript(INDEX_DDL)
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def _ensure_merchant_user_column(conn: sqlite3.Connection) -> None:
    if "user_id" not in _column_names(conn, "merchants"):
        conn.execute("ALTER TABLE merchants ADD COLUMN user_id INTEGER REFERENCES users(id)")


def _ensure_order_note_column(conn: sqlite3.Connection) -> None:
    if "order_note" not in _column_names(conn, "pod_orders"):
        conn.execute("ALTER TABLE pod_orders ADD COLUMN order_note TEXT")


def _ensure_user_referral_column(conn: sqlite3.Connection) -> None:
    """Migrasi aman: tambah referred_by_user_id ke users jika belum ada."""
    if "referred_by_user_id" not in _column_names(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN referred_by_user_id INTEGER REFERENCES users(id)")


def _ensure_user_password_hash_column(conn: sqlite3.Connection) -> None:
    """Migrasi aman: tambah password_hash ke users jika belum ada."""
    if "password_hash" not in _column_names(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN password_hash TEXT")


def _ensure_claim_failed_pin_attempts_column(conn: sqlite3.Connection) -> None:
    """Migrasi aman: tambah failed_pin_attempts ke claims jika belum ada."""
    if "failed_pin_attempts" not in _column_names(conn, "claims"):
        conn.execute("ALTER TABLE claims ADD COLUMN failed_pin_attempts INTEGER NOT NULL DEFAULT 0")


def _ensure_order_chain_sync_status_column(conn: sqlite3.Connection) -> None:
    """Migrasi aman: tambah chain_sync_status ke pod_orders jika belum ada."""
    if "chain_sync_status" not in _column_names(conn, "pod_orders"):
        conn.execute("ALTER TABLE pod_orders ADD COLUMN chain_sync_status TEXT")
        # Backfill jujur berdasarkan solana_mode yang ada.
        conn.execute("UPDATE pod_orders SET chain_sync_status='ONCHAIN_CONFIRMED' WHERE solana_mode='devnet' AND chain_sync_status IS NULL")
        conn.execute("UPDATE pod_orders SET chain_sync_status='SIMULATED_FALLBACK' WHERE solana_mode IS NOT NULL AND solana_mode!='devnet' AND chain_sync_status IS NULL")


def _ensure_order_failed_pin_attempts_column(conn: sqlite3.Connection) -> None:
    """Migrasi aman: tambah failed_pin_attempts ke pod_orders jika belum ada."""
    if "failed_pin_attempts" not in _column_names(conn, "pod_orders"):
        conn.execute("ALTER TABLE pod_orders ADD COLUMN failed_pin_attempts INTEGER NOT NULL DEFAULT 0")


def _ensure_merchant_staking_split_columns(conn: sqlite3.Connection) -> None:
    """Migrasi aman: pisahkan subsidi Genesis dan deposit terverifikasi di merchants."""
    if "subsidized_staking_idr" not in _column_names(conn, "merchants"):
        conn.execute("ALTER TABLE merchants ADD COLUMN subsidized_staking_idr INTEGER NOT NULL DEFAULT 0 CHECK (subsidized_staking_idr >= 0)")
    if "verified_deposit_staking_idr" not in _column_names(conn, "merchants"):
        conn.execute("ALTER TABLE merchants ADD COLUMN verified_deposit_staking_idr INTEGER NOT NULL DEFAULT 0 CHECK (verified_deposit_staking_idr >= 0)")
    # Backfill satu kali (idempoten) untuk baris legacy yang belum punya rincian
    # split: kedua kolom baru bernilai 0 padahal saldo > 0, maka seluruh saldo
    # lama dianggap subsidi Genesis.
    #
    # PENTING: fungsi ini dipanggil pada SETIAP init_db() (hampir setiap operasi
    # service). Jangan pernah menimpa baris yang sudah mencatat deposit top-up
    # terverifikasi — backfill tanpa guard sebelumnya mereset
    # verified_deposit_staking_idr ke 0 dan menggelembungkan subsidi menjadi
    # seluruh saldo setiap kali aplikasi/request menyentuh DB, sehingga akuntansi
    # subsidi Genesis vs deposit top-up menjadi tidak benar.
    conn.execute(
        """
        UPDATE merchants
        SET subsidized_staking_idr = saldo_staking_idr,
            verified_deposit_staking_idr = 0
        WHERE COALESCE(subsidized_staking_idr, 0) = 0
          AND COALESCE(verified_deposit_staking_idr, 0) = 0
          AND saldo_staking_idr > 0
        """
    )


def _init_supply_ledger(conn: sqlite3.Connection) -> None:
    """Inisialisasi supply_ledger dengan MAX_SUPPLY_POD sebagai available_supply."""
    count = conn.execute("SELECT COUNT(*) FROM supply_ledger").fetchone()[0]
    if count > 0:
        return
    now = utcnow_iso()
    conn.execute(
        """
        INSERT INTO supply_ledger (id, available_supply, reserved_supply, minted_supply, updated_at)
        VALUES (1, ?, 0, 0, ?)
        """,
        (MAX_SUPPLY_POD, now),
    )


def _ensure_walkin_pin_unique_index(conn: sqlite3.Connection) -> None:
    """Pastikan indeks unik PIN walk-in aktif untuk mencegah race condition."""
    cols = _column_names(conn, "pod_orders")
    if "handshake_status" not in cols or "platform" not in cols:
        return
    conn.executescript(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_walkin_pin_active "
        "ON pod_orders (platform, pickup_pin) "
        "WHERE handshake_status = 'AWAITING_HANDSHAKE' AND platform = 'PODPAY_WALKIN';"
    )


def _ensure_handshake_status_check_constraint(conn: sqlite3.Connection) -> None:
    """Pastikan CHECK constraint handshake_status mencakup CONFIRMATION_RESERVED.

    DB lama yang dibuat sebelum cb820df mungkin memiliki CHECK constraint
    tanpa CONFIRMATION_RESERVED (karena _migrate_legacy dilewati bila
    PODPAY_WALKIN sudah ada di schema). bila constraint lama terdeteksi,
    rebuild tabel pod_orders dengan skema baru agar status
    CONFIRMATION_RESERVED bisa disimpan saat two-phase confirm_claim.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='pod_orders'"
    ).fetchone()
    if not row:
        return
    sql = row[0] or ""
    if "CONFIRMATION_RESERVED" in sql and "PODPAY_DELIVERY" in sql:
        return  # sudah baru
    # Rebuild pod_orders dengan skema baru (UPDATE CHECK constraint)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(pod_orders)").fetchall()]
    col_list = ", ".join(cols)
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("DROP TABLE IF EXISTS pod_orders_new")
        conn.execute(f"CREATE TABLE pod_orders_new ({_POD_ORDERS_COLUMNS})")
        conn.execute(
            f"INSERT INTO pod_orders_new ({col_list}) SELECT {col_list} FROM pod_orders"
        )
        conn.execute("DROP TABLE pod_orders")
        conn.execute("ALTER TABLE pod_orders_new RENAME TO pod_orders")
        # DROP TABLE ikut menghapus index sekunder yang menempel pada pod_orders
        # (idx_pod_orders_merchant_created dan idx_walkin_pin_active). Buat ulang
        # agar proteksi unik PIN walk-in parsial dan index performa tidak hilang
        # pada DB hasil migrasi constraint.
        conn.executescript(INDEX_DDL)
        _ensure_walkin_pin_unique_index(conn)
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


# Outlet demo untuk merchant bawaan (id=1) agar kasir demo langsung bisa
# bertransaksi delivery. Merchant yang mendaftar sendiri mulai dari nol
# (semua platform nonaktif) dan mengaktifkannya dari kartu Integrasi.
DEMO_INTEGRATIONS = [
    ("GOFOOD", "Toko Demo PODPAY (GoFood)"),
    ("GRABFOOD", "Toko Demo PODPAY (GrabFood)"),
    ("SHOPEEFOOD", "Toko Demo PODPAY (ShopeeFood)"),
]


def _seed_demo_integrations(conn: sqlite3.Connection) -> None:
    merchant = conn.execute("SELECT id FROM merchants WHERE id = 1").fetchone()
    if merchant is None:
        return
    count = conn.execute(
        "SELECT COUNT(*) FROM merchant_integrations WHERE merchant_id = 1"
    ).fetchone()[0]
    if count > 0:
        return
    now = utcnow_iso()
    for platform, outlet in DEMO_INTEGRATIONS:
        conn.execute(
            """
            INSERT INTO merchant_integrations
                (merchant_id, platform, outlet_id_or_name, is_active, connected_at)
            VALUES (1, ?, ?, 1, ?)
            """,
            (platform, outlet, now),
        )


def _seed_demo_users(conn: sqlite3.Connection) -> None:
    count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if count > 0:
        return
    now = utcnow_iso()
    for u in DEMO_USERS:
        conn.execute(
            """
            INSERT INTO users (name, handle, role, wallet_devnet, tx_count,
                               total_spend_idr, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (u["name"], u["handle"], u["role"], _demo_wallet(),
             u["tx_count"], u["total_spend_idr"], now),
        )


# Kurir demo @kurir_andi ter-seed aktif untuk ketiga aplikasi driver.
# Kurir yang mendaftar sendiri mulai dari nol (semua nonaktif).
DEMO_COURIER_INTEGRATIONS = [
    ("GOFOOD", "ANDI-GOFOOD-001"),
    ("GRABFOOD", "ANDI-GRAB-001"),
    ("SHOPEEFOOD", "ANDI-SHOPEE-001"),
]


def _seed_demo_courier_integrations(conn: sqlite3.Connection) -> None:
    demo = conn.execute("SELECT id FROM users WHERE handle = 'kurir_andi'").fetchone()
    if demo is None:
        return
    user_id = demo[0]
    count = conn.execute(
        "SELECT COUNT(*) FROM courier_integrations WHERE user_id = ?", (user_id,)
    ).fetchone()[0]
    if count > 0:
        return
    now = utcnow_iso()
    for platform, code in DEMO_COURIER_INTEGRATIONS:
        conn.execute(
            """
            INSERT INTO courier_integrations
                (user_id, platform, driver_code_or_plate, is_active, connected_at)
            VALUES (?, ?, ?, 1, ?)
            """,
            (user_id, platform, code, now),
        )


def _seed_announcements(conn: sqlite3.Connection) -> None:
    """Seed 3 pengumuman awal PODPAY Bulletin bila tabel masih kosong."""
    if conn.execute("SELECT COUNT(*) FROM announcements").fetchone()[0] > 0:
        return
    now = utcnow_iso()
    for ann in DEMO_ANNOUNCEMENTS:
        conn.execute(
            """
            INSERT INTO announcements (category, title, body, is_pinned, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (ann["category"], ann["title"], ann["body"], ann["is_pinned"], now),
        )


def _hash_password_local(password: str) -> str:
    """PBKDF2-HMAC-SHA256 lokal (hindari import sirkular dengan pod_service)."""
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    import base64 as _b64
    return (
        "pbkdf2_sha256$200000$"
        + _b64.urlsafe_b64encode(salt).decode().rstrip("=")
        + "$"
        + _b64.urlsafe_b64encode(dk).decode().rstrip("=")
    )


# Password default akun demo bersifat publik (README). Hash PBKDF2-nya mahal
# dihitung ulang untuk 5 akun demo pada SETIAP init_db (terutama terasa pada
# suite test yang membuat ratusan DB sementara). Hash yang sama dipakai ulang
# per proses; verifikasi tetap PBKDF2 normal karena iterasi+salt tersimpan di
# dalam string hash. Password pengguna asli tetap di-hash dengan salt unik.
DEMO_DEFAULT_PASSWORD = "demo123"
_demo_password_hash_cache: str | None = None


def _demo_password_hash() -> str:
    global _demo_password_hash_cache
    if _demo_password_hash_cache is None:
        _demo_password_hash_cache = _hash_password_local(DEMO_DEFAULT_PASSWORD)
    return _demo_password_hash_cache


def _ensure_demo_passwords(conn: sqlite3.Connection) -> None:
    """Set password default demo (demo123) untuk akun demo yang belum punya hash.

    Login cepat demo tetap dikendalikan oleh POD_DEMO_LOGIN; password ini
    memungkinkan login password-based saat demo login dinonaktifkan.
    """
    demo_handles = [u["handle"] for u in DEMO_USERS]
    rows = conn.execute(
        f"SELECT id, handle, password_hash FROM users WHERE handle IN ({','.join('?' for _ in demo_handles)})",
        demo_handles,
    ).fetchall()
    demo_hash = _demo_password_hash()
    for row in rows:
        if not row["password_hash"]:
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (demo_hash, row["id"]),
            )


def _ensure_user_recovery_code_column(conn: sqlite3.Connection) -> None:
    """Tambahkan kolom users.recovery_code_hash untuk pemulihan akun (idempoten)."""
    if "recovery_code_hash" not in _column_names(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN recovery_code_hash TEXT")


def _ensure_user_session_version_column(conn: sqlite3.Connection) -> None:
    """Tambahkan kolom users.session_version agar ganti/reset password memutus sesi lama."""
    if "session_version" not in _column_names(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 1")


def _ensure_hardening_indexes(conn: sqlite3.Connection) -> None:
    """Tambahkan unique index pengaman integritas data secara defensif (idempoten)."""
    index_ddls = (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_claims_order_role_unique ON claims (pod_order_id, role)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_pod_order_unique ON solana_outbox (pod_order_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_delivery_orders_pg_tx_unique "
        "ON delivery_orders (pg_provider, pg_transaction_id) "
        "WHERE pg_provider IS NOT NULL AND pg_transaction_id IS NOT NULL AND pg_transaction_id != ''",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_merchants_user_unique "
        "ON merchants (user_id) WHERE user_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_referral_rewards_ref_order_unique "
        "ON referral_rewards (referred_user_id, order_id)",
    )
    for ddl in index_ddls:
        try:
            conn.execute(ddl)
        except sqlite3.IntegrityError:
            # Data legacy memiliki duplikat; jangan matikan startup, cukup lewati index tersebut.
            pass


def _ensure_merchant_verification_columns(conn: sqlite3.Connection) -> None:
    """Tambahkan kolom verifikasi warung gratis pada tabel merchants (idempoten)."""
    cols = _column_names(conn, "merchants")
    if "store_verified" not in cols:
        conn.execute(
            "ALTER TABLE merchants ADD COLUMN store_verified INTEGER NOT NULL DEFAULT 0"
        )
    if "store_address" not in cols:
        conn.execute("ALTER TABLE merchants ADD COLUMN store_address TEXT")
    if "store_profile_link" not in cols:
        conn.execute("ALTER TABLE merchants ADD COLUMN store_profile_link TEXT")
    if "verified_at" not in cols:
        conn.execute("ALTER TABLE merchants ADD COLUMN verified_at TEXT")


def _ensure_delivery_v2_columns(conn: sqlite3.Connection) -> None:
    """Tambahkan kolom lokasi peta, WA, status buka/tutup, & kurir online untuk POD-Delivery V2.0 (idempoten)."""
    mcols = _column_names(conn, "merchants")
    for col, ddl in (
        ("is_open", "INTEGER NOT NULL DEFAULT 1"),
        ("whatsapp_number", "TEXT"),
        ("store_lat", "REAL"),
        ("store_lng", "REAL"),
        ("payment_info", "TEXT"),
    ):
        if col not in mcols:
            conn.execute(f"ALTER TABLE merchants ADD COLUMN {col} {ddl}")

    ucols = _column_names(conn, "users")
    for col, ddl in (
        ("whatsapp_number", "TEXT"),
        ("default_address", "TEXT"),
        ("default_lat", "REAL"),
        ("default_lng", "REAL"),
        ("is_online", "INTEGER NOT NULL DEFAULT 0"),
        ("payout_provider", "TEXT"),
        ("payout_account", "TEXT"),
        ("payout_holder", "TEXT"),
    ):
        if col not in ucols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")

    if "delivery_orders" in {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }:
        dcols = _column_names(conn, "delivery_orders")
        for col, ddl in (
            ("payment_status", "TEXT NOT NULL DEFAULT 'UNPAID'"),
            ("pg_provider", "TEXT"),
            ("pg_transaction_id", "TEXT"),
            ("pg_qr_url", "TEXT"),
            ("pg_qr_string", "TEXT"),
            ("paid_at", "TEXT"),
            ("refunded_at", "TEXT"),
            ("failed_pin_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in dcols:
                conn.execute(f"ALTER TABLE delivery_orders ADD COLUMN {col} {ddl}")


def _should_seed_demo(db_path: Path) -> bool:
    """Apakah init_db boleh men-seed merchant & akun demo bawaan.

    Dimatikan bila:
    - env ``POD_SEED_DEMO=0``; atau
    - file marker ``.no_demo_seed`` ada di folder DB (mis. ``data/.no_demo_seed``); atau
    - ``PODPAY_ENV=production`` (kecuali ``POD_SEED_DEMO=1`` eksplisit).
    """
    explicit = os.getenv("POD_SEED_DEMO")
    if explicit is not None:
        return explicit.strip() == "1"
    if (db_path.parent / ".no_demo_seed").exists():
        return False
    return os.getenv("PODPAY_ENV", "").strip().lower() != "production"


def init_db(db_path: str | Path | None = None, *, force: bool = False) -> Path:
    """Buat tabel bila belum ada, migrasi bila perlu, seed merchant & akun demo (bila aktif).

    Menggunakan cache per file DB agar request runtime tidak mengulang DDL/migrasi berat setiap kali.
    """
    path = Path(db_path) if db_path is not None else default_db_path()
    seed_flag = _should_seed_demo(path)
    cache_key = (str(path.resolve()), seed_flag)
    if not force and cache_key in _INITIALIZED_DBS and path.exists():
        try:
            st = path.stat()
            if st.st_size > 0 and _INITIALIZED_DBS[cache_key] == (st.st_ino, st.st_ctime_ns):
                return path
        except OSError:
            pass

    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        _migrate_legacy(conn)
        _ensure_merchant_user_column(conn)
        _ensure_order_note_column(conn)
        _ensure_user_referral_column(conn)
        _ensure_user_password_hash_column(conn)
        _ensure_user_recovery_code_column(conn)
        _ensure_user_session_version_column(conn)
        _ensure_claim_failed_pin_attempts_column(conn)
        _ensure_order_failed_pin_attempts_column(conn)
        _ensure_order_chain_sync_status_column(conn)
        _ensure_merchant_staking_split_columns(conn)
        _ensure_merchant_verification_columns(conn)
        conn.executescript(DELIVERY_V2_TABLES_DDL)
        _ensure_delivery_v2_columns(conn)
        if "user_id" in _column_names(conn, "claims"):
            conn.execute(USER_INDEX_DDL)
        _ensure_walkin_pin_unique_index(conn)
        _ensure_handshake_status_check_constraint(conn)
        _ensure_hardening_indexes(conn)
        _init_supply_ledger(conn)

        if seed_flag:
            if conn.execute("SELECT COUNT(*) FROM merchants").fetchone()[0] == 0:
                conn.execute(
                    """
                    INSERT INTO merchants
                        (nama_toko, saldo_staking_idr, subsidized_staking_idr,
                         verified_deposit_staking_idr, kuota_harian_idr,
                         kuota_terpakai_idr, kuota_date, created_at)
                    VALUES (?, ?, ?, 0, ?, 0, ?, ?)
                    """,
                    (
                        DEFAULT_MERCHANT["nama_toko"],
                        DEFAULT_MERCHANT["saldo_staking_idr"],
                        DEFAULT_MERCHANT["saldo_staking_idr"],  # subsidi Genesis UMKM
                        DEFAULT_MERCHANT["kuota_harian_idr"],
                        today_wib(),
                        utcnow_iso(),
                    ),
                )

            _seed_demo_users(conn)
            _ensure_demo_passwords(conn)

            # Kaitkan toko demo (id=1) ke akun merchant demo bila belum terhubung.
            demo = conn.execute("SELECT id FROM users WHERE handle = 'tokodemo'").fetchone()
            if demo is not None:
                conn.execute(
                    "UPDATE merchants SET user_id = ? WHERE id = 1 AND user_id IS NULL",
                    (demo[0],),
                )

            _seed_demo_integrations(conn)
            _seed_demo_courier_integrations(conn)

        _seed_announcements(conn)
    finally:
        conn.close()
    try:
        st = path.stat()
        if st.st_size > 0:
            _INITIALIZED_DBS[cache_key] = (st.st_ino, st.st_ctime_ns)
    except OSError:
        pass
    return path
