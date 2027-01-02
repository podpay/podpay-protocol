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
ASSOCIATED_TOKEN_PROGRAM_ID = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
TOKEN_PROGRAM_ID_STR = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
SYSTEM_PROGRAM_ID_STR = "11111111111111111111111111111111"
DEFAULT_RPC_URL = "https://api.devnet.solana.com"
DEFAULT_KEYPAIR_PATH = BASE_DIR / "devnet_keypair.json"
DEFAULT_MINT_INFO_PATH = BASE_DIR / "data" / "pod_devnet_mint.json"

VALID_MODES = ("auto", "offline", "simulated", "devnet")


def load_devnet_mint_info(mint_info_path: str | Path | None = None) -> dict | None:
    """Muat info publik SPL Token $POD Devnet (None bila belum di-deploy)."""
    path = Path(mint_info_path) if mint_info_path is not None else DEFAULT_MINT_INFO_PATH
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("mint_address"):
            return data
    except Exception:
        pass
    return None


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
    # Tulis atomik dengan O_CREAT|O_EXCL agar multi-worker tidak menimpa keypair & izin ketat 0o600
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(keypair.to_json())
        return keypair
    except FileExistsError:
        return load_or_create_keypair(path)


class SolanaProofClient:
    """Pencatat bukti PoD ke Solana Devnet dengan fallback simulasi."""

    def __init__(
        self,
        keypair_path: str | Path | None = None,
        rpc_url: str | None = None,
        mode: str | None = None,
        mint_info_path: str | Path | None = None,
    ) -> None:
        self.keypair_path = (
            Path(keypair_path) if keypair_path is not None else DEFAULT_KEYPAIR_PATH
        )
        self.mint_info_path = (
            Path(mint_info_path) if mint_info_path is not None else DEFAULT_MINT_INFO_PATH
        )
        self.rpc_url = rpc_url or os.getenv("POD_SOLANA_RPC_URL", DEFAULT_RPC_URL)
        raw_mode = (mode or os.getenv("POD_SOLANA_MODE", "auto")).strip().lower()
        self.mode = raw_mode if raw_mode in VALID_MODES else "auto"
        self.keypair = load_or_create_keypair(self.keypair_path)
        self._rpc_client = None

    @property
    def wallet_address(self) -> str:
        return str(self.keypair.pubkey())

    @property
    def token_mint_info(self) -> dict | None:
        return load_devnet_mint_info(self.mint_info_path)

    # -- kompatibilitas antar bentuk respons solana-py ---------------------
    @staticmethod
    def _unwrap(resp):
        value = getattr(resp, "value", resp)
        return value

    @classmethod
    def _extract_valid_tx_sig(cls, resp) -> str:
        """Pastikan respons RPC benar-benar signature Solana valid, bukan error object."""
        val = cls._unwrap(resp)
        if isinstance(val, dict) and ("error" in val or "message" in val):
            raise RuntimeError(f"RPC error: {val}")
        sig = str(val or "").strip()
        if not sig or len(sig) < 43 or any(ch.isspace() for ch in sig) or sig.startswith("{"):
            raise RuntimeError(f"Signature RPC tidak valid: {sig[:120]}")
        try:
            from solders.signature import Signature

            Signature.from_string(sig)
        except Exception as exc:
            raise RuntimeError(f"Signature RPC gagal verifikasi base58: {sig[:80]}") from exc
        return sig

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

    def _build_spl_mint_instructions(self, recipients: list[dict] | None) -> list:
        """Bangun instruksi CreateATAIdempotent + MintTo untuk tiap penerima $POD di Devnet."""
        if not recipients:
            return []
        mint_info = self.token_mint_info
        if not mint_info or not mint_info.get("mint_address"):
            return []
        try:
            from solders.instruction import AccountMeta, Instruction
            from solders.pubkey import Pubkey
            from spl.token.instructions import MintToParams, get_associated_token_address, mint_to

            mint_pk = Pubkey.from_string(mint_info["mint_address"])
            token_prog = Pubkey.from_string(TOKEN_PROGRAM_ID_STR)
            ata_prog = Pubkey.from_string(ASSOCIATED_TOKEN_PROGRAM_ID)
            sys_prog = Pubkey.from_string(SYSTEM_PROGRAM_ID_STR)
            decimals = int(mint_info.get("decimals", 6))
            scale = 10 ** decimals
            payer = self.keypair.pubkey()

            # Gabungkan nominal jika 1 wallet muncul lebih dari sekali
            merged: dict[str, int] = {}
            for item in recipients:
                w = str((item or {}).get("wallet") or "").strip()
                amt = int((item or {}).get("token_amount") or 0)
                if not w or amt <= 0:
                    continue
                try:
                    Pubkey.from_string(w)
                except Exception:
                    continue
                merged[w] = merged.get(w, 0) + amt

            ixs = []
            for wallet_str, pod_amt in merged.items():
                owner_pk = Pubkey.from_string(wallet_str)
                ata_pk = get_associated_token_address(owner_pk, mint_pk)
                # CreateAssociatedTokenAccountIdempotent (instruction byte = 1)
                ixs.append(
                    Instruction(
                        ata_prog,
                        bytes([1]),
                        [
                            AccountMeta(payer, is_signer=True, is_writable=True),
                            AccountMeta(ata_pk, is_signer=False, is_writable=True),
                            AccountMeta(owner_pk, is_signer=False, is_writable=False),
                            AccountMeta(mint_pk, is_signer=False, is_writable=False),
                            AccountMeta(sys_prog, is_signer=False, is_writable=False),
                            AccountMeta(token_prog, is_signer=False, is_writable=False),
                        ],
                    )
                )
                ixs.append(
                    mint_to(
                        MintToParams(
                            program_id=token_prog,
                            mint=mint_pk,
                            dest=ata_pk,
                            mint_authority=payer,
                            amount=pod_amt * scale,
                        )
                    )
                )
            return ixs
        except Exception:
            return []

    def record_pod_memo(
        self, *, pod_hash: str, platform: str, order_id: str, amount_idr: int,
        tx_mode: str | None = None, block_number: int | None = None,
        recipients: list[dict] | None = None,
    ) -> dict:
        """Catat bukti PoD (+ mint SPL Token $POD asli jika mint Devnet sudah deploy).

        Tidak pernah menaikkan exception: jika mint SPL gagal (mis. saldo SOL tidak cukup
        untuk rent ATA), otomatis fallback ke Memo-only on-chain; jika Devnet gagal,
        fallback ke ``mode="simulated"``.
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
            memo_ix = Instruction(
                Pubkey.from_string(MEMO_PROGRAM_ID),
                memo.encode("utf-8"),
                [AccountMeta(self.keypair.pubkey(), is_signer=True, is_writable=False)],
            )

            # Coba 1 transaksi atomik: Memo + SPL MintTo ke wallet user Devnet
            mint_ixs = self._build_spl_mint_instructions(recipients)
            spl_err = None
            if mint_ixs:
                try:
                    latest = self._unwrap(client.get_latest_blockhash())
                    blockhash = getattr(latest, "blockhash", latest)
                    if not isinstance(blockhash, Hash):
                        blockhash = Hash.from_string(str(blockhash))
                    message = Message.new_with_blockhash(
                        [memo_ix, *mint_ixs], self.keypair.pubkey(), blockhash
                    )
                    tx = Transaction([self.keypair], message, blockhash)
                    resp = client.send_transaction(tx)
                    tx_sig = self._extract_valid_tx_sig(resp)
                    return {**base, "tx_sig": tx_sig, "mode": "devnet", "spl_minted": True}
                except Exception as exc_spl:
                    spl_err = str(exc_spl)[:200]  # fallback ke Memo-only di bawah

            latest = self._unwrap(client.get_latest_blockhash())
            blockhash = getattr(latest, "blockhash", latest)
            if not isinstance(blockhash, Hash):
                blockhash = Hash.from_string(str(blockhash))
            message = Message.new_with_blockhash(
                [memo_ix], self.keypair.pubkey(), blockhash
            )
            tx = Transaction([self.keypair], message, blockhash)
            resp = client.send_transaction(tx)
            tx_sig = self._extract_valid_tx_sig(resp)
            out = {**base, "tx_sig": tx_sig, "mode": "devnet", "spl_minted": False}
            if spl_err:
                out["spl_error"] = spl_err
            return out
        except Exception as exc:  # lambat / 429 / saldo 0 / RPC down -> simulasi
            return {
                **base,
                "tx_sig": simulated_signature(pod_hash),
                "mode": "simulated",
                "error": str(exc)[:300],
            }

    def mint_to_wallet(self, recipient_wallet: str, amount_pod: int, memo_text: str = "") -> dict:
        """Mint tambahan SPL Token $POD ke satu wallet (mis. bagian Kurir saat klaim setelah CONFIRMED)."""
        if self.mode in ("offline", "simulated") or int(amount_pod or 0) <= 0:
            return {"ok": False, "mode": "simulated"}
        mint_ixs = self._build_spl_mint_instructions(
            [{"wallet": recipient_wallet, "token_amount": int(amount_pod)}]
        )
        if not mint_ixs:
            return {"ok": False, "mode": "not_deployed"}
        try:
            from solders.hash import Hash
            from solders.instruction import AccountMeta, Instruction
            from solders.message import Message
            from solders.pubkey import Pubkey
            from solders.transaction import Transaction

            ixs = list(mint_ixs)
            if memo_text:
                ixs.insert(
                    0,
                    Instruction(
                        Pubkey.from_string(MEMO_PROGRAM_ID),
                        memo_text[:180].encode("utf-8"),
                        [AccountMeta(self.keypair.pubkey(), is_signer=True, is_writable=False)],
                    ),
                )
            client = self._rpc()
            latest = self._unwrap(client.get_latest_blockhash())
            blockhash = getattr(latest, "blockhash", latest)
            if not isinstance(blockhash, Hash):
                blockhash = Hash.from_string(str(blockhash))
            message = Message.new_with_blockhash(ixs, self.keypair.pubkey(), blockhash)
            tx = Transaction([self.keypair], message, blockhash)
            tx_sig = self._extract_valid_tx_sig(client.send_transaction(tx))
            return {"ok": True, "tx_sig": tx_sig, "mode": "devnet"}
        except Exception as exc:
            return {"ok": False, "mode": "simulated", "error": str(exc)[:200]}

    # Alias deskriptif untuk Fase berikutnya.
    record_pod_proof = record_pod_memo


def get_default_client() -> SolanaProofClient:
    return SolanaProofClient()
