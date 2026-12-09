import os
import tempfile
import unittest

import config
import db
from scraper import is_target_seller, parse_snapmint_html

SAMPLE_SNAPMINT_HTML = """
<!doctype html>
<html>
<head><title>realme 16 5G (Air White, 256 GB) (8 GB RAM) | Snapmint</title></head>
<body>
  <h1>realme 16 5G (Air White, 256 GB) (8 GB RAM)</h1>
  <div>₹ 24,999</div>
  <div class="flex items-center gap-spacing-3 h-spacing-10 mobile:h-spacing-8">
    <span class="ant-typography block text-text-default font-body text-paragraph-16 font-bold leading-paragraph-md css-tchc97 css-var-r0" style="max-width: 100%;">Sold By :</span>
    <button type="button" class="ant-btn css-tchc97 css-var-r0 ant-btn-default">
      <div class="flex items-center justify-center gap-spacing-3">
        <span class="font-semibold font-body text-wrap text-left leading-paragraph-xs20">Gadget Hub</span>
        <span><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"></svg></span>
      </div>
    </button>
  </div>
</body>
</html>
"""

SAMPLE_NEXT_DATA_HTML = """
<!doctype html>
<html>
<head><title>Vivo V40 | Snapmint</title></head>
<body>
  <h1>Vivo V40 5G</h1>
  <div>₹34,999</div>
  <script id="__NEXT_DATA__" type="application/json">
    {"props": {"pageProps": {"product": {"seller_name": "WEXPO TECHNOLOGIES"}}}}
  </script>
</body>
</html>
"""


class ScraperAndDbTests(unittest.TestCase):
    def test_parse_exact_sold_by_block(self):
        url = "https://snapmint.com/p/realme-16-5g-air-white-256-gb-8-gb-ram-smart-phones-on-emi"
        res = parse_snapmint_html(SAMPLE_SNAPMINT_HTML, url)
        self.assertEqual(res["title"], "realme 16 5G (Air White, 256 GB) (8 GB RAM)")
        self.assertEqual(res["seller"], "Gadget Hub")
        self.assertEqual(res["price"], "₹24,999")
        self.assertFalse(is_target_seller(res["seller"]))

    def test_parse_next_data_fallback(self):
        url = "https://snapmint.com/p/vivo-v40-5g"
        res = parse_snapmint_html(SAMPLE_NEXT_DATA_HTML, url)
        self.assertEqual(res["title"], "Vivo V40 5G")
        self.assertEqual(res["seller"], "WEXPO TECHNOLOGIES")
        self.assertEqual(res["price"], "₹34,999")
        self.assertTrue(is_target_seller(res["seller"]))

    def test_db_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            old_db = db.DB_FILE
            db.DB_FILE = os.path.join(tmpdir, "test.db")
            try:
                db.init_db()
                m_id, created = db.upsert_monitor(
                    chat_id=101,
                    url="https://snapmint.com/p/realme-16-5g",
                    title="realme 16 5G",
                    seller="WEXPO TECHNOLOGIES",
                    price="₹24,999",
                    sku="RM-16-5G",
                )
                self.assertTrue(created)

                # Upserting same URL updates rather than duplicating
                m_id2, created2 = db.upsert_monitor(
                    chat_id=101,
                    url="https://snapmint.com/p/realme-16-5g",
                    title="realme 16 5G",
                    seller="Gadget Hub",
                    price="₹24,999",
                )
                self.assertFalse(created2)
                self.assertEqual(m_id, m_id2)

                rows = db.get_monitors(101)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["sku"], "RM-16-5G")
                self.assertEqual(rows[0]["seller"], "Gadget Hub")

                found = db.search_monitors(101, "RM-16")
                self.assertEqual(len(found), 1)

                self.assertTrue(db.delete_monitor(101, m_id))
                self.assertEqual(len(db.get_monitors(101)), 0)
            finally:
                db.DB_FILE = old_db


if __name__ == "__main__":
    unittest.main()
