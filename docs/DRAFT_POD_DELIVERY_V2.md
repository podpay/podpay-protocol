# DRAFT: POD-Delivery V2.0 — Versi Simple (Hanya Menu Vital)

> **Status:** Draft Final (Siap Eksekusi Fase 1)  
> **Prinsip Utama:** Order lahir langsung di dalam ekosistem PODPAY (`POD_DELIVERY`), **0% komisi warung & 0% potongan ongkir kurir**, lokasi Warung & Pembeli sudah terkunci di peta sejak registrasi, navigasi kurir 1-klik langsung ke Google Maps (biaya API Rp0), dan terhubung otomatis ke mesin Proof-of-Delivery (`pod_orders` + Handshake 1 & 2 + Solana Devnet).

---

## 1. Kenapa POD-Delivery V2.0?

1. **Nol Ketik Ulang untuk Kasir:** Harga makanan, daftar item, nomor order, dan PIN dihitung otomatis dari katalog menu warung di PODPAY.
2. **Nol Minta-Minta Sharelok:** Titik peta (GPS + Pin Map) & alamat Warung maupun Pembeli sudah terisi sejak daftar akun. Kurir tinggal klik **Navigasi Google Maps**.
3. **Anti-Curang Jauh Lebih Kuat:** Melibatkan 3 pihak nyata (Pembeli pesan menu → Warung terima & masak → Kurir ambil & antar) yang terkunci oleh Handshake 1 & Handshake 2.
4. **Nilai Jual Nyata di Lapangan:**
   - **Warung:** **0% komisi** (vs 20–30% aplikasi besar) + dapat reward token `$POD`.
   - **Pembeli:** Harga asli warung (tanpa markup 25–30%) + ongkir transparan + cashback `$POD`.
   - **Kurir Lokal:** **100% ongkir masuk kantong kurir** (0% potongan) + bonus **30% `$POD`** tiap pengantaran sukses.

---

## 2. Alur Registrasi + Kunci Lokasi (Map & GPS Gratis Rp0)

Menggunakan **Embed Peta Mini Leaflet (OpenStreetMap)** + GPS bawaan HP (**100% gratis tanpa API Key Google Maps**):

- **Daftar sebagai Warung (Merchant):**
  - Isi Nama Warung, No. HP/WA, Password + **Alamat & Patokan Warung** + **Pin Lokasi di Peta** (tombol *"📍 Ambil Lokasi GPS Saya"* atau geser pin di peta).
  - Tersimpan otomatis: `store_address`, `store_lat`, `store_lng`, `whatsapp_number`. Bisa diubah kapan saja di Pengaturan Warung.
- **Daftar sebagai Pembeli (Customer):**
  - Isi Nama, No. HP/WA, Password + **Alamat Rumah & Patokan** + **Pin Lokasi di Peta** (tombol *"📍 Ambil Lokasi GPS Saya"* atau geser pin di peta).
  - Tersimpan otomatis sebagai alamat default (`default_address`, `default_lat`, `default_lng`, `whatsapp_number`).
  - Saat Checkout pesanan, alamat & titik peta **otomatis terisi** (1-klik langsung pesan, tapi tetap ada opsi *"Ganti lokasi antar"* kalau sedang di kantor/luar rumah).
- **Daftar sebagai Kurir (Courier):**
  - Isi Nama, No. HP/WA, Password (+ opsional Plat Nomor / Area operasi). Tidak perlu alamat tetap.

---

## 3. Rumus Ongkir Otomatis Berbasis Jarak (0% Potongan Kurir)

Karena titik GPS Warung (`store_lat, store_lng`) dan Pembeli (`delivery_lat, delivery_lng`) sudah ada sejak awal, server PODPAY langsung menghitung jarak estimasi jalan (`Haversine × 1,3`) secara **gratis (Rp0)** saat Checkout:

| Jarak Estimasi (Warung → Pembeli) | Ongkir (100% Masuk Kurir) | Keterangan |
| :--- | :--- | :--- |
| **0 – 2 km** *(tetangga / komplek / kampus)* | **Rp5.000** | Murah untuk pembeli, kurir tetap bersih ±Rp4.000 |
| **2 – 4 km** *(area lokal)* | **Rp8.000** | Setara/lebih tinggi dari argo bersih ojol tanpa potongan |
| **Di atas 4 km** | **Rp8.000 + Rp2.000 / km** *(dibulatkan ke atas per km)* | Menutup penuh bensin, oli/servis & waktu tempuh |
| **Ambil Sendiri (Pick-up)** | **Rp0** | Pembeli jemput langsung ke warung |

*(Fallback: jika salah satu titik koordinat belum disetel pada akun lama, pakai tarif flat lokal default Rp6.000 dan munculkan ajakan lengkapi pin lokasi.)*

---

## 4. Alur Transaksi End-to-End (1 Layar, Tanpa Ribet)

```text
[1] PEMBELI buka PODPAY → Pilih Warung → Pilih Menu → Checkout
        │  Alamat & pin peta sudah terisi otomatis dari profil!
        │  Sistem langsung hitung Jarak (km) & Ongkir otomatis.
        │  Pilih: Antar Kurir / Ambil Sendiri · Bayar: COD Tunai / QRIS Warung
        ▼
[2] WARUNG dapat notif + bunyi → Klik "TERIMA & MASAK"
        │  (Order langsung masuk Bursa Kurir jika pilih Antar)
        ▼
[3] KURIR LOKAL (status Online) lihat di Bursa Order (Jarak + Ongkir + Bonus POD)
        │  Klik "AMBIL ORDERAN"
        ▼
[4] TAHAP JEMPUT (HANDSHAKE 1: Warung → Kurir)
        │  Kurir klik "🗺️ Navigasi Google Maps ke Warung" (langsung jalur motor!)
        │  (Tombol "💬 WA Warung" hanya cadangan kalau butuh konfirmasi)
        │  Tiba di warung → Scan QR Ambil dari HP Warung → Status: "SEDANG DIANTAR"
        ▼
[5] TAHAP ANTAR (HANDSHAKE 2: Kurir → Pembeli)  [atau Warung → Pembeli jika Pick-up]
        │  Kurir klik "🗺️ Navigasi Google Maps ke Pembeli" (langsung ke titik rumah!)
        │  (Tombol "💬 WA Pembeli" hanya cadangan saat sampai di depan pintu/pagar)
        │  Makanan diterima & dibayar (COD/QRIS) → Pembeli Scan QR + Delivery PIN 4 digit
        ▼
[6] SELESAI OTOMATIS (CONFIRMED_MINTED)
           Blok PoD dicatat ke Solana Devnet → Coin-Bell bunyi →
           Token $POD cair otomatis: 50% Pembeli · 30% Kurir · 15% Warung · 5% Kas Protokol
```

---

## 5. Daftar Menu Vital per Peran (Hanya yang Wajib Ada)

### A. Pembeli (Customer) — 4 Menu Vital
1. **Pesan (Beranda Warung):** Daftar warung yang sedang **BUKA** (tampil jarak dari lokasi pembeli + estimasi ongkir!) → pilih menu → keranjang → checkout 1-klik pakai alamat & pin tersimpan.
2. **Pesanan Saya:** Status live (`Menunggu Warung` → `Dimasak` → `Kurir Menuju Warung` → `Sedang Diantar` → `Selesai`), tombol **WA Warung/Kurir**, dan tombol **Scan QR Terima Makanan (Handshake 2)**.
3. **Scan QR:** Kamera fullscreen QRIS-style untuk Handshake 2 / Walk-in.
4. **Dompet POD:** Saldo `$POD`, progres Dual Milestone, referral, alamat tersimpan, dan riwayat.

### B. Warung / Toko (Merchant) — 4 Menu Vital
1. **Order Masuk *(Layar Utama)*:** Toggle besar **WARUNG BUKA / TUTUP** + antrean order baru (auto-refresh + bunyi) → tombol **Terima & Masak** / **Tolak** → tombol **Siap Diambil** (otomatis tampilkan QR Handshake 1 untuk Kurir atau QR Handshake 2 untuk Pick-up).
2. **Menu Warung:** Daftar menu dengan switch cepat **Tersedia / Habis**, form **Tambah / Edit Menu** (Nama, Harga Rp, Foto opsional), dan edit lokasi/WA/info QRIS warung.
3. **Kasir Walk-in *(Opsional)*:** Untuk pembeli makan di tempat / bungkus langsung.
4. **Saldo & Level:** Saldo `$POD` toko + 1 kartu ringkas **Level Mitra** (`/merchant/level`) + riwayat order.

### C. Kurir (Courier) — 3 Menu Vital
1. **Bursa Order *(Layar Utama)*:** Toggle **ONLINE / OFFLINE** + daftar order aktif (Nama Warung, jarak km, Ongkir Rp 100% buat kurir, potensi bonus `$POD`) → tombol **Ambil Orderan**.
2. **Antaran Aktif:** Step-by-step:
   - **Jemput:** Nama & patokan warung + **🗺️ Navigasi Google Maps (Jalur Motor)** + *💬 WA Warung* + **Scan QR Ambil (Handshake 1)**.
   - **Antar:** Nama & patokan pembeli + total COD + **🗺️ Navigasi Google Maps (Jalur Motor)** + *💬 WA Pembeli* + **QR / Kode Serah Terima (Handshake 2)**.
3. **Pendapatan & POD:** Rekap jumlah antaran & total ongkir hari ini + saldo `$POD` + progres unlock 10x pengantaran.

---

## 6. Fitur yang Sengaja Ditiadakan di V2.0 (Anti-Ribet & Biaya Rp0)

- ❌ Live GPS tracking motor bergerak tiap detik (cukup status tahap + 1-klik Navigasi Google Maps).
- ❌ Sistem chat internal (cukup tombol 1-klik WA cadangan).
- ❌ Payment Gateway / saldo e-wallet (pakai **COD Tunai** atau **QRIS/Transfer langsung ke warung**).
- ❌ Integrasi GoFood / GrabFood / ShopeeFood lama (dibersihkan dari UI agar fokus 100% pada `POD_DELIVERY` & Walk-in).

---

## 7. Tambahan Skema Database (Minimal)

Dibangun di atas `data/pod_mvp.db` tanpa merusak data & blok Solana yang sudah ada:

1. **Kolom tambahan di `merchants`:**
   - `is_open` (`0/1`), `whatsapp_number`, `store_lat`, `store_lng`, `payment_info` *(catatan: `store_address` sudah ada!)*
2. **Kolom tambahan di `users`:**
   - `whatsapp_number`, `default_address`, `default_lat`, `default_lng`, `is_online` *(untuk toggle Kurir Online/Offline)*
3. **Tabel baru `menu_items`:**
   - `id`, `merchant_id`, `name`, `price_idr`, `description`, `photo_path`, `is_available`, `created_at`
4. **Tabel baru `delivery_orders`:**
   - `id`, `order_code`, `merchant_id`, `customer_user_id`, `courier_user_id`
   - `fulfillment_type` (`DELIVERY` / `PICKUP`), `payment_method` (`COD` / `QRIS_DIRECT`)
   - `subtotal_idr`, `distance_km`, `delivery_fee_idr`, `total_idr`
   - `delivery_address`, `delivery_lat`, `delivery_lng`, `delivery_notes`, `customer_whatsapp`
   - `status` (`PENDING_MERCHANT` / `PREPARING` / `READY_FOR_PICKUP` / `ON_DELIVERY` / `COMPLETED` / `CANCELLED`)
   - `pickup_pin`, `delivery_pin`, `pod_order_id` (FK ke `pod_orders.id`)
   - `created_at`, `accepted_at`, `picked_up_at`, `completed_at`, `cancelled_reason`
5. **Tabel baru `delivery_order_items`:**
   - `id`, `delivery_order_id`, `menu_item_id`, `item_name`, `unit_price_idr`, `qty`, `line_total_idr`
6. **Update `pod_orders`:**
   - Tambah `'POD_DELIVERY'` pada constraint `platform`.

---

## 8. Rencana Implementasi (3 Fase Pendek)

| Fase | Fokus Pekerjaan | Hasil yang Langsung Bisa Dites |
| :--- | :--- | :--- |
| **Fase 1** | Skema DB + **Map & Lokasi saat Registrasi (Merchant & Customer)** + **Menu Warung** + **Pesan, Jarak Otomatis & Checkout (Customer)** | Daftar warung/pembeli langsung kunci titik peta; warung buka toko & isi menu; pembeli pesan 1-klik dengan ongkir otomatis. |
| **Fase 2** | **Order Masuk (Merchant)** + **Bursa Order & Antaran Aktif + Navigasi Google Maps Motor (Kurir)** + auto-refresh & notif | Warung terima order → muncul di Bursa Kurir → Kurir ambil order → 1-klik Google Maps ke Warung & Pembeli. |
| **Fase 3** | **Handshake 1 & Handshake 2 otomatis → Mint `$POD` & Solana Devnet** + bersihkan UI GoFood/Grab/Shopee + update APK link Maps | Siklus penuh Pesan → Masak → Jemput → Antar → Scan QR → Coin-Bell & `$POD` masuk otomatis! |

---

## 9. Strategi 2 Nilai Uang (Rupiah vs Crypto `$POD`) & Pembayaran Legal

Agar 100% aman dari regulasi Uang Elektronik Bank Indonesia (BI) di tahap awal dan tetap praktis untuk beli makanan nominal kecil (Rp15.000–Rp50.000):

- **Prinsip Utama:** PODPAY **tidak menyimpan saldo Rupiah** milik pengguna; pembeli tidak perlu top-up saldo di PODPAY.
- **Tahap 1 (Pilot / Perorangan / Biaya Rp0):**
  - **COD Tunai:** Pembeli bayar langsung saat makanan sampai (atau transfer ke DANA/QRIS Kurir).
  - **QRIS Langsung Warung:** Warung simpan QRIS / No. DANA / Rekening sendiri di profil; pembeli bayar langsung ke warung, ongkir dibayar ke kurir.
- **Tahap 2 (Komersial / Berbadan Hukum PT):**
  - Integrasi 1 Payment Gateway resmi berizin BI (**Xendit / Midtrans / Duitku**) memakai **QRIS Dinamis + Split Payment** (1 QR melayani DANA, GoPay, OVO, dan seluruh m-Banking; MDR ~0,7%, jauh lebih murah dibanding VA Bank Rp2.500–Rp4.000).
  - Dana otomatis dipecah oleh Gateway ke rekening Warung & rekening/e-wallet Kurir tanpa mengendap di PODPAY.
- **Tampilan Dompet 2 Switch:**
  1. **💵 Rupiah (Catatan Ongkir & Tujuan Penerimaan):** Rekap penghasilan ongkir + rekening tujuan (DANA/GoPay/OVO/Bank) + histori per antaran.
  2. **⚡ Crypto (`$POD` Wallet · Solana):** Saldo `$POD` (Terkunci/Terbuka), alamat wallet Solana, progres unlock, dan histori on-chain (tautan Solscan).

---

## 10. Menu Profil Kurir & Keamanan Antisipasi HP Hilang

- **Navigasi Bawah 5 Slot:** `Bursa` · `Antaran` · `[Scan QR]` · `Dompet` · `Profil`.
- **Data Profil:** Nama, No. WA, Alamat Domisili, Jenis & Plat Motor, serta **Tujuan Penerimaan Rupiah** (DANA / GoPay / OVO / Bank + Nomor + Atas Nama).
- **Pengamanan Akun & HP Hilang:**
  - Perubahan data sensitif (**No. HP/WA**, **Rekening Penerimaan**, **Rotasi Kode Pemulihan**) wajib verifikasi **Password/PIN saat ini**.
  - Simpan **Kontak Darurat** (No. WA keluarga/pasangan) untuk pemulihan darurat.
  - Tambah kolom `users.session_version` sehingga saat password diubah atau di-reset lewat `/forgot-password` dari HP baru, **seluruh sesi login di HP lama yang hilang otomatis logout paksa**.

---

## 11. Status Terakhir Sebelum Pause (Snapshot)

- **Sudah selesai & live di `https://podpay.id/courier`:** Redesign total UI **PODPAY Delivery Kurir** (mobile-first dark app frame ala Uber/DoorDash/GrabDriver/Wolt, peta interaktif Leaflet/CartoDB gratis Rp0, toggle ONLINE/OFFLINE, interactive preview Order Masuk → Antaran Aktif 2 tahap + 1-klik Google Maps Motor + WA + COD reminder, navigasi bawah + tombol Scan QR tengah, integrasi GoFood/Grab/Shopee sudah dihapus bersih).
- **Belum dikerjakan (tersimpan rapi sebagai rencana lanjut):** Backend Fase 1–3 (`menu_items`, `delivery_orders`, peta registrasi Merchant/Customer, Menu Profil + `session_version`), serta redesign UI Merchant & Customer.

