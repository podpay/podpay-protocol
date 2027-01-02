# PODPAY Android Apps (`android-app`) — 3 APK Terpisah per Peran

Satu proyek Android Studio (Kotlin) dengan **3 Product Flavors** sehingga menghasilkan **3 aplikasi APK terpisah** (bisa di-install **bersamaan di 1 HP** tanpa saling menimpa!):

| Aplikasi | Nama di Layar HP | Package ID (`applicationId`) | Halaman Awal |
| :--- | :--- | :--- | :--- |
| **1. Pembeli** (`customer`) | **PODPAY** | `id.podpay.customer` | `https://podpay.id/customer` |
| **2. Warung** (`merchant`) | **PODPAY Warung** | `id.podpay.merchant` | `https://podpay.id/merchant` |
| **3. Kurir** (`courier`) | **PODPAY Kurir** | `id.podpay.courier` | `https://podpay.id/courier` |

## Fitur Bawaan Ketiga APK
- **Ikon & Splash Screen Khas PODPAY** (dengan subjudul khusus tiap peran).
- **Layar Penuh Tanpa Address Bar** + sesi login tersimpan terpisah per aplikasi (`CookieManager`).
- **Izin GPS Lokasi Native (`ACCESS_FINE_LOCATION`)** untuk peta Leaflet & tombol *📍 GPS Saya*.
- **Kamera QRIS Layar Penuh + Flash + Upload Galeri** untuk scan QR Handshake 1 & 2.
- **Suara Coin-Bell PODPAY** langsung aktif tanpa blokir *autoplay*.
- **Tautan Eksternal Otomatis:** *Google Maps (Jalur Motor)* membuka aplikasi Google Maps, *WA* membuka WhatsApp, dan *Solscan* membuka browser luar.

---

## Cara Build 3 APK Sekaligus di Android Studio (Laptop Rumah)

Tidak perlu install Python atau server di laptop rumah — ketiga APK langsung terhubung live ke `https://podpay.id/`.

### Cara 1 — Build Sekaligus 3 APK dalam 1 Perintah (Paling Cepat!)
1. Update kode dari GitHub di laptop rumah (`git pull` atau unduh ZIP terbaru lalu ekstrak).
2. Buka **Android Studio** → **Open** → pilih folder **`android-app`** → tunggu **Gradle Sync** selesai.
3. Buka tab **Terminal** di pojok kiri bawah Android Studio, lalu jalankan:
   ```powershell
   .\gradlew.bat assembleDebug
   ```
4. Selesai! Ketiga file APK langsung jadi di folder masing-masing:
   - **Pembeli:** `android-app\app\build\outputs\apk\customer\debug\app-customer-debug.apk`
   - **Warung:** `android-app\app\build\outputs\apk\merchant\debug\app-merchant-debug.apk`
   - **Kurir:** `android-app\app\build\outputs\apk\courier\debug\app-courier-debug.apk`

### Cara 2 — Build Satu per Satu Lewat Menu Android Studio
1. Klik tab **Build Variants** (samping kiri bawah Android Studio).
2. Pilih salah satu variant:
   - `customerDebug` → **PODPAY** (Pembeli)
   - `merchantDebug` → **PODPAY Warung** (Merchant)
   - `courierDebug` → **PODPAY Kurir** (Driver)
3. Klik menu atas: **Build → Build Bundle(s) / APK(s) → Build APK(s)**.
4. Ulangi untuk 2 variant lainnya, lalu kirim ketiga APK ke HP Android & install bersamaan!

> **Catatan Update:** Setiap kali tampilan atau fitur di `https://podpay.id/` diperbarui, ketiga APK di HP Anda **otomatis ikut ter-update** tanpa perlu build ulang APK.
