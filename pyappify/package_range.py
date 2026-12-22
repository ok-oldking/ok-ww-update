"""Incremental updates read from a full update package with HTTP range requests.

Every file in a zip is compressed on its own, so the files that changed since
the installed version can be fetched from the full package without the rest.
This reads the zip's index and the new version's file list with a few range
requests, fetches the changed files' bytes (neighbours merged into one
request) and writes them as an incremental package with ``changes.json``, the
same package the applier takes from a release. GitHub and HTTP sources can
use this path. MirrorChyan downloads use one GET to conserve CDK quota.
A server that does not support ranges raises
:class:`RangesUnsupported` and the caller downloads the full package.
"""

import concurrent.futures
import json
import os
import posixpath
import shutil
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile

from . import _process, package_apply

PACKAGE_FILE = "pyappify-package.json"
CHANGES_FILE = "changes.json"
# The zip index and, written last before it, the new file list: one request for both
# in most apps (6,700 files take about 1 MB).
TAIL_BYTES = 2 * 1024 * 1024
MIN_REQUEST = 64 * 1024
# Unchanged bytes worth fetching to save a request.
MERGE_GAP = 256 * 1024
MAX_REQUESTS = 48
WORKERS = 6
COPY_CHUNK = 1024 * 256


class RangeError(RuntimeError):
    """The incremental package cannot be read from the full package."""


class RangesUnsupported(RangeError):
    """The server sent the whole file instead of the requested range."""


class TooLarge(RangeError):
    """So much changed that downloading the full package is as good."""


class RemoteFile:
    """A read-only, seekable view of ``url`` that fetches what is read with range
    requests, cached in a temporary file. ``prefetch`` fetches spans ahead of
    reads, so zipfile's many small reads cost no requests."""

    def __init__(self, url, size, timeout, user_agent, exit_event=None, progress=None):
        self.url = url
        self.size = int(size)
        self.timeout = timeout
        self.user_agent = user_agent
        self.exit_event = exit_event
        self.progress = progress
        self.position = 0
        self.requests = 0
        self.fetched = 0
        self._spans = []  # (start, end, offset in cache), sorted by start
        self._cache = tempfile.TemporaryFile()
        self._resolved = None
        self._lock = threading.Lock()

    # --- file interface used by zipfile ---------------------------------------

    def seekable(self):
        return True

    def readable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=os.SEEK_SET):
        if whence == os.SEEK_SET:
            self.position = offset
        elif whence == os.SEEK_CUR:
            self.position += offset
        else:
            self.position = self.size + offset
        self.position = max(0, min(self.position, self.size))
        return self.position

    def read(self, count=-1):
        start = self.position
        end = self.size if count is None or count < 0 else min(self.size, start + count)
        if end <= start:
            return b""
        span = self._covering(start, end)
        if span is None:
            self._fetch(start, min(self.size, max(end, start + MIN_REQUEST)))
            span = self._covering(start, end)
        self._cache.seek(span[2] + start - span[0])
        data = self._cache.read(end - start)
        self.position = end
        return data

    def close(self):
        self._cache.close()

    # --- fetching ---------------------------------------------------------------

    def _covering(self, start, end):
        for span in self._spans:
            if span[0] <= start and end <= span[1]:
                return span
        return None

    def prefetch(self, spans, workers=1):
        """Fetch ``spans`` that are not cached yet, ``workers`` at a time: each
        request waits a round trip, so parallel requests save most of the time."""
        spans = [span for span in spans if self._covering(*span) is None]
        if workers <= 1 or len(spans) <= 1:
            for start, end in spans:
                self._fetch(start, end)
            return
        if self._resolved is None:
            self._fetch(*spans.pop(0))  # learn the redirect once
        with concurrent.futures.ThreadPoolExecutor(min(workers, len(spans))) as pool:
            for future in [pool.submit(self._fetch, start, end) for start, end in spans]:
                future.result()

    def _open(self, start, end):
        """Open the range, at the address the first request was redirected to:
        GitHub sends every download through a redirect, which costs a round trip."""
        headers = {"User-Agent": self.user_agent, "Range": "bytes={}-{}".format(start, end - 1)}
        if self._resolved:
            try:
                return urllib.request.urlopen(urllib.request.Request(self._resolved, headers=headers),
                                              timeout=self.timeout)
            except urllib.error.HTTPError as error:
                if error.code not in (401, 403, 404, 410):
                    raise
                self._resolved = None
        self._lock = threading.Lock()  # the signed address expired
        response = urllib.request.urlopen(urllib.request.Request(self.url, headers=headers), timeout=self.timeout)
        self._resolved = response.geturl()
        return response

    def _fetch(self, start, end):
        _process._raise_if_exit_requested(self.exit_event)
        with self._open(start, end) as response, tempfile.TemporaryFile() as part:
            content_range = response.headers.get("Content-Range") or ""
            if response.status != 206 or not content_range.startswith("bytes {}-".format(start)):
                raise RangesUnsupported("the server does not send ranges (HTTP {})".format(response.status))
            remaining = end - start
            while remaining:
                _process._raise_if_exit_requested(self.exit_event)
                chunk = response.read(min(COPY_CHUNK, remaining))
                if not chunk:
                    raise RangeError("the download ended early")
                part.write(chunk)
                remaining -= len(chunk)
                with self._lock:
                    self.fetched += len(chunk)
                    if self.progress:
                        self.progress(self.fetched)
            part.seek(0)
            with self._lock:
                self._cache.seek(0, os.SEEK_END)
                offset = self._cache.tell()
                shutil.copyfileobj(part, self._cache, COPY_CHUNK)
                self.requests += 1
                self._spans.append((start, end, offset))
                self._spans.sort()


def merge_spans(spans, gap=MERGE_GAP, max_requests=MAX_REQUESTS):
    """Merge sorted (start, end) spans closer than ``gap``, widening the gap
    until at most ``max_requests`` remain."""
    spans = sorted(spans)
    while True:
        merged = []
        for start, end in spans:
            if merged and start - merged[-1][1] <= gap:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        if len(merged) <= max_requests:
            return merged
        gap *= 2


def entry_spans(zip_file, names):
    """Byte span of each named entry: its local header to the next entry."""
    infos = sorted(zip_file.infolist(), key=lambda info: info.header_offset)
    starts = [info.header_offset for info in infos]
    end_of_entries = zip_file.start_dir
    following = {info.filename: (starts[index + 1] if index + 1 < len(infos) else end_of_entries)
                 for index, info in enumerate(infos)}
    return [(zip_file.getinfo(name).header_offset, following[name]) for name in names]


def diff_files(old_files, new_files):
    """changes.json for going from ``old_files`` to ``new_files`` (manifest file maps)."""
    added = sorted(rel for rel in new_files if rel not in old_files)
    modified = sorted(rel for rel, info in new_files.items()
                      if rel in old_files and old_files[rel].get("sha256") != info.get("sha256"))
    deleted = sorted(rel for rel in old_files if rel not in new_files)

    def parents(rels):
        dirs = set()
        for rel in rels:
            parent = posixpath.dirname(rel)
            while parent:
                dirs.add(parent)
                parent = posixpath.dirname(parent)
        return dirs

    old_dirs, new_dirs = parents(old_files), parents(new_files)
    return {
        "added": added,
        "modified": modified,
        "deleted": deleted,
        "added_dir": sorted(new_dirs - old_dirs),
        "deleted_dir": sorted(old_dirs - new_dirs),
    }


def build_incremental(url, size, old_package, version, target, timeout, user_agent,
                      exit_event=None, log=None, max_ratio=0.7):
    """Write the incremental package from ``old_package`` to ``version`` at ``target``,
    reading the full package at ``url`` (``size`` bytes) with range requests.

    Returns ``{"changes", "requests", "fetched"}``. Raises RangesUnsupported,
    TooLarge or RangeError when the full package should be downloaded instead.
    """
    if not size:
        raise RangeError("the full package's size is unknown")
    remote = RemoteFile(url, size, timeout, user_agent, exit_event)
    try:
        remote.prefetch([(max(0, remote.size - TAIL_BYTES), remote.size)])
        try:
            full = zipfile.ZipFile(remote)
        except zipfile.BadZipFile as error:
            raise RangeError("the full package is not a zip: {}".format(error)) from None
        try:
            prefix = package_apply.app_prefix(full.NameToInfo)
        except package_apply.ApplyError as error:
            raise RangeError(str(error)) from None
        package_name = prefix + PACKAGE_FILE
        remote.prefetch(entry_spans(full, [package_name]))
        new_bytes = full.read(package_name)
        new_package = json.loads(new_bytes.decode("utf-8-sig"))
        try:
            package_apply.validate_identity(old_package, new_package, version)
        except package_apply.ApplyError as error:
            raise RangeError(str(error)) from None
        new_files = new_package.get("files") or {}
        changes = diff_files(old_package.get("files") or {}, new_files)
        writes = changes["added"] + changes["modified"]
        missing = [rel for rel in writes if prefix + rel not in full.NameToInfo]
        if missing:
            raise RangeError("the full package lacks {}".format(missing[0]))
        spans = merge_spans(entry_spans(full, [prefix + rel for rel in writes]))
        needed = sum(end - start for start, end in spans)
        if needed > max_ratio * remote.size:
            raise TooLarge("{:.0f}% of the full package changed".format(100 * needed / remote.size))
        if log:
            log.info("pyappify fetching %d changed files (%.1f MB) from the full package in %d requests",
                     len(writes), needed / 1024 ** 2, len(spans))
        remote.prefetch(spans, WORKERS)
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
        partial = target + ".part"
        try:
            with zipfile.ZipFile(partial, "w", zipfile.ZIP_STORED, allowZip64=True) as output:
                for rel in writes:
                    _process._raise_if_exit_requested(exit_event)
                    # zipfile checks each file's CRC as it reads it.
                    with full.open(prefix + rel) as source,                             output.open(prefix + rel, "w", force_zip64=True) as sink:
                        shutil.copyfileobj(source, sink, COPY_CHUNK)
                output.writestr(package_name, new_bytes)
                output.writestr(CHANGES_FILE, json.dumps(
                    {key: [prefix + rel for rel in rels] for key, rels in changes.items()}, indent=2))
            os.replace(partial, target)
        except BaseException:
            if os.path.exists(partial):
                os.remove(partial)
            raise
        return {"changes": changes, "requests": remote.requests, "fetched": remote.fetched}
    except zipfile.BadZipFile as error:
        raise RangeError("the full package is damaged: {}".format(error)) from None
    except urllib.error.HTTPError as error:
        if error.code == 416:
            raise RangesUnsupported("the server refused the range (HTTP 416)") from None
        raise RangeError("HTTP {}".format(error.code)) from None
    finally:
        remote.close()
