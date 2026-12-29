#!/usr/bin/env python3
"""
PODPAY Solana Vanity Address Generator (multi-core).

Mencari alamat publik Solana yang diawali tepat "podpay" (6 huruf kecil,
case-sensitive) menggunakan multiprocessing + solders.keypair.Keypair.

Begitu ketemu alamat yang cocok:
  * Simpan keypair sebagai array 64-byte JSON (format standar Solana)
    ke data/podpay_vanity_keypair.json
  * Cadangkan devnet_keypair.json lama ke data/devnet_keypair.backup.json
    (jika file tersebut ada)
  * Salin keypair baru ke devnet_keypair.json
  * Cetak alamat publik ke layar, lalu berhenti otomatis.

Semua file .json di data/ dan devnet_keypair.json sudah ter-catat
.gitignore (jangan pernah commit ke GitHub).

Jalankan:
    python scripts/grind_vanity.py
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from multiprocessing import Manager, Process, Value, cpu_count
from pathlib import Path

try:
    from solders.keypair import Keypair
except ImportError as exc:  # pragma: no cover
    print("solders belum terinstal. Jalankan: pip install solders", file=sys.stderr)
    raise

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
VANITY_KEYPAIR_PATH = DATA_DIR / "podpay_vanity_keypair.json"
DEVNET_KEYPAIR_PATH = BASE_DIR / "devnet_keypair.json"
DEVNET_BACKUP_PATH = DATA_DIR / "devnet_keypair.backup.json"

PREFIX = "podpay"
PROGRESS_INTERVAL_SEC = 10  # laporan kemajuan setiap 10 detik
COUNTER_FLUSH_EVERY = 1_000  # tiap sejumlah kunci, flush counter lokal ke shared

# Shared state antar proses
total_checked = Value("Q", 0)  # total kunci yang telah diperiksa (semua worker)
stop_event = None  # di-set di main()


def grind_worker(stop_event, counter, prefix, result_dict):
    """Worker proses: generate keypair berulang hingga cocok prefix atau dihentikan."""
    local_count = 0
    import secrets as _secrets  # noqa: F401  (entropy via solders internal)

    while not stop_event.is_set():
        kp = Keypair()
        pubkey = str(kp.pubkey())
        if pubkey.startswith(prefix):
            if not stop_event.is_set():
                stop_event.set()
                result_dict["address"] = pubkey
                result_dict["secret_bytes"] = list(kp.to_bytes())
                result_dict["found"] = True
            break
        local_count += 1
        if local_count >= COUNTER_FLUSH_EVERY:
            with counter.get_lock():
                counter.value += local_count
            local_count = 0

    # Sisa counter yang belum di-flush.
    with counter.get_lock():
        counter.value += local_count


def _save_keypair_files(secret_bytes: list[int], address: str) -> None:
    """Simpan keypair baru, backup yang lama, lalu ganti devnet_keypair.json."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Simpan keypair vanity baru (format array 64-byte JSON standar Solana).
    VANITY_KEYPAIR_PATH.write_text(
        json.dumps(secret_bytes, separators=(",", ",")) + "\n", encoding="utf-8"
    )

    # 2. Backup devnet_keypair.json lama bila ada.
    if DEVNET_KEYPAIR_PATH.exists():
        os.replace(DEVNET_KEYPAIR_PATH, DEVNET_BACKUP_PATH)

    # 3. Salin hasil baru menjadi devnet_keypair.json aktif.
    os.replace(VANITY_KEYPAIR_PATH, DEVNET_KEYPAIR_PATH)

    print(f"\n=== VANITY ADDRESS DITEMUKAN ===")
    print(f"Alamat publik: {address}")
    print(f"Disimpan ke:   {DEVNET_KEYPAIR_PATH}")
    print(f"Backup lama:   {DEVNET_BACKUP_PATH}")
    print(f"Vanity file:   {VANITY_KEYPAIR_PATH}")
    print("================================\n")


def main() -> None:
    global stop_event

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    n_workers = cpu_count()
    print(f"Memulai pencarian vanity address '{PREFIX}'...")
    print(f"Core CPU terdeteksi: {n_workers} (semua akan digunakan)")
    print(f"Target: alamat Solana yang diawali '{PREFIX}' (6 huruf kecil, case-sensitive)")
    print(f"Laporan kemajuan setiap {PROGRESS_INTERVAL_SEC} detik.")
    print("Tekan Ctrl+C untuk berhenti paksa.\n")

    manager = Manager()
    stop_event = manager.Event()
    result_dict = manager.dict()
    result_dict["found"] = False
    result_dict["address"] = ""
    result_dict["secret_bytes"] = []

    total_checked.value = 0

    def _sigint_handler(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _sigint_handler)

    procs: list[Process] = []
    for _ in range(n_workers):
        p = Process(
            target=grind_worker,
            args=(stop_event, total_checked, PREFIX, result_dict),
        )
        p.start()
        procs.append(p)

    start_time = time.time()
    last_report = start_time
    last_count = 0

    try:
        while True:
            if stop_event.is_set():
                break
            time.sleep(1)
            now = time.time()
            if now - last_report >= PROGRESS_INTERVAL_SEC:
                with total_checked.get_lock():
                    count = total_checked.value
                elapsed = now - start_time
                interval = now - last_report
                rate = (count - last_count) / interval if interval > 0 else 0.0
                print(
                    f"[{time.strftime('%H:%M:%S')}] "
                    f"dicek: {count:,} kunci | "
                    f"kecepatan: {rate:,.0f} kunci/detik | "
                    f"waktu berjalan: {elapsed:.0f} detik"
                )
                last_count = count
                last_report = now
    except KeyboardInterrupt:
        print("\nDihentikan oleh pengguna.")
        stop_event.set()

    # Tunggu semua worker selesai (maksimal 10 detik tiap).
    for p in procs:
        p.join(timeout=10)

    if result_dict.get("found"):
        address = result_dict["address"]
        secret_bytes = result_dict["secret_bytes"]
        _save_keypair_files(secret_bytes, address)
    else:
        print("Pencarian dihentikan sebelum alamat yang cocok ditemukan.")


if __name__ == "__main__":
    main()
