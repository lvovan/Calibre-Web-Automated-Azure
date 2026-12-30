# -*- coding: utf-8 -*-
# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Reads comic and PDF pages without blocking the web server.

The web server is gevent without monkey patching, so a slow read (e.g. from an SMB share) in a
request handler freezes every request, including /health. `run` moves the work to a native thread
and gives up after a deadline. `read` also keeps a local copy of the open book, so turning pages
doesn't reopen it on the network share.
"""

import hashlib
import logging
import os
import shutil
import tempfile
import threading
import time

try:
    from gevent import Timeout
    from gevent.lock import Semaphore
    from gevent.threadpool import ThreadPool
except ImportError:  # pragma: no cover - Tornado fallback
    ThreadPool = None

log = logging.getLogger(__name__)

MAX_WORKERS = 4
MAX_COPIES = 2
DEFAULT_TIMEOUT = 30
DEFAULT_CACHE_MB = 1024

_pool = None
_slots = None
_copying = set()
_copy_lock = threading.Lock()


class PageTimeout(Exception):
    pass


def _env_number(name, default):
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def run(func, *args, timeout=None):
    """Returns func(*args), run in a worker thread. Raises PageTimeout after `timeout` seconds.

    A read that times out keeps its worker until the file system answers; when all workers are
    stuck, further calls time out too while the rest of the server keeps responding.
    """
    global _pool, _slots
    if ThreadPool is None:
        return func(*args)
    if timeout is None:
        timeout = _env_number("CWA_PAGE_TIMEOUT", DEFAULT_TIMEOUT)
    if _pool is None:
        _pool, _slots = ThreadPool(MAX_WORKERS), Semaphore(MAX_WORKERS)
    deadline = time.monotonic() + timeout
    if not _slots.acquire(timeout=timeout):
        raise PageTimeout("all page readers are busy")

    def call():
        # Return errors instead of raising them, so gevent doesn't print each one.
        try:
            return True, func(*args)
        except Exception as ex:
            return False, ex

    result = _pool.spawn(call)
    result.rawlink(lambda _: _slots.release())
    try:
        ok, value = result.get(timeout=max(0, deadline - time.monotonic()))
    except Timeout:
        raise PageTimeout(f"no answer after {timeout:g} seconds") from None
    if not ok:
        raise value
    return value


def _cache_dir():
    return os.environ.get("CWA_PAGE_CACHE_DIR") or os.path.join(tempfile.gettempdir(), "cwa-page-cache")


def _cache_limit():
    """Size of the local book cache in bytes; only used for network shares unless configured."""
    network_share = os.environ.get("NETWORK_SHARE_MODE", "").lower() in ("1", "true", "yes", "on")
    return int(_env_number("CWA_PAGE_CACHE_MB", DEFAULT_CACHE_MB if network_share else 0) * 1024 * 1024)


def local_copy(path):
    """Returns the local copy of a book if it is ready. Otherwise starts copying it in the
    background and returns `path`."""
    limit = _cache_limit()
    if limit <= 0:
        return path
    stat = os.stat(path)
    if stat.st_size > limit:
        return path
    name = hashlib.sha256(f"{path}\0{stat.st_mtime_ns}\0{stat.st_size}".encode("utf-8", "surrogateescape"))
    cached = os.path.join(_cache_dir(), name.hexdigest()[:32] + os.path.splitext(path)[1])
    try:
        # Record the use in atime only: the page readers key their own caches on mtime.
        os.utime(cached, ns=(time.time_ns(), os.stat(cached).st_mtime_ns))
        return cached
    except FileNotFoundError:
        pass
    with _copy_lock:
        if cached not in _copying and len(_copying) < MAX_COPIES:
            _copying.add(cached)
            threading.Thread(target=_copy, args=(path, cached, stat.st_size, limit), daemon=True).start()
    return path


def _copy(source, cached, size, limit):
    partial = cached + ".part"
    try:
        os.makedirs(os.path.dirname(cached), exist_ok=True)
        _evict(os.path.dirname(cached), limit - size)
        shutil.copyfile(source, partial)
        if os.path.getsize(partial) != size:
            raise OSError("file changed while copying")
        os.replace(partial, cached)
    except OSError as ex:
        log.warning("Cannot cache %s locally: %s", source, ex)
        try:
            os.remove(partial)
        except OSError:
            pass
    finally:
        with _copy_lock:
            _copying.discard(cached)


def _evict(directory, budget):
    """Removes leftovers of interrupted copies, then the least recently used books over `budget`."""
    files = []
    for entry in os.scandir(directory):
        try:
            if entry.name.endswith(".part"):
                with _copy_lock:
                    if entry.path[:-len(".part")] not in _copying:
                        os.remove(entry.path)
                continue
            stat = entry.stat()
            files.append((stat.st_atime_ns, stat.st_size, entry.path))
        except OSError:
            continue
    total = sum(size for _, size, _ in files)
    for _, size, path in sorted(files):
        if total <= budget:
            break
        try:
            os.remove(path)
            total -= size
        except OSError:
            continue


def read(reader, path, *args):
    """Returns reader(path, *args), reading from the local copy of the book when there is one."""
    def from_cache():
        source = local_copy(path)
        try:
            return reader(source, *args)
        except IndexError:
            raise
        except Exception:
            if source == path:
                raise
            return reader(path, *args)  # the local copy was evicted or is damaged

    return run(from_cache)
