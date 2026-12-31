"""Unit tests for plugin/api.py (runnable under system Python or calibre-debug)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.parse

ROOT_DIR = Path(__file__).resolve().parent.parent


def _load_api_module():
    spec = importlib.util.spec_from_file_location('plugin_api', ROOT_DIR / 'plugin' / 'api.py')
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


_api = _load_api_module()
MAX_EPUB_SIZE_BYTES = _api.MAX_EPUB_SIZE_BYTES
ReadwiseAPIError = _api.ReadwiseAPIError
ReadwiseAuthError = _api.ReadwiseAuthError
ReadwiseBooksClient = _api.ReadwiseBooksClient
ReadwiseRateLimitError = _api.ReadwiseRateLimitError
ReadwiseUploadError = _api.ReadwiseUploadError
sanitize_epub_filename = _api.sanitize_epub_filename


class MockReadwiseState:
    """In-memory state for mock Readwise Books API + S3 server."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.expected_token = 'valid-token'
        self.next_id = 100
        self.uploads: dict[int, dict] = {}
        self.s3_bytes: dict[int, bytes] = {}
        self.s3_headers: dict[int, dict[str, str]] = {}
        self.auth_override_status: int | None = None
        self.rate_limit_once_on_start = False
        self.rate_limit_once_on_poll = False
        self.fail_start_item = False
        self.fail_complete_item = False
        self.poll_sequence: list[str] = ['processing', 'ready']
        self.poll_counts: dict[int, int] = {}
        self.s3_fail_status: int | None = None
        self.base_url = ''


def make_mock_handler(state: MockReadwiseState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, format, *args):  # noqa: A002
            return

        def _send_json(self, status: int, payload: dict, extra_headers: dict[str, str] | None = None):
            raw = json.dumps(payload).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _send_error(
            self,
            status: int,
            code: str,
            message: str,
            extra_headers: dict[str, str] | None = None,
        ):
            error = {'code': code, 'message': message, 'details': []}
            self._send_json(status, {'error': error}, extra_headers=extra_headers)

        def _check_auth(self) -> bool:
            if state.auth_override_status is not None:
                code = 'unauthenticated' if state.auth_override_status == 401 else 'forbidden'
                self._send_error(
                    state.auth_override_status,
                    code,
                    f'Mock auth error {state.auth_override_status}',
                )
                return False
            auth = self.headers.get('Authorization', '')
            if auth != f'Token {state.expected_token}':
                self._send_error(401, 'unauthenticated', 'Invalid token')
                return False
            return True

        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != '/books/api/v1/uploads':
                self._send_error(404, 'not_found', 'Not found')
                return
            if not self._check_auth():
                return

            with state.lock:
                if state.rate_limit_once_on_poll:
                    state.rate_limit_once_on_poll = False
                    self._send_error(
                        429,
                        'rate_limited',
                        'Request was throttled. Expected available in 1 second.',
                        extra_headers={'Retry-After': '0'},
                    )
                    return

                qs = urllib.parse.parse_qs(parsed.query)
                if 'ids' in qs:
                    req_ids = [int(x) for x in qs['ids'][0].split(',') if x]
                    if len(req_ids) > 100:
                        self._send_error(400, 'invalid_request', 'Too many ids')
                        return
                else:
                    req_ids = sorted(state.uploads.keys(), reverse=True)
                req_ids = req_ids[: int(qs.get('limit', ['40'])[0])]

                results = []
                for uid in req_ids:
                    rec = state.uploads.get(uid)
                    if not rec:
                        continue
                    if rec['upload_status'] not in ('pending', 'failed', 'ready'):
                        idx = state.poll_counts.get(uid, 0)
                        seq = state.poll_sequence
                        next_state = seq[min(idx, len(seq) - 1)]
                        state.poll_counts[uid] = idx + 1
                        rec['upload_status'] = next_state
                        if next_state == 'ready':
                            rec['book'] = {
                                'id': 9000 + uid,
                                'title': rec['file_name'][:-5],
                                'author': 'Mock Author',
                                'status': rec.get('_shelf', 'want_to_read'),
                            }
                    results.append(
                        {
                            'id': rec['id'],
                            'file_name': rec['file_name'],
                            'upload_status': rec['upload_status'],
                            'expires_at': rec['expires_at'],
                            'book': rec['book'],
                            'created': rec['created'],
                            'updated': rec['updated'],
                        }
                    )
            self._send_json(200, {'results': results, 'next': None})

        def do_POST(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if not self._check_auth():
                return
            length = int(self.headers.get('Content-Length', '0'))
            body = json.loads(self.rfile.read(length).decode('utf-8'))

            if parsed.path == '/books/api/v1/uploads':
                with state.lock:
                    if state.rate_limit_once_on_start:
                        state.rate_limit_once_on_start = False
                        self._send_error(
                            429,
                            'rate_limited',
                            'You can start 120 uploads per hour. Try again in 1 min.',
                            extra_headers={'Retry-After': '42'},
                        )
                        return

                    out = []
                    for item in body['items']:
                        if state.fail_start_item:
                            out.append(
                                {
                                    'status': 'error',
                                    'upload': None,
                                    'upload_url': None,
                                    'upload_headers': None,
                                    'error': {
                                        'code': 'invalid_value',
                                        'message': 'File rejected by mock server',
                                    },
                                }
                            )
                            continue
                        state.next_id += 1
                        uid = state.next_id
                        rec = {
                            'id': uid,
                            'file_name': item['file_name'],
                            'size': item['size'],
                            'upload_status': 'pending',
                            'expires_at': '2026-12-13T12:30:00Z',
                            'book': None,
                            'created': '2026-12-13T12:00:00Z',
                            'updated': '2026-12-13T12:00:00Z',
                        }
                        state.uploads[uid] = rec
                        out.append(
                            {
                                'status': 'created',
                                'upload': dict(rec),
                                'upload_url': f'{state.base_url}/s3/{uid}?X-Amz-Signature=mock',
                                'upload_headers': {
                                    'Content-Type': 'application/epub+zip',
                                    'Content-Length': str(item['size']),
                                },
                                'error': None,
                            }
                        )
                self._send_json(200, {'results': out})
                return

            if parsed.path == '/books/api/v1/uploads/complete':
                with state.lock:
                    out = []
                    for item in body['items']:
                        uid = item['id']
                        shelf = item.get('status', 'want_to_read')
                        if state.fail_complete_item:
                            out.append(
                                {
                                    'status': 'error',
                                    'upload': None,
                                    'error': {
                                        'code': 'invalid_request',
                                        'message': 'File was not uploaded to S3',
                                    },
                                }
                            )
                            continue
                        rec = state.uploads.get(uid)
                        if not rec or uid not in state.s3_bytes:
                            out.append(
                                {
                                    'status': 'error',
                                    'upload': None,
                                    'error': {
                                        'code': 'not_found',
                                        'message': 'Missing upload bytes',
                                    },
                                }
                            )
                            continue
                        rec['upload_status'] = 'processing'
                        rec['_shelf'] = shelf
                        out.append(
                            {
                                'status': 'processing',
                                'upload': {
                                    'id': rec['id'],
                                    'file_name': rec['file_name'],
                                    'upload_status': rec['upload_status'],
                                    'expires_at': rec['expires_at'],
                                    'book': None,
                                    'created': rec['created'],
                                    'updated': rec['updated'],
                                },
                                'error': None,
                            }
                        )
                self._send_json(200, {'results': out})
                return

            self._send_error(404, 'not_found', 'Unknown path')

        def do_PUT(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if not parsed.path.startswith('/s3/'):
                self.send_response(404)
                self.end_headers()
                return
            uid = int(parsed.path.rsplit('/', 1)[-1])
            length = int(self.headers.get('Content-Length', '0'))
            data = self.rfile.read(length)

            if state.s3_fail_status is not None:
                msg = b'S3 denied'
                self.send_response(state.s3_fail_status)
                self.send_header('Content-Length', str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                return

            with state.lock:
                state.s3_bytes[uid] = data
                state.s3_headers[uid] = {k.lower(): v for k, v in self.headers.items()}
            self.send_response(200)
            self.send_header('Content-Length', '0')
            self.end_headers()

    return Handler


class TestSanitizeAndValidation(unittest.TestCase):
    def test_sanitize_filename_basic_and_special_chars(self):
        name = sanitize_epub_filename('The: Book / Part * 1?', ['Jane: Doe', 'Other'], book_id=7)
        self.assertEqual(name, 'The Book Part 1 - Jane Doe.epub')

    def test_sanitize_filename_ignores_unknown_author(self):
        self.assertEqual(
            sanitize_epub_filename('Solo Title', ['Unknown'], book_id=4),
            'Solo Title.epub',
        )

    def test_sanitize_filename_truncates_to_255_chars(self):
        long_title = 'A' * 300
        name = sanitize_epub_filename(long_title, ['Author'], book_id=1)
        self.assertTrue(name.endswith('.epub'))
        self.assertLessEqual(len(name), 255)

    def test_sanitize_filename_empty_fallback(self):
        self.assertEqual(sanitize_epub_filename('///', None, book_id=99), 'book_99.epub')
        self.assertEqual(sanitize_epub_filename('', None, book_id=None), 'book.epub')

    def test_rejects_oversized_file(self):
        client = ReadwiseBooksClient('tok')
        with self.assertRaises(ReadwiseUploadError):
            client.start_uploads([{'file_name': 'big.epub', 'size': MAX_EPUB_SIZE_BYTES + 1}])
        with self.assertRaises(ReadwiseUploadError):
            client.start_uploads([{'file_name': 'wrong.pdf', 'size': 100}])


class TestReadwiseBooksClient(unittest.TestCase):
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

    def test_verify_token_success_and_auth_errors(self):
        client = ReadwiseBooksClient('valid-token', base_url=self.api_base)
        self.assertIn('results', client.verify_token())

        bad_client = ReadwiseBooksClient('bad-token', base_url=self.api_base)
        with self.assertRaises(ReadwiseAuthError) as ctx401:
            bad_client.verify_token()
        self.assertEqual(ctx401.exception.status_code, 401)

        self.state.auth_override_status = 403
        with self.assertRaises(ReadwiseAuthError) as ctx403:
            client.verify_token()
        self.assertEqual(ctx403.exception.status_code, 403)

    def test_full_upload_flow_and_s3_headers(self):
        client = ReadwiseBooksClient('valid-token', base_url=self.api_base)
        payload = b'PK\x03\x04' + os.urandom(2048)
        progress_events: list[tuple[int, int]] = []

        with tempfile.NamedTemporaryFile(suffix='.epub') as tf:
            tf.write(payload)
            tf.flush()

            result = client.upload_epub(
                file_path=tf.name,
                file_name='Middlemarch - George Eliot.epub',
                shelf='currently_reading',
                wait_for_processing=True,
                poll_timeout=5.0,
                poll_interval=0.01,
                progress_callback=lambda s, t: progress_events.append((s, t)),
            )

        self.assertEqual(result['upload_status'], 'ready')
        self.assertEqual(result['shelf'], 'currently_reading')
        self.assertIsNotNone(result['book'])
        self.assertEqual(result['book']['status'], 'currently_reading')

        uid = result['upload_id']
        self.assertEqual(self.state.s3_bytes[uid], payload)
        s3_headers = self.state.s3_headers[uid]
        self.assertEqual(s3_headers.get('content-type'), 'application/epub+zip')
        self.assertEqual(s3_headers.get('content-length'), str(len(payload)))
        self.assertNotIn('authorization', s3_headers)
        self.assertTrue(progress_events)
        self.assertEqual(progress_events[-1], (len(payload), len(payload)))

    def test_poll_handles_failed_status_and_rate_limit(self):
        client = ReadwiseBooksClient('valid-token', base_url=self.api_base)
        self.state.rate_limit_once_on_poll = True
        self.state.poll_sequence = ['failed']

        with tempfile.NamedTemporaryFile(suffix='.epub') as tf:
            tf.write(b'fake-epub-bytes')
            tf.flush()
            with self.assertRaises(ReadwiseUploadError) as ctx:
                client.upload_epub(
                    file_path=tf.name,
                    file_name='Broken.epub',
                    wait_for_processing=True,
                    poll_timeout=5.0,
                    poll_interval=0.01,
                )
        self.assertEqual(ctx.exception.code, 'processing_failed')

    def test_poll_timeout_returns_processing_without_crashing(self):
        client = ReadwiseBooksClient('valid-token', base_url=self.api_base)
        self.state.poll_sequence = ['processing']

        with tempfile.NamedTemporaryFile(suffix='.epub') as tf:
            tf.write(b'fake-epub-bytes')
            tf.flush()
            result = client.upload_epub(
                file_path=tf.name,
                file_name='SlowBook.epub',
                wait_for_processing=True,
                poll_timeout=0.02,
                poll_interval=0.01,
            )
        self.assertEqual(result['upload_status'], 'processing')

    def _add_processing_uploads(self, count: int) -> list[int]:
        ids = list(range(1, count + 1))
        for uid in ids:
            self.state.uploads[uid] = {
                'id': uid,
                'file_name': f'{uid}.epub',
                'upload_status': 'processing',
                'expires_at': '2026-12-13T12:30:00Z',
                'book': None,
                'created': '2026-12-13T12:00:00Z',
                'updated': '2026-12-13T12:00:00Z',
            }
        return ids

    def test_poll_more_uploads_than_one_request_allows(self):
        client = ReadwiseBooksClient('valid-token', base_url=self.api_base)
        ids = self._add_processing_uploads(120)
        statuses = client.poll_uploads(ids, timeout_seconds=5.0, poll_interval=0.01)
        self.assertEqual(sorted(statuses), ids)
        self.assertEqual({s['upload_status'] for s in statuses.values()}, {'ready'})

    def test_poll_checks_every_upload_while_others_stay_processing(self):
        client = ReadwiseBooksClient('valid-token', base_url=self.api_base)
        self.state.poll_sequence = ['processing']
        ids = self._add_processing_uploads(120)
        for uid in ids[100:]:
            self.state.uploads[uid]['upload_status'] = 'ready'
        statuses = client.poll_uploads(ids, timeout_seconds=0.5, poll_interval=0.01)
        self.assertEqual([statuses[uid]['upload_status'] for uid in ids[100:]], ['ready'] * 20)

    def test_rate_limit_on_start_uploads(self):
        client = ReadwiseBooksClient('valid-token', base_url=self.api_base)
        self.state.rate_limit_once_on_start = True
        with self.assertRaises(ReadwiseRateLimitError) as ctx:
            client.start_uploads([{'file_name': 'Book.epub', 'size': 123}])
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.retry_after, 42.0)
        self.assertEqual(ctx.exception.code, 'rate_limited')
        self.assertEqual(
            ctx.exception.message, 'You can start 120 uploads per hour. Try again in 1 min.'
        )

    def test_item_level_errors_and_s3_failure(self):
        client = ReadwiseBooksClient('valid-token', base_url=self.api_base)
        with tempfile.NamedTemporaryFile(suffix='.epub') as tf:
            tf.write(b'epub-bytes')
            tf.flush()

            self.state.fail_start_item = True
            with self.assertRaises(ReadwiseUploadError):
                client.upload_epub(tf.name, 'Test.epub', wait_for_processing=False)
            self.state.fail_start_item = False

            self.state.s3_fail_status = 403
            with self.assertRaises(ReadwiseUploadError):
                client.upload_epub(tf.name, 'Test.epub', wait_for_processing=False)
            self.state.s3_fail_status = None

            self.state.fail_complete_item = True
            with self.assertRaises(ReadwiseUploadError):
                client.upload_epub(tf.name, 'Test.epub', wait_for_processing=False)


if __name__ == '__main__':
    suite = unittest.TestSuite(
        [
            unittest.defaultTestLoader.loadTestsFromTestCase(TestSanitizeAndValidation),
            unittest.defaultTestLoader.loadTestsFromTestCase(TestReadwiseBooksClient),
        ]
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
