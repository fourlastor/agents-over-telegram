"""file_path: an agent sends one local file from a safe list as a Telegram document."""
import zipfile

import pytest

from agents_over_telegram.core import CoreError, MAX_FILE_BYTES
from agents_over_telegram.mcp_server import _error_body, relayed
from test_core import bind, env, stored_images  # noqa: F401  (env is a fixture)

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
MP4 = b'\x00\x00\x00\x18ftypisom' + b'\x00' * 64
MOV = b'\x00\x00\x00\x14ftypqt  ' + b'\x00' * 64
WEBM = b'\x1a\x45\xdf\xa3' + b'\x00' * 64


def write(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_a_source_file_is_published_as_a_document_with_its_name(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport, topic=7)
    path = write(tmp_path, 'Main.kt', b'fun main() = println("hi")\n')
    result = core.send(a, 'the repro', 'file-1', file_path=path)
    assert result['status'] == 'sent'
    [message] = transport.sent
    assert message['message_thread_id'] == 7
    assert message['caption'] == '[Agent: Alpha | shared bot @aot_test_bot]\nthe repro'
    assert message['media'] == {**message['media'], 'kind': 'raw_document', 'filename': 'Main.kt',
                                'mime': 'text/plain', 'data': b'fun main() = println("hi")\n'}
    assert stored_images(core) == []


def test_a_zip_archive_is_allowed(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport)
    path = tmp_path / 'repro.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('build.gradle.kts', 'plugins {}\n')
    assert core.send(a, 'zip', 'zip-1', file_path=str(path))['status'] == 'sent'
    assert transport.sent[0]['media']['mime'] == 'application/zip'


@pytest.mark.parametrize('name, data', [
    ('.env', b'TOKEN=abc\n'),  # no extension
    ('config.env', b'TOKEN=abc\n'),
    ('id_ed25519', b'key\n'),
    ('server.pem', b'cert\n'),
    ('photo.png', b'not really a png'),  # media must match its extension
    ('clip.mp4', b'not really a video'),
    ('tool.exe', b'MZ\x90\x00'),
    ('notes.txt', b'\xff\xfe not utf-8'),
    ('notes.txt', b'nul \x00 inside'),
    ('fake.zip', b'just text, not an archive'),
])
def test_types_off_the_safe_list_are_refused_before_anything_is_stored(env, tmp_path, name, data):
    core, transport, _ = env
    a, _ = bind(core, transport)
    with pytest.raises(CoreError, match='unsupported_file_type'):
        core.send(a, 'x', 'bad', file_path=write(tmp_path, name, data))
    assert transport.sent == [] and stored_images(core) == []


def test_a_private_key_is_refused_even_in_an_allowed_type(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport)
    key = b'notes\n-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n'
    with pytest.raises(CoreError, match='file_has_private_key'):
        core.send(a, 'x', 'key', file_path=write(tmp_path, 'notes.md', key))
    assert transport.sent == []


def test_unusable_paths_empty_and_oversized_files_are_refused(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport)
    for bad in [str(tmp_path / 'missing.md'), 'relative.md', '']:
        with pytest.raises(CoreError, match='invalid_file'):
            core.send(a, 'x', 'path', file_path=bad)
    (tmp_path / 'folder.md').mkdir()
    with pytest.raises(CoreError, match='invalid_file'):
        core.send(a, 'x', 'dir', file_path=str(tmp_path / 'folder.md'))
    with pytest.raises(CoreError, match='invalid_file'):
        core.send(a, 'x', 'empty', file_path=write(tmp_path, 'empty.md', b''))
    big = tmp_path / 'big.log'
    with open(big, 'wb') as handle:
        handle.truncate(MAX_FILE_BYTES + 1)
    with pytest.raises(CoreError, match='file_too_large'):
        core.send(a, 'x', 'big', file_path=str(big))
    assert transport.sent == []


def test_image_and_file_together_are_refused(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport)
    with pytest.raises(CoreError, match='image_and_file'):
        core.send(a, 'x', 'both', image_path=write(tmp_path, 'a.png', PNG),
                  file_path=write(tmp_path, 'a.md', b'# hi\n'))


def test_the_published_name_is_made_safe_for_the_upload_header():
    # Windows does not allow quotes in file names, so this checks the helper directly.
    from agents_over_telegram.core import _upload_name
    assert _upload_name('my "repro"\r\nnotes.md') == 'my__repro___notes.md'
    assert _upload_name('Main.kt') == 'Main.kt'
    assert len(_upload_name('a' * 300 + '.md')) == 203


def test_the_key_covers_the_file_content_and_name(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport)
    first = core.send(a, 'patch', 'p', file_path=write(tmp_path, 'fix.patch', b'--- a\n+++ b\n'))
    assert core.send(a, 'patch', 'p', file_path=write(tmp_path, 'fix.patch', b'--- a\n+++ b\n')) == first
    with pytest.raises(CoreError, match='idempotency_conflict'):
        core.send(a, 'patch', 'p', file_path=write(tmp_path, 'fix.patch', b'--- c\n'))
    with pytest.raises(CoreError, match='idempotency_conflict'):
        core.send(a, 'patch', 'p', file_path=write(tmp_path, 'other.patch', b'--- a\n+++ b\n'))
    assert len(transport.sent) == 1


def test_a_queued_file_is_sent_later_from_the_stored_copy(env, tmp_path):
    core, transport, clock = env
    a, _ = bind(core, transport)
    source = tmp_path / 'README.md'
    source.write_bytes(b'# Repro\n')
    transport.outcomes = ['rate_limit']
    result = core.send(a, 'later', 'later', file_path=str(source))
    assert result['status'] == 'queued' and len(stored_images(core)) == 1
    source.unlink()
    clock.advance(31)
    core.flush()
    assert core.delivery_status(a, result['outbox_id'])['status'] == 'sent'
    assert transport.sent[-1]['media']['filename'] == 'README.md'
    assert transport.sent[-1]['media']['data'] == b'# Repro\n'
    assert stored_images(core) == []


def test_file_sends_stay_with_the_agent_and_errors_explain_themselves():
    called = []
    assert relayed(lambda name, arguments: called.append(name), 'message_send',
                   {'text': 'x', 'idempotency_key': 'k', 'file_path': '/tmp/a.md'}) is None
    assert called == []
    for code in ('invalid_file', 'file_too_large', 'unsupported_file_type', 'file_has_private_key', 'image_and_file'):
        assert _error_body(code)['error']['message']


@pytest.mark.parametrize('name, data, mime', [('shot.png', PNG, 'image/png'), ('clip.mp4', MP4, 'video/mp4'),
                                              ('clip.webm', WEBM, 'video/webm')])
def test_images_and_videos_as_files_arrive_as_the_same_bytes(env, tmp_path, name, data, mime):
    core, transport, _ = env
    a, _ = bind(core, transport)
    assert core.send(a, 'evidence', 'media', file_path=write(tmp_path, name, data))['status'] == 'sent'
    media = transport.sent[0]['media']
    # raw_document: Telegram is told not to convert the file into a photo or video.
    assert (media['kind'], media['filename'], media['mime'], media['data']) == ('raw_document', name, mime, data)


@pytest.mark.parametrize('data, mime', [(MP4, 'video/mp4'), (MOV, 'video/quicktime'), (WEBM, 'video/webm')])
def test_a_video_is_published_as_a_playable_video(env, tmp_path, data, mime):
    core, transport, clock = env
    a, _ = bind(core, transport)
    transport.outcomes = ['rate_limit']
    result = core.send(a, 'recording', 'video', video_path=write(tmp_path, 'any-name.bin', data))
    assert result['status'] == 'queued'
    clock.advance(31)
    core.flush()
    assert core.delivery_status(a, result['outbox_id'])['status'] == 'sent'
    media = transport.sent[-1]['media']
    assert (media['kind'], media['mime'], media['data']) == ('video', mime, data)
    assert stored_images(core) == []


def test_bad_videos_are_refused(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport)
    with pytest.raises(CoreError, match='unsupported_video_type'):
        core.send(a, 'x', 'v1', video_path=write(tmp_path, 'a.mp4', b'not a video'))
    with pytest.raises(CoreError, match='invalid_video'):
        core.send(a, 'x', 'v2', video_path=str(tmp_path / 'missing.mp4'))
    with pytest.raises(CoreError, match='image_and_file'):
        core.send(a, 'x', 'v3', video_path=write(tmp_path, 'b.mp4', MP4), image_path=write(tmp_path, 'b.png', PNG))
    assert transport.sent == []
    for code in ('invalid_video', 'video_too_large', 'unsupported_video_type'):
        assert _error_body(code)['error']['message']


def test_a_large_upload_is_queued_for_the_next_flush(env, tmp_path, monkeypatch):
    from agents_over_telegram import core as core_module
    core, transport, _ = env
    a, _ = bind(core, transport)
    monkeypatch.setattr(core_module, 'INLINE_UPLOAD_BYTES', 10)
    result = core.send(a, 'big log', 'big', file_path=write(tmp_path, 'run.log', b'x' * 11))
    assert result['status'] == 'queued' and transport.sent == []
    core.flush()
    assert core.delivery_status(a, result['outbox_id'])['status'] == 'sent'
