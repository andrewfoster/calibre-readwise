"""EPUB export, conversion, and metadata/cover embedding using Calibre APIs."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import shutil
import xml.etree.ElementTree as ET
import zipfile

from calibre.ebooks.metadata.meta import set_metadata
from calibre.utils.config_base import prefs as calibre_prefs
from calibre.utils.ipc.simple_worker import WorkerError, fork_job

from .api import sanitize_epub_filename


class ExportError(Exception):
    """Raised when a Calibre book cannot be exported or converted to EPUB."""


FONT_OBFUSCATION_ALGORITHMS = {
    'http://www.idpf.org/2008/embedding',
    'http://ns.adobe.com/pdf/enc#RC',
}


def _local_name(tag: str) -> str:
    return tag.rsplit('}', 1)[-1] if '}' in tag else tag


def detect_epub_drm(epub_path: str) -> str | None:
    """Return a short DRM description if `epub_path` is DRM-protected, else None."""
    try:
        with zipfile.ZipFile(epub_path, 'r') as zf:
            entries = {name.lower(): name for name in zf.namelist()}

            if 'meta-inf/license.lcpl' in entries:
                return 'Readium LCP DRM'

            if 'meta-inf/rights.xml' in entries:
                rights_raw = zf.read(entries['meta-inf/rights.xml']).decode(
                    'utf-8', errors='ignore'
                )
                if 'ns.adobe.com/adept' in rights_raw:
                    return 'Adobe ADEPT DRM'
                if 'lcp' in rights_raw.lower():
                    return 'Readium LCP DRM'
                return 'DRM rights file (META-INF/rights.xml)'

            if 'meta-inf/encryption.xml' in entries:
                enc_raw = zf.read(entries['meta-inf/encryption.xml'])
                try:
                    root = ET.fromstring(enc_raw)
                except ET.ParseError:
                    return 'DRM-encrypted content (META-INF/encryption.xml)'

                for elem in root.iter():
                    if _local_name(elem.tag) != 'EncryptedData':
                        continue
                    algorithm = None
                    for child in elem.iter():
                        if _local_name(child.tag) == 'EncryptionMethod':
                            algorithm = (child.attrib.get('Algorithm') or '').strip()
                            break
                    if algorithm in FONT_OBFUSCATION_ALGORITHMS:
                        continue
                    serialized = ET.tostring(elem, encoding='unicode')
                    if 'ns.adobe.com/adept' in serialized:
                        return 'Adobe ADEPT DRM'
                    return 'DRM-encrypted content (META-INF/encryption.xml)'
    except zipfile.BadZipFile:
        return None
    return None


@dataclass
class ExportResult:
    """Result of preparing a Calibre book as an EPUB file for upload."""

    book_id: int
    epub_path: str
    file_name: str
    title: str
    authors: list[str]
    converted: bool
    source_format: str
    warnings: list[str] = field(default_factory=list)


def select_source_format(
    available_formats: list[str] | tuple[str, ...],
    preferred_order: list[str] | tuple[str, ...] | None = None,
) -> str | None:
    """Choose EPUB directly if available, else the highest-priority input format."""
    normalized = [fmt.upper() for fmt in available_formats if fmt]
    if not normalized:
        return None
    if 'EPUB' in normalized:
        return 'EPUB'

    order = preferred_order
    if order is None:
        order = calibre_prefs.get('input_format_order') or []
    available_set = set(normalized)
    for fmt in order:
        upper_fmt = str(fmt).upper()
        if upper_fmt in available_set:
            return upper_fmt
    return normalized[0]


def _write_temp_cover(mi, dest_dir: str, book_id: int) -> str | None:
    cover_data = getattr(mi, 'cover_data', None)
    if not cover_data or len(cover_data) < 2 or not cover_data[1]:
        return None
    ext = (cover_data[0] or 'jpg').lower().lstrip('.')
    cover_path = os.path.join(dest_dir, f'cover_{book_id}.{ext}')
    with open(cover_path, 'wb') as handle:
        handle.write(cover_data[1])
    return cover_path


def _embed_metadata_safely(
    epub_path: str, mi, dest_dir: str, book_id: int, log=None
) -> list[str]:
    """Update EPUB metadata/cover on a staging copy before atomically replacing epub_path."""
    warnings: list[str] = []
    meta_path = os.path.join(dest_dir, f'book_{book_id}_meta.epub')
    shutil.copy2(epub_path, meta_path)
    try:
        with open(meta_path, 'r+b') as stream:
            set_metadata(stream, mi, 'epub')
        os.replace(meta_path, epub_path)
    except Exception as exc:
        if os.path.exists(meta_path):
            try:
                os.remove(meta_path)
            except OSError:
                pass
        warning = f'Could not embed updated metadata into EPUB (using original EPUB): {exc}'
        warnings.append(warning)
        if log is not None:
            log.warn(warning)
    return warnings


def export_book_to_epub(
    db_new_api,
    book_id: int,
    dest_dir: str,
    embed_metadata: bool = True,
    log=None,
    abort=None,
) -> ExportResult:
    """Export an existing EPUB or convert another format to EPUB in `dest_dir`."""
    os.makedirs(dest_dir, exist_ok=True)
    mi = db_new_api.get_metadata(book_id, get_cover=True, cover_as_data=True)
    title = getattr(mi, 'title', None) or f'Book {book_id}'
    authors = list(getattr(mi, 'authors', None) or [])

    available = list(db_new_api.formats(book_id, verify_formats=True) or ())
    source_format = select_source_format(available)
    if not source_format:
        raise ExportError(f'Book "{title}" (id={book_id}) has no readable ebook formats.')

    file_name = sanitize_epub_filename(title, authors, book_id=book_id)
    epub_path = os.path.join(dest_dir, f'book_{book_id}.epub')
    warnings: list[str] = []

    if source_format == 'EPUB':
        if log is not None:
            log.info(f'Copying existing EPUB for "{title}"...')
        db_new_api.copy_format_to(book_id, 'EPUB', epub_path)
        converted = False
    else:
        src_path = os.path.join(dest_dir, f'src_{book_id}.{source_format.lower()}')
        db_new_api.copy_format_to(book_id, source_format, src_path)
        cli_args = ['ebook-convert', src_path, epub_path]
        if embed_metadata:
            cover_path = _write_temp_cover(mi, dest_dir, book_id)
            if cover_path:
                cli_args.extend(['--cover', cover_path])

        if log is not None:
            log.info(f'Converting "{title}" from {source_format} to EPUB...')
        try:
            res = fork_job(
                'calibre.ebooks.conversion.cli',
                'main',
                args=(cli_args,),
                no_output=False,
                abort=abort,
            )
        except WorkerError as exc:
            details = getattr(exc, 'orig_tb', '') or str(exc)
            raise ExportError(
                f'EPUB conversion failed for "{title}" ({source_format}): {details}'
            ) from exc
        except Exception as exc:
            raise ExportError(
                f'EPUB conversion failed for "{title}" ({source_format}): {exc}'
            ) from exc

        rc = res.get('result') if isinstance(res, dict) else res
        if rc not in (0, None) or not os.path.isfile(epub_path):
            stdout_stderr = res.get('stdout_stderr') if isinstance(res, dict) else ''
            snippet = (stdout_stderr or '')[-500:]
            raise ExportError(
                f'EPUB conversion failed for "{title}" ({source_format}) '
                f'with exit code {rc}. {snippet}'.strip()
            )
        converted = True

    drm_reason = detect_epub_drm(epub_path)
    if drm_reason:
        raise ExportError(
            f'"{title}" is protected by {drm_reason}. '
            'Readwise Reader and Readwise Books only accept DRM-free EPUB files.'
        )

    if embed_metadata:
        warnings.extend(_embed_metadata_safely(epub_path, mi, dest_dir, book_id, log=log))

    if not os.path.isfile(epub_path) or os.path.getsize(epub_path) == 0:
        raise ExportError(f'Exported EPUB for "{title}" is missing or empty.')

    return ExportResult(
        book_id=book_id,
        epub_path=epub_path,
        file_name=file_name,
        title=title,
        authors=authors,
        converted=converted,
        source_format=source_format,
        warnings=warnings,
    )
