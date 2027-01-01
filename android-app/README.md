# PODPAY Android App (`android-app`)

Proyek Android Studio native (Kotlin) untuk menjalankan **PODPAY (`https://podpay.id/`)** langsung sebagai aplikasi smartphone Android (`.apk`) tanpa address bar browser.

## Fitur Bawaan APK
- **Ikon Aplikasi PODPAY** (dari `1.png`, semua kepadatan `mdpi`–`xxxhdpi`) & **Splash Screen** gelap elegan.
- **Layar Penuh Tanpa Address Bar** + sesi login tersimpan otomatis (`CookieManager`).
- **Kamera QRIS Layar Penuh + Flash + Upload Galeri** langsung terhubung ke izin `CAMERA` & pemilih galeri Android.
- **Suara Koin PODPAY** langsung aktif tanpa blokir *autoplay*.
- **Simpan Gambar QR ke Galeri HP** (`Pictures/PODPAY`) saat kasir klik *Unduh Gambar QR (PNG)*.
- **Tautan Eksternal Otomatis:** tombol *Simpan ke WA* (`wa.me`) membuka aplikasi WhatsApp dan *Solscan* membuka browser luar.
- **Tarik untuk Refresh** (*Swipe-to-Refresh*), **Tombol Back HP normal**, dan **Halaman Offline ramah**.

## Cara Build APK di Android Studio (Laptop Rumah)

Tidak perlu meng-install Python atau server `pod-protocol` di laptop rumah — aplikasi ini langsung terhubung online ke `https://podpay.id/` di RDP Singapura.

1. **Ambil kode dari GitHub** di laptop rumah:
   ```bash
   git clone https://github.com/podpay/podpay-protocol.git
   ```
   *(atau unduh ZIP dari GitHub lalu ekstrak).*
2. Buka **Android Studio** → klik **Open** → pilih folder **`podpay-protocol/android-app`** (bukan folder root).
3. Tunggu **Gradle Sync** selesai (Android Studio otomatis mengunduh Gradle 8.9 & library AndroidX).
   - *Catatan:* Bila Android Studio menampilkan popup tawaran *AGP Upgrade Assistant*, Anda boleh mengabaikannya atau menerima sesuai versi Android Studio Anda.
4. Klik menu atas: **Build → Build Bundle(s) / APK(s) → Build APK(s)**.
5. Setelah selesai, klik **locate** pada notifikasi pojok kanan bawah. File APK siap install ada di:
   ```
   android-app/app/build/outputs/apk/debug/app-debug.apk
   ```
6. Kirim `app-debug.apk` ke HP Android Anda (via kabel USB / WhatsApp / Google Drive) lalu install!

> **Catatan Update:** Setiap kali tampilan atau fitur di `https://podpay.id/` (RDP Singapura) diperbarui, aplikasi di HP Anda **otomatis ikut ter-update** tanpa perlu build ulang APK.
