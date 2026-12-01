"""attachments: several files in one message_send, posted as one Telegram album."""
import pytest

from agents_over_telegram.core import CoreError
from agents_over_telegram.mcp_server import _error_body, relayed
from test_core import bind, env, stored_images  # noqa: F401  (env is a fixture)

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
JPEG = b'\xff\xd8\xff\xe0' + b'\x00' * 32
GIF = b'GIF89a' + b'\x00' * 32
MP4 = b'\x00\x00\x00\x18ftypisom' + b'\x00' * 64
LABEL = '[Agent: Alpha | shared bot @aot_test_bot]'


def write(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_photos_and_a_video_go_out_as_one_album_with_the_caption(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport, topic=7)
    result = core.send(a, 'before and after', 'album', attachments=[
        {'path': write(tmp_path, 'before.png', PNG), 'kind': 'photo'},
        {'path': write(tmp_path, 'after.jpg', JPEG), 'kind': 'photo'},
        {'path': write(tmp_path, 'run.mp4', MP4), 'kind': 'video'}])
    assert result['status'] == 'sent' and 'documents' not in result
    [album] = transport.sent
    assert album['caption'] == LABEL + '\nbefore and after' and album['message_thread_id'] == 7
    assert [(item['kind'], item['data'], item['mime']) for item in album['album']] == [
        ('photo', PNG, 'image/png'), ('photo', JPEG, 'image/jpeg'), ('video', MP4, 'video/mp4')]
    assert result['message_id'] == album['message_id']
    assert stored_images(core) == []


def test_documents_only_form_one_album_and_keep_their_names(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport)
    core.send(a, 'the repro', 'docs', attachments=[
        {'path': write(tmp_path, 'Main.kt', b'fun main() {}\n'), 'kind': 'document'},
        {'path': write(tmp_path, 'shot.png', PNG), 'kind': 'document'}])
    [album] = transport.sent
    assert [(item['kind'], item['filename']) for item in album['album']] == [
        ('document', 'Main.kt'), ('document', 'shot.png')]


def test_a_mixed_list_is_split_into_media_then_documents(env, tmp_path):
    core, transport, clock = env
    a, _ = bind(core, transport)
    result = core.send(a, 'evidence', 'mixed', attachments=[
        {'path': write(tmp_path, 'log.txt', b'boom\n'), 'kind': 'document'},
        {'path': write(tmp_path, 'a.png', PNG), 'kind': 'photo'},
        {'path': write(tmp_path, 'b.png', PNG), 'kind': 'photo'}])
    # The documents post follows once the bot's pacing allows the next send.
    assert result['status'] == 'sent' and result['documents']['status'] == 'queued'
    clock.advance(2)
    core.flush()
    assert core.delivery_status(a, result['documents']['outbox_id'])['status'] == 'sent'
    media, documents = transport.sent
    assert media['caption'] == LABEL + '\nevidence' and len(media['album']) == 2
    # A lone document is no album; it goes out as one file under the label alone.
    assert documents['caption'] == LABEL
    assert (documents['media']['kind'], documents['media']['filename']) == ('raw_document', 'log.txt')
    # Repeating the key returns both posts again and sends nothing new.
    again = core.send(a, 'evidence', 'mixed', attachments=[
        {'path': str(tmp_path / 'log.txt'), 'kind': 'document'},
        {'path': str(tmp_path / 'a.png'), 'kind': 'photo'},
        {'path': str(tmp_path / 'b.png'), 'kind': 'photo'}])
    assert again['outbox_id'] == result['outbox_id'] and again['documents']['status'] == 'sent'
    assert len(transport.sent) == 2


@pytest.mark.parametrize('attachments_for, code', [
    (lambda p: [{'path': p['a'], 'kind': 'photo'}], 'invalid_attachments'),  # fewer than 2
    (lambda p: [{'path': p['a'], 'kind': 'photo'}] * 11, 'invalid_attachments'),
    (lambda p: [{'path': p['a'], 'kind': 'sticker'}, {'path': p['a'], 'kind': 'photo'}], 'invalid_attachments'),
    (lambda p: [{'path': p['a'], 'kind': 'photo', 'caption': 'x'}, {'path': p['a'], 'kind': 'photo'}],
     'invalid_attachments'),
    (lambda p: [{'path': p['gif'], 'kind': 'photo'}, {'path': p['a'], 'kind': 'photo'}], 'gif_in_album'),
    (lambda p: [{'path': p['a'], 'kind': 'video'}, {'path': p['a'], 'kind': 'photo'}], 'unsupported_video_type'),
    (lambda p: [{'path': p['env'], 'kind': 'document'}, {'path': p['a'], 'kind': 'photo'}],
     'unsupported_file_type'),
])
def test_bad_lists_are_refused_before_anything_is_stored(env, tmp_path, attachments_for, code):
    core, transport, _ = env
    a, _ = bind(core, transport)
    paths = {'a': write(tmp_path, 'a.png', PNG), 'gif': write(tmp_path, 'g.gif', GIF),
             'env': write(tmp_path, '.env', b'TOKEN=x\n')}
    with pytest.raises(CoreError, match=code):
        core.send(a, 'x', 'bad', attachments=attachments_for(paths))
    assert transport.sent == [] and stored_images(core) == []


def test_attachments_cannot_be_combined_with_a_single_path(env, tmp_path):
    core, transport, _ = env
    a, _ = bind(core, transport)
    png = write(tmp_path, 'a.png', PNG)
    with pytest.raises(CoreError, match='image_and_file'):
        core.send(a, 'x', 'both', image_path=png,
                  attachments=[{'path': png, 'kind': 'photo'}, {'path': png, 'kind': 'photo'}])


def test_the_total_size_is_limited(env, tmp_path, monkeypatch):
    from agents_over_telegram import core as core_module
    core, transport, _ = env
    a, _ = bind(core, transport)
    monkeypatch.setattr(core_module, 'MAX_ALBUM_BYTES', len(PNG) + 1)
    png = write(tmp_path, 'a.png', PNG)
    with pytest.raises(CoreError, match='attachments_too_large'):
        core.send(a, 'x', 'big', attachments=[{'path': png, 'kind': 'photo'}, {'path': png, 'kind': 'photo'}])


def test_a_queued_album_is_sent_later_from_its_copies(env, tmp_path):
    core, transport, clock = env
    a, _ = bind(core, transport)
    first, second = tmp_path / 'a.png', tmp_path / 'b.jpg'
    first.write_bytes(PNG)
    second.write_bytes(JPEG)
    transport.outcomes = ['rate_limit']
    result = core.send(a, 'later', 'later', attachments=[
        {'path': str(first), 'kind': 'photo'}, {'path': str(second), 'kind': 'photo'}])
    assert result['status'] == 'queued' and len(stored_images(core)) == 2
    first.unlink()
    second.unlink()
    clock.advance(31)
    core.flush()
    assert core.delivery_status(a, result['outbox_id'])['status'] == 'sent'
    assert [item['data'] for item in transport.sent[-1]['album']] == [PNG, JPEG]
    assert stored_images(core) == []


def test_an_unknown_album_keeps_its_copies_until_resolved(env, tmp_path):
    core, transport, clock = env
    a, _ = bind(core, transport)
    png = write(tmp_path, 'a.png', PNG)
    transport.outcomes = ['unknown']
    result = core.send(a, 'unsure', 'unk', attachments=[{'path': png, 'kind': 'photo'},
                                                         {'path': png, 'kind': 'photo'}])
    assert result['status'] == 'unknown' and len(stored_images(core)) == 2
    core.resolve_unknown(result['outbox_id'], 'cancel')
    assert stored_images(core) == []


def test_album_sends_stay_with_the_agent_and_errors_explain_themselves():
    called = []
    assert relayed(lambda name, arguments: called.append(name), 'message_send',
                   {'text': 'x', 'idempotency_key': 'k',
                    'attachments': [{'path': '/a.png', 'kind': 'photo'}, {'path': '/b.png', 'kind': 'photo'}]}) is None
    assert called == []
    for code in ('invalid_attachments', 'gif_in_album', 'attachments_too_large'):
        assert _error_body(code)['error']['message']


def test_a_mixed_list_must_fit_both_posts_in_the_send_limit(env, tmp_path, monkeypatch):
    core, transport, clock = env
    a, _ = bind(core, transport)
    limits = core._limits
    monkeypatch.setattr(core, '_limits', lambda db: {**limits(db), 'client_send_limit': 3})
    core.send(a, 'first', 'fill-1')
    clock.advance(2)
    core.send(a, 'second', 'fill-2')
    png, log = write(tmp_path, 'a.png', PNG), write(tmp_path, 'run.log', b'x\n')
    # Two sends used, one left: the two posts of a mixed list do not fit.
    with pytest.raises(CoreError, match='client_limit') as error:
        core.send(a, 'x', 'mixed', attachments=[{'path': png, 'kind': 'photo'}, {'path': log, 'kind': 'document'}])
    assert error.value.details['retry_at'] is not None
    # A single album still fits.
    assert core.send(a, 'x', 'one', attachments=[{'path': png, 'kind': 'photo'},
                                                 {'path': png, 'kind': 'photo'}])['status'] in ('sent', 'queued')


def test_a_mixed_list_is_refused_when_a_limit_allows_only_one_send(env, tmp_path, monkeypatch):
    core, transport, _ = env
    a, _ = bind(core, transport)
    limits = core._limits
    monkeypatch.setattr(core, '_limits', lambda db: {**limits(db), 'client_send_limit': 1})
    png, log = write(tmp_path, 'a.png', PNG), write(tmp_path, 'run.log', b'x\n')
    with pytest.raises(CoreError, match='mixed_attachments_over_limit'):
        core.send(a, 'x', 'mixed', attachments=[{'path': png, 'kind': 'photo'}, {'path': log, 'kind': 'document'}])
    assert transport.sent == [] and stored_images(core) == []
    assert _error_body('mixed_attachments_over_limit')['error']['message']
