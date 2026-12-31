"""Pure-Python Readwise Books / Reader EPUB upload API client."""

from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import time
import urllib.parse
from typing import Callable, Iterable

DEFAULT_API_BASE_URL = 'https://readwise.io/books/api/v1'
MAX_EPUB_SIZE_BYTES = 500_000_000
MAX_BATCH_SIZE = 10
MAX_UPLOADS_PER_HOUR = 120
MAX_IDS_PER_REQUEST = 100

VALID_SHELVES = (
    'want_to_read',
    'currently_reading',
    'finished',
    'did_not_finish',
    'interested',
    'paused',
)

SHELF_OPTIONS = [
    ('want_to_read', 'Want to Read'),
    ('currently_reading', 'Currently Reading'),
    ('finished', 'Finished'),
    ('did_not_finish', 'Did Not Finish'),
    ('interested', 'Interested (optional shelf)'),
    ('paused', 'Paused (optional shelf)'),
]

SHELF_LABELS = dict(SHELF_OPTIONS)

_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_WHITESPACE_RE = re.compile(r'\s+')
_UPLOAD_CHUNK_SIZE = 65536


class ReadwiseAPIError(Exception):
    """Base error raised for Readwise API or network failures."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        code: str | None = None,
        retry_after: float | None = None,
        details: list | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.retry_after = retry_after
        self.details = details or []


class ReadwiseAuthError(ReadwiseAPIError):
    """Raised when authentication fails or the account lacks Books access."""


class ReadwiseRateLimitError(ReadwiseAPIError):
    """Raised when Readwise returns HTTP 429 rate_limited."""


class ReadwiseUploadError(ReadwiseAPIError):
    """Raised when local validation, S3 PUT, or server processing fails."""


def sanitize_epub_filename(
    title: str | None,
    authors: Iterable[str] | None = None,
    book_id: int | None = None,
) -> str:
    """Build a safe `.epub` filename of 1..255 characters."""
    clean_title = _clean_filename_part(title or '')
    clean_author = ''
    if authors:
        for author in authors:
            candidate = _clean_filename_part(author or '')
            if candidate and candidate.lower() != 'unknown':
                clean_author = candidate
                break

    if clean_title and clean_author:
        base = f'{clean_title} - {clean_author}'
    elif clean_title:
        base = clean_title
    elif book_id is not None:
        base = f'book_{book_id}'
    else:
        base = 'book'

    max_base_len = 255 - len('.epub')
    if len(base) > max_base_len:
        base = base[:max_base_len].rstrip(' .-')
    if not base:
        base = f'book_{book_id}' if book_id is not None else 'book'
    return f'{base}.epub'


def _clean_filename_part(value: str) -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub(' ', value)
    cleaned = _WHITESPACE_RE.sub(' ', cleaned).strip(' .')
    return cleaned


def _parse_retry_after(raw_value: str | None) -> float | None:
    if raw_value is None:
        return None
    try:
        parsed = float(str(raw_value).strip())
        return max(0.0, parsed)
    except (TypeError, ValueError):
        return None


def _parse_error_response(status: int, body: bytes, headers) -> ReadwiseAPIError:
    text = body.decode('utf-8', errors='replace').strip()
    code: str | None = None
    message: str | None = None
    details: list = []

    if text:
        try:
            payload = json.loads(text)
            if isinstance(payload, dict) and isinstance(payload.get('error'), dict):
                payload = payload['error']
            if isinstance(payload, dict):
                raw_code = payload.get('code')
                if isinstance(raw_code, str) and raw_code:
                    code = raw_code
                raw_msg = payload.get('message') or payload.get('detail')
                if isinstance(raw_msg, str) and raw_msg:
                    message = raw_msg
                raw_details = payload.get('details')
                if isinstance(raw_details, list):
                    details = raw_details
        except ValueError:
            pass

    if not message:
        snippet = text[:300] if text else http.client.responses.get(status, 'Request failed')
        message = f'HTTP {status}: {snippet}'

    retry_after = None
    if headers is not None:
        retry_after = _parse_retry_after(headers.get('Retry-After'))

    if status in (401, 403):
        return ReadwiseAuthError(
            message, status_code=status, code=code, retry_after=retry_after, details=details
        )
    if status == 429:
        return ReadwiseRateLimitError(
            message, status_code=status, code=code, retry_after=retry_after, details=details
        )
    return ReadwiseAPIError(
        message, status_code=status, code=code, retry_after=retry_after, details=details
    )


class ReadwiseBooksClient:
    """HTTP client for Readwise Books API v1 EPUB uploads."""

    def __init__(
        self,
        access_token: str,
        base_url: str = DEFAULT_API_BASE_URL,
        timeout: float = 60.0,
        upload_timeout: float = 300.0,
        user_agent: str = 'calibre-readwise/1.0.0',
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        token = (access_token or '').strip()
        if not token:
            raise ReadwiseAuthError('Readwise access token is required.', status_code=401)
        self.access_token = token
        self.base_url = (base_url or DEFAULT_API_BASE_URL).rstrip('/')
        self.timeout = timeout
        self.upload_timeout = upload_timeout
        self.user_agent = user_agent
        self._ssl_context = ssl_context

    def _open_connection(
        self, parsed_url: urllib.parse.ParseResult, timeout: float
    ) -> http.client.HTTPConnection:
        scheme = parsed_url.scheme.lower()
        if not parsed_url.netloc:
            raise ReadwiseAPIError(f'Invalid URL: {parsed_url.geturl()}')
        if scheme == 'https':
            ctx = self._ssl_context or ssl.create_default_context()
            return http.client.HTTPSConnection(parsed_url.netloc, timeout=timeout, context=ctx)
        if scheme == 'http':
            return http.client.HTTPConnection(parsed_url.netloc, timeout=timeout)
        raise ReadwiseAPIError(f'Unsupported URL scheme: {parsed_url.scheme}')

    def _request_json(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        query: dict[str, str] | None = None,
    ) -> dict:
        clean_path = '/' + path.lstrip('/')
        url = f'{self.base_url}{clean_path}'
        parsed = urllib.parse.urlparse(url)
        request_target = parsed.path or '/'
        if parsed.query:
            request_target = f'{request_target}?{parsed.query}'
        if query:
            encoded_query = urllib.parse.urlencode(query)
            sep = '&' if '?' in request_target else '?'
            request_target = f'{request_target}{sep}{encoded_query}'

        headers = {
            'Authorization': f'Token {self.access_token}',
            'Accept': 'application/json',
            'User-Agent': self.user_agent,
        }
        payload_bytes: bytes | None = None
        if body is not None:
            payload_bytes = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
            headers['Content-Length'] = str(len(payload_bytes))

        conn = self._open_connection(parsed, self.timeout)
        try:
            conn.request(method, request_target, body=payload_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            if not (200 <= resp.status < 300):
                raise _parse_error_response(resp.status, raw, resp.headers)
        except ReadwiseAPIError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise ReadwiseAPIError(f'Network error talking to Readwise: {exc}') from exc
        finally:
            conn.close()

        if not raw:
            return {}
        try:
            data = json.loads(raw.decode('utf-8'))
        except ValueError as exc:
            raise ReadwiseAPIError(f'Invalid JSON response from Readwise: {exc}') from exc
        if not isinstance(data, dict):
            raise ReadwiseAPIError('Unexpected JSON response shape from Readwise.')
        return data

    def verify_token(self) -> dict:
        """Verify token validity and Readwise Books access."""
        return self._request_json('GET', '/uploads', query={'limit': '1'})

    def start_uploads(self, items: list[dict]) -> list[dict]:
        """Step 1: Request presigned upload URLs for 1..10 EPUB files."""
        if not items or len(items) > MAX_BATCH_SIZE:
            raise ReadwiseUploadError(
                f'start_uploads requires between 1 and {MAX_BATCH_SIZE} items.'
            )

        validated: list[dict] = []
        for item in items:
            file_name = item.get('file_name')
            size = item.get('size')
            if not isinstance(file_name, str) or not (1 <= len(file_name) <= 255):
                raise ReadwiseUploadError('file_name must be 1 to 255 characters.')
            if not file_name.lower().endswith('.epub'):
                raise ReadwiseUploadError(f'file_name must end in .epub: {file_name}')
            if not isinstance(size, int) or size < 1 or size > MAX_EPUB_SIZE_BYTES:
                raise ReadwiseUploadError(
                    f'EPUB size must be between 1 and {MAX_EPUB_SIZE_BYTES} bytes.'
                )
            validated.append({'file_name': file_name, 'size': size})

        resp = self._request_json('POST', '/uploads', body={'items': validated})
        results = resp.get('results')
        if not isinstance(results, list):
            raise ReadwiseUploadError('Missing results list in POST /uploads response.')
        return results

    def upload_file_to_s3(
        self,
        upload_url: str,
        upload_headers: dict[str, str] | None,
        file_path: str,
        progress_callback: Callable[[int, int], None] | None = None,
        abort_check: Callable[[], bool] | None = None,
    ) -> None:
        """Step 2: Stream EPUB bytes via HTTP PUT to the presigned S3 upload URL."""
        if not os.path.isfile(file_path):
            raise ReadwiseUploadError(f'EPUB file not found: {file_path}')
        total_size = os.path.getsize(file_path)
        if total_size < 1 or total_size > MAX_EPUB_SIZE_BYTES:
            raise ReadwiseUploadError(
                f'EPUB size {total_size} bytes is outside allowed 1..{MAX_EPUB_SIZE_BYTES} range.'
            )

        parsed = urllib.parse.urlparse(upload_url)
        request_target = parsed.path or '/'
        if parsed.query:
            request_target = f'{request_target}?{parsed.query}'

        # Send ONLY the upload_headers from Readwise (never Authorization) and exact Content-Length.
        headers_to_send: dict[str, str] = {}
        has_content_length = False
        if upload_headers:
            for key, value in upload_headers.items():
                if key.lower() == 'authorization':
                    continue
                if key.lower() == 'content-length':
                    headers_to_send[key] = str(total_size)
                    has_content_length = True
                else:
                    headers_to_send[key] = str(value)
        if not has_content_length:
            headers_to_send['Content-Length'] = str(total_size)

        conn = self._open_connection(parsed, self.upload_timeout)
        try:
            conn.putrequest('PUT', request_target)
            for key, value in headers_to_send.items():
                conn.putheader(key, value)
            conn.endheaders()

            sent = 0
            with open(file_path, 'rb') as handle:
                while True:
                    if abort_check and abort_check():
                        raise ReadwiseUploadError('Upload aborted by user.')
                    chunk = handle.read(_UPLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    conn.send(chunk)
                    sent += len(chunk)
                    if progress_callback:
                        progress_callback(sent, total_size)

            resp = conn.getresponse()
            body = resp.read()
            if not (200 <= resp.status < 300):
                snippet = body.decode('utf-8', errors='replace').strip()[:300]
                raise ReadwiseUploadError(
                    f'S3 upload failed with HTTP {resp.status}: {snippet}',
                    status_code=resp.status,
                )
        except ReadwiseAPIError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise ReadwiseUploadError(f'Network error during EPUB file upload: {exc}') from exc
        finally:
            conn.close()

    def complete_uploads(self, items: list[dict]) -> list[dict]:
        """Step 3: Mark 1..10 uploaded EPUBs complete and assign target shelves."""
        if not items or len(items) > MAX_BATCH_SIZE:
            raise ReadwiseUploadError(
                f'complete_uploads requires between 1 and {MAX_BATCH_SIZE} items.'
            )

        validated: list[dict] = []
        for item in items:
            upload_id = item.get('id')
            if not isinstance(upload_id, int):
                raise ReadwiseUploadError('Each completion item must include an integer id.')
            entry: dict = {'id': upload_id}
            shelf = item.get('status')
            if shelf is not None:
                if shelf not in VALID_SHELVES:
                    raise ReadwiseUploadError(f'Invalid Readwise shelf: {shelf}')
                entry['status'] = shelf
            validated.append(entry)

        resp = self._request_json('POST', '/uploads/complete', body={'items': validated})
        results = resp.get('results')
        if not isinstance(results, list):
            raise ReadwiseUploadError('Missing results list in POST /uploads/complete response.')
        return results

    def list_uploads(
        self,
        ids: list[int] | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Step 4 helper: Fetch upload status records."""
        query: dict[str, str] = {}
        if ids is not None:
            if not ids:
                return []
            query['ids'] = ','.join(str(upload_id) for upload_id in ids)
        if limit is not None:
            query['limit'] = str(limit)
        resp = self._request_json('GET', '/uploads', query=query or None)
        results = resp.get('results')
        if not isinstance(results, list):
            raise ReadwiseUploadError('Missing results list in GET /uploads response.')
        return results

    def poll_uploads(
        self,
        upload_ids: list[int],
        timeout_seconds: float = 120.0,
        poll_interval: float = 4.0,
        progress_callback: Callable[[dict[int, dict]], None] | None = None,
        abort_check: Callable[[], bool] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> dict[int, dict]:
        """Poll GET /uploads until all IDs become ready or failed, or timeout/abort occurs."""
        statuses: dict[int, dict] = {}
        pending = list(dict.fromkeys(upload_ids))
        if not pending:
            return statuses

        deadline = time.monotonic() + max(0.0, timeout_seconds)
        while pending:
            if abort_check and abort_check():
                break

            try:
                batch = pending[:MAX_IDS_PER_REQUEST]
                records = self.list_uploads(ids=batch, limit=len(batch))
            except ReadwiseRateLimitError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wait_for = exc.retry_after if exc.retry_after is not None else poll_interval
                sleep_fn(min(max(0.1, wait_for), remaining))
                continue

            for record in records:
                uid = record.get('id')
                if isinstance(uid, int):
                    statuses[uid] = record

            # Unfinished uploads go to the back so every batch gets its turn.
            pending = pending[len(batch):] + [
                uid
                for uid in batch
                if statuses.get(uid, {}).get('upload_status') not in ('ready', 'failed')
            ]
            if progress_callback:
                progress_callback(dict(statuses))
            if not pending:
                break

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sleep_fn(min(max(0.0, poll_interval), remaining))

        return statuses

    def upload_epub(
        self,
        file_path: str,
        file_name: str,
        shelf: str = 'want_to_read',
        wait_for_processing: bool = True,
        poll_timeout: float = 120.0,
        poll_interval: float = 4.0,
        progress_callback: Callable[[int, int], None] | None = None,
        abort_check: Callable[[], bool] | None = None,
    ) -> dict:
        """Execute the full 3-step (+ optional poll) EPUB upload workflow for one file."""
        if shelf not in VALID_SHELVES:
            raise ReadwiseUploadError(f'Invalid Readwise shelf: {shelf}')
        if not os.path.isfile(file_path):
            raise ReadwiseUploadError(f'EPUB file not found: {file_path}')

        size = os.path.getsize(file_path)
        start_results = self.start_uploads([{'file_name': file_name, 'size': size}])
        start_item = start_results[0]
        if start_item.get('status') != 'created':
            err = start_item.get('error') or {}
            raise ReadwiseUploadError(
                err.get('message') or f'Failed to initiate upload for {file_name}',
                code=err.get('code'),
                details=err.get('details') or [],
            )

        upload_obj = start_item.get('upload') or {}
        upload_id = upload_obj.get('id')
        upload_url = start_item.get('upload_url')
        upload_headers = start_item.get('upload_headers') or {}
        if not isinstance(upload_id, int) or not upload_url:
            raise ReadwiseUploadError('Incomplete upload slot returned by Readwise.')

        self.upload_file_to_s3(
            upload_url=upload_url,
            upload_headers=upload_headers,
            file_path=file_path,
            progress_callback=progress_callback,
            abort_check=abort_check,
        )

        complete_results = self.complete_uploads([{'id': upload_id, 'status': shelf}])
        complete_item = complete_results[0]
        if complete_item.get('status') == 'error':
            err = complete_item.get('error') or {}
            raise ReadwiseUploadError(
                err.get('message') or f'Failed to complete upload for {file_name}',
                code=err.get('code'),
                details=err.get('details') or [],
            )

        final_upload = complete_item.get('upload') or upload_obj
        if wait_for_processing:
            polled = self.poll_uploads(
                [upload_id],
                timeout_seconds=poll_timeout,
                poll_interval=poll_interval,
                abort_check=abort_check,
            )
            if upload_id in polled:
                final_upload = polled[upload_id]

        upload_status = final_upload.get('upload_status') or 'processing'
        if upload_status == 'failed':
            raise ReadwiseUploadError(
                f'Readwise failed to process uploaded EPUB "{file_name}".',
                code='processing_failed',
            )

        return {
            'upload_id': upload_id,
            'file_name': file_name,
            'upload_status': upload_status,
            'shelf': shelf,
            'book': final_upload.get('book'),
        }
