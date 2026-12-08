from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from fpdf import FPDF
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "fpdf2 is required for writer.py. Install it with:\n"
        "  pip install fpdf2 uharfbuzz"
    ) from exc


# Arabic, Hebrew, Syriac, Thaana, and Arabic presentation forms
_RTL_CHAR_RE = re.compile(r"[\u0590-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_BULLET_RE = re.compile(r"^\s*[-*•]\s+(.+?)\s*$")
_RULE_RE = re.compile(r"^\s*([-*_])\1{2,}\s*$")
_INLINE_MD_RE = re.compile(r"(\*\*|__)(.+?)\1")

_PREFERRED_FONT_STEMS = (
    "amiri",
    "cairo",
    "notonaskharabic",
    "notosansarabic",
    "tajawal",
    "scheherazade",
    "ibmplexsansarabic",
    "readexpro",
    "lateef",
    "dejavusans",
)

_SYSTEM_FONT_CANDIDATES = (
    # Windows
    Path(r"C:\Windows\Fonts\arial.ttf"),
    Path(r"C:\Windows\Fonts\tahoma.ttf"),
    Path(r"C:\Windows\Fonts\segoeui.ttf"),
    # macOS
    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    Path("/Library/Fonts/Arial Unicode.ttf"),
    # Linux
    Path("/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf"),
    Path("/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
)


@dataclass(frozen=True)
class TranslatedSection:
    index: int
    translated_text: str
    title: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    source_text: str | None = None


def _clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHAR_RE.sub("", text)
    return text.strip()


def _strip_inline_markdown(text: str) -> str:
    # Strip **bold** / __bold__ markers so literal asterisks don't pollute RTL PDF text
    prev = None
    while prev != text:
        prev = text
        text = _INLINE_MD_RE.sub(r"\2", text)
    return text


def detect_rtl(sections: list[TranslatedSection]) -> bool:
    sample = "\n".join(s.translated_text for s in sections[:20])
    rtl_count = len(_RTL_CHAR_RE.findall(sample))
    latin_count = len(_LATIN_CHAR_RE.findall(sample))
    if rtl_count == 0:
        return False
    return rtl_count >= latin_count or rtl_count / max(rtl_count + latin_count, 1) >= 0.25


def load_translated_jsonl(
    jsonl_path: str | Path,
    *,
    strict_sequence: bool = True,
) -> list[TranslatedSection]:
    path = Path(jsonl_path)
    if not path.is_file():
        raise FileNotFoundError(f"Translated JSONL file not found: {path}")

    sections: list[TranslatedSection] = []
    seen_indices: set[int] = set()

    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                record: dict[str, Any] = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSON at {path}:{line_no}: {exc}"
                ) from exc

            if "index" not in record or not isinstance(record["index"], int):
                raise ValueError(
                    f"Missing or non-integer 'index' at {path}:{line_no}."
                )

            idx = record["index"]
            if idx in seen_indices:
                raise ValueError(
                    f"Duplicate section index {idx} at {path}:{line_no}."
                )
            seen_indices.add(idx)

            translated = (
                record.get("translated_text")
                if record.get("translated_text") is not None
                else record.get("translation", record.get("text", ""))
            )
            if not isinstance(translated, str):
                raise ValueError(
                    f"'translated_text' must be a string at {path}:{line_no}."
                )

            sections.append(
                TranslatedSection(
                    index=idx,
                    translated_text=_clean_text(translated),
                    title=record.get("title") or None,
                    page_start=record.get("page_start"),
                    page_end=record.get("page_end"),
                    source_text=record.get("source_text"),
                )
            )

    if not sections:
        raise ValueError(f"No sections found in {path}.")

    sections.sort(key=lambda s: s.index)

    if strict_sequence:
        if sections[0].index < 1:
            raise ValueError(
                f"Invalid section index {sections[0].index} in {path}: "
                "expected 1-based section indices starting at 1."
            )
        expected = set(range(1, sections[-1].index + 1))
        actual = {s.index for s in sections}
        missing = sorted(expected - actual)
        if missing:
            preview = ", ".join(map(str, missing[:20]))
            suffix = " ..." if len(missing) > 20 else ""
            raise ValueError(
                f"Incomplete translation in {path}: missing {len(missing)} "
                f"section(s) [{preview}{suffix}]. Refusing to build partial PDF."
            )

    return sections


def _find_project_fonts_dir() -> Path | None:
    here = Path(__file__).resolve().parent
    for candidate in (here.parent / "fonts", Path.cwd() / "fonts", here / "fonts"):
        if candidate.is_dir():
            return candidate
    return None


def _score_font_file(path: Path) -> tuple[int, int, str]:
    stem = re.sub(r"[^a-z0-9]", "", path.stem.lower())
    is_bold_or_italic = int(any(tag in stem for tag in ("bold", "italic", "oblique", "light")))
    pref_rank = len(_PREFERRED_FONT_STEMS)
    for rank, pref in enumerate(_PREFERRED_FONT_STEMS):
        if pref in stem:
            pref_rank = rank
            break
    return (pref_rank, is_bold_or_italic, path.name.lower())


def resolve_font_paths(
    font: str | Path | None = None,
) -> tuple[Path, Path | None]:
    regular: Path | None = None

    if font is not None:
        candidate = Path(font)
        if not candidate.is_file():
            raise FileNotFoundError(f"Font file not found: {candidate}")
        regular = candidate
    else:
        fonts_dir = _find_project_fonts_dir()
        if fonts_dir is not None:
            font_files = [
                p
                for p in fonts_dir.rglob("*")
                if p.is_file() and p.suffix.lower() in {".ttf", ".otf"}
            ]
            if font_files:
                font_files.sort(key=_score_font_file)
                regular = font_files[0]

        if regular is None:
            for sys_font in _SYSTEM_FONT_CANDIDATES:
                if sys_font.is_file():
                    regular = sys_font
                    break

    if regular is None:
        raise FileNotFoundError(
            "No usable Unicode/Arabic .ttf or .otf font found. "
            "Place a font (e.g., Amiri-Regular.ttf or Cairo-Regular.ttf) in the "
            "'fonts/' directory or pass --font <path>."
        )

    bold = _find_bold_sibling(regular)
    return regular, bold


def _find_bold_sibling(regular_path: Path) -> Path | None:
    parent = regular_path.parent
    stem = regular_path.stem
    base = re.sub(r"[-_ ]?(regular|book|roman)$", "", stem, flags=re.IGNORECASE)

    candidates = [
        parent / f"{base}-Bold{regular_path.suffix}",
        parent / f"{base}_Bold{regular_path.suffix}",
        parent / f"{base}Bold{regular_path.suffix}",
        parent / f"{base}bd{regular_path.suffix}",
    ]
    for cand in candidates:
        if cand.is_file() and cand != regular_path:
            return cand
    return None


class SlimanPDF(FPDF):
    def __init__(
        self,
        *,
        doc_title: str | None,
        font_family: str,
        rtl: bool,
    ) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self.doc_title = doc_title
        self.doc_font_family = font_family
        self.rtl = rtl
        self.set_margins(left=18, top=18, right=18)
        self.set_auto_page_break(auto=True, margin=18)

    def header(self) -> None:
        if self.page_no() == 1 or not self.doc_title:
            return
        self.set_y(9)
        self.set_x(self.l_margin)
        self.set_font(self.doc_font_family, "", 9)
        self.set_text_color(120, 120, 120)
        align = "R" if self.rtl else "L"
        self.cell(
            w=self.epw,
            h=6,
            text=self.doc_title,
            align=align,
            new_x="LMARGIN",
            new_y="NEXT",
        )
        y = self.get_y()
        self.set_draw_color(220, 220, 220)
        self.line(self.l_margin, y, self.w - self.r_margin, y)
        self.set_y(18)

    def footer(self) -> None:
        self.set_y(-13)
        self.set_x(self.l_margin)
        self.set_font(self.doc_font_family, "", 9)
        self.set_text_color(120, 120, 120)
        self.cell(
            w=self.epw,
            h=6,
            text=str(self.page_no()),
            align="C",
        )


def _format_page_badge(
    page_start: int | None,
    page_end: int | None,
    *,
    rtl: bool,
) -> str | None:
    if page_start is None and page_end is None:
        return None
    start = page_start if page_start is not None else page_end
    end = page_end if page_end is not None else page_start
    if rtl:
        return f"الصفحة {start}" if start == end else f"الصفحات {start}–{end}"
    return f"Page {start}" if start == end else f"Pages {start}–{end}"


def _is_generic_title(title: str | None) -> bool:
    if not title:
        return True
    cleaned = title.strip().lower()
    return bool(re.fullmatch(r"(chunk|section|part|page|pages)\s*#?\d+(\s*[-–]\s*\d+)?", cleaned))


def _render_block_text(
    pdf: SlimanPDF,
    text: str,
    *,
    font_family: str,
    base_size: int,
    rtl: bool,
) -> None:
    align = "R" if rtl else "L"
    line_height = round(base_size * 0.58, 2)

    paragraphs = re.split(r"\n{2,}", text)
    for para in paragraphs:
        lines = [ln.rstrip() for ln in para.split("\n") if ln.strip()]
        if not lines:
            continue

        for line in lines:
            stripped = line.strip()

            if _RULE_RE.match(stripped):
                pdf.ln(2)
                y = pdf.get_y()
                pdf.set_draw_color(200, 200, 200)
                pdf.line(pdf.l_margin, y, pdf.w - pdf.r_margin, y)
                pdf.ln(3)
                continue

            heading_match = _HEADING_RE.match(stripped)
            if heading_match:
                level = len(heading_match.group(1))
                heading_text = _strip_inline_markdown(heading_match.group(2))
                size = max(base_size + (5 - level), base_size + 1)
                pdf.ln(2.5)
                pdf.set_x(pdf.l_margin)
                pdf.set_font(font_family, "B", size)
                pdf.set_text_color(20, 20, 20)
                pdf.multi_cell(
                    w=pdf.epw,
                    h=round(size * 0.6, 2),
                    text=heading_text,
                    align=align,
                    new_x="LMARGIN",
                    new_y="NEXT",
                )
                pdf.ln(1.5)
                continue

            bullet_match = _BULLET_RE.match(stripped)
            if bullet_match:
                item_text = _strip_inline_markdown(bullet_match.group(1))
                indent = 5
                pdf.set_font(font_family, "", base_size)
                pdf.set_text_color(30, 30, 30)
                if rtl:
                    pdf.set_x(pdf.l_margin)
                    pdf.multi_cell(
                        w=pdf.epw - indent,
                        h=line_height,
                        text=f"• {item_text}",
                        align="R",
                        new_x="LMARGIN",
                        new_y="NEXT",
                    )
                else:
                    pdf.set_x(pdf.l_margin + indent)
                    pdf.multi_cell(
                        w=pdf.epw - indent,
                        h=line_height,
                        text=f"• {item_text}",
                        align="L",
                        new_x="LMARGIN",
                        new_y="NEXT",
                    )
                pdf.ln(1)
                continue

            clean_line = _strip_inline_markdown(stripped)
            pdf.set_x(pdf.l_margin)
            pdf.set_font(font_family, "", base_size)
            pdf.set_text_color(30, 30, 30)
            pdf.multi_cell(
                w=pdf.epw,
                h=line_height,
                text=clean_line,
                align=align,
                new_x="LMARGIN",
                new_y="NEXT",
            )

        pdf.ln(2.8)


def write_pdf(
    jsonl_path: str | Path,
    output_pdf: str | Path,
    *,
    font: str | Path | None = None,
    font_path: str | Path | None = None,
    title: str | None = None,
    rtl: bool | None = None,
    strict_sequence: bool = True,
    font_size: int = 12,
    show_source_pages: bool = True,
) -> Path:
    """
    Build a formatted PDF from a translated `.jsonl` file produced by `batch.py`.

    Verifies section ordering and contiguity (`1..N`) before rendering so
    missing sections cannot silently produce an incomplete PDF.
    """
    sections = load_translated_jsonl(jsonl_path, strict_sequence=strict_sequence)
    use_rtl = detect_rtl(sections) if rtl is None else rtl

    chosen_font = font if font is not None else font_path
    regular_font, bold_font = resolve_font_paths(chosen_font)

    out_path = Path(output_pdf)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    font_family = "SlimanFont"
    pdf = SlimanPDF(doc_title=title, font_family=font_family, rtl=use_rtl)
    pdf.add_font(font_family, "", str(regular_font))
    pdf.add_font(font_family, "B", str(bold_font or regular_font))

    try:
        if use_rtl:
            pdf.set_text_shaping(use_shaping_engine=True, direction="rtl")
        else:
            pdf.set_text_shaping(use_shaping_engine=True, direction="ltr")
    except Exception as exc:
        raise RuntimeError(
            "Failed to enable HarfBuzz text shaping in fpdf2. "
            "Make sure `uharfbuzz` is installed:\n"
            "  pip install uharfbuzz"
        ) from exc

    if title:
        pdf.set_title(title)
    pdf.set_creator("sliman_translate")

    pdf.add_page()

    # Title block on page 1
    if title:
        align = "R" if use_rtl else "L"
        pdf.set_x(pdf.l_margin)
        pdf.set_font(font_family, "B", font_size + 8)
        pdf.set_text_color(15, 15, 15)
        pdf.multi_cell(
            w=pdf.epw,
            h=11,
            text=title,
            align=align,
            new_x="LMARGIN",
            new_y="NEXT",
        )
        pdf.ln(2)
        y = pdf.get_y()
        pdf.set_draw_color(180, 180, 180)
        pdf.line(pdf.l_margin, y, pdf.w - pdf.r_margin, y)
        pdf.ln(6)

    align = "R" if use_rtl else "L"

    for i, section in enumerate(sections):
        if i > 0:
            pdf.ln(2)

        badge = (
            _format_page_badge(section.page_start, section.page_end, rtl=use_rtl)
            if show_source_pages
            else None
        )
        show_title = not _is_generic_title(section.title)

        if show_title and section.title:
            pdf.set_x(pdf.l_margin)
            pdf.set_font(font_family, "B", font_size + 3)
            pdf.set_text_color(25, 25, 25)
            pdf.multi_cell(
                w=pdf.epw,
                h=8,
                text=_strip_inline_markdown(section.title),
                align=align,
                new_x="LMARGIN",
                new_y="NEXT",
            )
            pdf.ln(1)

        if badge:
            pdf.set_x(pdf.l_margin)
            pdf.set_font(font_family, "", max(font_size - 3, 8))
            pdf.set_text_color(130, 130, 130)
            pdf.cell(
                w=pdf.epw,
                h=5,
                text=badge,
                align=align,
                new_x="LMARGIN",
                new_y="NEXT",
            )
            pdf.ln(1.5)

        if section.translated_text:
            _render_block_text(
                pdf,
                section.translated_text,
                font_family=font_family,
                base_size=font_size,
                rtl=use_rtl,
            )

    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    try:
        pdf.output(str(tmp_path))
        os.replace(tmp_path, out_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    return out_path


# Convenience aliases for flexible pipeline imports
build_pdf = write_pdf
jsonl_to_pdf = write_pdf


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Render a translated .jsonl file into a formatted (RTL/LTR) PDF."
    )
    parser.add_argument("jsonl_path", help="Path to the .translated.jsonl file")
    parser.add_argument("output_pdf", help="Path to write the output .pdf file")
    parser.add_argument("--font", default=None, help="Path to a Unicode/Arabic .ttf or .otf font")
    parser.add_argument("--title", default=None, help="Document title displayed on page 1 and headers")
    parser.add_argument("--font-size", type=int, default=12, help="Base body font size (default: 12)")
    parser.add_argument(
        "--direction",
        choices=("auto", "rtl", "ltr"),
        default="auto",
        help="Text direction (default: auto)",
    )
    parser.add_argument(
        "--allow-gaps",
        action="store_true",
        help="Allow missing section indices instead of raising an error",
    )
    parser.add_argument(
        "--no-page-badges",
        action="store_true",
        help="Hide source page range markers (e.g., الصفحات 1–3)",
    )
    return parser


def main() -> None:
    args = _build_arg_parser().parse_args()
    rtl = None if args.direction == "auto" else (args.direction == "rtl")
    out = write_pdf(
        args.jsonl_path,
        args.output_pdf,
        font=args.font,
        title=args.title,
        rtl=rtl,
        strict_sequence=not args.allow_gaps,
        font_size=args.font_size,
        show_source_pages=not args.no_page_badges,
    )
    print(f"PDF written to: {out}")


if __name__ == "__main__":
    main()