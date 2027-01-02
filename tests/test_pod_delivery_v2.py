"""End-to-End unit tests untuk POD-Delivery V2.0 (Registrasi Lokasi Peta, Menu, Ongkir Jarak, Order, Bursa Kurir & Handshake)."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from app import create_app
from pod_core import delivery_service, pod_service
from pod_core.database import init_db
from pod_core.solana_client import SolanaProofClient


class TestPodDeliveryV2EndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "delivery_v2.db"
        init_db(self.db)
        kp = Path(self._tmp.name) / "devnet_keypair.json"
        solana = SolanaProofClient(keypair_path=kp, mode="offline")
        self.app = create_app(db_path=self.db, solana_client=solana, session_secret="test-v2-secret")
        self.http = TestClient(self.app)

    def test_distance_and_fair_ongkir_tiers(self):
        # Pickup selalu Rp0
        d0, f0 = delivery_service.calculate_delivery_fee(-6.2, 106.8, -6.21, 106.81, "PICKUP")
        self.assertEqual((d0, f0), (0.0, 0))
        # Jarak dekat <= 2 km -> Rp5.000
        d1, f1 = delivery_service.calculate_delivery_fee(-6.2000, 106.8000, -6.2050, 106.8050, "DELIVERY")
        self.assertLessEqual(d1, 2.0)
        self.assertEqual(f1, 5_000)
        # Jarak menengah 2 - 4 km -> Rp8.000
        d2, f2 = delivery_service.calculate_delivery_fee(-6.2000, 106.8000, -6.2200, 106.8000, "DELIVERY")
        self.assertGreater(d2, 2.0)
        self.assertLessEqual(d2, 4.0)
        self.assertEqual(f2, 8_000)
        # Jarak jauh > 4 km -> Rp8.000 + Rp2.000/km
        d3, f3 = delivery_service.calculate_delivery_fee(-6.2000, 106.8000, -6.2500, 106.8000, "DELIVERY")
        self.assertGreater(d3, 4.0)
        self.assertGreater(f3, 8_000)

    def test_full_delivery_lifecycle_merchant_customer_courier(self):
        # 1) Merchant daftar dengan alamat & pin peta warung
        r_m = self.http.post("/register", data={
            "full_name": "Ibu Sari",
            "username_or_phone": "081111222233",
            "role": "merchant",
            "shop_name": "Warung Ayam Bu Sari",
            "password": "password123",
            "address": "Jl. Melati No. 12",
            "lat": "-6.208800",
            "lng": "106.845600",
            "whatsapp_number": "081111222233",
        }, follow_redirects=False)
        self.assertEqual(r_m.status_code, 303)
        m_page = self.http.get("/merchant")
        self.assertEqual(m_page.status_code, 200)
        self.assertIn("Warung Ayam Bu Sari", m_page.text)
        self.assertNotIn("Integrasi Delivery App", m_page.text)  # bersih dari GoFood/Grab/Shopee!

        # Tambah menu warung
        add_menu = self.http.post("/merchant/menu/add", data={
            "name": "Nasi Ayam Bakar Madu",
            "price_idr": "22000",
            "description": "Lalapan + sambal",
        }, follow_redirects=False)
        self.assertEqual(add_menu.status_code, 303)
        m_user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "081111222233")
        merchant = pod_service.get_merchant_for_user(self.db, m_user["id"])
        items = delivery_service.list_menu_items(self.db, merchant["id"])
        self.assertEqual(len(items), 1)
        menu_id = items[0]["id"]

        # 2) Customer daftar dengan alamat & pin peta rumah -> lihat warung & pesan!
        self.http.post("/logout", follow_redirects=False)
        r_c = self.http.post("/register", data={
            "full_name": "Rina Pembeli",
            "username_or_phone": "082222333344",
            "role": "customer",
            "password": "password123",
            "address": "Perum Griya Indah C4",
            "lat": "-6.215000",
            "lng": "106.848000",
        }, follow_redirects=False)
        self.assertEqual(r_c.status_code, 303)
        c_page = self.http.get("/customer")
        self.assertEqual(c_page.status_code, 200)
        self.assertIn("Warung Ayam Bu Sari", c_page.text)
        self.assertIn("Nasi Ayam Bakar Madu", c_page.text)

        co = self.http.post("/api/delivery/orders", json={
            "merchant_id": merchant["id"],
            "items": [{"menu_item_id": menu_id, "qty": 2}],
            "fulfillment_type": "DELIVERY",
            "payment_method": "COD",
            "delivery_notes": "Sambal pisah",
        })
        self.assertEqual(co.status_code, 200, co.text)
        order = co.json()["order"]
        self.assertEqual(order["subtotal_idr"], 44_000)
        self.assertEqual(order["delivery_fee_idr"], 5_000)  # ~1 km -> Rp5.000!
        self.assertEqual(order["total_idr"], 49_000)
        self.assertEqual(order["status"], "PENDING_MERCHANT")
        order_id = order["id"]
        pickup_pin = order["pickup_pin"]
        delivery_pin = order["delivery_pin"]

        # 3) Merchant buka halaman /merchant dengan order masuk aktif -> terima & masak order -> QR Barcode tampil!
        self.http.post("/logout", follow_redirects=False)
        self.http.post("/login", data={"handle": "081111222233", "password": "password123"}, follow_redirects=False)
        m_with_order = self.http.get("/merchant")
        self.assertEqual(m_with_order.status_code, 200)
        self.assertIn("Nasi Ayam Bakar Madu", m_with_order.text)
        acc = self.http.post(f"/merchant/delivery-orders/{order_id}/accept", follow_redirects=False)
        self.assertEqual(acc.status_code, 303)
        m_qr = self.http.get("/merchant")
        self.assertIn(f"/delivery-scan/pickup/{order_id}?pin={pickup_pin}", m_qr.text)

        # 4) Kurir daftar -> online -> ambil order dari Bursa -> Handshake 1 via QR Scan 1-Klik!
        self.http.post("/logout", follow_redirects=False)
        self.http.post("/register", data={
            "full_name": "Budi Kurir",
            "username_or_phone": "083333444455",
            "role": "courier",
            "password": "password123",
        }, follow_redirects=False)
        self.http.post("/api/courier/online", json={"is_online": True})
        bursa = self.http.get("/api/courier/bursa").json()
        self.assertEqual(len(bursa["bursa_orders"]), 1)
        self.assertEqual(bursa["bursa_orders"][0]["order_code"], order["order_code"])

        claim_resp = self.http.post(f"/courier/bursa/{order_id}/claim", follow_redirects=False)
        self.assertEqual(claim_resp.status_code, 303)

        # GET /delivery-scan/pickup harus render halaman konfirmasi aman (200) TANPA memutasi state;
        # mutasi hanya terjadi via POST /delivery-scan/pickup!
        pickup_page = self.http.get(
            f"/delivery-scan/pickup/{order_id}?pin={pickup_pin}",
            follow_redirects=False,
        )
        self.assertEqual(pickup_page.status_code, 200)
        self.assertIn("Konfirmasi Ambil Pesanan", pickup_page.text)
        pickup_resp = self.http.post(
            f"/delivery-scan/pickup/{order_id}",
            data={"pin": pickup_pin},
            follow_redirects=False,
        )
        self.assertEqual(pickup_resp.status_code, 303)
        c_qr = self.http.get("/courier?tab=antaran")
        self.assertEqual(c_qr.status_code, 200)
        self.assertIn(f"/delivery-scan/confirm/{order_id}?pin={delivery_pin}", c_qr.text)

        # 5) Customer konfirmasi terima makanan via QR Scan POST (Handshake 2 -> COMPLETED + $POD!)
        self.http.post("/logout", follow_redirects=False)
        self.http.post("/login", data={"handle": "082222333344", "password": "password123"}, follow_redirects=False)
        conf_page = self.http.get(f"/delivery-scan/confirm/{order_id}?pin={delivery_pin}")
        self.assertEqual(conf_page.status_code, 200)
        conf = self.http.post(f"/delivery-scan/confirm/{order_id}", data={"pin": delivery_pin})
        self.assertEqual(conf.status_code, 200, conf.text)
        self.assertIn("QR Handshake 2 sukses!", conf.text)
        orders_after = self.http.get("/api/customer/delivery-orders").json()["orders"]
        self.assertEqual(orders_after[0]["status"], "COMPLETED")
        self.assertIsNotNone(orders_after[0]["pod_order_id"])

        # Verifikasi 4-Way Split Makanan (Rp44.000 = 44 POD) + POD Ongkir Jarak 80/20 (Rp5.000 = 5 POD -> +4 Kurir, +1 Konsumen)
        c_user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "082222333344")
        k_user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "083333444455")
        c_sum = pod_service.user_token_summary(self.db, c_user["id"])
        k_sum = pod_service.user_token_summary(self.db, k_user["id"])
        m_sum = pod_service.user_token_summary(self.db, m_user["id"])
        # Makanan 44 POD -> Cust 22(+1 sisa=23), Cour 13, Merch 6, Proto 2
        # Ongkir 5 POD -> Cour +4 (17), Cust +1 (24)
        self.assertEqual(c_sum["tx_confirmed_total"], 24)
        self.assertEqual(k_sum["tx_confirmed_total"], 17)
        self.assertEqual(m_sum["tx_confirmed_total"], 6)
        self.assertTrue(pod_service.verify_chain(self.db)["valid"])

    def test_distance_fee_pod_80_20_cap_and_paper_page(self):
        # Contoh Mie Ayam Rp15.000 jarak 5 km (ongkir Rp10.000):
        # Food 15 POD -> Cust 9 (7 + 2 sisa pembulatan), Cour 4, Merch 2, Proto 0
        # Fee 10 POD -> Cour +8 (12), Cust +2 (11)
        s5 = pod_service.compute_split(15_000, pod_service.TX_DELIVERY, block_number=1, delivery_fee_idr=10_000)
        self.assertEqual(s5["courier"], 12)
        self.assertEqual(s5["customer"], 11)
        self.assertEqual(s5["merchant"], 2)
        self.assertEqual(s5["protocol"], 0)

        # Anti-tuyul Cap 10 km / Rp20.000: ongkir Rp100.000 tetap mentok di 20 POD (+16 Cour, +4 Cust)
        scap = pod_service.compute_split(15_000, pod_service.TX_DELIVERY, block_number=1, delivery_fee_idr=100_000)
        self.assertEqual(scap["courier"], 4 + 16)
        self.assertEqual(scap["customer"], 9 + 4)

        # Halaman publik /paper ramah awam + kalkulator simulasi
        paper = self.http.get("/paper")
        self.assertEqual(paper.status_code, 200)
        self.assertIn("Cara Kerja &amp; Bagi Hasil Adil PODPAY", paper.text)
        self.assertIn('id="kalkulator-pod"', paper.text)
        self.assertIn("80% Kurir", paper.text)

    def test_rupiah_wallet_safe_cancel_and_profile_security_for_all_3_roles(self):
        # 1) Daftar Merchant, Customer, Kurir
        self.http.post("/register", data={
            "full_name": "Warung Maju", "username_or_phone": "081111000011",
            "role": "merchant", "shop_name": "Warung Maju", "password": "password123",
            "address": "Jl. Mawar 1", "lat": "-6.2000", "lng": "106.8000",
        }, follow_redirects=False)
        self.http.post("/merchant/menu/add", data={"name": "Soto Ayam", "price_idr": "25000"}, follow_redirects=False)
        # Update profil + rekening DANA warung
        pr_m = self.http.post("/account/profile", data={
            "full_name": "Warung Maju Jaya", "whatsapp_number": "081111000011",
            "default_address": "Jl. Mawar 1", "payout_provider": "DANA",
            "payout_account": "081111000011", "payout_holder": "Ibu Maju",
        }, follow_redirects=False)
        self.assertEqual(pr_m.status_code, 303)
        m_page = self.http.get("/merchant?tab=saldo")
        self.assertIn("Dompet Rupiah Warung", m_page.text)
        self.assertIn("DANA · 081111000011", m_page.text)
        self.assertIn("Keamanan HP Hilang", m_page.text)

        m_user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "081111000011")
        merchant = pod_service.get_merchant_for_user(self.db, m_user["id"])
        menu_id = delivery_service.list_menu_items(self.db, merchant["id"])[0]["id"]

        # 2) Customer daftar -> buat order #1 -> BATALKAN saat PENDING_MERCHANT (BOLEH!)
        self.http.post("/logout", follow_redirects=False)
        self.http.post("/register", data={
            "full_name": "Andi Pembeli", "username_or_phone": "082222000022",
            "role": "customer", "password": "password123",
            "address": "Jl. Melati 5", "lat": "-6.2100", "lng": "106.8000",
        }, follow_redirects=False)
        o1 = self.http.post("/api/delivery/orders", json={
            "merchant_id": merchant["id"], "items": [{"menu_item_id": menu_id, "qty": 1}],
            "fulfillment_type": "DELIVERY", "payment_method": "COD",
        }).json()["order"]
        c_cancel1 = self.http.post(f"/customer/delivery-orders/{o1['id']}/cancel", follow_redirects=False)
        self.assertEqual(c_cancel1.status_code, 303)

        # Buat order #2 -> Merchant terima -> Customer coba cancel (HARUS DITOLAK 400!)
        o2 = self.http.post("/api/delivery/orders", json={
            "merchant_id": merchant["id"], "items": [{"menu_item_id": menu_id, "qty": 2}],
            "fulfillment_type": "DELIVERY", "payment_method": "COD",
        }).json()["order"]
        self.http.post("/logout", follow_redirects=False)
        self.http.post("/login", data={"handle": "081111000011", "password": "password123"}, follow_redirects=False)
        self.http.post(f"/merchant/delivery-orders/{o2['id']}/accept", follow_redirects=False)

        self.http.post("/logout", follow_redirects=False)
        self.http.post("/login", data={"handle": "082222000022", "password": "password123"}, follow_redirects=False)
        c_cancel2 = self.http.post(f"/customer/delivery-orders/{o2['id']}/cancel")
        self.assertEqual(c_cancel2.status_code, 400)

        # 3) Kurir daftar -> simpan GoPay -> klaim order #2 -> lepas balik ke Bursa (BOLEH sebelum pickup!)
        self.http.post("/logout", follow_redirects=False)
        self.http.post("/register", data={
            "full_name": "Dedi Kurir", "username_or_phone": "083333000033",
            "role": "courier", "password": "password123",
        }, follow_redirects=False)
        self.http.post("/account/profile", data={
            "full_name": "Dedi Kurir", "whatsapp_number": "083333000033",
            "payout_provider": "GoPay", "payout_account": "083333000033", "payout_holder": "Dedi",
        }, follow_redirects=False)
        self.http.post(f"/courier/bursa/{o2['id']}/claim", follow_redirects=False)

        # Saat order aktif di tangan kurir -> Dompet Rupiah menunjukkan Pending Rp5.000!
        k_user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "083333000033")
        k_wal_pend = delivery_service.get_rupiah_wallet_summary(self.db, user_id=k_user["id"], role="courier")
        self.assertEqual(k_wal_pend["pending_idr"], 5_000)
        self.assertEqual(k_wal_pend["completed_idr"], 0)

        # Lepas balik ke Bursa sebelum pickup -> berhasil!
        rel = self.http.post(f"/courier/delivery-orders/{o2['id']}/cancel", follow_redirects=False)
        self.assertEqual(rel.status_code, 303)
        self.assertEqual(len(self.http.get("/api/courier/bursa").json()["bursa_orders"]), 1)

        # Klaim lagi -> Pickup (Handshake 1) -> coba cancel setelah pickup (HARUS DITOLAK 400!)
        self.http.post(f"/courier/bursa/{o2['id']}/claim", follow_redirects=False)
        self.http.post(f"/courier/delivery-orders/{o2['id']}/pickup", data={"pickup_pin": o2["pickup_pin"]}, follow_redirects=False)
        rel_after = self.http.post(f"/courier/delivery-orders/{o2['id']}/cancel")
        self.assertEqual(rel_after.status_code, 400)

        # Tes ganti PIN/Password & buat ulang Kode Pemulihan HP Hilang di Profil Kurir
        pw_chg = self.http.post("/account/password", data={
            "current_password": "password123", "new_password": "passwordbaru99",
        }, follow_redirects=False)
        self.assertEqual(pw_chg.status_code, 303)
        self.assertIn("msg=pin_diubah", pw_chg.headers["location"])

        rec_reg = self.http.post("/account/recovery-code", data={
            "current_password": "passwordbaru99",
        }, follow_redirects=False)
        self.assertEqual(rec_reg.status_code, 303)
        k_page = self.http.get("/courier?tab=dompet")
        self.assertEqual(k_page.status_code, 200)
        self.assertIn("Dompet Rupiah Kurir", k_page.text)
        self.assertIn("GoPay · 083333000033", k_page.text)
        self.assertIn('id="recovery-code-banner"', k_page.text)

    def test_midtrans_qris_webhook_sha512_hide_unpaid_and_auto_refund(self):
        import hashlib
        from unittest.mock import patch
        from pod_core import midtrans_client

        # Setup Warung & Pembeli
        self.http.post("/register", data={
            "full_name": "Warung QRIS", "username_or_phone": "081199887766",
            "role": "merchant", "shop_name": "Warung QRIS", "password": "password123",
            "address": "Jl. Sudirman 1", "lat": "-6.2000", "lng": "106.8000",
        }, follow_redirects=False)
        self.http.post("/merchant/menu/add", data={"name": "Bakso Spesial", "price_idr": "20000"}, follow_redirects=False)
        m_user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "081199887766")
        merchant = pod_service.get_merchant_for_user(self.db, m_user["id"])
        menu_id = delivery_service.list_menu_items(self.db, merchant["id"])[0]["id"]

        self.http.post("/logout", follow_redirects=False)
        self.http.post("/register", data={
            "full_name": "Pembeli QRIS", "username_or_phone": "082299887766",
            "role": "customer", "password": "password123",
            "address": "Jl. Thamrin 2", "lat": "-6.2050", "lng": "106.8000",
        }, follow_redirects=False)

        fake_key = "SB-Mid-server-UNITTESTKEY"
        with patch.object(midtrans_client, "is_configured", return_value=True), \
             patch.object(midtrans_client, "get_midtrans_config", return_value={
                 "mode": "sandbox", "is_sandbox": True, "configured": True,
                 "server_key": fake_key, "client_key": "SB-Mid-client-TEST", "api_base": "https://api.sandbox.midtrans.com",
             }), \
             patch.object(midtrans_client, "charge_qris", return_value={
                 "ok": True, "provider": "MIDTRANS", "mode": "sandbox",
                 "transaction_id": "tx-mid-001", "qr_url": "https://api.sandbox.midtrans.com/v2/qris/tx-mid-001/qr-code",
                 "qr_string": "000201010212...", "transaction_status": "pending",
             }), \
             patch.object(midtrans_client, "refund_order", return_value={"ok": True, "refund_status": "refund"}) as mock_refund:

            # 1) Checkout QRIS -> status AWAITING_PAYMENT & TIDAK tampil di antrean warung sebelum lunas!
            co = self.http.post("/api/delivery/orders", json={
                "merchant_id": merchant["id"], "items": [{"menu_item_id": menu_id, "qty": 1}],
                "fulfillment_type": "PICKUP", "payment_method": "QRIS_DIRECT",
            })
            self.assertEqual(co.status_code, 200, co.text)
            order = co.json()["order"]
            self.assertEqual(order["payment_status"], "AWAITING_PAYMENT")
            self.assertEqual(len(delivery_service.list_merchant_delivery_orders(self.db, merchant["id"])), 0)

            # 2) Webhook palsu (signature salah) -> DITOLAK 403!
            bad_wh = self.http.post("/api/payment/midtrans/webhook", json={
                "order_id": order["order_code"], "status_code": "200",
                "gross_amount": "20000.00", "transaction_status": "settlement",
                "signature_key": "palsu123",
            })
            self.assertEqual(bad_wh.status_code, 403)

            # 3) Webhook asli (SHA-512 valid) -> PAID & order langsung muncul di antrean warung!
            sig = hashlib.sha512(f"{order['order_code']}20020000.00{fake_key}".encode()).hexdigest()
            good_wh = self.http.post("/api/payment/midtrans/webhook", json={
                "order_id": order["order_code"], "status_code": "200",
                "gross_amount": "20000.00", "transaction_status": "settlement",
                "transaction_id": "tx-mid-001", "signature_key": sig,
            })
            self.assertEqual(good_wh.status_code, 200)
            m_orders = delivery_service.list_merchant_delivery_orders(self.db, merchant["id"])
            self.assertEqual(len(m_orders), 1)
            self.assertEqual(m_orders[0]["payment_status"], "PAID")

            # 4) Warung tolak order (mis. stok habis) -> Refund otomatis ke Midtrans terpicu!
            self.http.post("/logout", follow_redirects=False)
            self.http.post("/login", data={"handle": "081199887766", "password": "password123"}, follow_redirects=False)
            rej = self.http.post(f"/merchant/delivery-orders/{order['id']}/reject", data={"reason": "Stok habis"}, follow_redirects=False)
            self.assertEqual(rej.status_code, 303)
            self.assertTrue(mock_refund.called)
            after_rej = delivery_service.list_merchant_delivery_orders(self.db, merchant["id"])[0]
            self.assertEqual(after_rej["payment_status"], "REFUNDED")
            self.assertEqual(after_rej["status"], "CANCELLED")

    def test_tahap1_hardening_and_qris_one_click_pod_claim(self):
        import hashlib
        from unittest.mock import patch
        from pod_core import midtrans_client

        # 1) Daftar Warung (lokasi tepat 0.0 km dari pembeli) & Pembeli
        self.http.post("/register", data={
            "full_name": "Warung 1-Klik", "username_or_phone": "081155550001",
            "role": "merchant", "shop_name": "Warung 1-Klik", "password": "password123",
            "address": "Jl. Merdeka 10", "lat": "-6.2000", "lng": "106.8000",
        }, follow_redirects=False)
        self.http.post("/merchant/menu/add", data={"name": "Nasi Rendang", "price_idr": "25.000"}, follow_redirects=False)
        m_user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "081155550001")
        merchant = pod_service.get_merchant_for_user(self.db, m_user["id"])
        menu_id = delivery_service.list_menu_items(self.db, merchant["id"])[0]["id"]

        # Cek sortir 0.0 km berada paling atas
        stores_0 = delivery_service.list_open_stores_with_menus(self.db, cust_lat=-6.2000, cust_lng=106.8000)
        self.assertEqual(stores_0[0]["id"], merchant["id"])
        self.assertEqual(stores_0[0]["distance_km"], 0.0)

        self.http.post("/logout", follow_redirects=False)
        self.http.post("/register", data={
            "full_name": "Pembeli 1-Klik", "username_or_phone": "082255550002",
            "role": "customer", "password": "password123",
            "address": "Jl. Merdeka 10", "lat": "-6.2000", "lng": "106.8000",
        }, follow_redirects=False)
        c_user = next(u for u in pod_service.list_users(self.db) if u["handle"] == "082255550002")

        fake_key = "SB-Mid-server-UNITTEST-1KLIK"
        with patch.object(midtrans_client, "is_configured", return_value=True), \
             patch.object(midtrans_client, "get_midtrans_config", return_value={
                 "mode": "sandbox", "is_sandbox": True, "configured": True,
                 "server_key": fake_key, "client_key": "SB-Mid-client-TEST",
                 "qris_acquirer": "gopay", "api_base": "https://api.sandbox.midtrans.com",
             }), \
             patch.object(midtrans_client, "charge_qris", return_value={
                 "ok": True, "provider": "MIDTRANS", "mode": "sandbox",
                 "transaction_id": "tx-1klik-999", "qr_url": "https://api.sandbox.midtrans.com/v2/qris/tx-1klik-999/qr-code",
                 "qr_string": "000201010212...", "transaction_status": "pending",
             }):

            # 2) Checkout QRIS -> AWAITING_PAYMENT; warung TIDAK boleh klik ready sebelum lunas!
            co = self.http.post("/api/delivery/orders", json={
                "merchant_id": merchant["id"], "items": [{"menu_item_id": menu_id, "qty": 1}],
                "fulfillment_type": "PICKUP", "payment_method": "QRIS_DIRECT",
            })
            self.assertEqual(co.status_code, 200, co.text)
            order = co.json()["order"]
            self.assertEqual(order["payment_status"], "AWAITING_PAYMENT")
            with self.assertRaises(pod_service.ValidationError):
                delivery_service.merchant_update_order_status(
                    self.db, merchant_id=merchant["id"], order_id=order["id"], action="ready"
                )

            # 3) Webhook dengan nominal salah (gross_amount mismatch) -> DITOLAK 403!
            bad_amt_sig = hashlib.sha512(f"{order['order_code']}2001000.00{fake_key}".encode()).hexdigest()
            bad_amt = self.http.post("/api/payment/midtrans/webhook", json={
                "order_id": order["order_code"], "status_code": "200",
                "gross_amount": "1000.00", "transaction_status": "settlement",
                "transaction_id": "tx-1klik-999", "signature_key": bad_amt_sig,
            })
            self.assertEqual(bad_amt.status_code, 403)

            # 4) Webhook valid -> PAID -> Warung klik Ready -> Barcode PODPAY disembunyikan di Warung!
            good_sig = hashlib.sha512(f"{order['order_code']}20025000.00{fake_key}".encode()).hexdigest()
            good_wh = self.http.post("/api/payment/midtrans/webhook", json={
                "order_id": order["order_code"], "status_code": "200",
                "gross_amount": "25000.00", "transaction_status": "settlement",
                "transaction_id": "tx-1klik-999", "signature_key": good_sig,
            })
            self.assertEqual(good_wh.status_code, 200)

            delivery_service.merchant_update_order_status(
                self.db, merchant_id=merchant["id"], order_id=order["id"], action="ready"
            )

            # 5) Pembeli klik 1× "Pesanan Diterima & Cairkan $POD" TANPA delivery_pin (QRIS 1-Klik)!
            c_page = self.http.get("/customer?tab=pesanan")
            self.assertIn("Pesanan Diterima &amp; Cairkan", c_page.text)
            conf = self.http.post(
                f"/customer/delivery-orders/{order['id']}/confirm",
                data={"delivery_pin": ""},
            )
            self.assertEqual(conf.status_code, 200, conf.text)
            self.assertIn("selesai!", conf.text)

            # Cek $POD langsung cair & double-click kedua ditolak (anti double-mint)!
            c_sum = pod_service.user_token_summary(self.db, c_user["id"])
            self.assertGreater(c_sum["tx_confirmed_total"], 0)
            dup_conf = self.http.post(
                f"/customer/delivery-orders/{order['id']}/confirm",
                data={"delivery_pin": ""},
            )
            self.assertEqual(dup_conf.status_code, 400)

            # 6) Keamanan P0: /api/explorer tidak bocorkan pickup_pin / claim_code, /api/users tidak bocorkan PII!
            exp = self.http.get("/api/explorer").json()["blocks"]
            self.assertTrue(len(exp) >= 1)
            for b in exp:
                self.assertNotIn("pickup_pin", b)
                for cl in b.get("claims", []):
                    self.assertNotIn("claim_code", cl)
            pub_users = self.http.get("/api/users").json()["users"]
            for pu in pub_users:
                self.assertNotIn("whatsapp_number", pu)
                self.assertNotIn("default_address", pu)
                self.assertNotIn("payout_account", pu)
                self.assertNotIn("wallet_devnet", pu)

            # 7) Keamanan HP Hilang: session_version mencabut cookie sesi lama setelah ganti password!
            old_cookie = self.http.cookies.get("podpay_session")
            self.assertIsNotNone(old_cookie)
            chg = self.http.post("/account/password", data={
                "current_password": "password123", "new_password": "passwordbaru123",
            }, follow_redirects=False)
            self.assertEqual(chg.status_code, 303)
            # Cookie baru tetap valid
            self.assertEqual(self.http.get("/api/me").status_code, 200)
            # Cookie lama (HP hilang) harus ditolak 401!
            stolen = TestClient(self.http.app)
            stolen.cookies.set("podpay_session", old_cookie)
            self.assertEqual(stolen.get("/api/me").status_code, 401)


if __name__ == "__main__":
    unittest.main()
