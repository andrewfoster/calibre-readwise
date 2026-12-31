"""Configuration persistence and settings widget for the Send to Readwise plugin."""

from __future__ import annotations

from calibre.gui2 import error_dialog, info_dialog
from calibre.utils.config import JSONConfig
from qt.core import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .api import (
    DEFAULT_API_BASE_URL,
    MAX_UPLOADS_PER_HOUR,
    SHELF_OPTIONS,
    VALID_SHELVES,
    ReadwiseAPIError,
    ReadwiseBooksClient,
)

prefs = JSONConfig('plugins/calibre_readwise')
prefs.defaults['api_token'] = ''
prefs.defaults['default_shelf'] = 'want_to_read'
prefs.defaults['embed_metadata'] = True
prefs.defaults['save_converted_epub'] = False
prefs.defaults['wait_for_processing'] = True
prefs.defaults['sent_tag'] = ''
prefs.defaults['api_base_url'] = DEFAULT_API_BASE_URL


class ConfigWidget(QWidget):
    """Preferences widget displayed in Calibre's plugin configuration dialog."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._build_ui()
        self._load_settings()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(12)

        account_group = QGroupBox('Readwise Account', self)
        account_form = QFormLayout(account_group)

        token_row = QHBoxLayout()
        self.token_edit = QLineEdit(self)
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_edit.setPlaceholderText('Paste your Readwise access token')
        self.token_edit.setMinimumWidth(300)
        token_row.addWidget(self.token_edit, 1)

        self.show_token_cb = QCheckBox('Show', self)
        self.show_token_cb.toggled.connect(self._on_toggle_show_token)
        token_row.addWidget(self.show_token_cb)

        self.test_btn = QPushButton('Test Connection', self)
        self.test_btn.clicked.connect(self._on_test_connection)
        token_row.addWidget(self.test_btn)

        account_form.addRow('Access token:', token_row)

        token_help = QLabel(
            'Get your personal access token at '
            '<a href="https://readwise.io/access_token">https://readwise.io/access_token</a>. '
            'Uploaded EPUBs sync automatically to both Readwise Reader and Readwise Books.',
            self,
        )
        token_help.setOpenExternalLinks(True)
        token_help.setWordWrap(True)
        account_form.addRow('', token_help)

        root.addWidget(account_group)

        options_group = QGroupBox('Export & Upload Options', self)
        options_form = QFormLayout(options_group)

        self.shelf_combo = QComboBox(self)
        for shelf_key, shelf_label in SHELF_OPTIONS:
            self.shelf_combo.addItem(shelf_label, shelf_key)
        options_form.addRow('Default shelf:', self.shelf_combo)

        self.embed_metadata_cb = QCheckBox(
            'Embed latest Calibre metadata and cover into exported EPUB', self
        )
        options_form.addRow('', self.embed_metadata_cb)

        self.save_epub_cb = QCheckBox(
            'Save converted EPUB format back to Calibre library', self
        )
        options_form.addRow('', self.save_epub_cb)

        self.wait_processing_cb = QCheckBox(
            'Wait for Readwise to finish processing uploaded EPUBs', self
        )
        options_form.addRow('', self.wait_processing_cb)

        self.sent_tag_edit = QLineEdit(self)
        self.sent_tag_edit.setPlaceholderText('e.g. readwise (leave blank to disable)')
        options_form.addRow('Tag uploaded books in Calibre:', self.sent_tag_edit)

        limits_note = QLabel(
            'Readwise Books API limits: up to 500 MB per EPUB file and '
            f'{MAX_UPLOADS_PER_HOUR} uploads per hour.',
            self,
        )
        limits_note.setWordWrap(True)
        options_form.addRow('', limits_note)

        root.addWidget(options_group)
        root.addStretch(1)

    def _load_settings(self) -> None:
        self.token_edit.setText(prefs['api_token'] or '')
        default_shelf = prefs['default_shelf']
        if default_shelf not in VALID_SHELVES:
            default_shelf = 'want_to_read'
        idx = self.shelf_combo.findData(default_shelf)
        if idx >= 0:
            self.shelf_combo.setCurrentIndex(idx)
        self.embed_metadata_cb.setChecked(bool(prefs['embed_metadata']))
        self.save_epub_cb.setChecked(bool(prefs['save_converted_epub']))
        self.wait_processing_cb.setChecked(bool(prefs['wait_for_processing']))
        self.sent_tag_edit.setText(prefs['sent_tag'] or '')

    def _on_toggle_show_token(self, checked: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        self.token_edit.setEchoMode(mode)

    def _on_test_connection(self) -> None:
        token = self.token_edit.text().strip()
        if not token:
            error_dialog(
                self,
                'Missing Access Token',
                'Please paste your Readwise access token before testing the connection.',
                show=True,
            )
            return

        base_url = prefs['api_base_url'] or DEFAULT_API_BASE_URL
        self.test_btn.setEnabled(False)
        try:
            client = ReadwiseBooksClient(token, base_url=base_url, timeout=20.0)
            client.verify_token()
        except ReadwiseAPIError as exc:
            error_dialog(
                self,
                'Readwise Connection Failed',
                f'Could not verify Readwise Books access:\n\n{exc.message}',
                show=True,
            )
        except Exception as exc:
            error_dialog(
                self,
                'Readwise Connection Failed',
                f'Unexpected error while testing connection:\n\n{exc}',
                show=True,
            )
        else:
            info_dialog(
                self,
                'Readwise Connection Successful',
                'Your Readwise access token is valid and Readwise Books uploads are accessible.',
                show=True,
            )
        finally:
            self.test_btn.setEnabled(True)

    def save_settings(self) -> None:
        prefs['api_token'] = self.token_edit.text().strip()
        shelf = self.shelf_combo.currentData()
        prefs['default_shelf'] = shelf if shelf in VALID_SHELVES else 'want_to_read'
        prefs['embed_metadata'] = bool(self.embed_metadata_cb.isChecked())
        prefs['save_converted_epub'] = bool(self.save_epub_cb.isChecked())
        prefs['wait_for_processing'] = bool(self.wait_processing_cb.isChecked())
        prefs['sent_tag'] = self.sent_tag_edit.text().strip()
