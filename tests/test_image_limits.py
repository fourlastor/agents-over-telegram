"""Telegram's sendPhoto dimension limits, and retry copies that no record needs."""
import sqlite3

import pytest

from agents_over_telegram import serve
from agents_over_telegram.core import CoreError, _image_type
from agents_over_telegram.mcp_server import _error_body
from test_core import bind, env, image_file, stored_images  # noqa: F401  (env is a fixture)


def png(width, height):
    return b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + width.to_bytes(4, 'big') + height.to_bytes(4, 'big') + b'\x08\x02\x00\x00\x00'


def jpeg(width, height):
    # An APP0 segment, a fill byte, then a progressive start-of-frame segment.
    return (b'\xff\xd8\xff\xe0\x00\x10' + b'JFIF\x00' + b'\x00' * 9 + b'\xff\xff\xc2\x00\x11\x08'
            + height.to_bytes(2, 'big') + width.to_bytes(2, 'big') + b'\x03' + b'\x00' * 9)


def webp(chunk, body):
    return b'RIFF\x00\x00\x00\x00WEBP' + chunk + b'\x00\x00\x00\x00' + body + b'\x00' * 8


def webp_extended(width, height):
    return webp(b'VP8X', b'\x00' * 4 + (width - 1).to_bytes(3, 'little') + (height - 1).to_bytes(3, 'little'))


def webp_lossless(width, height):
    return webp(b'VP8L', b'\x2f' + (width - 1 | height - 1 << 14).to_bytes(4, 'little'))


def webp_lossy(width, height):
    return webp(b'VP8 ', b'\x00' * 3 + b'\x9d\x01\x2a' + width.to_bytes(2, 'little') + height.to_bytes(2, 'little'))


@pytest.mark.parametrize('make', [png, jpeg, webp_extended, webp_lossless, webp_lossy])
@pytest.mark.parametrize('width, height, kind', [
    (1280, 800, 'photo'),
    (1280, 8720, 'photo'),      # exactly 10000 together
    (1280, 8721, 'document'),
    (100, 2000, 'photo'),       # exactly 20 to 1
    (100, 2001, 'document'),
    (2001, 100, 'document'),
])
def test_dimensions_decide_between_photo_and_document(make, width, height, kind):
    assert _image_type(make(width, height))[0] == kind


@pytest.mark.parametrize('data', [
    png(0, 0), png(1280, 12000)[:20], jpeg(1280, 12000)[:24], b'\xff\xd8\xff\xe0\x00\x00' + b'\x00' * 20,
    b'\xff\xd8\xff\xda' + b'\x00' * 20, b'\xff\xd8\xff', webp_extended(1280, 12000)[:28]])
def test_an_unreadable_size_stays_a_photo(data):
    assert _image_type(data)[0] == 'photo'


def test_a_long_screenshot_is_sent_as_a_file(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport)
    data = png(1280, 12000)
    result = core.send(a, 'full page', 'long', image_path=image_file(tmp_path, data, 'page.png'))
    assert result['status'] == 'sent'
    media = transport.sent[0]['media']
    assert (media['kind'], media['data'], media['mime']) == ('raw_document', data, 'image/png')
    assert media['filename'].endswith('.png')
    assert stored_images(core) == []


def test_a_long_screenshot_in_an_album_must_be_a_document(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport)
    long, short = image_file(tmp_path, png(1280, 12000), 'long.png'), image_file(tmp_path, png(10, 10), 'short.png')
    with pytest.raises(CoreError, match='image_dimensions_in_album'):
        core.send(a, 'pages', 'album', attachments=[{'path': long, 'kind': 'photo'}, {'path': short, 'kind': 'photo'}])
    assert transport.sent == [] and stored_images(core) == []
    assert 'kind document' in str(_error_body('image_dimensions_in_album'))


def test_the_sweep_removes_only_copies_no_unfinished_record_needs(env, tmp_path):
    core, transport, clock = env
    a, _ = bind(core, transport)
    transport.outcomes = ['unknown']
    unknown = core.send(a, 'uncertain', 'one', image_path=image_file(tmp_path, png(10, 10), 'a.png'))
    assert unknown['status'] == 'unknown'
    clock.advance(2)
    transport.outcomes = ['rate_limit']
    path = image_file(tmp_path, png(10, 10), 'b.png')
    queued = core.send(a, 'later', 'two', attachments=[{'path': path, 'kind': 'photo'}] * 2)
    assert queued['status'] == 'queued'
    needed = {path.name for path in stored_images(core)}
    assert len(needed) == 3
    # A damaged album value must not cost an unfinished record its copies.
    with sqlite3.connect(core.database) as db:
        db.execute("UPDATE outbox SET album='{' WHERE id=?", (queued['outbox_id'],))
    directory = core.state_dir / 'outbox-images'
    orphan = 'out_' + 'a' * 24
    for name in (f'{orphan}.png', f'{orphan}-1.file', f'.{orphan}.png.{"b" * 16}.partial', 'notes.txt'):
        (directory / name).write_bytes(b'x')
    assert core.sweep_outbox_copies() == 3
    # A file AOT did not name is not AOT's to delete.
    assert {path.name for path in stored_images(core)} == needed | {'notes.txt'}


def test_the_sweep_without_any_copies_does_nothing(env):
    core, _, _ = env
    assert core.sweep_outbox_copies() == 0


def test_the_collector_sweeps_when_it_starts_and_survives_a_failure(env, monkeypatch):
    core, _, _ = env
    directory = core.state_dir / 'outbox-images'
    directory.mkdir(mode=0o700)
    (directory / f'out_{"a" * 24}.png').write_bytes(b'x')
    logs = []

    def start():
        serve._serve(core, core.state_dir, 0, lambda _: None, lambda: False, logs.append, None, None)
    start()
    assert stored_images(core) == []
    assert 'aot serve: removed 1 leftover file copies' in logs
    monkeypatch.setattr(core, 'sweep_outbox_copies', lambda: (_ for _ in ()).throw(OSError('disk')))
    start()
    assert any('could not remove leftover file copies' in line for line in logs)
