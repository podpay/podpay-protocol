# BLUEPRINT — PODPAY (Proof-of-Delivery Value System)

> PODPAY adalah platform ekosistem terpadu **Merchant × Courier × Customer**
> yang menggandeng bukti order dari aplikasi merchant
> (GoFood / GrabFood / ShopeeFood) maupun pembelian langsung di toko
> (`PODPAY_WALKIN`). Proyek berjalan di `C:\pod-protocol` dan **tidak**
> menyentuh folder lain (mis. `C:\bot-solana`).

## 1. Lima Pilar Prinsip PODPAY

### (1) A Peer-to-Peer Proof-of-Delivery Value System

> *"Don't trust promises, verify every delivery."*

Tidak ada pihak yang perlu percaya janji pihak lain. Setiap pengiriman /
serah terima dibuktikan dengan PIN resmi aplikasi (atau Dynamic PIN toko),
di-hash, dirantai, dan — setelah dikonfirmasi penerima — dicatat sebagai
bukti ke Solana Devnet. Siapa pun dapat memverifikasi urutan blok di
**PODPAY Scan** (`/explorer`) tanpa izin admin.

### (2) Mint-on-PoD + Halving Otomatis

* **0 pre-mine**: tidak ada token yang diterbitkan di awal. Token **baru
  lahir hanya saat transaksi sah** terkonfirmasi (Mint-on-PoD).
* Rasio dasar mint: **1 POD per Rp1.000** nominal transaksi.
* **Transaksi valid minimum Rp10.000** — transaksi "receh" di bawah itu
  ditolak dan tidak pernah tercatat sebagai blok.
* **Halving otomatis**: total mint dasar berkurang separuh setiap
  100 blok (`mint_total = (amount // 1000) // 2^halvings`; jika hasil
  halving menyentuh 0, hasil 0 POD — tidak ada `max(1, ...)`).
  Blok 1–100 mint penuh, 101–200 separuh, dst. — sama untuk semua merchant.
* **Hard cap suplai**: `MAX_SUPPLY_POD = 100,000,000` (100 Juta POD,
  0% alokasi pendiri). Pencetakan berhenti (return 0 POD) bila total
  suplai sudah tercapai atau rasio halving habis. Supply ledger
  (`available_supply` → `reserved_supply` → `minted_supply`) melacak
  alokasi atomik untuk mencegah pencetakan melampaui cap.

### (3) Dynamic Mint Split

Pembagian hasil mint menyesuaikan mode transaksi (dibulatkan ke bawah per
penerima; sisa pembulatan selalu ke Konsumen sehingga jumlah split ==
total mint):

| Mode | Konsumen | Kurir | Toko (Merchant) | Protokol |
|---|---|---|---|---|
| **DELIVERY_APP** (GoFood/GrabFood/ShopeeFood Delivery) | **50%** | **30%** | **15%** | **5%** |
| **APP_SELF_PICKUP** (GoFood Pickup / Grab Self-Pickup / Shopee Ambil Sendiri) | **65%** | — | **25%** | **10%** |
| **DIRECT_WALKIN** (beli langsung di toko) | **65%** | — | **25%** | **10%** |

Contoh Rp50.000 pada blok awal (total mint 50 POD):

* DELIVERY_APP → Konsumen 26 · Kurir 15 · Toko 7 · Protokol 2
  (lantai 25/15/7/2 + sisa rounding 1 ke Konsumen).
* APP_SELF_PICKUP / DIRECT_WALKIN → Konsumen 33 · Toko 12 · Protokol 5.

Bagian bernilai 0 karena pembulatan bawah (mis. Protokol 5% dari total
10 POD) tidak dibuatkan baris claim — tidak ada token hantu.

### (4) Unified Chained SHA-256 Hash

Setiap transaksi adalah satu **blok** yang terhubung ke hash blok
sebelumnya — seperti blockchain:

```
Hash v2 (canonical JSON, aktif):
payload = {"amount_idr":...,"created_at":"...","merchant_id":...,"order_id":"...","pickup_pin":"...","platform":"...","prev_hash":"...","tx_mode":"..."}
pod_hash = SHA256(json.dumps(payload, sort_keys=True, separators=(",", ":")))
prev_hash(genesis) = 64 karakter '0'

Hash v1 (legacy, hanya verifikasi blok Fase 1):
pod_hash = SHA256(platform|order_id|pickup_pin)
```

* `verify_chain()` memverifikasi hash_version=1 dengan formula lama dan
  hash_version=2 dengan canonical JSON. Backward-compat: blok v2 lama yang
  masih memakai separator pipe tetap diverifikasi via `compute_unified_hash_legacy_pipe`.
* Blok tersimpan **immutable**: tidak ada tombol edit/cancel/hapus di
  seluruh UI; satu-satunya transisi status adalah handshake Tahap 2 atau
  kedaluwarsa otomatis.
* `GET /explorer` dan `/api/explorer` menampilkan hasil `verify_chain()`
  (rantai valid / blok pertama yang rusak) — perubahan satu angka nominal
  di database akan langsung terdeteksi sebagai rantai putus.
* Blok Fase 1 lama (`hash_version=1`, formula
  `SHA256(platform|order_id|pin)`) dimigrasi apa adanya dan diverifikasi
  dengan formula lamanya; blok baru selalu `hash_version=2` (canonical JSON).
* `claim_code` menggunakan 128-bit entropi (`secrets.token_hex(16)`) untuk
  mencegah brute-force.

### (5) 2-Step Cryptographic Handshake

```
Tahap 1 — Kasir / Pickup            Tahap 2 — Konsumen (dan Kurir)
─────────────────────────           ──────────────────────────────
Input PIN resmi aplikasi            Buka QR /claim/{code},
(PIN aplikasi / Dynamic PIN)        pilih akun, masukkan PIN konfirmasi
        │                                     │
        ▼ benar                               ▼ benar
status = AWAITING_HANDSHAKE     status = CONFIRMATION_RESERVED → CONFIRMED_MINTED
kuota staking toko TER-RESERVASI  pin terverifikasi, supply reserved → minted,
(blok dibuat, token BELUM lahir)  bukti Solana dicatat (ONCHAIN_CONFIRMED /
                                   SIMULATED_FALLBACK)
        │
        └─ lewat expires_at tanpa konfirmasi ─► EXPIRED (orphaned)
           reservasi kuota & supply dilepas, token tidak pernah ter-mih
```

* Tahap 2 menggunakan **two-phase atomic outbox** untuk mencegah double
  submit Solana: (1) di dalam `BEGIN IMMEDIATE`, status order di-lock
  `AWAITING_HANDSHAKE → CONFIRMATION_RESERVED` + `chain_sync_status =
  OUTBOX_PENDING`, baris `solana_outbox` (queued) dibuat, COMMIT;
  (2) di luar lock, RPC Solana dipanggil (gagal → simulasi, tidak pernah
  crash); (3) kembali ke `BEGIN IMMEDIATE`, finalisasi ke
  `CONFIRMED_MINTED` + `chain_sync_status ONCHAIN_CONFIRMED` /
  `SIMULATED_FALLBACK` + `solana_outbox` → `SENT`/`CONFIRMED`, COMMIT.
  Dua request bersamaan mustahil mengirim transaksi Memo ganda.
* `chain_sync_status` dipisahkan jujur: `ONCHAIN_CONFIRMED` hanya bila RPC
  Devnet memverifikasi signature asli; `SIMULATED_FALLBACK` untuk
  simulasi/offline/fallback. Badge pembeda ditampilkan di PODPAY Scan.
* `failed_pin_attempts` dicatat per order (`pod_orders`) dan per claim
  (`claims`). Setelah `MAX_PIN_ATTEMPTS = 5` percobaan PIN salah, blok
  dikunci (`PinLockedError`) dan PIN berikutnya (termasuk yang benar)
  ditolak.

* PIN Tahap 1 adalah PIN yang dilihat kasir/kurir dari aplikasi; PIN
  Tahap 2 adalah PIN yang sama yang dimasukkan Konsumen (bukti ia yang
  menerima barang). Untuk DIRECT_WALKIN, PIN Tahap 1 adalah Dynamic
  Counter PIN 4-digit terbitan sistem (berlaku **30 menit**) yang tampil
  di layar kasir untuk dimasukkan Konsumen.
* Konfirmasi Konsumen adalah pemicu minting + pencatatan Solana.
  Kurir dapat mengonfirmasi bagiannya lebih dulu (tercatat atas akunnya),
  tetapi minting tetap menunggu Konsumen.
* Kedaluwarsa bersifat **lazy & otomatis** (disapu pada setiap pembacaan):
  aplikasi 60 menit (`APP_HANDSHAKE_TTL_SECONDS=3600`), walk-in 30 menit
  (`WALKIN_TTL_SECONDS=1800`). **Tidak ada tombol batal dari admin.**

### Dual Milestone Unlock (bagian dari Pilar 2 & 5)

Token hasil mint berstatus **LOCKED** sampai milestone akun terpenuhi
(dihitung dari statistik akun `users`, dievaluasi ulang setiap konfirmasi):

| Akun | Syarat A (milestone) | Syarat B (waktu) |
|---|---|---|
| Konsumen (`customer`) | ≥ 5x transaksi **DAN** akumulasi belanja ≥ Rp100.000 | ATAU ≥ 30 hari sejak PoD diterbitkan |
| Kurir (`courier`) | ≥ 10x pengantaran | ATAU ≥ 30 hari sejak PoD diterbitkan |

Bagian Toko & Protokol adalah token operasional yang terkunci mengikuti
kebijakan protokol (tidak ikut milestone pengguna).

## 2. Arsitektur

```
        ┌────────────────────── UI PODPAY (templates/) ──────────────────────┐
        │  /            Pintu Masuk Terpadu (5 Pilar, statistik, login/daftar)│
        │  /merchant    Ruang Kerja Toko · /courier Kurir · /customer Konsumen │
        │  /claim/{code} Klaim & Akun (sesi dikenali; PIN Tahap 2, split, bar)│
        │  /explorer    PODPAY Scan ala Solscan (semua blok + tautan Solscan) │
        └─────────────▲────────────────────────────────▲─────────────────────┘
                      │ HTML Tailwind CDN (QR: qrcodejs)│ Solscan ↗ (eksternal)
┌───────────────────── app.py (FastAPI, port 49001) ───────────────────────┐
│  Sesi cookie · 3 Workspace (guard role) · Handshake · Explorer · API     │
└─────────────────────▲───────────────────────────────────────────────────┘
                      │ pod_core/pod_service.py (core engine)
        ┌─────────────┴──────────────┐        ┌────────────────────────────┐
        ▼                            ▼        └─────────▲──────────────────┘
┌───────────────────────┐  ┌──────────────────┐         │ Memo tx (Tahap 2 saja)
│ SQLite data/pod_mvp.db│  │ Solana Devnet    │   pod_core/solana_client.py
│ users · merchants     │  │ (fallback simulasi│◄────────┘ (wallet proyek)
│ pod_orders (chain)    │  │  offline)        │
│ claims (split locked) │  └──────────────────┘
└───────────────────────┘
```

| Komponen | Teknologi | Peran |
|---|---|---|
| `app.py` | FastAPI + Uvicorn | Pintu masuk, sesi HMAC HttpOnly, 3 workspace, handshake, explorer, API JSON — port **49001** |
| `pod_core/pod_service.py` | Python murni | Registrasi akun/wallet/profil merchant, 3 mode, split+halving, chained hash, handshake, expiry, milestone, saldo per akun |
| `pod_core/database.py` | SQLite3 | Skema `users`/`pod_orders`/`claims`, seed demo, migrasi Fase 1 |
| `pod_core/solana_client.py` | `solders` + `solana` | Keypair Devnet proyek, Memo tx saat CONFIRMED, fallback simulasi |
| `templates/` | HTML + Tailwind CDN | Halaman Depan, Ruang Kerja Toko/Kurir/Konsumen, Klaim & Akun, PODPAY Scan |

## 3. Sistem Akun

Tabel `users` — satu ekosistem, tiga role:

```sql
users (
  id INTEGER PK, name TEXT, handle TEXT UNIQUE,
  role TEXT CHECK IN ('merchant','courier','customer'),
  wallet_devnet TEXT, tx_count INTEGER DEFAULT 0,
  total_spend_idr INTEGER DEFAULT 0, created_at TEXT
)
```

Akun demo ter-seed otomatis (wallet Devnet demo digenerate saat seed;
secret dibuang — demo saja):

| Role | Nama | Handle | Statistik awal (demo) |
|---|---|---|---|
| merchant | Toko Demo PODPAY | `@tokodemo` | terhubung ke `merchants.id=1` |
| courier | Andi Kurir | `@kurir_andi` | 3 pengantaran |
| courier | Rina Kurir | `@kurir_rina` | 0 |
| customer | Sari Konsumen | `@sari` | 2 transaksi, belanja Rp45.000 |
| customer | Budi Konsumen | `@budi` | 0 |

Statistik bergerak lewat handshake: konfirmasi Konsumen menambah
`tx_count`(+1) dan `total_spend_idr`(+nominal) miliknya; konfirmasi Kurir
menambah `tx_count`(+1) miliknya. Statistik inilah bahan baku Dual
Milestone Unlock dan bar progres di halaman klaim.

**Pendaftaran akun baru** (`POST /register`, juga `POST /api/register`):
input Nama Lengkap, Username/No. HP (dinormalisasi menjadi `handle` unik —
nomor HP disimpan sebagai digitnya), dan Peran. Sistem otomatis membuat
wallet Devnet unik; khusus Merchant, wajib mengisi **Nama Toko** dan
langsung mendapat profil `merchants` dengan staking awal UMKM ramah
pemula **Rp100.000 / Kuota Harian Rp300.000 (3x staking, Tier 1 Starter)**
yang terhubung ke akunnya. DB baru memakai nilai default yang sama untuk
merchant demo bawaan; profil yang sudah ada di DB lama tidak diubah.
Merchant baru mulai dengan **semua integrasi delivery nonaktif** dan
mengaktifkannya sendiri (lihat §4.1); khusus merchant demo bawaan,
ketiga platform ter-seed aktif agar kasir demo langsung bisa dipakai.

**Sesi login** disimpan sebagai cookie `podpay_session` **HttpOnly**
(`SameSite=Lax`, max-age 7 hari) berisi payload JSON
`{uid, role, handle, iat, exp}` yang **ditandatangani HMAC-SHA256**
(secret dari env `PODPAY_SESSION_SECRET`; default hanya untuk dev lokal).
Cookie yang diubah/dirusak/expired ditolak, dan role pada payload harus
tetap cocok dengan role akun di DB. Tombol **Keluar / Ganti Peran**
(`POST|GET /logout`) menghapus cookie. Login cepat akun demo dilakukan per
tab peran di halaman depan (`POST /login`) — MVP tanpa password, lihat §9.

Tiga **Ruang Kerja** khusus per role (mobile-first, tailored UI):
`/merchant` (kasir 3 mode + Dynamic PIN/countdown + QR instan + meteran
kuota + saldo bagian Toko 15%/25%), `/courier` (input cepat Kode
Klaim/QR penjemputan + saldo 30% + bar 10x + riwayat CONFIRMED/AWAITING),
`/customer` (form Kode Klaim & PIN Langkah ke-2 + saldo 50%/65% + bar Dual
Milestone + katalog voucher/menu gratis). Akses tanpa sesi dialihkan ke
`/?next=<workspace>`; akses dengan role yang salah ditolak **403**.
Tautan QR `/claim/{code}` tetap publik, namun **mengenali sesi**: bila role
akun yang masuk cocok dengan role klaim, akun tersebut dipilih otomatis
pada form konfirmasi.

## 4. Tiga Mode Transaksi

| Aspek | DELIVERY_APP | APP_SELF_PICKUP | DIRECT_WALKIN |
|---|---|---|---|
| Platform | GoFood/GrabFood/ShopeeFood | sama | `PODPAY_WALKIN` (otomatis) |
| Order ID | input kasir | input kasir | otomatis `WALKIN-YYYYMMDD-XXXXXX` |
| PIN Tahap 1 | PIN resmi aplikasi | PIN resmi aplikasi | **Dynamic Counter PIN 4-digit** dari sistem |
| Split | 4-way 50/30/15/5 | 3-way 65/25/10 | 3-way 65/25/10 |
| Kurir | ada (QR Kurir) | tidak ada | tidak ada |
| Kedaluwarsa handshake | 60 menit | 60 menit | **30 menit** (`expires_at`) |

Ruang Kerja Toko (`/merchant`, khusus role merchant) menampilkan pilihan
mode; field aplikasi disembunyikan untuk DIRECT_WALKIN, dan hasil walk-in
menampilkan Dynamic PIN besar + countdown 3 menit berbasis `expires_at`
dari server. Transaksi dari `/orders` selalu atas profil toko milik akun
yang sedang login.

Form transaksi aplikasi **super ringkas tanpa input menu** — kasir toko
tidak perlu mengetik ulang isi pesanan yang sudah ada di aplikasi
delivery: cukup pilih pil platform, Order ID, PIN Penjemputan, dan Total
Harga Rp. Mode DIRECT_WALKIN tetap mengandalkan kedatangan konsumen ke
toko, dengan kolom **Catatan Pesanan/Menu opsional** (`order_note`)
bersama nominal dan Dynamic Counter PIN 4-digit.

### 4.1 Integrasi Delivery App Eksternal per Merchant

Tabel `merchant_integrations`
(`id, merchant_id, platform GOFOOD|GRABFOOD|SHOPEEFOOD, outlet_id_or_name,
is_active, connected_at`, unik per merchant+platform) menyimpan outlet
delivery-food eksternal setiap toko. Kartu/tab **"Integrasi Delivery App"**
di `/merchant` menampilkan ketiga platform dengan sakelar aktif/nonaktif
dan kolom ID/Nama Outlet (mengaktifkan wajib mengisi outlet;
menonaktifkan mempertahankan outlet tersimpan). Endpoint:
`POST /merchant/integrations` (form handler sesi merchant) dan
`POST /api/merchant/integrations` (+ `GET /api/merchant/integrations`).
Bila sesi merchant ada, merchant tujuan dipaksa profilnya sendiri;
tanpa sesi, API publik menerima `merchant_id` eksplisit (kompatibilitas).

Penegakan di core engine (`create_pod`): mode DELIVERY_APP dan
APP_SELF_PICKUP **hanya boleh dari platform yang sedang diaktifkan
merchant tersebut** — selain itu ditolak `PlatformNotActiveError`
(400, "belum diaktifkan") sebelum kuota/order tertulis. DIRECT_WALKIN
tidak memerlukan integrasi apa pun. UI form hanya menampilkan **pil
platform yang aktif**; bila belum ada yang aktif, form menampilkan
ajakan cepat untuk mengaktifkannya di kartu integrasi.

### 4.2 Integrasi Aplikasi Delivery Driver per Kurir

Tabel `courier_integrations`
(`id, user_id, platform GOFOOD|GRABFOOD|SHOPEEFOOD, driver_code_or_plate,
is_active, connected_at`, unik per user_id+platform) merepresentasikan
aplikasi driver yang **terpasang/aktif di HP kurir** (kurir = mitra
pengantar platform delivery). Kartu **"Integrasi Aplikasi Driver"** di
`/courier` menampilkan sakelar aktif/nonaktif GoFood/GrabFood/ShopeeFood
Driver dan kolom Kode Driver / Plat Kendaraan (opsional), serta lencana
platform aktif / ajakan cepat bila belum ada yang terhubung. Endpoint:
`POST /courier/integrations` (form handler sesi courier) dan
`POST /api/courier/integrations` (+ `GET /api/courier/integrations`).
Bila sesi courier ada, akun tujuan dipaksa akun sendiri; tanpa sesi, API
menerima `user_id` eksplisit milik akun ber-role Courier (kompatibilitas).

Penegakan di core engine (`confirm_claim`): saat kurir mengklaim tiket
**`DELIVERY_APP`**, sistem memeriksa integrasi driver kurir untuk
platform pesanan tersebut. Jika belum aktif, klaim ditolak
`CourierIntegrationInactiveError` (400) dengan pesan jelas agar
mengaktifkan aplikasi driver terlebih dahulu — **sebelum** mutasi/PIN
side-effect lanjutan pada fase tulis. Klaim non-DELIVERY_APP tidak
dibatasi aturan ini.

**Seed**: akun kurir demo `@kurir_andi` di-seed aktif untuk ketiganya
(kode driver demo). Akun kurir yang mendaftar sendiri mulai dari nol
(semua nonaktif) dan harus mengaktifkan aplikasinya sendiri.

### 4.3 Referral Anti-Inflasi (2% Protocol-Funded)

Tabel `referral_rewards` mencatat bonus referral. `users.referred_by_user_id` (diisi saat daftar via `referral_code`/handle pengajak, mis. `@tokodemo`; parameter URL `/?ref=@handle` mengisi otomatis form daftar). Validasi: kode harus ada, **self-referral ditolak**.

**Aturan anti-inflasi (zero extra supply):**
- Mendaftar memakai referral memberi **0 POD**.
- Bonus hanya cair saat pengguna yang diajak terlibat dalam transaksi yang lolos Handshake CONFIRMED_MINTED.
- Bonus = 2% dari total mint (`mint_total`), dipotong dari porsi Kas Protokol (Delivery 5% -> 3% protokol + 2% pengajak; Walk-in/Self Pick-Up 10% -> 8% protokol + 2% pengajak).
- Total suplai ter-mint tetap 100%. Baris claim protocol dikurangi sebesar bonus; reward dicatat di `referral_rewards` (LOCKED).

**UI**: `/` menerima `?ref=@handle` untuk pra-isi Kode Referral. Ruang Kerja `/merchant`, `/courier`, `/customer` menampilkan kartu Program Referral Ekosistem (Bonus 2% Tanpa Inflasi) (kode/link undangan `https://podpay.id/?ref=@handle` + salin cepat, jumlah mitra diajak, riwayat bonus) dan rincian saldo (1) POD Transaksi, (2) POD Bonus Referral, (3) Total POD Ter-mint + Terkunci/Terbuka/Menunggu Handshake.

**Merchant Staking** tidak berubah dari Fase 1: nominal tiap blok
**ter-reservasi** dari kuota harian sejak Tahap 1
(`kuota_terpakai_idr += amount`, reset harian UTC). Saat blok EXPIRED,
reservasi dilepas (`MAX(0, terpakai − amount)`) — bloknya tetap di rantai.

### 4.1 Progressive Staking Tiers & Top-Up

Staking awal merchant baru (dan merchant demo pada DB baru) adalah
**Rp100.000** dengan **Kuota Harian = 3x nilai staking (Rp300.000/hari)**.
Tier mitra ditentukan dari saldo staking terkini
(`tier_for_staking`):

| Tier | Syarat saldo staking | Kuota harian setara (3x) |
|---|---|---|
| **Tier 1 — Starter** | ≥ Rp100rb | ≥ Rp300rb/hari (titik mulai semua merchant baru) |
| **Tier 2 — Growing** | ≥ Rp500rb | ≥ Rp1,5jt/hari |
| **Tier 3 — Super** | ≥ Rp1jt+ | ≥ Rp3jt/hari |

**Top-up** (`pod_service.topup_staking`, minimum Rp50.000 sekali transaksi;
pilihan cepat +Rp100.000 / +Rp500.000 atau nominal kustom) menaikkan
saldo staking sebesar nominal dan **Kuota Harian otomatis bertambah
sebesar 3x top-up** — berlaku hari ini juga karena kuota terpakai tidak
berubah. Tier dihitung ulang dari saldo baru pada setiap top-up.
Endpoint: form `POST /merchant/staking/topup` (kartu *Top-Up Staking &
Tier Mitra* di Ruang Kerja Toko) dan `POST /api/merchant/staking/topup`
JSON; respon berisi merchant terkini, `topup_amount_idr`,
`quota_added_idr`, serta `tier_before`/`tier_after`. Merchant pada DB
lama mempertahankan nilai staking/kuota existing-nya (seed tidak
menimpa) dan tier-nya diturunkan dari saldo tersebut.

## 5. Chained Hash & Anti-Manipulasi

* Urutan blok ditentukan `block_number` (bertambah 1 persis, unik);
  `prev_hash` blok *n* = `pod_hash` blok *n−1*; blok pertama menunjuk
  genesis `000…0` (64 nol).
* Anti-duplikat tetap berlaku: kombinasi `platform+order_id+pin` dan
  `pod_hash` unik (duplikat ditolak 409 sebelum blok tertulis — dan
  sebelum kuota ter-reservasi).
* Dynamic PIN walk-in dijamin unik di antara walk-in yang masih
  `AWAITING_HANDSHAKE` (generate ulang bila bentrok, didukung oleh indeks
  unik parsial `idx_walkin_pin_active`; pemeriksaan keunikan di dalam
  `BEGIN IMMEDIATE` untuk mencegah race condition).
* `verify_chain()` menghitung ulang setiap hash dari field tersimpan;
  mengubah nominal/hash di DB akan memunculkan `broken_at` di
  `/health`, `/api/explorer`, dan PODPAY Scan.

## 6. Integrasi Solana Devnet (dicatat di Tahap 2)

* Wallet proyek `devnet_keypair.json` (wajib `.gitignore`, dibuat otomatis).
* Pencatatan terjadi **saat handshake selesai** (`CONFIRMED_MINTED`),
  bukan saat kasir membuat blok — blok AWAITING/CONFIRMATION_RESERVED/EXPIRED
  tidak pernah masuk Solana sebelum konfirmasi final.
* **Atomic outbox anti-double-submit**: sebelum RPC Solana dipanggil, order
  di-lock ke `CONFIRMATION_RESERVED` + `chain_sync_status = OUTBOX_PENDING`
  dan baris `solana_outbox` (queued) dibuat. Setelah RPC selesai (gagal →
  simulasi), order difinalisasi ke `CONFIRMED_MINTED` + outbox
  `SENT`/`CONFIRMED`. Ini mencegah transaksi Memo ganda pada request paralel.
* `chain_sync_status`: `ONCHAIN_CONFIRMED` hanya bila RPC Devnet
  memverifikasi signature asli; `SIMULATED_FALLBACK` untuk simulasi/
  offline/fallback. PODPAY Scan menampilkan badge pembeda secara juhar.
* Transaksi berisi instruksi Memo v2:
  `PODPAY|{tx_mode}|{platform}|{order_id}|Rp{amount}|block:{n}|hash:{pod_hash[:24]}`.
  Signature disimpan di `pod_orders.solana_tx_sig` (+ `solana_mode`).
* **Fallback wajib**: mode `offline`/`simulated`, atau kegagalan jaringan
  apa pun pada mode `auto` (lambat, 429, wallet 0 SOL, RPC down) →
  signature simulasi deterministik. Kegagalan Devnet tidak menggagalkan
  handshake. Atur lewat env `POD_SOLANA_MODE` / `POD_SOLANA_RPC_URL`.
* PODPAY Scan menautkan signature ke
  `https://solscan.io/tx/<sig>?cluster=devnet` (signature simulasi tetap
  ditautkan apa adanya dengan label mode `simulated`).

Wallet baru bersaldo 0 sehingga transaksi asli biasanya jatuh ke simulasi;
isi lewat faucet Devnet resmi agar mode `auto` mencatat signature asli
yang bisa diverifikasi di Solscan.

## 7. Skema Database (`data/pod_mvp.db`)

```sql
users (
  id INTEGER PK, name TEXT, handle TEXT UNIQUE,
  role TEXT CHECK IN ('merchant','courier','customer'),
  wallet_devnet TEXT, tx_count INTEGER, total_spend_idr INTEGER,
  referred_by_user_id INTEGER FK→users, created_at TEXT
)
merchants (
  id INTEGER PK, nama_toko TEXT, saldo_staking_idr INTEGER,
  kuota_harian_idr INTEGER, kuota_terpakai_idr INTEGER, kuota_date TEXT,
  user_id INTEGER FK→users, created_at TEXT
)
merchant_integrations (
  id INTEGER PK, merchant_id FK→merchants,
  platform TEXT CHECK IN ('GOFOOD','GRABFOOD','SHOPEEFOOD'),
  outlet_id_or_name TEXT, is_active INTEGER (0/1), connected_at TEXT,
  UNIQUE (merchant_id, platform)
)
courier_integrations (
  id INTEGER PK, user_id FK→users,
  platform TEXT CHECK IN ('GOFOOD','GRABFOOD','SHOPEEFOOD'),
  driver_code_or_plate TEXT, is_active INTEGER (0/1), connected_at TEXT,
  UNIQUE (user_id, platform)
)
pod_orders (
  id INTEGER PK, merchant_id FK→merchants,
  tx_mode TEXT CHECK IN ('DELIVERY_APP','APP_SELF_PICKUP','DIRECT_WALKIN'),
  platform TEXT CHECK IN ('GoFood','GrabFood','ShopeeFood','PODPAY_WALKIN'),
  order_id TEXT, pickup_pin TEXT, amount_idr INTEGER CHECK > 0,
  order_note TEXT,  -- catatan pesanan/menu opsional (terutama walk-in)
  block_number INTEGER UNIQUE, prev_hash TEXT, pod_hash TEXT UNIQUE,
  hash_version INTEGER,                       -- 1 = warisan Fase 1, 2 = Unified JSON
  handshake_status TEXT CHECK IN
      ('AWAITING_HANDSHAKE','CONFIRMATION_RESERVED','CONFIRMED_MINTED','EXPIRED'),
  expires_at TEXT, confirmed_at TEXT,
  customer_user_id INTEGER FK→users, courier_user_id INTEGER FK→users,
  solana_tx_sig TEXT, solana_mode TEXT,
  chain_sync_status TEXT,                   -- ONCHAIN_CONFIRMED / SIMULATED_FALLBACK / OUTBOX_PENDING
  failed_pin_attempts INTEGER DEFAULT 0,    -- lockout counter per order
  created_at TEXT,
  UNIQUE (platform, order_id, pickup_pin)
)
UNIQUE INDEX idx_walkin_pin_active ON pod_orders(platform, pickup_pin)
  WHERE handshake_status = 'AWAITING_HANDSHAKE' AND platform = 'PODPAY_WALKIN'
claims (
  id INTEGER PK, pod_order_id FK→pod_orders,
  claim_code TEXT UNIQUE,                     -- NULL untuk merchant/protocol
  role TEXT CHECK IN ('customer','courier','merchant','protocol'),
  user_id INTEGER FK→users, token_amount INTEGER CHECK > 0,
  status TEXT DEFAULT 'locked' CHECK IN ('locked','unlocked'),
  unlock_requirement TEXT, recipient_name_or_wallet TEXT,
  claimed_at TEXT, failed_pin_attempts INTEGER DEFAULT 0, created_at TEXT
)
supply_ledger (
  id INTEGER PK CHECK (id = 1),  -- singleton
  available_supply INTEGER NOT NULL DEFAULT 0,
  reserved_supply  INTEGER NOT NULL DEFAULT 0,
  minted_supply    INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
)  -- inisialisasi available_supply = MAX_SUPPLY_POD (100.000.000)
solana_outbox (
  id INTEGER PK AUTOINCREMENT, pod_order_id INTEGER FK→pod_orders,
  claim_code TEXT NOT NULL, tx_sig TEXT, mode TEXT,
  chain_sync_status TEXT,
  outbox_status TEXT DEFAULT 'OUTBOX_PENDING' CHECK IN ('OUTBOX_PENDING','SENT','CONFIRMED','FAILED'),
  created_at TEXT, updated_at TEXT
)
referral_rewards (
  id INTEGER PK, referrer_user_id FK→users, referred_user_id FK→users,
  order_id FK→pod_orders, token_amount INTEGER,  -- 2% dari total mint (protocol-funded)
  status TEXT CHECK IN ('LOCKED','UNLOCKED'), created_at TEXT
)
announcements (
  id INTEGER PK, category TEXT, title TEXT, body TEXT,
  is_pinned INTEGER (0/1), created_at TEXT   -- Mading Digital halaman depan
)
merchants (
  id INTEGER PK, nama_toko TEXT, saldo_staking_idr INTEGER,
  subsidized_staking_idr INTEGER DEFAULT 0,  -- subsidi Genesis UMKM (Rp100rb)
  verified_deposit_staking_idr INTEGER DEFAULT 0,  -- deposit top-up terverifikasi
  kuota_harian_idr INTEGER, kuota_terpakai_idr INTEGER, kuota_date TEXT,
  user_id INTEGER FK→users, created_at TEXT
)
```

**Migrasi otomatis**: DB Fase 1 yang sudah ada direbuild oleh `init_db`
(data lama dipertahankan sebagai blok `hash_version=1` berstatus
`CONFIRMED_MINTED`, dijahit berantai menurut `id` lama), lalu akun demo
di-seed. Tidak ada data yang dibuang. Upgrade menambahkan:

- Tabel `supply_ledger` (singleton, available/reserved/minted) diinisialisasi
  dengan `available_supply = MAX_SUPPLY_POD`.
- Tabel `solana_outbox` (antrean transaksi Solana atomic).
- Kolom `chain_sync_status`, `failed_pin_attempts` pada `pod_orders`.
- CHECK constraint `handshake_status` diperluas dengan `CONFIRMATION_RESERVED`.
- Indeks unik parsial `idx_walkin_pin_active` untuk PIN walk-in aktif.
- Kolom `subsidized_staking_idr`, `verified_deposit_staking_idr` pada
  `merchants` (backfill merchant demo: subsidi = Rp100.000).
- Fungsi migrasi idempotent: `_ensure_order_failed_pin_attempts_column`,
  `_ensure_merchant_staking_split_columns`, `_init_supply_ledger`,
  `_ensure_walkin_pin_unique_index` (dipanggil setiap `init_db`, aman untuk
  dijalankan berkali-kali).

## 8. Antarmuka & Rute

| Rute | Fungsi |
|---|---|
| `GET /` | **Halaman Depan / Pintu Masuk Terpadu + Live Ecosystem Board**: ticker Nilai Acuan Voucher (1 POD = Rp1.000), Era Halving aktif + progres ke halving berikutnya, Merchant Aktif & validitas rantai; profil PODPAY & 5 Pilar; **PODPAY Bulletin** (tabel `announcements`, 3 pengumuman awal ter-seed); **Live Feed** 5 blok `CONFIRMED_MINTED` terbaru (blok, toko, mode, total POD) + tombol `/explorer`; statistik live; 3 tab login demo + form Daftar |
| `POST /register` · `POST /login` · `GET\|POST /logout` | Daftar akun (wallet unik + profil merchant bila Merchant) / login demo / keluar — sesi signed HttpOnly cookie |
| `GET /merchant` | **Ruang Kerja Toko** (guard merchant): kartu Integrasi Delivery App (sakelar + ID/Nama Outlet), form kasir ringkas tanpa menu (pil hanya platform aktif), Dynamic PIN + countdown walk-in, QR, meteran kuota, saldo Toko |
| `POST /merchant/integrations` | Form handler aktif/nonaktifkan GoFood/GrabFood/ShopeeFood milik toko yang login |
| `POST /merchant/staking/topup` · `POST /api/merchant/staking/topup` | Top-up staking (min. Rp50rb; cepat +100rb/+500rb atau kustom) → saldo naik, kuota harian +3x top-up, tier dihitung ulang |
| `GET\|POST /api/merchant/integrations` | Integrasi per merchant via JSON (sesi merchant dipaksa profilnya; tanpa sesi wajib `merchant_id`) |
| `GET /courier` · `POST /courier/confirm` | **Ruang Kerja Kurir** (guard courier): kartu Integrasi Aplikasi Driver (sakelar GoFood/Grab/Shopee Driver + kode driver/plat opsional, badge aktif, ajakan bila kosong), input cepat Kode Klaim/QR, saldo 30%, bar 10x, riwayat |
| `POST /courier/integrations` | Form handler aktif/nonaktifkan aplikasi driver milik akun kurir yang login |
| `GET\|POST /api/courier/integrations` | Integrasi driver per akun kurir via JSON (sesi courier dipaksa akun sendiri; tanpa sesi wajib `user_id` akun Courier) |
| `GET /customer` · `POST /customer/confirm` | **Ruang Kerja Konsumen** (guard customer): form Kode Klaim & PIN Langkah ke-2, saldo 50%/65%, bar Dual Milestone, katalog voucher/menu gratis |
| `POST /orders` | Tahap 1 kasir sesi merchant (profilnya sendiri) → AWAITING_HANDSHAKE (409 duplikat, 400 validasi/kuota/minimum) |
| `GET /claim/{claim_code}` | Klaim & Akun (publik, mengenali sesi): akun sesi dipilih otomatis bila role cocok; PIN konfirmasi, split, bar milestone |
| `POST /claim/{claim_code}` | Tahap 2 handshake (`user_id` + `confirmation_pin`): Konsumen → CONFIRMED_MINTED + Solana; kurir DELIVERY_APP ditolak bila integrasi driver platformnya belum aktif; PIN salah 400, sudah klaim 409, kedaluwarsa 410 |
| `GET /explorer` | **PODPAY Scan**: statistik, validitas chain, semua blok (Block #, Unified Hash, Prev Hash, mode, status, split per akun, tautan Solscan) |
| `GET /health` | `{status, service: podpay, solana_*, chain}` |
| `POST /api/orders` | Buat transaksi 3 mode via JSON (walk-in mengembalikan `pickup_pin` dinamis + `expires_at`) |
| `POST /api/claims/{code}/confirm` | Konfirmasi handshake via JSON `{user_id, confirmation_pin}` |
| `GET /api/claims/{code}` | Claim + split + kandidat akun + progres milestone |
| `POST /api/register` · `POST /api/login` · `GET /api/me` | Daftar/login JSON (set cookie sesi) / akun dari sesi (401 bila anonim) |
| `GET /api/users?role=` · `GET /api/users/{id}` | Daftar/detail akun |
| `GET /api/merchants/{id}` | Merchant + sisa kuota (setelah sapu expiry) |
| `GET /api/explorer` | Blok-blok + status chain (JSON) |

QR Code digambar di browser (`qrcodejs` CDN) dari URL klaim absolut; kode
klaim & URL tetap tercetak sebagai teks bila CDN tak terjangkau.

## 9. Keamanan, Keterbatasan & Roadmap

* **Autentikasi sesi**: cookie `podpay_session` HttpOnly SameSite=Lax,
  HMAC-SHA256-signed payload `{uid, role, handle, iat, exp}`. Secret
  dinamis: `PODPAY_SESSION_SECRET` env > `data/.session_secret` (32-byte
  acak, otomatis dibuat, `.gitignore`) > tidak ada hardcoded secret.
* **Password/PIN akun**: `users.password_hash` (PBKDF2-HMAC-SHA256 +
  salt acak, 200k iter). Registrasi dan login baru wajib password/PIN
  minimal 6 karakter. Login cepat demo hanya aktif bila
  `POD_DEMO_LOGIN=1` (default lokal/test, `0` di produksi).
* **API mutasi tertutup**: semua endpoint mutasi
  (`POST /api/merchant/integrations`, `POST /api/merchant/staking/topup`,
  `POST /api/courier/integrations`, `POST /api/orders`,
  `POST /api/claims/{code}/confirm`, form web `/orders`, `/claim/{code}`,
  `/courier/confirm`, `/customer/confirm`) wajib sesi terverifikasi +
  role cocok. `merchant_id`/`user_id` dari payload diabaikan; identitas
  dari sesi. Tanpa sesi → 401, role salah → 403.
* **Klaim aman**: `claim_code` 128-bit (`secrets.token_hex(16)`),
  `failed_pin_attempts` per order dan per claim, lockout setelah
  `MAX_PIN_ATTEMPTS = 5` percobaan PIN salah (`PinLockedError`, 423).
* **Supply integrity**: `MAX_SUPPLY_POD = 100,000,000` enforced di
  `mint_total()` (tidak ada `max(1, ...)`; return 0 bila cap tercapai).
  `create_pod()` melakukan reservasi suplai atomik (`BEGIN IMMEDIATE`);
  `EXPIRED` melepaskan reservasi; `CONFIRMED_MINTED` mentransfer ke
  `minted_supply`. `total_allocated_supply` menyatukan claims +
  referral_rewards.
* **PIN walk-in**: keunikan dinamis di dalam `BEGIN IMMEDIATE` dengan
  retry otomatis + indeks unik parsial (mencegah race condition).
* **Staking accounting**: `merchants.subsidized_staking_idr` (subsidi
  Genesis UMKM Rp100.000) vs `verified_deposit_staking_idr` (deposit
  top-up terverifikasi).
* Produksi: `PODPAY_COOKIE_SECURE=1` di HTTPS, secret sesi dari env
  terpisah per lingkungan.
* SPL Token asli belum di-mint ke wallet pengguna; fase berikutnya.
  mencatat kepemilikan sebagai `claims` LOCKED di SQLite + bukti Memo
  Devnet. Fase berikutnya: mint/transfer SPL saat `unlocked`, job unlock
  berkala, indexer rekonsiliasi signature simulasi → asli.
* Satu merchant demo ter-seed (`merchants.id=1` ↔ `@tokodemo`).

## 10. Tokenomics & Keamanan Ekonomi (Keputusan Strategis, Roadmap Produksi)

Keputusan berikut diabadikan sebagai arah arsitektur fase produksi/mainnet (MVP saat ini: Devnet/off-chain).

### 10.1 Identitas Resmi Token (Token-2022 / Mainnet)
- **Name:** PODPAY
- **Ticker:** `$POD`
- **Standar target:** SPL **Token-2022** (Solana) pada fase produksi/mainnet.
- **Max Hard Cap (suplai terprogram):** target desain **100.000.000 POD** (batas maksimal; tidak ada mint di luar aturan protokol).
- **Alokasi pendiri:** **0%** (tanpa pre-mine / alokasi pribadi pendiri). Suplai hanya lahir dari **Mint-on-PoD**.

### 10.2 Pertahanan Anti-Gestun / Anti-Wash Trading (Era Komersial/Mainnet)
- **Dynamic Oracle Minting:** pada era komersial/Mainnet, pencetakan `$POD` dihitung **proporsional terhadap nilai USD/IDR pasar saat itu** (oracle harga), **bukan rasio jumlah koin tetap** — nilai mint mengikuti nilai ekonomi riil.
- **Cash-In Protocol Fee:** setiap transaksi memerlukan **biaya protokol tunai nyata** (cash-in fee) ke kas protokol.
- **Batas wajar transaksi Walk-In:** nominal/volume Walk-In dibatasi secara wajar (anti-abuse) sesuai kebijakan risiko.
- **Hasil (Negative EV):** kombinasi oracle-mint proporsional + cash-in fee + batas wajar membuat transaksi fiktif/gestun/wash trading selalu **rugi secara matematis (Negative EV)** di level harga berapa pun.

### 10.3 Strategi Likuiditas 2 Tahap (Two-Stage Liquidity Rollout)
- **Tahap 1 — Akumulasi suplai & utilitas (tanpa trading bebas):** fokus akumulasi suplai dan utilitas voucher/loyalti warung (**1 POD = Rp 1.000 nilai acuan internal**). **Trading bebas tidak dibuka** saat suplai masih kecil (mencegah volatilitas/serangan likuiditas dini).
- **Tahap 2 — Locked Liquidity Pool (DEX Solana):** porsi **Kas Protokol (3%–8%)** yang terakumulasi otomatis dialokasikan untuk membuka **locked liquidity pool di DEX Solana** setelah cadangan suplai & kas protokol mencapai ambang likuiditas yang sehat.

### 10.4 Roadmap Pemulihan Akun Bertahap (Account Recovery)

Agar pengguna awam (UMKM, kurir, konsumen) tidak kehilangan akun maupun saldo `$POD` bila lupa login/PIN, pemulihan akun dibangun bertahap:

- **Tahap 1 — Devnet / MVP (SUDAH TERIMPLEMENTASI):**
  - **Kode Pemulihan 60-bit (`POD-XXXX-XXXX-XXXX`)**: otomatis dibuat saat registrasi (`users.recovery_code_hash` disimpan sebagai salted SHA-256, tidak pernah keluar lewat API publik `public_user()`). Ditampilkan **hanya sekali** pada banner workspace (`_recovery_banner.html`, cookie HttpOnly bertanda tangan HMAC yang langsung dihapus setelah dibaca) lengkap dengan tombol **Salin Kode** dan pintasan **Simpan ke WA**.
  - **Halaman Lupa Password/PIN (`/forgot-password` & `POST /api/forgot-password`)**: verifikasi Username/No. HP + Kode Pemulihan untuk menyetel Password/PIN baru; kode pemulihan lama otomatis **dirotasi** menjadi kode baru agar tidak bisa dipakai ulang.
  - **Rotasi Mandiri (`POST /account/recovery-code`)**: user yang sedang login dapat membuat ulang Kode Pemulihan dengan mengonfirmasi password saat ini.
  - **Pencegahan Lupa di UI**: tombol **Lihat / Sembunyi** pada kolom password/PIN serta atribut `autocomplete` (`username`, `current-password`, `new-password`) agar pengelola sandi browser HP (Google/iCloud) dapat menyimpan login secara otomatis.
- **Tahap 2 — Pilot & Produksi Awal (Rencana Berikutnya):**
  - **OTP WhatsApp / Email (6-digit, berlaku 5 menit):** reset PIN/password langsung lewat WhatsApp (prioritas utama pasar Indonesia) atau Email (SMTP/Resend/Brevo) tanpa wajib menyimpan kode manual.
  - **Lupa Username / Akun:** pencarian akun berdasarkan nomor WA/Email terdaftar (mengirim pengingat handle langsung ke WA/Email user, tanpa membocorkan data di layar publik).
- **Tahap 3 — Mainnet / Saldo Besar (3-Tier Account Recovery Penuh):**
  - **Lapisan 1 (Cepat):** OTP WhatsApp/HP/Email + **PIN 6-digit** + Kode Pemulihan.
  - **Lapisan 2 (Sosial/Guardian):** Kontak Darurat / Guardian dengan **cooling period** (penundaan aman 24–48 jam) sebelum pemulihan bila nomor HP hilang/hangus.
  - **Lapisan 3 (Self-custody):** **Ekspor kunci dompet mandiri** (user memegang kendali penuh atas wallet Solana).

### 10.5 Model Kuota Harian & Level Mitra Ramah UMKM (Tanpa Deposit Awal)

Untuk menghindari stigma *scam* deposit di mata UMKM awam serta menjaga kepatuhan regulasi:

- **Tahap 1 — Devnet / Pilot (SUDAH TERIMPLEMENTASI):**
  - **Level 1 — Mitra Baru (Rp0):** Kuota dasar Rp300.000/hari langsung aktif saat mendaftar.
  - **Level 2 — Warung Terverifikasi (Rp0):** Lengkapi alamat & link Google Maps/GoFood/GrabFood/ShopeeFood di halaman khusus `/merchant/level` (`POST /merchant/verify`) → kuota dasar naik ke **Rp1.000.000/hari**.
  - **Level 3 — Warung Terpercaya (Rp0):** Otomatis aktif bila mencapai **≥50 transaksi sukses dari ≥20 pembeli unik dalam 30 hari** → kuota dasar naik ke **Rp3.000.000/hari**.
  - **Bonus Kuota Poin POD Toko (Earned POD Boost):** Setiap **1 POD** hasil jualan/referral toko otomatis menambah **`+Rp3.000/hari`** ke kuota harian.
  - Dashboard utama `/merchant` hanya menampilkan 1 ringkasan level aktif + tombol menuju `/merchant/level` agar kasir tetap sederhana dan cepat dipakai.
- **Tahap 2 — Fase Komersial / Voucher Antar-Warung (Rencana Berikutnya):**
  - **Saldo Kredit Poin Prabayar** (ala Dompet Kredit Driver Grab, isi mulai Rp10.000–Rp25.000) dengan potongan biaya promosi kecil per transaksi sah sebagai *Cash-In Protocol Fee* (*Negative EV* anti-gestun) sekaligus kas penebusan voucher lintas warung.

### 10.6 POD-Delivery V2.0 — Native Hyper-Local Food Delivery (Draft)

Rancangan lengkap tersedia di `docs/DRAFT_POD_DELIVERY_V2.md`. Lahir dari evaluasi keterbatasan integrasi aplikasi pihak ketiga (GoFood/GrabFood/ShopeeFood tidak membuka API publik sehingga kasir harus input ulang manual), **POD-Delivery V2.0** memindahkan seluruh siklus pesan-antar langsung ke dalam ekosistem PODPAY (`platform = 'POD_DELIVERY'`) dengan prinsip **hanya menu vital & biaya API Rp0**:

- **Registrasi Terkunci Lokasi (Peta Mini Leaflet/OpenStreetMap + GPS HP, Rp0):**
  - **Merchant** saat daftar langsung mengisi Alamat/Patokan + Pin Peta Warung (`store_lat, store_lng`) + Nomor WA.
  - **Customer** saat daftar langsung mengisi Alamat Rumah + Pin Peta Default (`default_lat, default_lng`) + Nomor WA — otomatis terisi saat Checkout (tetap bisa ganti titik jika sedang di luar rumah).
  - **Courier** tidak perlu alamat tetap; cukup WA + opsional plat nomor.
- **Navigasi Kurir 1-Klik (Tanpa Minta Sharelok):**
  - Karena titik GPS Warung & Pembeli sudah tersimpan sejak awal, layar **Antaran Aktif** kurir langsung menyediakan tombol **Navigasi Google Maps (Jalur Motor)** gratis (`travelmode=motorcycle`) untuk Tahap Jemput (ke Warung) & Tahap Antar (ke Pembeli), ditambah tombol **WA** cadangan saja.
- **Ekonomi Adil (0% Komisi Warung & 0% Potongan Ongkir Kurir):**
  - Harga makanan = harga asli warung (tanpa markup 20–30%).
  - Ongkir dihitung otomatis di server dari koordinat GPS (`Haversine × 1,3`): **0–2 km = Rp5.000**, **2–4 km = Rp8.000**, **>4 km = Rp8.000 + Rp2.000/km** (**100% masuk kurir**), atau **Rp0** untuk *Ambil Sendiri (Pick-up)*.
  - Pembayaran tahap V2.0: **COD Tunai** atau **QRIS/Transfer langsung ke warung** (tanpa escrow/payment gateway dulu).
- **Menu Vital per Peran:**
  - **Customer (4 menu):** Pesan (Daftar Warung & Keranjang) · Pesanan Saya · Scan QR · Dompet POD.
  - **Merchant (4 menu):** Order Masuk (Buka/Tutup + Terima/Siap) · Menu Warung · Kasir Walk-in · Saldo & Level.
  - **Courier (3 menu):** Bursa Order (Online/Offline + Ambil Order) · Antaran Aktif (Jemput → Antar) · Pendapatan & POD.
- **Integrasi Otomatis ke Proof-of-Delivery & Keadilan Jarak Kurir:** Order diterima warung → kurir ambil dengan **Handshake 1 (4-digit PIN Ambil)** di warung → pembeli terima dengan **Handshake 2 (4-digit PIN Terima)** → `CONFIRMED_MINTED` ke Solana Devnet (`platform = 'PODPAY_DELIVERY'`) dengan dua komponen mint anti-inflasi (1 POD per Rp1.000, tunduk pada Halving & Hard Cap 100 juta):
  1. **POD Harga Makanan (4-Way Split):** 50% Pembeli · 30% Kurir · 15% Warung · 5% Kas Protokol (atau 3-Way Split 65/25/10 untuk *Ambil Sendiri*).
  2. **POD Ongkir Jarak (80/20 dengan Cap Anti-Tuyul 10 km / Rp20.000):** 80% Kurir · 20% Konsumen agar kurir jarak jauh tetap adil meskipun nominal makanan kecil.
- **Buku Saku / Paper Ramah Awam (`/paper`):** Halaman edukasi publik **"Cara Kerja & Bagi Hasil Adil PODPAY"** lengkap dengan status Halving live & Kalkulator Simulasi Bagi Hasil interaktif, tertaut dari beranda dan seluruh dashboard peran.
- **Eksekusi Bertahap:** Fase 1 (DB + Lokasi saat Register + Menu Warung + Pesan/Checkout) → Fase 2 (Order Masuk + Bursa Kurir + Navigasi Maps) → Fase 3 (Handshake 1 & 2 Otomatis → Mint `$POD` + bersihkan UI integrasi GoFood/Grab/Shopee lama).

## 11. Menjalankan & Menguji

```powershell
cd C:\pod-protocol
pip install -r requirements.txt
python app.py            # http://127.0.0.1:49001  (POD_PORT untuk port lain)
$env:POD_SOLANA_MODE='offline'; python app.py   # tanpa jaringan sama sekali
python -m unittest discover -s tests -v         # seluruh suite, tanpa jaringan
```

Alur coba cepat: buka `/` → tab Toko → masuk cepat `@tokodemo` (ketiga
integrasi delivery demo sudah aktif) → buat transaksi DELIVERY_APP di
`/merchant` cukup dengan Order ID + PIN + nominal dari aplikasi → QR Konsumen dibuka dengan sesi
`@sari` (tab Konsumen) → masukkan PIN yang sama di `/customer` (atau QR)
→ CONFIRMED_MINTED → lihat di `/explorer`. Untuk DIRECT_WALKIN, masukkan
4 digit Dynamic PIN dari layar kasir sebelum countdown 30 menit habis.
