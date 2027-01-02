"""Layanan inti POD-Delivery V2.0 (Hyper-Local Native Food Delivery · 0% Komisi).

Mencakup:
- Pengaturan Warung (Buka/Tutup, Lokasi Peta GPS, WA, Info QRIS/Transfer)
- Katalog Menu Warung (Tambah, Toggle Tersedia/Habis, Hapus)
- Perhitungan Jarak (Haversine x 1.3) & Ongkir Otomatis (Rp5.000 / Rp8.000 / +Rp2.000 per km, 0% potongan kurir)
- Pemesanan Konsumen (Antar Kurir / Ambil Sendiri · COD / QRIS Warung)
- Alur Warung (Terima & Masak -> Siap Diambil / Tolak)
- Bursa Order & Antaran Aktif Kurir (Online/Offline, Ambil Order atomik, Handshake 1 Pickup PIN, Google Maps Motor)
- Konfirmasi Terima Konsumen (Handshake 2 Delivery PIN -> otomatis catat reward PoD bila memenuhi syarat)
"""
from __future__ import annotations

import math
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from pod_core import pod_service
from pod_core.database import connect, init_db, utcnow_iso
from pod_core.pod_service import ValidationError

DEFAULT_FLAT_FEE_IDR = 6_000
ROAD_FACTOR = 1.3


def normalize_wa_number(raw: str | None) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if not digits:
        return ""
    if digits.startswith("0"):
        return "62" + digits[1:]
    if digits.startswith("8"):
        return "62" + digits
    return digits


def estimate_road_km(
    lat1: float | None, lng1: float | None, lat2: float | None, lng2: float | None
) -> Optional[float]:
    """Hitung estimasi jarak jalan raya (km) via Haversine x 1.3 (Gratis Rp0 tanpa API Key)."""
    if None in (lat1, lng1, lat2, lng2):
        return None
    try:
        r = 6371.0
        p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
        dp = math.radians(float(lat2) - float(lat1))
        dl = math.radians(float(lng2) - float(lng1))
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        straight_km = 2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
        return round(straight_km * ROAD_FACTOR, 2)
    except Exception:
        return None


def calculate_delivery_fee(
    store_lat: float | None,
    store_lng: float | None,
    cust_lat: float | None,
    cust_lng: float | None,
    fulfillment_type: str = "DELIVERY",
) -> tuple[Optional[float], int]:
    """Hitung (distance_km, ongkir_idr). 100% ongkir masuk ke kantong kurir (0% potongan)."""
    if str(fulfillment_type).upper() == "PICKUP":
        return (0.0, 0)
    dist = estimate_road_km(store_lat, store_lng, cust_lat, cust_lng)
    if dist is None:
        return (None, DEFAULT_FLAT_FEE_IDR)
    if dist <= 2.0:
        return (dist, 5_000)
    if dist <= 4.0:
        return (dist, 8_000)
    extra_km = math.ceil(dist - 4.0)
    return (dist, 8_000 + extra_km * 2_000)


def _gen_pin4() -> str:
    return f"{secrets.randbelow(10_000):04d}"


def _gen_order_code() -> str:
    stamp = datetime.now(timezone.utc).strftime("%m%d")
    return f"PD-{stamp}-{secrets.token_hex(2).upper()}"


# ---------------------------------------------------------------------------
# Merchant Store Settings & Menu CRUD
# ---------------------------------------------------------------------------
def update_store_settings(
    db_path: str | Path,
    *,
    merchant_id: int,
    is_open: bool | None = None,
    store_address: str | None = None,
    store_lat: float | None = None,
    store_lng: float | None = None,
    whatsapp_number: str | None = None,
    payment_info: str | None = None,
) -> dict:
    init_db(db_path)
    conn = connect(db_path)
    try:
        fields = []
        vals: list[Any] = []
        if is_open is not None:
            fields.append("is_open = ?")
            vals.append(1 if is_open else 0)
        if store_address is not None:
            fields.append("store_address = ?")
            vals.append(store_address.strip()[:240])
        if store_lat is not None and store_lng is not None:
            fields.append("store_lat = ?")
            fields.append("store_lng = ?")
            vals.extend([float(store_lat), float(store_lng)])
        if whatsapp_number is not None:
            fields.append("whatsapp_number = ?")
            vals.append(whatsapp_number.strip()[:30])
        if payment_info is not None:
            fields.append("payment_info = ?")
            vals.append(payment_info.strip()[:240])
        if fields:
            vals.append(int(merchant_id))
            conn.execute(f"UPDATE merchants SET {', '.join(fields)} WHERE id = ?", vals)
        row = conn.execute("SELECT * FROM merchants WHERE id = ?", (int(merchant_id),)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def list_menu_items(db_path: str | Path, merchant_id: int, *, only_available: bool = False) -> List[dict]:
    init_db(db_path)
    conn = connect(db_path)
    try:
        sql = "SELECT * FROM menu_items WHERE merchant_id = ?"
        if only_available:
            sql += " AND is_available = 1"
        sql += " ORDER BY is_available DESC, id DESC"
        rows = conn.execute(sql, (int(merchant_id),)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def create_menu_item(
    db_path: str | Path,
    *,
    merchant_id: int,
    name: str,
    price_idr: int,
    description: str = "",
) -> dict:
    init_db(db_path)
    clean_name = str(name or "").strip()
    if len(clean_name) < 2 or len(clean_name) > 80:
        raise ValidationError("Nama menu wajib diisi (2-80 karakter).")
    try:
        price = int(price_idr)
    except (TypeError, ValueError) as exc:
        raise ValidationError("Harga menu harus berupa angka Rupiah.") from exc
    if price < 1_000 or price > 5_000_000:
        raise ValidationError("Harga menu harus antara Rp1.000 - Rp5.000.000.")
    desc = str(description or "").strip()[:160]
    conn = connect(db_path)
    try:
        cur = conn.execute(
            """
            INSERT INTO menu_items (merchant_id, name, price_idr, description, is_available, created_at)
            VALUES (?, ?, ?, ?, 1, ?)
            """,
            (int(merchant_id), clean_name, price, desc, utcnow_iso()),
        )
        row = conn.execute("SELECT * FROM menu_items WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def toggle_menu_item(db_path: str | Path, *, merchant_id: int, item_id: int, is_available: bool) -> bool:
    init_db(db_path)
    conn = connect(db_path)
    try:
        cur = conn.execute(
            "UPDATE menu_items SET is_available = ? WHERE id = ? AND merchant_id = ?",
            (1 if is_available else 0, int(item_id), int(merchant_id)),
        )
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_menu_item(db_path: str | Path, *, merchant_id: int, item_id: int) -> bool:
    init_db(db_path)
    conn = connect(db_path)
    try:
        cur = conn.execute(
            "DELETE FROM menu_items WHERE id = ? AND merchant_id = ?",
            (int(item_id), int(merchant_id)),
        )
        return cur.rowcount > 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Customer Location & Open Store Catalog
# ---------------------------------------------------------------------------
def update_user_location(
    db_path: str | Path,
    *,
    user_id: int,
    default_address: str,
    default_lat: float | None,
    default_lng: float | None,
    whatsapp_number: str = "",
) -> dict:
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute(
            """
            UPDATE users
            SET default_address = ?,
                default_lat = COALESCE(?, default_lat),
                default_lng = COALESCE(?, default_lng),
                whatsapp_number = CASE WHEN ? != '' THEN ? ELSE whatsapp_number END
            WHERE id = ?
            """,
            (
                default_address.strip()[:240],
                float(default_lat) if default_lat is not None else None,
                float(default_lng) if default_lng is not None else None,
                whatsapp_number.strip()[:30],
                whatsapp_number.strip()[:30],
                int(user_id),
            ),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
        return pod_service.public_user(dict(row)) if row else {}
    finally:
        conn.close()


def list_open_stores_with_menus(
    db_path: str | Path,
    *,
    cust_lat: float | None = None,
    cust_lng: float | None = None,
) -> List[dict]:
    """Daftar warung yang sedang BUKA dan memiliki minimal 1 menu tersedia + estimasi jarak & ongkir."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        merchants = conn.execute(
            """
            SELECT m.*, u.handle AS merchant_handle
            FROM merchants m
            LEFT JOIN users u ON u.id = m.user_id
            WHERE COALESCE(m.is_open, 1) = 1
            ORDER BY m.id DESC
            """
        ).fetchall()
        stores: List[dict] = []
        for m in merchants:
            md = dict(m)
            items = [
                dict(it)
                for it in conn.execute(
                    "SELECT * FROM menu_items WHERE merchant_id = ? AND is_available = 1 ORDER BY id DESC",
                    (md["id"],),
                ).fetchall()
            ]
            if not items:
                continue
            dist_km, est_fee = calculate_delivery_fee(
                md.get("store_lat"), md.get("store_lng"), cust_lat, cust_lng, "DELIVERY"
            )
            md["menu_items"] = items
            md["distance_km"] = dist_km
            md["estimated_fee_idr"] = est_fee
            md["wa_link_number"] = normalize_wa_number(md.get("whatsapp_number") or md.get("merchant_handle"))
            stores.append(md)
        stores.sort(key=lambda s: (s["distance_km"] is None, s["distance_km"] or 999.0))
        return stores
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Delivery Orders (Create, Hydrate, Lifecycle)
# ---------------------------------------------------------------------------
def _hydrate_orders(conn, rows) -> List[dict]:
    out: List[dict] = []
    for r in rows:
        d = dict(r)
        items = [
            dict(it)
            for it in conn.execute(
                "SELECT * FROM delivery_order_items WHERE delivery_order_id = ? ORDER BY id ASC",
                (d["id"],),
            ).fetchall()
        ]
        d["items"] = items
        d["items_summary"] = ", ".join(f"{it['qty']}x {it['item_name']}" for it in items)
        d["merchant_wa"] = normalize_wa_number(d.get("merchant_whatsapp") or d.get("merchant_handle"))
        d["customer_wa"] = normalize_wa_number(d.get("customer_whatsapp") or d.get("customer_handle"))
        d["courier_wa"] = normalize_wa_number(d.get("courier_whatsapp") or d.get("courier_handle"))
        # Estimasi bonus POD (1 POD per Rp1.000 subtotal; Kurir 30%, Pembeli 50% delivery / 65% pickup)
        est_total_pod = max(1, int(d["subtotal_idr"]) // 1_000)
        d["est_courier_pod"] = max(1, int(round(est_total_pod * 0.30))) if d["fulfillment_type"] == "DELIVERY" else 0
        d["est_customer_pod"] = max(1, int(round(est_total_pod * (0.50 if d["fulfillment_type"] == "DELIVERY" else 0.65))))
        out.append(d)
    return out


_ORDER_JOIN_SELECT = """
SELECT o.*,
       m.nama_toko AS merchant_name,
       m.store_address AS merchant_address,
       m.store_lat AS merchant_lat,
       m.store_lng AS merchant_lng,
       m.whatsapp_number AS merchant_whatsapp,
       m.payment_info AS merchant_payment_info,
       mu.handle AS merchant_handle,
       cu.name AS customer_name,
       cu.handle AS customer_handle,
       du.name AS courier_name,
       du.handle AS courier_handle,
       du.whatsapp_number AS courier_whatsapp
FROM delivery_orders o
JOIN merchants m ON m.id = o.merchant_id
LEFT JOIN users mu ON mu.id = m.user_id
JOIN users cu ON cu.id = o.customer_user_id
LEFT JOIN users du ON du.id = o.courier_user_id
"""


def create_delivery_order(
    db_path: str | Path,
    *,
    customer_user_id: int,
    merchant_id: int,
    items: List[Dict[str, int]],
    fulfillment_type: str = "DELIVERY",
    payment_method: str = "COD",
    delivery_address: str = "",
    delivery_lat: float | None = None,
    delivery_lng: float | None = None,
    delivery_notes: str = "",
    customer_whatsapp: str = "",
) -> dict:
    init_db(db_path)
    ftype = str(fulfillment_type or "DELIVERY").upper()
    if ftype not in ("DELIVERY", "PICKUP"):
        raise ValidationError("Tipe pengiriman harus DELIVERY atau PICKUP.")
    pmethod = str(payment_method or "COD").upper()
    if pmethod not in ("COD", "QRIS_DIRECT"):
        raise ValidationError("Metode bayar harus COD atau QRIS_DIRECT.")
    if not items:
        raise ValidationError("Keranjang masih kosong. Pilih minimal 1 menu.")

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        m_row = conn.execute("SELECT * FROM merchants WHERE id = ?", (int(merchant_id),)).fetchone()
        if not m_row:
            conn.execute("ROLLBACK")
            raise ValidationError("Warung tidak ditemukan.")
        if not int(m_row["is_open"] if m_row["is_open"] is not None else 1):
            conn.execute("ROLLBACK")
            raise ValidationError("Maaf, warung ini sedang TUTUP.")

        u_row = conn.execute("SELECT * FROM users WHERE id = ?", (int(customer_user_id),)).fetchone()
        if not u_row:
            conn.execute("ROLLBACK")
            raise ValidationError("Akun konsumen tidak ditemukan.")

        addr = str(delivery_address or u_row["default_address"] or "").strip()[:240]
        if ftype == "DELIVERY" and len(addr) < 4:
            conn.execute("ROLLBACK")
            raise ValidationError("Alamat antar wajib diisi untuk pengiriman kurir.")

        lat = float(delivery_lat) if delivery_lat is not None else u_row["default_lat"]
        lng = float(delivery_lng) if delivery_lng is not None else u_row["default_lng"]
        wa = str(customer_whatsapp or u_row["whatsapp_number"] or u_row["handle"] or "").strip()[:30]

        resolved_lines = []
        subtotal = 0
        for req in items:
            mid = int(req.get("menu_item_id") or 0)
            qty = int(req.get("qty") or 0)
            if qty <= 0 or qty > 50:
                continue
            it = conn.execute(
                "SELECT * FROM menu_items WHERE id = ? AND merchant_id = ? AND is_available = 1",
                (mid, int(merchant_id)),
            ).fetchone()
            if not it:
                conn.execute("ROLLBACK")
                raise ValidationError("Salah satu menu sudah habis atau tidak tersedia.")
            line_total = int(it["price_idr"]) * qty
            subtotal += line_total
            resolved_lines.append((it["id"], it["name"], int(it["price_idr"]), qty, line_total))

        if not resolved_lines or subtotal <= 0:
            conn.execute("ROLLBACK")
            raise ValidationError("Pilih minimal 1 menu yang valid.")

        dist_km, fee_idr = calculate_delivery_fee(
            m_row["store_lat"], m_row["store_lng"], lat, lng, ftype
        )
        total_idr = subtotal + fee_idr
        order_code = _gen_order_code()
        pickup_pin = _gen_pin4()
        delivery_pin = _gen_pin4()
        now = utcnow_iso()

        cur = conn.execute(
            """
            INSERT INTO delivery_orders (
                order_code, merchant_id, customer_user_id, fulfillment_type, payment_method,
                subtotal_idr, distance_km, delivery_fee_idr, total_idr,
                delivery_address, delivery_lat, delivery_lng, delivery_notes,
                customer_whatsapp, status, pickup_pin, delivery_pin, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING_MERCHANT', ?, ?, ?)
            """,
            (
                order_code, int(merchant_id), int(customer_user_id), ftype, pmethod,
                subtotal, dist_km, fee_idr, total_idr,
                addr, lat, lng, str(delivery_notes or "").strip()[:180],
                wa, pickup_pin, delivery_pin, now,
            ),
        )
        oid = cur.lastrowid
        for menu_id, item_name, unit_price, qty, line_total in resolved_lines:
            conn.execute(
                """
                INSERT INTO delivery_order_items
                    (delivery_order_id, menu_item_id, item_name, unit_price_idr, qty, line_total_idr)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (oid, menu_id, item_name, unit_price, qty, line_total),
            )
        conn.execute("COMMIT")
        row = conn.execute(_ORDER_JOIN_SELECT + " WHERE o.id = ?", (oid,)).fetchone()
        return _hydrate_orders(conn, [row])[0]
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def list_merchant_delivery_orders(db_path: str | Path, merchant_id: int, limit: int = 30) -> List[dict]:
    init_db(db_path)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            _ORDER_JOIN_SELECT
            + " WHERE o.merchant_id = ? ORDER BY CASE WHEN o.status IN ('PENDING_MERCHANT','PREPARING','READY_FOR_PICKUP','ON_DELIVERY') THEN 0 ELSE 1 END, o.id DESC LIMIT ?",
            (int(merchant_id), int(limit)),
        ).fetchall()
        return _hydrate_orders(conn, rows)
    finally:
        conn.close()


def list_customer_delivery_orders(db_path: str | Path, customer_user_id: int, limit: int = 30) -> List[dict]:
    init_db(db_path)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            _ORDER_JOIN_SELECT
            + " WHERE o.customer_user_id = ? ORDER BY CASE WHEN o.status NOT IN ('COMPLETED','CANCELLED') THEN 0 ELSE 1 END, o.id DESC LIMIT ?",
            (int(customer_user_id), int(limit)),
        ).fetchall()
        return _hydrate_orders(conn, rows)
    finally:
        conn.close()


def merchant_update_order_status(
    db_path: str | Path, *, merchant_id: int, order_id: int, action: str, reason: str = ""
) -> dict:
    init_db(db_path)
    act = str(action or "").lower()
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM delivery_orders WHERE id = ? AND merchant_id = ?",
            (int(order_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValidationError("Pesanan tidak ditemukan.")
        cur_status = row["status"]
        if act == "accept":
            if cur_status != "PENDING_MERCHANT":
                raise ValidationError("Pesanan sudah diproses sebelumnya.")
            conn.execute(
                "UPDATE delivery_orders SET status = 'PREPARING', accepted_at = ? WHERE id = ?",
                (utcnow_iso(), int(order_id)),
            )
        elif act == "ready":
            if cur_status not in ("PENDING_MERCHANT", "PREPARING"):
                raise ValidationError("Pesanan tidak bisa ditandai siap.")
            conn.execute(
                "UPDATE delivery_orders SET status = 'READY_FOR_PICKUP', accepted_at = COALESCE(accepted_at, ?) WHERE id = ?",
                (utcnow_iso(), int(order_id)),
            )
        elif act == "reject":
            if cur_status in ("ON_DELIVERY", "COMPLETED", "CANCELLED"):
                raise ValidationError("Pesanan sudah diantar/selesai dan tidak dapat dibatalkan.")
            conn.execute(
                "UPDATE delivery_orders SET status = 'CANCELLED', cancelled_reason = ? WHERE id = ?",
                (str(reason or "Ditolak warung").strip()[:120], int(order_id)),
            )
        else:
            raise ValidationError("Aksi tidak valid.")
        updated = conn.execute(_ORDER_JOIN_SELECT + " WHERE o.id = ?", (int(order_id),)).fetchone()
        return _hydrate_orders(conn, [updated])[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Courier Online, Bursa Order & Active Delivery
# ---------------------------------------------------------------------------
def set_courier_online(db_path: str | Path, user_id: int, is_online: bool) -> bool:
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute(
            "UPDATE users SET is_online = ? WHERE id = ? AND role = 'courier'",
            (1 if is_online else 0, int(user_id)),
        )
        return bool(is_online)
    finally:
        conn.close()


def list_available_bursa_orders(db_path: str | Path, limit: int = 25) -> List[dict]:
    init_db(db_path)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            _ORDER_JOIN_SELECT
            + " WHERE o.fulfillment_type = 'DELIVERY' AND o.courier_user_id IS NULL AND o.status IN ('PREPARING', 'READY_FOR_PICKUP') ORDER BY o.id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return _hydrate_orders(conn, rows)
    finally:
        conn.close()


def list_courier_active_orders(db_path: str | Path, courier_user_id: int) -> List[dict]:
    init_db(db_path)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            _ORDER_JOIN_SELECT
            + " WHERE o.courier_user_id = ? AND o.status IN ('PREPARING', 'READY_FOR_PICKUP', 'ON_DELIVERY') ORDER BY o.id DESC",
            (int(courier_user_id),),
        ).fetchall()
        return _hydrate_orders(conn, rows)
    finally:
        conn.close()


def courier_claim_delivery_order(db_path: str | Path, *, courier_user_id: int, order_id: int) -> dict:
    """Klaim order secara atomik agar 1 order tidak bisa diambil 2 kurir sekaligus."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM delivery_orders WHERE id = ?", (int(order_id),)).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            raise ValidationError("Order tidak ditemukan.")
        if row["fulfillment_type"] != "DELIVERY":
            conn.execute("ROLLBACK")
            raise ValidationError("Order ini adalah Ambil Sendiri (Pick-up), tidak butuh kurir.")
        if row["status"] not in ("PREPARING", "READY_FOR_PICKUP"):
            conn.execute("ROLLBACK")
            raise ValidationError("Order sudah tidak tersedia di bursa.")
        if row["courier_user_id"] is not None:
            conn.execute("ROLLBACK")
            raise ValidationError("Maaf, order ini barusan diambil kurir lain.")
        conn.execute(
            "UPDATE delivery_orders SET courier_user_id = ? WHERE id = ?",
            (int(courier_user_id), int(order_id)),
        )
        conn.execute("COMMIT")
        updated = conn.execute(_ORDER_JOIN_SELECT + " WHERE o.id = ?", (int(order_id),)).fetchone()
        return _hydrate_orders(conn, [updated])[0]
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def courier_confirm_pickup(
    db_path: str | Path, *, courier_user_id: int, order_id: int, pickup_pin: str
) -> dict:
    """Handshake 1 (Warung -> Kurir): verifikasi 4-digit Pickup PIN dari layar warung -> status ON_DELIVERY."""
    init_db(db_path)
    pin = str(pickup_pin or "").strip()
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM delivery_orders WHERE id = ? AND courier_user_id = ?",
            (int(order_id), int(courier_user_id)),
        ).fetchone()
        if not row:
            raise ValidationError("Antaran tidak ditemukan pada akun kurir Anda.")
        if row["status"] not in ("PREPARING", "READY_FOR_PICKUP"):
            raise ValidationError("Status pesanan bukan menunggu penjemputan.")
        if pin != str(row["pickup_pin"]):
            raise ValidationError("PIN Ambil dari Warung salah. Cek 4 digit PIN di HP Warung.")
        conn.execute(
            "UPDATE delivery_orders SET status = 'ON_DELIVERY', picked_up_at = ? WHERE id = ?",
            (utcnow_iso(), int(order_id)),
        )
        updated = conn.execute(_ORDER_JOIN_SELECT + " WHERE o.id = ?", (int(order_id),)).fetchone()
        return _hydrate_orders(conn, [updated])[0]
    finally:
        conn.close()


def customer_confirm_received(
    db_path: str | Path,
    *,
    customer_user_id: int,
    order_id: int,
    delivery_pin: str,
    solana_client=None,
) -> dict:
    """Handshake 2 (Kurir/Warung -> Pembeli): verifikasi 4-digit Delivery PIN -> COMPLETED + mint $POD otomatis!"""
    init_db(db_path)
    pin = str(delivery_pin or "").strip()
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM delivery_orders WHERE id = ? AND customer_user_id = ?",
            (int(order_id), int(customer_user_id)),
        ).fetchone()
        if not row:
            raise ValidationError("Pesanan tidak ditemukan.")
        if row["status"] == "COMPLETED":
            raise ValidationError("Pesanan ini sudah dikonfirmasi selesai.")
        if row["fulfillment_type"] == "DELIVERY" and row["status"] != "ON_DELIVERY":
            raise ValidationError("Pesanan belum dijemput/diantar kurir.")
        if row["fulfillment_type"] == "PICKUP" and row["status"] not in ("PREPARING", "READY_FOR_PICKUP"):
            raise ValidationError("Pesanan belum siap diambil di warung.")
        if pin != str(row["delivery_pin"]):
            raise ValidationError("PIN Terima salah. Minta 4 digit PIN dari Kurir / Warung.")

        conn.execute(
            "UPDATE delivery_orders SET status = 'COMPLETED', completed_at = ? WHERE id = ?",
            (utcnow_iso(), int(order_id)),
        )
        order_dict = dict(row)
    finally:
        conn.close()

    # Coba cetak blok PoD & reward $POD otomatis (aman: jika nominal < min atau kuota penuh, order tetap COMPLETED!)
    # - Mode DELIVERY (dengan Kurir): 4-Way Split Makanan (50/30/15/5) + POD Ongkir Jarak 80/20 (Cap Rp20.000 / 10 km)
    # - Mode PICKUP (Ambil Sendiri): 3-Way Split Walk-in (65/25/10)
    minted_pod = 0
    minted_courier_pod = 0
    pod_order_id = None
    try:
        if int(order_dict["subtotal_idr"]) >= pod_service.MIN_AMOUNT_IDR:
            is_courier_delivery = (
                order_dict.get("fulfillment_type") == "DELIVERY"
                and order_dict.get("courier_user_id") is not None
            )
            if is_courier_delivery:
                created = pod_service.create_pod(
                    db_path,
                    merchant_id=int(order_dict["merchant_id"]),
                    tx_mode=pod_service.TX_DELIVERY,
                    platform=pod_service.PLATFORM_POD_DELIVERY,
                    order_id=order_dict["order_code"],
                    pickup_pin=str(order_dict["delivery_pin"]),
                    amount_idr=int(order_dict["subtotal_idr"]),
                    delivery_fee_idr=int(order_dict.get("delivery_fee_idr") or 0),
                    order_note=(
                        f"POD-Delivery {order_dict['order_code']} · "
                        f"{order_dict.get('distance_km') or 0} km · "
                        f"Ongkir Rp{int(order_dict.get('delivery_fee_idr') or 0):,}"
                    ),
                    solana_client=solana_client,
                )
            else:
                created = pod_service.create_pod(
                    db_path,
                    merchant_id=int(order_dict["merchant_id"]),
                    tx_mode=pod_service.TX_WALKIN,
                    platform=None,
                    order_id=order_dict["order_code"],
                    pickup_pin=None,
                    amount_idr=int(order_dict["subtotal_idr"]),
                    order_note=f"POD-Delivery PICKUP ({order_dict['order_code']})",
                    solana_client=solana_client,
                )
            cust_claim = created.get("customer_claim") or {}
            cour_claim = created.get("courier_claim") or {}
            dyn_pin = created["order"]["pickup_pin"]
            if cust_claim.get("claim_code"):
                pod_service.confirm_claim(
                    db_path,
                    cust_claim["claim_code"],
                    user_id=int(customer_user_id),
                    confirmation_pin=dyn_pin,
                    solana_client=solana_client,
                )
                pod_order_id = created["order"]["id"]
                minted_pod = int(cust_claim.get("token_amount") or 0)
                if is_courier_delivery and cour_claim.get("claim_code"):
                    pod_service.confirm_claim(
                        db_path,
                        cour_claim["claim_code"],
                        user_id=int(order_dict["courier_user_id"]),
                        confirmation_pin=dyn_pin,
                        solana_client=solana_client,
                    )
                    minted_courier_pod = int(cour_claim.get("token_amount") or 0)
                c2 = connect(db_path)
                try:
                    c2.execute(
                        "UPDATE delivery_orders SET pod_order_id = ? WHERE id = ?",
                        (int(pod_order_id), int(order_id)),
                    )
                finally:
                    c2.close()
    except Exception:
        pass

    conn2 = connect(db_path)
    try:
        updated = conn2.execute(_ORDER_JOIN_SELECT + " WHERE o.id = ?", (int(order_id),)).fetchone()
        res = _hydrate_orders(conn2, [updated])[0]
        res["minted_customer_pod"] = minted_pod
        res["minted_courier_pod"] = minted_courier_pod
        return res
    finally:
        conn2.close()


def courier_delivery_earnings(db_path: str | Path, courier_user_id: int) -> dict:
    init_db(db_path)
    conn = connect(db_path)
    try:
        row = conn.execute(
            """
            SELECT COUNT(*) AS completed_count,
                   COALESCE(SUM(delivery_fee_idr), 0) AS total_fee_idr
            FROM delivery_orders
            WHERE courier_user_id = ? AND status = 'COMPLETED'
            """,
            (int(courier_user_id),),
        ).fetchone()
        return {
            "completed_count": int(row["completed_count"] or 0),
            "total_fee_idr": int(row["total_fee_idr"] or 0),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Aturan Cancel Aman (Anti-Rugi Warung & Kurir)
# ---------------------------------------------------------------------------
def customer_cancel_delivery_order(
    db_path: str | Path, *, customer_user_id: int, order_id: int, reason: str = ""
) -> dict:
    """Pembeli hanya boleh membatalkan saat status masih PENDING_MERCHANT (belum dimasak)."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM delivery_orders WHERE id = ? AND customer_user_id = ?",
            (int(order_id), int(customer_user_id)),
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            raise ValidationError("Pesanan tidak ditemukan.")
        if row["status"] != "PENDING_MERCHANT":
            conn.execute("ROLLBACK")
            raise ValidationError(
                "Pesanan sudah diterima/dimasak warung atau diantar kurir — tidak bisa dibatalkan sepihak."
            )
        cancel_text = str(reason or "Dibatalkan pembeli sebelum dimasak").strip()[:120]
        conn.execute(
            "UPDATE delivery_orders SET status = 'CANCELLED', cancelled_reason = ? WHERE id = ?",
            (cancel_text, int(order_id)),
        )
        conn.execute("COMMIT")
        updated = conn.execute(_ORDER_JOIN_SELECT + " WHERE o.id = ?", (int(order_id),)).fetchone()
        return _hydrate_orders(conn, [updated])[0]
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def courier_cancel_delivery_order(
    db_path: str | Path, *, courier_user_id: int, order_id: int
) -> dict:
    """Kurir boleh melepas order kembali ke Bursa HANYA sebelum jemput (belum Handshake 1)."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM delivery_orders WHERE id = ? AND courier_user_id = ?",
            (int(order_id), int(courier_user_id)),
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            raise ValidationError("Antaran tidak ditemukan pada akun kurir Anda.")
        if row["status"] not in ("PREPARING", "READY_FOR_PICKUP"):
            conn.execute("ROLLBACK")
            raise ValidationError(
                "Makanan sudah diambil (Handshake 1 selesai) — wajib diantar sampai pembeli."
            )
        conn.execute(
            "UPDATE delivery_orders SET courier_user_id = NULL WHERE id = ?",
            (int(order_id),),
        )
        conn.execute("COMMIT")
        updated = conn.execute(_ORDER_JOIN_SELECT + " WHERE o.id = ?", (int(order_id),)).fetchone()
        return _hydrate_orders(conn, [updated])[0]
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Dompet Rupiah (Rp) Terpadu untuk 3 Peran + Profil & Rekening Tujuan
# ---------------------------------------------------------------------------
PAYOUT_PROVIDERS = ("DANA", "GoPay", "OVO", "BRI", "BCA", "BNI", "Mandiri", "QRIS")


def get_rupiah_wallet_summary(
    db_path: str | Path,
    *,
    user_id: int,
    role: str,
    merchant_id: Optional[int] = None,
    limit: int = 25,
) -> dict:
    """Rekap Dompet Rupiah real-time (Selesai / Pending / Batal + Riwayat Mutasi) untuk ke-3 pihak."""
    init_db(db_path)
    conn = connect(db_path)
    try:
        if role == "merchant" and merchant_id is not None:
            rows = conn.execute(
                _ORDER_JOIN_SELECT + " WHERE o.merchant_id = ? ORDER BY o.id DESC LIMIT ?",
                (int(merchant_id), int(limit)),
            ).fetchall()
            agg = conn.execute(
                """
                SELECT
                  COALESCE(SUM(CASE WHEN status = 'COMPLETED' THEN subtotal_idr ELSE 0 END), 0) AS completed_idr,
                  COALESCE(SUM(CASE WHEN status IN ('PENDING_MERCHANT','PREPARING','READY_FOR_PICKUP','ON_DELIVERY') THEN subtotal_idr ELSE 0 END), 0) AS pending_idr,
                  SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_cnt,
                  SUM(CASE WHEN status IN ('PENDING_MERCHANT','PREPARING','READY_FOR_PICKUP','ON_DELIVERY') THEN 1 ELSE 0 END) AS pending_cnt,
                  SUM(CASE WHEN status = 'CANCELLED' THEN 1 ELSE 0 END) AS cancelled_cnt
                FROM delivery_orders WHERE merchant_id = ?
                """,
                (int(merchant_id),),
            ).fetchone()
            amount_key = "subtotal_idr"
            sign = "+"
            title = "Dompet Rupiah Warung (0% Komisi)"
            completed_label = "Penjualan Selesai"
            pending_label = "Order Berjalan (Pending)"
        elif role == "courier":
            rows = conn.execute(
                _ORDER_JOIN_SELECT + " WHERE o.courier_user_id = ? ORDER BY o.id DESC LIMIT ?",
                (int(user_id), int(limit)),
            ).fetchall()
            agg = conn.execute(
                """
                SELECT
                  COALESCE(SUM(CASE WHEN status = 'COMPLETED' THEN delivery_fee_idr ELSE 0 END), 0) AS completed_idr,
                  COALESCE(SUM(CASE WHEN status IN ('PREPARING','READY_FOR_PICKUP','ON_DELIVERY') THEN delivery_fee_idr ELSE 0 END), 0) AS pending_idr,
                  SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_cnt,
                  SUM(CASE WHEN status IN ('PREPARING','READY_FOR_PICKUP','ON_DELIVERY') THEN 1 ELSE 0 END) AS pending_cnt,
                  SUM(CASE WHEN status = 'CANCELLED' THEN 1 ELSE 0 END) AS cancelled_cnt
                FROM delivery_orders WHERE courier_user_id = ?
                """,
                (int(user_id),),
            ).fetchone()
            amount_key = "delivery_fee_idr"
            sign = "+"
            title = "Dompet Rupiah Kurir (100% Ongkir Utuh)"
            completed_label = "Ongkir Masuk (Selesai)"
            pending_label = "Antaran Aktif (Pending)"
        else:
            rows = conn.execute(
                _ORDER_JOIN_SELECT + " WHERE o.customer_user_id = ? ORDER BY o.id DESC LIMIT ?",
                (int(user_id), int(limit)),
            ).fetchall()
            agg = conn.execute(
                """
                SELECT
                  COALESCE(SUM(CASE WHEN status = 'COMPLETED' THEN total_idr ELSE 0 END), 0) AS completed_idr,
                  COALESCE(SUM(CASE WHEN status IN ('PENDING_MERCHANT','PREPARING','READY_FOR_PICKUP','ON_DELIVERY') THEN total_idr ELSE 0 END), 0) AS pending_idr,
                  SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_cnt,
                  SUM(CASE WHEN status IN ('PENDING_MERCHANT','PREPARING','READY_FOR_PICKUP','ON_DELIVERY') THEN 1 ELSE 0 END) AS pending_cnt,
                  SUM(CASE WHEN status = 'CANCELLED' THEN 1 ELSE 0 END) AS cancelled_cnt
                FROM delivery_orders WHERE customer_user_id = ?
                """,
                (int(user_id),),
            ).fetchone()
            amount_key = "total_idr"
            sign = "-"
            title = "Catatan Belanja Rupiah (Rp)"
            completed_label = "Total Belanja Selesai"
            pending_label = "Pesanan Aktif (Pending)"

        hydrated = _hydrate_orders(conn, rows)
        history = []
        for o in hydrated:
            st = o["status"]
            if st == "COMPLETED":
                state_key = "COMPLETED"
                state_label = "SELESAI" if role != "customer" else "LUNAS"
            elif st == "CANCELLED":
                state_key = "CANCELLED"
                state_label = "BATAL"
            else:
                state_key = "PENDING"
                state_label = "PENDING"
            counterparty = o["customer_name"] if role == "merchant" else o["merchant_name"]
            history.append({
                "id": o["id"],
                "order_code": o["order_code"],
                "counterparty": counterparty,
                "payment_method": o["payment_method"],
                "fulfillment_type": o["fulfillment_type"],
                "amount_idr": int(o[amount_key] or 0),
                "sign": sign if state_key != "CANCELLED" else "",
                "state_key": state_key,
                "state_label": state_label,
                "cancelled_reason": o.get("cancelled_reason") or "",
                "timestamp": o.get("completed_at") or o.get("created_at") or "",
            })

        return {
            "role": role,
            "title": title,
            "completed_label": completed_label,
            "pending_label": pending_label,
            "completed_idr": int((agg["completed_idr"] if agg else 0) or 0),
            "pending_idr": int((agg["pending_idr"] if agg else 0) or 0),
            "completed_count": int((agg["completed_cnt"] if agg else 0) or 0),
            "pending_count": int((agg["pending_cnt"] if agg else 0) or 0),
            "cancelled_count": int((agg["cancelled_cnt"] if agg else 0) or 0),
            "history": history,
        }
    finally:
        conn.close()


def update_account_profile(
    db_path: str | Path,
    *,
    user_id: int,
    full_name: str = "",
    whatsapp_number: str = "",
    default_address: str = "",
    payout_provider: str = "",
    payout_account: str = "",
    payout_holder: str = "",
) -> dict:
    """Update profil pribadi + rekening/e-wallet tujuan (DANA/GoPay/OVO/Bank) untuk ke-3 peran."""
    init_db(db_path)
    name = str(full_name or "").strip()
    if len(name) < 2 or len(name) > 80:
        raise ValidationError("Nama lengkap wajib diisi (2–80 karakter).")
    wa = str(whatsapp_number or "").strip()[:30]
    addr = str(default_address or "").strip()[:240]
    prov = str(payout_provider or "").strip()[:30]
    if prov and prov not in PAYOUT_PROVIDERS:
        raise ValidationError(f"Penyedia rekening tidak valid. Pilih: {', '.join(PAYOUT_PROVIDERS)}.")
    acc = str(payout_account or "").strip()[:50]
    holder = str(payout_holder or "").strip()[:80]

    conn = connect(db_path)
    try:
        row = conn.execute("SELECT id, role FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if not row:
            raise ValidationError("Akun tidak ditemukan.")
        conn.execute(
            """
            UPDATE users
            SET name = ?, whatsapp_number = ?, default_address = ?,
                payout_provider = ?, payout_account = ?, payout_holder = ?
            WHERE id = ?
            """,
            (name, wa or None, addr or None, prov or None, acc or None, holder or None, int(user_id)),
        )
        # Sinkronkan ke profil warung jika role = merchant
        if row["role"] == "merchant":
            pay_summary = f"{prov} {acc}" + (f" a.n. {holder}" if holder else "") if (prov and acc) else None
            conn.execute(
                """
                UPDATE merchants
                SET whatsapp_number = COALESCE(?, whatsapp_number),
                    payment_info = COALESCE(?, payment_info)
                WHERE user_id = ?
                """,
                (wa or None, pay_summary, int(user_id)),
            )
        return pod_service.get_user(db_path, int(user_id))
    finally:
        conn.close()
