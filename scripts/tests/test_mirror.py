"""Офлайн-тесты: парсинг таблицы НУЦ и скачивание с локального HTTP-сервера."""
import http.server
import io
import os
import sys
import threading
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # scripts/
import mirror  # noqa: E402

# Фрагмент реальной таблицы со страницы НУЦ РК (декабрь 2026)
PAGE = """<html><body><table>
<tr><td><em><strong>Наименования модуля</strong></em></td><td><em><strong>Версия модуля</strong></em></td><td><em><strong>Прямая ссылка для скачивания</strong></em></td></tr>
<tr><td>eZsigner</td><td>Версия 1.2.2</td><td><a href="https://ezsigner.kz/updates/NLDocSignerModule-1.2.2-jar-with-dependencies.jar">скачать</a></td></tr>
<tr><td>1С-Рейтинг ЭДО</td><td>Версия 1.9.5</td><td><a href="https://ncalayer.1c-rating.kz/ncalayer/Rating1c_edoBundle_1.9.5.jar">скачать</a></td></tr>
<tr><td>Devart D-Sign</td><td>Версия 1.1.4</td><td><a href="https://license.devart.kz/restapi/getfile?code=devart-ncalayer-bundle-1.1.4.jar&amp;attachment=true">скачать</a></td></tr>
<tr><td>Модуль ЕЮП</td><td>Версия 1.0</td><td><a href="http://eup.adilet.gov.kz/api/PluginManager/EupNcaSignerDownload">скачать</a></td></tr>
</table></body></html>"""


def make_jar() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
    return buf.getvalue()


JAR = make_jar()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/ok.jar"):
            self.send_response(200); self.end_headers(); self.wfile.write(JAR)
        elif self.path.startswith("/download"):
            self.send_response(200)
            self.send_header("Content-Disposition", 'attachment; filename="eup-signer-1.0.jar"')
            self.end_headers(); self.wfile.write(JAR)
        elif self.path.startswith("/html"):
            self.send_response(200); self.end_headers(); self.wfile.write(b"<html>nope</html>")
        else:
            self.send_response(404); self.end_headers()


class ParseTests(unittest.TestCase):
    def test_parse(self):
        mods = mirror.parse_modules(PAGE)
        self.assertEqual(len(mods), 4)
        rating = mods[1]
        self.assertEqual(rating.name, "1С-Рейтинг ЭДО")
        self.assertEqual(rating.version, "1.9.5")
        self.assertEqual(rating.slug, "1s-reyting-edo")
        self.assertEqual(mods[2].url,
                         "https://license.devart.kz/restapi/getfile?code=devart-ncalayer-bundle-1.1.4.jar&attachment=true")

    def test_filename_from_query(self):
        m = mirror.parse_modules(PAGE)[2]
        self.assertEqual(mirror.filename_for(m, {"_final_url": m.url}),
                         "devart-ncalayer-bundle-1.1.4.jar")

    def test_filename_fallback(self):
        m = mirror.parse_modules(PAGE)[3]
        self.assertEqual(mirror.filename_for(m, {"_final_url": m.url}), "modul-eyup-1.0.jar")


class DownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.pop("HTTPS_PROXY", None); os.environ.pop("HTTP_PROXY", None)
        os.environ.pop("https_proxy", None); os.environ.pop("http_proxy", None)
        cls.srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_end_to_end_dry_run(self):
        page = f"""<table>
<tr><td>Хороший</td><td>Версия 2.0</td><td><a href="{self.base}/ok.jar">скачать</a></td></tr>
<tr><td>1С-Рейтинг ЭДО</td><td>Версия 1.9.5</td><td><a href="{self.base}/gone.jar">скачать</a></td></tr>
<tr><td>Модуль ЕЮП</td><td>Версия 1.0</td><td><a href="{self.base}/download">скачать</a></td></tr>
<tr><td>Битый</td><td>Версия 1.0</td><td><a href="{self.base}/html">скачать</a></td></tr>
</table>"""
        orig_get = mirror.http_get

        def fake_get(url, dest=None, timeout=None):
            if url == mirror.PAGE_URL:
                return page.encode(), {}, True
            return orig_get(url, dest)

        mirror.http_get = fake_get
        out = io.StringIO()
        try:
            sys.stdout, old = out, sys.stdout
            rc = mirror.run(dry_run=True)
        finally:
            sys.stdout = old
            mirror.http_get = orig_get
        log = out.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("Хороший 2.0: новый файл ok.jar → horoshiy-v2.0", log)
        self.assertIn("1С-Рейтинг ЭДО 1.9.5: HTTP 404", log)
        self.assertIn("eup-signer-1.0.jar", log)
        self.assertIn("скачан не .jar", log)
        self.assertIn("новых 2, с ошибками 2", log)


class PublishFlowTests(DownloadTests):
    def test_publish_then_unchanged(self):
        import tempfile
        page = f"""<table><tr><td>Хороший</td><td>Версия 2.0</td><td><a href="{self.base}/ok.jar">скачать</a></td></tr>
<tr><td>Мёртвый</td><td>Версия 1.0</td><td><a href="{self.base}/gone.jar">скачать</a></td></tr></table>"""
        orig = (mirror.http_get, mirror.release_exists, mirror.publish, mirror.STATE_FILE, mirror.REPORT_FILE)
        tmp = Path(tempfile.mkdtemp())
        published = []

        def fake_get(url, dest=None, timeout=None):
            return (page.encode(), {}, True) if url == mirror.PAGE_URL else orig[0](url, dest)

        mirror.http_get = fake_get
        mirror.release_exists = lambda tag: tag in published
        mirror.publish = lambda m, tag, asset, d, tls: published.append(tag)
        mirror.STATE_FILE, mirror.REPORT_FILE = tmp / "state.json", tmp / "MODULES.md"
        try:
            sys.stdout, old = io.StringIO(), sys.stdout
            mirror.run(dry_run=False)
            mirror.run(dry_run=False)  # второй прогон — ничего нового
        finally:
            sys.stdout = old
            (mirror.http_get, mirror.release_exists, mirror.publish,
             mirror.STATE_FILE, mirror.REPORT_FILE) = orig
        self.assertEqual(published, ["horoshiy-v2.0"])
        readme = (tmp / "MODULES.md").read_text("utf-8")
        self.assertIn("| Хороший | 2.0 | [ok.jar](https://github.com/Mikita-ala/NCA_module_mirror/releases/download/horoshiy-v2.0/ok.jar) |", readme)
        self.assertIn("| Мёртвый | 1.0 | N/A |", readme)


if __name__ == "__main__":
    unittest.main(verbosity=2)
