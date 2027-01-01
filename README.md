# PODPAY

### A Peer-to-Peer Proof-of-Delivery Value System

> **"Don't trust promises, verify every delivery."**

PODPAY adalah platform ekosistem terpadu **Merchant × Courier × Customer**
yang mengubah setiap serah terima pesanan — dari aplikasi delivery
GoFood, GrabFood, ShopeeFood maupun pembelian langsung di toko — menjadi
bukti digital yang dapat diverifikasi semua pihak: di-hash dengan
SHA-256, dirantai seperti blockchain, dikonfirmasi penerima, dan dicatat
ke Solana Devnet. Token reward (POD) lahir hanya dari transaksi yang
benar-benar terjadi, dan terkunci sampai loyalitas penggunanya terbukti.

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![Solana](https://img.shields.io/badge/Solana-Devnet-9945FF?logo=solana&logoColor=white)
![License](https://img.shields.io/badge/License-TBD-lightgrey)

**Daftar isi:** [Latar Belakang](#latar-belakang-masalah) ·
[Lima Pilar Prinsip](#lima-pilar-prinsip-podpay) ·
[Fitur Utama MVP](#fitur-utama-mvp) ·
[Instalasi & Menjalankan](#instalasi--menjalankan-lokal) ·
[Struktur Proyek](#struktur-folder-proyek) ·
[Roadmap](#roadmap-pengembangan) ·
[Keamanan](#keamanan--catatan-penting-sebelum-publikasi) ·
[Dokumentasi Lengkap](#dokumentasi-lengkap-blueprintmd)

---

## Latar Belakang Masalah

Empat pihak bertemu dalam satu pesanan makanan, tetapi bukti
serah-terimanya tidak dimiliki bersama. Masing-masing pihak hanya
memegang potongan kebenaran — inilah **4-Way Gridlock** yang ingin
dipecahkan PODPAY:

| Pihak | Yang dimilikinya hari ini | Gridlock-nya |
|---|---|---|
| **Toko (Merchant)** | PIN pickup yang hanya terlihat sesaat di tablet/aplikasi | Harus mengetik ulang pesanan dari aplikasi delivery ke sistem lain; tidak punya bukti pengiriman yang bisa diaudit ulang; kuota & insentif promosi platform tidak transparan |
| **Aplikasi Delivery** (GoFood/GrabFood/ShopeeFood) | Data order & PIN asli — satu-satunya sumber kebenaran | Bukti bersifat tertutup (*closed system*): merchant, kurir, dan konsumen tidak bisa memverifikasi apa pun di luar aplikasi |
| **Kurir (Courier)** | PIN penjemputan sesaat di layar | Reputasi & insentif tidak portabel — loyalitas bertahun-tahun hilang begitu berpindah platform; tidak ada bukti pengantaran yang bisa dibawa ke mana pun |
| **Konsumen (Customer)** | Aplikasi di ponselnya | Poin/loyalty terkunci di satu aplikasi, mudah kedaluwarsa, tidak bisa diverifikasi maupun dipindahtangankan; tidak ada bukti bersama bahwa ia benar menerima pesanannya |

Akibatnya sederhana: **tidak ada pihak yang perlu percaya janji pihak
lain — tetapi juga tidak ada pihak yang bisa membuktikan apa pun kepada
pihak lain.** Sengketa "pesanan tidak diterima", PIN yang disalahgunakan,
atau poin yang hilang hanya bisa diputuskan oleh satu platform tertutup.

### Bagaimana PODPAY Menjadi Solusi

PODPAY menaruh satu lapisan bukti bersama di atas keempat pihak —
tanpa menggantikan aplikasi mana pun:

```
Toko menginput Order ID + PIN         Konsumen membuka QR,
aplikasi + nominal (Tahap 1)          memilih akun, memasukkan PIN (Tahap 2)
        │                                       │
        ▼ benar                                 ▼ benar
Blok dibuat: AWAITING_HANDSHAKE        Blok CONFIRMED_MINTED
  • Unified Chained Hash dihitung        • Token ter-mint (Dynamic Split)
  • Kuota staking toko ter-reservasi     • Bukti dicatat ke Solana Devnet (Memo)
        │                                 • Semua orang bisa memverifikasi
        └─ tanpa konfirmasi ─► EXPIRED     di PODPAY Scan (/explorer)
           (orphaned, tak ter-mint)
```

1. **Kasir tidak mengetik ulang menu.** Pesanan sudah ada di aplikasi
   delivery; kasir cukup memasukkan Order ID, PIN penjemputan, dan total
   harga dari aplikasi — atau membiarkan sistem menerbitkan Dynamic
   Counter PIN untuk pembelian langsung di toko.
2. **Bukti dibuat bersama, bukan oleh satu platform.** PIN Tahap 1 dari
   kasir/kurir dan konfirmasi PIN Tahap 2 dari konsumen adalah dua tanda
   tangan kriptografis atas serah terima yang sama.
3. **Reward lahir dari transaksi itu sendiri** (bukan janji promosi):
   token dengan jatah jelas untuk konsumen, kurir, toko, dan protokol —
   dan tetap terkunci sampai loyalitasnya terbukti (**Dual Milestone
   Unlock**).
4. **Semua orang bisa memverifikasi.** Setiap blok berantai hash dan
   tercatat ke Solana Devnet; PODPAY Scan menampilkan seluruh rantai
   beserta tautan Solscan — *"Don't trust promises, verify every
   delivery."*

---

## Lima Pilar Prinsip PODPAY

### 1. A Peer-to-Peer Proof-of-Delivery Value System

PODPAY adalah sistem nilai *peer-to-peer* berbasis bukti pengiriman:
tidak ada perantara tunggal yang dipercaya secara membabi buta. Toko,
Kurir, dan Konsumen saling membuktikan serah terima melalui PIN dan
hash, dan siapa pun dapat memverifikasi rantai bloknya di
[PODPAY Scan](https://solscan.io/?cluster=devnet) — halaman explorer
publik PODPAY sendiri ada di `/explorer`.

### 2. Mint-on-PoD + Halving Otomatis

- **0 pre-mine** — tidak ada token yang diterbitkan di awal. Token baru
  lahir **hanya** saat transaksi selesai terkonfirmasi (*Mint-on-PoD*).
- Rasio dasar mint: **1 POD per Rp1.000** nominal transaksi.
- **Transaksi valid minimum Rp10.000** — transaksi di bawah itu ditolak
  dan tidak pernah menjadi blok.
- **Halving otomatis** — total mint dasar separuhnya setiap 100 blok
  (blok 1–100 penuh, 101–200 separuh, dst.), sama untuk semua merchant.

### 3. Dynamic Mint Split

Pembagian hasil mint menyesuaikan mode transaksi (dibulatkan ke bawah,
sisa rounding ke Konsumen, jumlah split selalu sama dengan total mint):

| Mode | Konsumen | Kurir | Toko | Protokol |
|---|---|---|---|---|
| **DELIVERY_APP** (4-Way Split) | 50% | 30% | 15% | 5% |
| **APP_SELF_PICKUP** (3-Way Split) | 65% | — | 25% | 10% |
| **DIRECT_WALKIN** (3-Way Split) | 65% | — | 25% | 10% |

### 4. Unified Chained SHA-256 Hash

Setiap transaksi adalah satu blok yang terhubung ke hash blok
sebelumnya - seperti blockchain. Hash v2 (aktif) memakai canonical JSON
(`json.dumps(..., sort_keys=True, separators=(",", ":"))`) agar
deterministik lintas implementasi:

```json
{"amount_idr":...,"created_at":"...","merchant_id":...,"order_id":"...","pickup_pin":"...","platform":"...","prev_hash":"...","tx_mode":"..."}
```

`pod_hash = SHA256(canonical_json)`. Blok legacy `hash_version=1` tetap
diverifikasi oleh `verify_chain()` (tampil di `/health`, API, dan
PODPAY Scan) untuk kompatibilitas mundur.

Blok bersifat **immutable**: tidak ada tombol edit/cancel/hapus di
seluruh UI. Satu-satunya transisi status adalah handshake Tahap 2 atau
kedaluwarsa otomatis. `verify_chain()` (tampil di `/health`, API, dan
PODPAY Scan) menghitung ulang seluruh rantai — manipulasi satu angka
saja langsung terdeteksi.

### 5. 2-Step Cryptographic Handshake

- **Tahap 1 — Kasir/Pickup:** PIN resmi aplikasi (atau Dynamic PIN)
  membuat blok `AWAITING_HANDSHAKE` dan mereservasi kuota staking toko.
- **Tahap 2 — Konfirmasi Konsumen:** QR dibuka, akun dipilih, PIN
  dimasukkan -> status `CONFIRMED_MINTED`, token ter-mint, bukti dicatat
  ke Solana Devnet.
- **Kedaluwarsa otomatis:** melewati `expires_at` (30 menit walk-in,
  60 menit aplikasi) tanpa konfirmasi -> `EXPIRED` (orphaned, token
  tidak pernah ter-mint, reservasi kuota dilepas). Tidak ada tombol
  batal dari admin.

Token hasil minting berstatus **LOCKED** sampai **Dual Milestone
Unlock** terpenuhi: Konsumen ≥5x transaksi **dan** akumulasi belanja
≥Rp100.000 (atau 30 hari); Kurir ≥10x pengantaran (atau 30 hari).

---

## Fitur Utama MVP

### Sistem Akun 3 Peran & Halaman Depan Terpadu

- Halaman depan (`/`) menampilkan profil PODPAY, ringkasan 5 Pilar,
  statistik rantai live, dan tombol publik ke `/explorer` **tanpa login** —
  sekaligus berfungsi sebagai **Live Ecosystem Board**: ticker Nilai Acuan
  Voucher (**1 POD = Rp1.000**), **Era Halving aktif** beserta progres
  menuju halving berikutnya, jumlah **Merchant Aktif**, dan validitas
  rantai blok.
- **Mading Digital PODPAY Bulletin** di halaman depan memuat pengumuman
  ekosistem dari tabel `announcements` (ter-seed 3 pengumuman awal:
  Program Genesis Merchant Staking Rp100rb untuk UMKM, Panduan Klaim
  Bonus Pengantaran Kurir, dan Cara Kerja 2-Step Handshake), serta
  **Live Feed** berisi 5 blok `CONFIRMED_MINTED` terbaru (nomor blok,
  nama toko, mode transaksi, total POD yang dibagikan) dengan tombol
  menuju PODPAY Scan (`/explorer`).
- Tiga tab masuk peran (Toko/Merchant, Kurir/Courier, Konsumen/Customer)
  dengan **login password/PIN (min. 6 karakter)**, plus **form Daftar Akun Baru**
  (Nama Lengkap, Username/No. HP, Password/PIN, Peran, Nama Toko khusus Merchant)
  yang otomatis membuat akun `users`, wallet Devnet unik, dan profil merchant
  dengan staking awal UMKM **Rp100.000** (Kuota Harian **Rp300.000** = 3x
  staking, Tier 1 Starter) - dapat dinaikkan kapan saja lewat Top-Up Staking.
- Login cepat akun demo hanya tampil bila `POD_DEMO_LOGIN=1` (default aktif untuk
  lokal/test; default nonaktif saat `PODPAY_ENV=production` kecuali di-set eksplisit).
  Password demo lokal disiapkan untuk pengujian.
- Sesi login disimpan sebagai cookie `podpay_session` HttpOnly SameSite=Lax,
  HMAC-SHA256-signed dengan secret dari `PODPAY_SESSION_SECRET` atau file lokal
  `data/.session_secret` (32-byte acak, gitignored). Tombol *Keluar / Ganti Peran*
  ada di header. Link QR `/claim/{code}` tetap publik dan mengenali sesi yang sedang
  login, namun konfirmasi klaim wajib memakai akun sesi yang sesuai perannya.

### Ruang Kerja Khusus (Mobile-First, Tailored UI)

| Ruang Kerja | Fokus |
|---|---|
| **`/merchant` — Toko** | Kasir 3 mode transaksi, Dynamic Counter PIN + countdown 30 menit, QR Pembeli & Kurir instan, meteran kuota staking harian, **Top-Up Staking & Tier Mitra**, saldo token bagian Toko (15%/25%) |
| **`/courier` — Kurir** | Kartu **Integrasi Aplikasi Driver** (GoFood/Grab/Shopee Driver) dengan sakelar + kode driver/plat opsional & badge aktif, input cepat Kode Klaim / scan QR penjemputan, saldo bagian Kurir (30%), bar progres menuju 10x Pengantaran Tervalidasi, riwayat `CONFIRMED_MINTED` vs `AWAITING_HANDSHAKE` |
| **`/customer` — Konsumen** | Form Kode Klaim & PIN Langkah ke-2 Handshake, saldo bagian Konsumen (50%/65%), bar progres Dual Milestone Unlock (5x transaksi & Rp100.000), katalog penukaran voucher/menu gratis |

### Integrasi Delivery Eksternal GoFood / GrabFood / ShopeeFood

Kartu **Integrasi Delivery App** di `/merchant` memungkinkan setiap toko
mengaktifkan/menonaktifkan GoFood, GrabFood, dan ShopeeFood serta
mengisi ID/Nama Outlet (`merchant_integrations`). Form aplikasi hanya
menampilkan pil platform yang aktif, dan core engine **menolak**
transaksi dari platform yang belum diaktifkan toko tersebut. Form kasir
super ringkas **tanpa input menu** — cukup Order ID, PIN Penjemputan,
dan Total Harga Rp dari aplikasi delivery.

### Integrasi Aplikasi Delivery Driver (Kurir)

Kartu **Integrasi Aplikasi Driver** di `/courier` merepresentasikan
aplikasi driver yang terpasang di HP kurir (mitra pengantar platform
delivery). Kurir dapat mengaktifkan/menonaktifkan GoFood Driver,
GrabFood Driver, dan ShopeeFood Driver serta mengisi **Kode Driver /
Plat Kendaraan** opsional (`courier_integrations`, unik per akun+platform).
Akun kurir demo `@kurir_andi` ter-seed aktif untuk ketiganya; akun kurir
baru mulai dari nol.

**Validasi klaim kurir**: saat kurir mengklaim tiket `DELIVERY_APP`,
core engine memeriksa integrasi driver untuk platform pesanan tersebut —
jika belum aktif, klaim ditolak dengan pesan jelas agar mengaktifkan
aplikasi driver terlebih dahulu. (Klaim non-DELIVERY_APP tidak dibatasi.)

### Referral Anti-Inflasi (2% Protocol-Funded)

Program referral memakai kode/handle pengajak (`referral_code`, mis. `@tokodemo`;
halaman depan mendukung `/?ref=@handle` untuk pra-isi form daftar). **Self-referral
ditolak** dan mendaftar dengan referral memberi **0 POD**.

Bonus cair **hanya** saat pengguna yang diajak terlibat dalam transaksi yang lolos
Handshake `CONFIRMED_MINTED`: **2% dari total mint transaksi** dipotong langsung
dari porsi **Kas Protokol** (bukan mint tambahan) — Delivery 5% -> 3% Protokol + 2%
Pengajak; Walk-In/Self Pick-Up 10% -> 8% Protokol + 2% Pengajak. **Total suplai
tetap 100%**. Riwayat tersimpan di tabel `referral_rewards` (LOCKED/UNLOCKED).

Di `/merchant`, `/courier`, `/customer` tersedia kartu **Program Referral Ekosistem
(Bonus 2% Tanpa Inflasi)** (kode referral, link undangan `https://podpay.id/?ref=@handle`
+ salin cepat, jumlah mitra diajak, riwayat bonus) serta rincian saldo **(1) POD
Transaksi, (2) POD Bonus Referral, (3) Total POD Ter-mint** + Terkunci/Terbuka/Menunggu Handshake.

### Direct Walk-In dengan Dynamic Counter PIN

Untuk pembelian langsung di toko (`PODPAY_WALKIN`), sistem otomatis
menerbitkan **Dynamic Counter PIN 4-digit yang berlaku 30 menit** di
layar kasir (plus kolom catatan pesanan/menu opsional) untuk dimasukkan
Konsumen sebagai konfirmasi — tanpa aplikasi apa pun.

### PODPAY Scan (`/explorer`)

Explorer publik bergaya Solscan: statistik chain, validitas rantai,
dan seluruh blok (Block #, Unified Hash, Prev Hash, mode, status
handshake, split token per akun) beserta tautan langsung ke
`solscan.io/tx/<sig>?cluster=devnet` untuk blok yang tercatat di Solana.

### Lainnya

- **Merchant Staking & kuota harian** — nominal tiap blok ter-reservasi
  dari kuota staking toko sejak Tahap 1, terlepas otomatis saat blok
  kedaluwarsa, reset harian (UTC). Merchant baru mulai ramah-pemula:
  staking **Rp100.000 -> kuota Rp300.000/hari**.

### Progressive Merchant Staking & Top-Up

| Tier Mitra | Syarat saldo staking | Kuota harian (3x staking) |
|---|---|---|
| **Tier 1 — Starter** | ≥ Rp100rb | ≥ Rp300rb/hari |
| **Tier 2 — Growing** | ≥ Rp500rb | ≥ Rp1,5jt/hari |
| **Tier 3 — Super** | ≥ Rp1jt+ | ≥ Rp3jt/hari |

Pemilik toko dapat **top-up staking** kapan saja dari kartu *Top-Up
Staking & Tier Mitra* di `/merchant` (pilihan cepat +Rp100.000 /
+Rp500.000 atau nominal kustom, minimum Rp50.000) maupun endpoint
`POST /api/merchant/staking/topup`. Setiap top-up langsung menambah
saldo staking dan **Kuota Harian otomatis bertambah 3x nilai top-up**
(berlaku hari ini juga), dengan tier dihitung ulang dari saldo baru.
- **Solana Devnet dengan fallback** — bukti dicatat sebagai transaksi
  Memo saat handshake selesai; mode `offline` dan kegagalan jaringan apa
  pun otomatis beralih ke signature simulasi deterministik sehingga
  kasir tidak pernah terhenti karena RPC.
- **API JSON** untuk orders, konfirmasi handshake, users, merchant, dan
  explorer (lihat [`BLUEPRINT.md`](BLUEPRINT.md) §8).

---

## Instalasi & Menjalankan Lokal

### Prasyarat

- Python **3.10+** (proyek dikembangkan & diuji di Python 3.12)
- [Git](https://git-scm.com/downloads) (untuk berkontribusi/publikasi)
- Koneksi internet hanya dibutuhkan untuk memuat CDN Tailwind/QRCode di
  browser dan — opsional — RPC Solana Devnet

### Langkah Instalasi

```powershell
# 1) Salin repo & masuk ke folder proyek
git clone <url-repo-podpay>
cd pod-protocol

# 2) Instal dependensi Python
pip install -r requirements.txt

# 3) Jalankan server (port default 49001)
python app.py
```

Server berjalan di **http://127.0.0.1:49001**:

| URL | Halaman |
|---|---|
| `/` | Halaman Depan — profil, 5 Pilar, statistik, login/daftar |
| `/merchant` | Ruang Kerja Toko (login role merchant) |
| `/courier` | Ruang Kerja Kurir (login role courier) |
| `/customer` | Ruang Kerja Konsumen (login role customer) |
| `/claim/{claim_code}` | Konfirmasi handshake via QR |
| `/explorer` | PODPAY Scan (publik) |

Database SQLite (`data/pod_mvp.db`), wallet Devnet proyek
(`devnet_keypair.json`), dan akun demo dibuat **otomatis** saat pertama
kali aplikasi berjalan — ketiganya sudah masuk `.gitignore` dan tidak
boleh pernah ter-commit.

### Alur Coba Cepat (Demo)

1. Buka `/` -> tab **Toko / Merchant** -> *Masuk* sebagai `@tokodemo`
   (password demo lokal: `demo123`, atau tombol demo cepat bila `POD_DEMO_LOGIN=1`;
   ketiga integrasi delivery demo sudah aktif).
2. Buat transaksi `DELIVERY_APP`: pilih pil GoFood, isi Order ID, PIN Penjemputan,
   Total Harga Rp -> blok `AWAITING_HANDSHAKE` + QR terbit.
3. *Keluar / Ganti Peran* -> tab **Konsumen / Customer** -> masuk sebagai
   `@sari` -> di `/customer` masukkan Kode Klaim QR + PIN yang sama (sesi akun
   wajib cocok peran) -> blok menjadi `CONFIRMED_MINTED`, POD ter-mint & bukti
   Solana dicatat (`ONCHAIN_CONFIRMED` bila Devnet sukses, atau
   `SIMULATED_FALLBACK` saat fallback).
4. Lihat bloknya di `/explorer`. Untuk alur 4-Way Split, *Keluar / Ganti
   Peran* → tab **Kurir / Courier** → masuk sebagai `@kurir_andi` (password
   `demo123`) lalu konfirmasi bagian kurir di `/courier` (kurir DELIVERY_APP
   wajib sudah mengaktifkan integrasi driver platform terkait; akun demo
   sudah aktif ketiganya).

### Konfigurasi (Environment Variables)

| Variabel | Default | Keterangan |
|---|---|---|
| `POD_PORT` | `49001` | Port server |
| `POD_HOST` | `0.0.0.0` | Host bind |
| `POD_DB_PATH` | `data/pod_mvp.db` | Path database SQLite |
| `POD_SOLANA_MODE` | `auto` | `auto` (coba Devnet) atau `offline`/`simulated` (tanpa jaringan) |
| `POD_SOLANA_RPC_URL` | `https://api.devnet.solana.com` | Endpoint RPC Solana |
| `PODPAY_SESSION_SECRET` | *(auto-generate)* | Secret penandatangan cookie sesi. Jika kosong, PODPAY membuat secret acak 32-byte di `data/.session_secret` (gitignored). Set eksplisit di produksi. |
| `PODPAY_COOKIE_SECURE` | *(kosong)* | Set `1` agar cookie sesi hanya dikirim via HTTPS |
| `POD_DEMO_LOGIN` | *(default lokal/test: `1`)* | `1` menampilkan tombol login cepat akun demo. Default nonaktif di produksi (`PODPAY_ENV=production`) kecuali diset `1`. |
| `PODPAY_ENV` | *(kosong)* | Set `production` untuk default demo-login nonaktif. |

Tanpa jaringan sama sekali:

```powershell
$env:POD_SOLANA_MODE='offline'
python app.py
```

> **Catatan wallet Devnet:** keypair proyek baru bersaldo 0 SOL, sehingga
> transaksi asli biasanya gagal fee dan otomatis jatuh ke signature
> simulasi (mode tetap tercatat jujur di setiap blok). Isi wallet lewat
> faucet Devnet resmi agar mode `auto` mulai mencatat signature asli
> yang bisa diverifikasi di Solscan.

### Menjalankan Test

Seluruh suite (unit + integrasi web/API, **tanpa jaringan** — Solana
memakai klien offline/fake) kini terdiri dari **13 modul / 169 kasus** yang
mencakup akun & sesi (PBKDF2 + cookie HMAC), 3 mode transaksi, split/halving,
chained hash v1/v2, handshake dua-fase + outbox, expiry & pelepasan kuota,
dual milestone, integrasi delivery merchant **dan** driver kurir, referral
anti-inflasi, staking/top-up & tier, ekosistem halaman depan (ticker,
bulletin, live feed), PRG/idempotency, audit supply ledger, error logging,
serta test regresi akuntansi staking, indeks migrasi, dan kebocoran hash:

```powershell
python -m unittest discover -s tests -v
```

> **Catatan performa:** hash PBKDF2 200.000 iterasi sengaja dipertahankan
> untuk password pengguna. Pada CPU/laptop lama, suite penuh bisa memakan
> beberapa menit — ini normal (bukan *hang*). Hash password demo `demo123`
> yang identik di-cache per proses agar tidak dihitung ulang untuk setiap DB
> tes; password pengguna asli tetap memakai salt unik.

---

## Security Hardening (P0 & P1)

- **Auth nyata:** registrasi/login butuh password/PIN (min. 6 karakter). Password disimpan sebagai hash `pbkdf2_sha256$...` (PBKDF2-HMAC-SHA256 + salt acak). Demo quick-login hanya saat `POD_DEMO_LOGIN=1`.
- **Sesi:** cookie `podpay_session` HttpOnly SameSite=Lax, HMAC-SHA256 signed. Secret dinamis dari `PODPAY_SESSION_SECRET` atau `data/.session_secret` (32-byte acak, otomatis).
- **API mutasi tertutup:** semua endpoint mutasi wajib sesi terverifikasi + role cocok; `merchant_id`/`user_id` diabaikan. Tanpa sesi → 401, role salah → 403.
- **Klaim aman:** `claim_code` 128-bit (`secrets.token_hex(16)`), `failed_pin_attempts` per order dan per claim, lockout setelah 5 percobaan PIN salah (`PinLockedError`, 423).
- **Supply ledger & hard cap:** `MAX_SUPPLY_POD = 100,000,000` enforced di `mint_total()` (tidak ada `max(1, ...)`). `supply_ledger` melacak `available_supply` → `reserved_supply` → `minted_supply` secara atomik. Pelepasan/finalisasi reservasi di-clamp ke saldo `reserved` aktual sehingga invariant `available + reserved + minted = 100.000.000` **tidak pernah rusak**, termasuk pada DB hasil migrasi lintas versi. `total_allocated_supply` membaca total `reserved + minted` ledger; secara invariant angka ini sama dengan jumlah `claims` (order non-EXPIRED) + `referral_rewards`, karena bonus referral dipotong dari porsi Protokol tanpa mint tambahan.
- **Atomic Solana outbox:** `confirm_claim()` melakukan dua-fase: lock `CONFIRMATION_RESERVED` + `OUTBOX_PENDING` di dalam `BEGIN IMMEDIATE`, panggil Solana di luar lock, finalisasi ke `CONFIRMED_MINTED` + outbox `SENT`/`CONFIRMED`. Mencegah double-submit Memo.
- **Chain sync status:** `ONCHAIN_CONFIRMED` (Devnet tx nyata) vs `SIMULATED_FALLBACK` (simulasi/offline) ditampilkan sebagai badge di PODPAY Scan.
- **Staking accounting:** `merchants.subsidized_staking_idr` (subsidi Genesis UMKM Rp100.000) vs `verified_deposit_staking_idr` (akumulasi deposit top-up terverifikasi). Backfill migrasi bersifat idempoten dan **hanya** menginisialisasi baris yang belum punya split, sehingga top-up tidak pernah tertimpa kembali ke `0`; nilai split bertahan lintas `init_db()`/restart.
- **PIN walk-in unik atomik:** pemeriksaan keunikan di dalam `BEGIN IMMEDIATE` dengan retry otomatis + indeks unik parsial `idx_walkin_pin_active`.
- **Hash password tidak pernah keluar API:** semua objek user yang dikembalikan lewat `/api/users`, `/api/users/{id}`, `/api/claims/{code}`, `/api/me`, maupun respons login/register disanitasi oleh `public_user()` sehingga kolom `password_hash` tidak pernah ter-serialisasi ke klien.
- **Migrasi indeks & constraint aman:** rebuild tabel `pod_orders` saat migrasi CHECK `CONFIRMATION_RESERVED` ikut membuat ulang indeks sekunder (`idx_pod_orders_merchant_created` dan indeks unik walk-in) yang terhapus oleh DROP/RENAME.

### Pembaruan Integritas & Perbaikan Bug Terbaru

Perbaikan berikut dikunci dengan test regresi baru (`tests/test_staking_accounting_regression.py`, `tests/test_user_hash_exposure_regression.py`):

1. **Akuntansi staking tidak lagi tertimpa.** Backfill split subsidi/deposit yang dulu berjalan pada setiap `init_db()` dan mereset `verified_deposit_staking_idr` ke `0` kini hanya menginisialisasi baris yang belum terisi; registrasi merchant baru langsung menyimpan subsidi Genesis Rp100.000 secara eksplisit.
2. **Indeks unik PIN walk-in tidak hilang** setelah migrasi constraint `CONFIRMATION_RESERVED` — indeks sekunder dibuat ulang setelah rebuild tabel.
3. **`password_hash` tidak bocor** ke respons JSON publik/otentikasi/claim melalui sanitasi `public_user()`.
4. **Invariant hard cap suplai diperkuat:** rilis/finalisasi reservasi di-clamp ke saldo reserved aktual, sehingga `available + reserved + minted` selalu `100.000.000` bahkan pada database hasil migrasi lintas versi.
5. **Konsistensi dokumentasi/UI:** perbaikan countdown walk-in (`30:00`) dan typo TTL walk-in di `BLUEPRINT.md` (30 menit, bukan 3 menit).

> Database dev lokal yang sudah terlanjur terdampak (split staking rata menjadi subsidi penuh dan ledger `available_supply` melampaui cap) dapat diperbaiki dengan menghitung ulang split `subsidi=min(100rb, saldo)`, `verified=saldo-subsidi`, serta ledger dari `claims` + `referral_rewards` — selalu buat backup file `.db` terlebih dahulu.

---

## Struktur Folder Proyek

```
pod-protocol/
├── app.py                  # Aplikasi FastAPI: landing, sesi, 3 workspace,
│                           # handshake, PODPAY Scan, API JSON (port 49001)
├── BLUEPRINT.md            # Dokumentasi arsitektur lengkap (5 Pilar,
│                           # skema DB, aturan bisnis, keamanan)
├── README.md               # Dokumentasi ini
├── requirements.txt        # Dependensi Python
├── .gitignore              # Rahasia & artefak lokal (keypair, DB, .env, ...)
│
├── pod_core/               # Core engine PODPAY
│   ├── database.py         # Skema SQLite (users, merchants, integrations,
│   │                       # pod_orders berantai, claims), seed demo, migrasi
│   ├── pod_service.py      # Registrasi akun, 3 mode, split+halving,
│   │                       # chained hash, handshake, expiry, milestone
│   └── solana_client.py    # Wallet Devnet proyek, tx Memo, fallback simulasi
│
├── templates/              # Antarmuka web (Tailwind CDN, mobile-first)
│   ├── home.html           # Halaman Depan / pintu masuk terpadu
│   ├── merchant.html       # Ruang Kerja Toko + Integrasi Delivery App
│   ├── courier.html        # Ruang Kerja Kurir
│   ├── customer.html       # Ruang Kerja Konsumen + katalog voucher
│   ├── claim.html          # Halaman klaim QR (mengenali sesi)
│   ├── explorer.html       # PODPAY Scan (/explorer)
│   ├── _header.html        # Header bersama (akun + Keluar/Ganti Peran)
│   ├── forbidden.html      # Halaman 403 antar-peran
│   └── base.html           # Layout dasar
│
├── tests/                  # 13 modul / 169 kasus unittest (tanpa jaringan)
│   ├── test_pod_protocol.py             # Core: 3 mode, split/halving, hash, handshake, expiry, milestone
│   ├── test_sessions_workspaces.py      # Sesi cookie, registrasi, 3 workspace, E2E 3 portal
│   ├── test_security_hardening.py       # Auth PBKDF2, 401/403, lockout PIN, hard cap, status chain
│   ├── test_audit_hardening.py          # Supply ledger, atomic outbox, lockout, hash v2, split staking
│   ├── test_handshake_error_logging.py  # Handshake nominal besar, migrasi DB lama, data/error.log
│   ├── test_merchant_integrations.py    # Integrasi GoFood/Grab/Shopee per merchant + gating platform
│   ├── test_courier_integrations.py     # Integrasi driver kurir + gating klaim DELIVERY_APP
│   ├── test_referrals.py                # Referral anti-inflasi 2% + kartu referral di workspace
│   ├── test_staking_topup.py            # Tier staking, top-up, kuota 3x, form & API
│   ├── test_homepage_ecosystem.py       # Ticker halving, bulletin, live feed
│   ├── test_prg_idempotency.py          # PRG + idempotency key anti duplikat order
│   ├── test_staking_accounting_regression.py  # Regresi split staking, indeks migrasi, invariant ledger
│   └── test_user_hash_exposure_regression.py  # Regresi kebocoran password_hash via API
│
├── scripts/
│   └── grind_vanity.py     # Generator alamat vanity Solana multi-core (utilitas opsional)
│
├── data/                   # [git-ignored] Database lokal pod_mvp.db (+ .session_secret, error.log)
└── devnet_keypair.json     # [git-ignored] Wallet Devnet proyek — RAHASIA
```

### Teknologi

| Lapisan | Teknologi |
|---|---|
| Backend | Python 3.10+ · FastAPI · Uvicorn |
| Database | SQLite (tanpa server database tambahan) |
| Blockchain | Solana Devnet via `solders` + `solana` (SPL Memo Program) |
| Frontend | HTML · Tailwind CSS (CDN) · QRCode.js (CDN) |
| Auth sesi (MVP) | Signed HttpOnly cookie (HMAC-SHA256) |
| Testing | `unittest` + FastAPI `TestClient` |

---

## Keputusan Strategis Tokenomics & Keamanan Ekonomi

Keputusan berikut **diabadikan sebagai arah arsitektur produksi/mainnet** (MVP saat ini tetap Devnet/off-chain sesuai bagian fitur di atas).

### 1. Identitas Resmi Token (Token-2022 / Mainnet)
- **Name:** PODPAY
- **Ticker:** `$POD`
- **Standar target:** SPL **Token-2022** (Solana) saat fase produksi/mainnet.
- **Suplai:** batas maksimal terprogram (**Max Hard Cap**, target desain: **100.000.000 POD**) — tanpa mint di luar aturan protokol.
- **Alokasi pendiri:** **0%** (tanpa pre-mine / alokasi pribadi pendiri). Suplai hanya lahir dari **Mint-on-PoD**.

### 2. Pertahanan Anti-Gestun / Anti-Wash Trading (Era Komersial/Mainnet)
- **Dynamic Oracle Minting:** pada era komersial/Mainnet, pencetakan `$POD` dihitung **proporsional terhadap nilai USD/IDR pasar saat itu** (oracle harga), **bukan rasio jumlah koin tetap** — sehingga nilai mint mengikuti nilai ekonomi riil.
- **Cash-In Protocol Fee:** setiap transaksi memerlukan **biaya protokol tunai nyata** (cash-in fee) yang masuk ke kas protokol.
- **Batas wajar transaksi Walk-In:** nominal/volume Walk-In dibatasi secara wajar (anti-abuse) sesuai kebijakan risiko.
- **Hasil keamanan ekonomi:** kombinasi ini membuat transaksi fiktif/gestun/wash trading selalu **rugi secara matematis (Negative EV)** di level harga berapa pun (biaya + batas + mint proporsional menghilangkan keuntungan putaran).

### 3. Strategi Likuiditas 2 Tahap (Two-Stage Liquidity Rollout)
- **Tahap 1 — Akumulasi suplai & utilitas (tanpa trading bebas):** fokus akumulasi suplai dan utilitas voucher/loyalti warung (**1 POD = Rp 1.000 nilai acuan internal**). **Trading bebas tidak dibuka** saat suplai masih kecil untuk mencegah volatilitas/serangan likuiditas dini.
- **Tahap 2 — Locked Liquidity Pool (DEX Solana):** porsi **Kas Protokol (3%–8%)** yang terakumulasi otomatis dialokasikan untuk membuka **locked liquidity pool di DEX Solana** setelah cadangan suplai & kas protokol mencapai ambang likuiditas yang sehat.

### 4. 3-Tier Account Recovery Logic (Fase Produksi)
- **Lapisan 1 (Cepat):** OTP HP/Email + **PIN 6-digit**.
- **Lapisan 2 (Sosial/Guardian):** Kontak Darurat / Guardian dengan **cooling period** (penundaan aman) sebelum pemulihan.
- **Lapisan 3 (Self-custody):** **Ekspor kunci dompet mandiri** (user memegang kendali penuh).

---

## Roadmap Pengembangan

- [x] **Fase 1 — MVP:** PoD Hash, staking kuota harian, mint-on-PoD terkunci, Solana Memo Devnet
- [x] **Fase 2 — Ekosistem PODPAY:** 5 Pilar, 3 mode (delivery/self pick-up/walk-in), chained hash, 2-step handshake, split 4-way/3-way + halving, dual milestone unlock, PODPAY Scan
- [x] **Fase 3 — Pintu Masuk & Ruang Kerja:** landing terpadu, pendaftaran akun, sesi cookie, workspace Merchant/Courier/Customer
- [x] **Fase 4 — Integrasi Delivery Eksternal:** aktivasi GoFood/GrabFood/ShopeeFood per merchant, gating platform aktif, kasir tanpa input menu
- [x] **Fase 5 — Progressive Staking:** staking awal UMKM Rp100rb (kuota 3x = Rp300rb/hari), Top-Up Staking bertingkat & Tier Mitra (Starter/Growing/Super)
- [ ] **Fase 6 — Produksi:** autentikasi sungguhan (password ter-hash / wallet connect), ledger penebusan voucher, SPL Token asli saat `unlocked`, job unlock berkala
- [ ] **Fase 7 — Skala & Ekosistem:** webhook/API resmi delivery app, onboarding multi-merchant massal, indexer rekonsiliasi signature simulasi -> on-chain, PWA/aplikasi mobile, audit smart contract & mainnet

---

## Keamanan & Catatan Penting Sebelum Publikasi

- **Jangan pernah commit rahasia.** `.gitignore` sudah melindungi
  `devnet_keypair.json`, semua pola `*keypair*.json`, `data/`, `*.db`,
  `*.sqlite*`, `.env*`, dan `opencode.json`. Periksa selalu sebelum push:

  ```powershell
  git status          # tidak boleh ada keypair / DB / file .env / opencode.json
  git diff --cached   # periksa isi staged file satu per satu
  ```

- **Rotasi kredensial yang pernah tertulis di file lokal.** File
  konfigurasi alat lokal (mis. `opencode.json`) dapat berisi API key —
  file itu di-ignore, tetapi cabut/putar kuncinya bila pernah dibagikan
  ke siapa pun.
- **Login & akun demo.** Semua akun demo (`@tokodemo`, `@kurir_andi`,
  `@sari`, `@budi`, `@kurir_rina`) memakai password/PIN `demo123` (tersimpan
  sebagai hash PBKDF2, bukan plaintext). Tombol *login cepat demo* tanpa
  password hanya tampil bila `POD_DEMO_LOGIN=1` (default aktif untuk
  lokal/test, nonaktif otomatis saat `PODPAY_ENV=production`). Form klaim
  tidak lagi berisi pilihan akun bebas — identitas selalu diambil dari sesi
  cookie. Sebelum produksi: ganti seluruh password demo, set
  `PODPAY_SESSION_SECRET` eksplisit, dan aktifkan `PODPAY_COOKIE_SECURE=1`
  di HTTPS.
- **PIN aplikasi disimpan apa adanya** sesuai model data MVP (PIN memang
  rahasia sesaat). Percobaan PIN konfirmasi **sudah dibatasi**:
  `MAX_PIN_ATTEMPTS = 5` yang dihitung per order *dan* per claim; setelah
  batas tercapai klaim terkunci (`PinLockedError`, HTTP 423) termasuk untuk
  PIN yang benar berikutnya. Pekerjaan produksi yang tersisa: simpan PIN
  hanya sebagai HMAC/PIN-hash (bukan plaintext) dan batasi endpoint audit
  `GET /api/admin/error-log` ke akses admin/localhost.

## Dokumentasi Lengkap: BLUEPRINT.md

[`BLUEPRINT.md`](BLUEPRINT.md) adalah dokumen arsitektur kanonik PODPAY:
lima pilar secara rinci, aturan split & halving, formula chained hash,
state machine handshake, skema database, tabel rute/API, keputusan
keamanan, dan roadmap. Apabila README dan BLUEPRINT berbeda, BLUEPRINT
yang berlaku.

## Kontribusi & Lisensi

Kontribusi dalam bentuk *issue* dan *pull request* dipersilakan —
sertakan hasil `python -m unittest discover -s tests -v` pada perubahan
kode. **Lisensi belum dipilih** untuk repositori ini; tambahkan file
`LICENSE` sebelum publikasi resmi agar status hak pakainya jelas bagi
kontributor dan pengguna.

---

*PODPAY — "Don't trust promises, verify every delivery."*
