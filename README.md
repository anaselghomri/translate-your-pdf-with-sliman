# Translate Your PDF with Sliman

Translate a PDF from any language into **Moroccan Arabic (Darija)** written in Arabic script,
and get a new right-to-left PDF back.

The tool is a modular Python pipeline built on the **better-call-sliman** REST API
(a Jakarta REST service on WildFly that calls Google Gemini). It is designed for long
documents: it splits the text into sections, translates them in parallel, survives crashes
and rate limits, and refuses to produce a PDF with missing sections.

```mermaid
flowchart LR
    A[PDF] --> B[reader.py<br/>extract pages]
    B --> C[splitter.py<br/>clean and chunk]
    C --> D[batch.py<br/>parallel translation]
    D <--> E[client.py<br/>keep-alive pool]
    E <--> F[better-call-sliman API<br/>Gemini]
    D --> G[writer.py<br/>RTL PDF]
    G --> H[Translated PDF]
```

## Highlights

| Area | What it does |
|---|---|
| **Fast** | Keep-alive connection pool, bounded parallel workers, in-memory cache, and merging of identical in-flight requests |
| **Resilient** | Shared rate-limit cooldown, exponential backoff with jitter, crash-safe checkpoints, `--resume` |
| **Safe** | Stops on the first login failure so the server's 5-minute lockout is never triggered by the client |
| **Faithful** | Sections keep their order and source page range, whatever order the translations finish in |
| **Correct output** | Arabic text shaping (HarfBuzz) and right-to-left layout, with a completeness check before the PDF is built |
| **Extensible** | Reader registry for new file formats, pluggable translation client |

## Requirements

- Python 3.10 or later (developed and tested on 3.13)
- A running **better-call-sliman** API and a username and password for it
- An Arabic-capable font (the writer finds one in `fonts/` or falls back to a system font such as Arial or Tahoma on Windows)

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install pymupdf python-dotenv fpdf2 uharfbuzz
```

`pypdf` is an optional fallback reader if PyMuPDF is not installed.

## Configuration

Copy `.env.example` to `.env` in the project root and fill in your own values:

```properties
SLIMAN_USER=your_username_here
SLIMAN_PASS=your_password_here
SLIMAN_URL=http://localhost:8080/better-call-sliman/api
```

| Variable | Required | Notes |
|---|---|---|
| `SLIMAN_USER` | Yes | The API username |
| `SLIMAN_PASS` | Yes | The plain password, **not** the hash stored on the server |
| `SLIMAN_URL` | No | Defaults to the local URL above and must end with `/api` |

`.env` is loaded automatically when the package is imported (`sliman_translate/__init__.py`),
so run commands from the project root with `python -m ...`. **Never commit `.env`.**

## Usage

Each stage is a command line tool, so you can run, inspect and re-run any step on its own.

**1. Extract text** (optional preview):

```powershell
python -m sliman_translate.reader document.pdf -p 1-5
```

**2. Split into ordered sections:**

```powershell
python -m sliman_translate.splitter document.pdf -o out_chunks --max-chars 2000
```

**3. Translate** (resumable):

```powershell
python -m sliman_translate.batch out_chunks\document.sections.jsonl -o out_translated -w 4 --resume --txt --client sliman_translate.client:SlimanTranslator
```

Check the exit code before going on. `0` means every section was translated:

```powershell
$LASTEXITCODE
```

**4. Build the PDF:**

```powershell
python -m sliman_translate.writer out_translated\document.translated.jsonl translated.pdf --allow-gaps --title "My document"
```

If a run is interrupted, run the same translation command again with `--resume`. Sections already
saved are skipped.

### Use it as a library

```python
from sliman_translate.client import SlimanTranslator

texts = ["Good morning, how are you?", "Thank you very much."]

with SlimanTranslator(max_concurrency=4) as client:
    futures = [client.submit(t, source_language="English") for t in texts]  # returns immediately
    translations = [f.result() for f in futures]                            # same order as input
```

An `asyncio` interface is also available (`translate_async`, `translate_all_async`).

## How it works

### `client.py`: high-throughput API client

- **HTTP keep-alive pool** built on `http.client`: sockets are reused, so there is no TCP handshake per request. A socket the server closed while idle is replaced transparently.
- **Non-blocking submission:** `submit()` returns a `Future` at once; `translate_async()` gives a coroutine.
- **Cache and request coalescing:** repeated text is answered from memory (2048 entries), and identical in-flight requests share one API call.
- **Bounded worker pool:** at most 4 requests at once by default, so WildFly and Gemini are not overloaded.
- **Shared rate-limit gate:** on a `429` (honoring `Retry-After`) or a `502/503/504`, all workers pause together, then retry with exponential backoff (factor 1.5, random jitter, capped at 30 s, up to 12 attempts).
- **Login lockout protection:** the first `401/403` sets a flag that stops every worker, because the server locks the account for 5 minutes after 5 wrong passwords.
- **Long timeout (120 s):** Gemini replies can be slow, and the server may ask the model to rewrite an answer that contains Latin letters.

### `reader.py`: streaming PDF extraction

- Yields one page at a time, so memory stays flat on large files.
- PyMuPDF first, `pypdf` as a fallback.
- Page ranges (`1-3,5`), password-protected PDFs, and clear typed errors for missing, empty, corrupted or encrypted files.
- Detects PDFs with no text (scanned documents) and says they need OCR.
- A small registry makes it easy to add other formats.

### `splitter.py`: clean, balanced sections

- **Cleaning:** removes table-of-contents dot leaders and trailing page numbers, and rejoins words split by a hyphen at the end of a line.
- **Cross-page joining:** a sentence cut by a page break is joined back together.
- **Boundary-aware cuts:** prefers paragraph, then line, then sentence, then word boundaries, never a hard cut unless nothing else fits.
- **Balanced sizes:** the target size is recomputed for every chunk, so sections are even and workers finish together. A tiny last section is merged into the previous one.
- **Provenance:** every section records its source page range.
- Output is a UTF-8 JSONL file, readable by the next stage.

### `batch.py`: parallel, crash-safe translation

- Bounded in-flight work, so memory does not grow with document size.
- **Checkpointing:** each finished section is appended to a `.partial.jsonl` file as it completes.
- **Resume:** `--resume` loads earlier results and translates only what is missing.
- **Atomic output:** the final files are written to a temporary file and then renamed, so a crash never leaves a half-written result.
- **Ordered output:** sections finish in any order, but the output is always sorted by section number.
- **Authentication errors abort the run** instead of being retried.
- The exit code is `0` only when no section failed.

### `writer.py`: right-to-left PDF output

- Text shaping with HarfBuzz (through `fpdf2`), so Arabic letters join correctly.
- Direction is detected from the text (or forced with `--direction`).
- Finds a suitable font: your `fonts/` folder first (Amiri, Cairo, Noto and similar), then system fonts.
- Headings, bullets and horizontal rules from the translated text are rendered, and stray `**bold**` markers are removed.
- Running header, page numbers, and a source-page marker on each section.
- **Refuses to build a PDF with missing sections** unless you pass `--allow-gaps`.
- Atomic write, like the batch stage.

## Measured results

From the end-to-end test runs against a local API:

| Test | Result |
|---|---|
| Pre-flight | Credentials loaded from `.env`; the worker count reached the client (8 requested, 8 used) |
| 1 section, 1 worker | 1 of 1 translated, 0 failed, exit code 0, 6.8 s |
| 5-section report, 4 workers | 5 of 5 translated, 0 failed, exit code 0, 11.6 s |

Sections finished out of order (2, 4, 3, 1, 5), which confirms the parallel work, and the output file
was still in the correct order. Timings depend on your network, the model, and the API server, so
treat them as examples and not as guarantees.

## Problems found and how they were solved

| Problem | Cause | Solution |
|---|---|---|
| Requests timed out after 60 s | A larger Gemini model took 56 s for a tiny prompt | Client timeout of 120 s, and a lighter model on the server |
| Risk of locking the account | Several parallel workers retrying a wrong password | The first `401/403` stops all workers |
| Failures on idle connections | The server closes idle keep-alive sockets | Detect the closed socket and retry on a fresh one |
| Translations arriving out of order | Parallel completion | Section numbers, and sorted output |
| Lost work after a crash | Everything was held in memory | Checkpoint file and `--resume` |
| Corrupt output after an interruption | Files written in place | Write to a temporary file, then rename |
| Incomplete PDFs going unnoticed | A failed section was simply skipped | Exit code, completeness check, `--allow-gaps` as an explicit override |
| Sentences cut in the middle | Page breaks and fixed-size cuts | Cross-page joining and boundary-aware splitting |
| Uneven section sizes | Greedy cutting leaves a tiny last section | Rebalanced targets and tail merging |
| Arabic letters disconnected in the PDF | No text shaping | HarfBuzz shaping and right-to-left layout |
| Hidden characters breaking JSON files | PowerShell's `Set-Content -Encoding utf8` adds a byte order mark | Create files from Python, always as UTF-8 without a mark |

## Project structure

```text
translate your pdf with sliman/
├── sliman_translate/
│   ├── __init__.py            loads .env
│   ├── client.py              API client
│   ├── reader.py              PDF text extraction
│   ├── splitter.py            cleaning and chunking
│   ├── batch.py               parallel translation, checkpoints
│   ├── writer.py              RTL PDF output
│   └── sliman_translate.py    one-command pipeline (see Status)
├── fonts/                     optional Arabic fonts
├── tests/
├── .env.example
└── README.md
```

## Status

| Component | State |
|---|---|
| `client.py` | Exercised end to end through `batch.py` |
| `reader.py`, `splitter.py` | Used on a real PDF to produce sections |
| `batch.py` | Tested: parallel run, ordered output, exit code |
| `writer.py` | Implemented; use `--allow-gaps` for now (see below) |
| `sliman_translate.py` | Implemented; the one-command run needs a few integration fixes (see below) |

## Known limitations

- **Text only.** Images, tables and the original layout are not reproduced. Scanned PDFs need OCR first.
- **Translation quality** depends on the model. Technical text can come back in formal Arabic instead of Darija, and Darija spelling in Arabic script is not standardized.
- **Writer completeness check:** it expects section numbers to start at 0, while the splitter starts at 1. Until this is aligned, build PDFs with `--allow-gaps`. This is safe after `batch` exits with code 0.
- **One-command pipeline:** it looks for helper functions under different names than the ones in `reader.py` and `splitter.py`, and `batch.py` needs `--client sliman_translate.client:SlimanTranslator` to find the default client.
- `--source-lang` is not forwarded to the default client, which uses a differently named option.
- **Security:** the API uses HTTP Basic authentication, which only encodes the password. Use HTTPS outside local testing.
- Every section is one Gemini call, so long documents take time and can reach API quotas.

## Roadmap

- Align the writer's section numbering and make the one-command pipeline work from a PDF
- Make `SlimanTranslator` the default client in `batch.py`
- Automated tests in `tests/`
- OCR step for scanned PDFs
- Prompt tuning for more colloquial Darija

