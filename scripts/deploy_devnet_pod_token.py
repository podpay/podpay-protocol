"""Deploy SPL Token $POD asli (decimals=6, 0% pre-mine, Freeze Revoked) + Metaplex Metadata di Solana Devnet.

Penggunaan:
    python scripts/deploy_devnet_pod_token.py
    python scripts/deploy_devnet_pod_token.py --check

Keamanan:
    - Private key dimuat lokal dari `devnet_keypair.json` dan TIDAK PERNAH dicetak ke terminal atau file output.
    - Hanya info publik (mint_address, metadata_pda, tx_sig) yang disimpan ke `data/pod_devnet_mint.json`.
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from solana.rpc.api import Client
from solana.rpc.commitment import Confirmed
from solders.hash import Hash
from solders.keypair import Keypair
from solders.instruction import AccountMeta, Instruction
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import CreateAccountParams, create_account
from solders.transaction import Transaction
from spl.token.constants import TOKEN_PROGRAM_ID
from spl.token.instructions import InitializeMintParams, initialize_mint

from pod_core.solana_client import (
    DEFAULT_KEYPAIR_PATH,
    DEFAULT_MINT_INFO_PATH,
    DEFAULT_RPC_URL,
    load_or_create_keypair,
)

METAPLEX_METADATA_PROGRAM_ID = Pubkey.from_string("metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s")
SYSTEM_PROGRAM_ID = Pubkey.from_string("11111111111111111111111111111111")
SYSVAR_RENT_ID = Pubkey.from_string("SysvarRent111111111111111111111111111111111")

POD_TOKEN_NAME = "PODPAY"
POD_TOKEN_SYMBOL = "POD"
POD_TOKEN_DECIMALS = 6
POD_METADATA_URI = "https://podpay.id/static/pod-metadata.json"
MINT_ACCOUNT_SPACE = 82


def _borsh_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def build_create_metadata_v3_ix(
    *,
    metadata_pda: Pubkey,
    mint_pubkey: Pubkey,
    mint_authority: Pubkey,
    payer: Pubkey,
    update_authority: Pubkey,
    name: str,
    symbol: str,
    uri: str,
    is_mutable: bool = True,
) -> Instruction:
    """Bangun instruksi Metaplex Token Metadata CreateMetadataAccountV3 (discriminator = 33)."""
    data = bytearray()
    data.append(33)  # CreateMetadataAccountV3
    # DataV2 struct
    data.extend(_borsh_string(name[:32]))
    data.extend(_borsh_string(symbol[:10]))
    data.extend(_borsh_string(uri[:200]))
    data.extend(struct.pack("<H", 0))  # seller_fee_basis_points = 0
    data.append(0)  # creators: Option<Vec<Creator>> = None
    data.append(0)  # collection: Option<Collection> = None
    data.append(0)  # uses: Option<Uses> = None
    data.append(1 if is_mutable else 0)  # is_mutable
    data.append(0)  # collection_details: Option<CollectionDetails> = None

    accounts = [
        AccountMeta(metadata_pda, is_signer=False, is_writable=True),
        AccountMeta(mint_pubkey, is_signer=False, is_writable=False),
        AccountMeta(mint_authority, is_signer=True, is_writable=False),
        AccountMeta(payer, is_signer=True, is_writable=True),
        AccountMeta(update_authority, is_signer=False, is_writable=False),
        AccountMeta(SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
        AccountMeta(SYSVAR_RENT_ID, is_signer=False, is_writable=False),
    ]
    return Instruction(METAPLEX_METADATA_PROGRAM_ID, bytes(data), accounts)


def _get_blockhash(client: Client) -> Hash:
    latest = client.get_latest_blockhash(commitment=Confirmed).value
    bh = getattr(latest, "blockhash", latest)
    return bh if isinstance(bh, Hash) else Hash.from_string(str(bh))


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy SPL Token $POD di Solana Devnet")
    parser.add_argument("--check", action="store_true", help="Hanya cek saldo Devnet & status deploy")
    parser.add_argument("--force", action="store_true", help="Deploy mint baru walau pod_devnet_mint.json sudah ada")
    parser.add_argument("--rpc", default=DEFAULT_RPC_URL, help="Solana Devnet RPC URL")
    args = parser.parse_args()

    authority = load_or_create_keypair(DEFAULT_KEYPAIR_PATH)
    client = Client(args.rpc)
    bal_lamports = client.get_balance(authority.pubkey(), commitment=Confirmed).value
    bal_sol = bal_lamports / 1_000_000_000

    print(f"PODPAY Devnet Authority : {authority.pubkey()}")
    print(f"RPC URL                 : {args.rpc}")
    print(f"Saldo Devnet SOL        : {bal_sol:.6f} SOL")

    if DEFAULT_MINT_INFO_PATH.exists() and not args.force:
        info = json.loads(DEFAULT_MINT_INFO_PATH.read_text(encoding="utf-8"))
        print(f"Token $POD SUDAH DEPLOY : {info.get('mint_address')}")
        print(f"Solscan Devnet          : {info.get('solscan_token_url')}")
        return 0

    if args.check:
        if bal_sol < 0.05:
            print("STATUS: Butuh minimal 0.05 SOL Devnet. Isi gratis di https://faucet.solana.com/")
            return 2
        print("STATUS: Saldo cukup! Jalankan tanpa --check untuk deploy SPL Token $POD.")
        return 0

    if bal_sol < 0.05:
        print(
            f"ERROR: Saldo SOL Devnet ({bal_sol:.6f} SOL) belum cukup (butuh >= 0.05 SOL).\n"
            f"Kirim 2–5 SOL Devnet GRATIS dari https://faucet.solana.com/ ke:\n"
            f"  {authority.pubkey()}"
        )
        return 1

    # 1) Generate keypair khusus Mint Address $POD (hanya dipakai sekali saat create_account)
    mint_kp = Keypair()
    mint_pubkey = mint_kp.pubkey()
    rent_lamports = client.get_minimum_balance_for_rent_exemption(MINT_ACCOUNT_SPACE).value

    create_ix = create_account(
        CreateAccountParams(
            from_pubkey=authority.pubkey(),
            to_pubkey=mint_pubkey,
            lamports=rent_lamports,
            space=MINT_ACCOUNT_SPACE,
            owner=TOKEN_PROGRAM_ID,
        )
    )
    init_ix = initialize_mint(
        InitializeMintParams(
            program_id=TOKEN_PROGRAM_ID,
            mint=mint_pubkey,
            decimals=POD_TOKEN_DECIMALS,
            mint_authority=authority.pubkey(),
            freeze_authority=None,  # REVOKED sejak Genesis!
        )
    )

    # 2) Derive Metaplex Metadata PDA & gabungkan dalam 1 transaksi atomik!
    metadata_pda, _bump = Pubkey.find_program_address(
        [b"metadata", bytes(METAPLEX_METADATA_PROGRAM_ID), bytes(mint_pubkey)],
        METAPLEX_METADATA_PROGRAM_ID,
    )
    meta_ix = build_create_metadata_v3_ix(
        metadata_pda=metadata_pda,
        mint_pubkey=mint_pubkey,
        mint_authority=authority.pubkey(),
        payer=authority.pubkey(),
        update_authority=authority.pubkey(),
        name=POD_TOKEN_NAME,
        symbol=POD_TOKEN_SYMBOL,
        uri=POD_METADATA_URI,
        is_mutable=True,
    )

    print(f"Men-deploy SPL Token $POD ({mint_pubkey}) + Metaplex Metadata ke Solana Devnet...")
    bh = _get_blockhash(client)
    msg = Message.new_with_blockhash([create_ix, init_ix, meta_ix], authority.pubkey(), bh)
    tx = Transaction([authority, mint_kp], msg, bh)
    sig = str(client.send_transaction(tx).value)
    print(f"TX terkirim: {sig}")
    print("Menunggu konfirmasi Devnet...")
    time.sleep(3)

    # Pastikan konfirmasi
    for _ in range(10):
        st = client.get_signature_statuses([tx.signatures[0]]).value[0]
        if st is not None and st.err is None:
            break
        if st is not None and st.err is not None:
            print(f"ERROR on-chain: {st.err}")
            return 1
        time.sleep(1.5)

    info = {
        "name": POD_TOKEN_NAME,
        "symbol": POD_TOKEN_SYMBOL,
        "mint_address": str(mint_pubkey),
        "decimals": POD_TOKEN_DECIMALS,
        "mint_authority": str(authority.pubkey()),
        "freeze_authority": None,
        "initial_supply": 0,
        "hard_cap_pod": 100_000_000,
        "metadata_pda": str(metadata_pda),
        "metadata_uri": POD_METADATA_URI,
        "deploy_tx_sig": sig,
        "network": "devnet",
        "rpc_url": args.rpc,
        "solscan_token_url": f"https://solscan.io/token/{mint_pubkey}?cluster=devnet",
        "solscan_deploy_tx_url": f"https://solscan.io/tx/{sig}?cluster=devnet",
        "deployed_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    DEFAULT_MINT_INFO_PATH.parent.mkdir(parents=True, exist_ok=True)
    DEFAULT_MINT_INFO_PATH.write_text(json.dumps(info, indent=2), encoding="utf-8")

    print("\n=== DEPLOY SPL TOKEN $POD DEVNET BERHASIL! ===")
    print(f"Contract Address (CA) : {info['mint_address']}")
    print(f"Solscan Token         : {info['solscan_token_url']}")
    print(f"Solscan Deploy TX     : {info['solscan_deploy_tx_url']}")
    print(f"Info disimpan ke      : {DEFAULT_MINT_INFO_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
