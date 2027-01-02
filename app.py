"""PODPAY — Proof-of-Delivery Value System (FastAPI, port 49001).

Jalankan: ``python app.py``  ->  http://127.0.0.1:49001

Struktur pintu masuk & ruang kerja:
  GET  /                       Halaman Depan terpadu (profil, 5 Pilar, statistik
                               live, tab login demo per peran, form Daftar Akun Baru)
  POST /register · POST /login · POST|GET /logout
                               Sesi via signed HttpOnly cookie (HMAC-SHA256)
  GET  /merchant               Ruang Kerja Toko   (guard: role merchant)
  GET  /courier                Ruang Kerja Kurir  (guard: role courier)
  GET  /customer               Ruang Kerja Konsumen (guard: role customer)
  POST /orders                 Tahap 1 handshake (khusus sesi merchant, profilnya sendiri)
  POST /courier/confirm        Konfirmasi kurir di workspace (sesi courier)
  POST /customer/confirm       Konfirmasi konsumen di workspace (sesi customer)
  GET  /claim/{claim_code}     Halaman klaim QR — mengenali sesi yang sedang login
  POST /claim/{claim_code}     Konfirmasi handshake via halaman klaim
  GET  /explorer               PODPAY Scan (publik, tanpa login)
API JSON:
  GET  /health · GET /api/me · POST /api/register · POST /api/login
  POST /api/orders · POST /api/claims/{code}/confirm · GET /api/claims/{code}
  GET  /api/users[/{id}] · GET /api/merchants/{id} · GET /api/explorer
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import traceback
import uuid
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from pod_core import delivery_service, midtrans_client, pod_service
from pod_core.database import DEMO_USERS, default_db_path, init_db
from pod_core.pod_service import (
    AlreadyClaimedError,
    ClaimNotFoundError,
    DuplicatePoDError,
    HandshakeExpiredError,
    MerchantNotFoundError,
    PlatformNotActiveError,
    PinLockedError,
    QuotaExceededError,
    SupplyCapError,
    UserNotFoundError,
    UsernameTakenError,
    ValidationError,
)
from pod_core.solana_client import SolanaProofClient

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"

# ---------------------------------------------------------------------------
# Error Logger — catat exception tak terduga ke data/error.log
# ---------------------------------------------------------------------------
ERROR_LOG_DIR = Path(__file__).resolve().parent / "data"
ERROR_LOG_FILE = ERROR_LOG_DIR / "error.log"
ERROR_LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MB
WIB_OFFSET = timedelta(hours=7)


def _wib_now() -> str:
    """Timestamp WIB (UTC+7) ISO-8601."""
    return (datetime.now(timezone.utc) + WIB_OFFSET).strftime("%Y-%m-%d %H:%M:%S") + " WIB"


def _rotate_log_if_needed() -> None:
    """Putar file log bila melebihi 5 MB."""
    if not ERROR_LOG_FILE.exists():
        return
    if ERROR_LOG_FILE.stat().st_size < ERROR_LOG_MAX_BYTES:
        return
    # Rotate: error.log -> error.log.1 (hapus .1 yang lama jika ada)
    rotated = ERROR_LOG_DIR / "error.log.1"
    if rotated.exists():
        rotated.unlink()
    ERROR_LOG_FILE.rename(rotated)


def log_error(
    exc: Exception,
    request: Request | None = None,
    user: dict | None = None,
) -> str:
    """Catat exception ke data/error.log dan kembalikan Error Reference Code.

    Format tiap entri:
      [WIB timestamp] REF=<kode_referensi> URL=<url> METHOD=<method>
      USER=<handle|role|anonim> EXC=<type>: <message>
      <full traceback>
    """
    _rotate_log_if_needed()
    ERROR_LOG_DIR.mkdir(parents=True, exist_ok=True)

    ref = uuid.uuid4().hex[:12]
    raw_url = str(request.url) if request else "-"
    # Redact query PIN/password agar tidak pernah tercatat di error.log
    if "pin=" in raw_url.lower():
        import re as _re
        url = _re.sub(r"([?&](?:pin|pickup_pin|delivery_pin|confirmation_pin|password)=)[^&]*", r"\1[REDACTED]", raw_url, flags=_re.I)
    else:
        url = raw_url
    method = request.method if request else "-"
    if user:
        user_str = f"{user.get('handle','?')}|{user.get('role','?')}"
    else:
        user_str = "anonim|anonim"

    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    entry = (
        f"[{_wib_now()}] REF={ref} URL={url} METHOD={method} "
        f"USER={user_str} EXC={type(exc).__name__}: {exc}\n"
        f"{tb}\n"
        f"{'-' * 60}\n"
    )
    with open(ERROR_LOG_FILE, "a", encoding="utf-8") as f:
        f.write(entry)
    return ref


def read_last_errors(limit: int = 50) -> list[str]:
    """Baca entri error terbaru dari data/error.log."""
    if int(limit or 0) <= 0 or not ERROR_LOG_FILE.exists():
        return []
    with open(ERROR_LOG_FILE, "r", encoding="utf-8") as f:
        content = f.read()
    entries = [e.strip() for e in content.split("-" * 60) if e.strip()]
    return entries[-int(limit):]


SESSION_COOKIE = "podpay_session"
RECOVERY_FLASH_COOKIE = "podpay_recovery_once"
ERROR_FLASH_COOKIE = "podpay_err_once"
_DEMO_HANDLES = frozenset(u["handle"] for u in DEMO_USERS)
SESSION_TTL_SECONDS = 7 * 24 * 3600
WORKSPACE_BY_ROLE = {
    "merchant": "/merchant",
    "courier": "/courier",
    "customer": "/customer",
}


class OrderIn(BaseModel):
    tx_mode: str = "DELIVERY_APP"
    platform: str | None = None
    order_id: str | None = None
    pickup_pin: str | None = None
    amount_idr: int
    order_note: str | None = None
    merchant_id: int | None = None  # diabaikan; identitas dari sesi


class IntegrationIn(BaseModel):
    platform: str
    outlet_id_or_name: str = ""
    is_active: bool = True
    merchant_id: int | None = None  # diabaikan; identitas dari sesi


class SyncDetectedAppsIn(BaseModel):
    detected_platforms: list[str] = []


class CourierIntegrationIn(BaseModel):
    platform: str
    driver_code_or_plate: str = ""
    is_active: bool = True
    user_id: int | None = None  # diabaikan; identitas dari sesi


class TopupIn(BaseModel):
    amount_idr: int
    merchant_id: int | None = None  # diabaikan; identitas dari sesi


class VerifyStoreIn(BaseModel):
    store_address: str
    store_profile_link: str


class ConfirmIn(BaseModel):
    user_id: int | None = None  # diabaikan; identitas dari sesi
    confirmation_pin: str


class RegisterIn(BaseModel):
    full_name: str
    username_or_phone: str
    role: str
    shop_name: str | None = None
    referral_code: str | None = None
    password: str
    address: str | None = None
    lat: float | None = None
    lng: float | None = None
    whatsapp_number: str | None = None


class DeliveryOrderItemIn(BaseModel):
    menu_item_id: int
    qty: int


class DeliveryOrderIn(BaseModel):
    merchant_id: int
    items: list[DeliveryOrderItemIn]
    fulfillment_type: str = "DELIVERY"
    payment_method: str = "COD"
    delivery_address: str = ""
    delivery_lat: float | None = None
    delivery_lng: float | None = None
    delivery_notes: str = ""
    customer_whatsapp: str = ""


class CourierOnlineIn(BaseModel):
    is_online: bool


class LoginIn(BaseModel):
    handle: str | None = None
    password: str | None = None
    demo_user_id: int | None = None
    user_id: int | None = None  # legacy demo compat


class ForgotPasswordIn(BaseModel):
    handle: str
    recovery_code: str
    new_password: str


_BULAN_ID = (
    "", "Jan", "Feb", "Mar", "Apr", "Mei", "Jun",
    "Jul", "Agu", "Sep", "Okt", "Nov", "Des",
)


def format_idr(value) -> str:
    """250000 -> '250.000' (format rupiah Indonesia)."""
    try:
        return f"{int(value):,}".replace(",", ".")
    except (TypeError, ValueError):
        return str(value)


def format_wib(value) -> str:
    """Konversi ISO UTC timestamp -> '27 Des 2026, 21:28 WIB'."""
    if not value:
        return "-"
    raw = str(value).strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        wib = dt.astimezone(timezone(WIB_OFFSET))
        return f"{wib.day:02d} {_BULAN_ID[wib.month]} {wib.year}, {wib.hour:02d}:{wib.minute:02d} WIB"
    except Exception:
        return raw


def mask_handle(value) -> str:
    """Samarkan handle berupa nomor HP (>=9 digit) di halaman publik."""
    raw = str(value or "").strip()
    if raw.isdigit() and len(raw) >= 9:
        return f"{raw[:4]}****{raw[-3:]}"
    return raw


def _error_status(exc: Exception) -> int:
    if isinstance(exc, HandshakeExpiredError):
        return 410
    if isinstance(exc, PinLockedError):
        return 423  # Locked
    if isinstance(exc, SupplyCapError):
        return 409  # Conflict (hard cap)
    if isinstance(exc, (DuplicatePoDError, AlreadyClaimedError, UsernameTakenError)):
        return 409
    if isinstance(exc, (ClaimNotFoundError, MerchantNotFoundError, UserNotFoundError)):
        return 404
    return 400


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))



def _load_or_create_session_secret(secret_file: Path) -> bytes:
    """Secret sesi dinamis: env > file lokal > generate acak 32-byte lalu simpan."""
    env = os.getenv("PODPAY_SESSION_SECRET")
    if env:
        return env.encode("utf-8")
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    if secret_file.exists():
        raw = secret_file.read_bytes().strip()
        if len(raw) >= 32:
            return raw
    raw = secrets.token_bytes(32)
    secret_file.write_bytes(raw)
    try:
        os.chmod(secret_file, 0o600)
    except Exception:
        pass
    return raw


def _demo_login_enabled(db_path: Path | None = None) -> bool:
    """Login cepat akun demo: POD_DEMO_LOGIN=1 default lokal/test, 0 di produksi atau saat .no_demo_seed ada."""
    explicit = os.getenv("POD_DEMO_LOGIN")
    if explicit is not None:
        return explicit.strip() == "1"
    if db_path is not None and (db_path.parent / ".no_demo_seed").exists():
        return False
    # default 0 di produksi, 1 di lokal/test
    return os.getenv("PODPAY_ENV", "").strip().lower() != "production"

def create_app(db_path=None, solana_client=None, session_secret=None) -> FastAPI:
    """Factory aplikasi — ``db_path``, ``solana_client``, ``session_secret`` bisa diinjeksi."""
    resolved_db = Path(db_path) if db_path is not None else default_db_path()
    init_db(resolved_db)
    client = solana_client or SolanaProofClient()
    if session_secret is not None:
        secret = session_secret.encode("utf-8") if isinstance(session_secret, str) else session_secret
    else:
        secret = _load_or_create_session_secret(resolved_db.parent / ".session_secret")
    demo_login_on = _demo_login_enabled(resolved_db)

    is_prod = os.getenv("PODPAY_ENV", "").strip().lower() == "production"
    enable_docs = (
        os.getenv("POD_ENABLE_DOCS", "").strip() == "1"
        if is_prod
        else os.getenv("POD_ENABLE_DOCS", "1").strip() != "0"
    )
    app = FastAPI(
        title="PODPAY",
        version="0.3.0",
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )
    app.state.db_path = resolved_db
    app.state.solana_client = client
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        icon = STATIC_DIR / "favicon.ico"
        if not icon.is_file():
            return Response(status_code=204)
        return FileResponse(icon, media_type="image/x-icon")

    @app.get("/apple-touch-icon.png", include_in_schema=False)
    def apple_touch_icon():
        icon = STATIC_DIR / "apple-touch-icon.png"
        if not icon.is_file():
            return Response(status_code=204)
        return FileResponse(icon, media_type="image/png")

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["idr"] = format_idr
    templates.env.filters["wib"] = format_wib
    templates.env.filters["mask_handle"] = mask_handle

    # ------------------------------------------------------------------
    # Rate Limiter ringan in-memory untuk endpoint autentikasi (produksi)
    # ------------------------------------------------------------------
    _rate_buckets: dict[str, list[float]] = {}

    def check_auth_rate_limit(request: Request, bucket: str, max_hits: int = 20, window_s: int = 60) -> bool:
        if not is_prod:
            return True
        ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() or (
            request.client.host if request.client else "unknown"
        )
        key = f"{bucket}:{ip}"
        now_ts = time.time()
        hits = [t for t in _rate_buckets.get(key, []) if now_ts - t < window_s]
        if len(hits) >= max_hits:
            _rate_buckets[key] = hits
            return False
        hits.append(now_ts)
        _rate_buckets[key] = hits
        return True

    def _cookie_secure() -> bool:
        explicit = os.getenv("PODPAY_COOKIE_SECURE")
        if explicit is not None:
            return explicit.strip() == "1"
        return is_prod

    def _safe_next_url(next_url: str, fallback: str) -> str:
        nxt = str(next_url or "").strip()
        if nxt and nxt.startswith("/") and not nxt.startswith("//"):
            if nxt == fallback or nxt.startswith("/claim/") or nxt.startswith("/delivery-scan/"):
                return nxt
        return fallback

    # ------------------------------------------------------------------
    # Sesi: signed HttpOnly cookie (HMAC-SHA256 + session_version anti HP hilang)
    # ------------------------------------------------------------------
    def make_session_value(user: dict) -> str:
        now = int(time.time())
        payload = _b64encode(json.dumps(
            {"uid": user["id"], "role": user["role"], "handle": user["handle"],
             "sv": int(user.get("session_version") or 1),
             "iat": now, "exp": now + SESSION_TTL_SECONDS},
            separators=(",", ":"), sort_keys=True,
        ).encode("utf-8"))
        sig = _b64encode(hmac.new(secret, payload.encode("ascii"), hashlib.sha256).digest())
        return f"{payload}.{sig}"

    def read_session_user(request: Request):
        """User terverifikasi dari cookie sesi, atau None (anonim/rusak/expired/revoked)."""
        raw = request.cookies.get(SESSION_COOKIE)
        if not raw or "." not in raw:
            return None
        payload_b64, sig = raw.rsplit(".", 1)
        expected = _b64encode(
            hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            payload = json.loads(_b64decode(payload_b64).decode("utf-8"))
        except Exception:
            return None
        if int(payload.get("exp", 0)) <= int(time.time()):
            return None
        try:
            user = pod_service.get_user(resolved_db, int(payload["uid"]))
        except (UserNotFoundError, KeyError, TypeError, ValueError):
            return None
        if user["role"] != payload.get("role"):
            return None
        # Cek session_version agar ganti/reset password langsung memutus sesi di HP hilang!
        if int(payload.get("sv", 1)) != int(user.get("session_version") or 1):
            return None
        return user

    def set_session_cookie(response, user: dict) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            make_session_value(user),
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            path="/",
            secure=_cookie_secure(),
        )

    def set_recovery_flash(response, user_id: int, recovery_code: str) -> None:
        """Simpan kode pemulihan 1x tampil pada cookie HttpOnly bertanda tangan HMAC."""
        now = int(time.time())
        payload = _b64encode(json.dumps(
            {"uid": int(user_id), "code": recovery_code, "exp": now + 300},
            separators=(",", ":"), sort_keys=True,
        ).encode("utf-8"))
        sig = _b64encode(hmac.new(secret, payload.encode("ascii"), hashlib.sha256).digest())
        response.set_cookie(
            RECOVERY_FLASH_COOKIE,
            f"{payload}.{sig}",
            max_age=300,
            httponly=True,
            samesite="lax",
            path="/",
            secure=_cookie_secure(),
        )

    def set_error_flash(response, message: str) -> None:
        """Simpan pesan error 1x tampil via cookie HMAC (anti URL phishing ?err=)."""
        now = int(time.time())
        payload = _b64encode(json.dumps(
            {"msg": str(message or "")[:240], "exp": now + 120},
            separators=(",", ":"), sort_keys=True,
        ).encode("utf-8"))
        sig = _b64encode(hmac.new(secret, payload.encode("ascii"), hashlib.sha256).digest())
        response.set_cookie(
            ERROR_FLASH_COOKIE,
            f"{payload}.{sig}",
            max_age=120,
            httponly=True,
            samesite="lax",
            path="/",
            secure=_cookie_secure(),
        )

    def read_error_flash(request: Request) -> str | None:
        raw = request.cookies.get(ERROR_FLASH_COOKIE)
        if not raw or "." not in raw:
            return None
        payload_b64, sig = raw.rsplit(".", 1)
        expected = _b64encode(
            hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            payload = json.loads(_b64decode(payload_b64).decode("utf-8"))
        except Exception:
            return None
        if int(payload.get("exp", 0)) <= int(time.time()):
            return None
        return str(payload.get("msg") or "") or None

    def read_recovery_flash(request: Request, user_id: int) -> str | None:
        raw = request.cookies.get(RECOVERY_FLASH_COOKIE)
        if not raw or "." not in raw:
            return None
        payload_b64, sig = raw.rsplit(".", 1)
        expected = _b64encode(
            hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            payload = json.loads(_b64decode(payload_b64).decode("utf-8"))
        except Exception:
            return None
        if int(payload.get("exp", 0)) <= int(time.time()):
            return None
        if int(payload.get("uid", -1)) != int(user_id):
            return None
        return str(payload.get("code") or "") or None

    def current_user(request: Request):
        if not hasattr(request.state, "podpay_user"):
            request.state.podpay_user = read_session_user(request)
        return request.state.podpay_user

    def guard_role(request: Request, role: str):
        """(user, None) bila boleh; (None, response) bila harus dialihkan/ditolak."""
        user = current_user(request)
        workspace = WORKSPACE_BY_ROLE[role]
        if user is None:
            return None, RedirectResponse(f"/?next={workspace}", status_code=303)
        if user["role"] != role:
            return None, templates.TemplateResponse(
                request, "forbidden.html",
                {"request": request, "current_user": user, "required_role": role},
                status_code=403,
            )
        return user, None

    # ------------------------------------------------------------------
    # Konteks bersama
    # ------------------------------------------------------------------
    def chain_stats():
        blocks = pod_service.list_explorer_blocks(resolved_db, limit=1000)
        return {
            "total": len(blocks),
            "confirmed": sum(1 for b in blocks if b["handshake_status"] == "CONFIRMED_MINTED"),
            "awaiting": sum(1 for b in blocks if b["handshake_status"] == "AWAITING_HANDSHAKE"),
            "expired": sum(1 for b in blocks if b["handshake_status"] == "EXPIRED"),
            "total_minted": sum(
                c["token_amount"] for b in blocks for c in b.get("claims", [])
                if b["handshake_status"] == "CONFIRMED_MINTED"
            ),
        }, blocks

    def home_context(request: Request, *, error=None, success=None, form=None, active_tab="masuk"):
        stats, _blocks = chain_stats()
        ref = (request.query_params.get("ref") or "").strip()
        if ref and active_tab == "masuk" and not error and not success:
            active_tab = "daftar"
        return {
            "request": request,
            "current_user": current_user(request),
            "stats": stats,
            "chain": pod_service.verify_chain(resolved_db),
            "demo_users": {
                role: pod_service.list_users(resolved_db, role=role)
                for role in ("merchant", "courier", "customer")
            } if demo_login_on else {"merchant": [], "courier": [], "customer": []},
            "demo_login_enabled": demo_login_on,
            "user_count": len(pod_service.list_users(resolved_db)),
            "pod_reference_idr": pod_service.POD_REFERENCE_IDR,
            "halving": pod_service.halving_status(stats["total"]),
            "merchant_active_count": pod_service.count_active_merchants(resolved_db),
            "announcements": pod_service.list_announcements(resolved_db, limit=5),
            "live_feed": pod_service.list_live_feed(resolved_db, limit=5),
            "error": error,
            "success": success,
            "form": form or {},
            "active_tab": active_tab,
            "next_url": request.query_params.get("next", ""),
            "ref_code": ref,
        }

    def referral_context(user: dict | None) -> dict:
        if not user:
            return {"referral": None, "referral_history": [], "referral_link": "https://podpay.id", "referral_code": ""}
        handle = user.get("handle", "")
        return {
            "referral": pod_service.referral_stats(resolved_db, user["id"]),
            "referral_history": pod_service.list_referral_rewards(resolved_db, user["id"]),
            "referral_link": f"https://podpay.id/?ref=@{handle}",
            "referral_code": f"@{handle}",
        }

    _FLASH_MESSAGES = {
        "pengaturan_tersimpan": "Lokasi & pengaturan warung berhasil disimpan.",
        "menu_ditambahkan": "Menu baru berhasil ditambahkan ke etalase warung.",
        "lokasi_tersimpan": "Alamat & titik lokasi rumah berhasil disimpan.",
        "profil_tersimpan": "Profil & rekening tujuan berhasil diperbarui.",
        "pin_diubah": "Password / PIN login baru sudah aktif.",
        "kode_pemulihan_baru": "Kode Pemulihan baru berhasil dibuat — segera simpan di tempat aman!",
        "order_dibatalkan": "Pesanan berhasil dibatalkan.",
        "order_dilepas": "Order berhasil dilepas kembali ke Bursa agar bisa diambil kurir lain.",
        "pickup_sukses": "QR Handshake 1 sukses! Makanan sudah diambil, lanjut antar ke pembeli.",
        "bayar_dicek": "Status pembayaran QRIS sudah diperbarui.",
    }

    def _msg_text(request: Request, explicit_success=None):
        if explicit_success:
            return explicit_success
        code = (request.query_params.get("msg") or "").strip()
        return _FLASH_MESSAGES.get(code)

    def _err_text(request: Request, explicit_error=None):
        if explicit_error:
            return explicit_error
        return read_error_flash(request)

    def merchant_context(request: Request, merchant: dict, *, result=None, error=None, form=None, success=None):
        if result:
            result = dict(result)
            for key in ("customer_claim", "courier_claim"):
                claim = result.get(key)
                if claim:
                    result[f"{key}_url"] = str(
                        request.url_for("claim_page", claim_code=claim["claim_code"])
                    )
        user = current_user(request)
        form_data = dict(form or {})
        if not form_data.get("idempotency_key"):
            form_data["idempotency_key"] = uuid.uuid4().hex
        integrations = pod_service.list_integrations(resolved_db, merchant["id"])
        return {
            "request": request,
            "current_user": user,
            "merchant": merchant,
            "merchant_user": user,
            "merchant_balance": (
                pod_service.user_token_summary(resolved_db, user["id"]) if user else None
            ),
            "rupiah_wallet": (
                delivery_service.get_rupiah_wallet_summary(
                    resolved_db, user_id=user["id"], role="merchant", merchant_id=merchant["id"]
                ) if user else None
            ),
            "payout_providers": delivery_service.PAYOUT_PROVIDERS,
            "staking_tiers": pod_service.STAKING_TIERS,
            "partner_levels": pod_service.PARTNER_LEVELS,
            "earned_pod_bonus_per_pod": pod_service.EARNED_POD_QUOTA_BONUS_IDR,
            "integrations": integrations,
            "active_platforms": [i["platform_name"] for i in integrations if i["is_active"]],
            "pending_orders": pod_service.list_pending_orders(resolved_db, merchant["id"]),
            "today_orders": pod_service.list_today_orders(resolved_db, merchant["id"]),
            "recent_orders": pod_service.list_recent_orders(resolved_db, merchant["id"], limit=15),
            "menu_items": delivery_service.list_menu_items(resolved_db, merchant["id"]),
            "delivery_orders": delivery_service.list_merchant_delivery_orders(resolved_db, merchant["id"]),
            "result": result,
            "error": _err_text(request, error),
            "success": _msg_text(request, success),
            "form": form_data,
            **referral_context(user),
        }

    def courier_context(request: Request, *, error=None, success=None, claim_code: str = ""):
        user = current_user(request)
        integrations = (
            pod_service.list_courier_integrations(resolved_db, user["id"]) if user else []
        )
        return {
            "request": request,
            "current_user": user,
            "summary": pod_service.user_token_summary(resolved_db, user["id"]),
            "rupiah_wallet": (
                delivery_service.get_rupiah_wallet_summary(
                    resolved_db, user_id=user["id"], role="courier"
                ) if user else None
            ),
            "payout_providers": delivery_service.PAYOUT_PROVIDERS,
            "progress": pod_service.milestone_progress(user),
            "history": pod_service.list_user_claims(resolved_db, user["id"], role="courier"),
            "integrations": integrations,
            "active_driver_platforms": [i["platform_name"] for i in integrations if i["is_active"]],
            "bursa_orders": delivery_service.list_available_bursa_orders(resolved_db),
            "active_deliveries": delivery_service.list_courier_active_orders(resolved_db, user["id"]) if user else [],
            "courier_earnings": delivery_service.courier_delivery_earnings(resolved_db, user["id"]) if user else {"completed_count": 0, "total_fee_idr": 0},
            "error": _err_text(request, error),
            "success": _msg_text(request, success),
            "claim_code": claim_code,
            **referral_context(user),
        }

    def customer_context(request: Request, *, error=None, success=None, confirmed_pod: int | None = None, claim_code: str = ""):
        user = current_user(request)
        return {
            "request": request,
            "current_user": user,
            "summary": pod_service.user_token_summary(resolved_db, user["id"]),
            "rupiah_wallet": (
                delivery_service.get_rupiah_wallet_summary(
                    resolved_db, user_id=user["id"], role="customer"
                ) if user else None
            ),
            "payout_providers": delivery_service.PAYOUT_PROVIDERS,
            "progress": pod_service.milestone_progress(user),
            "history": pod_service.list_user_claims(resolved_db, user["id"], role="customer"),
            "vouchers": pod_service.VOUCHER_CATALOG,
            "open_stores": delivery_service.list_open_stores_with_menus(
                resolved_db,
                cust_lat=user.get("default_lat") if user else None,
                cust_lng=user.get("default_lng") if user else None,
            ),
            "delivery_orders": delivery_service.list_customer_delivery_orders(resolved_db, user["id"]) if user else [],
            "midtrans": midtrans_client.public_status(),
            "error": _err_text(request, error),
            "success": _msg_text(request, success),
            "confirmed_pod": confirmed_pod,
            "claim_code": claim_code,
            **referral_context(user),
        }

    def claim_context(request: Request, claim_code: str, *, user_id=None, error=None, success=None, confirmed_pod: int | None = None):
        data = pod_service.claim_page_data(resolved_db, claim_code, user_id=user_id)
        return {
            "request": request,
            **data,
            "current_user": current_user(request),
            "error": error,
            "success": success,
            "confirmed_pod": confirmed_pod,
        }

    def order_result_json(request: Request, result: dict) -> dict:
        payload = dict(result)
        for key in ("customer_claim", "courier_claim"):
            claim = result.get(key)
            if claim:
                payload[key] = {
                    **claim,
                    "claim_url": str(
                        request.url_for("claim_page", claim_code=claim["claim_code"])
                    ),
                }
        return payload

    def home_error(request: Request, exc: Exception, form=None):
        return templates.TemplateResponse(
            request, "home.html",
            home_context(request, error=str(exc), form=form or {}, active_tab="daftar"),
            status_code=_error_status(exc),
        )

    # ------------------------------------------------------------------
    # Halaman Depan + autentikasi
    # ------------------------------------------------------------------
    @app.get("/", name="home")
    def home(request: Request):
        return templates.TemplateResponse(request, "home.html", home_context(request))

    @app.post("/register", name="register")
    def register_form(
        request: Request,
        full_name: str = Form(...),
        username_or_phone: str = Form(...),
        role: str = Form(...),
        shop_name: str = Form(""),
        referral_code: str = Form(""),
        password: str = Form(...),
        address: str = Form(""),
        lat: str = Form(""),
        lng: str = Form(""),
        whatsapp_number: str = Form(""),
    ):
        if not check_auth_rate_limit(request, "register", max_hits=15, window_s=60):
            return home_error(request, ValidationError("Terlalu banyak percobaan pendaftaran. Coba lagi 1 menit lagi."))
        form_values = {
            "full_name": full_name,
            "username_or_phone": username_or_phone,
            "role": role,
            "shop_name": shop_name,
            "referral_code": referral_code,
            "address": address,
            "lat": lat,
            "lng": lng,
            "whatsapp_number": whatsapp_number,
        }
        try:
            lat_f = float(lat) if str(lat).strip() else None
            lng_f = float(lng) if str(lng).strip() else None
        except ValueError:
            lat_f, lng_f = None, None
        try:
            outcome = pod_service.register_user(
                resolved_db, full_name=full_name,
                username_or_phone=username_or_phone, role=role,
                shop_name=shop_name or None,
                referral_code=referral_code or None,
                password=password,
                address=address or None,
                lat=lat_f,
                lng=lng_f,
                whatsapp_number=whatsapp_number or None,
            )
        except (ValidationError, UsernameTakenError) as exc:
            return home_error(request, exc, form=form_values)
        response = RedirectResponse(WORKSPACE_BY_ROLE[outcome["user"]["role"]], status_code=303)
        set_session_cookie(response, outcome["user"])
        if outcome.get("recovery_code"):
            set_recovery_flash(response, outcome["user"]["id"], outcome["recovery_code"])
        return response

    @app.get("/forgot-password", name="forgot_password_page")
    def forgot_password_page(request: Request):
        return templates.TemplateResponse(
            request, "forgot_password.html",
            {"request": request, "current_user": current_user(request),
             "error": None, "reset_success": False, "form": {},
             "new_recovery_code": None, "reset_handle": None},
        )

    @app.post("/forgot-password", name="forgot_password_submit")
    def forgot_password_submit(
        request: Request,
        handle: str = Form(""),
        recovery_code: str = Form(""),
        new_password: str = Form(""),
    ):
        if not check_auth_rate_limit(request, "forgot", max_hits=10, window_s=60):
            return templates.TemplateResponse(
                request, "forgot_password.html",
                {"request": request, "current_user": current_user(request),
                 "error": "Terlalu banyak percobaan reset password. Coba lagi 1 menit lagi.",
                 "reset_success": False, "form": {"handle": handle},
                 "new_recovery_code": None, "reset_handle": None},
                status_code=429,
            )
        form_values = {"handle": handle}
        try:
            outcome = pod_service.reset_password_with_recovery_code(
                resolved_db,
                handle=handle,
                recovery_code=recovery_code,
                new_password=new_password,
            )
        except (ValidationError, UserNotFoundError) as exc:
            return templates.TemplateResponse(
                request, "forgot_password.html",
                {"request": request, "current_user": current_user(request),
                 "error": str(exc), "reset_success": False, "form": form_values,
                 "new_recovery_code": None, "reset_handle": None},
                status_code=_error_status(exc),
            )
        return templates.TemplateResponse(
            request, "forgot_password.html",
            {"request": request, "current_user": current_user(request),
             "error": None, "reset_success": True, "form": {},
             "new_recovery_code": outcome["recovery_code"],
             "reset_handle": outcome["user"]["handle"]},
        )

    @app.post("/api/forgot-password")
    def forgot_password_api(payload: ForgotPasswordIn):
        try:
            outcome = pod_service.reset_password_with_recovery_code(
                resolved_db,
                handle=payload.handle,
                recovery_code=payload.recovery_code,
                new_password=payload.new_password,
            )
            return outcome
        except (ValidationError, UserNotFoundError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=_error_status(exc))

    @app.post("/login", name="login")
    def login_form(
        request: Request,
        handle: str = Form(""),
        password: str = Form(""),
        demo_user_id: str = Form(""),
        user_id: str = Form(""),
        next: str = Form(""),
    ):
        if not check_auth_rate_limit(request, "login", max_hits=20, window_s=60):
            return templates.TemplateResponse(
                request, "home.html",
                home_context(request, error="Terlalu banyak percobaan login. Tunggu 1 menit lalu coba lagi.", active_tab="masuk"),
                status_code=429,
            )
        try:
            if handle.strip():
                user = pod_service.authenticate_user(resolved_db, handle=handle, password=password)
            else:
                if not demo_login_on or is_prod:
                    raise ValidationError("Login cepat demo dinonaktifkan. Gunakan username + password/PIN.")
                picked = demo_user_id or user_id
                if not str(picked).strip():
                    raise ValidationError("Pilih akun demo atau masukkan username + password/PIN.")
                user = pod_service.get_user(resolved_db, int(picked))
                if user.get("handle") not in _DEMO_HANDLES:
                    raise ValidationError("Login cepat demo hanya diizinkan untuk akun demo bawaan.")
        except (ValidationError, UserNotFoundError) as exc:
            return templates.TemplateResponse(
                request, "home.html",
                home_context(request, error=str(exc), active_tab="masuk"), status_code=_error_status(exc),
            )
        workspace = WORKSPACE_BY_ROLE[user["role"]]
        target = _safe_next_url(next, workspace)
        response = RedirectResponse(target, status_code=303)
        set_session_cookie(response, user)
        return response

    @app.api_route("/logout", methods=["GET", "POST"], name="logout")
    def logout(request: Request):
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    # ------------------------------------------------------------------
    # Ruang Kerja Toko (/merchant) — guard: merchant
    # ------------------------------------------------------------------
    @app.get("/merchant", name="merchant_workspace")
    def merchant_workspace(request: Request, created_order_id: int | None = None):
        user, blocked = guard_role(request, "merchant")
        if blocked is not None:
            return blocked
        merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if merchant is None:
            return templates.TemplateResponse(
                request, "home.html",
                home_context(request, error="Akun merchant ini belum memiliki profil toko. Daftar ulang sebagai Merchant."),
                status_code=400,
            )
        result = None
        if created_order_id is not None:
            result = pod_service.get_order_result(resolved_db, created_order_id, merchant_id=merchant["id"])
        rec_code = read_recovery_flash(request, user["id"])
        ctx = merchant_context(request, merchant, result=result)
        ctx["new_recovery_code"] = rec_code
        response = templates.TemplateResponse(request, "merchant.html", ctx)
        if rec_code:
            response.delete_cookie(RECOVERY_FLASH_COOKIE, path="/")
        if request.cookies.get(ERROR_FLASH_COOKIE):
            response.delete_cookie(ERROR_FLASH_COOKIE, path="/")
        return response

    @app.get("/merchant/level", name="merchant_level_page")
    def merchant_level_page(request: Request):
        user, blocked = guard_role(request, "merchant")
        if blocked is not None:
            return blocked
        merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if merchant is None:
            return templates.TemplateResponse(
                request, "home.html",
                home_context(request, error="Akun merchant ini belum memiliki profil toko."),
                status_code=400,
            )
        return templates.TemplateResponse(
            request, "merchant_level.html", merchant_context(request, merchant)
        )

    @app.post("/orders", name="create_order")
    def create_order_from_form(
        request: Request,
        merchant_id: int = Form(1),
        tx_mode: str = Form("DELIVERY_APP"),
        platform: str = Form(""),
        order_id: str = Form(""),
        pickup_pin: str = Form(""),
        order_note: str = Form(""),
        amount_idr: str = Form(...),
        idempotency_key: str = Form(""),
    ):
        user, blocked = guard_role(request, "merchant")
        if blocked is not None:
            return blocked
        own_merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if own_merchant is None:
            return templates.TemplateResponse(
                request, "home.html",
                home_context(request, error="Akun merchant ini belum memiliki profil toko."),
                status_code=400,
            )
        # Merchant selalu bertransaksi atas profilnya sendiri.
        merchant_id = own_merchant["id"]
        form_values = {
            "tx_mode": tx_mode, "platform": platform,
            "order_id": order_id, "pickup_pin": pickup_pin,
            "order_note": order_note, "amount_idr": amount_idr,
            "idempotency_key": idempotency_key,
        }

        # Idempotency: kiriman ulang key yang sama (double-click/retry/refresh)
        # tidak membuat blok baru, cukup redirect ke order yang sudah dibuat.
        clean_idem = str(idempotency_key or "").strip()
        if clean_idem:
            existing_order_id = pod_service.get_idempotent_order_id(
                resolved_db, clean_idem, merchant_id
            )
            if existing_order_id is not None:
                return RedirectResponse(
                    url=f"/merchant?created_order_id={existing_order_id}",
                    status_code=303,
                )

        try:
            try:
                amount_value = int(str(amount_idr).strip())
            except (TypeError, ValueError):
                amount_value = amount_idr
            result = pod_service.create_pod(
                resolved_db,
                merchant_id=merchant_id,
                tx_mode=tx_mode,
                platform=platform or None,
                order_id=order_id or None,
                pickup_pin=pickup_pin or None,
                amount_idr=amount_value,
                order_note=order_note or None,
                solana_client=client,
            )
        except (DuplicatePoDError, QuotaExceededError, ValidationError, MerchantNotFoundError, PlatformNotActiveError, SupplyCapError, PinLockedError) as exc:
            return templates.TemplateResponse(
                request, "merchant.html",
                merchant_context(request, own_merchant, error=str(exc), form=form_values),
                status_code=_error_status(exc),
            )

        created_order_id = result["order"]["id"]
        if clean_idem:
            pod_service.save_idempotent_order(
                resolved_db, clean_idem, merchant_id, created_order_id
            )
        # PRG: setelah sukses redirect ke GET agar refresh (F5) tidak membuat order baru.
        return RedirectResponse(
            url=f"/merchant?created_order_id={created_order_id}",
            status_code=303,
        )

    @app.get("/orders/{order_id}", name="order_detail")
    def order_detail(request: Request, order_id: int):
        user, blocked = guard_role(request, "merchant")
        if blocked is not None:
            return blocked
        own_merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if own_merchant is None:
            return RedirectResponse(url="/", status_code=303)
        result = pod_service.get_order_result(resolved_db, order_id, merchant_id=own_merchant["id"])
        if result is None:
            return templates.TemplateResponse(
                request, "merchant.html",
                merchant_context(request, own_merchant, error="Order tidak ditemukan atau bukan milik toko ini."),
                status_code=404,
            )
        # Aman: redirect ke halaman merchant dengan created_order_id agar rendering konsisten (PRG-friendly).
        return RedirectResponse(url=f"/merchant?created_order_id={order_id}", status_code=303)

    @app.post("/merchant/integrations", name="merchant_integration_form")
    def merchant_integration_form(
        request: Request,
        platform: str = Form(...),
        outlet_id_or_name: str = Form(""),
        is_active: str = Form(""),
    ):
        user, blocked = guard_role(request, "merchant")
        if blocked is not None:
            return blocked
        own_merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if own_merchant is None:
            return templates.TemplateResponse(
                request, "home.html",
                home_context(request, error="Akun merchant ini belum memiliki profil toko."),
                status_code=400,
            )
        active = is_active not in ("", "0", "false", "False")
        try:
            saved = pod_service.upsert_integration(
                resolved_db, merchant_id=own_merchant["id"], platform=platform,
                outlet_id_or_name=outlet_id_or_name, is_active=active,
            )
        except (ValidationError, MerchantNotFoundError) as exc:
            return templates.TemplateResponse(
                request, "merchant.html",
                merchant_context(request, own_merchant, error=str(exc)),
                status_code=_error_status(exc),
            )
        success = (
            f"{saved['platform_name']} {'diaktifkan' if saved['is_active'] else 'dinonaktifkan'}"
            f" untuk {own_merchant['nama_toko']}"
            + (f" (outlet: {saved['outlet_id_or_name']})." if saved["outlet_id_or_name"] else ".")
        )
        return templates.TemplateResponse(
            request, "merchant.html",
            merchant_context(request, own_merchant, success=success),
        )

    @app.post("/merchant/staking/topup", name="merchant_staking_topup_form")
    def merchant_staking_topup_form(
        request: Request,
        topup_amount: str = Form(""),
        custom_amount_idr: str = Form(""),
        amount_idr: str = Form(""),
    ):
        user, blocked = guard_role(request, "merchant")
        if blocked is not None:
            return blocked
        own_merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if own_merchant is None:
            return templates.TemplateResponse(
                request, "home.html",
                home_context(request, error="Akun merchant ini belum memiliki profil toko."),
                status_code=400,
            )
        raw_amount = amount_idr.strip() or (
            custom_amount_idr.strip() if topup_amount.strip() in ("", "custom")
            else topup_amount.strip()
        )
        try:
            outcome = pod_service.topup_staking(
                resolved_db, merchant_id=own_merchant["id"], amount_idr=raw_amount,
            )
        except (ValidationError, MerchantNotFoundError) as exc:
            return templates.TemplateResponse(
                request, "merchant.html",
                merchant_context(request, own_merchant, error=str(exc)),
                status_code=_error_status(exc),
            )
        updated = outcome["merchant"]
        success = (
            f"Top-up staking berhasil: +Rp{format_idr(outcome['topup_amount_idr'])} "
            f"→ saldo staking Rp{format_idr(updated['saldo_staking_idr'])}. "
            f"Kuota harian bertambah +Rp{format_idr(outcome['quota_added_idr'])} "
            f"(sekarang Rp{format_idr(updated['kuota_harian_idr'])}/hari, 3x staking). "
            f"Tier: {updated['staking_tier']['label']}."
        )
        return templates.TemplateResponse(
            request, "merchant.html",
            merchant_context(request, updated, success=success),
        )

    @app.post("/merchant/verify", name="merchant_verify_form")
    def merchant_verify_form(
        request: Request,
        store_address: str = Form(""),
        store_profile_link: str = Form(""),
    ):
        user, blocked = guard_role(request, "merchant")
        if blocked is not None:
            return blocked
        own_merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if own_merchant is None:
            return templates.TemplateResponse(
                request, "home.html",
                home_context(request, error="Akun merchant ini belum memiliki profil toko."),
                status_code=400,
            )
        try:
            updated = pod_service.verify_merchant_store(
                resolved_db,
                merchant_id=own_merchant["id"],
                store_address=store_address,
                store_profile_link=store_profile_link,
            )
        except (ValidationError, MerchantNotFoundError) as exc:
            return templates.TemplateResponse(
                request, "merchant_level.html",
                merchant_context(request, own_merchant, error=str(exc)),
                status_code=_error_status(exc),
            )
        success = (
            f"Warung terverifikasi (Gratis Rp0)! Status sekarang: "
            f"{updated['partner_level']['label']} · Kuota harian aktif "
            f"Rp{format_idr(updated['effective_kuota_harian_idr'])}/hari."
        )
        return templates.TemplateResponse(
            request, "merchant_level.html",
            merchant_context(request, updated, success=success),
        )

    @app.post("/api/merchant/verify")
    def merchant_verify_api(request: Request, payload: VerifyStoreIn):
        user = current_user(request)
        if user is None:
            return JSONResponse({"detail": "Autentikasi wajib."}, status_code=401)
        if user["role"] != "merchant":
            return JSONResponse({"detail": "Khusus role merchant."}, status_code=403)
        own_merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if own_merchant is None:
            return JSONResponse({"detail": "Profil merchant tidak ditemukan."}, status_code=404)
        try:
            updated = pod_service.verify_merchant_store(
                resolved_db,
                merchant_id=own_merchant["id"],
                store_address=payload.store_address,
                store_profile_link=payload.store_profile_link,
            )
            return {"merchant": updated}
        except (ValidationError, MerchantNotFoundError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=_error_status(exc))

    @app.get("/api/merchant/orders/live-status")
    def merchant_orders_live_status_api(request: Request, ids: str = ""):
        user = current_user(request)
        if user is None:
            return JSONResponse({"detail": "Autentikasi wajib."}, status_code=401)
        if user["role"] != "merchant":
            return JSONResponse({"detail": "Khusus role merchant."}, status_code=403)
        own_merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if own_merchant is None:
            return JSONResponse({"detail": "Profil merchant tidak ditemukan."}, status_code=404)
        watch_ids = [
            int(tok) for tok in str(ids or "").split(",") if tok.strip().isdigit()
        ][:20]
        return pod_service.get_merchant_live_orders_status(
            resolved_db,
            merchant_id=own_merchant["id"],
            watch_order_ids=watch_ids,
        )

    @app.post("/api/merchant/integrations/sync-detected")
    def merchant_sync_detected_apps_api(request: Request, payload: SyncDetectedAppsIn):
        """Sinkronkan integrasi delivery berdasarkan aplikasi yang terdeteksi di HP Android."""
        user = current_user(request)
        if user is None:
            return JSONResponse({"detail": "Autentikasi wajib."}, status_code=401)
        if user["role"] != "merchant":
            return JSONResponse({"detail": "Khusus role merchant."}, status_code=403)
        own_merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if own_merchant is None:
            return JSONResponse({"detail": "Profil merchant tidak ditemukan."}, status_code=404)

        default_labels = {
            "GOFOOD": "Terdeteksi di HP (GoBiz)",
            "GRABFOOD": "Terdeteksi di HP (GrabMerchant)",
            "SHOPEEFOOD": "Terdeteksi di HP (Shopee Partner)",
        }
        detected_set = {str(p or "").strip().upper() for p in payload.detected_platforms}
        existing = {
            i["platform"]: i
            for i in pod_service.list_integrations(resolved_db, own_merchant["id"])
        }
        changed = False
        for plat in pod_service.INTEGRATION_PLATFORMS:
            want_active = plat in detected_set
            cur = existing.get(plat) or {}
            cur_active = bool(cur.get("is_active"))
            cur_outlet = str(cur.get("outlet_id_or_name") or "").strip()
            outlet = cur_outlet or (default_labels[plat] if want_active else "")
            if cur_active != want_active or (want_active and not cur_outlet):
                pod_service.upsert_integration(
                    resolved_db,
                    merchant_id=own_merchant["id"],
                    platform=plat,
                    outlet_id_or_name=outlet,
                    is_active=want_active,
                )
                changed = True

        updated = pod_service.list_integrations(resolved_db, own_merchant["id"])
        return {
            "changed": changed,
            "integrations": updated,
            "active_platforms": [i["platform_name"] for i in updated if i["is_active"]],
        }

    @app.post("/api/courier/integrations/sync-detected")
    def courier_sync_detected_apps_api(request: Request, payload: SyncDetectedAppsIn):
        """Sinkronkan integrasi aplikasi driver berdasarkan aplikasi yang terdeteksi di HP Android."""
        user = current_user(request)
        if user is None:
            return JSONResponse({"detail": "Autentikasi wajib."}, status_code=401)
        if user["role"] != "courier":
            return JSONResponse({"detail": "Khusus role courier."}, status_code=403)

        default_labels = {
            "GOFOOD": "Terdeteksi di HP (GoPartner)",
            "GRABFOOD": "Terdeteksi di HP (Grab Driver)",
            "SHOPEEFOOD": "Terdeteksi di HP (ShopeeFood Driver)",
        }
        detected_set = {str(p or "").strip().upper() for p in payload.detected_platforms}
        existing = {
            i["platform"]: i
            for i in pod_service.list_courier_integrations(resolved_db, user["id"])
        }
        changed = False
        for plat in pod_service.INTEGRATION_PLATFORMS:
            want_active = plat in detected_set
            cur = existing.get(plat) or {}
            cur_active = bool(cur.get("is_active"))
            cur_code = str(cur.get("driver_code_or_plate") or "").strip()
            code = cur_code or (default_labels[plat] if want_active else "")
            if cur_active != want_active or (want_active and not cur_code):
                pod_service.upsert_courier_integration(
                    resolved_db,
                    user_id=user["id"],
                    platform=plat,
                    driver_code_or_plate=code,
                    is_active=want_active,
                )
                changed = True

        updated = pod_service.list_courier_integrations(resolved_db, user["id"])
        return {
            "changed": changed,
            "integrations": updated,
            "active_driver_platforms": [i["platform_name"] for i in updated if i["is_active"]],
        }

    # ------------------------------------------------------------------
    # Ruang Kerja Kurir (/courier) — guard: courier
    # ------------------------------------------------------------------
    @app.get("/courier", name="courier_workspace")
    def courier_workspace(request: Request):
        user, blocked = guard_role(request, "courier")
        if blocked is not None:
            return blocked
        rec_code = read_recovery_flash(request, user["id"])
        ctx = courier_context(request)
        ctx["new_recovery_code"] = rec_code
        response = templates.TemplateResponse(request, "courier.html", ctx)
        if rec_code:
            response.delete_cookie(RECOVERY_FLASH_COOKIE, path="/")
        if request.cookies.get(ERROR_FLASH_COOKIE):
            response.delete_cookie(ERROR_FLASH_COOKIE, path="/")
        return response

    @app.post("/courier/confirm", name="courier_confirm")
    def courier_confirm(
        request: Request,
        claim_code: str = Form(...),
        confirmation_pin: str = Form(...),
    ):
        user, blocked = guard_role(request, "courier")
        if blocked is not None:
            return blocked
        try:
            outcome = pod_service.confirm_claim(
                resolved_db, claim_code.strip(),
                user_id=user["id"], confirmation_pin=confirmation_pin,
                solana_client=client,
            )
        except ClaimNotFoundError as exc:
            return templates.TemplateResponse(
                request, "courier.html",
                courier_context(request, error=str(exc), claim_code=claim_code.strip()), status_code=404,
            )
        except (AlreadyClaimedError, ValidationError, HandshakeExpiredError, UserNotFoundError, PinLockedError) as exc:
            return templates.TemplateResponse(
                request, "courier.html",
                courier_context(request, error=str(exc), claim_code=claim_code.strip()), status_code=_error_status(exc),
            )
        claim = outcome["claim"]
        success = (
            f"Pengantaran terkonfirmasi: {claim['token_amount']} POD (bagian Kurir 30%) "
            f"tercatat ke @{user['handle']}."
            + (" Blok CONFIRMED_MINTED." if outcome["minted"] else " Menunggu konfirmasi Konsumen untuk minting.")
        )
        return templates.TemplateResponse(
            request, "courier.html", courier_context(request, success=success)
        )

    @app.post("/courier/integrations", name="courier_integration_form")
    def courier_integration_form(
        request: Request,
        platform: str = Form(...),
        driver_code_or_plate: str = Form(""),
        is_active: str = Form(""),
    ):
        user, blocked = guard_role(request, "courier")
        if blocked is not None:
            return blocked
        active = is_active not in ("", "0", "false", "False")
        try:
            saved = pod_service.upsert_courier_integration(
                resolved_db, user_id=user["id"], platform=platform,
                driver_code_or_plate=driver_code_or_plate, is_active=active,
            )
        except (ValidationError, UserNotFoundError) as exc:
            return templates.TemplateResponse(
                request, "courier.html",
                courier_context(request, error=str(exc)),
                status_code=_error_status(exc),
            )
        success = (
            f"{saved['driver_app_name']} {'diaktifkan' if saved['is_active'] else 'dinonaktifkan'}"
            f" untuk @{user['handle']}"
            + (f" (kode/plat: {saved['driver_code_or_plate']})." if saved["driver_code_or_plate"] else ".")
        )
        return templates.TemplateResponse(
            request, "courier.html", courier_context(request, success=success)
        )

    # ------------------------------------------------------------------
    # Ruang Kerja Konsumen (/customer) — guard: customer
    # ------------------------------------------------------------------
    @app.get("/customer", name="customer_workspace")
    def customer_workspace(request: Request):
        user, blocked = guard_role(request, "customer")
        if blocked is not None:
            return blocked
        rec_code = read_recovery_flash(request, user["id"])
        ctx = customer_context(request)
        ctx["new_recovery_code"] = rec_code
        response = templates.TemplateResponse(request, "customer.html", ctx)
        if rec_code:
            response.delete_cookie(RECOVERY_FLASH_COOKIE, path="/")
        if request.cookies.get(ERROR_FLASH_COOKIE):
            response.delete_cookie(ERROR_FLASH_COOKIE, path="/")
        return response

    @app.post("/customer/confirm", name="customer_confirm")
    def customer_confirm(
        request: Request,
        claim_code: str = Form(...),
        confirmation_pin: str = Form(...),
    ):
        user, blocked = guard_role(request, "customer")
        if blocked is not None:
            return blocked
        try:
            outcome = pod_service.confirm_claim(
                resolved_db, claim_code.strip(),
                user_id=user["id"], confirmation_pin=confirmation_pin,
                solana_client=client,
            )
        except ClaimNotFoundError as exc:
            return templates.TemplateResponse(
                request, "customer.html",
                customer_context(request, error=str(exc), claim_code=claim_code.strip()), status_code=404,
            )
        except (AlreadyClaimedError, ValidationError, HandshakeExpiredError, UserNotFoundError, PinLockedError) as exc:
            return templates.TemplateResponse(
                request, "customer.html",
                customer_context(request, error=str(exc), claim_code=claim_code.strip()), status_code=_error_status(exc),
            )
        claim = outcome["claim"]
        success = (
            f"Handshake Langkah ke-2 selesai: {claim['token_amount']} POD (bagian Konsumen) "
            f"tercatat ke @{user['handle']} dan bukti dicatat ke Solana Devnet. "
            f"Token tetap TERKUNCI sampai Dual Milestone terpenuhi."
        )
        return templates.TemplateResponse(
            request, "customer.html",
            customer_context(request, success=success, confirmed_pod=claim["token_amount"]),
        )

    # ------------------------------------------------------------------
    # Halaman Klaim QR (publik; mengenali sesi login)
    # ------------------------------------------------------------------
    @app.get("/claim/{claim_code}", name="claim_page")
    def claim_page(request: Request, claim_code: str):
        session_user = current_user(request)
        try:
            # Kenali sesi dulu: bila role sesi cocok dengan claim, akun sesi
            # dipilih otomatis oleh claim_page_data.
            probe = pod_service.get_claim(resolved_db, claim_code)
            preselect = session_user["id"] if (
                session_user and session_user["role"] == probe["role"]
            ) else None
            ctx = claim_context(request, claim_code, user_id=preselect)
        except ClaimNotFoundError:
            return templates.TemplateResponse(
                request, "claim.html",
                {"request": request, "not_found": True, "claim_code": claim_code,
                 "current_user": session_user},
                status_code=404,
            )
        return templates.TemplateResponse(request, "claim.html", ctx)

    @app.post("/claim/{claim_code}", name="claim_submit")
    def claim_submit(
        request: Request,
        claim_code: str,
        confirmation_pin: str = Form(...),
        user_id: str = Form(""),  # diabaikan (legacy form compat)
    ):
        session_user = current_user(request)
        if session_user is None:
            return RedirectResponse(url=f"/?next=/claim/{claim_code}", status_code=303)
        try:
            claim = pod_service.get_claim(resolved_db, claim_code)
        except ClaimNotFoundError:
            return templates.TemplateResponse(
                request, "claim.html",
                {"request": request, "not_found": True, "claim_code": claim_code,
                 "current_user": session_user},
                status_code=404,
            )
        if session_user["role"] != claim["role"]:
            ctx = claim_context(request, claim_code, user_id=session_user["id"], error="Akses ditolak: role akun login tidak sesuai dengan klaim ini.")
            return templates.TemplateResponse(request, "claim.html", ctx, status_code=403)
        try:
            outcome = pod_service.confirm_claim(
                resolved_db, claim_code,
                user_id=session_user["id"], confirmation_pin=confirmation_pin,
                solana_client=client,
            )
        except ClaimNotFoundError:
            return templates.TemplateResponse(
                request, "claim.html",
                {"request": request, "not_found": True, "claim_code": claim_code,
                 "current_user": session_user},
                status_code=404,
            )
        except (AlreadyClaimedError, ValidationError, HandshakeExpiredError, UserNotFoundError, PinLockedError) as exc:
            try:
                ctx = claim_context(request, claim_code, user_id=session_user["id"], error=str(exc))
            except ClaimNotFoundError:
                ctx = {"request": request, "not_found": True, "claim_code": claim_code,
                       "current_user": session_user}
                return templates.TemplateResponse(request, "claim.html", ctx, status_code=404)
            return templates.TemplateResponse(request, "claim.html", ctx, status_code=_error_status(exc))

        claim = outcome["claim"]
        user = outcome["user"]
        if outcome["minted"]:
            success = (
                f"Handshake langkah ke-2 berhasil: status CONFIRMED_MINTED. "
                f"{claim['token_amount']} PoD tercatat ke {user['name']} (@{user['handle']}) "
                f"dan bukti dicatat ke Solana Devnet. Token tetap TERKUNCI sampai "
                f"Dual Milestone terpenuhi: {claim['unlock_requirement']}."
            )
        elif claim["role"] == "courier":
            success = (
                f"Klaim kurir tercatat ke {user['name']} (@{user['handle']}). "
                f"Minting menunggu konfirmasi Konsumen (status masih AWAITING_HANDSHAKE)."
            )
        else:
            success = f"Klaim tercatat ke {user['name']} (@{user['handle']})."
        return templates.TemplateResponse(
            request, "claim.html",
            claim_context(
                request, claim_code, user_id=user["id"], success=success,
                confirmed_pod=claim["token_amount"] if outcome["minted"] else None,
            ),
        )

    # ------------------------------------------------------------------
    # PODPAY Scan (publik)
    # ------------------------------------------------------------------
    @app.get("/explorer", name="explorer")
    def explorer_page(request: Request):
        stats, blocks = chain_stats()
        blocks = blocks[:100]
        chain = pod_service.verify_chain(resolved_db)
        return templates.TemplateResponse(
            request, "explorer.html",
            {"request": request, "blocks": blocks, "stats": stats, "chain": chain,
             "solana_wallet": client.wallet_address,
             "solana_token": client.token_mint_info,
             "current_user": current_user(request)},
        )

    # ------------------------------------------------------------------
    # API JSON
    # ------------------------------------------------------------------
    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "service": "podpay",
            "solana_wallet": client.wallet_address,
            "solana_mode": client.mode,
            "solana_rpc": client.rpc_url,
            "solana_token_mint": (client.token_mint_info or {}).get("mint_address"),
            "midtrans": midtrans_client.public_status(),
            "chain": pod_service.verify_chain(resolved_db),
        }

    @app.get("/api/me")
    def me(request: Request):
        user = current_user(request)
        if user is None:
            return JSONResponse({"detail": "Belum login."}, status_code=401)
        return user

    @app.post("/api/register")
    def register_api(payload: RegisterIn, request: Request):
        if not check_auth_rate_limit(request, "register", max_hits=15, window_s=60):
            return JSONResponse({"detail": "Terlalu banyak percobaan pendaftaran. Coba lagi 1 menit lagi."}, status_code=429)
        try:
            outcome = pod_service.register_user(
                resolved_db, full_name=payload.full_name,
                username_or_phone=payload.username_or_phone, role=payload.role,
                shop_name=payload.shop_name,
                referral_code=payload.referral_code,
                password=payload.password,
                address=payload.address,
                lat=payload.lat,
                lng=payload.lng,
                whatsapp_number=payload.whatsapp_number,
            )
        except (ValidationError, UsernameTakenError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=_error_status(exc))
        body = {
            "user": outcome["user"],
            "merchant": outcome["merchant"],
            "recovery_code": outcome.get("recovery_code"),
            "workspace": WORKSPACE_BY_ROLE[outcome["user"]["role"]],
        }
        response = JSONResponse(body, status_code=201)
        set_session_cookie(response, outcome["user"])
        return response

    @app.post("/api/login")
    def login_api(payload: LoginIn, request: Request):
        if not check_auth_rate_limit(request, "login", max_hits=20, window_s=60):
            return JSONResponse({"detail": "Terlalu banyak percobaan login. Tunggu 1 menit."}, status_code=429)
        try:
            if payload.handle:
                user = pod_service.authenticate_user(resolved_db, handle=payload.handle, password=payload.password or "")
            else:
                if not demo_login_on or is_prod:
                    return JSONResponse({"detail": "Login cepat demo dinonaktifkan. Gunakan handle + password/PIN."}, status_code=403)
                picked = payload.demo_user_id or payload.user_id
                if not picked:
                    return JSONResponse({"detail": "handle+password atau demo_user_id wajib diisi."}, status_code=400)
                user = pod_service.get_user(resolved_db, int(picked))
                if user.get("handle") not in _DEMO_HANDLES:
                    return JSONResponse({"detail": "Login cepat demo hanya untuk akun demo bawaan."}, status_code=403)
        except (ValidationError, UserNotFoundError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=_error_status(exc))
        response = JSONResponse({"user": user, "workspace": WORKSPACE_BY_ROLE[user["role"]]})
        set_session_cookie(response, user)
        return response

    def require_api_role(request: Request, role: str):
        user = current_user(request)
        if user is None:
            return None, JSONResponse({"detail": "Autentikasi diperlukan. Silakan login."}, status_code=401)
        if user["role"] != role:
            return None, JSONResponse({"detail": f"Akses ditolak: endpoint ini khusus role {role}."}, status_code=403)
        return user, None

    def resolve_merchant_id(request: Request, _merchant_id_arg=None):
        """Merchant dari sesi (wajib). Argumen merchant_id diabaikan demi keamanan."""
        user, err = require_api_role(request, "merchant")
        if err is not None:
            return None, err
        profile = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if profile is None:
            return None, JSONResponse({"detail": "Akun merchant ini belum memiliki profil toko."}, status_code=400)
        return profile["id"], None

    @app.get("/api/merchant/integrations")
    def list_integrations_api(request: Request, merchant_id: int | None = None):
        resolved_id, error = resolve_merchant_id(request, merchant_id)
        if error is not None:
            return error
        return {"merchant_id": resolved_id,
                "integrations": pod_service.list_integrations(resolved_db, resolved_id)}

    @app.post("/api/merchant/integrations")
    def upsert_integration_api(payload: IntegrationIn, request: Request):
        resolved_id, error = resolve_merchant_id(request, payload.merchant_id)
        if error is not None:
            return error
        try:
            saved = pod_service.upsert_integration(
                resolved_db, merchant_id=resolved_id, platform=payload.platform,
                outlet_id_or_name=payload.outlet_id_or_name, is_active=payload.is_active,
            )
        except (ValidationError, MerchantNotFoundError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=_error_status(exc))
        return {"integration": saved,
                "integrations": pod_service.list_integrations(resolved_db, resolved_id)}

    @app.post("/api/merchant/staking/topup")
    def topup_staking_api(payload: TopupIn, request: Request):
        resolved_id, error = resolve_merchant_id(request, payload.merchant_id)
        if error is not None:
            return error
        try:
            outcome = pod_service.topup_staking(
                resolved_db, merchant_id=resolved_id, amount_idr=payload.amount_idr,
            )
        except (ValidationError, MerchantNotFoundError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=_error_status(exc))
        return outcome

    def resolve_courier_user_id(request: Request, _user_id_arg: int | None = None):
        """Courier dari sesi (wajib). Argumen user_id diabaikan demi keamanan."""
        user, err = require_api_role(request, "courier")
        if err is not None:
            return None, err
        return user["id"], None

    @app.get("/api/courier/integrations")
    def list_courier_integrations_api(request: Request, user_id: int | None = None):
        resolved_id, error = resolve_courier_user_id(request, user_id)
        if error is not None:
            return error
        return {"user_id": resolved_id,
                "integrations": pod_service.list_courier_integrations(resolved_db, resolved_id)}

    @app.post("/api/courier/integrations")
    def upsert_courier_integration_api(payload: CourierIntegrationIn, request: Request):
        resolved_id, error = resolve_courier_user_id(request, payload.user_id)
        if error is not None:
            return error
        try:
            saved = pod_service.upsert_courier_integration(
                resolved_db, user_id=resolved_id, platform=payload.platform,
                driver_code_or_plate=payload.driver_code_or_plate, is_active=payload.is_active,
            )
        except (ValidationError, UserNotFoundError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=_error_status(exc))
        return {"integration": saved,
                "integrations": pod_service.list_courier_integrations(resolved_db, resolved_id)}

    @app.post("/api/orders")
    def create_order_api(payload: OrderIn, request: Request):
        user, err = require_api_role(request, "merchant")
        if err is not None:
            return err
        own_merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if own_merchant is None:
            return JSONResponse({"detail": "Akun merchant ini belum memiliki profil toko."}, status_code=400)
        try:
            result = pod_service.create_pod(
                resolved_db,
                merchant_id=own_merchant["id"],
                tx_mode=payload.tx_mode,
                platform=payload.platform,
                order_id=payload.order_id,
                pickup_pin=payload.pickup_pin,
                amount_idr=payload.amount_idr,
                order_note=payload.order_note,
                solana_client=client,
            )
        except (DuplicatePoDError, QuotaExceededError, ValidationError, MerchantNotFoundError, PlatformNotActiveError, SupplyCapError, PinLockedError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=_error_status(exc))
        return order_result_json(request, result)

    @app.post("/api/claims/{claim_code}/confirm")
    def confirm_api(claim_code: str, payload: ConfirmIn, request: Request):
        user = current_user(request)
        if user is None:
            return JSONResponse({"detail": "Autentikasi diperlukan. Silakan login."}, status_code=401)
        # Identitas dari sesi; payload.user_id diabaikan.
        try:
            claim = pod_service.get_claim(resolved_db, claim_code)
        except ClaimNotFoundError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        if user["role"] != claim["role"]:
            return JSONResponse({"detail": "Akses ditolak: role akun tidak sesuai dengan klaim ini."}, status_code=403)
        try:
            outcome = pod_service.confirm_claim(
                resolved_db, claim_code,
                user_id=user["id"], confirmation_pin=payload.confirmation_pin,
                solana_client=client,
            )
        except (ClaimNotFoundError, UserNotFoundError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except (AlreadyClaimedError, ValidationError, HandshakeExpiredError, PinLockedError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=_error_status(exc))
        return {
            "claim": outcome["claim"], "user": outcome["user"],
            "minted": outcome["minted"], "progress": outcome["progress"],
        }

    @app.get("/api/claims/{claim_code}")
    def claim_api(claim_code: str):
        try:
            return pod_service.claim_page_data(resolved_db, claim_code)
        except ClaimNotFoundError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.get("/api/users")
    def users_api(role: str | None = None):
        if role is not None and role not in pod_service.USER_ROLES:
            return JSONResponse({"detail": f"Role tidak dikenal: {role}"}, status_code=400)
        return {"users": [pod_service.public_user_minimal(u) for u in pod_service.list_users(resolved_db, role=role)]}

    @app.get("/api/users/{user_id}")
    def user_api(user_id: int, request: Request):
        try:
            u = pod_service.get_user(resolved_db, user_id)
            me_user = current_user(request)
            if me_user and int(me_user["id"]) == int(user_id):
                return u
            return pod_service.public_user_minimal(u)
        except UserNotFoundError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.get("/api/merchants/{merchant_id}")
    def merchant_api(merchant_id: int, request: Request):
        try:
            m = pod_service.get_merchant(resolved_db, merchant_id)
            me_user = current_user(request)
            if not (me_user and m.get("user_id") and int(me_user["id"]) == int(m["user_id"])):
                m = {k: v for k, v in m.items() if k not in ("whatsapp_number", "payment_info")}
            return m
        except MerchantNotFoundError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.get("/api/explorer")
    def explorer_api(limit: int = 100):
        return {"blocks": pod_service.list_explorer_blocks(resolved_db, limit=limit),
                "chain": pod_service.verify_chain(resolved_db)}

    # ------------------------------------------------------------------
    # Halaman Publik: Buku Saku / Paper Ekonomi & Bagi Hasil Adil (/paper)
    # ------------------------------------------------------------------
    @app.get("/paper")
    def podpay_paper_page(request: Request):
        stats, _blocks = chain_stats()
        return templates.TemplateResponse(
            request,
            "paper.html",
            {
                "request": request,
                "current_user": current_user(request),
                "stats": stats,
                "chain": pod_service.verify_chain(resolved_db),
                "halving": pod_service.halving_status(stats["total"]),
                "pod_reference_idr": pod_service.POD_REFERENCE_IDR,
                "solana_wallet": client.wallet_address,
                "solana_token": client.token_mint_info,
            },
        )

    # ------------------------------------------------------------------
    # POD-Delivery V2.0 — Merchant Store, Menu, Customer Checkout & Bursa Kurir
    # ------------------------------------------------------------------
    @app.post("/merchant/store-settings")
    def merchant_store_settings_form(
        request: Request,
        is_open: str | None = Form(None),
        store_address: str = Form(""),
        store_lat: str = Form(""),
        store_lng: str = Form(""),
        whatsapp_number: str = Form(""),
        payment_info: str = Form(""),
    ):
        user, redir = guard_role(request, "merchant")
        if redir:
            return redir
        merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if merchant is None:
            return RedirectResponse("/", status_code=303)
        try:
            lat_f = float(store_lat) if str(store_lat).strip() else None
            lng_f = float(store_lng) if str(store_lng).strip() else None
        except ValueError:
            lat_f, lng_f = None, None
        open_flag = is_open is not None and str(is_open).strip() not in ("", "0", "false", "False")
        try:
            delivery_service.update_store_settings(
                resolved_db,
                merchant_id=merchant["id"],
                is_open=open_flag,
                store_address=store_address,
                store_lat=lat_f,
                store_lng=lng_f,
                whatsapp_number=whatsapp_number,
                payment_info=payment_info,
            )
        except ValidationError as exc:
            resp = RedirectResponse("/merchant?tab=menu", status_code=303)
            set_error_flash(resp, str(exc))
            return resp
        return RedirectResponse("/merchant?tab=menu&msg=pengaturan_tersimpan", status_code=303)

    @app.post("/api/merchant/toggle-open")
    def merchant_toggle_open_api(request: Request):
        user = current_user(request)
        if not user or user["role"] != "merchant":
            return JSONResponse({"detail": "Akses ditolak."}, status_code=403)
        merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if merchant is None:
            return JSONResponse({"detail": "Profil warung tidak ditemukan."}, status_code=404)
        cur_open = bool(merchant.get("is_open") if merchant.get("is_open") is not None else 1)
        updated = delivery_service.update_store_settings(
            resolved_db, merchant_id=merchant["id"], is_open=(not cur_open)
        )
        return {"is_open": bool(updated.get("is_open"))}

    @app.post("/merchant/menu/add")
    def merchant_menu_add_form(
        request: Request,
        name: str = Form(...),
        price_idr: str = Form(...),
        description: str = Form(""),
    ):
        user, redir = guard_role(request, "merchant")
        if redir:
            return redir
        merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if merchant is None:
            return RedirectResponse("/", status_code=303)
        try:
            digits_only = "".join(ch for ch in str(price_idr or "") if ch.isdigit())
            if not digits_only:
                raise ValidationError("Harga menu harus berupa angka Rupiah (contoh: 15000).")
            clean_price = int(digits_only)
            delivery_service.create_menu_item(
                resolved_db, merchant_id=merchant["id"], name=name, price_idr=clean_price, description=description
            )
            return RedirectResponse("/merchant?tab=menu&msg=menu_ditambahkan", status_code=303)
        except ValidationError as exc:
            return templates.TemplateResponse(
                request, "merchant.html",
                merchant_context(request, merchant, error=str(exc)),
                status_code=400,
            )

    @app.post("/merchant/menu/{item_id}/toggle")
    def merchant_menu_toggle_form(request: Request, item_id: int, is_available: str = Form("0")):
        user, redir = guard_role(request, "merchant")
        if redir:
            return redir
        merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if merchant is None:
            return RedirectResponse("/", status_code=303)
        delivery_service.toggle_menu_item(
            resolved_db, merchant_id=merchant["id"], item_id=item_id, is_available=(str(is_available) in ("1", "true", "on"))
        )
        return RedirectResponse("/merchant?tab=menu", status_code=303)

    @app.post("/merchant/menu/{item_id}/delete")
    def merchant_menu_delete_form(request: Request, item_id: int):
        user, redir = guard_role(request, "merchant")
        if redir:
            return redir
        merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if merchant is None:
            return RedirectResponse("/", status_code=303)
        delivery_service.delete_menu_item(resolved_db, merchant_id=merchant["id"], item_id=item_id)
        return RedirectResponse("/merchant?tab=menu", status_code=303)

    @app.post("/merchant/delivery-orders/{order_id}/{action}")
    def merchant_delivery_order_action(request: Request, order_id: int, action: str, reason: str = Form("")):
        user, redir = guard_role(request, "merchant")
        if redir:
            return redir
        merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if merchant is None:
            return RedirectResponse("/", status_code=303)
        try:
            delivery_service.merchant_update_order_status(
                resolved_db, merchant_id=merchant["id"], order_id=order_id, action=action, reason=reason
            )
            return RedirectResponse("/merchant?tab=order", status_code=303)
        except ValidationError as exc:
            return templates.TemplateResponse(
                request, "merchant.html",
                merchant_context(request, merchant, error=str(exc)),
                status_code=400,
            )

    @app.get("/api/merchant/delivery-orders")
    def merchant_delivery_orders_api(request: Request):
        user = current_user(request)
        if not user or user["role"] != "merchant":
            return JSONResponse({"detail": "Akses ditolak."}, status_code=403)
        merchant = pod_service.get_merchant_for_user(resolved_db, user["id"])
        if merchant is None:
            return JSONResponse({"detail": "Profil warung tidak ditemukan."}, status_code=404)
        return {"orders": delivery_service.list_merchant_delivery_orders(resolved_db, merchant["id"])}

    @app.post("/customer/location")
    def customer_location_form(
        request: Request,
        default_address: str = Form(""),
        default_lat: str = Form(""),
        default_lng: str = Form(""),
        whatsapp_number: str = Form(""),
    ):
        user, redir = guard_role(request, "customer")
        if redir:
            return redir
        try:
            lat_f = float(default_lat) if str(default_lat).strip() else None
            lng_f = float(default_lng) if str(default_lng).strip() else None
        except ValueError:
            lat_f, lng_f = None, None
        delivery_service.update_user_location(
            resolved_db,
            user_id=user["id"],
            default_address=default_address,
            default_lat=lat_f,
            default_lng=lng_f,
            whatsapp_number=whatsapp_number,
        )
        return RedirectResponse("/customer?tab=pesan&msg=lokasi_tersimpan", status_code=303)

    @app.post("/api/delivery/orders")
    def create_delivery_order_api(request: Request, payload: DeliveryOrderIn):
        user = current_user(request)
        if not user or user["role"] != "customer":
            return JSONResponse({"detail": "Silakan login sebagai Konsumen terlebih dahulu."}, status_code=403)
        try:
            order = delivery_service.create_delivery_order(
                resolved_db,
                customer_user_id=user["id"],
                merchant_id=payload.merchant_id,
                items=[{"menu_item_id": i.menu_item_id, "qty": i.qty} for i in payload.items],
                fulfillment_type=payload.fulfillment_type,
                payment_method=payload.payment_method,
                delivery_address=payload.delivery_address,
                delivery_lat=payload.delivery_lat,
                delivery_lng=payload.delivery_lng,
                delivery_notes=payload.delivery_notes,
                customer_whatsapp=payload.customer_whatsapp,
            )
            return {"ok": True, "order": order}
        except ValidationError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.post("/customer/delivery-orders/{order_id}/confirm")
    def customer_delivery_confirm_form(request: Request, order_id: int, delivery_pin: str = Form("")):
        user, redir = guard_role(request, "customer")
        if redir:
            return redir
        try:
            res = delivery_service.customer_confirm_received(
                resolved_db,
                customer_user_id=user["id"],
                order_id=order_id,
                delivery_pin=delivery_pin,
                solana_client=client,
            )
            minted = int(res.get("minted_customer_pod") or 0)
            return templates.TemplateResponse(
                request, "customer.html",
                customer_context(
                    request,
                    success=f"Pesanan {res['order_code']} selesai! Terima kasih.",
                    confirmed_pod=minted if minted > 0 else None,
                ),
            )
        except ValidationError as exc:
            return templates.TemplateResponse(
                request, "customer.html",
                customer_context(request, error=str(exc)),
                status_code=400,
            )

    @app.get("/api/customer/delivery-orders")
    def customer_delivery_orders_api(request: Request):
        user = current_user(request)
        if not user or user["role"] != "customer":
            return JSONResponse({"detail": "Akses ditolak."}, status_code=403)
        return {"orders": delivery_service.list_customer_delivery_orders(resolved_db, user["id"])}

    @app.post("/api/courier/online")
    def courier_online_api(request: Request, payload: CourierOnlineIn):
        user = current_user(request)
        if not user or user["role"] != "courier":
            return JSONResponse({"detail": "Akses ditolak."}, status_code=403)
        st = delivery_service.set_courier_online(resolved_db, user["id"], payload.is_online)
        return {"is_online": st}

    @app.get("/api/courier/bursa")
    def courier_bursa_api(request: Request):
        user = current_user(request)
        if not user or user["role"] != "courier":
            return JSONResponse({"detail": "Akses ditolak."}, status_code=403)
        return {
            "bursa_orders": delivery_service.list_available_bursa_orders(resolved_db),
            "active_deliveries": delivery_service.list_courier_active_orders(resolved_db, user["id"]),
            "earnings": delivery_service.courier_delivery_earnings(resolved_db, user["id"]),
        }

    @app.post("/courier/bursa/{order_id}/claim")
    def courier_claim_bursa_form(request: Request, order_id: int):
        user, redir = guard_role(request, "courier")
        if redir:
            return redir
        try:
            delivery_service.courier_claim_delivery_order(resolved_db, courier_user_id=user["id"], order_id=order_id)
            return RedirectResponse("/courier?tab=antaran", status_code=303)
        except ValidationError as exc:
            return templates.TemplateResponse(
                request, "courier.html",
                courier_context(request, error=str(exc)),
                status_code=400,
            )

    @app.post("/courier/delivery-orders/{order_id}/pickup")
    def courier_pickup_form(request: Request, order_id: int, pickup_pin: str = Form("")):
        user, redir = guard_role(request, "courier")
        if redir:
            return redir
        try:
            delivery_service.courier_confirm_pickup(
                resolved_db, courier_user_id=user["id"], order_id=order_id, pickup_pin=pickup_pin
            )
            return RedirectResponse("/courier?tab=antaran", status_code=303)
        except ValidationError as exc:
            return templates.TemplateResponse(
                request, "courier.html",
                courier_context(request, error=str(exc)),
                status_code=400,
            )

    @app.get("/api/payment/midtrans/webhook")
    def midtrans_webhook_health():
        """Health/reachability check untuk verifikasi URL webhook Midtrans."""
        return {"ok": True, "service": "podpay-midtrans-webhook", "accepts": "POST"}

    @app.post("/api/payment/midtrans/webhook")
    async def midtrans_webhook_api(request: Request):
        """Webhook resmi Midtrans (Payment Notification URL) dengan verifikasi SHA-512."""
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"detail": "Payload JSON tidak valid."}, status_code=400)
        try:
            res = delivery_service.apply_midtrans_webhook(resolved_db, payload)
            return JSONResponse({"ok": True, "ignored": bool(res.get("ignored"))})
        except ValidationError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.post("/customer/delivery-orders/{order_id}/check-payment")
    def customer_check_payment_form(request: Request, order_id: int):
        user, redir = guard_role(request, "customer")
        if redir:
            return redir
        try:
            delivery_service.sync_midtrans_order_status(
                resolved_db, customer_user_id=user["id"], order_id=order_id
            )
            return RedirectResponse("/customer?tab=pesanan&msg=bayar_dicek", status_code=303)
        except ValidationError as exc:
            resp = RedirectResponse("/customer?tab=pesanan", status_code=303)
            set_error_flash(resp, str(exc))
            return resp

    @app.get("/delivery-scan/{step}/{order_id}")
    def delivery_qr_scan_page(request: Request, step: str, order_id: int, pin: str = ""):
        """Halaman konfirmasi QR POD-Delivery V2.0 (GET aman tanpa mutasi state — submit lewat POST)."""
        st = str(step or "").strip().lower()
        if st not in ("pickup", "confirm"):
            return RedirectResponse("/", status_code=303)
        required_role = "courier" if st == "pickup" else "customer"
        user, redir = guard_role(request, required_role)
        if redir:
            return redir
        return templates.TemplateResponse(
            request,
            "delivery_scan_confirm.html",
            {
                "request": request,
                "current_user": user,
                "step": st,
                "order_id": order_id,
                "pin": str(pin or "").strip()[:8],
            },
        )

    @app.post("/delivery-scan/{step}/{order_id}")
    def delivery_qr_scan_submit(
        request: Request,
        step: str,
        order_id: int,
        pin: str = Form(""),
        pin_manual: str = Form(""),
    ):
        """Eksekusi QR Handshake POD-Delivery V2.0 via POST (anti CSRF/link-preview)."""
        st = str(step or "").strip().lower()
        resolved_pin = str(pin or pin_manual or "").strip()
        if st == "pickup":
            user, redir = guard_role(request, "courier")
            if redir:
                return redir
            try:
                delivery_service.courier_confirm_pickup(
                    resolved_db, courier_user_id=user["id"], order_id=order_id, pickup_pin=resolved_pin
                )
                return RedirectResponse("/courier?tab=antaran&msg=pickup_sukses", status_code=303)
            except ValidationError as exc:
                return templates.TemplateResponse(
                    request, "courier.html",
                    courier_context(request, error=str(exc)),
                    status_code=400,
                )
        if st == "confirm":
            user, redir = guard_role(request, "customer")
            if redir:
                return redir
            try:
                res = delivery_service.customer_confirm_received(
                    resolved_db,
                    customer_user_id=user["id"],
                    order_id=order_id,
                    delivery_pin=resolved_pin,
                    solana_client=client,
                )
                minted = int(res.get("minted_customer_pod") or 0)
                return templates.TemplateResponse(
                    request, "customer.html",
                    customer_context(
                        request,
                        success=f"QR Handshake 2 sukses! Pesanan {res['order_code']} selesai & $POD tercatat di Solana Devnet.",
                        confirmed_pod=minted if minted > 0 else None,
                    ),
                )
            except ValidationError as exc:
                return templates.TemplateResponse(
                    request, "customer.html",
                    customer_context(request, error=str(exc)),
                    status_code=400,
                )
        return RedirectResponse("/", status_code=303)

    @app.post("/customer/delivery-orders/{order_id}/cancel")
    def customer_delivery_cancel_form(request: Request, order_id: int, reason: str = Form("")):
        user, redir = guard_role(request, "customer")
        if redir:
            return redir
        try:
            delivery_service.customer_cancel_delivery_order(
                resolved_db, customer_user_id=user["id"], order_id=order_id, reason=reason
            )
            return RedirectResponse("/customer?tab=pesanan&msg=order_dibatalkan", status_code=303)
        except ValidationError as exc:
            return templates.TemplateResponse(
                request, "customer.html",
                customer_context(request, error=str(exc)),
                status_code=400,
            )

    @app.post("/courier/delivery-orders/{order_id}/cancel")
    def courier_delivery_cancel_form(request: Request, order_id: int):
        user, redir = guard_role(request, "courier")
        if redir:
            return redir
        try:
            delivery_service.courier_cancel_delivery_order(
                resolved_db, courier_user_id=user["id"], order_id=order_id
            )
            return RedirectResponse("/courier?tab=bursa&msg=order_dilepas", status_code=303)
        except ValidationError as exc:
            return templates.TemplateResponse(
                request, "courier.html",
                courier_context(request, error=str(exc)),
                status_code=400,
            )

    # ------------------------------------------------------------------
    # Profil Terpadu, Rekening Tujuan & Keamanan HP Hilang (Semua 3 Peran)
    # ------------------------------------------------------------------
    def _wallet_tab_url(role: str, query: str = "") -> str:
        base = WORKSPACE_BY_ROLE.get(role, "/")
        tab = "saldo" if role == "merchant" else "dompet"
        return f"{base}?tab={tab}" + (f"&{query}" if query else "")

    @app.post("/account/profile")
    def account_profile_update(
        request: Request,
        full_name: str = Form(...),
        whatsapp_number: str = Form(""),
        default_address: str = Form(""),
        payout_provider: str = Form(""),
        payout_account: str = Form(""),
        payout_holder: str = Form(""),
        current_password: str = Form(""),
    ):
        user = current_user(request)
        if not user:
            return RedirectResponse("/", status_code=303)
        try:
            # Jika user sudah memiliki rekening payout dan ingin mengubahnya, wajib verifikasi password saat ini
            old_payout = (
                str(user.get("payout_provider") or "").strip(),
                str(user.get("payout_account") or "").strip(),
                str(user.get("payout_holder") or "").strip(),
            )
            new_payout = (
                str(payout_provider or "").strip(),
                str(payout_account or "").strip(),
                str(payout_holder or "").strip(),
            )
            if any(old_payout) and new_payout != old_payout:
                if not str(current_password or "").strip():
                    raise ValidationError("Masukkan Password/PIN saat ini untuk mengubah rekening/e-wallet tujuan.")
                pod_service.authenticate_user(
                    resolved_db, handle=user["handle"], password=current_password
                )
            delivery_service.update_account_profile(
                resolved_db,
                user_id=user["id"],
                full_name=full_name,
                whatsapp_number=whatsapp_number,
                default_address=default_address,
                payout_provider=payout_provider,
                payout_account=payout_account,
                payout_holder=payout_holder,
            )
            return RedirectResponse(_wallet_tab_url(user["role"], "msg=profil_tersimpan"), status_code=303)
        except (ValidationError, UserNotFoundError) as exc:
            resp = RedirectResponse(_wallet_tab_url(user["role"]), status_code=303)
            set_error_flash(resp, str(exc))
            return resp

    @app.post("/account/password")
    def account_password_change(
        request: Request,
        current_password: str = Form(...),
        new_password: str = Form(...),
    ):
        user = current_user(request)
        if not user:
            return RedirectResponse("/", status_code=303)
        try:
            updated_user = pod_service.change_password(
                resolved_db,
                user_id=user["id"],
                current_password=current_password,
                new_password=new_password,
            )
            # Terbitkan cookie sesi baru (session_version naik -> semua sesi di HP hilang otomatis logout!)
            response = RedirectResponse(_wallet_tab_url(user["role"], "msg=pin_diubah"), status_code=303)
            set_session_cookie(response, updated_user)
            return response
        except (ValidationError, UserNotFoundError) as exc:
            resp = RedirectResponse(_wallet_tab_url(user["role"]), status_code=303)
            set_error_flash(resp, str(exc))
            return resp

    @app.post("/account/recovery-code", name="regenerate_recovery_code")
    def account_recovery_regenerate(
        request: Request,
        current_password: str = Form(...),
    ):
        user = current_user(request)
        if not user:
            return RedirectResponse("/", status_code=303)
        try:
            res = pod_service.regenerate_recovery_code(
                resolved_db,
                user_id=user["id"],
                current_password=current_password,
            )
            response = RedirectResponse(
                _wallet_tab_url(user["role"], "msg=kode_pemulihan_baru"), status_code=303
            )
            set_recovery_flash(response, user["id"], res["recovery_code"])
            return response
        except (ValidationError, UserNotFoundError) as exc:
            resp = RedirectResponse(_wallet_tab_url(user["role"]), status_code=303)
            set_error_flash(resp, str(exc))
            return resp

    # ------------------------------------------------------------------
    # Global exception handler — catat error tak terduga ke data/error.log
    # ------------------------------------------------------------------
    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        user = current_user(request)
        ref = log_error(exc, request=request, user=user)
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {"detail": "Terjadi kesalahan internal server.",
                 "error_id": ref},
                status_code=500,
            )
        return templates.TemplateResponse(
            request, "error.html",
            {"request": request, "error_id": ref,
             "error_message": None if is_prod else str(exc)},
            status_code=500,
        )

    # ------------------------------------------------------------------
    # Endpoint admin/lokal: baca log error terakhir (terkunci di produksi)
    # ------------------------------------------------------------------
    @app.get("/api/admin/error-log")
    def error_log_api(request: Request, limit: int = 50):
        admin_token = os.getenv("PODPAY_ADMIN_TOKEN", "").strip()
        if is_prod or admin_token:
            supplied = (request.headers.get("x-admin-token") or "").strip()
            if not admin_token or not hmac.compare_digest(supplied, admin_token):
                return JSONResponse({"detail": "Akses ditolak (khusus admin)."}, status_code=403)
        safe_limit = max(0, min(int(limit or 0), 200))
        entries = read_last_errors(limit=safe_limit)
        return {"error_log": entries, "count": len(entries),
                "log_file": str(ERROR_LOG_FILE)}

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    host = os.getenv("POD_HOST", "0.0.0.0")
    port = int(os.getenv("POD_PORT", "49001"))
    uvicorn.run("app:app", host=host, port=port, reload=False)
