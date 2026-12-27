"""Integrasi Solana Devnet untuk PoD Protocol (Fase 1).

Peran klien ini sederhana dan sengaja defensif:

* Memuat wallet Devnet proyek dari ``devnet_keypair.json``; bila file belum
  ada, wallet baru digenerate (file JSON berisi 64 byte rahasia ala
  ``solana-keygen``) — path itu wajib masuk ``.gitignore``.
* Setiap PoD baru dicatat ke Devnet sebagai transaksi berisi **Memo**
  (program Memo v2) yang memuat platform, order_id, nominal, dan potongan
  ``pod_hash`` — bukti eksistensi (proof-of-existence) yang murah dan
  tidak memindahkan aset apa pun.
* **Fallback wajib**: mode ``offline``/``simulated`` tidak menyentuh jaringan
  sama sekali; mode ``auto`` (default) mencoba transaksi asli, tetapi
  *semua* kegagalan (lambat, rate-limit 429, wallet belum punya SOL untuk fee,
  RPC down, dll.) ditangkap dan diganti signature simulasi deterministik.
  Kegagalan Devnet tidak boleh menggagalkan PoD kasir.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from .database import BASE_DIR

# SPL Memo Program v2 (terverifikasi dari dokumentasi Solana).
MEMO_PROGRAM_ID = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"
DEFAULT_RPC_URL = "https://api.devnet.solana.com"
DEFAULT_KEYPAIR_PATH = BASE_DIR / "devnet_keypair.json"

VALID_MODES = ("auto", "offline", "simulated", "devnet")


def simulated_signature(pod_hash: str) -> str:
    """Signature simulasi deterministik: pod_hash sama -> signature sama.

    64 byte hasil SHA-512 dibungkus ``solders.Signature`` agar tampil
    seperti signature Solana asli (base58, 88 karakter).
    """
    digest = hashlib.sha512(f"pod-protocol:simulated:{pod_hash}".encode("utf-8")).digest()
    try:
        from solders.signature import Signature

        return str(Signature.from_bytes(digest))
    except Exception:  # pragma: no cover - solders selalu terinstal di MVP
        return digest.hex()


def load_or_create_keypair(keypair_path: str | Path | None = None):
    """Muat keypair dari file JSON, atau buat baru bila belum ada.

    File yang sudah ada tetapi rusak akan menaikkan ``ValueError`` —
    wallet tidak pernah ditimpa diam-diam.
    """
    from solders.keypair import Keypair

    path = Path(keypair_path) if keypair_path is not None else DEFAULT_KEYPAIR_PATH
    if path.exists():
        raw = path.read_text(encoding="utf-8").strip()
        try:
            if raw.startswith("["):
                return Keypair.from_json(raw)
            data = json.loads(raw)
            if isinstance(data, list):
                return Keypair.from_bytes(bytes(data))
            if isinstance(data, dict) and "secret" in data:
                return Keypair.from_bytes(bytes(data["secret"]))
            return Keypair.from_base58_string(raw)
        except Exception as exc:
            raise ValueError(
                f"File keypair {path} rusak/tidak valid; perbaiki atau hapus manual. "
                f"Detail: {exc}"
            ) from exc

    keypair = Keypair()  # generate acak (API solders 0.26: Keypair(), bukan .generate())
    path.parent.mkdir(parents=True, exist_ok=True)
    # to_json() menghasilkan string JSON ala solana-keygen: [64 byte int].
    path.write_text(keypair.to_json(), encoding="utf-8")
    return keypair


class SolanaProofClient:
    """Pencatat bukti PoD ke Solana Devnet dengan fallback simulasi."""

    def __init__(
        self,
        keypair_path: str | Path | None = None,
        rpc_url: str | None = None,
        mode: str | None = None,
    ) -> None:
        self.keypair_path = (
            Path(keypair_path) if keypair_path is not None else DEFAULT_KEYPAIR_PATH
        )
        self.rpc_url = rpc_url or os.getenv("POD_SOLANA_RPC_URL", DEFAULT_RPC_URL)
        raw_mode = (mode or os.getenv("POD_SOLANA_MODE", "auto")).strip().lower()
        self.mode = raw_mode if raw_mode in VALID_MODES else "auto"
        self.keypair = load_or_create_keypair(self.keypair_path)
        self._rpc_client = None

    @property
    def wallet_address(self) -> str:
        return str(self.keypair.pubkey())

    # -- kompatibilitas antar bentuk respons solana-py ---------------------
    @staticmethod
    def _unwrap(resp):
        value = getattr(resp, "value", resp)
        return value

    def _rpc(self):
        if self._rpc_client is None:
            from solana.rpc.api import Client

            self._rpc_client = Client(self.rpc_url)
        return self._rpc_client

    def build_memo_text(
        self, pod_hash: str, platform: str, order_id: str, amount_idr: int,
        tx_mode: str | None = None, block_number: int | None = None,
    ) -> str:
        clean_order = str(order_id).replace("|", "/")[:48]
        if tx_mode is not None:
            return (
                f"PODPAY|{tx_mode}|{platform}|{clean_order}|Rp{amount_idr}"
                f"|block:{block_number}|hash:{pod_hash[:24]}"
            )
        return f"PoD Protocol|{platform}|{clean_order}|Rp{amount_idr}|hash:{pod_hash[:24]}"

    def record_pod_memo(
        self, *, pod_hash: str, platform: str, order_id: str, amount_idr: int,
        tx_mode: str | None = None, block_number: int | None = None,
    ) -> dict:
        """Catat bukti PoD. Mengembalikan dict berisi tx_sig + mode.

        Tidak pernah menaikkan exception: kegagalan jaringan apa pun
        menghasilkan ``mode="simulated"``.
        """
        memo = self.build_memo_text(
            pod_hash, platform, order_id, amount_idr,
            tx_mode=tx_mode, block_number=block_number,
        )
        base = {"wallet_address": self.wallet_address, "memo": memo}

        if self.mode in ("offline", "simulated"):
            return {**base, "tx_sig": simulated_signature(pod_hash), "mode": "simulated"}

        try:
            from solders.hash import Hash
            from solders.instruction import AccountMeta, Instruction
            from solders.message import Message
            from solders.pubkey import Pubkey
            from solders.transaction import Transaction

            client = self._rpc()
            latest = self._unwrap(client.get_latest_blockhash())
            blockhash = getattr(latest, "blockhash", latest)
            if not isinstance(blockhash, Hash):
                blockhash = Hash.from_string(str(blockhash))

            memo_ix = Instruction(
                Pubkey.from_string(MEMO_PROGRAM_ID),
                memo.encode("utf-8"),
                [AccountMeta(self.keypair.pubkey(), is_signer=True, is_writable=False)],
            )
            message = Message.new_with_blockhash(
                [memo_ix], self.keypair.pubkey(), blockhash
            )
            tx = Transaction([self.keypair], message, blockhash)
            resp = client.send_transaction(tx)
            tx_sig = str(self._unwrap(resp))
            return {**base, "tx_sig": tx_sig, "mode": "devnet"}
        except Exception as exc:  # lambat / 429 / saldo 0 / RPC down -> simulasi
            return {
                **base,
                "tx_sig": simulated_signature(pod_hash),
                "mode": "simulated",
                "error": str(exc)[:300],
            }

    # Alias deskriptif untuk Fase berikutnya.
    record_pod_proof = record_pod_memo


def get_default_client() -> SolanaProofClient:
    return SolanaProofClient()
