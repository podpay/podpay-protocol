"""Integrasi Midtrans Core API QRIS Dinamis, Verifikasi Webhook SHA-512 & Auto-Refund untuk PODPAY.

Konfigurasi dibaca dari environment variable atau file lokal `.env` (gitignored):
    MIDTRANS_MODE=sandbox          # 'sandbox' atau 'production'
    MIDTRANS_SERVER_KEY=SB-Mid-server-...
    MIDTRANS_CLIENT_KEY=SB-Mid-client-...

Keamanan:
    - Server Key TIDAK PERNAH dicetak ke log atau dikirim ke browser.
    - Webhook wajib lolos verifikasi tanda tangan SHA-512:
      SHA512(order_id + status_code + gross_amount + server_key) == signature_key.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

from .database import BASE_DIR

ENV_FILE_PATH = BASE_DIR / ".env"


def _read_dotenv(env_path: Path = ENV_FILE_PATH) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not env_path.exists():
        return out
    try:
        for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                v = v[1:-1]
            elif " #" in v:
                v = v.split(" #", 1)[0].strip()
            if k:
                out[k] = v
    except Exception:
        pass
    return out


def get_midtrans_config(env_path: Path = ENV_FILE_PATH) -> Dict[str, Any]:
    file_env = _read_dotenv(env_path)
    raw_mode = (os.getenv("MIDTRANS_MODE") or file_env.get("MIDTRANS_MODE") or "sandbox").strip().lower()
    if raw_mode in ("prod", "live"):
        mode = "production"
    elif raw_mode in ("sandbox", "production"):
        mode = raw_mode
    else:
        mode = "sandbox"
    server_key = (os.getenv("MIDTRANS_SERVER_KEY") or file_env.get("MIDTRANS_SERVER_KEY") or "").strip()
    client_key = (os.getenv("MIDTRANS_CLIENT_KEY") or file_env.get("MIDTRANS_CLIENT_KEY") or "").strip()
    signature_key = (os.getenv("MIDTRANS_SIGNATURE_KEY") or file_env.get("MIDTRANS_SIGNATURE_KEY") or "").strip()
    qris_acquirer = (os.getenv("MIDTRANS_QRIS_ACQUIRER") or file_env.get("MIDTRANS_QRIS_ACQUIRER") or "gopay").strip().lower() or "gopay"
    api_base = "https://api.midtrans.com" if mode == "production" else "https://api.sandbox.midtrans.com"
    mode_mismatch = (
        (mode == "production" and server_key.startswith("SB-"))
        or (mode == "sandbox" and server_key.startswith("Mid-server-"))
    )
    return {
        "mode": mode,
        "is_sandbox": mode != "production",
        "configured": bool(server_key),
        "server_key": server_key,
        "client_key": client_key,
        "signature_key": signature_key,
        "qris_acquirer": qris_acquirer,
        "mode_mismatch": mode_mismatch,
        "api_base": api_base,
    }


def is_configured(env_path: Path = ENV_FILE_PATH) -> bool:
    return bool(get_midtrans_config(env_path)["configured"])


def public_status(env_path: Path = ENV_FILE_PATH) -> Dict[str, Any]:
    cfg = get_midtrans_config(env_path)
    return {
        "configured": cfg["configured"],
        "mode": cfg["mode"],
        "is_sandbox": cfg["is_sandbox"],
    }


def _auth_header(server_key: str) -> str:
    token = base64.b64encode(f"{server_key}:".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _http_json(
    method: str,
    url: str,
    *,
    server_key: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 15,
) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": _auth_header(server_key),
    }
    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
            if not isinstance(data, dict):
                data = {"status_message": str(data)}
            return data
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            data = json.loads(raw)
        except Exception:
            data = {"status_message": raw or f"HTTP {exc.code}"}
        if not isinstance(data, dict):
            data = {"status_message": str(data)}
        data["_http_status"] = exc.code
        return data
    except Exception as exc:
        return {"_http_status": 0, "status_message": str(exc)}


def charge_qris(
    *,
    order_code: str,
    gross_amount_idr: int,
    customer_name: str = "Pembeli PODPAY",
    customer_phone: str = "",
    env_path: Path = ENV_FILE_PATH,
) -> Dict[str, Any]:
    """Buat tagihan QRIS Dinamis Midtrans (Core API /v2/charge, payment_type=qris)."""
    cfg = get_midtrans_config(env_path)
    if not cfg["configured"]:
        return {"ok": False, "error": "Midtrans belum dikonfigurasi."}
    clean_code = str(order_code or "").strip()
    if not clean_code or int(gross_amount_idr or 0) <= 0:
        return {"ok": False, "error": "Order code atau nominal QRIS tidak valid."}

    cust_details: Dict[str, Any] = {
        "first_name": str(customer_name or "Pembeli PODPAY")[:40],
    }
    clean_phone = str(customer_phone or "").strip()[:20]
    if clean_phone:
        cust_details["phone"] = clean_phone

    payload: Dict[str, Any] = {
        "payment_type": "qris",
        "transaction_details": {
            "order_id": clean_code,
            "gross_amount": int(gross_amount_idr),
        },
        "qris": {"acquirer": cfg["qris_acquirer"]},
        "customer_details": cust_details,
        "custom_expiry": {
            "expiry_duration": 15,
            "unit": "minute",
        },
    }
    res = _http_json("POST", f"{cfg['api_base']}/v2/charge", server_key=cfg["server_key"], payload=payload)
    status_code = str(res.get("status_code") or "")
    if status_code not in ("200", "201"):
        return {
            "ok": False,
            "error": res.get("status_message") or "Gagal membuat QRIS Midtrans.",
            "raw_status": status_code,
        }

    qr_url = ""
    for act in res.get("actions") or []:
        if isinstance(act, dict) and act.get("name") == "generate-qr-code" and act.get("url"):
            qr_url = str(act["url"])
            break
    qr_string = str(res.get("qr_string") or "")
    if not qr_url and not qr_string:
        return {
            "ok": False,
            "error": "Midtrans tidak mengembalikan data QRIS (qr_url/qr_string kosong).",
            "raw_status": status_code,
        }

    return {
        "ok": True,
        "provider": "MIDTRANS",
        "mode": cfg["mode"],
        "transaction_id": str(res.get("transaction_id") or ""),
        "order_id": str(res.get("order_id") or clean_code),
        "qr_url": qr_url,
        "qr_string": qr_string,
        "expiry_time": str(res.get("expiry_time") or ""),
        "transaction_status": str(res.get("transaction_status") or "pending"),
    }


def check_status(order_code: str, env_path: Path = ENV_FILE_PATH) -> Dict[str, Any]:
    """Cek status transaksi terbaru langsung ke Midtrans (/v2/{order_id}/status)."""
    cfg = get_midtrans_config(env_path)
    if not cfg["configured"]:
        return {"ok": False, "error": "Midtrans belum dikonfigurasi."}
    safe_id = urllib.parse.quote(str(order_code or "").strip(), safe="")
    if not safe_id:
        return {"ok": False, "error": "Order code kosong."}
    res = _http_json("GET", f"{cfg['api_base']}/v2/{safe_id}/status", server_key=cfg["server_key"])
    status_code = str(res.get("status_code") or "")
    if not status_code or status_code.startswith("4") or status_code.startswith("5"):
        return {"ok": False, "error": res.get("status_message") or "Status transaksi tidak ditemukan."}
    return {
        "ok": True,
        "order_id": str(res.get("order_id") or order_code),
        "transaction_status": str(res.get("transaction_status") or ""),
        "transaction_id": str(res.get("transaction_id") or ""),
        "gross_amount": str(res.get("gross_amount") or ""),
    }


def refund_order(
    order_code: str,
    *,
    amount_idr: Optional[int] = None,
    reason: str = "Pesanan dibatalkan / gagal kirim di PODPAY",
    env_path: Path = ENV_FILE_PATH,
) -> Dict[str, Any]:
    """Ajukan refund otomatis ke Midtrans jika pesanan yang sudah PAID batal / ditolak warung."""
    cfg = get_midtrans_config(env_path)
    if not cfg["configured"]:
        return {"ok": False, "error": "Midtrans belum dikonfigurasi."}
    safe_id = urllib.parse.quote(str(order_code or "").strip(), safe="")
    if not safe_id:
        return {"ok": False, "error": "Order code kosong."}
    payload: Dict[str, Any] = {
        "refund_key": f"ref-{order_code}",
        "reason": str(reason or "Order dibatalkan")[:120],
    }
    if amount_idr is not None and int(amount_idr) > 0:
        payload["amount"] = int(amount_idr)
    res = _http_json(
        "POST",
        f"{cfg['api_base']}/v2/{safe_id}/refund",
        server_key=cfg["server_key"],
        payload=payload,
    )
    status_code = str(res.get("status_code") or "")
    if status_code in ("200", "201"):
        return {"ok": True, "refund_status": str(res.get("transaction_status") or "refund")}
    return {
        "ok": False,
        "error": res.get("status_message") or "Refund otomatis ditolak Midtrans.",
        "raw_status": status_code,
    }


def verify_webhook_signature(
    payload: Dict[str, Any],
    *,
    server_key: Optional[str] = None,
    env_path: Path = ENV_FILE_PATH,
) -> bool:
    """Verifikasi signature SHA-512 asli dari Midtrans Webhook.

    Mendukung Granular Access Keys Midtrans terbaru (`MIDTRANS_SIGNATURE_KEY` / Signature Secret Key)
    sekaligus kompatibel dengan legacy `MIDTRANS_SERVER_KEY`.
    """
    cfg = get_midtrans_config(env_path)
    candidate_keys = []
    if server_key is not None:
        if not server_key:
            return False
        candidate_keys.append(server_key)
    else:
        if cfg.get("signature_key"):
            candidate_keys.append(cfg["signature_key"])
        if cfg.get("server_key") and cfg["server_key"] not in candidate_keys:
            candidate_keys.append(cfg["server_key"])
    if not candidate_keys:
        return False
    order_id = str(payload.get("order_id") or "")
    status_code = str(payload.get("status_code") or "")
    gross_amount = str(payload.get("gross_amount") or "")
    signature_key = str(payload.get("signature_key") or "").strip().lower()
    if not (order_id and status_code and gross_amount and signature_key):
        return False
    for key in candidate_keys:
        raw = f"{order_id}{status_code}{gross_amount}{key}".encode("utf-8")
        expected = hashlib.sha512(raw).hexdigest().lower()
        if hmac.compare_digest(expected, signature_key):
            return True
    return False
