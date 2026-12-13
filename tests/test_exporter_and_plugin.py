"""Integration tests for build packaging, Calibre plugin loading, EPUB export, and upload job."""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import zipfile

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from calibre.customize.ui import load_plugin  # noqa: E402
from calibre.db.backend import DB  # noqa: E402
from calibre.db.cache import Cache  # noqa: E402
from calibre.ebooks.metadata.book.base import Metadata  # noqa: E402
from calibre.ebooks.metadata.meta import get_metadata  # noqa: E402
from calibre.utils.ipc.simple_worker import fork_job  # noqa: E402
from calibre.utils.logging import Log  # noqa: E402
from qt.core import QApplication, QBuffer, QByteArray, QImage, QIODevice  # noqa: E402


def _load_local_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


build = _load_local_module('local_build', ROOT_DIR / 'build.py')
_test_api = _load_local_module('local_test_api', ROOT_DIR / 'tests' / 'test_api.py')
MockReadwiseState = _test_api.MockReadwiseState
make_mock_handler = _test_api.make_mock_handler


def _make_cover_jpg() -> bytes:
    img = QImage(120, 180, QImage.Format.Format_RGB32)
    img.fill(0x1E293B)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, 'JPG')
    return bytes(ba.data())


class TestCalibreExporterAndPlugin(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.state = MockReadwiseState()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), make_mock_handler(self.state))
        host, port = self.server.server_address
        self.state.base_url = f'http://{host}:{port}'
        self.api_base = f'{self.state.base_url}/books/api/v1'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def test_zip_package_loads_in_calibre_and_instantiates_config_widget(self):
        with tempfile.TemporaryDirectory() as td:
            zip_path = build.build_plugin_zip(Path(td) / 'calibre-readwise.zip')
            self.assertTrue(zip_path.is_file())
            with zipfile.ZipFile(zip_path, 'r') as zf:
                names = set(zf.namelist())
                for expected in build.REQUIRED_FILES:
                    self.assertIn(expected, names)

            plugin_cls = load_plugin(str(zip_path))
            plugin_obj = plugin_cls(str(zip_path))
            self.assertEqual(plugin_obj.name, 'Send to Readwise')
            self.assertTrue(plugin_obj.is_customizable())

            widget = plugin_obj.config_widget()
            self.assertIsNotNone(widget)
            widget.deleteLater()

            action_obj = plugin_obj.load_actual_plugin(None)
            self.assertEqual(type(action_obj).__name__, 'ReadwiseAction')

            from calibre_plugins.calibre_readwise import action as action_mod  # noqa: E402

            resources = plugin_obj.load_resources(['images/icon.png'])
            self.assertIn('images/icon.png', resources)
            self.assertGreater(len(resources['images/icon.png']), 100)
            self.assertTrue(hasattr(action_mod, 'run_upload_job'))

    def test_export_and_upload_job_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            zip_path = build.build_plugin_zip(Path(td) / 'calibre-readwise.zip')
            load_plugin(str(zip_path))

            from calibre_plugins.calibre_readwise.action import run_upload_job  # noqa: E402
            from calibre_plugins.calibre_readwise.exporter import export_book_to_epub  # noqa: E402

            lib_dir = os.path.join(td, 'library')
            os.makedirs(lib_dir, exist_ok=True)
            db = Cache(DB(lib_dir))
            db.init()
            try:
                cover_bytes = _make_cover_jpg()

                # Book 1: HTML-only book requiring conversion + cover embedding
                html_path = os.path.join(td, 'source_1.html')
                with open(html_path, 'w', encoding='utf-8') as f:
                    f.write(
                        '<html><head><title>Old HTML Title</title></head>'
                        '<body><h1>Chapter 1</h1><p>Content from HTML book.</p></body></html>'
                    )
                mi1 = Metadata('Converted HTML Book', ['Ada Lovelace'])
                mi1.set_identifier('isbn', '9780141439549')
                mi1.comments = 'Converted test description.'
                book1_id = db.create_book_entry(mi1)
                db.add_format(book1_id, 'HTML', html_path)
                db.set_cover({book1_id: cover_bytes})

                # Book 2: Existing EPUB with stale internal metadata that must be updated
                stale_html = os.path.join(td, 'stale.html')
                stale_epub = os.path.join(td, 'stale.epub')
                with open(stale_html, 'w', encoding='utf-8') as f:
                    f.write(
                        '<html><head><title>Stale Title</title></head>'
                        '<body><h1>One</h1><p>EPUB body text.</p></body></html>'
                    )
                fork_job(
                    'calibre.ebooks.conversion.cli',
                    'main',
                    args=(['ebook-convert', stale_html, stale_epub],),
                    no_output=True,
                )
                mi2 = Metadata('Updated Calibre EPUB', ['Grace Hopper'])
                mi2.set_identifier('isbn', '9780262033848')
                book2_id = db.create_book_entry(mi2)
                db.add_format(book2_id, 'EPUB', stale_epub)
                db.set_cover({book2_id: cover_bytes})

                # Direct export verification
                export_dir = os.path.join(td, 'export_check')
                res1 = export_book_to_epub(db, book1_id, export_dir, embed_metadata=True)
                self.assertTrue(res1.converted)
                self.assertIn(res1.source_format, ('HTML', 'ZIP'))
                self.assertEqual(res1.file_name, 'Converted HTML Book - Ada Lovelace.epub')
                with open(res1.epub_path, 'rb') as f:
                    read_mi1 = get_metadata(f, 'epub')
                self.assertEqual(read_mi1.title, 'Converted HTML Book')
                self.assertEqual(read_mi1.authors, ['Ada Lovelace'])
                self.assertTrue(read_mi1.cover_data and read_mi1.cover_data[1])

                res2 = export_book_to_epub(db, book2_id, export_dir, embed_metadata=True)
                self.assertFalse(res2.converted)
                self.assertEqual(res2.source_format, 'EPUB')
                with open(res2.epub_path, 'rb') as f:
                    read_mi2 = get_metadata(f, 'epub')
                self.assertEqual(read_mi2.title, 'Updated Calibre EPUB')
                self.assertEqual(read_mi2.authors, ['Grace Hopper'])
                self.assertEqual(read_mi2.get_identifiers().get('isbn'), '9780262033848')

                # End-to-end upload job against mock Readwise + S3 server
                log = Log()
                job_result = run_upload_job(
                    db,
                    [book1_id, book2_id],
                    config={
                        'api_token': 'valid-token',
                        'api_base_url': self.api_base,
                        'embed_metadata': True,
                        'wait_for_processing': True,
                        'poll_timeout': 5.0,
                        'poll_interval': 0.01,
                    },
                    shelf='want_to_read',
                    log=log,
                )
                temp_dir = job_result['temp_dir']
                self.addCleanup(lambda: os.path.isdir(temp_dir) and __import__('shutil').rmtree(temp_dir, ignore_errors=True))

                self.assertEqual(job_result['shelf'], 'want_to_read')
                items = job_result['items']
                self.assertEqual(len(items), 2)
                for item in items:
                    self.assertEqual(item['status'], 'ready')
                    self.assertIsNone(item['error'])
                    uid = item['upload_id']
                    self.assertIn(uid, self.state.s3_bytes)
                    with open(item['epub_path'], 'rb') as f:
                        self.assertEqual(self.state.s3_bytes[uid], f.read())
            finally:
                db.close()

    def test_detect_epub_drm_and_block_upload_before_network(self):
        with tempfile.TemporaryDirectory() as td:
            zip_path = build.build_plugin_zip(Path(td) / 'calibre-readwise.zip')
            load_plugin(str(zip_path))

            from calibre_plugins.calibre_readwise.action import run_upload_job  # noqa: E402
            from calibre_plugins.calibre_readwise.exporter import (  # noqa: E402
                ExportError,
                detect_epub_drm,
                export_book_to_epub,
            )

            # 1. DRM-free EPUB with no encryption.xml -> None
            clean_epub = os.path.join(td, 'clean.epub')
            with zipfile.ZipFile(clean_epub, 'w') as zf:
                zf.writestr('mimetype', 'application/epub+zip')
            self.assertIsNone(detect_epub_drm(clean_epub))

            # 2. Font obfuscation only in META-INF/encryption.xml -> None (no false positive)
            obf_epub = os.path.join(td, 'font_obf.epub')
            with zipfile.ZipFile(obf_epub, 'w') as zf:
                zf.writestr('mimetype', 'application/epub+zip')
                zf.writestr(
                    'META-INF/encryption.xml',
                    '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
                    '<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
                    '<CipherData><CipherReference URI="OPS/fonts/font.otf"/></CipherData>'
                    '</EncryptedData>'
                    '<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
                    '<EncryptionMethod Algorithm="http://ns.adobe.com/pdf/enc#RC"/>'
                    '<CipherData><CipherReference URI="OPS/fonts/font2.otf"/></CipherData>'
                    '</EncryptedData>'
                    '</encryption>',
                )
            self.assertIsNone(detect_epub_drm(obf_epub))

            # 3. Readium LCP license -> detected
            lcp_epub = os.path.join(td, 'lcp.epub')
            with zipfile.ZipFile(lcp_epub, 'w') as zf:
                zf.writestr('mimetype', 'application/epub+zip')
                zf.writestr('META-INF/license.lcpl', '{"id":"test"}')
            self.assertEqual(detect_epub_drm(lcp_epub), 'Readium LCP DRM')

            # 4. Adobe ADEPT EPUB in Calibre library -> raises ExportError and makes 0 HTTP calls
            adept_epub = os.path.join(td, 'adept.epub')
            with zipfile.ZipFile(adept_epub, 'w') as zf:
                zf.writestr('mimetype', 'application/epub+zip')
                zf.writestr(
                    'META-INF/rights.xml',
                    '<adept:rights xmlns:adept="http://ns.adobe.com/adept"></adept:rights>',
                )
                zf.writestr(
                    'META-INF/encryption.xml',
                    '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
                    '<EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
                    '<KeyInfo xmlns="http://www.w3.org/2000/09/xmldsig#">'
                    '<resource xmlns="http://ns.adobe.com/adept">urn:uuid:test</resource>'
                    '</KeyInfo>'
                    '<CipherData><CipherReference URI="OPS/ch1.xhtml"/></CipherData>'
                    '</EncryptedData></encryption>',
                )
            self.assertEqual(detect_epub_drm(adept_epub), 'Adobe ADEPT DRM')

            # Also verify encryption.xml alone (without rights.xml) catches ADEPT DRM
            enc_only_epub = os.path.join(td, 'enc_only.epub')
            with zipfile.ZipFile(enc_only_epub, 'w') as zf:
                zf.writestr('mimetype', 'application/epub+zip')
                zf.writestr(
                    'META-INF/encryption.xml',
                    '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
                    '<EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
                    '<KeyInfo xmlns="http://www.w3.org/2000/09/xmldsig#">'
                    '<resource xmlns="http://ns.adobe.com/adept">urn:uuid:test</resource>'
                    '</KeyInfo>'
                    '<CipherData><CipherReference URI="OPS/ch1.xhtml"/></CipherData>'
                    '</EncryptedData></encryption>',
                )
            self.assertEqual(detect_epub_drm(enc_only_epub), 'Adobe ADEPT DRM')

            lib_dir = os.path.join(td, 'drm_library')
            os.makedirs(lib_dir, exist_ok=True)
            db = Cache(DB(lib_dir))
            db.init()
            try:
                mi = Metadata('Encrypted Test Book', ['Test Author'])
                book_id = db.create_book_entry(mi)
                db.add_format(book_id, 'EPUB', adept_epub)

                with self.assertRaises(ExportError) as ctx:
                    export_book_to_epub(
                        db, book_id, os.path.join(td, 'out'), embed_metadata=True
                    )
                self.assertIn('Adobe ADEPT DRM', str(ctx.exception))

                job_result = run_upload_job(
                    db,
                    [book_id],
                    config={
                        'api_token': 'valid-token',
                        'api_base_url': self.api_base,
                        'embed_metadata': True,
                        'wait_for_processing': False,
                    },
                    shelf='want_to_read',
                    log=Log(),
                )
                temp_dir = job_result['temp_dir']
                self.addCleanup(
                    lambda: os.path.isdir(temp_dir)
                    and __import__('shutil').rmtree(temp_dir, ignore_errors=True)
                )

                self.assertEqual(len(job_result['items']), 1)
                self.assertEqual(job_result['items'][0]['status'], 'failed')
                self.assertIn('Adobe ADEPT DRM', job_result['items'][0]['error'])
                self.assertEqual(len(self.state.uploads), 0)
            finally:
                db.close()


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestCalibreExporterAndPlugin)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
