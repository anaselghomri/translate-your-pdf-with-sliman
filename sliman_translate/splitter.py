#!/usr/bin/env python3
"""
splitter.py — clean reader.Page stream + balanced chunking -> list[Section].

Pipeline per document:
    reader.Page[*]
      -> PageCleaner        (per-page clean + cross-page join)
      -> CleanSpan[*]       (text, page_start, page_end)
      -> concatenate + boundary-aware split with balanced target
      -> list[Section]      (index, page_start, page_end, text)

Programmatic usage:
    from sliman_translate.splitter import split_file, split_pages, reassemble

    sections = split_file("document.pdf", max_chars=2000)

CLI usage:
    python -m sliman_translate.splitter document.pdf
    python -m sliman_translate.splitter document.pdf -o chunks/ --max-chars 1800
    python -m sliman_translate.splitter --reassemble chunks/document.sections.jsonl -o out.txt
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import sys
import traceback
from typing import Iterable, Iterator

try:
    from . import reader
except ImportError:
    import reader  # type: ignore[no-redef]


# ─────────────────────────── errors ───────────────────────────


class SplitterError(Exception):
    """Base class for splitter failures."""


class InvalidConfigError(SplitterError):
    pass


class PackageFormatError(SplitterError):
    pass


# ─────────────────────────── output contract ───────────────────────────


@dataclass(slots=True)
class Section:
    index: int       # 1-based section number
    page_start: int  # first source page included
    page_end: int    # last source page included
    text: str        # cleaned chunk ready for SlimanTranslator.submit()


# ─────────────────────────── per-page cleaning ───────────────────────────

# TOC dot leaders: ". . . ." or "......" -> single space
_DOT_LEADERS = re.compile(r"(?:\.\s*){3,}")
# Trailing isolated page number (1-4 digits on its own last line)
_TRAILING_NUM = re.compile(r"\n\s*(\d{1,4})\s*$")
# Rejoin hyphenated wraps between letters: "trou-\nbleshooting" -> "troubleshooting"
_HYPHEN_WRAP = re.compile(r"([^\W\d_])-\n([^\W\d_])")
# 3+ blank lines -> paragraph break
_MULTI_BLANK = re.compile(r"\n{3,}")


def clean_page_text(text: str, page_number: int) -> str:
    """Per-page normalizations. No cross-page state lives here."""
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _DOT_LEADERS.sub(" ", text)
    text = _HYPHEN_WRAP.sub(r"\1\2", text)

    # Strip an isolated trailing page number matching this page (or earlier,
    # accounting for unnumbered cover / front-matter pages).
    text = text.rstrip()
    m = _TRAILING_NUM.search(text)
    if m:
        n = int(m.group(1))
        if 1 <= n <= page_number:
            text = text[: m.start()]

    text = _MULTI_BLANK.sub("\n\n", text)
    return text.strip()


# ─────────────────────────── cross-page joining ───────────────────────────

_TERMINAL = (".", "!", "?", '"', "'", ")", "]", "»", "”")  # NOT : or ;


def _ends_terminated(text: str) -> bool:
    s = text.rstrip()
    return bool(s) and s[-1] in _TERMINAL


def _starts_lowercase(text: str) -> bool:
    s = text.lstrip()
    return bool(s) and s[0].islower()


def _should_join(prev: str, nxt: str) -> bool:
    """Join mid-sentence page breaks: prev ends un-punctuated, next starts lowercase."""
    return bool(prev) and bool(nxt) and (not _ends_terminated(prev)) and _starts_lowercase(nxt)


@dataclass(slots=True)
class CleanSpan:
    text: str
    page_start: int
    page_end: int


class PageCleaner:
    """Consumes Pages, emits CleanSpans. Holds 1-page lookahead for join decisions."""

    def __init__(self) -> None:
        self._pending: CleanSpan | None = None

    def feed(self, page: reader.Page) -> Iterator[CleanSpan]:
        clean = clean_page_text(page.text, page.number)
        if not clean:
            return
        if self._pending is None:
            self._pending = CleanSpan(clean, page.number, page.number)
            return
        prev = self._pending
        if _should_join(prev.text, clean):
            joined = prev.text.rstrip() + " " + clean.lstrip()
            self._pending = CleanSpan(joined, prev.page_start, page.number)
        else:
            yield prev
            self._pending = CleanSpan(clean, page.number, page.number)

    def flush(self) -> Iterator[CleanSpan]:
        if self._pending is not None:
            yield self._pending
            self._pending = None


# ─────────────────────────── boundary hierarchy ───────────────────────────

# Strict fallback: paragraph, then line, then sentence, then word boundary.
_BOUNDARIES = ("\n\n", "\n", ". ", "? ", "! ", " ")


def _closest(sep: str, text: str, pref: int, lo: int, hi: int) -> int | None:
    """Closest occurrence of `sep` to `pref` whose end index lies in (lo, hi]."""
    bwd_hi = min(pref + len(sep) - 1, hi)
    bwd = text.rfind(sep, lo, bwd_hi)
    fwd = text.find(sep, max(lo, pref), hi)
    cands: list[int] = []
    if bwd != -1:
        cands.append(bwd + len(sep))
    if fwd != -1:
        cands.append(fwd + len(sep))
    if not cands:
        return None
    # Prefer closest to pref; tie -> larger (fill more)
    return min(cands, key=lambda c: (abs(c - pref), -c))


def _find_cut(text: str, start: int, target: int, hard_max: int) -> int:
    """
    End index for a chunk starting at `start`.
    Prefers a clean boundary within [start + 50% of target, start + hard_max]
    so a nearby paragraph break cannot slice off a tiny header chunk.
    """
    total_len = len(text)
    max_end = min(start + hard_max, total_len)
    if max_end >= total_len:
        return total_len

    pref = min(start + target, max_end)
    min_cut = start + max(1, target // 2)

    # Pass 1: clean boundary inside the balanced window
    for sep in _BOUNDARIES:
        cut = _closest(sep, text, pref, min_cut, max_end)
        if cut is not None and cut > start:
            return cut

    # Pass 2: fallback to full window if no boundary existed in the second half
    for sep in _BOUNDARIES:
        cut = _closest(sep, text, pref, start + 1, max_end)
        if cut is not None and cut > start:
            return cut

    # Nothing clean in window — hard cap
    return max_end


# ─────────────────────────── balanced chunking ───────────────────────────


def _chunk_spans(spans: list[CleanSpan], max_chars: int) -> list[Section]:
    """
    Concatenate spans with paragraph separators, then split with a
    re-balancing target so worker waves finish evenly.
    """
    parts: list[str] = []
    offsets: list[tuple[int, int, int]] = []  # (offset, page_start, page_end)
    total_len = 0

    for s in spans:
        if not s.text:
            continue
        if parts:  # paragraph break between non-joined pages
            parts.append("\n\n")
            total_len += 2
        offsets.append((total_len, s.page_start, s.page_end))
        parts.append(s.text)
        total_len += len(s.text)

    if not offsets:
        return []
    text = "".join(parts)

    def pages_at(offset: int) -> tuple[int, int]:
        """(page_start, page_end) of the CleanSpan containing `offset`."""
        lo, hi = 0, len(offsets) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if offsets[mid][0] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return offsets[lo][1], offsets[lo][2]

    sections: list[Section] = []
    start = 0
    while start < total_len:
        # Advance past leading whitespace left by the previous cut
        while start < total_len and text[start].isspace():
            start += 1
        if start >= total_len:
            break

        # Re-balance on every iteration: n_remaining chunks left, target per chunk.
        remaining = total_len - start
        n_remaining = max(1, (remaining + max_chars - 1) // max_chars)
        target = remaining // n_remaining

        end = _find_cut(text, start, target, max_chars)
        if end <= start:
            end = min(start + max_chars, total_len)

        raw_chunk = text[start:end]
        chunk_text = raw_chunk.strip()
        if chunk_text:
            lead = len(raw_chunk) - len(raw_chunk.lstrip())
            trail = len(raw_chunk) - len(raw_chunk.rstrip())
            ps, _ = pages_at(start + lead)
            _, pe = pages_at(end - 1 - trail)
            sections.append(
                Section(
                    index=len(sections) + 1,
                    page_start=ps,
                    page_end=pe,
                    text=chunk_text,
                )
            )
        start = end

    # Merge a tiny tail back if it stays safely under the cap.
    if len(sections) >= 2:
        last, prev = sections[-1], sections[-2]
        joiner = " " if _should_join(prev.text, last.text) else "\n\n"
        combined = len(prev.text) + len(joiner) + len(last.text)
        if len(last.text) < max_chars * 0.25 and combined <= max_chars:
            prev.text = prev.text + joiner + last.text
            prev.page_end = last.page_end
            sections.pop()

    for i, s in enumerate(sections, 1):
        s.index = i

    return sections


# ─────────────────────────── public API ───────────────────────────


def split_pages(pages: Iterable[reader.Page], max_chars: int = 2000) -> list[Section]:
    """Clean + chunk a stream of reader.Page into ordered Sections."""
    if max_chars < 100:
        raise InvalidConfigError(f"max_chars must be >= 100, got {max_chars}")

    cleaner = PageCleaner()
    spans: list[CleanSpan] = []
    for page in pages:
        spans.extend(cleaner.feed(page))
    spans.extend(cleaner.flush())
    return _chunk_spans(spans, max_chars)


def split_file(
    path: str | Path,
    *,
    max_chars: int = 2000,
    pages: str | list[tuple[int, int]] | None = None,
    password: str | None = None,
    max_pages: int | None = None,
) -> list[Section]:
    """Read, clean, and split a PDF file into ordered Sections."""
    page_stream = reader.iter_pages(
        path,
        pages=pages,
        password=password,
        max_pages=max_pages,
    )
    return split_pages(page_stream, max_chars=max_chars)


# ─────────────────────────── JSONL round-trip ───────────────────────────


def section_to_json(s: Section, source: str = "") -> str:
    d = asdict(s)
    if source:
        d["source"] = source  # extra field, ignored by read_package
    return json.dumps(d, ensure_ascii=False)


def write_package(sections: Iterable[Section], path: str | Path, source: str = "") -> None:
    """Write Sections to a UTF-8 JSONL file."""
    with open(path, "w", encoding="utf-8") as f:
        for s in sections:
            f.write(section_to_json(s, source=source))
            f.write("\n")


def read_package(path: str | Path) -> list[Section]:
    """Load Sections from a JSONL file, ordered by index."""
    sections: list[Section] = []
    with open(path, "r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise PackageFormatError(f"line {line_no}: bad JSON: {exc}") from exc
            for key in ("index", "page_start", "page_end", "text"):
                if key not in obj:
                    raise PackageFormatError(f"line {line_no}: missing '{key}'")
            sections.append(
                Section(
                    index=int(obj["index"]),
                    page_start=int(obj["page_start"]),
                    page_end=int(obj["page_end"]),
                    text=str(obj["text"]),
                )
            )
    sections.sort(key=lambda s: s.index)
    for i, s in enumerate(sections, 1):
        s.index = i
    return sections


def reassemble(sections: Iterable[Section]) -> str:
    """Join Section texts back to one document (paragraph-separated)."""
    ordered = sorted(sections, key=lambda s: s.index)
    return "\n\n".join(s.text for s in ordered if s.text)


# ─────────────────────────── CLI ───────────────────────────


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m sliman_translate.splitter",
        description="Clean & chunk PDF text into balanced, ordered Sections.",
    )
    ap.add_argument("inputs", nargs="*", type=Path, help="input PDF file(s)")
    ap.add_argument(
        "-o",
        "--output",
        type=Path,
        help="output directory for JSONL files (omit to preview on stdout), or file for --reassemble",
    )
    ap.add_argument("-p", "--pages", help="page range, e.g. 1-3,5")
    ap.add_argument("--password", help="PDF password, if encrypted")
    ap.add_argument("--max-pages", type=int, default=None, help="stop after N pages per file")
    ap.add_argument(
        "--max-chars",
        type=int,
        default=2000,
        help="hard cap on Section size in characters (default 2000)",
    )
    ap.add_argument("--stop-on-error", action="store_true")
    ap.add_argument("--reassemble", type=Path, metavar="PKG", help="reassemble a JSONL package")
    ap.add_argument("-v", "--verbose", action="store_true")
    return ap


def _print_preview(path: Path, sections: list[Section]) -> None:
    print(f"=== {path} ({len(sections)} sections) ===")
    for s in sections:
        page_label = (
            f"p.{s.page_start}" if s.page_start == s.page_end else f"p.{s.page_start}-{s.page_end}"
        )
        first_line = s.text.splitlines()[0][:70]
        print(f"  [{s.index}] {page_label:<7} | {len(s.text):>4} chars | {first_line!r}")


def _run_split(args: argparse.Namespace) -> int:
    if args.max_chars < 100:
        print(f"error: --max-chars must be >= 100, got {args.max_chars}", file=sys.stderr)
        return 2

    if args.output is not None:
        try:
            args.output.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"error: cannot create {args.output}: {exc}", file=sys.stderr)
            return 2

    total = 0
    processed = 0
    failed: list[tuple[Path, Exception]] = []

    for path in args.inputs:
        try:
            sections = split_file(
                path,
                max_chars=args.max_chars,
                pages=args.pages,
                password=args.password,
                max_pages=args.max_pages,
            )
            if not sections:
                print(
                    f"warning: {path}: no extractable text (scanned PDF? needs OCR)",
                    file=sys.stderr,
                )
            if args.output is not None:
                out = args.output / f"{path.stem}.sections.jsonl"
                write_package(sections, out, source=str(path))
            else:
                _print_preview(path, sections)
            total += len(sections)
            processed += 1
        except (reader.ReaderError, SplitterError, ValueError) as exc:
            print(f"error: {path}: {exc}", file=sys.stderr)
            failed.append((path, exc))
            if args.stop_on_error:
                break
        except KeyboardInterrupt:
            print("\ninterrupted", file=sys.stderr)
            return 130
        except BrokenPipeError:
            return 0
        except Exception as exc:
            print(f"unexpected error on {path}: {type(exc).__name__}: {exc}", file=sys.stderr)
            if args.verbose:
                traceback.print_exc()
            failed.append((path, exc))
            if args.stop_on_error:
                break

    if args.output is not None:
        print(
            f"wrote {total} Section(s) from {processed}/{len(args.inputs)} file(s) to {args.output}/",
            file=sys.stderr,
        )
    else:
        print(
            f"\npreviewed {total} Section(s) from {processed}/{len(args.inputs)} file(s)",
            file=sys.stderr,
        )
    return 1 if failed else 0


def _run_reassemble(args: argparse.Namespace) -> int:
    if args.output is None:
        print("error: --reassemble requires -o/--output <file.txt>", file=sys.stderr)
        return 2
    try:
        sections = read_package(args.reassemble)
    except FileNotFoundError:
        print(f"error: {args.reassemble} not found", file=sys.stderr)
        return 1
    except (OSError, PackageFormatError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        args.output.write_text(reassemble(sections), encoding="utf-8")
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"reassembled {len(sections)} Section(s) -> {args.output}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    args = build_parser().parse_args(argv)
    if args.reassemble is not None:
        return _run_reassemble(args)
    if not args.inputs:
        print("error: no input files", file=sys.stderr)
        return 2
    return _run_split(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
        sys.exit(0)