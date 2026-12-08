"""Desktop GUI for sliman_translate (Tkinter, zero extra dependencies).

Launch from the project root:
    python -m sliman_translate.gui
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import TextIO

from sliman_translate import batch
from sliman_translate.sliman_translate import PipelineError, run_pipeline

_SECTION_PROGRESS_RE = re.compile(r"\[(\d+)/(\d+)\]\s+translated section")
_STAGE_RE = re.compile(r"^\[([1-3])/3\]\s+(.+)$")


class _QueueStream:
    """Thread-safe stdout/stderr proxy that forwards complete lines to a Queue."""

    def __init__(self, out_queue: queue.Queue[tuple[str, str]], tag: str) -> None:
        self._queue = out_queue
        self._tag = tag
        self._buf = ""

    def write(self, data: str) -> int:
        if not data:
            return 0
        self._buf += data
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._queue.put((self._tag, line))
        return len(data)

    def flush(self) -> None:
        if self._buf:
            self._queue.put((self._tag, self._buf))
            self._buf = ""


def _enable_hidpi() -> None:
    """Keep fonts crisp on Windows HiDPI displays."""
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


def _open_folder(path: Path) -> None:
    if not path.exists():
        return
    system = platform.system()
    if system == "Windows":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif system == "Darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _collect_pdfs(source: Path) -> list[Path]:
    """Return a single PDF or all non-translated PDFs inside a directory."""
    if source.is_file():
        return [source] if source.suffix.lower() == ".pdf" else []
    if source.is_dir():
        return sorted(
            p
            for p in source.iterdir()
            if p.is_file()
            and p.suffix.lower() == ".pdf"
            and not p.stem.endswith("_translated")
        )
    return []


class SlimanTranslateGUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Sliman Translate — PDF Translator")
        self.root.minsize(720, 580)
        self.root.geometry("820x660")

        self._log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._worker_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._running = False

        # Form state
        self.input_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.font_var = tk.StringVar()
        self.url_var = tk.StringVar(value=os.getenv("SLIMAN_URL", ""))
        self.source_lang_var = tk.StringVar(value="English")
        self.workers_var = tk.IntVar(value=4)
        self.max_chars_var = tk.StringVar(value="2000")
        self.resume_var = tk.BooleanVar(value=True)
        self.txt_var = tk.BooleanVar(value=False)

        self.input_info_var = tk.StringVar(value="Select a PDF file or a folder containing PDFs.")
        self.status_var = tk.StringVar(value="Ready.")

        self._build_ui()
        self.input_var.trace_add("write", self._update_input_summary)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_queue)

    # ─────────────────────────── UI Layout ───────────────────────────

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        for theme in ("vista", "clam", "aqua"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break

        container = ttk.Frame(self.root, padding=14)
        container.pack(fill=tk.BOTH, expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(3, weight=1)

        # Header + credential indicator
        header = ttk.Frame(container)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.columnconfigure(0, weight=1)

        ttk.Label(
            header,
            text="Sliman Translate",
            font=("Segoe UI", 15, "bold"),
        ).grid(row=0, column=0, sticky="w")

        has_creds = bool(os.getenv("SLIMAN_USER") and os.getenv("SLIMAN_PASS"))
        cred_text = "Credentials loaded from .env" if has_creds else "Missing SLIMAN_USER / SLIMAN_PASS in .env"
        cred_color = "#1b7a3d" if has_creds else "#b3261e"
        tk.Label(header, text=cred_text, fg=cred_color, font=("Segoe UI", 9)).grid(
            row=0, column=1, sticky="e"
        )

        # 1. Paths section
        paths_frame = ttk.LabelFrame(container, text="Input & Destination", padding=10)
        paths_frame.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        paths_frame.columnconfigure(1, weight=1)

        ttk.Label(paths_frame, text="PDF / Folder:").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(paths_frame, textvariable=self.input_var).grid(row=0, column=1, sticky="ew")
        ttk.Button(paths_frame, text="Browse PDF...", command=self._browse_pdf).grid(
            row=0, column=2, padx=(6, 0)
        )
        ttk.Button(paths_frame, text="Browse Folder...", command=self._browse_input_dir).grid(
            row=0, column=3, padx=(6, 0)
        )

        ttk.Label(
            paths_frame,
            textvariable=self.input_info_var,
            foreground="#555555",
            font=("Segoe UI", 8),
        ).grid(row=1, column=1, columnspan=3, sticky="w", pady=(2, 8))

        ttk.Label(paths_frame, text="Save To Folder:").grid(row=2, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(paths_frame, textvariable=self.output_var).grid(row=2, column=1, sticky="ew")
        ttk.Button(paths_frame, text="Browse Folder...", command=self._browse_output_dir).grid(
            row=2, column=2, columnspan=2, sticky="ew", padx=(6, 0)
        )

        # 2. Options section
        opts_frame = ttk.LabelFrame(container, text="Translation Options", padding=10)
        opts_frame.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        opts_frame.columnconfigure(1, weight=1)
        opts_frame.columnconfigure(3, weight=1)
        opts_frame.columnconfigure(5, weight=1)

        ttk.Label(opts_frame, text="Source Language:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        lang_combo = ttk.Combobox(
            opts_frame,
            textvariable=self.source_lang_var,
            values=("Auto", "English", "French", "Spanish", "German", "Italian"),
            width=14,
        )
        lang_combo.grid(row=0, column=1, sticky="ew", padx=(0, 14))

        ttk.Label(opts_frame, text="Workers:").grid(row=0, column=2, sticky="w", padx=(0, 6))
        ttk.Spinbox(
            opts_frame,
            from_=1,
            to=16,
            textvariable=self.workers_var,
            width=6,
        ).grid(row=0, column=3, sticky="w", padx=(0, 14))

        ttk.Label(opts_frame, text="Max Chars:").grid(row=0, column=4, sticky="w", padx=(0, 6))
        ttk.Entry(opts_frame, textvariable=self.max_chars_var, width=8).grid(
            row=0, column=5, sticky="w"
        )

        ttk.Label(opts_frame, text="Font (optional):").grid(
            row=1, column=0, sticky="w", padx=(0, 6), pady=(8, 0)
        )
        ttk.Entry(opts_frame, textvariable=self.font_var).grid(
            row=1, column=1, columnspan=4, sticky="ew", pady=(8, 0), padx=(0, 6)
        )
        ttk.Button(opts_frame, text="Browse...", command=self._browse_font).grid(
            row=1, column=5, sticky="ew", pady=(8, 0)
        )

        ttk.Label(opts_frame, text="API URL:").grid(
            row=2, column=0, sticky="w", padx=(0, 6), pady=(8, 0)
        )
        ttk.Entry(opts_frame, textvariable=self.url_var).grid(
            row=2, column=1, columnspan=5, sticky="ew", pady=(8, 0)
        )

        checks = ttk.Frame(opts_frame)
        checks.grid(row=3, column=0, columnspan=6, sticky="w", pady=(8, 0))
        ttk.Checkbutton(
            checks,
            text="Resume previous progress (--resume)",
            variable=self.resume_var,
        ).pack(side=tk.LEFT, padx=(0, 18))
        ttk.Checkbutton(
            checks,
            text="Also save plain text (.txt)",
            variable=self.txt_var,
        ).pack(side=tk.LEFT)

        # 3. Progress & live log
        log_frame = ttk.LabelFrame(container, text="Progress & Logs", padding=10)
        log_frame.grid(row=3, column=0, sticky="nsew", pady=(0, 10))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(2, weight=1)

        ttk.Label(log_frame, textvariable=self.status_var).grid(row=0, column=0, sticky="w")
        self.progress = ttk.Progressbar(log_frame, mode="determinate", maximum=100)
        self.progress.grid(row=1, column=0, sticky="ew", pady=(4, 8))

        self.log_box = scrolledtext.ScrolledText(
            log_frame,
            height=12,
            state=tk.DISABLED,
            wrap=tk.WORD,
            font=("Consolas", 9),
        )
        self.log_box.grid(row=2, column=0, sticky="nsew")
        self.log_box.tag_configure("stderr", foreground="#b3261e")
        self.log_box.tag_configure("info", foreground="#0b57d0")
        self.log_box.tag_configure("ok", foreground="#1b7a3d")

        # 4. Action buttons
        btn_row = ttk.Frame(container)
        btn_row.grid(row=4, column=0, sticky="ew")

        self.start_btn = ttk.Button(
            btn_row,
            text="Start Translation",
            command=self._start_translation,
        )
        self.start_btn.pack(side=tk.LEFT)

        self.stop_btn = ttk.Button(
            btn_row,
            text="Stop After Current",
            command=self._request_stop,
            state=tk.DISABLED,
        )
        self.stop_btn.pack(side=tk.LEFT, padx=(8, 0))

        self.open_out_btn = ttk.Button(
            btn_row,
            text="Open Output Folder",
            command=self._open_output_dir,
        )
        self.open_out_btn.pack(side=tk.RIGHT)

        ttk.Button(btn_row, text="Clear Logs", command=self._clear_logs).pack(
            side=tk.RIGHT, padx=(0, 8)
        )

    # ─────────────────────────── Browse Helpers ───────────────────────────

    def _browse_pdf(self) -> None:
        path = filedialog.askopenfilename(
            title="Select PDF to Translate",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if path:
            self.input_var.set(path)
            if not self.output_var.get().strip():
                self.output_var.set(str(Path(path).parent / "translated_pdfs"))

    def _browse_input_dir(self) -> None:
        path = filedialog.askdirectory(title="Select Folder Containing PDFs")
        if path:
            self.input_var.set(path)
            if not self.output_var.get().strip():
                self.output_var.set(str(Path(path) / "translated_pdfs"))

    def _browse_output_dir(self) -> None:
        path = filedialog.askdirectory(title="Select Destination Folder for Translated PDFs")
        if path:
            self.output_var.set(path)

    def _browse_font(self) -> None:
        path = filedialog.askopenfilename(
            title="Select Unicode/Arabic Font",
            filetypes=[("Font files", "*.ttf *.otf"), ("All files", "*.*")],
        )
        if path:
            self.font_var.set(path)

    def _open_output_dir(self) -> None:
        raw = self.output_var.get().strip()
        if not raw:
            messagebox.showinfo("Output Folder", "Choose a destination folder first.")
            return
        target = Path(raw)
        if not target.exists():
            messagebox.showinfo("Output Folder", f"Folder does not exist yet:\n{target}")
            return
        _open_folder(target)

    def _update_input_summary(self, *_: object) -> None:
        raw = self.input_var.get().strip()
        if not raw:
            self.input_info_var.set("Select a PDF file or a folder containing PDFs.")
            return
        p = Path(raw)
        if not p.exists():
            self.input_info_var.set("Path does not exist.")
            return
        pdfs = _collect_pdfs(p)
        if not pdfs:
            self.input_info_var.set("No PDF files found at this path.")
        elif len(pdfs) == 1:
            self.input_info_var.set(f"1 PDF ready: {pdfs[0].name}")
        else:
            self.input_info_var.set(f"{len(pdfs)} PDF files found in folder.")

    # ─────────────────────────── Logging & Queue ───────────────────────────

    def _append_log(self, text: str, tag: str = "") -> None:
        self.log_box.configure(state=tk.NORMAL)
        if tag:
            self.log_box.insert(tk.END, text + "\n", tag)
        else:
            self.log_box.insert(tk.END, text + "\n")
        self.log_box.see(tk.END)
        self.log_box.configure(state=tk.DISABLED)

    def _clear_logs(self) -> None:
        self.log_box.configure(state=tk.NORMAL)
        self.log_box.delete("1.0", tk.END)
        self.log_box.configure(state=tk.DISABLED)

    def _poll_queue(self) -> None:
        while True:
            try:
                kind, payload = self._log_queue.get_nowait()
            except queue.Empty:
                break

            if kind in ("stdout", "stderr", "info", "ok"):
                tag = "" if kind == "stdout" else kind
                self._append_log(payload, tag=tag)

                if kind == "stdout":
                    m_sec = _SECTION_PROGRESS_RE.search(payload)
                    if m_sec:
                        done, total = int(m_sec.group(1)), int(m_sec.group(2))
                        if total > 0:
                            self.progress["value"] = (done / total) * 100.0
                            self.status_var.set(f"Translating sections: {done}/{total}")
                    else:
                        m_stage = _STAGE_RE.match(payload.strip())
                        if m_stage:
                            self.status_var.set(f"Stage {m_stage.group(1)}/3: {m_stage.group(2)}")
            elif kind == "status":
                self.status_var.set(payload)
            elif kind == "progress":
                self.progress["value"] = float(payload)
            elif kind == "done":
                self._finish_run(payload)

        self.root.after(100, self._poll_queue)

    # ─────────────────────────── Pipeline Execution ───────────────────────────

    def _start_translation(self) -> None:
        if self._running:
            return

        raw_in = self.input_var.get().strip()
        raw_out = self.output_var.get().strip()
        if not raw_in:
            messagebox.showwarning("Missing Input", "Please select a PDF file or folder.")
            return
        if not raw_out:
            messagebox.showwarning("Missing Destination", "Please select a destination folder.")
            return

        pdfs = _collect_pdfs(Path(raw_in))
        if not pdfs:
            messagebox.showerror("No PDFs Found", f"No .pdf files found in:\n{raw_in}")
            return

        raw_chars = self.max_chars_var.get().strip()
        max_chars: int | None = None
        if raw_chars:
            try:
                max_chars = int(raw_chars)
                if max_chars < 100:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Invalid Max Chars", "Max Chars must be an integer >= 100.")
                return

        workers = max(1, int(self.workers_var.get()))
        source_lang = self.source_lang_var.get().strip()
        if not source_lang or source_lang.lower() == "auto":
            source_lang = None

        font_raw = self.font_var.get().strip()
        font_path = Path(font_raw) if font_raw else None
        if font_path is not None and not font_path.is_file():
            messagebox.showerror("Font Not Found", f"Font file not found:\n{font_path}")
            return

        url = self.url_var.get().strip() or None
        output_dir = Path(raw_out)
        output_dir.mkdir(parents=True, exist_ok=True)

        self._running = True
        self._stop_event.clear()
        self.start_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self.progress["value"] = 0
        self.status_var.set(f"Starting ({len(pdfs)} PDF file(s))...")
        self._append_log(f"--- Starting batch: {len(pdfs)} file(s) -> {output_dir} ---", tag="info")

        self._worker_thread = threading.Thread(
            target=self._run_worker,
            kwargs={
                "pdfs": pdfs,
                "output_dir": output_dir,
                "workers": workers,
                "max_chars": max_chars,
                "resume": self.resume_var.get(),
                "write_txt": self.txt_var.get(),
                "font_path": font_path,
                "source_lang": source_lang,
                "url": url,
            },
            daemon=True,
        )
        self._worker_thread.start()

    def _request_stop(self) -> None:
        self._stop_event.set()
        self.stop_btn.configure(state=tk.DISABLED)
        self._log_queue.put(("info", "Stop requested — will halt after the current file finishes."))

    def _run_worker(
        self,
        *,
        pdfs: list[Path],
        output_dir: Path,
        workers: int,
        max_chars: int | None,
        resume: bool,
        write_txt: bool,
        font_path: Path | None,
        source_lang: str | None,
        url: str | None,
    ) -> None:
        orig_stdout: TextIO = sys.stdout
        orig_stderr: TextIO = sys.stderr
        out_proxy = _QueueStream(self._log_queue, "stdout")
        err_proxy = _QueueStream(self._log_queue, "stderr")

        sys.stdout = out_proxy  # type: ignore[assignment]
        sys.stderr = err_proxy  # type: ignore[assignment]

        work_dir = output_dir / "_work"
        succeeded = 0
        failed = 0
        client = None

        try:
            client = batch.load_client(
                url=url,
                max_workers=workers,
                source_lang=source_lang,
            )

            for idx, pdf_path in enumerate(pdfs, start=1):
                if self._stop_event.is_set():
                    break

                stem = batch._stem_for(pdf_path)
                output_pdf = output_dir / f"{stem}_translated.pdf"
                self._log_queue.put(
                    ("info", f"\n=== File {idx}/{len(pdfs)}: {pdf_path.name} ===")
                )
                self._log_queue.put(("progress", "0"))
                self._log_queue.put(
                    ("status", f"File {idx}/{len(pdfs)}: {pdf_path.name}")
                )

                rc = run_pipeline(
                    pdf_path,
                    output_pdf=output_pdf,
                    work_dir=work_dir,
                    client=client,
                    max_workers=workers,
                    resume=resume,
                    write_txt=write_txt,
                    max_chars=max_chars,
                    font_path=font_path,
                    source_lang=source_lang,
                )

                if rc == 0:
                    succeeded += 1
                    if write_txt:
                        src_txt = work_dir / "translated" / f"{stem}.translated.txt"
                        if src_txt.is_file():
                            shutil.copy2(src_txt, output_dir / f"{stem}_translated.txt")
                    self._log_queue.put(("progress", "100"))
                    self._log_queue.put(("ok", f"Saved: {output_pdf}"))
                else:
                    failed += 1
                    self._log_queue.put(("stderr", f"Failed: {pdf_path.name}"))

            summary = f"Finished: {succeeded} succeeded, {failed} failed."
            if self._stop_event.is_set():
                summary += " (Stopped early)"
            self._log_queue.put(("done", summary))
        except (PipelineError, batch.BatchError, Exception) as exc:
            self._log_queue.put(("stderr", f"Error: {exc}"))
            self._log_queue.put(("done", f"Aborted: {exc}"))
        finally:
            out_proxy.flush()
            err_proxy.flush()
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()

    def _finish_run(self, summary: str) -> None:
        self._running = False
        self.start_btn.configure(state=tk.NORMAL)
        self.stop_btn.configure(state=tk.DISABLED)
        self.status_var.set(summary)
        tag = "stderr" if summary.startswith("Aborted") or "0 succeeded" in summary else "ok"
        self._append_log(f"--- {summary} ---", tag=tag)

    def _on_close(self) -> None:
        if self._running:
            if not messagebox.askyesno(
                "Translation in Progress",
                "A translation is currently running. Close the window anyway?\n"
                "(Completed sections are checkpointed and can be resumed with --resume.)",
            ):
                return
        self.root.destroy()


def main() -> int:
    _enable_hidpi()
    root = tk.Tk()
    SlimanTranslateGUI(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())