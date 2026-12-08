#!/usr/bin/env python3
"""
reader.py — streaming, extensible PDF text extraction for Sliman Translate.

Programmatic usage:
    from sliman_translate.reader import iter_pages, read_pages

    for page in iter_pages("document.pdf", pages="1-5"):
        print(page.number, page.total, len(page.text))

CLI usage:
    python -m sliman_translate.reader document.pdf
    python -m sliman_translate.reader document.pdf -p 1-5 -o extracted.txt
    python -m sliman_translate.reader encrypted.pdf --password secret

Adding a new format:
    @register
    class TxtReader(BaseReader):
        extensions = (".txt",)
        def iter_pages(self, path: Path) -> Iterator[Page]:
            ...
"""

from __future__ import annotations

import argparse
from abc import ABC, abstractmethod
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import traceback
from typing import ClassVar, Iterator


# ─────────────────────────── errors ───────────────────────────


class ReaderError(Exception):
    """Base class for all recoverable reader failures."""


class UnsupportedFormatError(ReaderError):
    def __init__(self, path: Path, ext: str) -> None:
        super().__init__(f"Unsupported file type '{ext or '<none>'}' for {path}")


class FileAccessError(ReaderError):
    pass


class CorruptedFileError(ReaderError):
    pass


class EncryptedFileError(ReaderError):
    def __init__(self, path: Path) -> None:
        super().__init__(f"{path} is encrypted / password-protected")


class EmptyFileError(ReaderError):
    pass


# ─────────────────────────── data ───────────────────────────


@dataclass(slots=True)
class Page:
    number: int  # 1-based page index
    total: int   # total pages in the document
    text: str


# ─────────────────────────── registry ───────────────────────────

_REGISTRY: list[type[BaseReader]] = []


def register(cls: type[BaseReader]) -> type[BaseReader]:
    _REGISTRY.append(cls)
    return cls


def get_reader(path: str | Path, *, password: str | None = None) -> BaseReader:
    target = Path(path)
    ext = target.suffix.lower()
    for cls in _REGISTRY:
        if ext in cls.extensions:
            return cls(password=password)
    raise UnsupportedFormatError(target, ext)


# ─────────────────────────── base ───────────────────────────


class BaseReader(ABC):
    """One subclass per file type. Must yield lazily, never buffer the whole doc."""

    extensions: ClassVar[tuple[str, ...]] = ()

    def __init__(self, password: str | None = None) -> None:
        self.password = password

    @abstractmethod
    def iter_pages(self, path: Path) -> Iterator[Page]:
        ...


# ─────────────────────────── PDF ───────────────────────────


@register
class PdfReader(BaseReader):
    extensions = (".pdf",)

    @staticmethod
    def _validate(path: Path) -> None:
        if not path.exists():
            raise FileAccessError(f"No such file: {path}")
        if not path.is_file():
            raise FileAccessError(f"Not a regular file: {path}")
        if path.stat().st_size == 0:
            raise EmptyFileError(f"File is empty: {path}")

    def iter_pages(self, path: Path) -> Iterator[Page]:
        self._validate(path)
        try:
            yield from self._iter_pymupdf(path)
            return
        except ImportError:
            pass  # PyMuPDF not installed -> fall back to pypdf

        try:
            yield from self._iter_pypdf(path)
        except ImportError as exc:
            raise ReaderError(
                "pymupdf is required to read PDFs: pip install pymupdf"
            ) from exc

    # -- PyMuPDF backend (primary) ----------------------------------------

    def _iter_pymupdf(self, path: Path) -> Iterator[Page]:
        import fitz  # PyMuPDF — raises ImportError if missing

        try:
            doc = fitz.open(str(path))
        except OSError as exc:
            raise FileAccessError(f"Cannot open {path}: {exc}") from exc
        except Exception as exc:
            raise CorruptedFileError(f"Cannot open {path}: {exc}") from exc

        try:
            if doc.is_encrypted:
                if not doc.authenticate(self.password or ""):
                    raise EncryptedFileError(path)

            total = doc.page_count
            if total == 0:
                raise EmptyFileError(f"No pages in {path}")

            for i in range(total):
                try:
                    text = doc.load_page(i).get_text("text")
                except Exception as exc:
                    print(
                        f"warning: {path}: page {i + 1} could not be extracted ({exc})",
                        file=sys.stderr,
                    )
                    yield Page(i + 1, total, "")
                    continue
                yield Page(i + 1, total, text.strip())
        finally:
            doc.close()

    # -- pypdf backend (fallback) -----------------------------------------

    def _iter_pypdf(self, path: Path) -> Iterator[Page]:
        from pypdf import PdfReader as _PdfReader  # raises ImportError if missing
        from pypdf.errors import PdfReadError

        try:
            reader = _PdfReader(str(path))
        except PdfReadError as exc:
            raise CorruptedFileError(f"Cannot parse {path}: {exc}") from exc
        except OSError as exc:
            raise FileAccessError(f"Cannot open {path}: {exc}") from exc

        if reader.is_encrypted:
            ok = False
            if self.password:
                try:
                    ok = reader.decrypt(self.password) > 0
                except Exception:
                    ok = False
            if not ok:
                raise EncryptedFileError(path)

        try:
            total = len(reader.pages)
        except Exception as exc:
            raise CorruptedFileError(f"Cannot count pages in {path}: {exc}") from exc

        if total == 0:
            raise EmptyFileError(f"No pages in {path}")

        for i in range(total):
            try:
                text = reader.pages[i].extract_text() or ""
            except Exception as exc:
                print(
                    f"warning: {path}: page {i + 1} could not be extracted ({exc})",
                    file=sys.stderr,
                )
                yield Page(i + 1, total, "")
                continue
            yield Page(i + 1, total, text.strip())


# ─────────────────────────── page ranges ───────────────────────────


def parse_page_spec(spec: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            start, end = int(a.strip()), int(b.strip())
        else:
            start = end = int(part)
        if start < 1 or end < start:
            raise ValueError(f"Invalid page range '{part}'")
        ranges.append((start, end))
    if not ranges:
        raise ValueError("Empty page range")
    return ranges


def in_ranges(n: int, ranges: list[tuple[int, int]]) -> bool:
    return any(a <= n <= b for a, b in ranges)


# ─────────────────────────── pipeline API ───────────────────────────


def iter_pages(
    path: str | Path,
    *,
    pages: str | list[tuple[int, int]] | None = None,
    password: str | None = None,
    max_pages: int | None = None,
) -> Iterator[Page]:
    """
    Lazily yield `Page` objects from `path`, applying optional page ranges
    (e.g. "1-3,5") and `max_pages` limits.
    """
    target = Path(path)
    if isinstance(pages, str):
        page_ranges: list[tuple[int, int]] | None = parse_page_spec(pages)
    else:
        page_ranges = pages

    last_needed = max(end for _, end in page_ranges) if page_ranges else None
    reader = get_reader(target, password=password)
    yielded = 0

    for page in reader.iter_pages(target):
        if last_needed is not None and page.number > last_needed:
            break
        if page_ranges is not None and not in_ranges(page.number, page_ranges):
            continue
        if max_pages is not None and yielded >= max_pages:
            break

        yield page
        yielded += 1


def read_pages(
    path: str | Path,
    *,
    pages: str | list[tuple[int, int]] | None = None,
    password: str | None = None,
    max_pages: int | None = None,
    allow_empty_text: bool = False,
) -> list[Page]:
    """
    Read selected pages into memory. Raises `EmptyFileError` when the selected
    pages contain no extractable text unless `allow_empty_text=True`.
    """
    target = Path(path)
    result = list(
        iter_pages(target, pages=pages, password=password, max_pages=max_pages)
    )
    if not result:
        raise EmptyFileError(f"No matching pages found in {target}")
    if not allow_empty_text and not any(p.text for p in result):
        raise EmptyFileError(
            f"{target}: no extractable text found (scanned PDF? needs OCR)"
        )
    return result


# ─────────────────────────── CLI driver ───────────────────────────


def _process_one(
    path: Path,
    page_ranges: list[tuple[int, int]] | None,
    out,
    args: argparse.Namespace,
) -> tuple[int, bool]:
    """Write pages of one file to `out`. Returns (pages_written, any_text)."""
    written = 0
    any_text = False

    for page in iter_pages(
        path,
        pages=page_ranges,
        password=args.password,
        max_pages=args.max_pages,
    ):
        out.write(f"\n{'=' * 20} Page {page.number}/{page.total} {'=' * 20}\n")
        out.write(page.text)
        out.write("\n")
        if out is sys.stdout:
            out.flush()

        written += 1
        if page.text:
            any_text = True

    if (
        args.max_pages is not None
        and written >= args.max_pages
        and not args.quiet
    ):
        print(
            f"note: {path}: stopped after {args.max_pages} page(s) (--max-pages)",
            file=sys.stderr,
        )

    if written and not any_text and not args.quiet:
        print(
            f"warning: {path}: no extractable text (scanned PDF? needs OCR)",
            file=sys.stderr,
        )
    return written, any_text


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m sliman_translate.reader",
        description="Extract text from PDFs page by page.",
        epilog="Supported extensions: "
        + ", ".join(sorted({e for c in _REGISTRY for e in c.extensions})),
    )
    ap.add_argument("files", nargs="+", type=Path, help="input PDF file(s)")
    ap.add_argument("-p", "--pages", help="page range, e.g. 1-3,5 (applied to every file)")
    ap.add_argument("-o", "--output", type=Path, help="write to file instead of stdout")
    ap.add_argument("--password", help="PDF password, if encrypted")
    ap.add_argument("--max-pages", type=int, default=None, help="stop after N pages per file")
    ap.add_argument(
        "--stop-on-error",
        action="store_true",
        help="abort the batch at the first failing file",
    )
    ap.add_argument("-q", "--quiet", action="store_true", help="suppress progress messages")
    ap.add_argument("-v", "--verbose", action="store_true", help="print tracebacks")
    return ap


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    args = build_parser().parse_args(argv)

    try:
        page_ranges = parse_page_spec(args.pages) if args.pages else None
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        out = open(args.output, "w", encoding="utf-8") if args.output else sys.stdout
    except OSError as exc:
        print(f"error: cannot open output {args.output}: {exc}", file=sys.stderr)
        return 2

    total_files = len(args.files)
    total_pages = 0
    processed = 0
    failed: list[tuple[Path, Exception]] = []

    try:
        for idx, path in enumerate(args.files, 1):
            if total_files > 1 and not args.quiet:
                print(f"\n### [{idx}/{total_files}] {path} ###", file=sys.stderr)
            try:
                n, _ = _process_one(path, page_ranges, out, args)
                total_pages += n
                processed += 1
            except ReaderError as exc:
                print(f"error: {path}: {exc}", file=sys.stderr)
                failed.append((path, exc))
                if args.stop_on_error:
                    break
            except MemoryError:
                msg = "out of memory"
                print(f"error: {path}: {msg}", file=sys.stderr)
                failed.append((path, RuntimeError(msg)))
                if args.stop_on_error:
                    break
            except KeyboardInterrupt:
                print("\ninterrupted", file=sys.stderr)
                return 130
            except BrokenPipeError:
                return 0
            except Exception as exc:
                print(
                    f"unexpected error on {path}: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                if args.verbose:
                    traceback.print_exc()
                failed.append((path, exc))
                if args.stop_on_error:
                    break
    finally:
        if args.output is not None:
            out.close()

    if not args.quiet:
        summary = f"\nprocessed {total_pages} page(s) from {processed}/{total_files} file(s)"
        if failed:
            summary += f" — {len(failed)} failed"
        print(summary, file=sys.stderr)

    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
        sys.exit(0)