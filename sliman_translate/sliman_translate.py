"""Main CLI pipeline: PDF -> reader -> splitter -> batch translator -> PDF writer.

Run from the project root so ``sliman_translate/__init__.py`` loads ``.env``:

    python -m sliman_translate.sliman_translate book.pdf
    python -m sliman_translate.sliman_translate book.pdf -o translated_book.pdf --resume
    python -m sliman_translate.sliman_translate book.pdf -w 4 --retries 1 --txt
    python -m sliman_translate.sliman_translate a.pdf b.pdf -o out_pdfs/ --resume
    python -m sliman_translate.sliman_translate book.pdf --source-lang English
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, is_dataclass
import importlib
import inspect
import json
from pathlib import Path
import sys
from typing import Any, Callable

from sliman_translate import batch


class PipelineError(RuntimeError):
    """Raised when a pipeline stage fails or cannot continue safely."""


def _resolve_callable(module_name: str, candidates: tuple[str, ...]) -> Callable[..., Any]:
    """Import ``module_name`` and return the first matching callable."""
    try:
        mod = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        raise PipelineError(
            f"module '{module_name}' not found ({exc}); implement it before running this stage"
        ) from exc

    for attr in candidates:
        fn = getattr(mod, attr, None)
        if callable(fn):
            return fn

    raise PipelineError(
        f"module '{module_name}' does not expose any of: {', '.join(candidates)}"
    )


def _call_adapted(fn: Callable[..., Any], *pos_args: Any, **opt_kwargs: Any) -> Any:
    """Pass only keyword arguments accepted by ``fn``."""
    sig = inspect.signature(fn)
    params = sig.parameters
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs = {
        k: v
        for k, v in opt_kwargs.items()
        if v is not None and (k in params or accepts_var_kw)
    }
    return fn(*pos_args, **kwargs)


def _section_to_dict(item: Any, default_index: int) -> dict[str, Any]:
    if isinstance(item, batch.Section):
        return item.to_dict()
    if isinstance(item, dict):
        return batch.Section.from_dict(item, default_index=default_index).to_dict()
    if is_dataclass(item) and not isinstance(item, type):
        return batch.Section.from_dict(asdict(item), default_index=default_index).to_dict()
    if hasattr(item, "__dict__"):
        return batch.Section.from_dict(vars(item), default_index=default_index).to_dict()
    return batch.Section(index=default_index, text=str(item)).to_dict()


def _extract_and_split(
    pdf_path: Path,
    sections_path: Path,
    *,
    resume: bool = False,
    max_chars: int | None = None,
) -> Path:
    """Run reader.py + splitter.py to produce ``sections_path`` (.sections.jsonl)."""
    if resume and sections_path.exists() and sections_path.stat().st_size > 0:
        print(f"[1/3] Reusing existing sections: {sections_path}", flush=True)
        return sections_path

    sections_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"[1/3] Reading and splitting {pdf_path.name} ...", flush=True)

    # First check if splitter.py handles a PDF path directly.
    raw_sections: Any = None
    try:
        direct_split = _resolve_callable(
            "sliman_translate.splitter",
            ("split_file", "split_pdf", "split_document", "split", "chunk_pdf", "pdf_to_sections"),
        )
    except PipelineError:
        direct_split = None

    if direct_split is not None:
        raw_sections = _call_adapted(
            direct_split,
            pdf_path,
            out_path=sections_path,
            output_path=sections_path,
            max_chars=max_chars,
        )
    else:
        read_fn = _resolve_callable(
            "sliman_translate.reader",
            ("read_pdf", "extract_pdf", "extract_pages", "extract_text", "load_pdf"),
        )
        split_fn = _resolve_callable(
            "sliman_translate.splitter",
            ("split_sections", "split_document", "split_pages", "split_text", "split", "chunk"),
        )
        doc = read_fn(pdf_path)
        raw_sections = _call_adapted(
            split_fn,
            doc,
            max_chars=max_chars,
            out_path=sections_path,
            output_path=sections_path,
        )

    # If the splitter already wrote sections_path and returned a Path/None, keep it.
    if isinstance(raw_sections, (str, Path)) and Path(raw_sections).exists():
        written_path = Path(raw_sections)
        if written_path.resolve() != sections_path.resolve():
            sections_path.write_bytes(written_path.read_bytes())
        return sections_path

    if raw_sections is None and sections_path.exists() and sections_path.stat().st_size > 0:
        return sections_path

    if raw_sections is None:
        raise PipelineError("splitter returned no sections and did not write an output file")

    rows = [_section_to_dict(item, i) for i, item in enumerate(raw_sections)]
    if not rows:
        raise PipelineError(f"no text sections extracted from {pdf_path}")

    with sections_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    print(f"      wrote {len(rows)} section(s) -> {sections_path}", flush=True)
    return sections_path


def _verify_complete(sections_path: Path, translated_path: Path) -> tuple[int, list[int]]:
    """Return ``(expected_count, missing_indices)`` by comparing input and output JSONL."""
    source_sections = batch.load_sections(sections_path)
    expected_indices = [s.index for s in source_sections]
    translated_map = batch._load_existing_translations([translated_path])
    missing = [idx for idx in expected_indices if idx not in translated_map]
    return len(expected_indices), missing


def _write_pdf(
    translated_path: Path,
    pdf_out_path: Path,
    *,
    font_path: Path | None = None,
    title: str | None = None,
) -> Path:
    """Invoke writer.py to render the final translated PDF."""
    pdf_out_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"[3/3] Building PDF -> {pdf_out_path} ...", flush=True)

    write_fn = _resolve_callable(
        "sliman_translate.writer",
        ("write_pdf", "build_pdf", "render_pdf", "create_pdf", "jsonl_to_pdf"),
    )

    sig = inspect.signature(write_fn)
    param_names = list(sig.parameters)
    first_param = param_names[0].lower() if param_names else ""

    # Pass either the JSONL path or parsed TranslatedSection list based on writer signature.
    if first_param in ("sections", "rows", "items", "translated_sections", "records"):
        translated_map = batch._load_existing_translations([translated_path])
        first_arg: Any = [translated_map[i] for i in sorted(translated_map)]
    else:
        first_arg = translated_path

    result = _call_adapted(
        write_fn,
        first_arg,
        pdf_out_path,
        font=font_path,
        font_path=font_path,
        title=title,
    )
    return Path(result) if isinstance(result, (str, Path)) else pdf_out_path


def _resolve_output_pdf(input_path: Path, output_arg: Path | None, multi: bool) -> Path:
    stem = batch._stem_for(input_path)
    if output_arg is None:
        return input_path.with_name(f"{stem}_translated.pdf")
    if multi or output_arg.suffix.lower() != ".pdf":
        return output_arg / f"{stem}_translated.pdf"
    return output_arg


def run_pipeline(
    input_path: Path,
    *,
    output_pdf: Path,
    work_dir: Path,
    client: Any,
    max_workers: int = 4,
    retries: int = 1,
    retry_delay: float = 2.0,
    resume: bool = False,
    write_txt: bool = False,
    skip_pdf: bool = False,
    allow_partial: bool = False,
    max_chars: int | None = None,
    font_path: Path | None = None,
    source_lang: str | None = None,
    target_lang: str | None = None,
) -> int:
    if not input_path.exists():
        raise PipelineError(f"input file not found: {input_path}")

    stem = batch._stem_for(input_path)
    chunks_dir = work_dir / "chunks"
    translated_dir = work_dir / "translated"

    # Stage 1: Extract & split (or accept a pre-split .sections.jsonl directly)
    if input_path.suffix.lower() == ".jsonl":
        sections_path = input_path
        print(f"[1/3] Using provided sections file: {sections_path}", flush=True)
    elif input_path.suffix.lower() == ".pdf":
        sections_path = _extract_and_split(
            input_path,
            chunks_dir / f"{stem}.sections.jsonl",
            resume=resume,
            max_chars=max_chars,
        )
    else:
        raise PipelineError(f"unsupported input file: {input_path}")

    # Stage 2: Batch translate
    print(f"[2/3] Translating sections ({max_workers} worker(s)) ...", flush=True)
    translated_path, failed, abort_error = batch.translate_file(
        sections_path,
        translated_dir,
        client,
        max_workers=max_workers,
        retries=retries,
        retry_delay=retry_delay,
        resume=resume,
        write_txt=write_txt,
        source_lang=source_lang,
        target_lang=target_lang,
    )

    if abort_error is not None:
        print(f"aborted: {abort_error}", file=sys.stderr)
        return 1

    # Hard check before Stage 3 so the PDF never silently drops failed sections.
    expected_count, missing_indices = _verify_complete(sections_path, translated_path)
    if failed or missing_indices:
        missing_preview = ", ".join(str(i) for i in missing_indices[:15])
        if len(missing_indices) > 15:
            missing_preview += ", ..."
        print(
            f"error: translation incomplete for {input_path.name}: "
            f"{len(failed)} failed this run, {len(missing_indices)}/{expected_count} "
            f"section(s) missing [{missing_preview}]",
            file=sys.stderr,
        )
        if not allow_partial:
            print(
                "PDF generation skipped to prevent missing sections. "
                "Re-run the same command with --resume to translate the remaining sections.",
                file=sys.stderr,
            )
            return 1
        print(
            "warning: --allow-partial set; building PDF with missing sections",
            file=sys.stderr,
        )

    if skip_pdf:
        print(f"Done (--no-pdf): {translated_path}", flush=True)
        return 0

    # Stage 3: Build final PDF
    final_pdf = _write_pdf(
        translated_path,
        output_pdf,
        font_path=font_path,
        title=stem.replace("_", " ").strip(),
    )
    print(f"Done: {final_pdf}", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m sliman_translate.sliman_translate",
        description="Translate PDF files end-to-end using Better Call Sliman.",
    )
    ap.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="One or more input .pdf (or pre-split .sections.jsonl) files",
    )
    ap.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output .pdf file (single input) or output directory (multiple inputs)",
    )
    ap.add_argument(
        "--work-dir",
        type=Path,
        default=Path("work"),
        help="Directory for intermediate sections and translated JSONL files (default: work)",
    )
    ap.add_argument(
        "-w",
        "--workers",
        type=int,
        default=4,
        help="Concurrent workers passed to the client and batch pool (default: 4)",
    )
    ap.add_argument(
        "--url",
        default=None,
        help="API base URL, e.g. http://localhost:8080/better-call-sliman/api "
        "(default: SLIMAN_URL from .env)",
    )
    ap.add_argument(
        "--client",
        default=None,
        help="Optional client factory 'module.path:callable'",
    )
    ap.add_argument(
        "--retries",
        type=int,
        default=1,
        help="In-run batch retries per section on failure (default: 1)",
    )
    ap.add_argument(
        "--retry-delay",
        type=float,
        default=2.0,
        help="Seconds to wait before re-queuing a failed section (default: 2.0)",
    )
    ap.add_argument(
        "--max-chars",
        type=int,
        default=None,
        help="Optional max characters per section forwarded to splitter.py",
    )
    ap.add_argument(
        "--font",
        type=Path,
        default=None,
        help="Optional font file path forwarded to writer.py (e.g. fonts/Amiri-Regular.ttf)",
    )
    ap.add_argument(
        "--resume",
        action="store_true",
        help="Reuse existing split chunks and skip already-translated sections",
    )
    ap.add_argument(
        "--txt",
        action="store_true",
        help="Also write a plain-text .translated.txt in the work directory",
    )
    ap.add_argument(
        "--no-pdf",
        action="store_true",
        help="Stop after translation and skip writer.py PDF generation",
    )
    ap.add_argument(
        "--allow-partial",
        action="store_true",
        help="Build the PDF even if some sections failed (not recommended)",
    )
    ap.add_argument(
        "--source-lang",
        default=None,
        help="Source language (forwarded to client as source_language)",
    )
    ap.add_argument(
        "--target-lang",
        default=None,
        help="Optional target language code forwarded if supported by the client",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    multi = len(args.inputs) > 1

    try:
        client = batch.load_client(
            args.client,
            url=args.url,
            max_workers=args.workers,
            source_lang=args.source_lang,
        )
    except batch.BatchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    exit_code = 0
    try:
        for input_path in args.inputs:
            output_pdf = _resolve_output_pdf(input_path, args.output, multi=multi)
            rc = run_pipeline(
                input_path,
                output_pdf=output_pdf,
                work_dir=args.work_dir,
                client=client,
                max_workers=args.workers,
                retries=args.retries,
                retry_delay=args.retry_delay,
                resume=args.resume,
                write_txt=args.txt,
                skip_pdf=args.no_pdf,
                allow_partial=args.allow_partial,
                max_chars=args.max_chars,
                font_path=args.font,
                source_lang=args.source_lang,
                target_lang=args.target_lang,
            )
            if rc != 0:
                exit_code = rc
    except (PipelineError, batch.BatchError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            close_fn()

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())