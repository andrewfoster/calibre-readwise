"""Calibre InterfaceAction and background job orchestration for Send to Readwise."""

from __future__ import annotations

from functools import partial
import os
import shutil

from calibre.gui2 import (
    Dispatcher,
    error_dialog,
    info_dialog,
    question_dialog,
    warning_dialog,
)
from calibre.gui2.actions import InterfaceAction
from calibre.gui2.threaded_jobs import ThreadedJob
from calibre.ptempfile import PersistentTemporaryDirectory
from qt.core import QIcon, QMenu, QPixmap, QToolButton

from .api import (
    DEFAULT_API_BASE_URL,
    MAX_BATCH_SIZE,
    SHELF_LABELS,
    SHELF_OPTIONS,
    VALID_SHELVES,
    ReadwiseAPIError,
    ReadwiseAuthError,
    ReadwiseBooksClient,
    ReadwiseRateLimitError,
    ReadwiseUploadError,
)
from .config import prefs
from .exporter import ExportError, export_book_to_epub


def _notify(notifications, fraction: float, message: str) -> None:
    if notifications is None:
        return
    try:
        notifications.put((max(0.0, min(1.0, float(fraction))), message))
    except Exception:
        pass


def _is_aborted(abort) -> bool:
    return bool(abort is not None and abort.is_set())


def run_upload_job(
    db_new_api,
    book_ids: list[int],
    config: dict,
    shelf: str,
    notifications=None,
    abort=None,
    log=None,
) -> dict:
    """Export/convert selected Calibre books to EPUB and upload them to Readwise."""
    if shelf not in VALID_SHELVES:
        shelf = 'want_to_read'

    temp_dir = PersistentTemporaryDirectory(prefix='calibre_readwise_')
    results: list[dict] = []
    completed_uploads: list[tuple[int, dict]] = []
    total = max(1, len(book_ids))

    client = ReadwiseBooksClient(
        access_token=config.get('api_token', ''),
        base_url=config.get('api_base_url') or DEFAULT_API_BASE_URL,
    )
    embed_metadata = bool(config.get('embed_metadata', True))
    wait_for_processing = bool(config.get('wait_for_processing', True))
    poll_timeout = float(config.get('poll_timeout', 120.0))
    poll_interval = float(config.get('poll_interval', 4.0))

    halt_reason: str | None = None

    for idx, book_id in enumerate(book_ids):
        if _is_aborted(abort):
            halt_reason = 'Cancelled by user.'
        if halt_reason is not None:
            mi = db_new_api.get_metadata(book_id)
            title = getattr(mi, 'title', None) or f'Book {book_id}'
            results.append(
                {
                    'book_id': book_id,
                    'title': title,
                    'file_name': '',
                    'converted': False,
                    'epub_path': '',
                    'upload_id': None,
                    'status': 'skipped',
                    'error': halt_reason,
                    'warnings': [],
                    'readwise_book': None,
                }
            )
            continue

        base_fraction = idx / total
        span = (0.85 if wait_for_processing else 1.0) / total

        entry = {
            'book_id': book_id,
            'title': f'Book {book_id}',
            'file_name': '',
            'converted': False,
            'epub_path': '',
            'upload_id': None,
            'status': 'failed',
            'error': None,
            'warnings': [],
            'readwise_book': None,
        }

        try:
            _notify(notifications, base_fraction, f'Preparing book {idx + 1} of {total}...')
            exported = export_book_to_epub(
                db_new_api,
                book_id,
                temp_dir,
                embed_metadata=embed_metadata,
                log=log,
                abort=abort,
            )
            entry['title'] = exported.title
            entry['file_name'] = exported.file_name
            entry['converted'] = exported.converted
            entry['epub_path'] = exported.epub_path
            entry['warnings'] = list(exported.warnings)

            file_size = os.path.getsize(exported.epub_path)
            _notify(
                notifications,
                base_fraction + span * 0.25,
                f'Requesting Readwise upload for "{exported.title}"...',
            )
            start_results = client.start_uploads(
                [{'file_name': exported.file_name, 'size': file_size}]
            )
            start_item = start_results[0]
            if start_item.get('status') != 'created':
                err = start_item.get('error') or {}
                raise ReadwiseUploadError(
                    err.get('message') or f'Failed to initiate upload for "{exported.title}".',
                    code=err.get('code'),
                    details=err.get('details') or [],
                )

            upload_obj = start_item.get('upload') or {}
            upload_id = upload_obj.get('id')
            upload_url = start_item.get('upload_url')
            upload_headers = start_item.get('upload_headers') or {}
            if not isinstance(upload_id, int) or not upload_url:
                raise ReadwiseUploadError('Incomplete upload slot returned by Readwise.')
            entry['upload_id'] = upload_id

            def _on_s3_progress(sent: int, total_bytes: int) -> None:
                pct = (sent / total_bytes) if total_bytes > 0 else 1.0
                _notify(
                    notifications,
                    base_fraction + span * (0.30 + 0.55 * pct),
                    f'Uploading "{exported.title}" ({int(pct * 100)}%)...',
                )

            client.upload_file_to_s3(
                upload_url=upload_url,
                upload_headers=upload_headers,
                file_path=exported.epub_path,
                progress_callback=_on_s3_progress,
                abort_check=lambda: _is_aborted(abort),
            )

            _notify(
                notifications,
                base_fraction + span * 0.90,
                f'Finalizing "{exported.title}" in Readwise...',
            )
            complete_results = client.complete_uploads([{'id': upload_id, 'status': shelf}])
            complete_item = complete_results[0]
            if complete_item.get('status') == 'error':
                err = complete_item.get('error') or {}
                raise ReadwiseUploadError(
                    err.get('message') or f'Failed to complete upload for "{exported.title}".',
                    code=err.get('code'),
                    details=err.get('details') or [],
                )

            final_upload = complete_item.get('upload') or upload_obj
            entry['status'] = final_upload.get('upload_status') or 'processing'
            entry['readwise_book'] = final_upload.get('book')
            if log is not None:
                log.info(
                    f'Uploaded "{exported.title}" ({exported.file_name}) '
                    f'as upload #{upload_id} on shelf "{shelf}".'
                )
            completed_uploads.append((len(results), entry))

        except ReadwiseAuthError as exc:
            entry['status'] = 'failed'
            entry['error'] = exc.message
            halt_reason = f'Authentication error: {exc.message}'
            if log is not None:
                log.error(f'Auth error for book {book_id}: {exc.message}')
        except ReadwiseRateLimitError as exc:
            wait_hint = (
                f' Retry after {int(exc.retry_after)} seconds.'
                if exc.retry_after is not None
                else ''
            )
            msg = f'{exc.message}{wait_hint}'.strip()
            entry['status'] = 'failed'
            entry['error'] = msg
            halt_reason = f'Readwise rate limit reached: {msg}'
            if log is not None:
                log.error(f'Rate limited for book {book_id}: {msg}')
        except (ExportError, ReadwiseUploadError, ReadwiseAPIError) as exc:
            entry['status'] = 'failed'
            entry['error'] = getattr(exc, 'message', None) or str(exc)
            if log is not None:
                log.error(f'Failed for book {book_id} ("{entry["title"]}"): {entry["error"]}')
        except Exception as exc:
            entry['status'] = 'failed'
            entry['error'] = str(exc)
            if log is not None:
                log.exception(f'Unexpected error for book {book_id}: {exc}')

        results.append(entry)

    if wait_for_processing and completed_uploads and not _is_aborted(abort):
        pending_ids = [item['upload_id'] for _, item in completed_uploads if item.get('upload_id')]
        if pending_ids:
            _notify(notifications, 0.88, 'Waiting for Readwise to process uploaded EPUBs...')
            polled = client.poll_uploads(
                pending_ids,
                timeout_seconds=poll_timeout,
                poll_interval=poll_interval,
                abort_check=lambda: _is_aborted(abort),
            )
            for _, item in completed_uploads:
                uid = item.get('upload_id')
                if uid in polled:
                    record = polled[uid]
                    new_status = record.get('upload_status') or item['status']
                    item['status'] = new_status
                    item['readwise_book'] = record.get('book')
                    if new_status == 'failed':
                        item['error'] = 'Readwise reported processing failure for this EPUB.'

    _notify(notifications, 1.0, 'Finished sending books to Readwise.')
    return {
        'shelf': shelf,
        'items': results,
        'temp_dir': temp_dir,
        'aborted': _is_aborted(abort),
    }


class ReadwiseAction(InterfaceAction):
    """Calibre toolbar/menu action for exporting and uploading EPUBs to Readwise."""

    name = 'Send to Readwise'
    action_spec = (
        'Send to Readwise',
        None,
        'Export selected book(s) to EPUB and upload to Readwise Reader / Books',
        None,
    )
    popup_type = QToolButton.ToolButtonPopupMode.MenuButtonPopup
    action_type = 'current'
    dont_add_to = frozenset(['context-menu-device'])

    def genesis(self) -> None:
        icon = self._load_plugin_icon()
        self.qaction.setIcon(icon)
        self.qaction.triggered.connect(self.send_selected_default_shelf)

        self.menu = QMenu(self.gui)
        self.default_action = self.menu.addAction(
            icon, self._default_action_label(), self.send_selected_default_shelf
        )

        self.shelf_menu = self.menu.addMenu('Send to Shelf')
        self.shelf_actions = {}
        for shelf_key, shelf_label in SHELF_OPTIONS:
            act = self.shelf_menu.addAction(
                shelf_label, partial(self.send_selected, shelf=shelf_key)
            )
            self.shelf_actions[shelf_key] = act

        self.menu.addSeparator()
        self.menu.addAction('Configure...', self.show_configuration)
        self.menu.aboutToShow.connect(self._refresh_menu_labels)
        self.qaction.setMenu(self.menu)

    def _load_plugin_icon(self) -> QIcon:
        # Calibre injects `get_icons` into plugin modules when loaded from a zip plugin.
        loader = globals().get('get_icons')
        if callable(loader):
            try:
                icon = loader('images/icon.png', 'Readwise')
                if icon is not None and not icon.isNull():
                    return icon
            except Exception:
                pass
        try:
            resources = self.load_resources(['images/icon.png'])
            raw = resources.get('images/icon.png')
            if raw:
                pixmap = QPixmap()
                if pixmap.loadFromData(raw):
                    return QIcon(pixmap)
        except Exception:
            pass
        return QIcon.ic('sync.png')

    def _get_default_shelf(self) -> str:
        shelf = prefs['default_shelf']
        return shelf if shelf in VALID_SHELVES else 'want_to_read'

    def _default_action_label(self) -> str:
        shelf = self._get_default_shelf()
        label = SHELF_LABELS.get(shelf, 'Want to Read')
        return f'Send to Readwise ({label})'

    def _refresh_menu_labels(self) -> None:
        if hasattr(self, 'default_action'):
            self.default_action.setText(self._default_action_label())

    def show_configuration(self) -> None:
        self.interface_action_base_plugin.do_user_config(self.gui)
        self._refresh_menu_labels()

    def send_selected_default_shelf(self) -> None:
        self.send_selected(shelf=None)

    def send_selected(self, shelf: str | None = None) -> None:
        rows = self.gui.library_view.selectionModel().selectedRows()
        if not rows:
            error_dialog(
                self.gui,
                'No Books Selected',
                'Select one or more books in Calibre to send to Readwise.',
                show=True,
            )
            return

        book_ids = self.gui.library_view.get_selected_ids()
        if not book_ids:
            error_dialog(
                self.gui,
                'No Books Selected',
                'Select one or more books in Calibre to send to Readwise.',
                show=True,
            )
            return

        token = (prefs['api_token'] or '').strip()
        if not token:
            info_dialog(
                self.gui,
                'Readwise Token Required',
                'Please enter your Readwise access token in the plugin settings before uploading.',
                show=True,
            )
            self.show_configuration()
            token = (prefs['api_token'] or '').strip()
            if not token:
                return

        if len(book_ids) > MAX_BATCH_SIZE:
            proceed = question_dialog(
                self.gui,
                'Readwise Hourly Upload Limit',
                f'You selected {len(book_ids)} books, but Readwise limits uploads to '
                f'{MAX_BATCH_SIZE} EPUBs per hour.\n\n'
                'Books beyond the hourly quota may fail with a rate-limit error. Continue anyway?',
            )
            if not proceed:
                return

        target_shelf = shelf if shelf in VALID_SHELVES else self._get_default_shelf()
        config_snapshot = {
            'api_token': token,
            'api_base_url': prefs['api_base_url'] or DEFAULT_API_BASE_URL,
            'embed_metadata': bool(prefs['embed_metadata']),
            'save_converted_epub': bool(prefs['save_converted_epub']),
            'wait_for_processing': bool(prefs['wait_for_processing']),
            'sent_tag': (prefs['sent_tag'] or '').strip(),
        }

        count = len(book_ids)
        noun = 'book' if count == 1 else 'books'
        description = f'Send {count} {noun} to Readwise'
        job = ThreadedJob(
            'calibre_readwise_upload',
            description,
            run_upload_job,
            args=(self.gui.current_db.new_api, book_ids, config_snapshot, target_shelf),
            kwargs={},
            callback=Dispatcher(
                partial(self._on_upload_job_finished, config_snapshot=config_snapshot)
            ),
        )
        self.gui.job_manager.run_threaded_job(job)

    def _on_upload_job_finished(self, job, config_snapshot: dict | None = None) -> None:
        result = getattr(job, 'result', None)
        temp_dir = result.get('temp_dir') if isinstance(result, dict) else None
        try:
            if job.failed:
                self.gui.job_exception(job, dialog_title='Failed to send to Readwise')
                return

            if not isinstance(result, dict):
                return

            cfg = config_snapshot or {}
            save_converted_epub = bool(cfg.get('save_converted_epub', False))
            sent_tag = (cfg.get('sent_tag') or '').strip()
            shelf = result.get('shelf', 'want_to_read')
            shelf_label = SHELF_LABELS.get(shelf, shelf)
            items = result.get('items') or []

            db = self.gui.current_db.new_api
            modified_ids: list[int] = []
            tags_updated = False

            ready_items = []
            processing_items = []
            failed_items = []
            detail_lines: list[str] = []

            for item in items:
                status = item.get('status')
                title = item.get('title') or f"Book {item.get('book_id')}"
                book_id = item.get('book_id')
                warnings = item.get('warnings') or []

                if status in ('ready', 'processing'):
                    if status == 'ready':
                        ready_items.append(item)
                    else:
                        processing_items.append(item)

                    if save_converted_epub and item.get('converted'):
                        epub_path = item.get('epub_path') or ''
                        if epub_path and os.path.isfile(epub_path):
                            try:
                                db.add_format(book_id, 'EPUB', epub_path, replace=False)
                                modified_ids.append(book_id)
                            except Exception as exc:
                                warnings.append(f'Could not save EPUB back to library: {exc}')

                    if sent_tag:
                        try:
                            existing_tags = list(db.field_for('tags', book_id) or ())
                            if sent_tag not in existing_tags:
                                existing_tags.append(sent_tag)
                                db.set_field('tags', {book_id: existing_tags})
                                modified_ids.append(book_id)
                                tags_updated = True
                        except Exception as exc:
                            warnings.append(f'Could not add tag "{sent_tag}": {exc}')

                    line = f'[OK: {status}] {title} ({item.get("file_name", "")})'
                    if warnings:
                        line += ' — Warnings: ' + '; '.join(warnings)
                    detail_lines.append(line)
                else:
                    failed_items.append(item)
                    reason = item.get('error') or 'Unknown error'
                    detail_lines.append(f'[{status.upper()}] {title}: {reason}')

            if modified_ids:
                unique_ids = list(dict.fromkeys(modified_ids))
                self.gui.library_view.model().refresh_ids(unique_ids)
                if tags_updated:
                    self.gui.tags_view.recount()

            succeeded_count = len(ready_items) + len(processing_items)
            det_msg = '\n'.join(detail_lines)

            if succeeded_count > 0 and not failed_items:
                msg = (
                    f'Sent {succeeded_count} book(s) to Readwise (shelf: {shelf_label}).\n'
                    'They will appear in both Readwise Reader and Readwise Books.'
                )
                if processing_items:
                    msg += (
                        f'\n\n{len(processing_items)} upload(s) are still processing on Readwise '
                        'and will appear shortly.'
                    )
                info_dialog(
                    self.gui,
                    'Sent to Readwise',
                    msg,
                    det_msg=det_msg,
                    show=True,
                )
            elif succeeded_count > 0 and failed_items:
                msg = (
                    f'Sent {succeeded_count} book(s) to Readwise (shelf: {shelf_label}), '
                    f'but {len(failed_items)} failed or were skipped.'
                )
                warning_dialog(
                    self.gui,
                    'Partially Sent to Readwise',
                    msg,
                    det_msg=det_msg,
                    show=True,
                )
            else:
                msg = f'Failed to send {len(failed_items)} book(s) to Readwise.'
                error_dialog(
                    self.gui,
                    'Send to Readwise Failed',
                    msg,
                    det_msg=det_msg,
                    show=True,
                )
        finally:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
