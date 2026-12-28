"""Test Program Referral Anti-Inflasi (2% Protocol-Funded) PODPAY.

Cakupan:
- pendaftaran dengan referral_code (handle) + prefill /?ref=
- penolakan self-referral dan kode referral tidak valid
- 0 token saat daftar (anti-inflasi)
- pencairan 2% bonus referral dari porsi Kas Protokol saat CONFIRMED_MINTED
  tanpa menambah total suplai mint
- tampilan saldo total + referral di /merchant, /courier, /customer

Jalankan: python -m unittest discover -s tests -v
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from pod_core import pod_service  # noqa: E402
from pod_core.database import connect, init_db  # noqa: E402
from pod_core.solana_client import SolanaProofClient  # noqa: E402


class FakeSolanaClient:
    def record_pod_memo(self, **kwargs):
        return {"tx_sig": "FakeSigREF", "mode": "simulated", "memo": "fake"}


def _order(conn, order_id: int):
    return dict(conn.execute("SELECT * FROM pod_orders WHERE id=?", (int(order_id),)).fetchone())


def _claims(conn, order_id: int):
    rows = conn.execute(
        "SELECT role, token_amount, user_id, status, claimed_at FROM claims WHERE pod_order_id=? ORDER BY role",
        (int(order_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def _sum_claims(conn, order_id: int) -> int:
    return int(conn.execute("SELECT COALESCE(SUM(token_amount),0) FROM claims WHERE pod_order_id=?",
                            (int(order_id),)).fetchone()[0])


class ReferralBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "test_referrals.db"
        init_db(self.db)
        self.fake = FakeSolanaClient()

    def demo(self, handle):
        return next(u for u in pod_service.list_users(self.db) if u["handle"] == handle)

    def register(self, name, handle, role, shop_name=None, referral_code=None):
        return pod_service.register_user(
            self.db, full_name=name, username_or_phone=handle, role=role,
            shop_name=shop_name, referral_code=referral_code, password='pass123456')

    def make_delivery(self, *, order_id="GF-REF-1", amount=50_000, pin="1234"):
        # 50000 => 50 POD; 2% = 1 POD (integer). Delivery split 50/30/15/5 => 25/15/7/3.
        return pod_service.create_pod(
            self.db, merchant_id=1, tx_mode="DELIVERY_APP", platform="GoFood",
            order_id=order_id, pickup_pin=pin, amount_idr=amount,
            solana_client=self.fake,
        )

    def confirm_customer(self, customer_claim_code, user_id, pin):
        return pod_service.confirm_claim(
            self.db, customer_claim_code, user_id=user_id, confirmation_pin=pin,
            solana_client=self.fake,
        )


class TestRegistrationReferral(ReferralBase):
    def test_register_with_referral_code_sets_referrer(self):
        referrer = self.demo("tokodemo")
        out = self.register("Dina Baru", "dina_baru", "customer", referral_code="@tokodemo")
        user = out["user"]
        self.assertEqual(user["referred_by_user_id"], referrer["id"])
        # 0 token saat daftar
        summary = pod_service.user_token_summary(self.db, user["id"])
        self.assertEqual(summary["grand_total_minted"], 0)
        self.assertEqual(summary["tx_confirmed_total"], 0)
        self.assertEqual(summary["referral_bonus_total"], 0)
        self.assertEqual(summary["pending_total"], 0)

    def test_register_without_referral_has_null_referrer(self):
        out = self.register("Tanpa Ref", "tanpa_ref", "customer")
        self.assertIsNone(out["user"]["referred_by_user_id"])

    def test_self_referral_rejected(self):
        with self.assertRaises(pod_service.ValidationError) as ctx:
            self.register("Self Ref", "selfref", "customer", referral_code="@selfref")
        self.assertIn("self-referral", str(ctx.exception).lower())

    def test_invalid_referral_code_rejected(self):
        with self.assertRaises(pod_service.ValidationError) as ctx:
            self.register("Bad Ref", "badref", "customer", referral_code="@tidak_ada")
        self.assertIn("tidak ditemukan", str(ctx.exception).lower())

    def test_referral_code_accepts_plain_handle(self):
        referrer = self.demo("kurir_andi")
        out = self.register("Pakai Handle", "pakaihandle", "customer", referral_code="kurir_andi")
        self.assertEqual(out["user"]["referred_by_user_id"], referrer["id"])


class TestReferralRewardAntiInflation(ReferralBase):
    def test_confirm_mints_2_percent_from_protocol_without_inflation(self):
        referrer = self.demo("tokodemo")  # merchant demo sebagai pengajak
        referred = self.register("Dina Buyer", "dina_buyer", "customer",
                                 referral_code="@tokodemo")["user"]
        # Pastikan 0 POD saat daftar.
        self.assertEqual(pod_service.user_token_summary(self.db, referred["id"])["grand_total_minted"], 0)

        created = self.make_delivery(order_id="GF-REF-OK-1", amount=50_000, pin="1111")
        order_id = created["order"]["id"]
        conn = connect(self.db)
        try:
            before_total = _sum_claims(conn, order_id)
            before_protocol = [c for c in _claims(conn, order_id) if c["role"] == "protocol"][0]["token_amount"]
        finally:
            conn.close()

        # total mint 50 POD; protocol 5% = 2 POD (karena 50*5//100=2, allocated = 25+15+7+2=49, remainder +1 ke customer => customer 26, courier 15, merchant 7, protocol 2)
        total_mint = pod_service.mint_total(50_000, 1)
        self.assertEqual(total_mint, 50)
        expected_bonus = pod_service.compute_referral_bonus(total_mint)  # 1
        self.assertEqual(expected_bonus, 1)
        self.assertEqual(before_total, total_mint)

        outcome = self.confirm_customer(created["customer_claim"]["claim_code"], referred["id"], "1111")
        self.assertTrue(outcome["minted"])
        self.assertIsNotNone(outcome["referral_reward"])
        self.assertEqual(outcome["referral_reward"]["referrer_user_id"], referrer["id"])
        self.assertEqual(outcome["referral_reward"]["referred_user_id"], referred["id"])
        self.assertEqual(outcome["referral_reward"]["token_amount"], expected_bonus)

        conn = connect(self.db)
        try:
            after_total_claims = _sum_claims(conn, order_id)
            after_protocol = [c for c in _claims(conn, order_id) if c["role"] == "protocol"][0]["token_amount"]
            rewards = conn.execute("SELECT * FROM referral_rewards WHERE order_id=?", (order_id,)).fetchall()
        finally:
            conn.close()

        # Anti-inflasi: total claims turun sebesar bonus, tapi bonus tercatat di referral_rewards.
        # Jadi total suplai ter-mint keseluruhan = claims + referral = sama.
        self.assertEqual(after_protocol, before_protocol - expected_bonus)
        self.assertEqual(len(rewards), 1)
        reward = dict(rewards[0])
        self.assertEqual(reward["token_amount"], expected_bonus)
        self.assertEqual(reward["status"], "LOCKED")
        self.assertEqual(after_total_claims + reward["token_amount"], before_total)
        self.assertEqual(after_total_claims + reward["token_amount"], total_mint)

        # Ringkasan saldo referrer menampilkan bonus referral.
        ref_summary = pod_service.user_token_summary(self.db, referrer["id"])
        self.assertEqual(ref_summary["referral_bonus_total"], expected_bonus)
        self.assertEqual(ref_summary["referral_invited_count"], 1)
        # Total ter-mint = tx + referral
        self.assertEqual(ref_summary["grand_total_minted"],
                         ref_summary["tx_confirmed_total"] + ref_summary["referral_bonus_total"])

    def test_no_referral_when_user_has_no_referrer(self):
        # Sari demo tidak punya referrer
        sari = self.demo("sari")
        created = self.make_delivery(order_id="GF-NOREF-1", amount=50_000, pin="2222")
        outcome = self.confirm_customer(created["customer_claim"]["claim_code"], sari["id"], "2222")
        self.assertTrue(outcome["minted"])
        self.assertIsNone(outcome["referral_reward"])
        conn = connect(self.db)
        try:
            count = conn.execute("SELECT COUNT(*) FROM referral_rewards").fetchone()[0]
            # total claims tetap = total mint
            self.assertEqual(_sum_claims(conn, created["order"]["id"]), pod_service.mint_total(50_000, 1))
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_walkin_split_uses_protocol_cut_10_percent_case(self):
        # Walk-in: protokol 10%. amount 50000 => 50 POD, split 65/25/10 => 32(+1 rem)=33/12/5, bonus 2% total=1 => protocol 5-1=4
        referrer = self.demo("kurir_andi")
        referred = self.register("Walkin Buyer", "walkin_buyer", "customer",
                                 referral_code="@kurir_andi")["user"]
        created = pod_service.create_pod(
            self.db, merchant_id=1, tx_mode="DIRECT_WALKIN", platform=None,
            order_id=None, pickup_pin=None, amount_idr=50_000,
            solana_client=self.fake,
        )
        order_id = created["order"]["id"]
        total_mint = pod_service.mint_total(50_000, 1)
        conn = connect(self.db)
        try:
            before = {c["role"]: c["token_amount"] for c in _claims(conn, order_id)}
            before_total = _sum_claims(conn, order_id)
        finally:
            conn.close()
        self.assertEqual(before_total, total_mint)
        self.assertEqual(before["protocol"], 5)  # 10% of 50

        outcome = self.confirm_customer(created["customer_claim"]["claim_code"], referred["id"],
                                        created["order"]["pickup_pin"])
        self.assertTrue(outcome["minted"])
        self.assertEqual(outcome["referral_reward"]["token_amount"], 1)

        conn = connect(self.db)
        try:
            after = {c["role"]: c["token_amount"] for c in _claims(conn, order_id)}
            after_total = _sum_claims(conn, order_id)
            reward = dict(conn.execute("SELECT * FROM referral_rewards WHERE order_id=?", (order_id,)).fetchone())
        finally:
            conn.close()
        self.assertEqual(after["protocol"], 4)  # 10% porsi protokol dipotong 2% total => 8% efektif
        self.assertEqual(after["customer"], before["customer"])  # customer tidak berubah
        self.assertEqual(after["merchant"], before["merchant"])
        self.assertEqual(after_total + reward["token_amount"], total_mint)

    def test_no_double_reward_same_order(self):
        referrer = self.demo("tokodemo")
        referred = self.register("Dina2", "dina2", "customer", referral_code="@tokodemo")["user"]
        created = self.make_delivery(order_id="GF-REF-NODUP-1", amount=50_000, pin="3333")
        self.confirm_customer(created["customer_claim"]["claim_code"], referred["id"], "3333")
        # simulasi guard (fungsi internal) tidak membuat duplikat
        conn = connect(self.db)
        try:
            row = conn.execute("SELECT * FROM pod_orders WHERE id=?", (created["order"]["id"],)).fetchone()
            before = conn.execute("SELECT COUNT(*) FROM referral_rewards").fetchone()[0]
            pod_service._apply_referral_reward_on_mint(conn, order_row=row,
                                                       confirming_user_id=referred["id"],
                                                       now_iso="2026-01-01T00:00:00+00:00")
            after = conn.execute("SELECT COUNT(*) FROM referral_rewards").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(before, after)


class TestReferralUI(ReferralBase):
    def setUp(self):
        super().setUp()
        kp = Path(self._tmp.name) / "devnet_keypair.json"
        solana = SolanaProofClient(keypair_path=kp, mode="offline")
        self.http = TestClient(create_app(db_path=self.db, solana_client=solana,
                                          session_secret="test-secret"))

    def login(self, handle):
        user = next(u for u in pod_service.list_users(self.db) if u["handle"] == handle)
        resp = self.http.post("/login", data={"user_id": str(user["id"])}, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        return user

    def test_home_ref_prefills_registration(self):
        page = self.http.get("/?ref=@tokodemo")
        self.assertEqual(page.status_code, 200)
        self.assertIn('name="referral_code"', page.text)
        self.assertIn('@tokodemo', page.text)
        # tab daftar aktif
        self.assertIn('data-tab-panel="daftar"', page.text)

    def test_register_form_with_referral_code(self):
        resp = self.http.post("/register", data={
            "full_name": "Form Ref",
            "username_or_phone": "formref1",
            "role": "customer",
            "shop_name": "",
            "referral_code": "@tokodemo",
            "password": "pass123456",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        user = pod_service.get_user_by_handle(self.db, "formref1")
        referrer = self.demo("tokodemo")
        self.assertEqual(user["referred_by_user_id"], referrer["id"])

    def test_workspaces_show_balance_breakdown_and_referral_card(self):
        # siapkan bonus referral untuk tokodemo (referrer) agar angka tampil
        referred = self.register("Buyer X", "buyerx", "customer", referral_code="@tokodemo")["user"]
        created = self.make_delivery(order_id="GF-UI-1", amount=50_000, pin="4444")
        self.confirm_customer(created["customer_claim"]["claim_code"], referred["id"], "4444")

        # merchant
        self.login("tokodemo")
        m = self.http.get("/merchant")
        self.assertEqual(m.status_code, 200)
        self.assertIn("POD dari Transaksi", m.text)
        self.assertIn("POD Bonus Referral", m.text)
        self.assertIn("Total POD Ter-mint", m.text)
        self.assertIn("Menunggu Handshake", m.text)
        self.assertIn("Program Referral Ekosistem", m.text)
        self.assertIn("https://podpay.id/?ref=@tokodemo", m.text)
        self.assertIn("Salin", m.text)
        self.assertIn("Mitra/Pengguna Diajak", m.text)

        # courier
        self.login("kurir_andi")
        c = self.http.get("/courier")
        self.assertEqual(c.status_code, 200)
        self.assertIn("POD dari Transaksi", c.text)
        self.assertIn("POD Bonus Referral", c.text)
        self.assertIn("Total POD Ter-mint", c.text)
        self.assertIn("Menunggu Handshake", c.text)
        self.assertIn("Program Referral Ekosistem", c.text)
        self.assertIn("https://podpay.id/?ref=@kurir_andi", c.text)

        # customer
        self.login("sari")
        cu = self.http.get("/customer")
        self.assertEqual(cu.status_code, 200)
        self.assertIn("POD dari Transaksi", cu.text)
        self.assertIn("POD Bonus Referral", cu.text)
        self.assertIn("Total POD Ter-mint", cu.text)
        self.assertIn("Menunggu Handshake", cu.text)
        self.assertIn("Program Referral Ekosistem", cu.text)
        self.assertIn("https://podpay.id/?ref=@sari", cu.text)


if __name__ == "__main__":
    unittest.main()
