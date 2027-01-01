# DRAFT — Rekomendasi Evolusi Model Staking Rupiah Merchant PODPAY

> **Status:** Draft strategis (belum mengubah `BLUEPRINT.md` maupun kode produksi).
> **Tanggal:** 2026-12-31
> **Konteks:** Mengatasi hambatan adopsi UMKM awam yang rentan menganggap kewajiban deposit/staking uang di awal sebagai *scam*, sekaligus menjaga proteksi anti-Sybil, anti-gestun (*Negative EV*), dan kepatuhan regulasi di Indonesia.

---

## Ringkasan Masalah

Pada arsitektur MVP saat ini (`pod_core/pod_service.py`), `saldo_staking_idr` berfungsi sebagai pembatas kuota transaksi harian (`kuota_harian_idr = 3 × saldo_staking_idr`) dan sudah memiliki subsidi awal Rp100.000 (`subsidized_staking_idr`). Namun, meminta merchant melakukan top-up "Staking Rupiah" di awal menghadapi 3 risiko utama di lapangan:

1. **Psikologi Pasar UMKM:** Istilah *"staking"* dan kewajiban setor dana mengendap di aplikasi baru sangat dekat dengan pola *scam / money game* di mata masyarakat awam.
2. **Perbedaan dengan Dompet Kredit Driver (Grab/Gojek):** Driver mau mengisi Dompet Kredit karena sifatnya **prabayar komisi** untuk order tunai yang permintaannya sudah pasti ada, bukan dana jaminan mengendap.
3. **Risiko Regulasi (BI/OJK):** Pengelolaan dana deposit Rupiah merchant yang mengendap dan dapat ditarik kembali berisiko bersinggungan dengan aturan penghimpunan dana / uang elektronik tanpa izin.

---

## 3 Rekomendasi Utama

### Rekomendasi 1 — Hilangkan Deposit Awal: Ganti dengan Kuota Berbasis Verifikasi & Reputasi (Rp0)

Semua merchant baru masuk dengan **Rp0 (tanpa setor uang)**, lalu kenaikan batas kuota harian didorong oleh bukti keaslian usaha dan rekam jejak transaksi:

- **Tier 1 — Starter (Rp0):** Pendaftaran standar → kuota dasar (mis. Rp200.000–Rp300.000/hari).
- **Tier 2 — Verified UMKM (Rp0):** Melengkapi verifikasi toko nyata (foto warung + tautan profil aktif GoFood/GrabFood/ShopeeFood/Google Maps) → kuota naik otomatis (mis. Rp1.000.000/hari).
- **Tier 3 — Trusted Merchant (Rp0):** Memiliki riwayat transaksi sehat (mis. ≥50 transaksi terkonfirmasi dari ≥20 konsumen unik dalam 30 hari, tanpa sengketa) → kuota naik otomatis (mis. Rp3.000.000/hari).

**Manfaat:** Menahan serangan *Sybil* (sulit memalsukan banyak toko fisik & puluhan konsumen unik) tanpa menciptakan tembok deposit di hari pertama.

---

### Rekomendasi 2 — Auto-Stake dari Reward POD Toko (*Earned Staking*)

Manfaatkan porsi reward POD milik merchant sendiri (**15%–25%** dari setiap transaksi terkonfirmasi):

- Saldo POD milik toko yang terkumpul dari transaksi jujur secara otomatis diperhitungkan untuk menaikkan level mitra dan kuota transaksi harian.
- Merchant tidak perlu mengeluarkan uang Rupiah dari kantong pribadi; semakin aktif dan jujur bertransaksi, semakin besar kuota yang terbuka sendiri.

---

### Rekomendasi 3 — Fase Komersial: Model "Saldo Kredit Promosi" Prabayar Kecil (ala Dompet Kredit Driver Grab)

Saat memasuki era komersial/Mainnet dan mengaktifkan **Cash-In Protocol Fee** (`BLUEPRINT.md` §10.2), ganti konsep "Staking Rupiah" menjadi **Saldo Kredit / Kuota Poin Prabayar**:

- **Rebranding UI:** Hapus kata *"Staking"* di tampilan merchant; gunakan istilah akrab seperti **"Kuota Harian"**, **"Level Mitra"**, atau **"Saldo Kredit Poin"**.
- **Top-Up Receh (Pay-As-You-Go):** Nominal isi ulang mulai kecil (mis. **Rp10.000–Rp25.000**, seperti beli pulsa/token listrik atau iklan GrabAds).
- **Potongan Kecil Per Transaksi Sah:** Setiap transaksi terkonfirmasi memotong saldo kredit secara proporsional (mis. 1% atau Rp200–Rp500/order).
- **Tiga Dampak Positif Sekaligus:**
  1. **Bebas stigma scam:** Merchant paham uangnya dipakai langsung sebagai biaya promosi per pelanggan, bukan uang yang ditahan.
  2. **Anti-gestun alami (*Negative EV*):** Biaya tunai nyata yang langsung terpotong membuat transaksi fiktif selalu rugi secara matematis.
  3. **Sumber dana *backing* voucher & lebih aman secara regulasi:** Tercatat sebagai prabayar jasa/layanan promosi (*prepaid service credit*), bukan simpanan/penghimpunan dana, sekaligus mendanai kas penebusan voucher lintas merchant.

---

## Rencana Tindak Lanjut (Open Items)

- [ ] Simulasi angka *Cash-In Fee* vs nilai voucher (`1 POD = Rp1.000`) agar kas protokol tidak defisit.
- [ ] Desain skema verifikasi toko (*Verified UMKM*) yang ringan namun sulit dipalsukan.
- [ ] Penyesuaian copywriting UI di `templates/merchant.html` dan `templates/home.html` bila draft ini disetujui masuk ke `BLUEPRINT.md`.
