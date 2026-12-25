"""Telegram HTTP and deterministic fake transport; no network exception text escapes."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import threading
import urllib.error
import urllib.request

from . import compat
from .net import NotConnected, RacingHTTPSHandler
from .credentials import load_token, private_directory, read_private_json, validate_token, write_private_json


class TransportError(Exception):
    def __init__(self, code="transport_failure", retry_after=None, migrate_to_chat_id=None, bad_entities=False):
        # Codes are controlled by us; never use Telegram descriptions/URLs here.
        self.code = code if isinstance(code, (int, str)) else "transport_failure"
        self.retry_after = retry_after
        # Set only on a 400 that says the group became this supergroup.
        self.migrate_to_chat_id = migrate_to_chat_id
        # Set only on a 400 that says the formatted text could not be parsed.
        # Nothing was sent, so the caller may send the plain text instead.
        self.bad_entities = bad_entities
        super().__init__(str(self.code))


def _bad_entities(description):
    """True when a 400 description says Telegram could not parse the formatting."""
    return isinstance(description, str) and "can't parse entities" in description.lower()


def _migrate_to(parameters):
    """The new chat id a rejection names after a group became a supergroup, or None."""
    target = parameters.get("migrate_to_chat_id") if isinstance(parameters, dict) else None
    return target if type(target) is int and target < 0 else None


# The connection to Telegram failed before the request was sent (issue 150).
NOT_CONNECTED = "not_connected"


class UnknownSend(TransportError):
    def __init__(self, code="unknown_send", retry_after=None):
        super().__init__(code, retry_after)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Owner-action answers (panel answers and edits, button answers) wait at most
# this long per attempt; the core tries once more after a timeout. Telegram
# drops a widget answer that comes later than 15 s anyway.
OWNER_ANSWER_TIMEOUT = 5
# A photo or document upload waits this long, per socket operation, for
# Telegram's answer. Telegram can take well over the 15 s of a text send to
# process an upload of a few megabytes, and a send that times out has an
# uncertain outcome: it may already be in the chat (issue 144). It stays
# below the hosts' MCP tool timeouts (60 s by default in Codex) and the
# relay's 90 s call timeout, so the agent still gets the send's outcome.
MEDIA_SEND_TIMEOUT = 45
MAX_MEDIA_SEND_TIMEOUT = 600
SCALED_UPLOAD_BYTES = 10 * 1024 * 1024


class TelegramTransport:
    def __init__(self, token, *, opener=None):
        self._token = validate_token(token)
        self._opener = opener or urllib.request.build_opener(
            _NoRedirect(), urllib.request.ProxyHandler({}), RacingHTTPSHandler())

    def _call(self, method, params, *, sending=False, timeout=15, expects="message"):
        return self._post(method, json.dumps(params).encode(), "application/json",
                          sending=sending, timeout=timeout, expects=expects)

    def _post(self, method, body, content_type, *, sending=False, timeout=15, expects="message"):
        request = urllib.request.Request(
            "https://api.telegram.org/bot" + self._token + "/" + method,
            data=body, headers={"Content-Type": content_type}, method="POST")
        try:
            try:
                with self._opener.open(request, timeout=timeout) as response:
                    data = response.read(2_000_001)
            except urllib.error.HTTPError as error:
                code = error.code
                # Do not trust response bodies or redirects. Only definite client
                # rejection is retryable; server failure may follow acceptance.
                if code == 429:
                    try:
                        raw = json.loads(error.read(16384))
                        retry = raw.get("parameters", {}).get("retry_after", 30)
                        retry = max(1, min(86400, int(retry)))
                    except Exception:
                        retry = 30
                    raise TransportError(429, retry) from None
                if code == 400:
                    # Only the integer migrate_to_chat_id and whether the
                    # formatting failed to parse are read from the body.
                    try:
                        raw = json.loads(error.read(16384))
                        migrate, bad = _migrate_to(raw.get("parameters")), _bad_entities(raw.get("description"))
                    except Exception:
                        migrate, bad = None, False
                    raise TransportError(code, migrate_to_chat_id=migrate, bad_entities=bad) from None
                if 400 <= code < 500:
                    raise TransportError(code) from None
                raise UnknownSend() if sending else TransportError("http_failure") from None
            if len(data) > 2_000_000:
                raise ValueError()
            payload = json.loads(data)
            if not isinstance(payload, dict):
                raise ValueError()
            if payload.get("ok") is not True:
                code = payload.get("error_code")
                if type(code) is int and 400 <= code < 500:
                    retry = payload.get("parameters", {}).get("retry_after", 30) if code == 429 else None
                    if retry is not None:
                        retry = max(1, min(86400, int(retry)))
                    migrate = _migrate_to(payload.get("parameters")) if code == 400 else None
                    bad = code == 400 and _bad_entities(payload.get("description"))
                    raise TransportError(code, retry, migrate_to_chat_id=migrate, bad_entities=bad)
                raise UnknownSend() if sending else TransportError("invalid_response")
            result = payload["result"]
            if sending and expects == "message" and (not isinstance(result, dict) or type(result.get("message_id")) is not int):
                raise ValueError()
            # sendMediaGroup answers with one message per album item.
            if sending and expects == "messages" and (
                    not isinstance(result, list) or not result
                    or any(not isinstance(item, dict) or type(item.get("message_id")) is not int for item in result)):
                raise ValueError()
            # setMessageReaction answers with the bare boolean True.
            if sending and expects == "bool" and result is not True:
                raise ValueError()
            return result
        except TransportError:
            raise
        except Exception as error:
            if sending and (isinstance(error, NotConnected)
                            or isinstance(getattr(error, "reason", None), NotConnected)):
                # Nothing reached Telegram: a definite failure, even for a send.
                raise TransportError(NOT_CONNECTED) from None
            if sending:
                raise UnknownSend() from None
            # Named apart, so a call that hung until its timeout can be told
            # from one the network refused.
            timed_out = isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError)
            raise TransportError("timeout" if timed_out else "transport_failure") from None

    def get_me(self):
        result = self._call("getMe", {})
        if not isinstance(result, dict) or type(result.get("id")) is not int or result.get("is_bot") is not True:
            raise TransportError("invalid_bot_identity")
        return result

    def get_webhook_info(self):
        result = self._call("getWebhookInfo", {})
        if not isinstance(result, dict) or not isinstance(result.get("url"), str):
            raise TransportError("invalid_webhook_status")
        return {"url": result["url"]}  # Never exposed as diagnostic output.

    def get_updates(self, offset, timeout=0):
        timeout = max(0, min(20, int(timeout)))
        result = self._call("getUpdates", {"offset": offset, "timeout": timeout, "limit": 100,
            # message_reaction must be named explicitly; Telegram never sends it by
            # default, and only while the bot is an administrator in the chat.
            # callback_query carries the owner's Approve or Decline button presses.
            # widget_query carries requests from the owner's settings panel.
            "allowed_updates": ["message", "edited_message", "my_chat_member", "message_reaction",
                                "callback_query", "widget_query"]}, timeout=timeout + 15)
        if not isinstance(result, list):
            raise TransportError("invalid_updates")
        return result

    def send_message(self, chat_id, text, thread_id=None, reply_to=None, reply_markup=None, ephemeral_to=None,
                     parse_mode=None):
        params = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if parse_mode is not None:
            params["parse_mode"] = parse_mode
        if thread_id is not None:
            params["message_thread_id"] = thread_id
        if reply_to is not None:
            params["reply_parameters"] = {"message_id": reply_to}
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        if ephemeral_to is not None:
            # Visible only to this user and the bot (Bot API 10.3+).
            params["ephemeral_message_parameters"] = {"receiver_user_id": ephemeral_to}
        return self._call("sendMessage", params, sending=True)

    def answer_callback_query(self, callback_query_id, text):
        return self._call("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text[:200]},
                          timeout=OWNER_ANSWER_TIMEOUT)

    def set_my_commands(self, commands, scope):
        return self._call("setMyCommands", {"commands": commands, "scope": scope})

    def delete_message(self, chat_id, message_id):
        return self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id}, timeout=OWNER_ANSWER_TIMEOUT)

    def send_widget(self, chat_id, html, *, chat_data=None, allow_queries=False):
        params = {"chat_id": chat_id, "html": html, "allow_queries": allow_queries}
        if chat_data is not None:
            params["chat_data"] = chat_data
        return self._call("sendWidget", params, sending=True)

    def answer_widget_query(self, widget_query_id, data):
        return self._call("answerWidgetQuery", {"widget_query_id": widget_query_id, "data": data},
                          timeout=OWNER_ANSWER_TIMEOUT)

    def edit_message_widget_data(self, chat_id, message_id, chat_data):
        return self._call("editMessageWidgetData", {"chat_id": chat_id, "message_id": message_id,
                                                    "chat_data": chat_data}, timeout=OWNER_ANSWER_TIMEOUT)

    def edit_message_text(self, chat_id, message_id, text, parse_mode=None, reply_markup=None):
        # Without reply_markup, Telegram removes the message's inline buttons.
        params = {"chat_id": chat_id, "message_id": message_id, "text": text,
                  "link_preview_options": {"is_disabled": True}}
        if parse_mode is not None:
            params["parse_mode"] = parse_mode
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        return self._call("editMessageText", params)

    def edit_ephemeral_message_text(self, chat_id, receiver_user_id, ephemeral_message_id, text):
        # Without reply_markup, Telegram removes the message's inline buttons.
        return self._call("editEphemeralMessageText", {"chat_id": chat_id, "receiver_user_id": receiver_user_id,
                                                       "ephemeral_message_id": ephemeral_message_id, "text": text,
                                                       "link_preview_options": {"is_disabled": True}})

    def send_photo(self, chat_id, data, *, caption=None, filename="photo.png",
                   mime="image/png", thread_id=None, reply_to=None, parse_mode=None):
        """Upload one local image as a photo; caption length is the caller's duty."""
        return self._send_media("sendPhoto", "photo", chat_id, data, caption=caption, filename=filename,
                                mime=mime, thread_id=thread_id, reply_to=reply_to, parse_mode=parse_mode)

    def send_document(self, chat_id, data, *, caption=None, filename="document.bin",
                      mime="application/octet-stream", thread_id=None, reply_to=None, parse_mode=None, raw=False):
        """Upload one local file as a document; caption length is the caller's duty.

        With raw, Telegram is asked not to detect the content type, so the file
        arrives as the same bytes and not as a converted photo or video.
        """
        extra = {"disable_content_type_detection": "true"} if raw else {}
        return self._send_media("sendDocument", "document", chat_id, data, caption=caption, filename=filename,
                                mime=mime, thread_id=thread_id, reply_to=reply_to, parse_mode=parse_mode,
                                extra=extra)

    def send_video(self, chat_id, data, *, caption=None, filename="video.mp4",
                   mime="video/mp4", thread_id=None, reply_to=None, parse_mode=None):
        """Upload one local video that people can play in the chat."""
        return self._send_media("sendVideo", "video", chat_id, data, caption=caption, filename=filename,
                                mime=mime, thread_id=thread_id, reply_to=reply_to, parse_mode=parse_mode,
                                extra={"supports_streaming": "true"})

    def send_media_group(self, chat_id, items, *, caption=None, thread_id=None, reply_to=None, parse_mode=None):
        """Upload 2 to 10 local files as one album; answers with one message per item.

        Each item is (kind, data, filename, mime) with kind photo, video or
        document. The caption goes on the first item, which Telegram shows as
        the album caption. Documents keep their bytes: content type detection
        is off. The caller keeps documents out of albums with photos or videos.
        """
        media, files = [], []
        for index, (kind, data, filename, mime) in enumerate(items):
            entry = {"type": kind, "media": f"attach://file{index}"}
            if kind == "document":
                entry["disable_content_type_detection"] = True
            elif kind == "video":
                entry["supports_streaming"] = True
            if index == 0 and caption:
                entry["caption"] = caption
                if parse_mode is not None:
                    entry["parse_mode"] = parse_mode
            media.append(entry)
            files.append((f"file{index}", filename, mime, bytes(data)))
        fields = {"chat_id": str(chat_id), "media": json.dumps(media)}
        if thread_id is not None:
            fields["message_thread_id"] = str(thread_id)
        if reply_to is not None:
            fields["reply_parameters"] = json.dumps({"message_id": reply_to})
        body, content_type = _multipart(fields, files)
        return self._post("sendMediaGroup", body, content_type, sending=True,
                          timeout=_upload_timeout(sum(len(item[1]) for item in items)), expects="messages")

    def _send_media(self, method, field, chat_id, data, *, caption, filename, mime, thread_id, reply_to,
                    parse_mode=None, extra=None):
        fields = {"chat_id": str(chat_id), **(extra or {})}
        if caption:
            fields["caption"] = caption
            if parse_mode is not None:
                fields["parse_mode"] = parse_mode
        if thread_id is not None:
            fields["message_thread_id"] = str(thread_id)
        if reply_to is not None:
            fields["reply_parameters"] = json.dumps({"message_id": reply_to})
        body, content_type = _multipart(fields, [(field, filename, mime, bytes(data))])
        # Up to 10 MB keeps the fixed timeout, which stays under hosts' 60 s tool
        # timeouts. Core sends larger files only from a later flush, never inline,
        # so they may wait about one more second for each 128 KiB.
        return self._post(method, body, content_type, sending=True, timeout=_upload_timeout(len(data)))

    def forward_message(self, chat_id, from_chat_id, message_id):
        """Forward one message, for example from a group to the owner's private chat."""
        return self._call("forwardMessage", {"chat_id": chat_id, "from_chat_id": from_chat_id,
                                             "message_id": message_id}, sending=True)

    def set_message_reaction(self, chat_id, message_id, emoji):
        """Set the bot's one standard-emoji reaction, or remove it when emoji is empty.

        The Bot API answers True; an empty reaction list clears the bot's
        reaction. Anything but a definite True is an uncertain outcome.
        """
        params = {"chat_id": chat_id, "message_id": message_id,
                  "reaction": [{"type": "emoji", "emoji": emoji}] if emoji else []}
        return self._call("setMessageReaction", params, sending=True, expects="bool")

    def get_chat_member(self, chat_id, user_id):
        result = self._call("getChatMember", {"chat_id": chat_id, "user_id": user_id})
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            raise TransportError("invalid_chat_member")
        return _chat_member(result)

    def get_chat(self, chat_id):
        result = self._call("getChat", {"chat_id": chat_id})
        if not isinstance(result, dict) or result.get("id") != chat_id:
            raise TransportError("invalid_chat")
        return _chat_openness(result)

    def download_file(self, file_id, max_bytes):
        """Resolve a file with getFile, then read at most max_bytes; no redirects."""
        result = self._call("getFile", {"file_id": file_id})
        if not isinstance(result, dict):
            raise TransportError("invalid_file")
        size = result.get("file_size")
        if type(size) is int and size > max_bytes:
            raise TransportError("file_too_large")
        request = urllib.request.Request(
            "https://api.telegram.org/file/bot" + self._token + "/" + _file_path(result.get("file_path")), method="GET")
        try:
            with self._opener.open(request, timeout=60) as response:
                data = response.read(max_bytes + 1)
        except urllib.error.HTTPError as error:
            raise TransportError(error.code if 400 <= error.code < 500 else "http_failure") from None
        except Exception:
            raise TransportError("transport_failure") from None
        if len(data) > max_bytes:
            raise TransportError("file_too_large")
        return data


def _file_path(value):
    """Telegram's relative file path, refused unless it is plainly relative."""
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,256}", value)
            or value.startswith("/") or ".." in value.split("/")):
        raise TransportError("invalid_file")
    return value


def _upload_timeout(size):
    """Up to 10 MB keeps the fixed timeout, which stays under hosts' 60 s tool
    timeouts. Core sends larger uploads only from a later flush, never inline,
    so they may wait about one more second for each 128 KiB."""
    if size <= SCALED_UPLOAD_BYTES:
        return MEDIA_SEND_TIMEOUT
    return min(MEDIA_SEND_TIMEOUT + size // (128 * 1024), MAX_MEDIA_SEND_TIMEOUT)


def _multipart(fields, files):
    """Encode multipart/form-data with text fields and byte file parts."""
    boundary = "----aot" + secrets.token_hex(16)
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    for name, filename, mime, data in files:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                     f'filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n'.encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def _fake_file(files, file_id, max_bytes):
    entry = files.get(file_id)
    if not isinstance(entry, dict):
        raise TransportError(400)
    data = base64.b64decode(entry["content_b64"]) if "content_b64" in entry else entry["content"]
    if len(data) > max_bytes:
        raise TransportError("file_too_large")
    return bytes(data)


def _chat_member(value):
    """Keep only the fields the suspension check reads; never user profile data."""
    member = {"status": value.get("status")}
    for key in ("is_member", "can_send_messages"):
        if isinstance(value.get(key), bool):
            member[key] = value[key]
    return member


def _chat_openness(value):
    """Keep only what says whether strangers can write in the group."""
    return {key: value[key] for key in ("username", "active_usernames", "linked_chat_id", "location") if value.get(key)}


def _fake_chat(chats, chat_id):
    chat = chats.get(str(chat_id))
    if chat is None:
        raise TransportError(403)
    return _chat_openness(chat)


def _fake_chat_member(members, chat_id, user_id):
    # Telegram answers 400/403 when the bot cannot see the chat. Model that for
    # chats with no explicit entry, so tests fail closed like the real API.
    member = members.get(str(chat_id), {}).get(str(user_id))
    if member is None:
        raise TransportError(403)
    return _chat_member(member)


class FakeTransport:
    """No sockets; modes sent/reject/rate_limit/unknown/crash model failure windows.

    bad_entities rejects a formatted send the way Telegram rejects HTML it
    cannot parse; it is not consumed by a plain send."""
    def __init__(self, updates=None, *, bot_id=900001, username="aot_test_bot", webhook="", outcomes=None):
        self.updates = list(updates or [])
        self.bot_id = bot_id
        self.username = username
        self.webhook = webhook
        self.outcomes = list(outcomes or [])
        self.sent = []
        self.reactions = []
        self.forwards = []
        self.poll_offsets = []
        self.chat_members = {}  # {str(chat_id): {str(user_id): ChatMember dict}}
        self.chats = {}  # {str(chat_id): ChatFullInfo dict}
        self.files = {}  # {file_id: {"content": bytes}}
        self.callback_answers = []
        self.edits = []
        self.widgets = []
        self.menus = []
        self.deleted = []
        self.widget_answers = []
        self.widget_edits = []
        self._lock = threading.RLock()

    def get_me(self):
        return {"id": self.bot_id, "username": self.username, "is_bot": True}

    def get_webhook_info(self):
        return {"url": self.webhook}

    def get_updates(self, offset, timeout=0):
        with self._lock:
            self.poll_offsets.append(offset)
            return copy.deepcopy(sorted((u for u in self.updates if u["update_id"] >= offset), key=lambda x:x["update_id"])[:100])

    def send_message(self, chat_id, text, thread_id=None, reply_to=None, reply_markup=None, ephemeral_to=None,
                     parse_mode=None):
        with self._lock:
            outcome = self._outcome(parse_mode)
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome == "reject":
                raise TransportError(403)
            if outcome == "rate_limit":
                raise TransportError(429, 30)
            message = {"message_id": len(self.sent)+1, "chat": {"id": chat_id}, "text": text,
                       "message_thread_id": thread_id, "reply_to_message_id": reply_to}
            if parse_mode is not None:
                message["parse_mode"] = parse_mode
            if reply_markup is not None:
                message["reply_markup"] = copy.deepcopy(reply_markup)
            if ephemeral_to is not None:
                message.update(message_id=0, ephemeral_message_id=len(self.sent)+1, receiver_user={"id": ephemeral_to})
            self.sent.append(message)
            if outcome == "unknown":
                raise UnknownSend()
            if outcome == "crash":
                raise SystemExit("fake crash after acceptance")
            return copy.deepcopy(message)

    def send_photo(self, chat_id, data, *, caption=None, filename=None, mime=None,
                   thread_id=None, reply_to=None, parse_mode=None):
        return self._send_media("photo", chat_id, data, caption, filename, mime, thread_id, reply_to, parse_mode)

    def send_document(self, chat_id, data, *, caption=None, filename=None, mime=None,
                      thread_id=None, reply_to=None, parse_mode=None, raw=False):
        return self._send_media("raw_document" if raw else "document", chat_id, data, caption, filename, mime,
                                thread_id, reply_to, parse_mode)

    def send_video(self, chat_id, data, *, caption=None, filename=None, mime=None,
                   thread_id=None, reply_to=None, parse_mode=None):
        return self._send_media("video", chat_id, data, caption, filename, mime, thread_id, reply_to, parse_mode)

    def send_media_group(self, chat_id, items, *, caption=None, thread_id=None, reply_to=None, parse_mode=None):
        """Record one album as one sent entry; answer with one message per item."""
        with self._lock:
            outcome = self._outcome(parse_mode)
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome == "reject":
                raise TransportError(403)
            if outcome == "rate_limit":
                raise TransportError(429, 30)
            first = len(self.sent) + 1
            message = {"message_id": first, "chat": {"id": chat_id}, "caption": caption,
                       "message_thread_id": thread_id, "reply_to_message_id": reply_to,
                       "album": [{"kind": kind, "data": bytes(data), "filename": filename, "mime": mime}
                                 for kind, data, filename, mime in items]}
            if parse_mode is not None:
                message["parse_mode"] = parse_mode
            self.sent.append(message)
            if outcome == "unknown":
                raise UnknownSend()
            return [{"message_id": first + index, "chat": {"id": chat_id}} for index in range(len(items))]

    def _outcome(self, parse_mode):
        if self.outcomes and self.outcomes[0] == "bad_entities":
            if parse_mode is None:
                return "sent"
            self.outcomes.pop(0)
            return TransportError(400, bad_entities=True)
        return self.outcomes.pop(0) if self.outcomes else "sent"

    def _send_media(self, kind, chat_id, data, caption, filename, mime, thread_id, reply_to, parse_mode=None):
        with self._lock:
            outcome = self._outcome(parse_mode)
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome == "reject":
                raise TransportError(403)
            if outcome == "rate_limit":
                raise TransportError(429, 30)
            message = {"message_id": len(self.sent)+1, "chat": {"id": chat_id}, "caption": caption,
                       "message_thread_id": thread_id, "reply_to_message_id": reply_to,
                       "media": {"kind": kind, "data": bytes(data), "filename": filename,
                                 "mime": mime, "sha256": hashlib.sha256(bytes(data)).hexdigest()}}
            if parse_mode is not None:
                message["parse_mode"] = parse_mode
            self.sent.append(message)
            if outcome == "unknown":
                raise UnknownSend()
            if outcome == "crash":
                raise SystemExit("fake crash after acceptance")
            return copy.deepcopy(message)

    def answer_callback_query(self, callback_query_id, text):
        with self._lock:
            self.callback_answers.append({"id": callback_query_id, "text": text})
            return True

    def edit_message_text(self, chat_id, message_id, text, parse_mode=None, reply_markup=None):
        with self._lock:
            outcome = self._outcome(parse_mode) if self.outcomes and self.outcomes[0] == "bad_entities" else None
            if isinstance(outcome, BaseException):
                raise outcome
            edit = {"chat_id": chat_id, "message_id": message_id, "text": text}
            if parse_mode is not None:
                edit["parse_mode"] = parse_mode
            if reply_markup is not None:
                edit["reply_markup"] = copy.deepcopy(reply_markup)
            self.edits.append(edit)
            return {"message_id": message_id, "chat": {"id": chat_id}, "text": text}

    def delete_message(self, chat_id, message_id):
        with self._lock:
            self.deleted.append({"chat_id": chat_id, "message_id": message_id})
            return True

    def set_my_commands(self, commands, scope):
        with self._lock:
            self.menus.append({"commands": copy.deepcopy(commands), "scope": scope})
            return True

    def send_widget(self, chat_id, html, *, chat_data=None, allow_queries=False):
        with self._lock:
            outcome = self.outcomes.pop(0) if self.outcomes else "sent"
            if outcome == "reject":
                raise TransportError(403)
            if outcome == "widget_refused":
                # Telegram's INPUT_MEDIA_WIDGET_NOT_ALLOWED for bots it doesn't let send widgets.
                raise TransportError(400)
            message = {"message_id": len(self.sent) + 1, "chat": {"id": chat_id},
                       "widget": {"html": html, "chat_data": chat_data, "allow_queries": allow_queries}}
            self.sent.append(message)
            self.widgets.append(message)
            if outcome == "unknown":
                raise UnknownSend()
            return copy.deepcopy(message)

    def answer_widget_query(self, widget_query_id, data):
        with self._lock:
            self.widget_answers.append({"id": widget_query_id, "data": data})
            return True

    def edit_message_widget_data(self, chat_id, message_id, chat_data):
        with self._lock:
            self.widget_edits.append({"chat_id": chat_id, "message_id": message_id, "chat_data": chat_data})

    def edit_ephemeral_message_text(self, chat_id, receiver_user_id, ephemeral_message_id, text):
        with self._lock:
            self.edits.append({"chat_id": chat_id, "receiver_user_id": receiver_user_id,
                               "ephemeral_message_id": ephemeral_message_id, "text": text})
            return True

    def set_message_reaction(self, chat_id, message_id, emoji):
        with self._lock:
            outcome = self.outcomes.pop(0) if self.outcomes else "sent"
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome == "reject":
                raise TransportError(403)
            if outcome == "rate_limit":
                raise TransportError(429, 30)
            self.reactions.append({"chat_id": chat_id, "message_id": message_id, "emoji": emoji})
            if outcome == "unknown":
                raise UnknownSend()
            if outcome == "crash":
                raise SystemExit("fake crash after acceptance")
            return True

    def forward_message(self, chat_id, from_chat_id, message_id):
        with self._lock:
            outcome = self.outcomes.pop(0) if self.outcomes else "sent"
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome == "reject":
                raise TransportError(403)
            if outcome == "not_found":
                raise TransportError(400)
            if outcome == "rate_limit":
                raise TransportError(429, 30)
            message = {"message_id": len(self.sent)+1, "chat": {"id": chat_id},
                       "forwarded_from": {"chat_id": from_chat_id, "message_id": message_id}}
            self.sent.append(message)
            self.forwards.append({"chat_id": chat_id, "from_chat_id": from_chat_id, "message_id": message_id})
            if outcome == "unknown":
                raise UnknownSend()
            if outcome == "crash":
                raise SystemExit("fake crash after acceptance")
            return copy.deepcopy(message)

    def get_chat_member(self, chat_id, user_id):
        with self._lock:
            return _fake_chat_member(self.chat_members, chat_id, user_id)

    def get_chat(self, chat_id):
        with self._lock:
            return _fake_chat(self.chats, chat_id)

    def download_file(self, file_id, max_bytes):
        with self._lock:
            return _fake_file(self.files, file_id, max_bytes)


class FileFakeTransport:
    """Explicit offline mode shared by independent test MCP subprocesses."""
    def __init__(self, path):
        self.path = Path(path)
        private_directory(self.path.parent)

    @contextmanager
    def _data(self):
        fd = os.open(str(self.path) + ".lock", os.O_CREAT | os.O_RDWR | compat.O_NOFOLLOW | compat.O_BINARY, 0o600)
        try:
            compat.lock(fd, blocking=True)
            data = read_private_json(self.path) if self.path.exists() else {
                "bot_id": 900001, "username": "aot_test_bot", "updates": [], "sent": [], "reactions": [], "outcomes": [], "poll_offsets": []}
            data.setdefault("reactions", [])
            yield data
            write_private_json(self.path, data, overwrite=self.path.exists())
        finally:
            os.close(fd)

    def get_me(self):
        with self._data() as data:
            return {"id": data["bot_id"], "username": data["username"], "is_bot": True}

    def get_webhook_info(self):
        with self._data() as data:
            return {"url": data.get("webhook", "")}

    def get_updates(self, offset, timeout=0):
        with self._data() as data:
            data["poll_offsets"].append(offset)
            return sorted([u for u in data["updates"] if u["update_id"] >= offset], key=lambda x:x["update_id"])[:100]

    def send_message(self, chat_id, text, thread_id=None, reply_to=None, reply_markup=None, ephemeral_to=None,
                     parse_mode=None):
        with self._data() as data:
            outcome = data["outcomes"].pop(0) if data["outcomes"] else "sent"
            result = {"message_id": len(data["sent"])+1, "chat": {"id": chat_id}, "text": text,
                      "message_thread_id": thread_id, "reply_to_message_id": reply_to}
            if parse_mode is not None:
                result["parse_mode"] = parse_mode
            if reply_markup is not None:
                result["reply_markup"] = reply_markup
            if ephemeral_to is not None:
                result.update(message_id=0, ephemeral_message_id=len(data["sent"])+1, receiver_user={"id": ephemeral_to})
            if outcome not in ("reject", "rate_limit"):
                data["sent"].append(result)
        if outcome == "reject":
            raise TransportError(403)
        if outcome == "rate_limit":
            raise TransportError(429, 30)
        if outcome == "unknown":
            raise UnknownSend()
        if outcome == "crash":
            raise SystemExit("fake crash after acceptance")
        return result

    def send_photo(self, chat_id, data, *, caption=None, filename=None, mime=None,
                   thread_id=None, reply_to=None, parse_mode=None):
        return self._send_media("photo", chat_id, data, caption, filename, mime, thread_id, reply_to)

    def send_document(self, chat_id, data, *, caption=None, filename=None, mime=None,
                      thread_id=None, reply_to=None, parse_mode=None, raw=False):
        return self._send_media("raw_document" if raw else "document", chat_id, data, caption, filename, mime,
                                thread_id, reply_to)

    def send_video(self, chat_id, data, *, caption=None, filename=None, mime=None,
                   thread_id=None, reply_to=None, parse_mode=None):
        return self._send_media("video", chat_id, data, caption, filename, mime, thread_id, reply_to)

    def send_media_group(self, chat_id, items, *, caption=None, thread_id=None, reply_to=None, parse_mode=None):
        with self._data() as stored:
            outcome = stored["outcomes"].pop(0) if stored["outcomes"] else "sent"
            first = len(stored["sent"]) + 1
            result = {"message_id": first, "chat": {"id": chat_id}, "caption": caption,
                      "message_thread_id": thread_id, "reply_to_message_id": reply_to,
                      "album": [{"kind": kind, "sha256": hashlib.sha256(bytes(data)).hexdigest(),
                                 "size": len(data), "filename": filename, "mime": mime}
                                for kind, data, filename, mime in items]}
            if outcome not in ("reject", "rate_limit"):
                stored["sent"].append(result)
        if outcome == "reject":
            raise TransportError(403)
        if outcome == "rate_limit":
            raise TransportError(429, 30)
        if outcome == "unknown":
            raise UnknownSend()
        return [{"message_id": first + index, "chat": {"id": chat_id}} for index in range(len(items))]

    def _send_media(self, kind, chat_id, data, caption, filename, mime, thread_id, reply_to):
        payload = bytes(data)
        with self._data() as stored:
            outcome = stored["outcomes"].pop(0) if stored["outcomes"] else "sent"
            result = {"message_id": len(stored["sent"])+1, "chat": {"id": chat_id}, "caption": caption,
                      "message_thread_id": thread_id, "reply_to_message_id": reply_to,
                      "media": {"kind": kind, "sha256": hashlib.sha256(payload).hexdigest(),
                                "size": len(payload), "filename": filename, "mime": mime}}
            if outcome not in ("reject", "rate_limit"):
                stored["sent"].append(result)
        if outcome == "reject":
            raise TransportError(403)
        if outcome == "rate_limit":
            raise TransportError(429, 30)
        if outcome == "unknown":
            raise UnknownSend()
        if outcome == "crash":
            raise SystemExit("fake crash after acceptance")
        return result

    def answer_callback_query(self, callback_query_id, text):
        with self._data() as data:
            data.setdefault("callback_answers", []).append({"id": callback_query_id, "text": text})
        return True

    def edit_message_text(self, chat_id, message_id, text, parse_mode=None, reply_markup=None):
        with self._data() as data:
            edit = {"chat_id": chat_id, "message_id": message_id, "text": text}
            if reply_markup is not None:
                edit["reply_markup"] = reply_markup
            data.setdefault("edits", []).append(edit)
        return {"message_id": message_id, "chat": {"id": chat_id}, "text": text}

    def delete_message(self, chat_id, message_id):
        with self._data() as data:
            data.setdefault("deleted", []).append({"chat_id": chat_id, "message_id": message_id})
        return True

    def set_my_commands(self, commands, scope):
        with self._data() as data:
            data.setdefault("menus", []).append({"commands": commands, "scope": scope})
        return True

    def send_widget(self, chat_id, html, *, chat_data=None, allow_queries=False):
        with self._data() as data:
            outcome = data["outcomes"].pop(0) if data["outcomes"] else "sent"
            result = {"message_id": len(data["sent"]) + 1, "chat": {"id": chat_id},
                      "widget": {"html": html, "chat_data": chat_data, "allow_queries": allow_queries}}
            if outcome not in ("reject", "widget_refused"):
                data["sent"].append(result)
        if outcome == "reject":
            raise TransportError(403)
        if outcome == "widget_refused":
            raise TransportError(400)
        if outcome == "unknown":
            raise UnknownSend()
        return result

    def answer_widget_query(self, widget_query_id, data):
        with self._data() as stored:
            stored.setdefault("widget_answers", []).append({"id": widget_query_id, "data": data})
        return True

    def edit_message_widget_data(self, chat_id, message_id, chat_data):
        with self._data() as stored:
            stored.setdefault("widget_edits", []).append(
                {"chat_id": chat_id, "message_id": message_id, "chat_data": chat_data})

    def edit_ephemeral_message_text(self, chat_id, receiver_user_id, ephemeral_message_id, text):
        with self._data() as data:
            data.setdefault("edits", []).append({"chat_id": chat_id, "receiver_user_id": receiver_user_id,
                                                 "ephemeral_message_id": ephemeral_message_id, "text": text})
        return True

    def set_message_reaction(self, chat_id, message_id, emoji):
        with self._data() as data:
            outcome = data["outcomes"].pop(0) if data["outcomes"] else "sent"
            if outcome not in ("reject", "rate_limit"):
                data["reactions"].append({"chat_id": chat_id, "message_id": message_id, "emoji": emoji})
        if outcome == "reject":
            raise TransportError(403)
        if outcome == "rate_limit":
            raise TransportError(429, 30)
        if outcome == "unknown":
            raise UnknownSend()
        if outcome == "crash":
            raise SystemExit("fake crash after acceptance")
        return True

    def forward_message(self, chat_id, from_chat_id, message_id):
        with self._data() as data:
            outcome = data["outcomes"].pop(0) if data["outcomes"] else "sent"
            result = {"message_id": len(data["sent"])+1, "chat": {"id": chat_id},
                      "forwarded_from": {"chat_id": from_chat_id, "message_id": message_id}}
            if outcome not in ("reject", "rate_limit"):
                data["sent"].append(result)
        if outcome == "reject":
            raise TransportError(403)
        if outcome == "rate_limit":
            raise TransportError(429, 30)
        if outcome == "unknown":
            raise UnknownSend()
        if outcome == "crash":
            raise SystemExit("fake crash after acceptance")
        return result

    def get_chat_member(self, chat_id, user_id):
        with self._data() as data:
            return _fake_chat_member(data.get("chat_members", {}), chat_id, user_id)

    def get_chat(self, chat_id):
        with self._data() as data:
            return _fake_chat(data.get("chats", {}), chat_id)

    def download_file(self, file_id, max_bytes):
        with self._data() as data:
            return _fake_file(data.get("files", {}), file_id, max_bytes)


def make_transport(state_dir, *, fake=False):
    return FileFakeTransport(Path(state_dir) / "fake-transport.json") if fake else TelegramTransport(load_token(state_dir))
