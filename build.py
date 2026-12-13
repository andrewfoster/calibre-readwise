#!/usr/bin/env python3
"""Package the Send to Readwise Calibre plugin into a distributable zip."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = ROOT_DIR / 'plugin'
DEFAULT_OUTPUT = ROOT_DIR / 'dist' / 'calibre-readwise.zip'

REQUIRED_FILES = [
    'plugin-import-name-calibre_readwise.txt',
    '__init__.py',
    'action.py',
    'api.py',
    'config.py',
    'exporter.py',
    'images/icon.png',
]

EXCLUDED_DIRS = {'__pycache__', '.git', '.pytest_cache'}
EXCLUDED_FILES = {'.DS_Store'}
EXCLUDED_SUFFIXES = ('.pyc', '.pyo')


def build_plugin_zip(output_path: Path = DEFAULT_OUTPUT) -> Path:
    """Validate plugin files and bundle them into a Calibre plugin zip archive."""
    missing = [rel for rel in REQUIRED_FILES if not (PLUGIN_DIR / rel).is_file()]
    if missing:
        raise FileNotFoundError(
            f'Missing required plugin file(s) in {PLUGIN_DIR}: {", ".join(missing)}'
        )

    output_path = output_path.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    packed_files: list[str] = []
    with zipfile.ZipFile(output_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(PLUGIN_DIR):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
            for filename in sorted(filenames):
                if filename in EXCLUDED_FILES or filename.endswith(EXCLUDED_SUFFIXES):
                    continue
                full_path = Path(dirpath) / filename
                rel_path = full_path.relative_to(PLUGIN_DIR).as_posix()
                zf.write(full_path, arcname=rel_path)
                packed_files.append(rel_path)

    size_kb = output_path.stat().st_size / 1024.0
    print(f'Built {output_path} ({size_kb:.1f} KB, {len(packed_files)} files):')
    for rel in packed_files:
        print(f'  - {rel}')
    return output_path


def find_calibre_customize() -> str | None:
    """Locate calibre-customize on PATH or in standard macOS/Linux locations."""
    found = shutil.which('calibre-customize')
    if found:
        return found
    mac_path = Path('/Applications/calibre.app/Contents/MacOS/calibre-customize')
    if mac_path.is_file():
        return str(mac_path)
    return None


def install_plugin(zip_path: Path) -> None:
    exe = find_calibre_customize()
    if not exe:
        raise RuntimeError(
            'Could not find calibre-customize on PATH or at '
            '/Applications/calibre.app/Contents/MacOS/calibre-customize.'
        )
    print(f'Installing plugin via {exe} -a {zip_path}...')
    subprocess.run([exe, '-a', str(zip_path)], check=True)
    print('Plugin installed. Restart Calibre if it is currently running.')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Build (and optionally install) calibre-readwise.')
    parser.add_argument(
        '--output',
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f'Output zip path (default: {DEFAULT_OUTPUT})',
    )
    parser.add_argument(
        '--install',
        action='store_true',
        help='Install the built plugin zip using calibre-customize -a.',
    )
    args = parser.parse_args(argv)

    zip_path = build_plugin_zip(args.output)
    if args.install:
        install_plugin(zip_path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
