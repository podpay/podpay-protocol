"""Core engine PODPAY (Proof-of-Delivery Value System).

Aturan inti yang ditegakkan modul ini (lihat BLUEPRINT.md):

1. **3 Mode Transaksi**
   - ``DELIVERY_APP``   : GoFood/GrabFood/ShopeeFood Delivery — kasir input
     Order ID + PIN aplikasi, ada kurir → **4-Way Split** 50/30/15/5.
   - ``APP_SELF_PICKUP``: aplikasi tanpa kurir → **3-Way Split** 65/25/10.
   - ``DIRECT_WALKIN``  : beli langsung di toko (`PODPAY_WALKIN`) — sistem
     menerbitkan Dynamic Counter PIN 4-digit berlaku 30 menit → **3-Way Split**.
2. **Minimal transaksi valid Rp10.000** — di bawah itu ditolak, tidak tercatat.
3. **Mint-on-PoD + Halving**: total mint dasar 1 POD per Rp1.000, nol
   pre-mine, dan berkurang separuh tiap ``HALVING_INTERVAL`` blok.
   Split dibulatkan ke bawah per penerima, sisa pembulatan ke Konsumen
   (jumlah split selalu sama dengan total mint).
4. **Unified Chained Hash**: ``pod_hash = SHA256(prev_hash|tx_mode|platform|
   order_id|pin|amount|merchant_id|created_at)`` — setiap blok menunjuk hash
   blok sebelumnya (genesis: 64 nol). Blok lama Fase 1 (`hash_version=1`)
   diverifikasi dengan formula lamanya. Tidak ada edit/cancel/hapus.
5. **2-Step Cryptographic Handshake**:
   - Tahap 1 (kasir): PIN aplikasi / Dynamic PIN walk-in →
     status ``AWAITING_HANDSHAKE``, kuota staking toko ter-reservasi.
   - Tahap 2 (Konsumen di `/claim/{code}`): pilih akun + masukkan PIN
     konfirmasi → ``CONFIRMED_MINTED`` + bukti dicatat ke Solana Devnet.
   - Tanpa konfirmasi sampai ``expires_at`` → ``EXPIRED`` (orphaned),
     reservasi kuota dilepas, token tidak pernah ter-mint.
6. **Dual Milestone Unlock**: token lahir ``locked``. Konsumen terbuka bila
   (≥5x transaksi **dan** akumulasi belanja ≥ Rp100.000) **atau** 30 hari;
   Kurir bila ≥10x pengantaran **atau** 30 hari.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .database import (
    DAILY_QUOTA_MULTIPLIER,
    DEFAULT_MERCHANT,
    DEFAULT_STAKING_IDR,
    GENESIS_PREV_HASH,
    MAX_SUPPLY_POD,
    connect,
    init_db,
    today_utc,
    today_wib,
    utcnow_iso,
)
from .solana_client import simulated_signature

# ---------------------------------------------------------------------------
# Konstanta domain
# ---------------------------------------------------------------------------
PLATFORMS = ("GoFood", "GrabFood", "ShopeeFood")
PLATFORM_WALKIN = "PODPAY_WALKIN"
PLATFORM_POD_DELIVERY = "PODPAY_DELIVERY"
PLATFORM_ALIASES = {p.lower().replace(" ", ""): p for p in PLATFORMS}
PLATFORM_ALIASES[PLATFORM_WALKIN.lower()] = PLATFORM_WALKIN
PLATFORM_ALIASES[PLATFORM_POD_DELIVERY.lower()] = PLATFORM_POD_DELIVERY
PLATFORM_ALIASES["podpaydelivery"] = PLATFORM_POD_DELIVERY

# POD Ongkir Jarak (Opsi 1 — Keadilan Kurir Anti-Tuyul):
# Ongkir nyata juga menghasilkan 1 POD per Rp1.000 (kena Halving & Hard Cap),
# dibatasi maksimal Rp20.000 (~10 km) per order, dibagi 80% Kurir / 20% Konsumen.
DELIVERY_FEE_POD_CAP_KM = 10.0
DELIVERY_FEE_POD_CAP_IDR = 20_000
DELIVERY_FEE_COURIER_PCT = 80
DELIVERY_FEE_CUSTOMER_PCT = 20

TX_DELIVERY = "DELIVERY_APP"
TX_PICKUP = "APP_SELF_PICKUP"
TX_WALKIN = "DIRECT_WALKIN"
TX_MODES = (TX_DELIVERY, TX_PICKUP, TX_WALKIN)
TX_MODE_ALIASES = {
    "delivery": TX_DELIVERY, "deliveryapp": TX_DELIVERY, "appdelivery": TX_DELIVERY,
    "pickup": TX_PICKUP, "selfpickup": TX_PICKUP, "appselfpickup": TX_PICKUP,
    "ambilsendiri": TX_PICKUP, "walkin": TX_WALKIN, "directwalkin": TX_WALKIN,
    "podpaywalkin": TX_WALKIN,
}
# Rasio split per mode (customer, courier, merchant, protocol).
SPLIT_RATIOS = {
    TX_DELIVERY: (("customer", 50), ("courier", 30), ("merchant", 15), ("protocol", 5)),
    TX_PICKUP: (("customer", 65), ("merchant", 25), ("protocol", 10)),
    TX_WALKIN: (("customer", 65), ("merchant", 25), ("protocol", 10)),
}

ROLE_CUSTOMER = "customer"
ROLE_COURIER = "courier"
ROLE_MERCHANT = "merchant"
ROLE_PROTOCOL = "protocol"
CLAIM_ROLES = (ROLE_CUSTOMER, ROLE_COURIER, ROLE_MERCHANT, ROLE_PROTOCOL)

USER_ROLES = ("merchant", "courier", "customer")

# Integrasi Delivery App eksternal per merchant (kode DB -> nama platform PODPAY).
INTEGRATION_PLATFORMS = ("GOFOOD", "GRABFOOD", "SHOPEEFOOD")
INTEGRATION_PLATFORM_NAMES = {
    "GOFOOD": "GoFood",
    "GRABFOOD": "GrabFood",
    "SHOPEEFOOD": "ShopeeFood",
}
PLATFORM_TO_INTEGRATION = {v: k for k, v in INTEGRATION_PLATFORM_NAMES.items()}

# Progressive Staking Tiers — tier ditentukan oleh saldo staking terkini.
# Setiap top-up menaikkan kuota harian otomatis sebesar QUOTA_MULTIPLIER x.
QUOTA_MULTIPLIER = DAILY_QUOTA_MULTIPLIER
MIN_TOPUP_IDR = 50_000
STAKING_TIERS = [
    {"level": 1, "name": "Starter", "min_staking_idr": 100_000,
     "label": "Tier 1 — Starter",
     "description": "Mulai dari Rp100rb · kuota dasar Rp300rb/hari."},
    {"level": 2, "name": "Growing", "min_staking_idr": 500_000,
     "label": "Tier 2 — Growing",
     "description": "Staking Rp500rb ke atas · kuota harian >= Rp1,5jt."},
    {"level": 3, "name": "Super", "min_staking_idr": 1_000_000,
     "label": "Tier 3 — Super",
     "description": "Staking Rp1jt+ · kuota harian >= Rp3jt."},
]

# Sistem Level Mitra Ramah UMKM (Gratis Rp0 — tanpa deposit awal):
# Kuota naik lewat verifikasi warung asli, riwayat transaksi jujur, dan
# poin POD hasil jualan toko sendiri (Earned POD Boost).
STARTER_BASE_QUOTA_IDR = 300_000
VERIFIED_STORE_BASE_QUOTA_IDR = 1_000_000
TRUSTED_STORE_BASE_QUOTA_IDR = 3_000_000
TRUSTED_MIN_CONFIRMED_TX = 50
TRUSTED_MIN_UNIQUE_CUSTOMERS = 20
TRUSTED_WINDOW_DAYS = 30
EARNED_POD_QUOTA_BONUS_IDR = 3_000  # +Rp3.000 kuota harian per 1 POD toko

PARTNER_LEVELS = [
    {
        "level": 1,
        "name": "Mitra Baru",
        "label": "Level 1 — Mitra Baru",
        "base_quota_idr": STARTER_BASE_QUOTA_IDR,
        "requirement": "Gratis (Rp0) langsung aktif saat mendaftar.",
        "description": "Kuota dasar Rp300rb/hari · tanpa deposit.",
    },
    {
        "level": 2,
        "name": "Warung Terverifikasi",
        "label": "Level 2 — Warung Terverifikasi",
        "base_quota_idr": VERIFIED_STORE_BASE_QUOTA_IDR,
        "requirement": "Gratis (Rp0) — isi alamat & link Google Maps / GoFood / GrabFood / ShopeeFood.",
        "description": "Kuota dasar Rp1jt/hari · tanpa deposit.",
    },
    {
        "level": 3,
        "name": "Warung Terpercaya",
        "label": "Level 3 — Warung Terpercaya",
        "base_quota_idr": TRUSTED_STORE_BASE_QUOTA_IDR,
        "requirement": "Gratis (Rp0) — minimal 50 transaksi sukses dari 20 pembeli unik dalam 30 hari.",
        "description": "Kuota dasar Rp3jt/hari · naik otomatis dari reputasi.",
    },
]


def partner_level_info(level: int) -> dict:
    for item in PARTNER_LEVELS:
        if item["level"] == level:
            return dict(item)
    return dict(PARTNER_LEVELS[0])


def tier_for_staking(saldo_staking_idr: int) -> dict:
    """Tier Mitra tertinggi yang terpenuhi saldo staking saat ini."""
    saldo = int(saldo_staking_idr or 0)
    current = {"level": 0, "name": "Belum Bertier", "min_staking_idr": 0,
               "label": "Belum Bertier", "description": "Staking di bawah Rp100.000."}
    for tier in STAKING_TIERS:
        if saldo >= tier["min_staking_idr"]:
            current = dict(tier)
    return current

MIN_AMOUNT_IDR = 10_000
IDR_PER_POD = 1_000
# Nilai Acuan Voucher PODPAY yang ditampilkan di ticker halaman depan.
POD_REFERENCE_IDR = IDR_PER_POD  # 1 POD = Rp1.000
HALVING_INTERVAL = 100  # blok; tiap interval total mint dasar separuhnya
MAX_SUPPLY_POD = 100_000_000  # Hard cap suplai terprogram (0% alokasi pendiri)
MAX_PIN_ATTEMPTS = 5  # Maksimal percobaan PIN salah sebelum blokir

WALKIN_TTL_SECONDS = 1800       # Dynamic Counter PIN berlaku 30 menit (waktu masak/WA)
APP_HANDSHAKE_TTL_SECONDS = 3600  # konfirmasi aplikasi: 60 menit

STATUS_AWAITING = "AWAITING_HANDSHAKE"
STATUS_CONFIRMATION_RESERVED = "CONFIRMATION_RESERVED"
STATUS_CONFIRMED = "CONFIRMED_MINTED"
STATUS_EXPIRED = "EXPIRED"
HANDSHAKE_STATUSES = (STATUS_AWAITING, STATUS_CONFIRMATION_RESERVED, STATUS_CONFIRMED, STATUS_EXPIRED)

UNLOCK_TX_THRESHOLD = {ROLE_CUSTOMER: 5, ROLE_COURIER: 10}
UNLOCK_SPEND_THRESHOLD_IDR = 100_000  # khusus Konsumen (Dual Milestone)
UNLOCK_DAYS = 30

UNLOCK_REQUIREMENT_TEXT = {
    ROLE_CUSTOMER: "Dual Milestone: 5x transaksi DAN total belanja >= Rp100.000 ATAU 30 hari sejak PoD diterbitkan",
    ROLE_COURIER: "10x pengantaran ATAU 30 hari sejak PoD diterbitkan",
    ROLE_MERCHANT: "Token operasional toko — terkunci mengikuti kebijakan protokol",
    ROLE_PROTOCOL: "Token protokol — terkunci mengikuti kebijakan protokol",
}

# Referral anti-inflasi: 2% dari total mint transaksi, dipotong dari porsi
# Kas Protokol saat order CONFIRMED_MINTED. Tidak ada token saat pendaftaran.
REFERRAL_BONUS_PERCENT = 2
REFERRAL_STATUS_LOCKED = "LOCKED"
REFERRAL_STATUS_UNLOCKED = "UNLOCKED"


# ---------------------------------------------------------------------------
# Error domain
# ---------------------------------------------------------------------------
class PodError(Exception):
    """Basis semua error PODPAY."""


class ValidationError(PodError, ValueError):
    pass


class DuplicatePoDError(PodError):
    """Kombinasi platform+order_id+PIN (atau pod_hash) sudah pernah dibuat."""


class QuotaExceededError(PodError):
    """Sisa kuota staking harian merchant tidak mencukupi nominal order."""


class MerchantNotFoundError(PodError):
    pass


class UserNotFoundError(PodError):
    pass


class UsernameTakenError(ValidationError):
    """Username/No.HP pada pendaftaran sudah dipakai akun lain."""


class PlatformNotActiveError(ValidationError):
    """Transaksi aplikasi dari platform yang belum diaktifkan merchant ini."""


class CourierIntegrationInactiveError(ValidationError):
    """Kurir mengklaim tiket aplikasi driver yang belum ia aktifkan."""


class ClaimNotFoundError(PodError):
    pass


class AlreadyClaimedError(PodError):
    pass


class PinLockedError(PodError):
    """Dikeluarkan setelah MAX_PIN_ATTEMPTS percobaan PIN salah; blokir PIN berikutnya."""


class SupplyCapError(PodError):
    """Dikeluarkan saat reservasi suplai akan melewati MAX_SUPPLY_POD."""


class HandshakeExpiredError(PodError):
    """Handshake melewati expires_at — blok EXPIRED/orphaned, token tak ter-mint."""


# ---------------------------------------------------------------------------
# Normalisasi & fungsi murni
# ---------------------------------------------------------------------------
def normalize_platform(raw: str) -> str:
    if raw is None:
        raise ValidationError("Platform wajib diisi (GoFood/GrabFood/ShopeeFood).")
    key = re.sub(r"[^a-z0-9]", "", str(raw).strip().lower())
    try:
        return PLATFORM_ALIASES[key]
    except KeyError:
        raise ValidationError(
            f"Platform '{raw}' tidak dikenal. Pilihan: {', '.join(PLATFORMS)}."
        ) from None


def normalize_tx_mode(raw: str | None) -> str:
    if raw is None or str(raw).strip() == "":
        return TX_DELIVERY  # default kompatibel: mode delivery aplikasi
    key = re.sub(r"[^a-z0-9]", "", str(raw).strip().lower())
    try:
        return TX_MODE_ALIASES[key]
    except KeyError:
        raise ValidationError(
            f"Mode transaksi '{raw}' tidak dikenal. Pilihan: {', '.join(TX_MODES)}."
        ) from None


def clean_order_id(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        raise ValidationError("Order ID wajib diisi.")
    if len(value) > 64:
        raise ValidationError("Order ID terlalu panjang (maks. 64 karakter).")
    return value


def clean_pickup_pin(raw: str) -> str:
    value = str(raw or "").strip()
    if not (4 <= len(value) <= 12):
        raise ValidationError("PIN pickup harus 4-12 karakter.")
    if not re.fullmatch(r"[A-Za-z0-9]+", value):
        raise ValidationError("PIN pickup hanya boleh huruf/angka.")
    return value


def parse_amount_idr(raw) -> int:
    if isinstance(raw, bool):
        raise ValidationError("Nominal Rp harus bilangan bulat positif.")
    try:
        amount = int(raw)
    except (TypeError, ValueError):
        raise ValidationError("Nominal Rp harus bilangan bulat (contoh: 50000).") from None
    if amount <= 0:
        raise ValidationError("Nominal Rp harus lebih besar dari 0.")
    return amount


def clean_amount_idr(raw) -> int:
    """Nominal untuk transaksi baru: wajib >= Rp10.000."""
    amount = parse_amount_idr(raw)
    if amount < MIN_AMOUNT_IDR:
        raise ValidationError(
            f"Nominal Rp{amount:,} di bawah minimum transaksi valid Rp10.000 "
            f"(minimum {MIN_AMOUNT_IDR})."
        )
    return amount


def compute_pod_hash(platform: str, order_id: str, pickup_pin: str) -> str:
    """Formula hash Fase 1 (hash_version=1, hanya untuk verifikasi blok lama)."""
    canonical = f"{normalize_platform(platform)}|{clean_order_id(order_id)}|{clean_pickup_pin(pickup_pin)}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_unified_hash(
    *, prev_hash: str, tx_mode: str, platform: str, order_id: str,
    pickup_pin: str, amount_idr: int, merchant_id: int, created_at: str,
) -> str:
    """Unified Chained SHA-256 (hash_version=2, canonical JSON)."""
    payload = {
        "prev_hash": prev_hash,
        "tx_mode": normalize_tx_mode(tx_mode),
        "platform": platform,
        "order_id": order_id,
        "pickup_pin": pickup_pin,
        "amount_idr": int(amount_idr),
        "merchant_id": int(merchant_id),
        "created_at": created_at,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_unified_hash_legacy_pipe(
    *, prev_hash: str, tx_mode: str, platform: str, order_id: str,
    pickup_pin: str, amount_idr: int, merchant_id: int, created_at: str,
) -> str:
    """Format v2 lama (pipe) untuk verifikasi blok yang sudah terlanjur ada."""
    canonical = (
        f"{prev_hash}|{normalize_tx_mode(tx_mode)}|{platform}|{order_id}|"
        f"{pickup_pin}|{int(amount_idr)}|{int(merchant_id)}|{created_at}"
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def total_minted_so_far(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(c.token_amount), 0) AS total
        FROM claims c
        JOIN pod_orders o ON o.id = c.pod_order_id
        WHERE o.handshake_status = ?
        """,
        (STATUS_CONFIRMED,),
    ).fetchone()
    return int(row["total"] or 0)


def total_allocated_supply(conn: sqlite3.Connection) -> int:
    """Total alokasi suplai (reserved + minted) dari supply_ledger.
    Digunakan untuk validasi hard cap dan konsistensi buku besar."""
    ledger = _get_supply_ledger(conn)
    return ledger["reserved_supply"] + ledger["minted_supply"]


def _get_supply_ledger(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT available_supply, reserved_supply, minted_supply FROM supply_ledger WHERE id = 1"
    ).fetchone()
    if row is None:
        raise PodError("Supply ledger belum diinisialisasi.")
    return {
        "available_supply": int(row["available_supply"]),
        "reserved_supply": int(row["reserved_supply"]),
        "minted_supply": int(row["minted_supply"]),
    }


def reserve_supply(conn: sqlite3.Connection, amount: int) -> None:
    """Alihkan jumlah token dari available_supply ke reserved_supply secara atomik.
    Dipanggil dalam transaksi BEGIN IMMEDIATE saat create_pod()."""
    if amount <= 0:
        return
    ledger = _get_supply_ledger(conn)
    if ledger["available_supply"] < amount:
        raise PodError(
            f"Sisa available_supply ({ledger['available_supply']:,}) tidak mencukupi "
            f"untuk reservasi {amount:,} POD (hard cap tercapai)."
        )
    conn.execute(
        """
        UPDATE supply_ledger
        SET available_supply = available_supply - ?,
            reserved_supply  = reserved_supply + ?,
            updated_at = ?
        WHERE id = 1
        """,
        (amount, amount, utcnow_iso()),
    )


def release_reserved_supply(conn: sqlite3.Connection, amount: int) -> None:
    """Kembalikan reserved_supply ke available_supply (saat order EXPIRED).

    Jumlah yang dikreditkan dibatasi oleh saldo reserved yang benar-benar ada
    (``MIN(amount, reserved_supply)``) sehingga invariant
    ``available + reserved + minted == MAX_SUPPLY_POD`` tidak pernah rusak dan
    tidak pernah menciptakan suplai baru dari order lama yang reservasinya tidak
    tercatat di ledger (mis. DB hasil migrasi lintas versi).
    """
    if amount <= 0:
        return
    conn.execute(
        """
        UPDATE supply_ledger
        SET reserved_supply = reserved_supply - MIN(?, reserved_supply),
            available_supply = available_supply + MIN(?, reserved_supply),
            updated_at = ?
        WHERE id = 1
        """,
        (amount, amount, utcnow_iso()),
    )


def finalize_reserved_supply(conn: sqlite3.Connection, amount: int) -> None:
    """Alihkan reserved_supply ke minted_supply (saat order CONFIRMED_MINTED).

    Seperti :func:`release_reserved_supply`, perpindahan dibatasi oleh saldo
    reserved aktual agar invariant hard cap tetap terjaga pada data migrasi.
    """
    if amount <= 0:
        return
    conn.execute(
        """
        UPDATE supply_ledger
        SET reserved_supply = reserved_supply - MIN(?, reserved_supply),
            minted_supply = minted_supply + MIN(?, reserved_supply),
            updated_at = ?
        WHERE id = 1
        """,
        (amount, amount, utcnow_iso()),
    )


def mint_total(amount_idr: int, block_number: int = 1, minted_so_far: int = 0) -> int:
    """POD dasar untuk nominal di blok ke-n, dengan halving otomatis + hard cap.

    * 0 pre-mine, dan berkurang separuh tiap ``HALVING_INTERVAL`` blok.
    * Hard cap: total suplai ter-mint tidak boleh melewati MAX_SUPPLY_POD.
    * Jika hasil halving menyentuh 0 atau cap sudah tercapai, hasil 0 POD.
    """
    base = int(parse_amount_idr(amount_idr)) // IDR_PER_POD
    if base <= 0:
        return 0
    halvings = max(0, (int(block_number) - 1) // HALVING_INTERVAL)
    amount = base // (2 ** halvings)
    if amount <= 0:
        return 0
    remaining = MAX_SUPPLY_POD - max(0, int(minted_so_far))
    if remaining <= 0:
        return 0
    return min(amount, remaining)


def compute_split(
    amount_idr: int,
    tx_mode: str = TX_DELIVERY,
    block_number: int = 1,
    minted_so_far: int = 0,
    delivery_fee_idr: int = 0,
) -> dict[str, int]:
    """Pembagian Dynamic Mint Split (+ POD Ongkir Jarak 80/20 untuk mode Kurir).

    * POD dari Harga Makanan (``amount_idr``): dibagi sesuai ``SPLIT_RATIOS``
      (4-Way 50/30/15/5 untuk Kurir, atau 3-Way 65/25/10 untuk Walk-in/Pickup).
    * POD dari Ongkir Jarak (``delivery_fee_idr > 0`` pada mode ``TX_DELIVERY``):
      dibatasi maksimal ``DELIVERY_FEE_POD_CAP_IDR`` (Rp20.000 / ~10 km anti-tuyul),
      tetap mengikuti Halving & Hard Cap 100 juta POD, lalu dibagi **80% Kurir**
      dan **20% Konsumen** (sisa pembulatan ke Konsumen).
    """
    mode = normalize_tx_mode(tx_mode)
    total = mint_total(amount_idr, block_number, minted_so_far=minted_so_far)
    split: dict[str, int] = {}
    allocated = 0
    for role, pct in SPLIT_RATIOS[mode]:
        share = (total * pct) // 100
        split[role] = share
        allocated += share
    if total > 0:
        split[ROLE_CUSTOMER] += total - allocated  # sisa rounding ke Konsumen

    # Tambahan POD Ongkir Jarak (khusus pengiriman kurir)
    fee_raw = max(0, int(delivery_fee_idr or 0))
    if mode == TX_DELIVERY and fee_raw > 0:
        capped_fee = min(fee_raw, DELIVERY_FEE_POD_CAP_IDR)
        fee_pod = mint_total(
            capped_fee,
            block_number,
            minted_so_far=max(0, int(minted_so_far)) + total,
        )
        if fee_pod > 0:
            courier_bonus = (fee_pod * DELIVERY_FEE_COURIER_PCT) // 100
            customer_bonus = fee_pod - courier_bonus
            split[ROLE_COURIER] = split.get(ROLE_COURIER, 0) + courier_bonus
            split[ROLE_CUSTOMER] = split.get(ROLE_CUSTOMER, 0) + customer_bonus
    return split


def reward_amounts(amount_idr: int, tx_mode: str = TX_DELIVERY, block_number: int = 1) -> tuple[int, int]:
    """Kompatibilitas lama: (token Pembeli, token Kurir) dari split."""
    split = compute_split(amount_idr, tx_mode, block_number)
    return split.get(ROLE_CUSTOMER, 0), split.get(ROLE_COURIER, 0)


def unlock_requirement_text(role: str) -> str:
    return UNLOCK_REQUIREMENT_TEXT[role]


def is_unlock_eligible(
    role: str, *, tx_count: int = 0, total_spend_idr: int = 0, days_since_issue: int = 0,
) -> bool:
    """Dual Milestone Unlock (fungsi murni)."""
    if role == ROLE_CUSTOMER:
        milestone = (
            tx_count >= UNLOCK_TX_THRESHOLD[ROLE_CUSTOMER]
            and total_spend_idr >= UNLOCK_SPEND_THRESHOLD_IDR
        )
        return milestone or days_since_issue >= UNLOCK_DAYS
    if role == ROLE_COURIER:
        return tx_count >= UNLOCK_TX_THRESHOLD[ROLE_COURIER] or days_since_issue >= UNLOCK_DAYS
    if role in (ROLE_MERCHANT, ROLE_PROTOCOL):
        return False  # token operasional/protokol: kebijakan terpisah
    raise ValidationError(f"Role tidak dikenal: {role!r}")


def evaluate_unlock(
    role: str, tx_count: int = 0, days_since_issue: int = 0, total_spend_idr: int = 0,
) -> bool:
    """Alias kompatibel untuk is_unlock_eligible."""
    return is_unlock_eligible(
        role, tx_count=tx_count, total_spend_idr=total_spend_idr,
        days_since_issue=days_since_issue,
    )


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _now(now: datetime | None) -> datetime:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def evaluate_unlock_for_claim(claim: dict, user: dict | None = None, now: datetime | None = None) -> bool:
    days = (_now(now) - _parse_iso(claim["created_at"])).days
    return is_unlock_eligible(
        claim["role"],
        tx_count=(user or {}).get("tx_count", 0),
        total_spend_idr=(user or {}).get("total_spend_idr", 0),
        days_since_issue=max(0, days),
    )


def unlock_progress(user: dict, role: str, claim_created_at: str, now: datetime | None = None) -> dict:
    """Data bar progres Dual Milestone untuk satu user+claim."""
    tx_count = int(user.get("tx_count", 0))
    spend = int(user.get("total_spend_idr", 0))
    tx_target = UNLOCK_TX_THRESHOLD.get(role, 0)
    spend_target = UNLOCK_SPEND_THRESHOLD_IDR if role == ROLE_CUSTOMER else 0
    days = max(0, (_now(now) - _parse_iso(claim_created_at)).days)
    eligible = is_unlock_eligible(
        role, tx_count=tx_count, total_spend_idr=spend, days_since_issue=days
    )
    def pct(value: int, target: int) -> float:
        return 100.0 if target <= 0 else min(100.0, round(100.0 * value / target, 1))
    return {
        "role": role,
        "tx_count": tx_count, "tx_target": tx_target, "tx_percent": pct(tx_count, tx_target),
        "total_spend_idr": spend, "spend_target": spend_target,
        "spend_percent": pct(spend, spend_target),
        "days_since_issue": days, "days_target": UNLOCK_DAYS,
        "days_percent": pct(days, UNLOCK_DAYS),
        "eligible": eligible,
    }


MAX_PIN_ATTEMPTS = 5


def generate_claim_code(role: str) -> str:
    # 128-bit entropy (16 bytes) untuk menutup brute-force claim code.
    prefix = "POD-CUST-" if role == ROLE_CUSTOMER else "POD-COUR-"
    return prefix + secrets.token_hex(16).upper()


def generate_dynamic_pin() -> str:
    """Dynamic Counter PIN 4-digit acak (00xx–99xx, selalu 4 karakter)."""
    return f"{secrets.randbelow(10_000):04d}"


def generate_walkin_order_id(now: datetime | None = None) -> str:
    stamp = _now(now).strftime("%Y%m%d")
    return f"WALKIN-{stamp}-{secrets.token_hex(3).upper()}"


# ---------------------------------------------------------------------------
# Helper DB
# ---------------------------------------------------------------------------
def _merchant_reputation_stats(
    conn: sqlite3.Connection, merchant_id: int, user_id: int | None,
) -> dict:
    """Hitung statistik reputasi 30 hari & Poin POD hasil jualan toko."""
    cutoff = _iso(_now(None) - timedelta(days=TRUSTED_WINDOW_DAYS))
    rep_row = conn.execute(
        """
        SELECT COUNT(*) AS tx_cnt,
               COUNT(DISTINCT customer_user_id) AS cust_cnt
        FROM pod_orders
        WHERE merchant_id = ?
          AND handshake_status = 'CONFIRMED_MINTED'
          AND COALESCE(confirmed_at, created_at) >= ?
        """,
        (int(merchant_id), cutoff),
    ).fetchone()
    confirmed_tx_30d = int(rep_row["tx_cnt"] or 0) if rep_row else 0
    unique_customers_30d = int(rep_row["cust_cnt"] or 0) if rep_row else 0

    pod_row = conn.execute(
        """
        SELECT COALESCE(SUM(c.token_amount), 0) AS total_pod
        FROM claims c
        JOIN pod_orders o ON o.id = c.pod_order_id
        WHERE o.merchant_id = ?
          AND o.handshake_status = 'CONFIRMED_MINTED'
          AND c.role = 'merchant'
        """,
        (int(merchant_id),),
    ).fetchone()
    earned_tx_pod = int(pod_row["total_pod"] or 0) if pod_row else 0

    earned_ref_pod = 0
    if user_id is not None:
        ref_row = conn.execute(
            "SELECT COALESCE(SUM(token_amount), 0) AS ref_pod FROM referral_rewards WHERE referrer_user_id = ?",
            (int(user_id),),
        ).fetchone()
        earned_ref_pod = int(ref_row["ref_pod"] or 0) if ref_row else 0

    earned_pod = earned_tx_pod + earned_ref_pod
    earned_bonus_idr = earned_pod * EARNED_POD_QUOTA_BONUS_IDR
    return {
        "confirmed_tx_30d": confirmed_tx_30d,
        "unique_customers_30d": unique_customers_30d,
        "tx_target": TRUSTED_MIN_CONFIRMED_TX,
        "customers_target": TRUSTED_MIN_UNIQUE_CUSTOMERS,
        "earned_pod": earned_pod,
        "earned_pod_quota_bonus_idr": earned_bonus_idr,
    }


def _merchant_dict(row: sqlite3.Row, reputation: dict | None = None) -> dict:
    data = dict(row)
    store_verified = bool(data.get("store_verified"))
    data["store_verified"] = store_verified
    data["store_address"] = data.get("store_address") or ""
    data["store_profile_link"] = data.get("store_profile_link") or ""

    rep = dict(reputation or {
        "confirmed_tx_30d": 0,
        "unique_customers_30d": 0,
        "tx_target": TRUSTED_MIN_CONFIRMED_TX,
        "customers_target": TRUSTED_MIN_UNIQUE_CUSTOMERS,
        "earned_pod": 0,
        "earned_pod_quota_bonus_idr": 0,
    })

    if (
        rep["confirmed_tx_30d"] >= TRUSTED_MIN_CONFIRMED_TX
        and rep["unique_customers_30d"] >= TRUSTED_MIN_UNIQUE_CUSTOMERS
    ):
        lvl = 3
    elif store_verified:
        lvl = 2
    else:
        lvl = 1

    partner_level = partner_level_info(lvl)
    reputation_base = partner_level["base_quota_idr"]
    base_quota = int(data.get("kuota_harian_idr") or 0)
    deposit_bonus = int(data.get("verified_deposit_staking_idr") or 0) * DAILY_QUOTA_MULTIPLIER
    earned_bonus = int(rep.get("earned_pod_quota_bonus_idr") or 0)
    effective_quota = max(base_quota, reputation_base + deposit_bonus) + earned_bonus

    rep["reputation_base_quota_idr"] = reputation_base
    data["partner_level"] = partner_level
    data["reputation"] = rep
    data["effective_kuota_harian_idr"] = effective_quota
    data["sisa_kuota_harian_idr"] = max(0, effective_quota - int(data["kuota_terpakai_idr"]))
    data["persen_terpakai"] = (
        round(min(100.0, 100.0 * data["kuota_terpakai_idr"] / effective_quota), 2)
        if effective_quota > 0 else 0.0
    )
    data["staking_tier"] = tier_for_staking(data["saldo_staking_idr"])
    return data


def _ensure_daily_quota(conn: sqlite3.Connection, merchant_id: int) -> dict:
    row = conn.execute("SELECT * FROM merchants WHERE id = ?", (merchant_id,)).fetchone()
    if row is None:
        raise MerchantNotFoundError(f"Merchant id={merchant_id} tidak ditemukan.")
    today = today_wib()
    if row["kuota_date"] != today:
        conn.execute(
            "UPDATE merchants SET kuota_terpakai_idr = 0, kuota_date = ? WHERE id = ?",
            (today, merchant_id),
        )
        row = conn.execute("SELECT * FROM merchants WHERE id = ?", (merchant_id,)).fetchone()
    rep = _merchant_reputation_stats(conn, int(merchant_id), row["user_id"])
    return _merchant_dict(row, reputation=rep)


CONFIRMATION_RESERVED_TIMEOUT_SECONDS = 120


def _recover_stale_reserved(conn: sqlite3.Connection, now_dt: datetime) -> list[int]:
    """Pulihkan order yang terjebak di CONFIRMATION_RESERVED akibat crash/timeout RPC > 120 detik."""
    cutoff = _iso(now_dt - timedelta(seconds=CONFIRMATION_RESERVED_TIMEOUT_SECONDS))
    stale_rows = conn.execute(
        """
        SELECT o.id
        FROM pod_orders o
        LEFT JOIN solana_outbox ob ON ob.pod_order_id = o.id
        WHERE o.handshake_status = 'CONFIRMATION_RESERVED'
          AND (
              (ob.id IS NOT NULL AND ob.outbox_status = 'OUTBOX_PENDING' AND ob.created_at <= ?)
              OR (ob.id IS NULL AND o.created_at <= ?)
          )
        """,
        (cutoff, cutoff),
    ).fetchall()
    recovered: list[int] = []
    for r in stale_rows:
        oid = int(r["id"])
        changed = conn.execute(
            """
            UPDATE pod_orders
            SET handshake_status = 'AWAITING_HANDSHAKE',
                chain_sync_status = NULL
            WHERE id = ? AND handshake_status = 'CONFIRMATION_RESERVED'
            """,
            (oid,),
        ).rowcount
        if changed == 1:
            conn.execute(
                "DELETE FROM solana_outbox WHERE pod_order_id = ? AND outbox_status = 'OUTBOX_PENDING'",
                (oid,),
            )
            recovered.append(oid)
    return recovered


def _expire_order_row(conn: sqlite3.Connection, order: sqlite3.Row, now_dt: datetime) -> bool:
    """Transisi atomik satu order AWAITING → EXPIRED + lepas reservasi kuota & suplai. Idempoten."""
    if order["handshake_status"] != STATUS_AWAITING:
        return False
    if not order["expires_at"] or _parse_iso(order["expires_at"]) > now_dt:
        return False
    changed = conn.execute(
        """
        UPDATE pod_orders
        SET handshake_status = 'EXPIRED'
        WHERE id = ? AND handshake_status = 'AWAITING_HANDSHAKE'
          AND expires_at IS NOT NULL AND expires_at <= ?
        """,
        (order["id"], _iso(now_dt)),
    ).rowcount
    if changed != 1:
        return False
    # Reservasi kuota hanya dilepas bila masih dalam periode kuota yang sama;
    # bila hari sudah berganti, kuota terpakai sudah ter-reset sendiri.
    conn.execute(
        """
        UPDATE merchants
        SET kuota_terpakai_idr = MAX(0, kuota_terpakai_idr - ?)
        WHERE id = ? AND kuota_date = ?
        """,
        (order["amount_idr"], order["merchant_id"], today_wib()),
    )
    # Lepas reserved_supply kembali ke available_supply (hard cap tidak ter-persist).
    order_mint_total = conn.execute(
        "SELECT COALESCE(SUM(token_amount), 0) FROM claims WHERE pod_order_id = ?",
        (order["id"],),
    ).fetchone()[0]
    release_reserved_supply(conn, int(order_mint_total))
    return True


def _sweep_expired(conn: sqlite3.Connection, now_dt: datetime) -> list[int]:
    """Sapu stale CONFIRMATION_RESERVED dan order AWAITING_HANDSHAKE kedaluwarsa secara atomik."""
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        _recover_stale_reserved(conn, now_dt)
        rows = conn.execute(
            "SELECT * FROM pod_orders WHERE handshake_status = 'AWAITING_HANDSHAKE' "
            "AND expires_at IS NOT NULL AND expires_at <= ?",
            (_iso(now_dt),),
        ).fetchall()
        expired = []
        for row in rows:
            if _expire_order_row(conn, row, now_dt):
                expired.append(row["id"])
        if own_tx:
            conn.execute("COMMIT")
        return expired
    except Exception:
        if own_tx:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        raise


def expire_stale_orders(db_path: str | Path, now: datetime | None = None) -> list[int]:
    """Sapu semua handshake kedaluwarsa. Mengembalikan id yang baru EXPIRED."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        return _sweep_expired(conn, _now(now))
    finally:
        conn.close()


def _refresh_unlocks(conn: sqlite3.Connection, user_id: int, now_dt: datetime) -> None:
    """Buka (persist) claim & referral_rewards LOCKED milik user yang kini memenuhi milestone / 30 hari."""
    user_row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user_row is None:
        return
    user = dict(user_row)
    rows = conn.execute(
        "SELECT * FROM claims WHERE user_id = ? AND status = 'locked'", (user_id,)
    ).fetchall()
    for claim in rows:
        claim_dict = dict(claim)
        if evaluate_unlock_for_claim(claim_dict, user, now_dt):
            conn.execute("UPDATE claims SET status = 'unlocked' WHERE id = ?", (claim_dict["id"],))
    # Unlock referral_rewards milik referrer jika sudah eligible milestone atau >= UNLOCK_DAYS hari.
    ref_rows = conn.execute(
        "SELECT id, created_at FROM referral_rewards WHERE referrer_user_id = ? AND status = 'LOCKED'",
        (user_id,),
    ).fetchall()
    if ref_rows:
        user_eligible = is_unlock_eligible(
            user.get("role", ""),
            tx_count=int(user.get("tx_count", 0)),
            total_spend_idr=int(user.get("total_spend_idr", 0)),
        )
        for rr in ref_rows:
            days = (now_dt - _parse_iso(rr["created_at"])).total_seconds() / 86400.0
            if user_eligible or days >= UNLOCK_DAYS:
                conn.execute(
                    "UPDATE referral_rewards SET status = 'UNLOCKED' WHERE id = ?",
                    (rr["id"],),
                )


def get_merchant(db_path: str | Path, merchant_id: int = 1) -> dict:
    init_db(db_path)
    conn = connect(db_path)
    try:
        _sweep_expired(conn, _now(None))
        return _ensure_daily_quota(conn, merchant_id)
    finally:
        conn.close()


def _user_dict(row: sqlite3.Row) -> dict:
    return dict(row)


# Kolom yang tidak boleh pernah keluar lewat respons API/template publik.
# password_hash dan recovery_code_hash adalah rahasia autentikasi.
_PUBLIC_USER_EXCLUDE = frozenset({"password_hash", "recovery_code_hash"})


def public_user(user: dict | None) -> dict | None:
    """Salinan aman objek user tanpa kolom rahasia (password_hash)."""
    if user is None:
        return None
    return {k: v for k, v in dict(user).items() if k not in _PUBLIC_USER_EXCLUDE}


_MINIMAL_PUBLIC_USER_FIELDS = ("id", "name", "handle", "role", "tx_count", "created_at")


def public_user_minimal(user: dict | None) -> dict | None:
    """DTO minimal non-PII untuk endpoint publik (tanpa WA, alamat, GPS, payout, wallet)."""
    if user is None:
        return None
    d = dict(user)
    return {k: d.get(k) for k in _MINIMAL_PUBLIC_USER_FIELDS if k in d}


def list_users(db_path: str | Path, role: str | None = None) -> list[dict]:
    init_db(db_path)
    conn = connect(db_path)
    try:
        if role:
            rows = conn.execute(
                "SELECT * FROM users WHERE role = ? ORDER BY id", (role,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        return [public_user(_user_dict(r)) for r in rows]
    finally:
        conn.close()


def get_user(db_path: str | Path, user_id: int) -> dict:
    init_db(db_path)
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if row is None:
            raise UserNotFoundError(f"User id={user_id} tidak ditemukan.")
        return public_user(_user_dict(row))
    finally:
        conn.close()


def get_user_by_handle(db_path: str | Path, handle: str) -> dict:
    init_db(db_path)
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE handle = ?", (normalize_handle(handle),)
        ).fetchone()
        if row is None:
            raise UserNotFoundError(f"Akun @{handle} tidak ditemukan.")
        return public_user(_user_dict(row))
    finally:
        conn.close()


def normalize_handle(raw: str) -> str:
    """Username/No.HP pendaftaran -> handle unik lowercase.

    * Nomor HP (didominasi digit, >=9 digit) -> digit saja (mis. 081234567890).
    * Selain itu username dibersihkan ke [a-z0-9_.-], 3–30 karakter,
      selalu diawali huruf/angka.
    """
    value = str(raw or "").strip()
    if value.startswith("@"):
        value = value[1:].strip()
    if not value:
        raise ValidationError("Username/No. HP wajib diisi.")
    digits = re.sub(r"[^0-9]", "", value)
    phone_like = bool(re.fullmatch(r"\+?[0-9][0-9\s\-()]*", value)) and len(digits) >= 9
    if phone_like:
        return digits
    handle = re.sub(r"[^a-z0-9_.\-]", "_", value.lower())
    handle = re.sub(r"_+", "_", handle).strip("._-")
    if not (3 <= len(handle) <= 30):
        raise ValidationError("Username harus 3-30 karakter (tanpa spasi).")
    if handle[0].isdigit():
        handle = "u_" + handle
    return handle


def normalize_user_role(raw: str | None) -> str:
    key = re.sub(r"[^a-z]", "", str(raw or "").strip().lower())
    aliases = {
        "merchant": ROLE_MERCHANT, "toko": ROLE_MERCHANT,
        "courier": ROLE_COURIER, "kurir": ROLE_COURIER,
        "customer": ROLE_CUSTOMER, "konsumen": ROLE_CUSTOMER,
    }
    try:
        return aliases[key]
    except KeyError:
        raise ValidationError(
            f"Peran '{raw}' tidak dikenal. Pilihan: Merchant/Courier/Customer."
        ) from None


# Katalog penukaran voucher/menu gratis (tampil di Ruang Kerja Konsumen).
# MVP bersifat katalog informasi: syaratnya saldo POD *unlocked* pengguna.
VOUCHER_CATALOG = [
    {"code": "ES-TEH-GRATIS", "name": "Es Teh Gratis", "cost_pod": 10,
     "description": "1 gelas es teh di merchant PODPAY mana pun."},
    {"code": "DISKON-10K", "name": "Diskon Rp10.000", "cost_pod": 25,
     "description": "Potongan Rp10.000 untuk pembelian berikutnya."},
    {"code": "MENU-GRATIS-1", "name": "1 Menu Gratis", "cost_pod": 50,
     "description": "1 menu gratis maks. Rp25.000 di merchant peserta."},
    {"code": "GRATIS-ONGKIR", "name": "Gratis Ongkir Delivery", "cost_pod": 75,
     "description": "Bebas ongkos kirim untuk 1 order DELIVERY_APP."},
]


def _unique_wallet(conn: sqlite3.Connection) -> str:
    try:
        from solders.keypair import Keypair
    except Exception:  # pragma: no cover
        Keypair = None  # type: ignore
    for _ in range(10):
        wallet = str(Keypair().pubkey()) if Keypair else f"PODPAY{secrets.token_hex(16)}"
        clash = conn.execute(
            "SELECT id FROM users WHERE wallet_devnet = ?", (wallet,)
        ).fetchone()
        if clash is None:
            return wallet
    raise PodError("Gagal membuat wallet Devnet unik.")  # pragma: no cover


def normalize_referral_code(value: str | None) -> str | None:
    """Normalisasi kode referral (handle pengajak). Kosong -> None."""
    raw = str(value or "").strip()
    if not raw:
        return None
    code = normalize_handle(raw)
    return code or None


# ---------------------------------------------------------------------------
# Password / PIN akun (PBKDF2-HMAC-SHA256)
# ---------------------------------------------------------------------------
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt, 200_000)
    return f"pbkdf2_sha256$200000${_b64e(salt)}${_b64e(dk)}"


def verify_password(password: str, encoded: str | None) -> bool:
    if not encoded or not str(password):
        return False
    try:
        algo, iters_s, salt_b64, dk_b64 = str(encoded).split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iters_s)
        salt = _b64d(salt_b64)
        expected = _b64d(dk_b64)
        got = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt, iters)
        return secrets.compare_digest(got, expected)
    except Exception:
        return False


def validate_password(password: str | None) -> str:
    pw = str(password or "")
    if len(pw) < 6:
        raise ValidationError("Password/PIN minimal 6 karakter.")
    if len(pw) > 128:
        raise ValidationError("Password/PIN terlalu panjang (maks. 128 karakter).")
    return pw


_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 32 chars (tanpa 0/O/1/I)


def generate_recovery_code() -> str:
    """Kode pemulihan 60-bit ramah manusia: POD-XXXX-XXXX-XXXX."""
    raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(12))
    return f"POD-{raw[:4]}-{raw[4:8]}-{raw[8:12]}"


def normalize_recovery_code(raw: str | None) -> str:
    """Normalisasi input kode pemulihan (tahan spasi/huruf kecil/tanpa strip)."""
    cleaned = re.sub(r"[^A-Za-z0-9]", "", str(raw or "").strip().upper())
    if cleaned.startswith("POD") and len(cleaned) == 15:
        body = cleaned[3:]
    elif len(cleaned) == 12:
        body = cleaned
    else:
        raise ValidationError(
            "Format Kode Pemulihan tidak valid. Contoh: POD-7K9M-2X4Q-8R3P."
        )
    return f"POD-{body[:4]}-{body[4:8]}-{body[8:12]}"


def hash_recovery_code(code: str) -> str:
    """Hash salted SHA-256 untuk kode pemulihan ber-entropi tinggi (60-bit)."""
    norm = normalize_recovery_code(code)
    salt = secrets.token_bytes(16)
    digest = hashlib.sha256(salt + norm.encode("utf-8")).digest()
    return (
        "sha256_salted$"
        + base64.urlsafe_b64encode(salt).decode("ascii").rstrip("=")
        + "$"
        + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    )


def verify_recovery_code(raw_code: str | None, stored_hash: str | None) -> bool:
    """Verifikasi kode pemulihan dalam waktu konstan."""
    if not raw_code or not stored_hash or not str(stored_hash).startswith("sha256_salted$"):
        return False
    try:
        norm = normalize_recovery_code(raw_code)
        _, salt_b64, digest_b64 = str(stored_hash).split("$", 2)
        salt = base64.urlsafe_b64decode(salt_b64 + "=" * (-len(salt_b64) % 4))
        expected = base64.urlsafe_b64decode(digest_b64 + "=" * (-len(digest_b64) % 4))
        actual = hashlib.sha256(salt + norm.encode("utf-8")).digest()
        return secrets.compare_digest(actual, expected)
    except Exception:
        return False


def reset_password_with_recovery_code(
    db_path: str | Path,
    *,
    handle: str,
    recovery_code: str,
    new_password: str,
) -> dict:
    """Reset password/PIN memakai Kode Pemulihan; kode otomatis dirotasi setelah dipakai."""
    init_db(db_path)
    norm_handle = normalize_handle(handle)
    norm_code = normalize_recovery_code(recovery_code)
    new_pw = validate_password(new_password)
    new_pw_hash = hash_password(new_pw)
    rotated_code = generate_recovery_code()
    rotated_hash = hash_recovery_code(rotated_code)

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM users WHERE handle = ?", (norm_handle,)
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            raise UserNotFoundError("Akun dengan Username/No. HP tersebut tidak ditemukan.")
        stored = row["recovery_code_hash"]
        if not stored:
            conn.execute("ROLLBACK")
            raise ValidationError(
                "Akun ini belum memiliki Kode Pemulihan. Silakan hubungi admin atau buat kode dari dashboard saat login."
            )
        if not verify_recovery_code(norm_code, stored):
            conn.execute("ROLLBACK")
            raise ValidationError("Kode Pemulihan salah. Periksa kembali kode Anda.")
        conn.execute(
            "UPDATE users SET password_hash = ?, recovery_code_hash = ?, session_version = COALESCE(session_version, 1) + 1 WHERE id = ?",
            (new_pw_hash, rotated_hash, int(row["id"])),
        )
        conn.execute("COMMIT")
        user_id = int(row["id"])
    except (UserNotFoundError, ValidationError):
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    return {
        "user": get_user(db_path, user_id),
        "recovery_code": rotated_code,
    }


def regenerate_recovery_code(
    db_path: str | Path,
    *,
    user_id: int,
    current_password: str,
) -> dict:
    """Buat / rotasi Kode Pemulihan baru untuk user yang sedang login."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            raise UserNotFoundError("Akun tidak ditemukan.")
        if not verify_password(current_password, row["password_hash"]):
            conn.execute("ROLLBACK")
            raise ValidationError("Password/PIN saat ini salah.")
        new_code = generate_recovery_code()
        new_hash = hash_recovery_code(new_code)
        conn.execute(
            "UPDATE users SET recovery_code_hash = ? WHERE id = ?",
            (new_hash, int(user_id)),
        )
        conn.execute("COMMIT")
    except (UserNotFoundError, ValidationError):
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    return {
        "user": get_user(db_path, int(user_id)),
        "recovery_code": new_code,
    }


def authenticate_user(db_path: str | Path, *, handle: str, password: str) -> dict:
    """Autentikasi akun dengan handle + password/PIN."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE handle = ?", (normalize_handle(handle),)
        ).fetchone()
        if row is None:
            raise UserNotFoundError("Akun tidak ditemukan.")
        user = _user_dict(row)
        if not verify_password(password, user.get("password_hash")):
            raise ValidationError("Password/PIN salah.")
        return public_user(user)
    finally:
        conn.close()


def change_password(
    db_path: str | Path,
    *,
    user_id: int,
    current_password: str,
    new_password: str,
) -> dict:
    """Ganti password/PIN login dari menu Profil (wajib cocok dengan password lama) + putus sesi lama."""
    init_db(db_path)
    new_pw = validate_password(new_password)
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            raise UserNotFoundError("Akun tidak ditemukan.")
        user = _user_dict(row)
        if not verify_password(current_password, user.get("password_hash")):
            conn.execute("ROLLBACK")
            raise ValidationError("Password/PIN lama salah.")
        new_hash = hash_password(new_pw)
        conn.execute(
            "UPDATE users SET password_hash = ?, session_version = COALESCE(session_version, 1) + 1 WHERE id = ?",
            (new_hash, int(user_id)),
        )
        conn.execute("COMMIT")
        return get_user(db_path, int(user_id))
    except (UserNotFoundError, ValidationError):
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def register_user(
    db_path: str | Path,
    *,
    full_name: str,
    username_or_phone: str,
    role: str,
    shop_name: str | None = None,
    referral_code: str | None = None,
    password: str | None = None,
    address: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    whatsapp_number: str | None = None,
) -> dict:
    """Daftarkan akun baru: users + wallet unik (+ profil merchant bila Merchant).

    ``referral_code`` opsional berupa handle pengajak (mis. ``@tokodemo``).
    Mendaftar memakai referral memberi **0 POD** (anti-inflasi). Bonus 2%
    hanya cair saat pengguna yang diajak terlibat dalam transaksi yang
    lolos Handshake ``CONFIRMED_MINTED`` (dipotong dari porsi Kas Protokol).
    Self-referral ditolak.

    Merchant baru otomatis mendapat profil toko dengan staking awal UMKM
    ramah-pemula Rp100.000 dan Kuota Harian 3x staking (Rp300.000/hari,
    Tier 1 Starter) — merchant dapat menaikannya kapan saja lewat
    ``topup_staking``. DB baru memakai nilai yang sama untuk merchant demo.
    Mengembalikan ``{"user": ..., "merchant": ...|None}``.
    """
    init_db(db_path)
    name = str(full_name or "").strip()
    if len(name) < 2 or len(name) > 80:
        raise ValidationError("Nama lengkap wajib diisi (2-80 karakter).")
    handle = normalize_handle(username_or_phone)
    role_c = normalize_user_role(role)
    shop = str(shop_name or "").strip()
    if role_c == ROLE_MERCHANT and not shop:
        raise ValidationError("Nama Toko wajib diisi untuk peran Merchant.")
    if len(shop) > 80:
        raise ValidationError("Nama Toko terlalu panjang (maks. 80 karakter).")
    ref_code = normalize_referral_code(referral_code)
    if ref_code is not None and ref_code == handle:
        raise ValidationError("Kode referral tidak valid: kamu tidak bisa mengajak diri sendiri (self-referral ditolak).")
    pw = validate_password(password)
    pw_hash = hash_password(pw)
    recovery_code = generate_recovery_code()
    recovery_hash = hash_recovery_code(recovery_code)

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        clash = conn.execute("SELECT id FROM users WHERE handle = ?", (handle,)).fetchone()
        if clash is not None:
            conn.execute("ROLLBACK")
            raise UsernameTakenError(
                f"Username/No. HP @{handle} sudah terdaftar. Pakai yang lain atau masuk sebagai akun demo."
            )
        referred_by_user_id = None
        if ref_code is not None:
            ref_row = conn.execute("SELECT id, handle FROM users WHERE handle = ?", (ref_code,)).fetchone()
            if ref_row is None:
                conn.execute("ROLLBACK")
                raise ValidationError(
                    f"Kode referral @{ref_code} tidak ditemukan. Gunakan handle pengajak yang valid (mis. @tokodemo)."
                )
            referred_by_user_id = int(ref_row["id"])
        wallet = _unique_wallet(conn)
        now = utcnow_iso()
        addr_clean = str(address or "").strip()[:240]
        wa_clean = str(whatsapp_number or "").strip()[:30]
        if not wa_clean and handle.isdigit() and len(handle) >= 9:
            wa_clean = handle
        lat_val = float(lat) if lat is not None and str(lat).strip() != "" else None
        lng_val = float(lng) if lng is not None and str(lng).strip() != "" else None
        cursor = conn.execute(
            """
            INSERT INTO users (name, handle, role, wallet_devnet, tx_count,
                               total_spend_idr, referred_by_user_id, password_hash,
                               recovery_code_hash, whatsapp_number, default_address,
                               default_lat, default_lng, is_online, created_at)
            VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                name, handle, role_c, wallet, referred_by_user_id, pw_hash, recovery_hash,
                wa_clean or None, addr_clean or None, lat_val, lng_val, now,
            ),
        )
        user_id = cursor.lastrowid
        merchant_profile = None
        if role_c == ROLE_MERCHANT:
            mcur = conn.execute(
                """
                INSERT INTO merchants (nama_toko, saldo_staking_idr,
                                       subsidized_staking_idr, verified_deposit_staking_idr,
                                       kuota_harian_idr, kuota_terpakai_idr,
                                       kuota_date, user_id, store_address,
                                       store_lat, store_lng, whatsapp_number,
                                       is_open, created_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    shop,
                    DEFAULT_MERCHANT["saldo_staking_idr"],
                    DEFAULT_STAKING_IDR,  # subsidi Genesis UMKM Rp100.000
                    0,                    # belum ada deposit top-up terverifikasi
                    DEFAULT_MERCHANT["kuota_harian_idr"],
                    today_utc(), user_id,
                    addr_clean or None, lat_val, lng_val, wa_clean or None, now,
                ),
            )
            mrow = conn.execute(
                "SELECT * FROM merchants WHERE id = ?", (mcur.lastrowid,)
            ).fetchone()
            merchant_profile = _merchant_dict(mrow)
        conn.execute("COMMIT")
    except UsernameTakenError:
        raise
    except sqlite3.IntegrityError as exc:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise UsernameTakenError(
            f"Username/No. HP @{handle} sudah terdaftar."
        ) from exc
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    return {
        "user": get_user(db_path, user_id),
        "merchant": merchant_profile,
        "recovery_code": recovery_code,
    }


def get_merchant_for_user(db_path: str | Path, user_id: int) -> dict | None:
    """Profil merchants milik akun merchant tertentu (None bila belum ada)."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        _sweep_expired(conn, _now(None))
        row = conn.execute(
            "SELECT * FROM merchants WHERE user_id = ? ORDER BY id LIMIT 1", (int(user_id),)
        ).fetchone()
        if row is None:
            return None
        return _ensure_daily_quota(conn, row["id"])
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Integrasi Delivery App eksternal per merchant
# ---------------------------------------------------------------------------
def normalize_integration_platform(raw: str) -> str:
    """Nama/kode platform apa pun -> kode DB ('GOFOOD'|'GRABFOOD'|'SHOPEEFOOD')."""
    if raw is None:
        raise ValidationError("Platform integrasi wajib diisi (GOFOOD/GRABFOOD/SHOPEEFOOD).")
    key = re.sub(r"[^a-z0-9]", "", str(raw).strip().lower())
    try:
        return PLATFORM_TO_INTEGRATION[PLATFORM_ALIASES[key]] \
            if key in PLATFORM_ALIASES and PLATFORM_ALIASES[key] != PLATFORM_WALKIN \
            else INTEGRATION_PLATFORMS[INTEGRATION_PLATFORMS.index(key.upper())]
    except (KeyError, ValueError):
        raise ValidationError(
            f"Platform integrasi '{raw}' tidak dikenal. Pilihan: GOFOOD, GRABFOOD, SHOPEEFOOD."
        ) from None


def _integration_view(row: dict | None, merchant_id: int, code: str) -> dict:
    base = {
        "merchant_id": int(merchant_id),
        "platform": code,
        "platform_name": INTEGRATION_PLATFORM_NAMES[code],
        "outlet_id_or_name": "",
        "is_active": False,
        "connected_at": None,
    }
    if row:
        base.update(
            outlet_id_or_name=row.get("outlet_id_or_name") or "",
            is_active=bool(row.get("is_active")),
            connected_at=row.get("connected_at"),
        )
        if row.get("id") is not None:
            base["id"] = row["id"]
    return base


def list_integrations(db_path: str | Path, merchant_id: int) -> list[dict]:
    """Pandangan lengkap 3 platform delivery untuk satu merchant.

    Platform tanpa baris DB dikembalikan sebagai default nonaktif agar UI
    selalu dapat menampilkan ketiga kartu sakelar.
    """
    init_db(db_path)
    conn = connect(db_path)
    try:
        merchant = conn.execute(
            "SELECT id FROM merchants WHERE id = ?", (int(merchant_id),)
        ).fetchone()
        if merchant is None:
            raise MerchantNotFoundError(f"Merchant id={merchant_id} tidak ditemukan.")
        rows = {
            r["platform"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM merchant_integrations WHERE merchant_id = ?",
                (int(merchant_id),),
            ).fetchall()
        }
        return [_integration_view(rows.get(code), merchant_id, code)
                for code in INTEGRATION_PLATFORMS]
    finally:
        conn.close()


def get_integration(db_path: str | Path, merchant_id: int, platform: str) -> dict | None:
    """Satu baris merchant_integrations (None bila belum pernah disimpan)."""
    init_db(db_path)
    code = normalize_integration_platform(platform)
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM merchant_integrations WHERE merchant_id = ? AND platform = ?",
            (int(merchant_id), code),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def upsert_integration(
    db_path: str | Path,
    *,
    merchant_id: int,
    platform: str,
    outlet_id_or_name: str | None = None,
    is_active: bool = True,
) -> dict:
    """Aktifkan/nonaktifkan satu platform delivery untuk satu merchant.

    Mengaktifkan wajib mengisi ID/Nama Outlet. Menonaktifkan tanpa outlet
    baru mempertahankan outlet yang tersimpan. `connected_at` dicatat saat
    baris pertama kali dibuat dan tidak berubah pada pembaruan berikutnya.
    """
    init_db(db_path)
    code = normalize_integration_platform(platform)
    outlet = str(outlet_id_or_name or "").strip()
    if len(outlet) > 120:
        raise ValidationError("ID/Nama Outlet terlalu panjang (maks. 120 karakter).")
    active = bool(is_active)
    if active and not outlet:
        raise ValidationError(
            "Isi ID/Nama Outlet terlebih dahulu untuk mengaktifkan "
            f"{INTEGRATION_PLATFORM_NAMES[code]}."
        )

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        merchant = conn.execute(
            "SELECT id FROM merchants WHERE id = ?", (int(merchant_id),)
        ).fetchone()
        if merchant is None:
            conn.execute("ROLLBACK")
            raise MerchantNotFoundError(f"Merchant id={merchant_id} tidak ditemukan.")
        existing = conn.execute(
            "SELECT * FROM merchant_integrations WHERE merchant_id = ? AND platform = ?",
            (int(merchant_id), code),
        ).fetchone()
        now = utcnow_iso()
        if existing is None:
            conn.execute(
                """
                INSERT INTO merchant_integrations
                    (merchant_id, platform, outlet_id_or_name, is_active, connected_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (int(merchant_id), code, outlet or None, 1 if active else 0, now),
            )
        else:
            final_outlet = outlet or existing["outlet_id_or_name"]
            if active and not final_outlet:
                conn.execute("ROLLBACK")
                raise ValidationError(
                    "Isi ID/Nama Outlet terlebih dahulu untuk mengaktifkan "
                    f"{INTEGRATION_PLATFORM_NAMES[code]}."
                )
            conn.execute(
                """
                UPDATE merchant_integrations
                SET outlet_id_or_name = ?, is_active = ?
                WHERE merchant_id = ? AND platform = ?
                """,
                (final_outlet, 1 if active else 0, int(merchant_id), code),
            )
        conn.execute("COMMIT")
    except (MerchantNotFoundError, ValidationError):
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    row = get_integration(db_path, merchant_id, code)
    return _integration_view(row, merchant_id, code)


def _integration_active_conn(conn: sqlite3.Connection, merchant_id: int, canonical_platform: str) -> bool:
    code = PLATFORM_TO_INTEGRATION.get(canonical_platform)
    if code is None:
        return False
    row = conn.execute(
        "SELECT is_active FROM merchant_integrations WHERE merchant_id = ? AND platform = ?",
        (int(merchant_id), code),
    ).fetchone()
    return bool(row and row[0])


def is_integration_active(db_path: str | Path, merchant_id: int, platform: str) -> bool:
    """Eval apakah merchant mengaktifkan platform delivery tertentu."""
    init_db(db_path)
    canonical = normalize_platform(platform)
    conn = connect(db_path)
    try:
        return _integration_active_conn(conn, int(merchant_id), canonical)
    finally:
        conn.close()


def _assert_platform_active(conn: sqlite3.Connection, merchant_id: int, canonical_platform: str) -> None:
    if not _integration_active_conn(conn, merchant_id, canonical_platform):
        raise PlatformNotActiveError(
            f"{canonical_platform} belum diaktifkan untuk toko ini. "
            f"Aktifkan dulu di kartu Integrasi Delivery App (isi ID/Nama Outlet), "
            f"atau pakai mode DIRECT_WALKIN."
        )


# ---------------------------------------------------------------------------
# Integrasi Aplikasi Driver per kurir (GoFood/GrabFood/ShopeeFood Driver)
# ---------------------------------------------------------------------------
def _courier_view(row: dict | None, user_id: int, code: str) -> dict:
    base = {
        "user_id": int(user_id),
        "platform": code,
        "platform_name": INTEGRATION_PLATFORM_NAMES[code],
        "driver_app_name": f"{INTEGRATION_PLATFORM_NAMES[code]} Driver",
        "driver_code_or_plate": "",
        "is_active": False,
        "connected_at": None,
    }
    if row:
        base.update(
            driver_code_or_plate=row.get("driver_code_or_plate") or "",
            is_active=bool(row.get("is_active")),
            connected_at=row.get("connected_at"),
        )
        if row.get("id") is not None:
            base["id"] = row["id"]
    return base


def _require_courier(conn: sqlite3.Connection, user_id: int) -> dict:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
    if row is None:
        raise UserNotFoundError(f"User id={user_id} tidak ditemukan.")
    user = dict(row)
    if user["role"] != ROLE_COURIER:
        raise ValidationError(
            f"Akun @{user['handle']} ber-role {user['role']}; integrasi driver "
            f"hanya untuk akun Courier."
        )
    return user


def list_courier_integrations(db_path: str | Path, user_id: int) -> list[dict]:
    """Pandangan lengkap 3 aplikasi driver untuk satu akun kurir."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        _require_courier(conn, int(user_id))
        rows = {
            r["platform"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM courier_integrations WHERE user_id = ?", (int(user_id),)
            ).fetchall()
        }
        return [_courier_view(rows.get(code), user_id, code)
                for code in INTEGRATION_PLATFORMS]
    finally:
        conn.close()


def get_courier_integration(db_path: str | Path, user_id: int, platform: str) -> dict | None:
    """Satu baris courier_integrations (None bila belum pernah disimpan)."""
    init_db(db_path)
    code = normalize_integration_platform(platform)
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM courier_integrations WHERE user_id = ? AND platform = ?",
            (int(user_id), code),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def upsert_courier_integration(
    db_path: str | Path,
    *,
    user_id: int,
    platform: str,
    driver_code_or_plate: str | None = None,
    is_active: bool = True,
) -> dict:
    """Aktifkan/nonaktifkan satu aplikasi driver untuk satu akun kurir.

    Kode Driver / Plat Kendaraan bersifat **opsional** (tidak wajib untuk
    mengaktifkan). Menonaktifkan tanpa kode baru mempertahankan kode
    tersimpan. `connected_at` dicatat saat baris pertama kali dibuat.
    """
    init_db(db_path)
    code = normalize_integration_platform(platform)
    driver_code = str(driver_code_or_plate or "").strip()
    if len(driver_code) > 60:
        raise ValidationError("Kode Driver/Plat terlalu panjang (maks. 60 karakter).")
    active = bool(is_active)

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _require_courier(conn, int(user_id))
        existing = conn.execute(
            "SELECT * FROM courier_integrations WHERE user_id = ? AND platform = ?",
            (int(user_id), code),
        ).fetchone()
        now = utcnow_iso()
        if existing is None:
            conn.execute(
                """
                INSERT INTO courier_integrations
                    (user_id, platform, driver_code_or_plate, is_active, connected_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (int(user_id), code, driver_code or None, 1 if active else 0, now),
            )
        else:
            conn.execute(
                """
                UPDATE courier_integrations
                SET driver_code_or_plate = ?, is_active = ?
                WHERE user_id = ? AND platform = ?
                """,
                (driver_code or existing["driver_code_or_plate"],
                 1 if active else 0, int(user_id), code),
            )
        conn.execute("COMMIT")
    except (UserNotFoundError, ValidationError):
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    row = get_courier_integration(db_path, user_id, code)
    return _courier_view(row, user_id, code)


def _courier_integration_active_conn(conn: sqlite3.Connection, user_id: int, canonical_platform: str) -> bool:
    code = PLATFORM_TO_INTEGRATION.get(canonical_platform)
    if code is None:
        return False
    row = conn.execute(
        "SELECT is_active FROM courier_integrations WHERE user_id = ? AND platform = ?",
        (int(user_id), code),
    ).fetchone()
    return bool(row and row[0])


def is_courier_integration_active(db_path: str | Path, user_id: int, platform: str) -> bool:
    """Eval apakah akun kurir mengaktifkan aplikasi driver platform tertentu."""
    init_db(db_path)
    canonical = normalize_platform(platform)
    conn = connect(db_path)
    try:
        return _courier_integration_active_conn(conn, int(user_id), canonical)
    finally:
        conn.close()


def _assert_courier_integration_active(conn: sqlite3.Connection, user_id: int, canonical_platform: str) -> None:
    if not _courier_integration_active_conn(conn, int(user_id), canonical_platform):
        raise CourierIntegrationInactiveError(
            f"Integrasi {canonical_platform} Driver belum aktif di akun kurir ini. "
            f"Aktifkan dulu aplikasi {canonical_platform} Driver di Ruang Kerja Kurir "
            f"(/courier > Integrasi Aplikasi Driver), lalu coba klaim lagi."
        )


# ---------------------------------------------------------------------------
# Referral anti-inflasi (2% dari total mint, dipotong dari porsi Kas Protokol)
# ---------------------------------------------------------------------------
def compute_referral_bonus(token_total: int) -> int:
    """2% dari total mint transaksi (integer, floor)."""
    return max(0, (int(token_total) * REFERRAL_BONUS_PERCENT) // 100)


def _apply_referral_reward_on_mint(
    conn: sqlite3.Connection,
    *,
    order_row: sqlite3.Row | dict,
    confirming_user_id: int,
    now_iso: str,
) -> dict | None:
    """Berikan bonus referral 2% saat order menjadi CONFIRMED_MINTED.

    Anti-inflasi: bonus dipotong dari porsi Kas Protokol claim order ini,
    sehingga total suplai ter-mint tetap 100%. Hanya dibuat bila konfirmer
    memiliki referrer dan porsi protokol cukup.
    """
    user_row = conn.execute(
        "SELECT id, referred_by_user_id FROM users WHERE id = ?",
        (int(confirming_user_id),),
    ).fetchone()
    if user_row is None or user_row["referred_by_user_id"] is None:
        return None
    referrer_id = int(user_row["referred_by_user_id"])
    referred_id = int(user_row["id"])
    if referrer_id == referred_id:
        return None  # safety: self-referral never rewarded

    # Hindari duplikasi untuk order yang sama.
    existing = conn.execute(
        "SELECT id FROM referral_rewards WHERE referred_user_id = ? AND order_id = ?",
        (referred_id, int(order_row["id"])),
    ).fetchone()
    if existing is not None:
        return None

    total_mint = mint_total(order_row["amount_idr"], order_row["block_number"])
    bonus = compute_referral_bonus(total_mint)
    if bonus <= 0:
        return None

    proto = conn.execute(
        "SELECT id, token_amount FROM claims WHERE pod_order_id = ? AND role = 'protocol'",
        (int(order_row["id"]),),
    ).fetchone()
    if proto is None or int(proto["token_amount"]) < bonus:
        return None

    new_proto_amount = int(proto["token_amount"]) - bonus
    if new_proto_amount > 0:
        conn.execute("UPDATE claims SET token_amount = ? WHERE id = ?", (new_proto_amount, proto["id"]))
    else:
        # habis tepat 2% (edge kecil) — hapus baris protocol agar total tetap sama
        conn.execute("DELETE FROM claims WHERE id = ?", (proto["id"],))

    cur = conn.execute(
        """
        INSERT INTO referral_rewards
            (referrer_user_id, referred_user_id, order_id, token_amount, status, created_at)
        VALUES (?, ?, ?, ?, 'LOCKED', ?)
        """,
        (referrer_id, referred_id, int(order_row["id"]), bonus, now_iso),
    )
    return {
        "id": cur.lastrowid,
        "referrer_user_id": referrer_id,
        "referred_user_id": referred_id,
        "order_id": int(order_row["id"]),
        "token_amount": bonus,
        "status": REFERRAL_STATUS_LOCKED,
        "created_at": now_iso,
    }


def list_referral_rewards(db_path: str | Path, referrer_user_id: int) -> list[dict]:
    """Riwayat bonus referral yang diterima seorang pengajak."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT rr.*, u.name AS referred_name, u.handle AS referred_handle,
                   o.order_id AS order_code, o.platform, o.amount_idr, o.block_number,
                   o.handshake_status
            FROM referral_rewards rr
            JOIN users u ON u.id = rr.referred_user_id
            JOIN pod_orders o ON o.id = rr.order_id
            WHERE rr.referrer_user_id = ?
            ORDER BY rr.id DESC
            """,
            (int(referrer_user_id),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def referral_stats(db_path: str | Path, referrer_user_id: int) -> dict:
    """Statistik referral untuk kartu dashboard."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        invited = conn.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by_user_id = ?",
            (int(referrer_user_id),),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT token_amount, status FROM referral_rewards WHERE referrer_user_id = ?",
            (int(referrer_user_id),),
        ).fetchall()
        total = sum(int(r["token_amount"]) for r in rows)
        locked = sum(int(r["token_amount"]) for r in rows if r["status"] == REFERRAL_STATUS_LOCKED)
        unlocked = sum(int(r["token_amount"]) for r in rows if r["status"] == REFERRAL_STATUS_UNLOCKED)
        return {
            "invited_count": int(invited),
            "reward_count": len(rows),
            "bonus_total": total,
            "bonus_locked": locked,
            "bonus_unlocked": unlocked,
        }
    finally:
        conn.close()


def topup_staking(db_path: str | Path, *, merchant_id: int, amount_idr) -> dict:
    """Top-up staking satu merchant: saldo += amount, kuota harian += 3x amount.

    Minimum satu kali top-up Rp50.000 (pilihan cepat umum: +Rp100.000 /
    +Rp500.000, atau nominal kustom). Kenaikan kuota langsung berlaku hari
    ini juga (kuota terpakai tidak berubah) dan tier mitra dihitung ulang
    dari saldo baru. Penulisan atomik dalam satu transaksi.
    """
    init_db(db_path)
    amount = parse_amount_idr(amount_idr)
    if amount < MIN_TOPUP_IDR:
        raise ValidationError(
            f"Top-up staking minimum Rp50.000 (nominal diminta Rp{amount:,})."
        )
    quota_added = amount * QUOTA_MULTIPLIER

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM merchants WHERE id = ?", (int(merchant_id),)
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            raise MerchantNotFoundError(f"Merchant id={merchant_id} tidak ditemukan.")
        tier_before = tier_for_staking(row["saldo_staking_idr"])
        conn.execute(
            """
            UPDATE merchants
            SET saldo_staking_idr = saldo_staking_idr + ?,
                verified_deposit_staking_idr = verified_deposit_staking_idr + ?,
                kuota_harian_idr = kuota_harian_idr + ?
            WHERE id = ?
            """,
            (amount, amount, quota_added, int(merchant_id)),
        )
        conn.execute("COMMIT")
    except MerchantNotFoundError:
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    merchant = get_merchant(db_path, int(merchant_id))
    return {
        "merchant": merchant,
        "topup_amount_idr": amount,
        "quota_added_idr": quota_added,
        "tier_before": tier_before,
        "tier_after": merchant["staking_tier"],
    }


def verify_merchant_store(
    db_path: str | Path,
    *,
    merchant_id: int,
    store_address: str,
    store_profile_link: str,
) -> dict:
    """Verifikasi profil warung asli (Gratis Rp0) -> naik ke Level 2 (Rp1jt/hari)."""
    init_db(db_path)
    address = str(store_address or "").strip()
    link = str(store_profile_link or "").strip()
    if len(address) < 6:
        raise ValidationError(
            "Alamat / patokan lokasi warung wajib diisi (minimal 6 karakter)."
        )
    if len(address) > 200:
        raise ValidationError("Alamat warung terlalu panjang (maks. 200 karakter).")
    if len(link) < 6:
        raise ValidationError(
            "Link Google Maps / GoFood / GrabFood / ShopeeFood warung wajib diisi (minimal 6 karakter)."
        )
    if len(link) > 300:
        raise ValidationError("Link profil warung terlalu panjang (maks. 300 karakter).")

    now_iso = utcnow_iso()
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, verified_at FROM merchants WHERE id = ?", (int(merchant_id),)
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            raise MerchantNotFoundError(f"Merchant id={merchant_id} tidak ditemukan.")
        verified_at = row["verified_at"] or now_iso
        conn.execute(
            """
            UPDATE merchants
            SET store_verified = 1,
                store_address = ?,
                store_profile_link = ?,
                verified_at = ?
            WHERE id = ?
            """,
            (address, link, verified_at, int(merchant_id)),
        )
        conn.execute("COMMIT")
    except MerchantNotFoundError:
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    return get_merchant(db_path, int(merchant_id))


def list_user_claims(
    db_path: str | Path, user_id: int, role: str | None = None,
) -> list[dict]:
    """Semua claim milik satu akun (terbaru dulu), diperkaya info order & toko."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        now_dt = _now(None)
        _sweep_expired(conn, now_dt)
        _refresh_unlocks(conn, int(user_id), now_dt)
        sql = """
            SELECT c.*, o.tx_mode, o.platform, o.order_id, o.amount_idr,
                   o.block_number, o.handshake_status, o.expires_at,
                   o.solana_tx_sig, o.solana_mode, o.created_at AS order_created_at,
                   m.nama_toko
            FROM claims c
            JOIN pod_orders o ON o.id = c.pod_order_id
            JOIN merchants m ON m.id = o.merchant_id
            WHERE c.user_id = ?
        """
        params: list = [int(user_id)]
        if role:
            sql += " AND c.role = ?"
            params.append(role)
        sql += " ORDER BY o.block_number DESC, c.id DESC"
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def user_token_summary(db_path: str | Path, user_id: int) -> dict:
    """Saldo token satu akun dari claim-claimnya + bonus referral.

    ``tx_confirmed_total`` = POD dari transaksi (claim pada blok CONFIRMED_MINTED).
    ``referral_bonus_total`` = POD dari bonus referral (2% protocol-funded).
    ``grand_total_minted`` = total keseluruhan POD ter-mint (tx + referral).
    ``pending_total`` = bagian terikat blok AWAITING_HANDSHAKE (belum ter-mint).
    Field lama (confirmed_total/locked/unlocked/pending_total) dipertahankan
    untuk kompatibilitas.
    """
    claims = list_user_claims(db_path, user_id)
    confirmed = [c for c in claims if c["handshake_status"] == STATUS_CONFIRMED]
    pending = [c for c in claims if c["handshake_status"] == STATUS_AWAITING]
    tx_confirmed_total = sum(c["token_amount"] for c in confirmed)
    locked = sum(c["token_amount"] for c in confirmed if c["status"] == "locked")
    unlocked = sum(c["token_amount"] for c in confirmed if c["status"] == "unlocked")

    ref = referral_stats(db_path, user_id)
    referral_bonus_total = ref["bonus_total"]
    referral_locked = ref["bonus_locked"]
    referral_unlocked = ref["bonus_unlocked"]

    return {
        # kompatibilitas lama
        "confirmed_total": tx_confirmed_total,
        "locked": locked,
        "unlocked": unlocked,
        "pending_total": sum(c["token_amount"] for c in pending),
        "claim_count": len(claims),
        "confirmed_count": len(confirmed),
        # rincian baru
        "tx_confirmed_total": tx_confirmed_total,
        "tx_locked": locked,
        "tx_unlocked": unlocked,
        "referral_bonus_total": referral_bonus_total,
        "referral_locked": referral_locked,
        "referral_unlocked": referral_unlocked,
        "grand_total_minted": tx_confirmed_total + referral_bonus_total,
        "grand_locked": locked + referral_locked,
        "grand_unlocked": unlocked + referral_unlocked,
        "referral_invited_count": ref["invited_count"],
        "referral_reward_count": ref["reward_count"],
    }


def milestone_progress(user: dict) -> dict:
    """Progres milestone satu akun tanpa konteks claim (untuk workspace)."""
    role = user.get("role", "")
    tx_count = int(user.get("tx_count", 0))
    spend = int(user.get("total_spend_idr", 0))
    tx_target = UNLOCK_TX_THRESHOLD.get(role, 0)
    spend_target = UNLOCK_SPEND_THRESHOLD_IDR if role == ROLE_CUSTOMER else 0

    def pct(value: int, target: int) -> float:
        return 100.0 if target <= 0 else min(100.0, round(100.0 * value / target, 1))

    return {
        "role": role,
        "tx_count": tx_count, "tx_target": tx_target, "tx_percent": pct(tx_count, tx_target),
        "total_spend_idr": spend, "spend_target": spend_target,
        "spend_percent": pct(spend, spend_target),
        "days_target": UNLOCK_DAYS,
        "eligible": is_unlock_eligible(role, tx_count=tx_count, total_spend_idr=spend),
    }


def _claims_for_order(conn: sqlite3.Connection, pod_order_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT c.*, u.name AS user_name, u.handle AS user_handle, u.wallet_devnet AS user_wallet
        FROM claims c LEFT JOIN users u ON u.id = c.user_id
        WHERE c.pod_order_id = ? ORDER BY c.id
        """,
        (pod_order_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _order_dict(conn: sqlite3.Connection, row: sqlite3.Row, with_claims: bool = False) -> dict:
    order = dict(row)
    if with_claims:
        order["claims"] = _claims_for_order(conn, row["id"])
        order["split"] = {c["role"]: c["token_amount"] for c in order["claims"]}
    return order


WIB_TZ = timezone(timedelta(hours=7))


def _wib_day_start_utc_iso(now_dt: datetime) -> str:
    """Awal hari WIB (00:00:00 WIB) dalam format ISO UTC (mis. kemarin 17:00:00+00:00)."""
    wib_now = now_dt.astimezone(WIB_TZ)
    wib_start = wib_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return wib_start.astimezone(timezone.utc).isoformat()


def list_pending_orders(
    db_path: str | Path, merchant_id: int = 1, *, now: datetime | None = None,
) -> list[dict]:
    """Semua order AWAITING_HANDSHAKE milik merchant (tidak pernah hilang karena ganti hari)."""
    now_dt = _now(now)
    expire_stale_orders(db_path, now=now_dt)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT * FROM pod_orders
            WHERE merchant_id = ? AND handshake_status = 'AWAITING_HANDSHAKE'
            ORDER BY block_number DESC, id DESC
            """,
            (int(merchant_id),),
        ).fetchall()
        return [_order_dict(conn, r, with_claims=True) for r in rows]
    finally:
        conn.close()


def list_today_orders(
    db_path: str | Path, merchant_id: int = 1, *, now: datetime | None = None,
) -> list[dict]:
    """Riwayat order hari ini (WIB, UTC+7) + semua order yang masih pending, terbaru lebih dulu."""
    now_dt = _now(now)
    expire_stale_orders(db_path, now=now_dt)
    day_start_utc = _wib_day_start_utc_iso(now_dt)
    conn = connect(db_path)
    try:
        _ensure_daily_quota(conn, merchant_id)
        rows = conn.execute(
            """
            SELECT * FROM pod_orders
            WHERE merchant_id = ?
              AND (created_at >= ? OR handshake_status = 'AWAITING_HANDSHAKE')
            ORDER BY block_number DESC, id DESC
            """,
            (int(merchant_id), day_start_utc),
        ).fetchall()
        return [_order_dict(conn, r, with_claims=True) for r in rows]
    finally:
        conn.close()


def list_recent_orders(
    db_path: str | Path, merchant_id: int = 1, limit: int = 15, *, now: datetime | None = None,
) -> list[dict]:
    """Riwayat order terbaru milik merchant lintas hari (fallback agar tidak pernah terasa hilang)."""
    now_dt = _now(now)
    expire_stale_orders(db_path, now=now_dt)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT * FROM pod_orders
            WHERE merchant_id = ?
            ORDER BY block_number DESC, id DESC
            LIMIT ?
            """,
            (int(merchant_id), int(limit)),
        ).fetchall()
        return [_order_dict(conn, r, with_claims=True) for r in rows]
    finally:
        conn.close()


def get_merchant_live_orders_status(
    db_path: str | Path,
    *,
    merchant_id: int,
    watch_order_ids: list[int] | None = None,
    now: datetime | None = None,
) -> dict:
    """Status ringkas order milik merchant untuk polling auto-confirm & notif suara kasir."""
    now_dt = _now(now)
    expire_stale_orders(db_path, now=now_dt)
    ids = [int(i) for i in (watch_order_ids or []) if str(i).isdigit()]
    conn = connect(db_path)
    try:
        watched: list[dict] = []
        if ids:
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"""
                SELECT * FROM pod_orders
                WHERE merchant_id = ? AND id IN ({placeholders})
                ORDER BY id DESC
                """,
                [int(merchant_id), *ids],
            ).fetchall()
            for r in rows:
                o = _order_dict(conn, r, with_claims=True)
                claims = o.get("claims") or []
                merchant_pod = sum(c["token_amount"] for c in claims if c["role"] == ROLE_MERCHANT)
                total_pod = sum(c["token_amount"] for c in claims)
                customer_handle = None
                for c in claims:
                    if c["role"] == ROLE_CUSTOMER and c.get("user_handle"):
                        customer_handle = c["user_handle"]
                        break
                watched.append({
                    "id": o["id"],
                    "block_number": o["block_number"],
                    "order_id": o["order_id"],
                    "tx_mode": o["tx_mode"],
                    "amount_idr": o["amount_idr"],
                    "handshake_status": o["handshake_status"],
                    "merchant_pod": merchant_pod,
                    "total_pod": total_pod,
                    "customer_handle": customer_handle,
                })

        pending_cnt = conn.execute(
            "SELECT COUNT(*) FROM pod_orders WHERE merchant_id = ? AND handshake_status = 'AWAITING_HANDSHAKE'",
            (int(merchant_id),),
        ).fetchone()[0]
        return {
            "watched": watched,
            "pending_count": int(pending_cnt),
        }
    finally:
        conn.close()


def _fetch_claim(conn: sqlite3.Connection, claim_code: str) -> dict:
    row = conn.execute(
        """
        SELECT c.*, o.tx_mode, o.platform, o.order_id, o.pickup_pin, o.amount_idr,
               o.block_number, o.prev_hash, o.pod_hash, o.hash_version,
               o.handshake_status, o.expires_at, o.confirmed_at,
               o.customer_user_id, o.courier_user_id,
               o.solana_tx_sig, o.solana_mode, o.created_at AS order_created_at,
               m.nama_toko, m.user_id AS merchant_user_id
        FROM claims c
        JOIN pod_orders o ON o.id = c.pod_order_id
        JOIN merchants m ON m.id = o.merchant_id
        WHERE c.claim_code = ?
        """,
        (str(claim_code).strip(),),
    ).fetchone()
    if row is None:
        raise ClaimNotFoundError(f"Kode klaim '{claim_code}' tidak ditemukan.")
    return dict(row)


def get_claim(db_path: str | Path, claim_code: str) -> dict:
    """Info claim + order terkait. Men-generate expiry lazy lebih dulu."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        _sweep_expired(conn, _now(None))
        return _fetch_claim(conn, claim_code)
    finally:
        conn.close()


def claim_page_data(db_path: str | Path, claim_code: str, user_id: int | None = None) -> dict:
    """Konteks halaman /claim: claim, split lengkap, akun se-role, progres milestone."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        _sweep_expired(conn, _now(None))
        claim = _fetch_claim(conn, claim_code)
        order_row = conn.execute(
            "SELECT * FROM pod_orders WHERE id = ?", (claim["pod_order_id"],)
        ).fetchone()
        splits = _claims_for_order(conn, claim["pod_order_id"])
        role_users = conn.execute(
            "SELECT * FROM users WHERE role = ? ORDER BY id", (claim["role"],)
        ).fetchall()
        users = [dict(r) for r in role_users]

        selected = None
        if claim.get("user_id"):
            urow = conn.execute("SELECT * FROM users WHERE id = ?", (claim["user_id"],)).fetchone()
            selected = dict(urow) if urow else None
        if selected is None and user_id is not None:
            urow = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
            selected = dict(urow) if urow else None
        if selected is None and users:
            selected = users[0]

        progress = (
            unlock_progress(selected, claim["role"], claim["created_at"])
            if selected else None
        )
        # Jangan pernah bocorkan pickup_pin atau PII semua user lewat API/halaman klaim publik!
        safe_claim = {k: v for k, v in claim.items() if k != "pickup_pin"}
        safe_order = {k: v for k, v in dict(order_row).items() if k != "pickup_pin"}
        safe_splits = [
            {k: v for k, v in s.items() if k not in ("claim_code", "user_wallet")}
            for s in splits
        ]
        return {
            "claim": safe_claim,
            "order": safe_order,
            "splits": safe_splits,
            "users": [public_user_minimal(u) for u in users],
            "selected_user": public_user_minimal(selected),
            "progress": progress,
        }
    finally:
        conn.close()


def halving_status(latest_block_number: int) -> dict:
    """Status era halving aktif untuk ticker halaman depan.

    Era 1 berlaku untuk blok 1-100 (mint rate 100%), era 2 untuk
    blok 101-200 (50%), dan seterusnya — konsisten dengan `mint_total`
    yang memakai `block_number` blok berikutnya yang akan di-mint.
    """
    latest = max(0, int(latest_block_number or 0))
    next_block = latest + 1
    era = ((next_block - 1) // HALVING_INTERVAL) + 1
    rate = 100 / (2 ** (era - 1))
    blocks_into_era = (next_block - 1) % HALVING_INTERVAL
    blocks_remaining = HALVING_INTERVAL - blocks_into_era
    return {
        "era": era,
        "mint_rate_percent": int(rate) if float(rate).is_integer() else rate,
        "latest_block": latest,
        "next_block": next_block,
        "blocks_into_era": blocks_into_era,
        "blocks_remaining": blocks_remaining,
        "halving_interval": HALVING_INTERVAL,
        "next_halving_at_block": next_block + blocks_remaining,
        "progress_percent": round(100.0 * blocks_into_era / HALVING_INTERVAL, 1),
    }


def count_active_merchants(db_path: str | Path) -> int:
    """Merchant aktif = profil merchants yang terhubung ke akun users."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM merchants WHERE user_id IS NOT NULL"
        ).fetchone()[0]
    finally:
        conn.close()


def list_announcements(db_path: str | Path, limit: int = 5) -> list[dict]:
    """Pengumuman Mading Digital PODPAY Bulletin (pinned lebih dulu)."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT * FROM announcements
            ORDER BY is_pinned DESC, created_at DESC, id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _sanitize_public_block(block: dict) -> dict:
    """Hapus rahasia handshake (pickup_pin, claim_code) dari blok yang tampil di explorer/feed publik."""
    block.pop("pickup_pin", None)
    if isinstance(block.get("claims"), list):
        block["claims"] = [
            {
                k: v
                for k, v in c.items()
                if k not in ("claim_code", "pickup_pin", "user_wallet")
            }
            for c in block["claims"]
        ]
    return block


def list_live_feed(db_path: str | Path, limit: int = 5) -> list[dict]:
    """Blok CONFIRMED_MINTED terbaru untuk Live Feed halaman depan.

    Setiap entri memuat nama toko, mode transaksi, dan total POD yang
    dibagikan (`total_pod_distributed` = jumlah seluruh split blok itu).
    """
    expire_stale_orders(db_path)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT o.*, m.nama_toko
            FROM pod_orders o
            JOIN merchants m ON m.id = o.merchant_id
            WHERE o.handshake_status = 'CONFIRMED_MINTED'
            ORDER BY o.block_number DESC, o.id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        feed = []
        for row in rows:
            block = _order_dict(conn, row, with_claims=True)
            block["total_pod_distributed"] = sum(
                c["token_amount"] for c in block.get("claims", [])
            )
            sig = block.get("solana_tx_sig")
            block["solscan_url"] = (
                f"https://solscan.io/tx/{sig}?cluster=devnet" if sig else None
            )
            feed.append(_sanitize_public_block(block))
        return feed
    finally:
        conn.close()


def list_explorer_blocks(db_path: str | Path, limit: int = 100) -> list[dict]:
    """Seluruh blok PODPAY untuk PODPAY Scan (/explorer), terbaru lebih dulu (tanpa PIN & claim_code)."""
    expire_stale_orders(db_path)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM pod_orders ORDER BY block_number DESC, id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        blocks = []
        for row in rows:
            block = _order_dict(conn, row, with_claims=True)
            sig = block.get("solana_tx_sig")
            block["solscan_url"] = (
                f"https://solscan.io/tx/{sig}?cluster=devnet" if sig else None
            )
            blocks.append(_sanitize_public_block(block))
        return blocks
    finally:
        conn.close()


def verify_chain(db_path: str | Path) -> dict:
    """Verifikasi Unified Chained Hash dari genesis sampai blok terakhir.

    Blok ``hash_version=1`` (migrasi Fase 1) diverifikasi dengan formula lama;
    sisanya dengan Unified Hash. Mengembalikan dict berisi validitas dan
    nomor blok pertama yang rusak bila ada.
    """
    init_db(db_path)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM pod_orders ORDER BY block_number ASC, id ASC"
        ).fetchall()
        prev_expected = GENESIS_PREV_HASH
        for row in rows:
            data = dict(row)
            if data["prev_hash"] != prev_expected:
                return {"valid": False, "blocks": len(rows), "broken_at": data["block_number"]}
            if data.get("hash_version", 2) == 1:
                recomputed = compute_pod_hash(
                    data["platform"], data["order_id"], data["pickup_pin"]
                )
            else:
                recomputed = compute_unified_hash(
                    prev_hash=data["prev_hash"], tx_mode=data["tx_mode"],
                    platform=data["platform"], order_id=data["order_id"],
                    pickup_pin=data["pickup_pin"], amount_idr=data["amount_idr"],
                    merchant_id=data["merchant_id"], created_at=data["created_at"],
                )
                if recomputed != data["pod_hash"]:
                    # Backward compat: blok v2 lama yang masih memakai separator pipe.
                    recomputed = compute_unified_hash_legacy_pipe(
                        prev_hash=data["prev_hash"], tx_mode=data["tx_mode"],
                        platform=data["platform"], order_id=data["order_id"],
                        pickup_pin=data["pickup_pin"], amount_idr=data["amount_idr"],
                        merchant_id=data["merchant_id"], created_at=data["created_at"],
                    )
            if recomputed != data["pod_hash"]:
                return {"valid": False, "blocks": len(rows), "broken_at": data["block_number"]}
            prev_expected = data["pod_hash"]
        return {"valid": True, "blocks": len(rows), "broken_at": None}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Tahap 1 — kasir membuat transaksi (AWAITING_HANDSHAKE)
# ---------------------------------------------------------------------------
def create_pod(
    db_path: str | Path,
    *,
    merchant_id: int = 1,
    tx_mode: str = TX_DELIVERY,
    platform: str | None = None,
    order_id: str | None = None,
    pickup_pin: str | None = None,
    amount_idr: int,
    delivery_fee_idr: int = 0,
    order_note: str | None = None,
    allow_internal_platform: bool = False,
    solana_client=None,  # diabaikan di Tahap 1: Solana dicatat saat CONFIRMED
    now: datetime | None = None,
) -> dict:
    """Buat transaksi PODPAY Tahap 1: reservasi kuota + blok AWAITING_HANDSHAKE.

    Untuk ``DIRECT_WALKIN``, platform/order_id/PIN dibuat sistem
    (PIN dinamis 4-digit, kedaluwarsa 30 menit) — input kasir untuk
    ketiganya diabaikan. Mode aplikasi (DELIVERY_APP/APP_SELF_PICKUP)
    hanya boleh dari platform delivery yang **diaktifkan merchant ini**
    (lihat merchant_integrations); kasir tidak pernah menginput menu —
    cukup Order ID, PIN, dan nominal dari aplikasi.
    """
    init_db(db_path)
    mode = normalize_tx_mode(tx_mode)
    amount = clean_amount_idr(amount_idr)
    now_dt = _now(now)
    created_at = _iso(now_dt)

    if mode == TX_WALKIN:
        platform_c = PLATFORM_WALKIN
        order_id_c = clean_order_id(order_id) if order_id and str(order_id).strip() \
            else generate_walkin_order_id(now_dt)
        pin_c = generate_dynamic_pin()
        expires_at = _iso(now_dt + timedelta(seconds=WALKIN_TTL_SECONDS))
    else:
        platform_c = normalize_platform(platform)
        if platform_c == PLATFORM_POD_DELIVERY:
            if not allow_internal_platform:
                raise ValidationError(
                    "Platform PODPAY_DELIVERY hanya dapat dibuat melalui alur resmi POD-Delivery."
                )
            if mode != TX_DELIVERY:
                raise ValidationError(
                    "Platform PODPAY_DELIVERY hanya untuk mode DELIVERY_APP."
                )
        elif platform_c not in PLATFORMS:
            raise ValidationError(
                "Platform PODPAY_WALKIN hanya untuk mode DIRECT_WALKIN."
            )
        order_id_c = clean_order_id(order_id)
        pin_c = clean_pickup_pin(pickup_pin)
        expires_at = _iso(now_dt + timedelta(seconds=APP_HANDSHAKE_TTL_SECONDS))

    note_c = str(order_note or "").strip()
    if len(note_c) > 200:
        raise ValidationError("Catatan pesanan terlalu panjang (maks. 200 karakter).")
    note_c = note_c or None

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _sweep_expired(conn, now_dt)
        merchant = _ensure_daily_quota(conn, int(merchant_id))
        if mode != TX_WALKIN and platform_c != PLATFORM_POD_DELIVERY:
            _assert_platform_active(conn, int(merchant_id), platform_c)
        if amount > merchant["sisa_kuota_harian_idr"]:
            conn.execute("ROLLBACK")
            raise QuotaExceededError(
                f"Nominal Rp{amount:,} melebihi sisa kuota harian toko "
                f"Rp{merchant['sisa_kuota_harian_idr']:,}."
            )
        dup = conn.execute(
            "SELECT id FROM pod_orders WHERE platform = ? AND order_id = ? AND pickup_pin = ?",
            (platform_c, order_id_c, pin_c),
        ).fetchone()
        if dup is not None and mode != TX_WALKIN:
            conn.execute("ROLLBACK")
            raise DuplicatePoDError(
                "PoD untuk kombinasi platform + Order ID + PIN ini sudah pernah dibuat."
            )
        # Walk-in: PIN dinamis harus unik di antara order AWAITING_HANDSHAKE.
        # Cek di dalam transaksi BEGIN IMMEDIATE dengan retry otomatis jika bentrok
        # (didukung oleh indeks unik idx_walkin_pin_active).
        if mode == TX_WALKIN:
            for _pin_try in range(20):
                clash = conn.execute(
                    """
                    SELECT id FROM pod_orders
                    WHERE platform = ? AND pickup_pin = ?
                      AND handshake_status = 'AWAITING_HANDSHAKE'
                    """,
                    (platform_c, pin_c),
                ).fetchone()
                if clash is None:
                    break
                pin_c = generate_dynamic_pin()
            else:  # pragma: no cover
                conn.execute("ROLLBACK")
                raise PodError("Gagal menerbitkan PIN walk-in unik.")
            # Perbarui duplicate check dengan PIN baru yang di-generate.
            dup = conn.execute(
                "SELECT id FROM pod_orders WHERE platform = ? AND order_id = ? AND pickup_pin = ?",
                (platform_c, order_id_c, pin_c),
            ).fetchone()
            if dup is not None:
                conn.execute("ROLLBACK")
                raise DuplicatePoDError(
                    "PoD untuk kombinasi platform + Order ID + PIN ini sudah pernah dibuat."
                )

        last = conn.execute(
            "SELECT pod_hash, block_number FROM pod_orders ORDER BY block_number DESC LIMIT 1"
        ).fetchone()
        prev_hash = last["pod_hash"] if last else GENESIS_PREV_HASH
        block_number = (last["block_number"] + 1) if last else 1
        ledger = _get_supply_ledger(conn)
        allocated_so_far = max(total_minted_so_far(conn), MAX_SUPPLY_POD - int(ledger["available_supply"]))
        pod_hash = compute_unified_hash(
            prev_hash=prev_hash, tx_mode=mode, platform=platform_c,
            order_id=order_id_c, pickup_pin=pin_c, amount_idr=amount,
            merchant_id=int(merchant_id), created_at=created_at,
        )
        split = compute_split(
            amount, mode, block_number,
            minted_so_far=allocated_so_far,
            delivery_fee_idr=int(delivery_fee_idr or 0),
        )
        order_mint_total = sum(split.values())
        if order_mint_total <= 0:
            conn.execute("ROLLBACK")
            raise SupplyCapError(
                "Hard cap suplai 100.000.000 POD telah tercapai: tidak ada sisa available_supply."
            )

        # Reservasi suplai atomik: alokasi total mint ke reserved_supply sehingga
        # dua order bersamaan tidak bisa melampaui MAX_SUPPLY_POD.
        try:
            reserve_supply(conn, order_mint_total)
        except PodError as exc:
            conn.execute("ROLLBACK")
            raise SupplyCapError(
                f"Hard cap suplai tercapai: tidak bisa mencetak {order_mint_total} POD "
                f"(sisa available_supply tidak mencukupi)."
            ) from exc

        try:
            cursor = conn.execute(
                """
                INSERT INTO pod_orders
                    (merchant_id, tx_mode, platform, order_id, pickup_pin,
                     amount_idr, order_note, block_number, prev_hash, pod_hash, hash_version,
                     handshake_status, expires_at, confirmed_at,
                     solana_tx_sig, solana_mode, failed_pin_attempts, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 2, 'AWAITING_HANDSHAKE', ?, NULL, NULL, NULL, ?, ?)
                """,
                (
                    int(merchant_id), mode, platform_c, order_id_c, pin_c, amount,
                    note_c, block_number, prev_hash, pod_hash, expires_at, 0, created_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            conn.execute("ROLLBACK")
            raise DuplicatePoDError(
                "PoD untuk kombinasi platform + Order ID + PIN ini sudah pernah dibuat."
            ) from exc
        order_db_id = cursor.lastrowid

        merchant_user_id = merchant.get("user_id")
        merchant_user = None
        if merchant_user_id is not None:
            mrow = conn.execute("SELECT * FROM users WHERE id = ?", (merchant_user_id,)).fetchone()
            merchant_user = dict(mrow) if mrow else None

        claims: dict[str, dict] = {}
        claims_list: list[dict] = []
        for role in CLAIM_ROLES:
            token_amount = split.get(role, 0)
            if token_amount <= 0:
                continue
            is_merchant = role == ROLE_MERCHANT
            is_protocol = role == ROLE_PROTOCOL
            claim_code = None
            claim_user_id = None
            recipient = None
            if role == ROLE_CUSTOMER:
                claim_code = generate_claim_code(role)
            elif role == ROLE_COURIER:
                claim_code = generate_claim_code(role)
            elif is_merchant:
                claim_user_id = merchant_user_id
                recipient = (
                    f"{merchant_user['name']} (@{merchant_user['handle']})"
                    if merchant_user else merchant["nama_toko"]
                )
            elif is_protocol:
                recipient = "Protokol PODPAY"
            for _attempt in range(5):
                code_try = generate_claim_code(role) if claim_code and _attempt else claim_code
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO claims
                            (pod_order_id, claim_code, role, user_id, token_amount,
                             status, unlock_requirement, recipient_name_or_wallet,
                             claimed_at, created_at)
                        VALUES (?, ?, ?, ?, ?, 'locked', ?, ?, NULL, ?)
                        """,
                        (order_db_id, code_try, role, claim_user_id, token_amount,
                         unlock_requirement_text(role), recipient, created_at),
                    )
                    claim_row = {
                        "id": cur.lastrowid, "pod_order_id": order_db_id,
                        "claim_code": code_try, "role": role, "user_id": claim_user_id,
                        "token_amount": token_amount, "status": "locked",
                        "unlock_requirement": unlock_requirement_text(role),
                        "recipient_name_or_wallet": recipient,
                        "claimed_at": None, "created_at": created_at,
                    }
                    claims[role] = claim_row
                    claims_list.append(claim_row)
                    break
                except sqlite3.IntegrityError:
                    if claim_code is None:
                        raise
                    continue
            else:  # pragma: no cover
                conn.execute("ROLLBACK")
                raise PodError("Gagal membuat kode klaim unik.")

        conn.execute(
            "UPDATE merchants SET kuota_terpakai_idr = kuota_terpakai_idr + ? WHERE id = ?",
            (amount, int(merchant_id)),
        )
        conn.execute("COMMIT")
    except (DuplicatePoDError, QuotaExceededError, MerchantNotFoundError):
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    return {
        "order": {
            "id": order_db_id, "merchant_id": int(merchant_id),
            "tx_mode": mode, "platform": platform_c, "order_id": order_id_c,
            "pickup_pin": pin_c, "amount_idr": amount, "order_note": note_c,
            "block_number": block_number, "prev_hash": prev_hash, "pod_hash": pod_hash,
            "handshake_status": STATUS_AWAITING, "expires_at": expires_at,
            "confirmed_at": None, "solana_tx_sig": None, "solana_mode": None,
            "created_at": created_at, "nama_toko": merchant["nama_toko"],
        },
        "split": split,
        "claims": claims_list,
        "customer_claim": claims.get(ROLE_CUSTOMER),
        "courier_claim": claims.get(ROLE_COURIER),
        "merchant_claim": claims.get(ROLE_MERCHANT),
        "protocol_claim": claims.get(ROLE_PROTOCOL),
        "merchant": get_merchant(db_path, int(merchant_id)),
    }


# ---------------------------------------------------------------------------
# Tahap 2 — handshake oleh Konsumen/Kurir (CONFIRMED_MINTED + Solana)
# ---------------------------------------------------------------------------
def _classify_chain_sync(sol_record: dict | None, pod_hash: str) -> tuple[str, str]:
    """Kembalikan (tx_sig, chain_sync_status) yang jujur."""
    sig = None
    mode = None
    if isinstance(sol_record, dict):
        sig = sol_record.get("tx_sig") or sol_record.get("signature")
        mode = (sol_record.get("mode") or sol_record.get("status") or "").lower()
    if not sig:
        sig = simulated_signature(pod_hash)
        mode = "simulated"
    # ONCHAIN_CONFIRMED hanya bila RPC Devnet benar-benar mengonfirmasi signature asli.
    is_real = mode == "devnet" and bool(sig) and not str(sig).startswith("SIM-") and len(str(sig)) > 20
    if is_real:
        return str(sig), "ONCHAIN_CONFIRMED"
    return str(sig), "SIMULATED_FALLBACK"


def confirm_claim(
    db_path: str | Path,
    claim_code: str,
    *,
    user_id: int,
    confirmation_pin: str,
    solana_client=None,
    now: datetime | None = None,
) -> dict:
    """Konfirmasi satu claim (langkah ke-2 handshake) atas akun terpilih.

    Two-phase atomic outbox anti-double-submit:
    Phase 1 (inside BEGIN IMMEDIATE): lock claim/order, verify PIN, transition
    AWAITING_HANDSHAKE → CONFIRMATION_RESERVED + chain_sync_status OUTBOX_PENDING,
    insert solana_outbox row (queued), COMMIT (supply stays reserved).
    Phase 2 (outside lock): call Solana RPC — failures → simulated, never crash.
    Phase 3 (inside BEGIN IMMEDIATE): re-fetch, idempotent short-circuit if already
    CONFIRMED_MINTED, finalize to CONFIRMED_MINTED + solana outbox sent/confirmed +
    finalize_reserved_supply, COMMIT.
    """
    init_db(db_path)
    now_dt = _now(now)
    pin = str(confirmation_pin or "").strip()
    if not pin:
        raise ValidationError("PIN konfirmasi wajib diisi.")
    if not str(user_id or "").strip():
        raise ValidationError("Akun wajib dipilih.")

    # -------- PHASE 1: lock & reserve (inside BEGIN IMMEDIATE) --------
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        claim = _fetch_claim(conn, claim_code)
        order_row = conn.execute(
            "SELECT * FROM pod_orders WHERE id = ?", (claim["pod_order_id"],)
        ).fetchone()
        if _expire_order_row(conn, order_row, now_dt):
            conn.execute("COMMIT")
            raise HandshakeExpiredError(
                "Handshake kedaluwarsa (EXPIRED): token menjadi orphaned dan tidak ter-mint."
            )
        if order_row["handshake_status"] == STATUS_EXPIRED:
            conn.execute("ROLLBACK")
            raise HandshakeExpiredError(
                "Handshake kedaluwarsa (EXPIRED): token menjadi orphaned dan tidak ter-mint."
            )
        if claim["claimed_at"] is not None:
            conn.execute("ROLLBACK")
            raise AlreadyClaimedError("Kode klaim ini sudah pernah diklaim.")

        # Pin lockout check on order-level counter.
        order_pin_attempts = int(order_row["failed_pin_attempts"] or 0)
        if order_pin_attempts >= MAX_PIN_ATTEMPTS:
            conn.execute("ROLLBACK")
            raise PinLockedError("Klaim terkunci: terlalu banyak percobaan PIN salah. Hubungi dukungan.")

        attempts = int(claim.get("failed_pin_attempts") or 0)
        if attempts >= MAX_PIN_ATTEMPTS:
            conn.execute("ROLLBACK")
            raise PinLockedError("Klaim terkunci: terlalu banyak percobaan PIN salah. Hubungi dukungan.")

        user_row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if user_row is None:
            conn.execute("ROLLBACK")
            raise UserNotFoundError(f"User id={user_id} tidak ditemukan.")
        user = dict(user_row)
        if user["role"] != claim["role"]:
            conn.execute("ROLLBACK")
            raise ValidationError(
                f"Akun @{user['handle']} ber-role {user['role']}, "
                f"sedangkan klaim ini untuk role {claim['role']}."
            )
        if (
            user["role"] == ROLE_COURIER
            and order_row["tx_mode"] == TX_DELIVERY
            and order_row["platform"] != PLATFORM_POD_DELIVERY
        ):
            _assert_courier_integration_active(conn, int(user_id), order_row["platform"])

        if pin != claim["pickup_pin"]:
            attempts += 1
            order_pin_attempts += 1
            conn.execute(
                "UPDATE claims SET failed_pin_attempts = ? WHERE id = ?",
                (attempts, claim["id"]),
            )
            conn.execute(
                "UPDATE pod_orders SET failed_pin_attempts = ? WHERE id = ?",
                (order_pin_attempts, order_row["id"]),
            )
            conn.execute("COMMIT")
            if attempts >= MAX_PIN_ATTEMPTS or order_pin_attempts >= MAX_PIN_ATTEMPTS:
                raise PinLockedError(
                    "PIN konfirmasi salah. Klaim terkunci setelah 5 kali percobaan salah."
                )
            raise ValidationError("PIN konfirmasi salah. Transaksi tetap AWAITING_HANDSHAKE.")

        now_iso = _iso(now_dt)
        recipient = f"{user['name']} (@{user['handle']})"

        # Guard concurrency: jika request paralel datang saat status CONFIRMATION_RESERVED,
        # JANGAN pernah biarkan jatuh ke cabang non-mint (else)!
        if order_row["handshake_status"] == "CONFIRMATION_RESERVED":
            conn.execute("ROLLBACK")
            raise ValidationError("Konfirmasi sedang diproses. Coba muat ulang beberapa saat lagi.")

        will_mint = (
            claim["role"] == ROLE_CUSTOMER
            and order_row["handshake_status"] == STATUS_AWAITING
        )

        if will_mint:
            # Two-phase outbox: transition to CONFIRMATION_RESERVED + OUTBOX_PENDING.
            locked = conn.execute(
                """
                UPDATE pod_orders
                SET handshake_status = 'CONFIRMATION_RESERVED',
                    chain_sync_status = 'OUTBOX_PENDING'
                WHERE id = ? AND handshake_status = 'AWAITING_HANDSHAKE'
                """,
                (order_row["id"],),
            ).rowcount
            if locked != 1:
                conn.execute("ROLLBACK")
                latest = conn.execute(
                    "SELECT handshake_status FROM pod_orders WHERE id = ?",
                    (order_row["id"],),
                ).fetchone()
                if latest and latest["handshake_status"] == STATUS_CONFIRMED:
                    raise AlreadyClaimedError("Order ini sudah terkonfirmasi.")
                raise ValidationError("Konfirmasi sedang diproses. Coba muat ulang beberapa saat lagi.")
            conn.execute(
                """
                INSERT OR REPLACE INTO solana_outbox
                    (pod_order_id, claim_code, tx_sig, mode, chain_sync_status,
                     outbox_status, created_at, updated_at)
                VALUES (?, ?, NULL, NULL, NULL, 'OUTBOX_PENDING', ?, ?)
                """,
                (order_row["id"], claim_code, now_iso, now_iso),
            )
            conn.execute("COMMIT")
            order_status_after_phase1 = "CONFIRMATION_RESERVED"
        else:
            # Kurir / non-mint: finalisasi langsung dalam transaksi lock ini.
            if order_pin_attempts >= MAX_PIN_ATTEMPTS:
                conn.execute("ROLLBACK")
                raise PinLockedError("Klaim terkunci: terlalu banyak percobaan PIN salah.")
            conn.execute(
                "UPDATE claims SET user_id = ?, recipient_name_or_wallet = ?, claimed_at = ?, failed_pin_attempts = 0 WHERE id = ?",
                (int(user_id), recipient, now_iso, claim["id"]),
            )
            conn.execute(
                "UPDATE pod_orders SET failed_pin_attempts = 0 WHERE id = ?",
                (order_row["id"],),
            )
            conn.execute(
                """
                UPDATE users SET tx_count = tx_count + 1,
                    total_spend_idr = total_spend_idr + CASE WHEN role = 'customer' THEN ? ELSE 0 END
                WHERE id = ?
                """,
                (order_row["amount_idr"], int(user_id)),
            )
            if claim["role"] == ROLE_COURIER:
                conn.execute(
                    "UPDATE pod_orders SET courier_user_id = ? WHERE id = ?",
                    (int(user_id), order_row["id"]),
                )
            _refresh_unlocks(conn, int(user_id), now_dt)
            conn.execute("COMMIT")
            claim_after = get_claim(db_path, claim_code)
            user_after = get_user(db_path, int(user_id))
            # Jika order sudah CONFIRMED_MINTED (mis. kurir klaim setelah pembeli), cetak porsi SPL $POD kurir di Devnet!
            if (
                claim["role"] == ROLE_COURIER
                and order_row["handshake_status"] == STATUS_CONFIRMED
                and solana_client is not None
                and hasattr(solana_client, "mint_to_wallet")
                and user_after.get("wallet_devnet")
            ):
                try:
                    solana_client.mint_to_wallet(
                        user_after["wallet_devnet"],
                        int(claim_after.get("token_amount") or 0),
                        memo_text=f"PODPAY|COURIER|{order_row['order_id']}|block:{order_row['block_number']}",
                    )
                except Exception:
                    pass
            return {
                "claim": claim_after,
                "user": user_after,
                "minted": False,
                "referral_reward": None,
                "progress": unlock_progress(user_after, claim_after["role"], claim_after["created_at"], now_dt),
            }
    except (AlreadyClaimedError, HandshakeExpiredError, ValidationError, UserNotFoundError, PinLockedError):
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    # -------- PHASE 2: Solana DI LUAR lock DB (status CONFIRMATION_RESERVED) --------
    # Siapkan daftar penerima SPL Token $POD Devnet (Konsumen + Toko + Kurir jika sudah diklaim + Kas Protokol)
    spl_recipients: list[dict] = []
    try:
        rconn = connect(db_path)
        try:
            for cl in _claims_for_order(rconn, order_row["id"]):
                amt = int(cl.get("token_amount") or 0)
                if amt <= 0:
                    continue
                if cl["id"] == claim["id"]:
                    w = user.get("wallet_devnet")
                elif cl["role"] == ROLE_PROTOCOL:
                    w = getattr(solana_client, "wallet_address", None)
                else:
                    w = cl.get("user_wallet")
                if w:
                    spl_recipients.append({"wallet": w, "token_amount": amt})
        finally:
            rconn.close()
    except Exception:
        spl_recipients = []

    sol_record = None
    if solana_client is not None:
        try:
            import inspect as _inspect
            recorder = getattr(solana_client, "record_pod_on_devnet", None) or getattr(solana_client, "record_pod_memo", None)
            rec_kwargs = {
                "pod_hash": order_row["pod_hash"],
                "platform": order_row["platform"],
                "order_id": order_row["order_id"],
                "amount_idr": order_row["amount_idr"],
                "tx_mode": order_row["tx_mode"],
                "block_number": order_row["block_number"],
            }
            try:
                sig = _inspect.signature(recorder)
                if "recipients" in sig.parameters or any(
                    p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    rec_kwargs["recipients"] = spl_recipients
            except Exception:
                pass
            sol_record = recorder(**rec_kwargs)
        except Exception:
            sol_record = {"tx_sig": simulated_signature(order_row["pod_hash"]), "mode": "simulated"}
    else:
        sol_record = {"tx_sig": simulated_signature(order_row["pod_hash"]), "mode": "simulated"}
    solana_tx_sig, chain_sync_status = _classify_chain_sync(sol_record, order_row["pod_hash"])
    solana_mode = "devnet" if chain_sync_status == "ONCHAIN_CONFIRMED" else "simulated"

    # -------- PHASE 3: Finalisasi minting atomik (inside BEGIN IMMEDIATE) --------
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        claim_now = _fetch_claim(conn, claim_code)
        order_now = conn.execute("SELECT * FROM pod_orders WHERE id = ?", (claim_now["pod_order_id"],)).fetchone()
        if _expire_order_row(conn, order_now, now_dt):
            conn.execute("COMMIT")
            raise HandshakeExpiredError("Handshake kedaluwarsa (EXPIRED): token menjadi orphaned dan tidak ter-mint.")
        if order_now["handshake_status"] == STATUS_CONFIRMED:
            # Sudah final (idempotent) - jangan kirim/mint ulang.
            conn.execute("ROLLBACK")
            claim_after = get_claim(db_path, claim_code)
            user_after = get_user(db_path, int(user_id))
            return {
                "claim": claim_after,
                "user": user_after,
                "minted": False,
                "referral_reward": None,
                "progress": unlock_progress(user_after, claim_after["role"], claim_after["created_at"], now_dt),
            }
        if claim_now["claimed_at"] is not None:
            conn.execute("ROLLBACK")
            raise AlreadyClaimedError("Kode klaim ini sudah pernah diklaim.")
        # Safety: jika status bukan CONFIRMATION_RESERVED (dibelah request lain).
        if order_now["handshake_status"] != STATUS_AWAITING and order_now["handshake_status"] != "CONFIRMATION_RESERVED":
            conn.execute("ROLLBACK")
            raise ValidationError("Order tidak dalam status yang dapat dikonfirmasi.")

        now_iso = _iso(now_dt)
        recipient = f"{user['name']} (@{user['handle']})"
        conn.execute(
            "UPDATE claims SET user_id = ?, recipient_name_or_wallet = ?, claimed_at = ?, failed_pin_attempts = 0 WHERE id = ?",
            (int(user_id), recipient, now_iso, claim_now["id"]),
        )
        conn.execute(
            """
            UPDATE users SET tx_count = tx_count + 1,
                total_spend_idr = total_spend_idr + CASE WHEN role = 'customer' THEN ? ELSE 0 END
            WHERE id = ?
            """,
            (order_now["amount_idr"], int(user_id)),
        )
        # finalize_reserved_supply: reserved → minted (jumlah token dari semua claim order)
        order_mint_total = conn.execute(
            "SELECT COALESCE(SUM(token_amount), 0) FROM claims WHERE pod_order_id = ?",
            (order_now["id"],),
        ).fetchone()[0]
        finalize_reserved_supply(conn, int(order_mint_total))
        conn.execute(
            """
            UPDATE pod_orders SET handshake_status = 'CONFIRMED_MINTED',
                confirmed_at = ?, customer_user_id = ?,
                solana_tx_sig = ?, solana_mode = ?, chain_sync_status = ?,
                failed_pin_attempts = 0
            WHERE id = ?
            """,
            (now_iso, int(user_id), solana_tx_sig, solana_mode, chain_sync_status, order_now["id"]),
        )
        conn.execute(
            """
            UPDATE claims SET claimed_at = ?
            WHERE pod_order_id = ? AND role IN ('merchant', 'protocol')
              AND claimed_at IS NULL
            """,
            (now_iso, order_now["id"]),
        )
        # Update solana_outbox: queued → SENT/CONFIRMED.
        outbox_status = "CONFIRMED" if chain_sync_status == "ONCHAIN_CONFIRMED" else "SENT"
        conn.execute(
            """
            UPDATE solana_outbox
            SET tx_sig = ?, mode = ?, chain_sync_status = ?, outbox_status = ?,
                updated_at = ?
            WHERE pod_order_id = ? AND outbox_status = 'OUTBOX_PENDING'
            """,
            (solana_tx_sig, solana_mode, chain_sync_status, outbox_status,
             now_iso, order_now["id"]),
        )
        referral_reward = _apply_referral_reward_on_mint(
            conn, order_row=order_now, confirming_user_id=int(user_id), now_iso=now_iso,
        )
        _refresh_unlocks(conn, int(user_id), now_dt)
        conn.execute("COMMIT")
    except (AlreadyClaimedError, HandshakeExpiredError, ValidationError):
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    claim_after = get_claim(db_path, claim_code)
    user_after = get_user(db_path, int(user_id))
    return {
        "claim": claim_after,
        "user": user_after,
        "minted": True,
        "referral_reward": referral_reward,
        "progress": unlock_progress(user_after, claim_after["role"], claim_after["created_at"], now_dt),
    }

def get_order_result(db_path: str | Path, order_id: int, *, merchant_id: int | None = None) -> dict | None:
    """Ambil hasil order dalam bentuk yang sama dengan create_pod (untuk PRG render)."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        row = conn.execute(
            """
            SELECT o.*, m.nama_toko
            FROM pod_orders o
            JOIN merchants m ON m.id = o.merchant_id
            WHERE o.id = ?
            """,
            (int(order_id),),
        ).fetchone()
        if row is None:
            return None
        if merchant_id is not None and int(row["merchant_id"]) != int(merchant_id):
            return None
        order = _order_dict(conn, row, with_claims=True)
        claims = order.get("claims", [])
        by_role = {c["role"]: c for c in claims}
        split = {c["role"]: c["token_amount"] for c in claims}
        return {
            "order": order,
            "split": split,
            "claims": claims,
            "customer_claim": by_role.get(ROLE_CUSTOMER),
            "courier_claim": by_role.get(ROLE_COURIER),
            "merchant_claim": by_role.get(ROLE_MERCHANT),
            "protocol_claim": by_role.get(ROLE_PROTOCOL),
            "merchant": get_merchant(db_path, int(row["merchant_id"])),
        }
    finally:
        conn.close()


def get_idempotent_order_id(db_path: str | Path, idempotency_key: str, merchant_id: int) -> int | None:
    key = str(idempotency_key or "").strip()
    if not key:
        return None
    init_db(db_path)
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT order_id FROM order_idempotency_keys WHERE idempotency_key = ? AND merchant_id = ?",
            (key, int(merchant_id)),
        ).fetchone()
        return int(row["order_id"]) if row else None
    finally:
        conn.close()


def save_idempotent_order(db_path: str | Path, idempotency_key: str, merchant_id: int, order_id: int) -> None:
    key = str(idempotency_key or "").strip()
    if not key:
        return
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute(
            """
            INSERT OR IGNORE INTO order_idempotency_keys
                (idempotency_key, merchant_id, order_id, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (key, int(merchant_id), int(order_id), utcnow_iso()),
        )
    finally:
        conn.close()
