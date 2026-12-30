# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Tests for reading book pages off the web server's event loop (cps/page_io.py)."""

import importlib.util
import os
import threading
import time

import pytest

gevent = pytest.importorskip('gevent')

_PATH = os.path.join(os.path.dirname(__file__), '..', '..', 'cps', 'page_io.py')


@pytest.fixture
def page_io(monkeypatch, tmp_path):
    monkeypatch.setenv('CWA_PAGE_CACHE_DIR', str(tmp_path / 'cache'))
    monkeypatch.delenv('CWA_PAGE_CACHE_MB', raising=False)
    monkeypatch.delenv('NETWORK_SHARE_MODE', raising=False)
    spec = importlib.util.spec_from_file_location('page_io_under_test', _PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def contents(path):
    with open(path, 'rb') as f:
        return path, f.read()


def wait_for_copies(page_io):
    deadline = time.monotonic() + 5
    while page_io._copying and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not page_io._copying


def test_blocked_read_times_out_while_the_event_loop_keeps_running(page_io):
    release = threading.Event()
    ticks = []

    def tick():
        while True:
            ticks.append(1)
            gevent.sleep(0.02)

    ticker = gevent.spawn(tick)
    try:
        with pytest.raises(page_io.PageTimeout):
            page_io.run(release.wait, timeout=0.3)
        assert len(ticks) >= 5

        # Once every worker is stuck, callers are turned away instead of queueing forever.
        for _ in range(page_io.MAX_WORKERS - 1):
            with pytest.raises(page_io.PageTimeout):
                page_io.run(release.wait, timeout=0.05)
        with pytest.raises(page_io.PageTimeout, match='busy'):
            page_io.run(lambda: 'never', timeout=0.05)
    finally:
        release.set()
        ticker.kill()
    assert page_io.run(lambda: 'recovered', timeout=5) == 'recovered'


def test_results_and_errors_come_back_from_the_worker(page_io):
    assert page_io.run(divmod, 7, 2) == (3, 1)
    with pytest.raises(IndexError):
        page_io.run([].__getitem__, 0)


def test_local_disk_libraries_are_read_in_place(page_io, tmp_path):
    book = tmp_path / 'book.cbz'
    book.write_bytes(b'pages')
    assert page_io.read(contents, str(book)) == (str(book), b'pages')
    assert not (tmp_path / 'cache').exists()


def test_network_share_books_are_read_from_a_local_copy(page_io, monkeypatch, tmp_path):
    monkeypatch.setenv('NETWORK_SHARE_MODE', 'true')
    book = tmp_path / 'book.cbz'
    book.write_bytes(b'version 1')

    assert page_io.read(contents, str(book)) == (str(book), b'version 1')
    wait_for_copies(page_io)
    cached, data = page_io.read(contents, str(book))
    assert cached.startswith(str(tmp_path / 'cache')) and cached.endswith('.cbz')
    assert data == b'version 1'
    mtime = os.stat(cached).st_mtime_ns
    page_io.read(contents, str(book))
    assert os.stat(cached).st_mtime_ns == mtime  # the readers' own caches stay valid

    book.write_bytes(b'version two')
    assert page_io.read(contents, str(book)) == (str(book), b'version two')


def test_unreadable_local_copy_falls_back_to_the_share(page_io, monkeypatch, tmp_path):
    monkeypatch.setenv('NETWORK_SHARE_MODE', 'true')
    book = tmp_path / 'book.cbz'
    book.write_bytes(b'good')
    page_io.read(contents, str(book))
    wait_for_copies(page_io)
    cached = page_io.local_copy(str(book))
    assert cached != str(book)
    with open(cached, 'wb') as f:
        f.write(b'junk')

    def strict(path):
        data = contents(path)[1]
        if data != b'good':
            raise ValueError('damaged')
        return path

    assert page_io.read(strict, str(book)) == str(book)


def test_cache_stays_within_its_size_limit(page_io, monkeypatch, tmp_path):
    monkeypatch.setenv('CWA_PAGE_CACHE_MB', str(250 / (1024 * 1024)))
    books = []
    for name in 'abc':
        book = tmp_path / f'{name}.cbz'
        book.write_bytes(name.encode() * 100)
        books.append(str(book))
    leftover = tmp_path / 'cache' / 'dead.cbz.part'
    leftover.parent.mkdir()
    leftover.write_bytes(b'interrupted')

    for book in books[:2]:
        page_io.local_copy(book)
        wait_for_copies(page_io)
    first = page_io.local_copy(books[0])  # now the most recently used
    page_io.local_copy(books[2])
    wait_for_copies(page_io)

    cached = sorted(contents(str(p))[1][:1] for p in (tmp_path / 'cache').iterdir())
    assert cached == [b'a', b'c']
    assert os.path.exists(first) and not leftover.exists()

    big = tmp_path / 'big.cbz'
    big.write_bytes(b'x' * 300)
    assert page_io.local_copy(str(big)) == str(big)
    assert not page_io._copying
