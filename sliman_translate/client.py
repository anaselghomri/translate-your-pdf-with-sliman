from __future__ import annotations

import asyncio
import base64
from concurrent.futures import Future, ThreadPoolExecutor
from email.utils import parsedate_to_datetime
import http.client
import json
import os
import queue
import random
import sys
import threading
import time
from typing import Iterable
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "http://localhost:8080/better-call-sliman/api"


class TranslationError(Exception):
    """Raised when a translation fails permanently or exhausts all retries."""


class SlimanTranslator:
    """
    High-throughput, non-blocking Better Call Sliman client.
    Uses HTTP Keep-Alive pooling, deduplication, bounded concurrency,
    and shared rate-limit backoff so every queued text gets translated.
    """

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        base_url: str | None = None,
        *,
        max_concurrency: int = 4,
        max_retries: int = 12,
        timeout: float = 120.0,
        cache_size: int = 2048,
    ) -> None:
        user = username if username is not None else os.getenv("SLIMAN_USER", "")
        pwd = password if password is not None else os.getenv("SLIMAN_PASS", "")
        if not user or not pwd:
            raise TranslationError(
                "Missing credentials. Pass username/password or set SLIMAN_USER and SLIMAN_PASS."
            )

        raw_url = (base_url or os.getenv("SLIMAN_URL") or DEFAULT_BASE_URL).rstrip("/")
        parsed = urlsplit(raw_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise TranslationError(f"Invalid API URL: {raw_url}")

        self.base_url = raw_url
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._endpoint_path = f"{parsed.path.rstrip('/')}/translator"

        token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        self._headers = {
            "Authorization": f"Basic {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }

        self._max_retries = max_retries
        self._timeout = timeout
        self._cache_size = cache_size

        # Connection pool + worker pool
        self._conn_pool: queue.SimpleQueue[http.client.HTTPConnection] = queue.SimpleQueue()
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, max_concurrency),
            thread_name_prefix="sliman-worker",
        )

        # Shared state for caching, request coalescing, and rate-limit coordination
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str], str] = {}
        self._inflight: dict[tuple[str, str], Future[str]] = {}
        self._cooldown_until = 0.0

        # Set on the first 401/403 so no more requests are sent (avoids the server's lockout)
        self._fatal: TranslationError | None = None

    def close(self) -> None:
        self._executor.shutdown(wait=True)
        while True:
            try:
                conn = self._conn_pool.get_nowait()
                conn.close()
            except queue.Empty:
                break

    def __enter__(self) -> SlimanTranslator:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ---------- Non-blocking & batch APIs ----------

    def submit(self, text: str, *, source_language: str | None = None) -> Future[str]:
        """
        Queues a translation immediately without blocking and returns a Future[str].
        """
        clean = (text or "").strip()
        if not clean:
            fut: Future[str] = Future()
            fut.set_exception(TranslationError("Text to translate cannot be empty."))
            return fut

        key = (clean, source_language or "")

        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                fut = Future()
                fut.set_result(cached)
                return fut

            existing = self._inflight.get(key)
            if existing is not None:
                return existing

            fut = self._executor.submit(self._translate_worker, clean, source_language, key)
            self._inflight[key] = fut
            return fut

    def translate(self, text: str, *, source_language: str | None = None) -> str:
        """Blocking convenience wrapper for a single text."""
        return self.submit(text, source_language=source_language).result()

    def translate_all(
        self,
        texts: Iterable[str],
        *,
        source_language: str | None = None,
    ) -> list[str]:
        """
        Queues all texts at once without blocking per request, processes them
        concurrently with automatic rate-limit retries, and returns every
        translation in the exact input order.
        """
        futures = [self.submit(t, source_language=source_language) for t in texts]
        return [f.result() for f in futures]

    async def translate_async(self, text: str, *, source_language: str | None = None) -> str:
        """Non-blocking awaitable translation for asyncio applications."""
        return await asyncio.wrap_future(self.submit(text, source_language=source_language))

    async def translate_all_async(
        self,
        texts: Iterable[str],
        *,
        source_language: str | None = None,
    ) -> list[str]:
        """Non-blocking awaitable batch translation preserving input order."""
        tasks = [self.translate_async(t, source_language=source_language) for t in texts]
        return await asyncio.gather(*tasks)

    # ---------- Keep-Alive HTTP & Retry Engine ----------

    def _new_conn(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(self._host, self._port, timeout=self._timeout)
        return http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)

    def _acquire_conn(self) -> tuple[http.client.HTTPConnection, bool]:
        try:
            return self._conn_pool.get_nowait(), True
        except queue.Empty:
            return self._new_conn(), False

    def _release_conn(self, conn: http.client.HTTPConnection) -> None:
        self._conn_pool.put(conn)

    def _wait_for_cooldown(self) -> None:
        while True:
            with self._lock:
                remaining = self._cooldown_until - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(remaining)

    def _extend_cooldown(self, seconds: float) -> None:
        if seconds <= 0:
            return
        with self._lock:
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + seconds)

    @staticmethod
    def _parse_retry_after(header_val: str | None) -> float | None:
        if not header_val:
            return None
        try:
            return max(0.0, float(header_val.strip()))
        except ValueError:
            pass
        try:
            dt = parsedate_to_datetime(header_val)
            return max(0.0, dt.timestamp() - time.time())
        except (TypeError, ValueError):
            return None

    def _post_once(self, payload_bytes: bytes) -> str:
        conn, reused = self._acquire_conn()
        try:
            conn.request("POST", self._endpoint_path, body=payload_bytes, headers=self._headers)
            res = conn.getresponse()
            raw = res.read().decode("utf-8")
            status = res.status
            retry_after = res.getheader("Retry-After")
        except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
            conn.close()
            if reused:
                # Server closed an idle keep-alive socket; transparently retry on a fresh socket
                return self._post_once(payload_bytes)
            raise _RetryableError("Connection reset by server.", delay=0.5)
        except TimeoutError as exc:
            conn.close()
            raise _RetryableError("The server took too long to answer.", delay=1.0) from exc
        except http.client.HTTPException as exc:
            conn.close()
            raise _RetryableError("Invalid HTTP response from the server.", delay=1.0) from exc
        except OSError as exc:
            conn.close()
            raise _RetryableError(
                f"Can't reach {self.base_url}. Check that the server is running.", delay=1.0
            ) from exc

        # Keep socket alive for future requests when response is cleanly drained
        if res.will_close:
            conn.close()
        else:
            self._release_conn(conn)

        if status == 200:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise TranslationError("The server's reply wasn't valid JSON.") from exc
            translation = data.get("translation") if isinstance(data, dict) else None
            if not isinstance(translation, str) or not translation.strip():
                raise TranslationError("The server's reply didn't contain a valid translation.")
            return translation.strip()

        # Permanent errors fail immediately
        if status == 400:
            raise TranslationError("The server rejected the request (missing 'text').")
        if status in (401, 403):
            self._fatal = TranslationError("Invalid username or password (401/403).")
            raise TranslationError(str(self._fatal))
        if status == 404:
            raise TranslationError(f"API not found at {self.base_url}/translator.")

        # Transient / rate-limit errors trigger shared cooldown + retry
        if status == 429:
            wait = self._parse_retry_after(retry_after) or 2.0
            raise _RetryableError("Rate limit reached (429).", delay=wait, shared_cooldown=True)
        if status in (502, 503, 504):
            raise _RetryableError(
                f"Translation service temporarily unavailable ({status}).",
                delay=1.5,
                shared_cooldown=True,
            )

        raise TranslationError(f"Server error ({status}).")

    def _translate_worker(
        self,
        text: str,
        source_language: str | None,
        key: tuple[str, str],
    ) -> str:
        payload: dict[str, str] = {"text": text}
        if source_language:
            payload["sourceLanguage"] = source_language
        payload_bytes = json.dumps(payload).encode("utf-8")

        try:
            for attempt in range(1, self._max_retries + 1):
                if self._fatal is not None:
                    raise TranslationError(str(self._fatal))
                self._wait_for_cooldown()
                try:
                    result = self._post_once(payload_bytes)
                    with self._lock:
                        if len(self._cache) >= self._cache_size:
                            self._cache.pop(next(iter(self._cache)))
                        self._cache[key] = result
                    return result
                except _RetryableError as err:
                    if attempt >= self._max_retries:
                        raise TranslationError(
                            f"Failed after {self._max_retries} attempts: {err}"
                        ) from err
                    backoff = err.delay * (1.5 ** (attempt - 1)) * random.uniform(0.8, 1.2)
                    backoff = min(backoff, 30.0)
                    if err.shared_cooldown:
                        self._extend_cooldown(backoff)
                    else:
                        time.sleep(backoff)
            raise TranslationError("Translation failed.")
        finally:
            with self._lock:
                self._inflight.pop(key, None)


class _RetryableError(Exception):
    def __init__(self, message: str, *, delay: float, shared_cooldown: bool = False) -> None:
        super().__init__(message)
        self.delay = delay
        self.shared_cooldown = shared_cooldown


# ---------- Simple drop-in function ----------

_default_client: SlimanTranslator | None = None
_default_lock = threading.Lock()


def translate(
    text: str,
    *,
    username: str | None = None,
    password: str | None = None,
    base_url: str | None = None,
    source_language: str | None = None,
) -> str:
    """
    Drop-in function backed by a persistent Keep-Alive connection pool.
    """
    global _default_client
    with _default_lock:
        if _default_client is None:
            _default_client = SlimanTranslator(
                username=username,
                password=password,
                base_url=base_url,
            )
    return _default_client.translate(text, source_language=source_language)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    phrases = [
        "Good morning, how are you?",
        "Where is the nearest train station?",
        "I would like a glass of mint tea please.",
        "How much does this cost?",
        "Thank you very much for your help.",
        "See you tomorrow!",
    ]

    try:
        with SlimanTranslator(max_concurrency=4) as client:
            t0 = time.perf_counter()

            # 1. Non-blocking submission: returns Futures immediately without waiting
            futures = [client.submit(p, source_language="English") for p in phrases]
            print(f"Queued {len(futures)} requests in {(time.perf_counter() - t0) * 1000:.2f} ms")

            # 2. Collect all translations once finished (guaranteed order, auto-retried on 429/503)
            results = [f.result() for f in futures]
            elapsed = time.perf_counter() - t0

            for src, ar in zip(phrases, results):
                print(f"{src}  ->  {ar}")
            print(f"\nAll {len(results)} translated in {elapsed:.2f}s")

            # 3. Repeated phrase comes straight from the in-memory cache
            t1 = time.perf_counter()
            client.translate(phrases[0], source_language="English")
            print(f"Cached repeat: {(time.perf_counter() - t1) * 1000:.2f} ms")
    except TranslationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)