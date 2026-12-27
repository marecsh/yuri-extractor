"""
media.py: resumable, de-duplicating downloader for the archive's media.

Works through the ``media_items`` queue in the archive database (filled by
``Archive.enqueue_media``) and stores every distinct file once, named after its
SHA-256: ``<guild_id>_media/ab/abcdef....png``. Identical files (re-uploads,
shared avatars, the same emoji used everywhere) therefore cost no extra space.

* Resumable: every finished item is committed immediately; anything not ``ok``
  (pending, failed, skipped) is tried again on the next run.
* Expired attachment links: Discord's CDN URLs are signed and expire. When a
  download answers 401/403/404 the attachment's message is fetched again to
  obtain a fresh URL (through the ``refresh`` callback) and the download retried once.
* Polite: bounded concurrency, retry with back-off, honours ``Retry-After``.
* Safe: files are streamed to ``.partial/`` and only moved into place once complete.

The HTTP layer is injectable (``opener``) so the logic can be tested without a network.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import os
import re
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Optional
from urllib.parse import urlparse

log = logging.getLogger("archiver.media")

ALL_KINDS = ("attachment", "emoji", "sticker", "avatar", "role_icon")
_EXT_RE = re.compile(r"^\.[a-z0-9]{1,5}$")
_EXPIRED_STATUSES = {401, 403, 404}

# refresh(channel_id, message_id, attachment_id) -> fresh url, or None if it is gone
Refresher = Callable[[int, int, int], Awaitable[Optional[str]]]


@dataclass
class MediaStats:
    downloaded: int = 0     # new files written
    deduplicated: int = 0   # downloaded content that was already stored
    refreshed: int = 0      # expired URLs renewed
    failed: int = 0
    skipped: int = 0        # larger than --max-file-size
    bytes: int = 0

    def summary(self) -> str:
        return (f"{self.downloaded} new files ({self.bytes / 1048576:.1f} MiB), "
                f"{self.deduplicated} duplicates, {self.refreshed} refreshed links, "
                f"{self.skipped} skipped, {self.failed} failed")


class TooLarge(Exception):
    pass


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #
class _AiohttpResponse:
    def __init__(self, resp: Any):
        self._resp = resp
        self.status: int = resp.status
        self.headers = resp.headers

    async def chunks(self, size: int = 65536) -> AsyncIterator[bytes]:
        async for chunk in self._resp.content.iter_chunked(size):
            yield chunk


def aiohttp_opener(session: Any) -> Callable[[str], Any]:
    @asynccontextmanager
    async def opener(url: str):
        async with session.get(url, allow_redirects=True) as resp:
            yield _AiohttpResponse(resp)
    return opener


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def guess_extension(url: str, content_type: Optional[str]) -> str:
    ext = Path(urlparse(url).path).suffix.lower()
    if _EXT_RE.match(ext):
        return ext
    if content_type:
        guessed = mimetypes.guess_extension(content_type.split(";")[0].strip())
        if guessed and _EXT_RE.match(guessed):
            return guessed
    return ""


def relative_path(sha256: str, ext: str) -> str:
    return f"{sha256[:2]}/{sha256}{ext}"


# --------------------------------------------------------------------------- #
# Downloader
# --------------------------------------------------------------------------- #
class MediaDownloader:
    def __init__(self, archive: Any, media_dir: Path, *, kinds: tuple[str, ...] = ALL_KINDS,
                 concurrency: int = 4, max_bytes: Optional[int] = None,
                 refresh: Optional[Refresher] = None, opener: Optional[Callable] = None,
                 retries: int = 3, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 batch_size: int = 200):
        self.arc = archive
        self.media_dir = media_dir
        self.kinds = tuple(kinds)
        self.concurrency = max(1, concurrency)
        self.max_bytes = max_bytes
        self.refresh = refresh
        self.opener = opener
        self.retries = retries
        self.sleep = sleep
        self.batch_size = batch_size
        self.stats = MediaStats()
        self._done = 0

    # -- public ------------------------------------------------------------- #
    async def run(self) -> MediaStats:
        queued = self.arc.enqueue_media(self.kinds)
        if queued:
            log.info("Queued %d new media items", queued)
        (self.media_dir / ".partial").mkdir(parents=True, exist_ok=True)

        session = None
        if self.opener is None:
            import aiohttp  # installed together with discord.py
            session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=600, sock_connect=30),
                headers={"User-Agent": "discord-archiver"})
            self.opener = aiohttp_opener(session)
        try:
            sem = asyncio.Semaphore(self.concurrency)
            cursor = ("", "")
            while True:
                batch = self.arc.media_batch(self.kinds, cursor, self.batch_size)
                if not batch:
                    break
                cursor = (batch[-1]["kind"], batch[-1]["ref"])
                await asyncio.gather(*(self._guarded(sem, dict(row)) for row in batch))
        finally:
            if session is not None:
                await session.close()
            self._cleanup_partials()
        return self.stats

    # -- internals ---------------------------------------------------------- #
    async def _guarded(self, sem: asyncio.Semaphore, item: dict) -> None:
        async with sem:
            await self._process(item)
        self._done += 1
        if self._done % 100 == 0:
            log.info("Media: %d items processed (%s)", self._done, self.stats.summary())

    async def _process(self, item: dict) -> None:
        kind, ref, url = item["kind"], item["ref"], item["url"]
        refreshed = False
        last_error = "unknown error"
        for attempt in range(self.retries + 1):
            try:
                async with self.opener(url) as resp:
                    status = resp.status
                    if status == 200:
                        await self._store(item, resp, url)
                        return
                    if status in _EXPIRED_STATUSES and kind == "attachment" and not refreshed:
                        refreshed = True
                        fresh = await self._refresh(item)
                        if fresh:
                            self.stats.refreshed += 1
                            self.arc.media_set_url(kind, ref, fresh)
                            url = fresh
                            continue
                    if status == 429 or status >= 500:
                        wait = self._retry_after(resp.headers, attempt)
                        last_error = f"HTTP {status}"
                        await self.sleep(wait)
                        continue
                    return self._fail(item, "failed", f"HTTP {status}")
            except TooLarge as exc:
                return self._fail(item, "skipped", str(exc))
            except (asyncio.TimeoutError, OSError) as exc:  # includes aiohttp.ClientOSError
                last_error = f"{type(exc).__name__}: {exc}"
                await self.sleep(min(2 ** attempt, 30))
            except Exception as exc:  # noqa: BLE001 - aiohttp errors, without importing it
                if exc.__class__.__module__.split(".")[0] == "aiohttp":
                    last_error = f"{type(exc).__name__}: {exc}"
                    await self.sleep(min(2 ** attempt, 30))
                else:
                    raise
        self._fail(item, "failed", last_error)

    @staticmethod
    def _retry_after(headers: Any, attempt: int) -> float:
        try:
            return min(float(headers.get("Retry-After", "")), 120.0)
        except (TypeError, ValueError):
            return min(2.0 ** attempt, 30.0)

    async def _refresh(self, item: dict) -> Optional[str]:
        if not self.refresh or item.get("channel_id") is None or item.get("message_id") is None:
            return None
        try:
            return await self.refresh(int(item["channel_id"]), int(item["message_id"]),
                                      int(item["ref"]))
        except Exception as exc:  # noqa: BLE001 - a failed refresh must not stop the run
            log.debug("Could not refresh %s: %s", item["ref"], exc)
            return None

    def _fail(self, item: dict, status: str, error: str) -> None:
        self.arc.media_fail(item["kind"], item["ref"], status, error)
        if status == "skipped":
            self.stats.skipped += 1
        else:
            self.stats.failed += 1
            log.debug("Media %s/%s failed: %s", item["kind"], item["ref"], error)

    async def _store(self, item: dict, resp: Any, url: str) -> None:
        declared = resp.headers.get("Content-Length")
        if self.max_bytes is not None and declared and declared.isdigit() \
                and int(declared) > self.max_bytes:
            raise TooLarge(f"{int(declared)} bytes exceeds the {self.max_bytes} byte limit")

        tmp = self.media_dir / ".partial" / uuid.uuid4().hex
        digest, size = hashlib.sha256(), 0
        try:
            with open(tmp, "wb") as fh:
                async for chunk in resp.chunks():
                    size += len(chunk)
                    if self.max_bytes is not None and size > self.max_bytes:
                        raise TooLarge(f"larger than the {self.max_bytes} byte limit")
                    digest.update(chunk)
                    fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())
            sha = digest.hexdigest()
            content_type = resp.headers.get("Content-Type")
            existing = self.arc.media_file_path(sha)
            if existing and (self.media_dir / existing).is_file():
                self.stats.deduplicated += 1
                path = existing
            else:
                path = relative_path(sha, guess_extension(url, content_type))
                final = self.media_dir / path
                final.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp, final)
                self.stats.downloaded += 1
                self.stats.bytes += size
            self.arc.media_ok(item["kind"], item["ref"], sha, size, content_type, path)
        finally:
            tmp.unlink(missing_ok=True)

    def _cleanup_partials(self) -> None:
        partial = self.media_dir / ".partial"
        if partial.is_dir():
            for f in partial.iterdir():
                f.unlink(missing_ok=True)
