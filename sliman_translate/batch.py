"""Batch translation runner for extracted PDF sections.

CLI examples:
    python -m sliman_translate.batch out_chunks/book.sections.jsonl -o out_translated --txt
    python -m sliman_translate.batch book.pdf -o out_translated --resume
    python -m sliman_translate.batch book.pdf --url http://localhost:8080/better-call-sliman/api -o out_translated
    python -m sliman_translate.batch book.pdf --client mymod:make_client -o out_translated --retries 1
    python -m sliman_translate.batch book.pdf --source-lang English -o out_translated
"""

from __future__ import annotations

import argparse
from collections import deque
import concurrent.futures
from dataclasses import dataclass, field
import importlib
import inspect
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable


class BatchError(RuntimeError):
    """Fatal error that aborts a batch translation run."""


@dataclass(slots=True)
class Section:
    index: int
    text: str
    title: str = ""
    page_start: int | None = None
    page_end: int | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any], default_index: int = 0) -> Section:
        known = {
            "index",
            "id",
            "text",
            "content",
            "source_text",
            "title",
            "heading",
            "page_start",
            "page_end",
            "meta",
        }
        index = int(data.get("index", data.get("id", default_index)))
        text = str(
            data.get("text")
            if data.get("text") is not None
            else data.get("source_text", data.get("content", ""))
        )
        title = str(data.get("title") or data.get("heading") or "")
        page_start = data.get("page_start")
        page_end = data.get("page_end")
        meta = dict(data.get("meta") or {})
        for k, v in data.items():
            if k not in known:
                meta[k] = v
        return cls(
            index=index,
            text=text,
            title=title,
            page_start=int(page_start) if page_start is not None else None,
            page_end=int(page_end) if page_end is not None else None,
            meta=meta,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "index": self.index,
            "text": self.text,
            "title": self.title,
            "page_start": self.page_start,
            "page_end": self.page_end,
        }
        if self.meta:
            out["meta"] = self.meta
        return out


@dataclass(slots=True)
class TranslatedSection:
    index: int
    source_text: str
    translated_text: str
    title: str = ""
    page_start: int | None = None
    page_end: int | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TranslatedSection:
        return cls(
            index=int(data["index"]),
            source_text=str(data.get("source_text", data.get("text", ""))),
            translated_text=str(
                data.get("translated_text", data.get("translation", ""))
            ),
            title=str(data.get("title") or ""),
            page_start=(
                int(data["page_start"])
                if data.get("page_start") is not None
                else None
            ),
            page_end=(
                int(data["page_end"]) if data.get("page_end") is not None else None
            ),
            meta=dict(data.get("meta") or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "index": self.index,
            "title": self.title,
            "page_start": self.page_start,
            "page_end": self.page_end,
            "source_text": self.source_text,
            "translated_text": self.translated_text,
        }
        if self.meta:
            out["meta"] = self.meta
        return out


def _call_with_supported_kwargs(
    fn: Callable[..., Any],
    *args: Any,
    url: str | None = None,
    max_workers: int | None = None,
    **extra: Any,
) -> Any:
    """Call ``fn`` passing only keyword arguments accepted by its signature."""
    sig = inspect.signature(fn)
    params = sig.parameters
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )

    kwargs: dict[str, Any] = {}

    if url is not None:
        for name in ("base_url", "url", "api_url", "endpoint"):
            if name in params:
                kwargs[name] = url
                break
        else:
            if accepts_var_kw:
                kwargs["base_url"] = url

    if max_workers is not None:
        for name in ("max_workers", "workers", "concurrency", "max_concurrency"):
            if name in params:
                kwargs[name] = max_workers
                break
        else:
            if accepts_var_kw:
                kwargs["max_concurrency"] = max_workers

    for key, value in extra.items():
        if value is None:
            continue
        if key in params or accepts_var_kw:
            kwargs[key] = value

    return fn(*args, **kwargs)


def _is_auth_error(exc: Exception) -> bool:
    """Detect credential/auth failures that must not be retried."""
    cls_name = type(exc).__name__.lower()
    if "auth" in cls_name or "credential" in cls_name:
        return True
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "invalid username or password",
            "missing credentials",
            "unauthorized",
            "locked out",
            "lockout",
            "401",
        )
    )


def _import_target(spec: str) -> Any:
    """Resolve ``--client``: ``module:attribute``, or a bare ``module`` exposing ``SlimanTranslator``."""
    mod_name, has_attr, attr_name = spec.partition(":")
    if not has_attr:
        attr_name = "SlimanTranslator"
    try:
        mod = importlib.import_module(mod_name)
    except Exception as exc:
        raise BatchError(f"could not import client module {mod_name!r}: {exc}") from exc
    if not hasattr(mod, attr_name):
        hint = "" if has_attr else "; use 'module.path:ClassName'"
        raise BatchError(f"module {mod_name!r} has no attribute {attr_name!r}{hint}")
    return getattr(mod, attr_name)


def _resolve_default_client_cls() -> Any | None:
    """Return ``SlimanTranslator`` from ``sliman_translate.client`` (or a flat ``client.py``)."""
    for mod_name in ("sliman_translate.client", "client"):
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError:
            continue
        cls = getattr(mod, "SlimanTranslator", None)
        if cls is not None:
            return cls
    return None


def load_client(
    client_spec: str | None = None,
    *,
    url: str | None = None,
    max_workers: int | None = None,
    source_lang: str | None = None,
    **client_kwargs: Any,
) -> Any:
    """Instantiate the translation client.

    Without ``client_spec`` this uses ``SlimanTranslator``. ``source_lang`` is passed to the
    constructor as ``source_language`` only if it accepts that keyword (the per-call path in
    ``_translate_one`` handles clients that take it on ``translate()`` instead).
    """

    def build(target: Any) -> Any:
        return _call_with_supported_kwargs(
            target,
            url=url,
            max_workers=max_workers,
            source_language=source_lang,
            **client_kwargs,
        )

    if client_spec:
        target = _import_target(client_spec)
        return build(target) if callable(target) else target

    default_cls = _resolve_default_client_cls()
    if default_cls is not None:
        return build(default_cls)

    # Legacy fallbacks, tried only if SlimanTranslator isn't importable.
    candidates = (
        ("sliman_translate.client", ("SlimanClient", "Client", "make_client", "create_client")),
        ("sliman_client", ("SlimanClient", "Client", "make_client")),
        ("better_call_sliman", ("SlimanClient", "Client", "make_client")),
    )
    last_err: Exception | None = None
    for mod_name, attr_names in candidates:
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            last_err = exc
            continue
        for attr in attr_names:
            target = getattr(mod, attr, None)
            if callable(target):
                return build(target)

    raise BatchError(
        "default client 'SlimanTranslator' not found in sliman_translate.client "
        "(legacy names in sliman_client / better_call_sliman also missing); "
        f"pass --client module:ClassName ({last_err})"
    )


def _extract_translation_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("translated_text", "translation", "text", "output"):
            if key in result and result[key] is not None:
                return str(result[key])
    for attr in ("translated_text", "translation", "text", "output"):
        val = getattr(result, attr, None)
        if val is not None:
            return str(val)
    raise TypeError(f"unsupported client return type: {type(result).__name__}")


def _translate_one(
    client: Any,
    section: Section,
    *,
    source_lang: str | None = None,
    target_lang: str | None = None,
) -> str:
    if not section.text.strip():
        return ""

    fn: Callable[..., Any] | None = None
    for method_name in ("translate", "translate_text", "translate_section"):
        cand = getattr(client, method_name, None)
        if callable(cand):
            fn = cand
            break
    if fn is None and callable(client):
        fn = client
    if fn is None:
        raise BatchError(
            f"client {type(client).__name__} exposes no translate/translate_text method"
        )

    raw = _call_with_supported_kwargs(
        fn,
        section.text,
        source_lang=source_lang,
        target_lang=target_lang,
        src_lang=source_lang,
        tgt_lang=target_lang,
        source_language=source_lang,  # SlimanTranslator.translate(text, *, source_language=...)
    )
    return _extract_translation_text(raw)


def _stem_for(path: Path) -> str:
    name = path.name
    for suffix in (".sections.jsonl", ".translated.jsonl"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return path.stem


def _load_sections_from_jsonl(path: Path) -> list[Section]:
    sections: list[Section] = []
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise BatchError(
                    f"invalid JSON in {path} line {line_no}: {exc}"
                ) from exc
            sections.append(Section.from_dict(record, default_index=len(sections)))
    return sections


def _load_sections_from_pdf(path: Path) -> list[Section]:
    """Load and split a PDF using sibling extraction/chunking modules."""
    for mod_name, fn_names in (
        ("sliman_translate.chunker", ("chunk_pdf", "split_pdf", "pdf_to_sections")),
        ("sliman_translate.splitter", ("split_pdf", "chunk_pdf", "pdf_to_sections")),
        ("sliman_translate.sections", ("extract_sections", "pdf_to_sections")),
    ):
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError:
            continue
        for fn_name in fn_names:
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                raw_sections = fn(path)
                return [
                    s
                    if isinstance(s, Section)
                    else Section.from_dict(
                        s if isinstance(s, dict) else vars(s), default_index=i
                    )
                    for i, s in enumerate(raw_sections)
                ]

    raise BatchError(
        f"cannot process PDF directly ({path.name}): no PDF-to-sections helper found "
        "in sliman_translate.{chunker,splitter,sections}; pass a .sections.jsonl file instead"
    )


def load_sections(path: Path) -> list[Section]:
    if not path.exists():
        raise BatchError(f"input file not found: {path}")
    if path.suffix.lower() == ".jsonl":
        return _load_sections_from_jsonl(path)
    if path.suffix.lower() == ".pdf":
        return _load_sections_from_pdf(path)
    raise BatchError(f"unsupported input file type: {path.suffix} ({path})")


def _load_existing_translations(paths: list[Path]) -> dict[int, TranslatedSection]:
    done: dict[int, TranslatedSection] = {}
    for p in paths:
        if not p.exists():
            continue
        with p.open("r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ts = TranslatedSection.from_dict(json.loads(line))
                except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                    continue
                done[ts.index] = ts
    return done


def _atomic_write_jsonl(path: Path, rows: list[TranslatedSection]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row.to_dict(), ensure_ascii=False) + "\n")
    os.replace(tmp_path, path)


def _atomic_write_txt(path: Path, rows: list[TranslatedSection]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        for i, row in enumerate(rows):
            if i > 0:
                fh.write("\n\n")
            if row.title:
                fh.write(f"## {row.title}\n\n")
            fh.write(row.translated_text.strip())
        fh.write("\n")
    os.replace(tmp_path, path)


def translate_sections(
    sections: list[Section],
    client: Any,
    *,
    already_done: dict[int, TranslatedSection] | None = None,
    max_workers: int = 4,
    retries: int = 1,
    retry_delay: float = 2.0,
    source_lang: str | None = None,
    target_lang: str | None = None,
    on_complete: Callable[[TranslatedSection], None] | None = None,
) -> tuple[list[TranslatedSection], list[tuple[Section, Exception]], BatchError | None]:
    """Translate ``sections`` concurrently, skipping indices present in ``already_done``.

    ``retries`` is the total in-run attempt cap per section (default 1, meaning
    rely on the client's own retry loop without a second batch-level retry wave).
    """
    results: dict[int, TranslatedSection] = dict(already_done or {})
    failed: list[tuple[Section, Exception]] = []
    abort_error: BatchError | None = None

    pending = [sec for sec in sections if sec.index not in results]
    total = len(sections)
    max_attempts = max(1, retries)
    worker_count = max(1, max_workers)

    queue: deque[tuple[Section, int]] = deque((sec, 1) for sec in pending)
    in_flight: dict[concurrent.futures.Future[str], tuple[Section, int]] = {}

    def _schedule_failure(sec: Section, exc: Exception, phase: str) -> None:
        nonlocal abort_error
        if _is_auth_error(exc):
            print(
                f"error: authentication failure on section {sec.index}: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            failed.append((sec, exc))
            abort_error = BatchError(f"authentication failed: {exc}")
            return

        attempt = int(phase.split("/", 1)[0])
        if attempt < max_attempts:
            print(
                f"warning: section {sec.index} failed ({phase}): "
                f"{type(exc).__name__}: {exc}; retrying",
                file=sys.stderr,
            )
            if retry_delay > 0:
                time.sleep(retry_delay)
            queue.append((sec, attempt + 1))
        else:
            print(
                f"error: section {sec.index} failed permanently ({phase}): "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            failed.append((sec, exc))

    if pending:
        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
            while (queue or in_flight) and abort_error is None:
                while queue and len(in_flight) < worker_count and abort_error is None:
                    sec, attempt = queue.popleft()
                    fut = pool.submit(
                        _translate_one,
                        client,
                        sec,
                        source_lang=source_lang,
                        target_lang=target_lang,
                    )
                    in_flight[fut] = (sec, attempt)

                if not in_flight:
                    break

                done, _ = concurrent.futures.wait(
                    in_flight,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for fut in done:
                    sec, attempt = in_flight.pop(fut)
                    try:
                        translated_text = fut.result()
                    except Exception as exc:
                        _schedule_failure(sec, exc, f"{attempt}/{max_attempts}")
                        if abort_error is not None:
                            queue.clear()
                            for pending_fut in list(in_flight):
                                pending_fut.cancel()
                            break
                    else:
                        ts = TranslatedSection(
                            index=sec.index,
                            source_text=sec.text,
                            translated_text=translated_text,
                            title=sec.title,
                            page_start=sec.page_start,
                            page_end=sec.page_end,
                            meta=sec.meta,
                        )
                        results[sec.index] = ts
                        if on_complete is not None:
                            on_complete(ts)
                        print(
                            f"  [{len(results)}/{total}] translated section {sec.index}",
                            flush=True,
                        )

    ordered = [results[idx] for idx in sorted(results)]
    return ordered, failed, abort_error


def translate_file(
    input_path: Path,
    out_dir: Path,
    client: Any,
    *,
    max_workers: int = 4,
    retries: int = 1,
    retry_delay: float = 2.0,
    resume: bool = False,
    write_txt: bool = False,
    source_lang: str | None = None,
    target_lang: str | None = None,
) -> tuple[Path, list[tuple[Section, Exception]], BatchError | None]:
    """Translate a single ``.sections.jsonl`` or ``.pdf`` file into ``out_dir``."""
    t0 = time.monotonic()
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = _stem_for(input_path)
    final_path = out_dir / f"{stem}.translated.jsonl"
    partial_path = out_dir / f"{stem}.translated.partial.jsonl"

    sections = load_sections(input_path)
    already_done = (
        _load_existing_translations([final_path, partial_path]) if resume else {}
    )

    print(
        f"==> {stem}: {len(sections)} section(s) "
        f"({len(already_done)} cached, {len(sections) - len(already_done)} to translate)",
        flush=True,
    )

    with partial_path.open("a" if resume else "w", encoding="utf-8") as partial_fh:

        def _checkpoint(ts: TranslatedSection) -> None:
            partial_fh.write(json.dumps(ts.to_dict(), ensure_ascii=False) + "\n")
            partial_fh.flush()

        ordered, failed, abort_error = translate_sections(
            sections,
            client,
            already_done=already_done,
            max_workers=max_workers,
            retries=retries,
            retry_delay=retry_delay,
            source_lang=source_lang,
            target_lang=target_lang,
            on_complete=_checkpoint,
        )

    _atomic_write_jsonl(final_path, ordered)
    if partial_path.exists():
        partial_path.unlink()

    if write_txt:
        txt_path = out_dir / f"{stem}.translated.txt"
        _atomic_write_txt(txt_path, ordered)

    elapsed = time.monotonic() - t0
    print(
        f"<== {stem}: {len(ordered)}/{len(sections)} written, "
        f"{len(failed)} failed in {elapsed:.1f}s -> {final_path}",
        flush=True,
    )
    if failed:
        print(
            f"warning: {final_path.name} is incomplete ({len(failed)} section(s) failed); "
            "re-run with --resume before building the final PDF",
            file=sys.stderr,
        )

    return final_path, failed, abort_error


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m sliman_translate.batch",
        description="Batch-translate extracted sections (.sections.jsonl or .pdf).",
    )
    ap.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="One or more .sections.jsonl or .pdf input files",
    )
    ap.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("out_translated"),
        help="Output directory for translated files (default: out_translated)",
    )
    ap.add_argument(
        "-w",
        "--workers",
        type=int,
        default=4,
        help="Concurrent worker count passed to the client and pool (default: 4)",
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
        help="Optional client spec (module:Class). Defaults to SlimanTranslator.",
    )
    ap.add_argument(
        "--retries",
        type=int,
        default=1,
        help="in-run retries per section on failure (default: 1)",
    )
    ap.add_argument(
        "--retry-delay",
        type=float,
        default=2.0,
        help="Seconds to wait before re-queuing a failed section (default: 2.0)",
    )
    ap.add_argument(
        "--resume",
        action="store_true",
        help="Skip sections already saved in the output .translated.jsonl",
    )
    ap.add_argument(
        "--txt",
        action="store_true",
        help="Also write a plain-text .translated.txt alongside the JSONL output",
    )
    ap.add_argument(
        "--source-lang",
        default=None,
        help="Source language passed to the client as source_language (e.g. English).",
    )
    ap.add_argument(
        "--target-lang",
        default=None,
        help="Optional target language code forwarded if supported by the client",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    client = load_client(
        args.client,
        url=args.url,
        max_workers=args.workers,
        source_lang=args.source_lang,
    )

    had_errors = False
    try:
        for input_path in args.inputs:
            _, failed, abort_error = translate_file(
                input_path,
                args.output,
                client,
                max_workers=args.workers,
                retries=args.retries,
                retry_delay=args.retry_delay,
                resume=args.resume,
                write_txt=args.txt,
                source_lang=args.source_lang,
                target_lang=args.target_lang,
            )
            if failed or abort_error is not None:
                had_errors = True
            if abort_error is not None:
                print(f"aborted: {abort_error}", file=sys.stderr)
                return 1
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            close_fn()

    return 1 if had_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())