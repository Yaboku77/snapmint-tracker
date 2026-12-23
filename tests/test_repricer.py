import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import db
from emis_client import (
    EmisClient,
    compute_next_cost_price,
    format_price_value,
    normalize_sku_key,
    parse_product_list_html,
)
from import_links import read_catalog_csv
from scraper import is_target_seller, parse_snapmint_html
from web_server import (
    DashboardWebServer,
    SESSION_COOKIE_NAME,
    create_browser_session_token,
    verify_browser_session_token,
    verify_telegram_init_data,
)

SAMPLE_EMIS_HTML = """
<html>
<head><meta name="csrf-token" content="meta-csrf-123"></head>
<body>
  <table id="datatable_products">
    <thead>
      <tr>
        <th>Type</th>
        <th>Product Name</th>
        <th>Category Name</th>
        <th>Brand Name</th>
        <th>SKU</th>
        <th>MRP</th>
        <th>Selling Price</th>
        <th>Your Cost Price</th>
        <th>Buybox Cost Price/Transfer Price</th>
        <th>Quantity</th>
        <th>Packaging Dimension(cm)</th>
        <th>Packaging Weight(kg)</th>
        <th>Stock Status</th>
        <th>HSN_Code</th>
        <th>Gst %</th>
        <th>Action</th>
        <th></th>
      </tr>
    </thead>
    <tbody>
      <tr>
        <td></td>
        <td><a href="https://snapmint.com/p/vivo-v80-fe-mist-green-128-gb-smart-phones-on-emi">Vivo V80 FE (Mist Green, 8 GB RAM, 128 GB)</a></td>
        <td>Smart Phones</td>
        <td>Vivo</td>
        <td>VV80FE8128MG</td>
        <td>94999.0</td>
        <td>52999.0</td>
        <td>49200.0</td>
        <td>NA</td>
        <td>5</td>
        <td></td>
        <td></td>
        <td>In stock</td>
        <td>8517</td>
        <td>0.18</td>
        <td><a href="#updateQuantityModal" data-sku="VV80FE8128MG" data-quantity="5">Update Quantity</a></td>
        <td><a href="#updatePriceModal" data-toggle="modal" data-sku="VV80FE8128MG" data-type="product_master_merchant" data-mrp="94999.0" data-price="52999" data-cost-price="49200">Update Price</a></td>
      </tr>
      <tr>
        <td></td>
        <td><a href="https://snapmint.com/p/motorola-edge-60-fusion-5g">MOTOROLA Edge 60 Fusion 5G</a></td>
        <td>Smart Phones</td>
        <td>Motorola</td>
        <td>MOED60F12256P</td>
        <td>37999.0</td>
        <td>29999.0</td>
        <td>28000.0</td>
        <td>NA</td>
        <td>0</td>
        <td>17 x 9 x 7</td>
        <td>0.45</td>
        <td>Out Of Stock</td>
        <td>85171300</td>
        <td>0.18</td>
        <td><a href="#updateQuantityModal" data-sku="MOED60F12256P" data-quantity="0">Update Quantity</a></td>
        <td><a href="#updatePriceModal" data-toggle="modal" data-sku="MOED60F12256P" data-type="product_master_merchant" data-mrp="37999.0" data-price="29999" data-cost-price="28000">Update Price</a></td>
      </tr>
    </tbody>
  </table>
  <form id="priceUpdateForm" action="/merchants/update_price" method="post" enctype="multipart/form-data">
    <input type="hidden" name="utf8" value="✓">
    <input type="hidden" name="authenticity_token" value="form-csrf-token-xyz==">
  </form>
</body>
</html>
"""

SAMPLE_PDP_HTML = """
<html>
<body>
  <h1>Vivo V80 FE (Mist Green, 8 GB RAM, 128 GB)</h1>
  <div>₹52,999</div>
  <div class="flex items-center">
    <span>Sold By :</span>
    <button type="button">
      <div><span>Balaji Infocom</span><span><svg></svg></span></div>
    </button>
  </div>
</body>
</html>
"""


class RepricerLogicTests(unittest.TestCase):
    def test_format_price_value(self):
        self.assertEqual(format_price_value(49200.0), "49200")
        self.assertEqual(format_price_value(49200.50), "49200.5")
        self.assertEqual(format_price_value(49200.75), "49200.75")

    def test_compute_next_cost_price(self):
        self.assertEqual(compute_next_cost_price(49200, 48000, 100), 49100)
        # Clamp cleanly to minimum floor
        self.assertEqual(compute_next_cost_price(48050, 48000, 100), 48000)
        # Stop at or below floor
        self.assertIsNone(compute_next_cost_price(48000, 48000, 100))
        self.assertIsNone(compute_next_cost_price(47900, 48000, 100))
        # Reject invalid inputs
        self.assertIsNone(compute_next_cost_price(49000, 48000, 0))
        self.assertIsNone(compute_next_cost_price(0, 48000, 100))

    def test_parse_in_stock_product(self):
        prod, err = parse_product_list_html(SAMPLE_EMIS_HTML, "vv80fe8128mg", "Electronics")
        self.assertIsNone(err)
        self.assertIsNotNone(prod)
        self.assertEqual(prod.sku, "VV80FE8128MG")
        self.assertEqual(prod.cost_price, 49200.0)
        self.assertEqual(prod.mrp_raw, "94999.0")
        self.assertEqual(prod.selling_price_raw, "52999")
        self.assertEqual(prod.quantity, 5)
        self.assertTrue(prod.is_in_stock)
        self.assertEqual(prod.csrf_token, "form-csrf-token-xyz==")
        self.assertIn("snapmint.com/p/vivo-v80-fe", prod.snapmint_url)

    def test_parse_out_of_stock_product(self):
        prod, err = parse_product_list_html(SAMPLE_EMIS_HTML, "MOED60F12256P", "Electronics")
        self.assertIsNone(err)
        self.assertIsNotNone(prod)
        self.assertEqual(prod.quantity, 0)
        self.assertEqual(prod.stock_status, "Out Of Stock")
        self.assertFalse(prod.is_in_stock)

    def test_parse_missing_sku(self):
        prod, err = parse_product_list_html(SAMPLE_EMIS_HTML, "VV80FE", "Electronics")
        # Substring must NOT match exact SKU
        self.assertIsNone(prod)
        self.assertIn("not found", err.lower())

    def test_parse_ambiguous_sku_rejected(self):
        dup = SAMPLE_EMIS_HTML.replace("MOED60F12256P", "VV80FE8128MG")
        prod, err = parse_product_list_html(dup, "VV80FE8128MG", "Electronics")
        self.assertIsNone(prod)
        self.assertIn("ambiguous", err.lower())

    def test_parse_snapmint_pdp(self):
        parsed = parse_snapmint_html(SAMPLE_PDP_HTML, "https://snapmint.com/p/vivo-v80-fe-mist-green-128-gb-smart-phones-on-emi")
        self.assertEqual(parsed["seller"], "Balaji Infocom")
        self.assertEqual(parsed["price"], "₹52,999")
        self.assertFalse(is_target_seller(parsed["seller"]))
        self.assertTrue(is_target_seller("Wexpo Technologies"))

    def test_special_char_sku_matching(self):
        special_sku = "realme 16 Pro+ 5G (Master Gold, 256 GB)(8 GB RAM)"
        self.assertEqual(
            normalize_sku_key("realme 16 Pro+ 5G (Master Gold, 256 GB)\xa0(8 GB RAM)"),
            normalize_sku_key(special_sku),
        )
        html_special = SAMPLE_EMIS_HTML.replace("VV80FE8128MG", special_sku)
        prod, err = parse_product_list_html(html_special, special_sku, "Electronics")
        self.assertIsNone(err)
        self.assertIsNotNone(prod)
        self.assertEqual(prod.sku, special_sku)

    def test_links_catalog_csv_contents(self):
        csv_path = Path(__file__).resolve().parent.parent / "links_catalog.csv"
        if not csv_path.exists():
            self.skipTest("links_catalog.csv not present")
        items = read_catalog_csv(csv_path)
        self.assertEqual(len(items), 102)
        in_stock = sum(1 for x in items if x["stock_status"].lower() == "in stock")
        oos = sum(1 for x in items if x["stock_status"].lower() == "out of stock")
        self.assertEqual(in_stock, 74)
        self.assertEqual(oos, 28)

    def test_authorized_users_db_lifecycle(self):
        old_db = db.DB_FILE
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        try:
            db.DB_FILE = tmp.name
            db.init_db()
            self.assertFalse(db.is_user_authorized_in_db(999999))
            self.assertTrue(db.authorize_user(999999, label="Tester", added_by=842060047))
            self.assertTrue(db.is_user_authorized_in_db(999999))
            self.assertFalse(db.authorize_user(999999, label="Tester Renamed", added_by=842060047))
            users = db.get_authorized_users()
            self.assertEqual(len(users), 1)
            self.assertEqual(users[0]["label"], "Tester Renamed")
            self.assertTrue(db.revoke_user(999999))
            self.assertFalse(db.is_user_authorized_in_db(999999))
        finally:
            db.DB_FILE = old_db
            os.unlink(tmp.name)

    def test_reprice_runs_db_lifecycle(self):
        old_db = db.DB_FILE
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        try:
            db.DB_FILE = tmp.name
            db.init_db()
            run_id = db.create_run_record(
                source="web",
                kind="reprice",
                chat_id=5267118553,
                monitor_id=1,
                sku="VV80FE8256CR",
                mode="loop",
                dry_run=True,
                max_steps=5,
                progress_total=5,
                start_cost=55150,
                current_cost=55150,
                min_cost=47600,
                step_amount=100,
            )
            self.assertGreater(run_id, 0)
            self.assertEqual(len(db.get_active_run_records(5267118553)), 1)
            self.assertFalse(db.is_run_stop_requested(run_id))
            db.update_run_record(run_id, current_step=1, progress_done=1, last_message="Step 1 running")
            self.assertTrue(db.request_stop_run(run_id, chat_id=5267118553))
            self.assertTrue(db.is_run_stop_requested(run_id))
            db.update_run_record(run_id, status="stopped", last_message="Stopped by user")
            self.assertEqual(len(db.get_active_run_records(5267118553)), 0)
            recent = db.get_recent_run_records(5267118553, limit=5)
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0]["status"], "stopped")
            self.assertTrue(recent[0]["finished_at"])
        finally:
            db.DB_FILE = old_db
            os.unlink(tmp.name)

    def test_telegram_webapp_auth_and_session_token(self):
        import hashlib
        import hmac
        import json
        import time
        from urllib.parse import urlencode

        bot_token = "123456:TEST_TOKEN_XYZ"
        user_json = json.dumps({"id": 5267118553, "first_name": "Wexpo"})
        auth_date = str(int(time.time()))
        fields = {"auth_date": auth_date, "user": user_json, "query_id": "AAHdF6IQ"}
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
        secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        sig = hmac.new(secret, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        init_data = urlencode({**fields, "hash": sig})

        user = verify_telegram_init_data(init_data, bot_token, max_age_seconds=300)
        self.assertIsNotNone(user)
        self.assertEqual(user["id"], 5267118553)

        # Tampered hash rejected
        bad = urlencode({**fields, "hash": "0" * 64})
        self.assertIsNone(verify_telegram_init_data(bad, bot_token, max_age_seconds=300))

        # Expired auth_date rejected
        old_fields = {"auth_date": str(int(time.time()) - 99999), "user": user_json}
        old_cs = "\n".join(f"{k}={v}" for k, v in sorted(old_fields.items()))
        old_sig = hmac.new(secret, old_cs.encode("utf-8"), hashlib.sha256).hexdigest()
        self.assertIsNone(verify_telegram_init_data(urlencode({**old_fields, "hash": old_sig}), bot_token, max_age_seconds=300))

        # Signed browser link token
        tok = create_browser_session_token(5267118553, bot_token, ttl_seconds=600)
        self.assertEqual(verify_browser_session_token(tok, bot_token), 5267118553)
        self.assertIsNone(verify_browser_session_token(tok + "a", bot_token))


class EmisSafetyGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_and_guards(self):
        client = EmisClient(email="test@example.com", password="secret")
        in_stock_prod, _ = parse_product_list_html(SAMPLE_EMIS_HTML, "VV80FE8128MG", "Electronics")
        oos_prod, _ = parse_product_list_html(SAMPLE_EMIS_HTML, "MOED60F12256P", "Electronics")

        with patch.object(client, "_get_product_unlocked", new=AsyncMock(return_value=(in_stock_prod, None))):
            # Dry run returns ok=True with payload and no HTTP POST
            res = await client.update_cost_price(
                "VV80FE8128MG",
                49100,
                min_cost_price=48000,
                expected_current_cost=49200,
                dry_run=True,
            )
            self.assertTrue(res.ok)
            self.assertTrue(res.dry_run)
            self.assertEqual(res.payload["cost_price"], "49100")
            self.assertEqual(res.payload["mrp"], "94999.0")
            self.assertEqual(res.payload["price"], "52999")

            # Below min floor is blocked
            res_floor = await client.update_cost_price(
                "VV80FE8128MG",
                47900,
                min_cost_price=48000,
                dry_run=True,
            )
            self.assertFalse(res_floor.ok)

            # Raising or equal price is blocked
            res_same = await client.update_cost_price(
                "VV80FE8128MG",
                49200,
                min_cost_price=48000,
                dry_run=True,
            )
            self.assertFalse(res_same.ok)

            # Stale expected current cost mismatch is blocked
            res_stale = await client.update_cost_price(
                "VV80FE8128MG",
                49100,
                min_cost_price=48000,
                expected_current_cost=50000,
                dry_run=True,
            )
            self.assertFalse(res_stale.ok)

        with patch.object(client, "_get_product_unlocked", new=AsyncMock(return_value=(oos_prod, None))):
            res_oos = await client.update_cost_price(
                "MOED60F12256P",
                27900,
                min_cost_price=27000,
                dry_run=True,
            )
            self.assertFalse(res_oos.ok)
            self.assertIn("not in stock", res_oos.message.lower())

    async def test_auth_link_cookie_secure_matches_request_scheme(self):
        from aiohttp.test_utils import make_mocked_request
        import web_server as ws_mod

        old_token = ws_mod.BOT_TOKEN
        old_pub = ws_mod.WEB_PUBLIC_URL
        try:
            ws_mod.BOT_TOKEN = "123456:TEST_TOKEN_XYZ"
            ws_mod.WEB_PUBLIC_URL = "https://example.trycloudflare.com"
            srv = DashboardWebServer(
                bot=None,
                emis_client=EmisClient(),
                repricer=AsyncMock(),
                is_authorized_fn=lambda uid: uid == 842060047,
                is_admin_fn=lambda uid: uid == 842060047,
                start_check_fn=AsyncMock(),
                stop_check_fn=lambda rid=None: None,
                get_check_live_meta_fn=lambda rid: {},
                is_check_running_fn=lambda: False,
            )
            tok = create_browser_session_token(842060047, ws_mod.BOT_TOKEN, ttl_seconds=600)

            req_http = make_mocked_request("GET", f"/auth?token={tok}")
            resp_http = await srv.handle_auth_link(req_http)
            self.assertEqual(resp_http.status, 302)
            self.assertFalse(bool(resp_http.cookies[SESSION_COOKIE_NAME]["secure"]))

            req_https = make_mocked_request(
                "GET",
                f"/auth?token={tok}",
                headers={"X-Forwarded-Proto": "https"},
            )
            resp_https = await srv.handle_auth_link(req_https)
            self.assertEqual(resp_https.status, 302)
            self.assertTrue(bool(resp_https.cookies[SESSION_COOKIE_NAME]["secure"]))
        finally:
            ws_mod.BOT_TOKEN = old_token
            ws_mod.WEB_PUBLIC_URL = old_pub


if __name__ == "__main__":
    unittest.main()
