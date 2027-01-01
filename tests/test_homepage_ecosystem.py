"""Test halaman depan: ticker $POD/halving, PODPAY Bulletin, live feed (tanpa jaringan).

Jalankan dari root proyek:  python -m unittest discover -s tests -v
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from pod_core import pod_service  # noqa: E402
from pod_core.database import init_db  # noqa: E402
from pod_core.pod_service import POD_REFERENCE_IDR, halving_status  # noqa: E402
from pod_core.solana_client import SolanaProofClient  # noqa: E402


class FakeSolanaClient:
    def record_pod_memo(self, **kwargs):
        return {"tx_sig": "FakeSigHOME", "mode": "simulated", "memo": "fake"}


class HomeBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_home.db"
        init_db(self.db)
        self.fake = FakeSolanaClient()

    def sari(self):
        return next(u for u in pod_service.list_users(self.db) if u["handle"] == "sari")

    def confirmed_order(self, order_id="GF-HOME-1", amount=50_000, pin="4821"):
        result = pod_service.create_pod(
            self.db, merchant_id=1, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id=order_id, pickup_pin=pin, amount_idr=amount,
            solana_client=self.fake,
        )
        pod_service.confirm_claim(
            self.db, result["customer_claim"]["claim_code"],
            user_id=self.sari()["id"], confirmation_pin=pin,
            solana_client=self.fake,
        )
        return result


class TestHalvingStatus(unittest.TestCase):
    def test_reference_value(self):
        self.assertEqual(POD_REFERENCE_IDR, 1_000)

    def test_era_progression(self):
        cases = [
            # latest_block, era, rate, into_era, remaining, next_halving
            (0, 1, 100, 0, 100, 101),
            (1, 1, 100, 1, 99, 101),
            (99, 1, 100, 99, 1, 101),
            (100, 2, 50, 0, 100, 201),
            (150, 2, 50, 50, 50, 201),
            (200, 3, 25, 0, 100, 301),
        ]
        for latest, era, rate, into, remaining, nxt in cases:
            status = halving_status(latest)
            self.assertEqual(status["era"], era, latest)
            self.assertEqual(status["mint_rate_percent"], rate, latest)
            self.assertEqual(status["blocks_into_era"], into, latest)
            self.assertEqual(status["blocks_remaining"], remaining, latest)
            self.assertEqual(status["next_halving_at_block"], nxt, latest)

    def test_progress_percent(self):
        self.assertEqual(halving_status(0)["progress_percent"], 0.0)
        self.assertEqual(halving_status(50)["progress_percent"], 50.0)
        self.assertEqual(halving_status(100)["progress_percent"], 0.0)


class TestAnnouncementsAndFeedService(HomeBase):
    def test_three_seed_announcements_with_pinned_first(self):
        announcements = pod_service.list_announcements(self.db, limit=10)
        self.assertEqual(len(announcements), 3)
        titles = [a["title"] for a in announcements]
        self.assertIn("Program Mitra UMKM Gratis — Kuota Harian & Level Mitra Tanpa Deposit", titles)
        self.assertIn("Panduan Klaim Bonus Pengantaran Kurir", titles)
        self.assertIn("Cara Kerja 2-Step Handshake", titles)
        # Pengumuman ter-pin (handshake) tampil paling atas.
        self.assertEqual(announcements[0]["is_pinned"], 1)
        self.assertIn("Handshake", announcements[0]["title"])
        for ann in announcements:
            self.assertTrue(ann["body"].strip())
            self.assertTrue(ann["category"].strip())

    def test_announcement_seed_idempotent(self):
        init_db(self.db)
        init_db(self.db)
        self.assertEqual(len(pod_service.list_announcements(self.db, limit=10)), 3)

    def test_merchant_active_count(self):
        self.assertEqual(pod_service.count_active_merchants(self.db), 1)  # demo

    def test_live_feed_only_confirmed_newest_first_with_totals(self):
        first = self.confirmed_order("GF-HOME-1")
        second = self.confirmed_order("GF-HOME-2", amount=20_000, pin="7777")
        # Blok AWAITING tidak boleh muncul di feed.
        pod_service.create_pod(
            self.db, merchant_id=1, tx_mode="DELIVERY_APP", platform="GrabFood",
            order_id="G-HOME-AWAIT", pickup_pin="1111", amount_idr=30_000,
            solana_client=self.fake,
        )

        feed = pod_service.list_live_feed(self.db, limit=5)
        self.assertEqual(len(feed), 2)
        self.assertEqual(feed[0]["order_id"], "GF-HOME-2")  # terbaru dulu
        self.assertEqual(feed[0]["block_number"], second["order"]["block_number"])
        self.assertEqual(feed[0]["nama_toko"], "Toko Demo PODPAY")
        self.assertEqual(feed[0]["tx_mode"], "DELIVERY_APP")
        self.assertEqual(feed[0]["total_pod_distributed"], 20)  # split 20rb = 20 POD
        self.assertEqual(feed[1]["total_pod_distributed"], 50)
        self.assertEqual(feed[1]["order_id"], "GF-HOME-1")
        for block in feed:
            self.assertEqual(block["handshake_status"], "CONFIRMED_MINTED")
            self.assertTrue(block["solscan_url"].endswith("?cluster=devnet"))


class TestHomepageWeb(HomeBase):
    def setUp(self):
        super().setUp()
        kp = Path(self._tmp.name) / "devnet_keypair.json"
        solana = SolanaProofClient(keypair_path=kp, mode="offline")
        self.http = TestClient(create_app(db_path=self.db, solana_client=solana,
                                          session_secret="test-secret"))

    def test_ticker_and_bulletin_on_homepage(self):
        page = self.http.get("/")
        self.assertEqual(page.status_code, 200)
        # Ticker nilai acuan + era halving + merchant aktif + validitas chain
        self.assertIn('id="ticker"', page.text)
        self.assertIn("1 POD = Rp1.000", page.text)
        self.assertIn("Era 1", page.text)
        self.assertIn("100% Mint Rate", page.text)
        self.assertIn("Merchant Aktif", page.text)
        self.assertIn("VALID", page.text)
        # Bulletin: 3 pengumuman awal
        self.assertIn('id="bulletin"', page.text)
        self.assertIn("PODPAY Bulletin", page.text)
        self.assertIn("Program Mitra UMKM Gratis — Kuota Harian &amp; Level Mitra Tanpa Deposit", page.text)
        self.assertIn("Panduan Klaim Bonus Pengantaran Kurir", page.text)
        self.assertIn("Cara Kerja 2-Step Handshake", page.text)
        # Live feed kosong secara jujur sebelum ada transaksi terkonfirmasi.
        self.assertIn('id="live-feed"', page.text)
        self.assertIn("Belum ada pengiriman terkonfirmasi", page.text)

    def test_live_feed_after_confirmation(self):
        self.confirmed_order("GF-HOME-WEB")
        page = self.http.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="live-feed"', page.text)
        self.assertIn("#1", page.text)
        self.assertIn("Toko Demo PODPAY", page.text)
        self.assertIn("DELIVERY_APP", page.text)
        self.assertIn("50 POD", page.text)  # total POD blok Rp50.000
        self.assertIn('href="/explorer"', page.text)
        self.assertNotIn("Belum ada pengiriman terkonfirmasi", page.text)
        # Ticker ikut bergerak: 1 blok terverifikasi.
        self.assertIn("1 blok terverifikasi", page.text)

    def test_homepage_public_without_login(self):
        resp = self.http.get("/", follow_redirects=False)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.http.get("/explorer").status_code, 200)


if __name__ == "__main__":
    unittest.main()
