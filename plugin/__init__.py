"""Calibre InterfaceActionBase entrypoint for Send to Readwise."""

from __future__ import annotations

from calibre.customize import InterfaceActionBase


class ReadwisePlugin(InterfaceActionBase):
    """Plugin descriptor registered with Calibre."""

    name = 'Send to Readwise'
    description = (
        'Export or convert selected books to EPUB and upload them to '
        'Readwise Reader and Readwise Books.'
    )
    supported_platforms = ['windows', 'osx', 'linux']
    author = 'calibre-readwise'
    version = (1, 0, 0)
    minimum_calibre_version = (6, 0, 0)
    actual_plugin = 'calibre_plugins.calibre_readwise.action:ReadwiseAction'

    def is_customizable(self) -> bool:
        return True

    def config_widget(self):
        from .config import ConfigWidget

        return ConfigWidget()

    def save_settings(self, config_widget) -> None:
        config_widget.save_settings()
