#!/usr/bin/env python3
"""Offline tests for the Telegram bridge. No network, no token.

Run: python3 -m unittest discover -s ~/workspace/telegram-bridge/tests -v
"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BRIDGE_DIR))
sys.path.insert(
    0, str(Path.home() / "workspace/custom-connectors/custom.telegram-bot/bin"))

import tg  # noqa: E402
from bridge_lib import (  # noqa: E402
    APPROVED_START_TEXT, OWNER_WELCOME_TEXT, STRANGER_START_TEXT,
    Config, QueueStore, approve_contact, contact_text, delete_sweep,
    decline_contact, hook_decision, normalize_update, relevance,
    revoke_contact)
from listener import (  # noqa: E402
    Listener, StatusKeeper, TypingKeeper, parse_delete_command,
    parse_instant_command, parse_owner_command)
import worker  # noqa: E402

OWNER = 111
STRANGER = 222
GROUP = -100999
BOT_ID = 555


def make_cfg(**overrides):
    data = {"owner_ids": [OWNER], "group_ids": [GROUP],
            "bot_username": "hossein_muse_bot", "bot_id": BOT_ID,
            "bot_name_keywords": ["Muse"]}
    data.update(overrides)
    return Config(data)


def update(uid, *, chat_id=OWNER, chat_type="private", from_id=OWNER,
           text="hello", **message_extra):
    message = {"message_id": uid * 10, "date": 1700000000,
               "chat": {"id": chat_id, "type": chat_type},
               "from": {"id": from_id, "first_name": "Test"},
               "text": text}
    message.update(message_extra)
    return {"update_id": uid, "message": message}


class FakeClient:
    """Records API calls; get_updates returns a preset batch once."""

    def __init__(self, batches=None):
        self.calls = []
        self.batches = list(batches or [])

    def get_updates(self, offset=None, timeout=50, allowed_updates=None,
                    limit=None):
        self.calls.append(("getUpdates", offset))
        self.last_allowed_updates = allowed_updates
        return self.batches.pop(0) if self.batches else []

    def set_reaction(self, chat_id, message_id, emoji="👀"):
        self.calls.append(("setMessageReaction", chat_id, message_id, emoji))
        return True

    def send_chat_action(self, chat_id, action="typing",
                         message_thread_id=None):
        self.calls.append(("sendChatAction", chat_id, action))
        return True

    def send_message(self, chat_id, text, reply_to_message_id=None,
                     message_thread_id=None, parse_mode=None, **kwargs):
        self.calls.append(("sendMessage", chat_id, text,
                           reply_to_message_id, message_thread_id,
                           parse_mode, kwargs.get("buttons")))
        return [{"message_id": 999}]

    def send_poll(self, chat_id, question, options, **kwargs):
        self.calls.append(("sendPoll", chat_id, question, options, kwargs))
        return {"message_id": 1003, "poll": {"id": "p1"}}

    def send_document(self, chat_id, path, caption=None, **kwargs):
        self.calls.append(("sendDocument", chat_id, str(path), caption))
        return {"message_id": 1002}

    def download_file(self, dest, file_id=None, **kwargs):
        Path(dest).write_bytes(b"fake-audio")
        self.calls.append(("downloadFile", str(dest), file_id))
        return dest

    def send_voice(self, chat_id, path, caption=None,
                   reply_to_message_id=None, message_thread_id=None):
        self.calls.append(("sendVoice", chat_id, str(path)))
        return {"message_id": 1001}

    def send_message_draft(self, chat_id, draft_id, text,
                           message_thread_id=None):
        self.calls.append(("sendMessageDraft", chat_id, draft_id, text))
        return True

    def edit_message_reply_markup(self, chat_id, message_id, buttons=None):
        self.calls.append(("editMessageReplyMarkup", chat_id, message_id,
                           buttons))
        return True

    def answer_inline_query(self, inline_query_id, results, **kwargs):
        button = kwargs.get("button") or {}
        self.calls.append(("answerInlineQuery", inline_query_id, results,
                           button.get("text"), kwargs))
        return True

    def answer_callback_query(self, callback_query_id, text=None):
        self.calls.append(("answerCallbackQuery", callback_query_id, text))
        return True

    def edit_message_text(self, text, *, inline_message_id=None,
                          chat_id=None, message_id=None, parse_mode=None,
                          buttons=None):
        if getattr(self, "edit_error", None) is not None:
            raise self.edit_error
        self.calls.append(("editMessageText", inline_message_id, chat_id,
                           message_id, text, parse_mode, buttons))
        return True

    def answer_guest_query(self, guest_query_id, text, parse_mode=None):
        self.calls.append(("answerGuestQuery", guest_query_id, text))
        return {"inline_message_id": "guest-inline-1"}

    def get_chat_member(self, chat_id, user_id):
        self.calls.append(("getChatMember", chat_id, user_id))
        if getattr(self, "member_error", None) is not None:
            raise self.member_error
        return getattr(self, "member", {"status": "member"})

    def delete_message(self, chat_id, message_id):
        if getattr(self, "delete_error", None) is not None:
            raise self.delete_error
        self.calls.append(("deleteMessage", chat_id, message_id))
        return True

    def forward_message(self, chat_id, from_chat_id, message_id):
        if getattr(self, "forward_error", None) is not None:
            raise self.forward_error
        self.calls.append(("forwardMessage", chat_id, from_chat_id, message_id))
        return {"message_id": 1000 + message_id}


class TempStoreMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.store = QueueStore(self.state_dir)

    def tearDown(self):
        self.tmp.cleanup()


class TestChunking(unittest.TestCase):
    def test_short_text_single_chunk(self):
        self.assertEqual(tg.chunk_text("hi"), ["hi"])
        self.assertEqual(tg.chunk_text(""), [])

    def test_long_text_chunks_rejoin_exactly(self):
        text = ("word " * 2000).strip()
        chunks = tg.chunk_text(text)
        self.assertTrue(all(len(c) <= 4096 for c in chunks))
        self.assertEqual("".join(chunks), text)

    def test_newline_boundary_preferred(self):
        text = "a" * 3000 + "\n" + "b" * 3000
        chunks = tg.chunk_text(text)
        self.assertEqual(chunks[0], "a" * 3000 + "\n")
        self.assertEqual("".join(chunks), text)

    def test_send_message_chunks_and_replies_once(self):
        sent = []

        def transport(method, payload, files):
            sent.append((method, payload))
            return {"message_id": len(sent)}

        client = tg.TelegramClient(transport=transport)
        results = client.send_message(OWNER, "x" * 9000, reply_to_message_id=7,
                                      rich=False)
        self.assertEqual(len(results), 3)
        self.assertEqual(sent[0][1]["reply_to_message_id"], 7)
        self.assertNotIn("reply_to_message_id", sent[1][1])
        self.assertTrue(all(len(p["text"]) <= 4096 for _, p in sent))


class TestRateLimit(unittest.TestCase):
    def test_429_payload_raises_with_retry_after(self):
        body = json.dumps({"ok": False, "error_code": 429,
                           "description": "Too Many Requests",
                           "parameters": {"retry_after": 37}}).encode()
        with self.assertRaises(tg.RateLimitError) as ctx:
            tg._parse_api_payload(429, body)
        self.assertEqual(ctx.exception.retry_after, 37)

    def test_429_via_transport_no_retry(self):
        calls = []

        def transport(method, payload, files):
            calls.append(method)
            return {"ok": False, "error_code": 429,
                    "parameters": {"retry_after": 5}}

        client = tg.TelegramClient(transport=transport)
        with self.assertRaises(tg.RateLimitError):
            client.send_message(OWNER, "hi")
        self.assertEqual(len(calls), 1)  # hard stop, no retry loop

    def test_other_api_error(self):
        body = json.dumps({"ok": False, "error_code": 401,
                           "description": "Unauthorized"}).encode()
        with self.assertRaises(tg.TelegramError) as ctx:
            tg._parse_api_payload(401, body)
        self.assertEqual(ctx.exception.error_code, 401)
        self.assertNotIsInstance(ctx.exception, tg.RateLimitError)


class TestRelevance(unittest.TestCase):
    def decide(self, upd, cfg=None, pairing=False):
        record = normalize_update(upd)
        return relevance(record, cfg or make_cfg(), pairing_active=pairing)

    def test_owner_private_queued(self):
        self.assertEqual(self.decide(update(1)), ("queue", "owner_private"))

    def test_stranger_private_is_contact_request(self):
        self.assertEqual(
            self.decide(update(2, chat_id=STRANGER, from_id=STRANGER)),
            ("queue", "contact_request"))

    def test_pairing_adoption_only_when_active_and_no_owner(self):
        cfg = make_cfg(owner_ids=[])
        upd = update(3, chat_id=STRANGER, from_id=STRANGER)
        self.assertEqual(self.decide(upd, cfg, pairing=True)[0], "adopt")
        self.assertEqual(self.decide(upd, cfg, pairing=False)[0], "drop")
        # Existing owner: pairing flag must not adopt a second person;
        # they become a contact request instead.
        self.assertEqual(self.decide(upd, make_cfg(), pairing=True),
                         ("queue", "contact_request"))

    def test_group_mention_gating(self):
        # Owner-only in groups (2027-01-01): other members mirror only,
        # never queued even when addressing the bot.
        base = dict(chat_id=GROUP, chat_type="supergroup", from_id=STRANGER)
        for uid, kw in [(4, dict(text="hi @hossein_muse_bot please")),
                        (6, dict(text="Muse, what do you think?")),
                        (7, dict(text="thanks", reply_to_message={
                            "message_id": 1, "from": {"id": BOT_ID}}))]:
            self.assertEqual(self.decide(update(uid, **kw, **base)),
                             ("drop", "group_non_owner_mirror_only"))
        own = dict(chat_id=GROUP, chat_type="supergroup", from_id=OWNER)
        self.assertEqual(
            self.decide(update(41, text="hi @hossein_muse_bot please", **own))[0],
            "queue")
        self.assertEqual(
            self.decide(update(5, text="just chatting", **own))[0], "drop")
        self.assertEqual(
            self.decide(update(61, text="Muse, what do you think?", **own))[0],
            "queue")
        self.assertEqual(
            self.decide(update(71, text="thanks", reply_to_message={
                "message_id": 1, "from": {"id": BOT_ID}}, **own))[0],
            "queue")

    def test_group_not_allowlisted_owner_mention_is_discovery(self):
        # Owner addressing bot in unknown group: queued for confirmation,
        # never answered in the group.
        decision, reason = self.decide(update(
            8, chat_id=-100123, chat_type="group", from_id=OWNER,
            text="@hossein_muse_bot hi"))
        self.assertEqual((decision, reason), ("queue", "group_discovery"))
        # Stranger in unknown group, and owner not addressing: dropped.
        self.assertEqual(self.decide(update(
            81, chat_id=-100123, chat_type="group", from_id=STRANGER,
            text="@hossein_muse_bot hi"))[0], "drop")
        self.assertEqual(self.decide(update(
            82, chat_id=-100123, chat_type="group", from_id=OWNER,
            text="just chatting"))[0], "drop")

    def test_owner_in_group_still_needs_addressing(self):
        decision, _ = self.decide(update(
            9, chat_id=GROUP, chat_type="group", from_id=OWNER,
            text="talking to the group"))
        self.assertEqual(decision, "drop")

    def test_bot_sender_dropped(self):
        upd = update(10)
        upd["message"]["from"]["is_bot"] = True
        self.assertEqual(self.decide(upd)[0], "drop")


class TestMediaRecord(unittest.TestCase):
    def test_photo_document_voice_preserved(self):
        upd = update(20, text="", caption="look at this",
                     photo=[{"file_id": "small", "file_unique_id": "u1",
                             "width": 90, "height": 90, "file_size": 1000},
                            {"file_id": "big", "file_unique_id": "u2",
                             "width": 1280, "height": 960, "file_size": 50000}],
                     document={"file_id": "doc1", "file_unique_id": "u3",
                               "file_name": "report.pdf",
                               "mime_type": "application/pdf",
                               "file_size": 12345},
                     voice={"file_id": "v1", "file_unique_id": "u4",
                            "mime_type": "audio/ogg", "duration": 12,
                            "file_size": 8000})
        record = normalize_update(upd)
        kinds = {m["kind"]: m for m in record["media"]}
        self.assertEqual(kinds["photo"]["file_id"], "big")
        self.assertEqual(len(kinds["photo"]["variants"]), 2)
        self.assertEqual(kinds["document"]["file_name"], "report.pdf")
        self.assertEqual(kinds["voice"]["duration"], 12)
        self.assertTrue(record["needs_download"])
        self.assertTrue(record["needs_transcription"])
        self.assertEqual(record["caption"], "look at this")


class TestQueueStore(TempStoreMixin, unittest.TestCase):
    def record(self, uid):
        return normalize_update(update(uid))

    def test_ingest_advances_offset_and_dedupes(self):
        result = self.store.ingest(100, self.record(100))
        self.assertTrue(result["queued"])
        self.assertEqual(self.store.offset(), 101)
        again = self.store.ingest(100, self.record(100))
        self.assertTrue(again["duplicate"])
        self.assertEqual(self.store.summary()["queue_records"], 1)

    def test_dropped_advances_offset_and_counts(self):
        self.store.ingest(101, None, drop_reason="private_not_owner")
        self.assertEqual(self.store.offset(), 102)
        summary = self.store.summary()
        self.assertEqual(summary["dropped_count"], 1)
        self.assertEqual(summary["dropped_reasons"]["private_not_owner"], 1)

    def test_durability_across_reopen_and_state_loss(self):
        self.store.ingest(200, self.record(200))
        # Simulate crash + torn/lost state.json: queue.jsonl is the truth.
        (self.state_dir / "state.json").write_text("{ torn", encoding="utf-8")
        reopened = QueueStore(self.state_dir)
        self.assertTrue(reopened.ingest(200, self.record(200))["duplicate"])
        self.assertEqual(reopened.summary()["queue_records"], 1)
        self.assertEqual(reopened.status_of(200), "pending")

    def test_claim_handled_exactly_once(self):
        self.store.ingest(300, self.record(300))
        first = self.store.claim()
        self.assertEqual(len(first["records"]), 1)
        # Second claimer sees nothing while claimed.
        self.assertEqual(self.store.claim()["records"], [])
        # Wrong token cannot complete it.
        self.assertFalse(self.store.mark_handled(300, "wrong")["ok"])
        self.assertTrue(
            self.store.mark_handled(300, first["claim_token"])["ok"])
        # Idempotent for the same token, refused for others.
        self.assertTrue(
            self.store.mark_handled(300, first["claim_token"])["already_handled"])
        self.assertFalse(self.store.mark_handled(300, "other")["ok"])
        self.assertEqual(self.store.claim()["records"], [])

    def test_failed_returns_to_pending_then_terminal(self):
        self.store.ingest(400, self.record(400))
        for attempt in range(2):
            claim = self.store.claim()
            result = self.store.mark_failed(
                400, claim["claim_token"], "boom", max_attempts=2)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.store.claim()["records"], [])
        self.assertEqual(self.store.retry_failed(), 1)
        self.assertEqual(len(self.store.claim()["records"]), 1)

    def test_pairing_flag_expiry(self):
        self.store.enable_pairing(ttl_seconds=60)
        self.assertTrue(self.store.pairing_active())
        payload = json.loads(
            (self.state_dir / "pairing.json").read_text(encoding="utf-8"))
        payload["expires_at"] = time.time() - 1
        (self.state_dir / "pairing.json").write_text(
            json.dumps(payload), encoding="utf-8")
        self.assertFalse(self.store.pairing_active())


class TestListener(TempStoreMixin, unittest.TestCase):
    def make_listener(self, client, cfg=None):
        cfg = cfg or make_cfg()
        cfg.state_dir = self.state_dir
        return Listener(client, self.store, lambda: cfg)

    def test_process_batch_signals_owner_and_contact_requests_stranger(self):
        client = FakeClient()
        listener = self.make_listener(client)
        counters = listener.process_updates([
            update(1),
            update(2, chat_id=STRANGER, from_id=STRANGER),
            update(1),  # redelivery
        ])
        self.assertEqual(counters["queued"], 2)
        self.assertEqual(counters["dropped"], 0)
        self.assertEqual(counters["duplicates"], 1)
        reactions = [c for c in client.calls if c[0] == "setMessageReaction"]
        self.assertEqual(len(reactions), 1)  # owner only, not the stranger
        self.assertEqual(reactions[0][3], "👀")
        notices = [c for c in client.calls if c[0] == "sendMessage"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0][1], STRANGER)
        self.assertIn("Pishi", notices[0][2])
        self.assertEqual(self.store.offset(), 3)

    def test_pairing_adoption_persists_owner_and_removes_flag(self):
        config_path = Path(self.tmp.name) / "local.json"
        config_path.write_text(json.dumps(
            {"owner_ids": [], "state_dir": str(self.state_dir)}),
            encoding="utf-8")

        def load():
            cfg = Config.load(config_path)
            cfg.state_dir = self.state_dir
            return cfg

        self.store.enable_pairing(ttl_seconds=60)
        client = FakeClient()
        listener = Listener(client, self.store, load)
        counters = listener.process_updates(
            [update(5, chat_id=STRANGER, from_id=STRANGER)])
        self.assertEqual(counters["adopted"], 1)
        self.assertEqual(load().owner_ids, [STRANGER])
        self.assertFalse(self.store.pairing_active())
        # The adopting message itself is queued for a welcome reply.
        self.assertEqual(len(self.store.list_by_status("pending")), 1)


class TestTypingKeeper(TempStoreMixin, unittest.TestCase):
    def test_typing_renews_then_stops_when_handled(self):
        self.store.ingest(1, normalize_update(update(1)))
        client = FakeClient()
        keeper = TypingKeeper(client, self.store, interval=0.05,
                              max_seconds=5)
        keeper.start(OWNER, 1)
        time.sleep(0.22)
        claim = self.store.claim()
        self.store.mark_handled(1, claim["claim_token"])
        deadline = time.time() + 2
        while keeper._chats and time.time() < deadline:
            time.sleep(0.02)
        actions = [c for c in client.calls if c[0] == "sendChatAction"]
        self.assertGreaterEqual(len(actions), 2)  # renewed, not one-shot
        self.assertEqual(keeper._chats, {})  # stopped cleanly


class TestFileTransfer(unittest.TestCase):
    def test_multipart_builder(self):
        body, content_type = tg.build_multipart(
            {"chat_id": 1, "caption": "سلام"}, "document", "a.pdf",
            b"%PDF-fake", "application/pdf")
        self.assertIn(b"%PDF-fake", body)
        self.assertIn('filename="a.pdf"'.encode(), body)
        self.assertIn("multipart/form-data; boundary=", content_type)

    def test_send_document_uses_multipart_fields(self):
        seen = {}

        def transport(method, payload, files):
            seen.update(method=method, payload=payload, files=files)
            return {"message_id": 1}

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "note.txt"
            path.write_text("hello", encoding="utf-8")
            client = tg.TelegramClient(transport=transport,
                                       attachment_root=tmp)
            client.send_document(OWNER, path, caption="hi")
        self.assertEqual(seen["method"], "sendDocument")
        self.assertEqual(seen["files"][0], "document")
        self.assertEqual(seen["files"][2], b"hello")

    def test_download_via_fake_transport_and_path_validation(self):
        client = tg.TelegramClient(
            transport=lambda m, p, f: {"file_id": "x",
                                       "file_path": "photos/file_1.jpg",
                                       "file_size": 4},
            download_transport=lambda file_path: b"data")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "sub" / "file_1.jpg"
            result = client.download_file(dest, file_id="x")
            self.assertEqual(dest.read_bytes(), b"data")
            self.assertEqual(result["bytes"], 4)
            with self.assertRaises(tg.TelegramError):
                client.download_file(dest, file_id="x")  # exists, no overwrite
        for bad in ("../etc/passwd", "/abs/path", "a//b", "a\\b"):
            with self.assertRaises(tg.TelegramError):
                tg.validate_file_path(bad)

    def test_caption_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = tg.TelegramClient(transport=lambda m, p, f: {},
                                       attachment_root=tmp)
            path = Path(tmp) / "a.txt"
            path.write_text("x", encoding="utf-8")
            with self.assertRaises(tg.TelegramError):
                client.send_photo(OWNER, path, caption="y" * 2000)


def callback_update(uid, *, chat_id=OWNER, chat_type="private",
                    from_id=OWNER, data="yes"):
    return {"update_id": uid, "callback_query": {
        "id": f"cb{uid}", "data": data,
        "from": {"id": from_id, "first_name": "Test"},
        "message": {"message_id": uid * 10, "date": 1700000000,
                    "chat": {"id": chat_id, "type": chat_type},
                    "from": {"id": BOT_ID, "is_bot": True}}}}


class TestHistoryAndCancel(TempStoreMixin, unittest.TestCase):
    def test_history_tail_same_chat_capped_excluding_self(self):
        for uid in range(1, 8):
            rec = normalize_update(update(uid, text=f"m{uid}" + "x" * 700))
            rec["is_owner"] = True
            self.store.ingest(uid, rec)
        other = normalize_update(update(50, chat_id=GROUP, chat_type="group"))
        self.store.ingest(50, other)
        hist = self.store.history(OWNER, exclude_update_id=7)
        self.assertEqual([h["update_id"] for h in hist], [3, 4, 5, 6])
        self.assertTrue(all(len(h["text"]) == 600 for h in hist))
        self.assertTrue(all(h["is_owner"] for h in hist))

    def test_cancel_chat_tombstones_pending_and_claimed(self):
        for uid in (1, 2, 3):
            self.store.ingest(uid, normalize_update(update(uid)))
        claim = self.store.claim(limit=1)
        result = self.store.cancel_chat(OWNER)
        self.assertEqual(result["cancelled"], 3)
        self.assertEqual(self.store.claim()["records"], [])
        self.assertEqual(self.store.status_of(1), "cancelled")
        self.assertFalse(
            self.store.mark_handled(1, claim["claim_token"])["ok"])


class TestInstantCommands(TempStoreMixin, unittest.TestCase):
    def make_listener(self, client):
        cfg = make_cfg()
        cfg.state_dir = self.state_dir
        return Listener(client, self.store, lambda: cfg)

    def test_parse(self):
        self.assertEqual(parse_instant_command("/help"), "/help")
        self.assertEqual(
            parse_instant_command("/status@hossein_muse_bot", "hossein_muse_bot"),
            "/status")
        self.assertIsNone(
            parse_instant_command("/status@other_bot", "hossein_muse_bot"))
        self.assertIsNone(parse_instant_command("/unknown"))
        self.assertIsNone(parse_instant_command("hello"))

    def test_owner_help_status_cancel_answered_without_queueing(self):
        client = FakeClient()
        listener = self.make_listener(client)
        self.store.ingest(1, normalize_update(update(1, text="do a thing")))
        counters = listener.process_updates([
            update(2, text="/help"),
            update(3, text="/status"),
            update(4, text="/cancel"),
            update(4, text="/cancel"),  # redelivery: no second reply
        ])
        self.assertEqual(counters["commands"], 3)
        self.assertEqual(counters["queued"], 0)
        self.assertEqual(counters["duplicates"], 1)
        sent = [c for c in client.calls if c[0] == "sendMessage"]
        self.assertEqual(len(sent), 3)
        self.assertIn("/cancel", sent[0][2])
        self.assertIn("Queue:", sent[1][2])
        self.assertIn("Cancelled 1", sent[2][2])
        self.assertEqual(self.store.status_of(1), "cancelled")
        self.assertEqual(self.store.list_by_status("pending"), [])

    def test_non_owner_and_group_commands_not_instant(self):
        client = FakeClient()
        listener = self.make_listener(client)
        counters = listener.process_updates([
            update(1, chat_id=STRANGER, from_id=STRANGER, text="/help"),
            update(2, chat_id=GROUP, chat_type="supergroup", from_id=OWNER,
                   text="/status @hossein_muse_bot"),
        ])
        self.assertEqual(counters["commands"], 0)
        self.assertEqual(counters["dropped"], 0)
        # Stranger /help is a contact request; group command queued normally.
        self.assertEqual(counters["queued"], 2)
        sent = [c for c in client.calls if c[0] == "sendMessage"]
        self.assertEqual(len(sent), 1)  # only the contact explanation
        self.assertEqual(sent[0][1], STRANGER)


class TestCallbacks(TempStoreMixin, unittest.TestCase):
    def test_normalize_and_relevance(self):
        record = normalize_update(callback_update(1, data="approve"))
        self.assertEqual(record["text"], "[button] approve")
        self.assertTrue(record["is_callback"])
        self.assertEqual(relevance(record, make_cfg()),
                         ("queue", "owner_callback"))
        stranger = normalize_update(callback_update(
            2, chat_id=STRANGER, from_id=STRANGER))
        self.assertEqual(relevance(stranger, make_cfg())[0], "drop")
        group = normalize_update(callback_update(
            3, chat_id=GROUP, chat_type="supergroup", from_id=STRANGER))
        self.assertEqual(relevance(group, make_cfg()),
                         ("drop", "group_non_owner_mirror_only"))
        own_group = normalize_update(callback_update(
            4, chat_id=GROUP, chat_type="supergroup", from_id=OWNER))
        self.assertEqual(relevance(own_group, make_cfg()),
                         ("queue", "group_callback"))

    def test_listener_answers_callback_and_queues(self):
        client = FakeClient()
        cfg = make_cfg(); cfg.state_dir = self.state_dir
        listener = Listener(client, self.store, lambda: cfg)
        counters = listener.process_updates([callback_update(1)])
        self.assertEqual(counters["queued"], 1)
        self.assertIn(("answerCallbackQuery", "cb1", "ثبت شد ✓"), client.calls)

    def test_discovery_not_signalled_in_group(self):
        client = FakeClient()
        cfg = make_cfg(); cfg.state_dir = self.state_dir
        listener = Listener(client, self.store, lambda: cfg)
        upd = update(1, chat_id=-100123, chat_type="group", from_id=OWNER,
                     text="@hossein_muse_bot hi")
        upd["message"]["chat"]["title"] = "Secret Group"
        counters = listener.process_updates([upd])
        self.assertEqual(counters["queued"], 1)
        self.assertEqual(client.calls, [])  # no reaction/typing in group
        pending = self.store.list_by_status("pending")
        self.assertEqual(pending[0]["reason"], "group_discovery")
        self.assertEqual(pending[0]["chat_title"], "Secret Group")


class TestWorkerReply(TempStoreMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cfg = make_cfg()
        self.cfg.state_dir = self.state_dir
        self.log_path = Path(self.tmp.name) / "conversation.md"

    def test_reply_sends_thread_logs_and_handles(self):
        upd = update(1, text="salam", message_thread_id=42)
        self.store.ingest(1, normalize_update(upd))
        claim = self.store.claim()
        client = FakeClient()
        result = worker.do_reply(
            self.store, self.cfg, update_id=1, token=claim["claim_token"],
            chat_id=OWNER, message_id=10, text="salam the owner",
            client=client, log_path=self.log_path)
        self.assertTrue(result["ok"])
        self.assertTrue(result["conversation_logged"])
        sent = [c for c in client.calls if c[0] == "sendMessage"][0]
        self.assertEqual(sent[4], 42)  # thread auto from record
        log = self.log_path.read_text(encoding="utf-8")
        self.assertIn("salam", log)
        self.assertIn("salam the owner", log)
        self.assertIn(f"chat_id={OWNER}", log)
        self.assertEqual(self.store.status_of(1), "handled")
        # Duplicate guard: second reply refused, nothing sent.
        again = worker.do_reply(
            self.store, self.cfg, update_id=1, token=claim["claim_token"],
            chat_id=OWNER, text="dup", client=client, log_path=self.log_path)
        self.assertFalse(again["ok"])
        self.assertEqual(
            len([c for c in client.calls if c[0] == "sendMessage"]), 1)

    def test_reply_refused_after_cancel(self):
        self.store.ingest(1, normalize_update(update(1)))
        claim = self.store.claim()
        self.store.cancel_chat(OWNER)
        client = FakeClient()
        result = worker.do_reply(
            self.store, self.cfg, update_id=1, token=claim["claim_token"],
            chat_id=OWNER, text="late", client=client, log_path=self.log_path)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "cancelled")
        self.assertEqual(client.calls, [])

    def test_log_failure_does_not_fail_send(self):
        self.store.ingest(1, normalize_update(update(1)))
        claim = self.store.claim()
        bad_log = Path(self.tmp.name) / "a_file" / "conversation.md"
        (Path(self.tmp.name) / "a_file").write_text("x", encoding="utf-8")
        result = worker.do_reply(
            self.store, self.cfg, update_id=1, token=claim["claim_token"],
            chat_id=OWNER, text="hi", client=FakeClient(), log_path=bad_log)
        self.assertTrue(result["ok"])
        self.assertFalse(result["conversation_logged"])

    def test_allow_group_persists(self):
        config_path = Path(self.tmp.name) / "local.json"
        config_path.write_text(json.dumps(
            {"owner_ids": [OWNER], "group_ids": []}), encoding="utf-8")
        cfg = Config.load(config_path)
        result = cfg.allow_group(-100123, "My Group")
        self.assertTrue(result["ok"])
        reloaded = Config.load(config_path)
        self.assertEqual(reloaded.group_ids, [-100123])
        self.assertTrue(cfg.allow_group(-100123)["already_allowlisted"])


class TestButtonsProfileAttachmentGuard(unittest.TestCase):
    def test_buttons_reply_markup_on_last_chunk(self):
        sent = []
        client = tg.TelegramClient(
            transport=lambda m, p, f: sent.append(p) or {"message_id": 1})
        client.send_message(OWNER, "pick",
                            buttons=[[{"text": "Yes", "callback_data": "y"}]])
        self.assertEqual(sent[0]["reply_markup"],
                         {"inline_keyboard": [[{"text": "Yes",
                                                 "callback_data": "y"}]]})
        with self.assertRaises(ValueError):
            client.send_message(OWNER, "x", buttons=[[{"text": "No data"}]])
        with self.assertRaises(ValueError):
            tg.validate_buttons([[{"text": "x", "callback_data": "y" * 65}]])

    def test_profile_methods_and_limits(self):
        calls = []
        client = tg.TelegramClient(
            transport=lambda m, p, f: calls.append((m, p)) or {"description": "d"})
        client.set_my_description("desc")
        client.set_my_short_description("bio")
        self.assertEqual(client.get_my_description(), {"description": "d"})
        self.assertEqual([c[0] for c in calls],
                         ["setMyDescription", "setMyShortDescription",
                          "getMyDescription"])
        with self.assertRaises(ValueError):
            client.set_my_short_description("x" * 121)
        with self.assertRaises(ValueError):
            client.set_my_description("x" * 513)

    def test_attachment_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "report.pdf"; good.write_bytes(b"%PDF")
            self.assertEqual(tg.validate_attachment_path(good, root),
                             good.resolve())
            for name in ("local.json", "config.json", "my_token.txt",
                         "secret_notes.md", "key.pem", "conversation.md"):
                bad = root / name; bad.write_bytes(b"x")
                with self.assertRaises(tg.TelegramError, msg=name):
                    tg.validate_attachment_path(bad, root)
            state_file = root / "state" / "queue.jsonl"
            state_file.parent.mkdir(); state_file.write_bytes(b"x")
            with self.assertRaises(tg.TelegramError):
                tg.validate_attachment_path(state_file, root)
            outside = Path(tempfile.gettempdir()) / "outside_guard_test.txt"
            outside.write_bytes(b"x")
            try:
                with self.assertRaises(tg.TelegramError):
                    tg.validate_attachment_path(outside, root)
            finally:
                outside.unlink(missing_ok=True)
            big = root / "big.bin"
            with open(big, "wb") as fh:
                fh.truncate(tg.MAX_UPLOAD_BYTES + 1)
            with self.assertRaises(tg.TelegramError):
                tg.validate_attachment_path(big, root)


class TestHeartbeatThread(TempStoreMixin, unittest.TestCase):
    def test_heartbeat_thread_writes_independently(self):
        cfg = make_cfg(); cfg.state_dir = self.state_dir
        listener = Listener(FakeClient(), self.store, lambda: cfg)
        listener.start_heartbeat_thread(interval=0.05)
        time.sleep(0.18)
        listener.stop()
        beat = self.store.read_heartbeat()
        self.assertIsNotNone(beat)
        self.assertIn("uptime_seconds", beat)
        self.assertLess(time.time() - beat["ts"], 1)


class TestWorkerCliSlim(TempStoreMixin, unittest.TestCase):
    def test_claim_slim_includes_history_thread_reason(self):
        import contextlib, io
        config_path = Path(self.tmp.name) / "local.json"
        config_path.write_text(json.dumps({
            "owner_ids": [OWNER], "group_ids": [GROUP],
            "state_dir": str(self.state_dir)}), encoding="utf-8")
        for uid in (1, 2):
            rec = normalize_update(update(uid, text=f"msg{uid}",
                                          message_thread_id=7))
            rec["is_owner"] = True; rec["reason"] = "owner_private"
            self.store.ingest(uid, rec)
        # Handle first so claim returns only the second.
        first = self.store.claim(limit=1)
        self.store.mark_handled(1, first["claim_token"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = worker.main(["--config", str(config_path),
                              "claim", "--limit", "10", "--slim"])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        record = payload["records"][0]
        self.assertEqual(record["message_thread_id"], 7)
        self.assertEqual(record["reason"], "owner_private")
        self.assertEqual([h["text"] for h in record["history"]], ["msg1"])


def channel_post_update(uid, *, chat_id=-100555, title="Shop Channel",
                        text="new item"):
    return {"update_id": uid, "channel_post": {
        "message_id": uid * 10, "date": 1700000000, "text": text,
        "chat": {"id": chat_id, "type": "channel", "title": title}}}


class TestChannelDiscovery(TempStoreMixin, unittest.TestCase):
    def make_listener(self, client):
        cfg = make_cfg(); cfg.state_dir = self.state_dir
        return Listener(client, self.store, lambda: cfg)

    def test_channel_post_records_identity_without_queueing(self):
        client = FakeClient()
        listener = self.make_listener(client)
        counters = listener.process_updates([
            channel_post_update(1),
            channel_post_update(2, text="another post"),
            channel_post_update(2),  # redelivery: no double count
        ])
        self.assertEqual(counters["channel_posts"], 2)
        self.assertEqual(counters["queued"], 0)
        self.assertEqual(counters["duplicates"], 1)
        self.assertEqual(client.calls, [])  # no reaction/typing/reply
        self.assertEqual(self.store.list_by_status("pending"), [])
        self.assertEqual(self.store.offset(), 3)
        channels = self.store.list_channels()
        self.assertEqual(len(channels), 1)
        entry = channels[0]
        self.assertEqual(entry["chat_id"], -100555)
        self.assertEqual(entry["title"], "Shop Channel")
        self.assertEqual(entry["posts_seen"], 2)
        self.assertEqual(entry["last_message_id"], 20)
        # Metadata only: post content is never stored.
        raw = (self.state_dir / "channels.json").read_text(encoding="utf-8")
        self.assertNotIn("new item", raw)
        self.assertNotIn("another post", raw)

    def test_non_channel_post_ignored_by_recorder(self):
        self.assertIsNone(self.store.record_channel_post(
            {"chat": {"id": OWNER, "type": "private"}}))
        self.assertEqual(self.store.list_channels(), [])

    def test_poll_requests_channel_post_updates(self):
        client = FakeClient(batches=[[]])
        listener = self.make_listener(client)
        listener.poll_once()
        self.assertIn("channel_post", client.last_allowed_updates)

    def test_music_channel_audio_captured_and_deduped(self):
        client = FakeClient()
        cfg = make_cfg(music_channel_ids=[-100555]); cfg.state_dir = self.state_dir
        listener = Listener(client, self.store, lambda: cfg)
        post = channel_post_update(1)
        post["channel_post"].pop("text")
        post["channel_post"]["caption"] = "Johnny Cash - Hurt"
        post["channel_post"]["audio"] = {
            "performer": "Johnny Cash", "title": "Hurt",
            "file_name": "Hurt.mp3", "duration": 216,
            "mime_type": "audio/mpeg", "file_id": "secret-ish-id"}
        counters = listener.process_updates([post])
        self.assertEqual(counters["channel_posts"], 1)
        self.assertEqual(counters["channel_songs"], 1)
        self.assertEqual(counters["queued"], 0)
        self.assertEqual(client.calls, [])  # never replies in channel
        out = self.store.list_channel_songs()
        self.assertEqual(out["count"], 1)
        song = out["songs"][0]
        self.assertEqual(song["chat_id"], -100555)
        self.assertEqual(song["message_id"], 10)
        self.assertEqual(song["performer"], "Johnny Cash")
        self.assertEqual(song["title"], "Hurt")
        self.assertEqual(song["file_name"], "Hurt.mp3")
        self.assertEqual(song["caption"], "Johnny Cash - Hurt")
        self.assertNotIn("file_id", song)
        # Direct redelivery (same chat_id+message_id) dedupes.
        again = self.store.record_channel_song(
            post["channel_post"], [-100555])
        self.assertTrue(again["duplicate"])
        self.assertEqual(self.store.list_channel_songs()["count"], 1)

    def test_non_allowlisted_channel_audio_not_captured(self):
        post = channel_post_update(1, chat_id=-100777)
        post["channel_post"]["audio"] = {"performer": "A", "title": "B"}
        self.assertIsNone(self.store.record_channel_song(
            post["channel_post"], [-100555]))
        self.assertEqual(self.store.list_channel_songs()["count"], 0)
        # Discovery metadata still recorded by the listener path.
        self.store.record_channel_post(post["channel_post"])
        self.assertEqual(len(self.store.list_channels()), 1)

    def test_music_channel_text_post_not_captured(self):
        post = channel_post_update(1, text="just words")
        self.assertIsNone(self.store.record_channel_song(
            post["channel_post"], [-100555]))
        self.assertEqual(self.store.list_channel_songs(),
                         {"count": 0, "songs": []})

    def test_music_channel_audio_document_captured(self):
        post = channel_post_update(1)
        post["channel_post"]["document"] = {
            "file_name": "Artist_-_Song.flac",
            "mime_type": "audio/flac"}
        song = self.store.record_channel_song(post["channel_post"], [-100555])
        self.assertEqual(song["file_name"], "Artist_-_Song.flac")
        self.assertEqual(self.store.list_channel_songs(limit=1)["count"], 1)

    def test_default_claim_lease_is_600(self):
        self.assertEqual(Config({}).claim_lease_seconds, 600)



class TestApprovedContacts(TempStoreMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.config_path = Path(self.tmp.name) / "local.json"
        self.config_path.write_text(json.dumps({
            "owner_ids": [OWNER], "group_ids": [GROUP],
            "bot_username": "hossein_muse_bot", "bot_id": BOT_ID,
            "bot_name_keywords": ["Muse", "Pishi"],
            "approved_contact_ids": [],
            "state_dir": str(self.state_dir)}), encoding="utf-8")
        self.client = FakeClient()
        self.listener = Listener(
            self.client, self.store, lambda: Config.load(self.config_path))

    def cfg(self):
        return Config.load(self.config_path)

    def stranger(self, uid, text="salam, can I reach the owner?", **kw):
        upd = update(uid, chat_id=STRANGER, from_id=STRANGER, text=text, **kw)
        upd["message"]["from"]["username"] = "stranger_user"
        return upd

    def sent_to(self, chat_id):
        return [c for c in self.client.calls
                if c[0] == "sendMessage" and c[1] == chat_id]

    def test_first_pending_and_reminder_once(self):
        counters = self.listener.process_updates([
            self.stranger(1), self.stranger(2, "another"), self.stranger(3)])
        self.assertEqual(counters["queued"], 3)
        reasons = [r["reason"] for r in self.store.list_by_status("pending")]
        self.assertEqual(reasons, ["contact_request", "contact_pending",
                                   "contact_pending"])
        # Exactly one instant explanation; no reaction/typing for stranger.
        self.assertEqual(len(self.sent_to(STRANGER)), 1)
        self.assertEqual(
            [c for c in self.client.calls if c[0] != "sendMessage"], [])
        entry = self.store.get_contact(STRANGER)
        self.assertEqual(entry["status"], "pending")
        self.assertEqual(entry["pending_update_ids"], [1, 2, 3])
        self.assertEqual(entry["username"], "stranger_user")
        # Reminder only after a day.
        entry["last_notice_at"] = time.time() - 90000
        self.store.update_contact(STRANGER,
                                  last_notice_at=entry["last_notice_at"])
        self.listener.process_updates([self.stranger(4, "still here")])
        self.assertEqual(len(self.sent_to(STRANGER)), 2)
        self.assertIn("still waiting", self.sent_to(STRANGER)[1][2])

    def test_persian_notice_language(self):
        # People are answered in their own language (the owner, 2026-12-28).
        self.listener.process_updates([self.stranger(1, "سلام حسین کجاست؟")])
        self.assertIn("دستیار شخصی حسین", self.sent_to(STRANGER)[0][2])
        self.assertEqual(self.store.get_contact(STRANGER)["language"], "fa")

    def test_approve_forwards_pending_confirms_and_is_idempotent(self):
        self.listener.process_updates([self.stranger(1), self.stranger(2)])
        # Worker reports request and marks it handled before approval.
        claim = self.store.claim(limit=1)
        self.store.mark_handled(1, claim["claim_token"])
        result = approve_contact(self.store, self.cfg(), self.client, STRANGER)
        self.assertTrue(result["ok"])
        self.assertEqual(result["forwarded_update_ids"], [1, 2])
        forwards = [c for c in self.client.calls if c[0] == "forwardMessage"]
        self.assertEqual(forwards, [("forwardMessage", OWNER, STRANGER, 10),
                                    ("forwardMessage", OWNER, STRANGER, 20)])
        headers = [c[2] for c in self.sent_to(OWNER)]
        self.assertTrue(all("stranger_user" in h for h in headers))
        self.assertIn("approved you", self.sent_to(STRANGER)[-1][2])
        self.assertEqual(self.cfg().approved_contact_ids, [STRANGER])
        self.assertEqual(self.store.status_of(1), "handled")
        self.assertEqual(self.store.status_of(2), "handled")
        self.assertEqual(self.store.get_contact(STRANGER)["pending_update_ids"], [])
        # Idempotent: no duplicate forwards or confirmation.
        calls_before = len(self.client.calls)
        again = approve_contact(self.store, self.cfg(), self.client, STRANGER)
        self.assertTrue(again["already_approved"])
        self.assertEqual(len(self.client.calls), calls_before)
        # New message from approved contact queues for forwarding, 👀 only.
        self.listener.process_updates([self.stranger(3, "new message")])
        pending = self.store.list_by_status("pending")
        self.assertEqual(pending[-1]["reason"], "approved_contact")
        claim = self.store.claim()
        rec = [r for r in claim["records"] if r["update_id"] == 3][0]
        result = worker.do_forward(self.store, self.cfg(), update_id=3,
                                   token=claim["claim_token"],
                                   client=self.client)
        self.assertTrue(result["ok"])
        self.assertEqual(self.store.status_of(3), "handled")

    def test_approve_empty_and_unforwardable_do_not_block_queue(self):
        # Live case 2026-12-28: first pending message was empty and
        # Telegram refused to forward it, blocking the real message
        # behind it and the approval confirmation.
        self.listener.process_updates([
            self.stranger(1, ""), self.stranger(2, "سلام پیشی")])
        self.client.forward_error = RuntimeError(
            "Telegram API error 400: Bad Request: "
            "the message can't be forwarded")
        result = approve_contact(self.store, self.cfg(), self.client, STRANGER)
        self.assertTrue(result["ok"])
        self.assertEqual(result["forwarded_update_ids"], [1, 2])
        self.assertEqual(result["pending_remaining"], 0)
        self.assertTrue(result["confirmation_sent"])
        owner_texts = [c[2] for c in self.sent_to(OWNER)]
        self.assertTrue(any("empty or unsupported" in t for t in owner_texts))
        self.assertIn("سلام پیشی", owner_texts)

    def test_owner_reply_to_forwarded_message_relays_to_contact(self):
        self.listener.process_updates([self.stranger(1), self.stranger(2)])
        approve_contact(self.store, self.cfg(), self.client, STRANGER)
        # Forwarded original of update 2 (message_id 20) lands in the
        # owner's chat as message 1020; the owner replies to it.
        self.assertIsNotNone(self.store.get_relay(OWNER, 1020))
        counters = self.listener.process_updates([update(
            10, text="سلام امیر",
            reply_to_message={"message_id": 1020,
                              "from": {"id": BOT_ID}})])
        self.assertEqual(counters["queued"], 0)  # relayed, not queued
        relayed = [c for c in self.sent_to(STRANGER)
                   if "سلام امیر" in c[2]]
        self.assertEqual(len(relayed), 1)
        self.assertTrue(relayed[0][2].startswith("حسین: "))
        self.assertEqual(relayed[0][3], 20)  # replies to original
        self.assertTrue(any("Sent to" in c[2]
                            for c in self.sent_to(OWNER)))
        # A normal owner reply to a non-relay message still queues.
        counters = self.listener.process_updates([update(
            11, text="just chatting with Pishi",
            reply_to_message={"message_id": 424242,
                              "from": {"id": BOT_ID}})])
        self.assertEqual(counters["queued"], 1)

    def test_guest_question_queues_and_answers(self):
        guest = {"update_id": 50, "guest_message": {
            "message_id": 500, "date": 1700000000,
            "chat": {"id": -100777, "type": "supergroup", "title": "Some group"},
            "from": {"id": STRANGER, "first_name": "Amir",
                     "username": "stranger_user", "language_code": "fa"},
            "guest_bot_caller_user": {"id": STRANGER, "first_name": "Amir",
                                      "username": "stranger_user",
                                      "language_code": "fa"},
            "guest_bot_caller_chat": {"id": -100777, "type": "supergroup",
                                      "title": "Some group"},
            "guest_query_id": "gq-123",
            "text": "@hossein_muse_bot سلام، ساعت چنده؟"}}
        counters = self.listener.process_updates([guest])
        self.assertEqual(counters["queued"], 1)
        claim = self.store.claim()
        rec = [r for r in claim["records"] if r["update_id"] == 50][0]
        self.assertEqual(rec["kind"], "guest_question")
        self.assertEqual(rec["guest_query_id"], "gq-123")
        self.assertFalse(rec["is_owner"])
        result = worker.do_reply(self.store, self.cfg(), update_id=50,
                                 token=claim["claim_token"],
                                 text="🐱 سلام! ساعت رو از گوشی‌ت ببین.",
                                 client=self.client)
        self.assertTrue(result["ok"])
        self.assertTrue(result["guest_answered"])
        answers = [c for c in self.client.calls
                   if c[0] == "answerGuestQuery"]
        self.assertEqual(answers[0][1], "gq-123")
        self.assertEqual(self.store.status_of(50), "handled")
        # Bot callers and empty guest messages are dropped.
        bot_guest = {"update_id": 51, "guest_message": {
            "message_id": 510, "chat": {"id": -100777, "type": "supergroup"},
            "guest_bot_caller_user": {"id": 999, "is_bot": True},
            "guest_query_id": "gq-124", "text": "hi"}}
        counters = self.listener.process_updates([bot_guest])
        self.assertEqual(counters["dropped"], 1)

    def test_decline_cooldown_blocks_and_discards_pending(self):
        self.listener.process_updates([self.stranger(1), self.stranger(2)])
        result = decline_contact(self.store, self.cfg(), self.client, STRANGER)
        self.assertTrue(result["ok"])
        self.assertEqual(result["cancelled_update_ids"], [1, 2])
        self.assertEqual(self.store.status_of(1), "cancelled")
        self.assertIn("isn't accepting", self.sent_to(STRANGER)[-1][2])
        self.assertEqual(
            [c for c in self.client.calls if c[0] == "forwardMessage"], [])
        # Cooldown: silently dropped, no reply, counted.
        counters = self.listener.process_updates([self.stranger(3, "retry")])
        self.assertEqual(counters["dropped"], 1)
        self.assertEqual(counters["queued"], 0)
        self.assertEqual(
            self.store.summary()["dropped_reasons"]["contact_declined_cooldown"], 1)
        # After 30 days a fresh request is allowed.
        self.store.update_contact(
            STRANGER, declined_at=time.time() - 31 * 24 * 3600)
        counters = self.listener.process_updates([self.stranger(4, "again")])
        self.assertEqual(counters["queued"], 1)
        self.assertEqual(self.store.get_contact(STRANGER)["status"], "pending")

    def test_revoke_returns_to_request_flow(self):
        self.listener.process_updates([self.stranger(1)])
        approve_contact(self.store, self.cfg(), self.client, STRANGER)
        result = revoke_contact(self.store, self.cfg(), STRANGER)
        self.assertTrue(result["was_approved"])
        self.assertEqual(self.cfg().approved_contact_ids, [])
        self.listener.process_updates([self.stranger(2, "hello again")])
        pending = self.store.list_by_status("pending")
        self.assertEqual(pending[-1]["reason"], "contact_request")

    def test_owner_instant_contact_commands(self):
        self.listener.process_updates([self.stranger(1)])
        counters = self.listener.process_updates([
            update(2, text="/contacts"),
            update(3, text="/approve notanumber"),
            update(4, text=f"/approve {STRANGER}"),
            update(5, text="/contacts"),
            update(6, text=f"/revoke {STRANGER}"),
            update(7, text=f"/decline {STRANGER}"),
        ])
        self.assertEqual(counters["commands"], 6)
        owner_texts = [c[2] for c in self.sent_to(OWNER)]
        self.assertTrue(any("pending:" in x and str(STRANGER) in x
                            for x in owner_texts))
        self.assertTrue(any("Usage: /approve" in x for x in owner_texts))
        self.assertTrue(any("Approved contact" in x for x in owner_texts))
        self.assertTrue(any("Revoked contact" in x for x in owner_texts))
        self.assertTrue(any("Declined contact" in x for x in owner_texts))
        self.assertEqual(self.store.get_contact(STRANGER)["status"], "declined")
        # Non-owner cannot use them: stranger /approve is just a request,
        # and during decline cooldown it is dropped.
        counters = self.listener.process_updates(
            [self.stranger(8, f"/approve {STRANGER}")])
        self.assertEqual(counters["commands"], 0)
        self.assertEqual(counters["dropped"], 1)
        self.assertEqual(parse_owner_command("/approve 123"),
                         ("/approve", "123"))

    def test_media_from_unapproved_never_downloaded(self):
        upd = self.stranger(1, "", caption="photo for the owner",
                            photo=[{"file_id": "p1", "file_unique_id": "u",
                                    "width": 10, "height": 10}])
        self.listener.process_updates([upd])
        record = self.store.list_by_status("pending")[0]
        self.assertFalse(record["needs_download"])
        self.assertFalse(record["needs_transcription"])

    def test_forward_refuses_non_approved_record(self):
        self.listener.process_updates([self.stranger(1)])
        claim = self.store.claim()
        result = worker.do_forward(self.store, self.cfg(), update_id=1,
                                   token=claim["claim_token"],
                                   client=self.client)
        self.assertFalse(result["ok"])
        self.assertEqual(
            [c for c in self.client.calls if c[0] == "forwardMessage"], [])

    def test_claim_prioritises_wakeable_over_contact_pending(self):
        self.listener.process_updates(
            [self.stranger(1), self.stranger(2), self.stranger(3)])
        self.listener.process_updates([update(4, text="owner msg")])
        claim = self.store.claim(limit=2)
        self.assertEqual([r["update_id"] for r in claim["records"]], [1, 4])


class TestForwardMessageCli(unittest.TestCase):
    def test_forward_payload(self):
        sent = []
        client = tg.TelegramClient(
            transport=lambda m, p, f: sent.append((m, p)) or {"message_id": 9})
        result = client.forward_message(OWNER, STRANGER, 42)
        self.assertEqual(result, {"message_id": 9})
        self.assertEqual(sent, [("forwardMessage", {
            "chat_id": OWNER, "from_chat_id": STRANGER, "message_id": 42})])
        with self.assertRaises(ValueError):
            client.forward_message(OWNER, None, 42)


class TestHookDecision(unittest.TestCase):
    def decide(self, **kw):
        base = dict(pending_ids=[], stale_claimed_ids=[], reasons={},
                    heartbeat_age=1, meta={}, now=100000.0)
        base.update(kw)
        return hook_decision(**base)

    def test_contact_pending_alone_never_wakes(self):
        result = self.decide(pending_ids=[1, 2],
                             reasons={1: "contact_pending",
                                      2: "contact_pending"})
        self.assertEqual(result["decision"], "silent")
        self.assertEqual(result["payload"]["wakeable_pending"], 0)

    def test_contact_request_and_owner_wake(self):
        result = self.decide(pending_ids=[1, 2],
                             reasons={1: "contact_pending",
                                      2: "contact_request"})
        self.assertEqual(result["reason"], "telegram_pending")
        self.assertEqual(result["payload"]["pending_update_ids"], [2])
        self.assertEqual(result["payload"]["contact_pending_count"], 1)

    def test_stale_contact_pending_ignored_owner_stale_wakes(self):
        result = self.decide(stale_claimed_ids=[1],
                             reasons={1: "contact_pending"})
        self.assertEqual(result["decision"], "silent")
        result = self.decide(stale_claimed_ids=[1, 2],
                             reasons={1: "contact_pending",
                                      2: "owner_private"})
        self.assertEqual(result["reason"], "telegram_claim_stale")
        self.assertEqual(result["payload"]["stale_claimed_update_ids"], [2])

    def test_wake_throttle_by_signature(self):
        meta = {"sig": "5", "last_wake": 99950.0}
        result = self.decide(pending_ids=[5], reasons={5: "owner_private"},
                             meta=meta)
        self.assertEqual(result["decision"], "silent")
        result = self.decide(pending_ids=[5, 6],
                             reasons={5: "owner_private", 6: "owner_private"},
                             meta=meta)
        self.assertEqual(result["decision"], "wake")


if __name__ == "__main__":
    unittest.main()


class TestIdentityFormattingInlinePost(TempStoreMixin, unittest.TestCase):
    def make_listener(self, client):
        cfg = make_cfg(); cfg.state_dir = self.state_dir
        return Listener(client, self.store, lambda: cfg), cfg

    def test_name_commands_profile_photo_payloads(self):
        calls = []
        def transport(method, payload, files):
            calls.append((method, payload, files))
            return True
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jpg = root / "cat.jpg"; jpg.write_bytes(b"\xff\xd8fake")
            client = tg.TelegramClient(transport=transport,
                                       attachment_root=root)
            self.assertTrue(client.set_my_name("Pishi"))
            self.assertTrue(client.set_my_commands(
                [{"command": "help", "description": "Show help"}]))
            self.assertTrue(client.set_my_profile_photo(jpg))
            with self.assertRaises(ValueError):
                client.set_my_name("x" * 65)
            with self.assertRaises(ValueError):
                client.set_my_commands(
                    [{"command": "Bad Name", "description": "x"}])
            png = root / "cat.png"; png.write_bytes(b"x")
            with self.assertRaises(ValueError):
                client.set_my_profile_photo(png)
        self.assertEqual(calls[0], ("setMyName", {"name": "Pishi"}, None))
        self.assertEqual(calls[1][0], "setMyCommands")
        method, payload, files = calls[2]
        self.assertEqual(method, "setMyProfilePhoto")
        self.assertEqual(json.loads(payload["photo"]),
                         {"type": "static",
                          "photo": "attach://profile_photo"})
        self.assertEqual(files[0], "profile_photo")
        self.assertEqual(files[3], "image/jpeg")

    def test_parse_mode_fallback_plain_once(self):
        attempts = []
        def transport(method, payload, files):
            attempts.append(payload.get("parse_mode"))
            if payload.get("parse_mode"):
                raise tg.TelegramError(
                    "Telegram API error 400: Bad Request: can't parse "
                    "entities: Unsupported start tag",
                    error_code=400,
                    description="Bad Request: can't parse entities")
            return {"message_id": 7}
        client = tg.TelegramClient(transport=transport)
        sent = client.send_message(OWNER, "<b>hi", parse_mode="HTML",
                                   rich=False)
        self.assertEqual(sent[0]["message_id"], 7)
        self.assertEqual(attempts, ["HTML", None])
        # Non-parse errors do not fall back.
        def boom(method, payload, files):
            raise tg.TelegramError("chat not found", error_code=400,
                                   description="chat not found")
        with self.assertRaises(tg.TelegramError):
            tg.TelegramClient(transport=boom).send_message(
                OWNER, "hi", parse_mode="HTML", rich=False)

    def test_worker_reply_parse_mode_and_voice(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        rec = normalize_update(update(1, text="hi"))
        rec["is_owner"] = True; rec["reason"] = "owner_private"
        self.store.ingest(1, rec)
        claim = self.store.claim()
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=claim["claim_token"],
            chat_id=OWNER, message_id=10, text="<b>Hello</b>",
            client=client, parse_mode="HTML", voice=True,
            voice_runner=_fake_voice_runner,
            log_path=Path(self.tmp.name) / "conversation.md")
        self.assertTrue(result["ok"])
        send = [c for c in client.calls if c[0] == "sendMessage"][0]
        self.assertEqual(send[5], "HTML")  # parse_mode recorded
        self.assertTrue(result["voice"]["ok"])
        self.assertTrue(any(c[0] == "sendVoice" for c in client.calls))

    def test_voice_persian_pocket_tts_sent(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        rec = normalize_update(update(1, text="سلام"))
        rec["is_owner"] = True; rec["reason"] = "owner_private"
        self.store.ingest(1, rec)
        claim = self.store.claim()
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=claim["claim_token"],
            chat_id=OWNER, message_id=10, text="سلام حسین، هوای آمل خوب است",
            client=client, voice=True,
            voice_runner=_fake_voice_runner,
            log_path=Path(self.tmp.name) / "conversation.md")
        self.assertTrue(result["ok"])
        self.assertTrue(result["voice"]["ok"])
        self.assertTrue(any(c[0] == "sendVoice" for c in client.calls))
        # Order: ack first, then voice, then full text — a slow Persian
        # synthesis must never look like a text-only reply (2026-12-30).
        kinds = [c[0] for c in client.calls
                 if c[0] in ("sendMessage", "sendVoice")]
        self.assertEqual(kinds, ["sendMessage", "sendVoice", "sendMessage"])
        self.assertIn("ویس", client.calls[0][2])
        self.assertIn("سلام حسین", client.calls[-1][2])

    def test_voice_failure_sends_text_with_note(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        rec = normalize_update(update(1, text="ویس بده"))
        rec["is_owner"] = True; rec["reason"] = "owner_private"
        self.store.ingest(1, rec)
        claim = self.store.claim()
        def boom(argv, inp):
            raise RuntimeError("tts down")
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=claim["claim_token"],
            chat_id=OWNER, message_id=10, text="سلام حسین",
            client=client, voice=True, voice_runner=boom,
            log_path=Path(self.tmp.name) / "conversation.md")
        self.assertTrue(result["ok"])
        self.assertFalse(result["voice"]["ok"])
        texts = [c[2] for c in client.calls if c[0] == "sendMessage"]
        self.assertIn("سلام حسین", texts)
        self.assertTrue(any("ویس ساخته نشد" in t for t in texts))

    def test_persian_tts_lexicon_chunking_and_routing(self):
        # Amol pronunciation is a G2P phoneme fix (?Amol, bare final L);
        # prepared text keeps normal spelling, emoji dropped.
        prepared = worker._prepare_persian_tts_text("هوای آمل 🐱 خوب است")
        self.assertIn("آمل", prepared)
        self.assertNotIn("🐱", prepared)
        # Chunking respects the limit and keeps every sentence.
        text = " ".join(["این یک جمله آزمایشی است."] * 30)
        chunks = worker._chunk_persian_text(text, limit=100)
        self.assertTrue(all(len(c) <= 100 for c in chunks))
        self.assertEqual(" ".join(chunks).count("جمله"), 30)
        # Routing follows the dominant script.
        self.assertTrue(worker._is_persian_dominant("سلام حسین hello"))
        self.assertFalse(worker._is_persian_dominant(
            "hello the owner, this is mostly English سلام"))

    def test_persian_voice_file_fake_runner(self):
        calls = []
        def runner(argv, inp):
            calls.append(argv)
            return _fake_voice_runner(argv, inp)
        with tempfile.TemporaryDirectory() as tmp:
            ogg = worker.generate_voice_file(
                "سلام حسین، هوای آمل آفتابی است", runner=runner,
                out_dir=Path(tmp))
            self.assertTrue(ogg.is_file())
            self.assertEqual(ogg.suffix, ".ogg")
        pocket = [c for c in calls if any("tts_onnx" in a for a in c)]
        self.assertEqual(len(pocket), 1)
        self.assertIn("آمل", pocket[0][2])
        self.assertIn("female_narration.wav", pocket[0][3])
        self.assertEqual(pocket[0][-2:], ["--seed", "42"])
        self.assertTrue(any(c[0] == "ffmpeg" for c in calls))

    def test_gemini_voice_primary_kore(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        cfg.voice_engine_fa = "gemini"
        rec = normalize_update(update(1, text="سلام"))
        rec["is_owner"] = True; rec["reason"] = "owner_private"
        self.store.ingest(1, rec)
        claim = self.store.claim()
        calls = []
        def runner(argv, inp):
            calls.append(argv)
            return _fake_voice_runner(argv, inp)
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=claim["claim_token"],
            chat_id=OWNER, message_id=10, text="سلام حسین، هوای آمل خوب است",
            client=client, voice=True, voice_runner=runner,
            log_path=Path(self.tmp.name) / "conversation.md")
        self.assertTrue(result["voice"]["ok"])
        self.assertEqual(result["voice"]["engine"], "gemini")
        gem = [c for c in calls if any("gemini_tts" in a for a in c)]
        self.assertEqual(len(gem), 1)
        self.assertEqual(gem[0][gem[0].index("--voice") + 1], "Kore")
        self.assertFalse(any("tts_onnx" in a for c in calls for a in c))
        kinds = [c[0] for c in client.calls
                 if c[0] in ("sendMessage", "sendVoice")]
        self.assertEqual(kinds, ["sendMessage", "sendVoice", "sendMessage"])

    def test_gemini_failure_falls_back_to_pocket_with_note(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        cfg.voice_engine_fa = "gemini"
        rec = normalize_update(update(1, text="سلام"))
        rec["is_owner"] = True; rec["reason"] = "owner_private"
        self.store.ingest(1, rec)
        claim = self.store.claim()
        def runner(argv, inp):
            if any("gemini_tts" in a for a in argv):
                raise RuntimeError("HTTP 429 quota")
            return _fake_voice_runner(argv, inp)
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=claim["claim_token"],
            chat_id=OWNER, message_id=10, text="سلام حسین",
            client=client, voice=True, voice_runner=runner,
            log_path=Path(self.tmp.name) / "conversation.md")
        self.assertTrue(result["voice"]["ok"])
        self.assertEqual(result["voice"]["engine"], "pocket")
        self.assertIn("gemini", result["voice"]["fallback_from"])
        texts = [c[2] for c in client.calls if c[0] == "sendMessage"]
        self.assertTrue(any("آفلاین ساختم" in t for t in texts))

    def test_gemini_not_used_for_group_voice(self):
        # Cloud TTS is owner-private only; group text stays local.
        with tempfile.TemporaryDirectory() as tmp:
            meta = {}
            ogg = worker.generate_voice_file(
                "سلام حسین", runner=_fake_voice_runner, out_dir=Path(tmp),
                engine_fa="gemini", allow_cloud=False, meta=meta)
            self.assertTrue(ogg.is_file())
            self.assertEqual(meta["engine"], "pocket")

    def test_piper_voice_primary_local_without_cloud(self):
        # Piper is local: primary when selected, even for
        # group/contact/guest voice (allow_cloud=False).
        calls = []
        def runner(argv, inp):
            calls.append(argv)
            return _fake_voice_runner(argv, inp)
        with tempfile.TemporaryDirectory() as tmp:
            meta = {}
            ogg = worker.generate_voice_file(
                "سلام حسین، هوای آمل خوب است", runner=runner,
                out_dir=Path(tmp), engine_fa="piper",
                allow_cloud=False, meta=meta)
            self.assertTrue(ogg.is_file())
            self.assertEqual(meta["engine"], "piper")
            self.assertNotIn("fallback_from", meta)
        piper = [c for c in calls if "piper_tts" in c]
        self.assertEqual(len(piper), 1)
        self.assertEqual(piper[0][1:3], ["-m", "piper_tts"])
        self.assertTrue(piper[0][piper[0].index("-m", 2) + 1]
                        .endswith(".onnx"))
        self.assertIn("آمل", piper[0][-1])
        self.assertFalse(any("tts_onnx" in a or "gemini_tts" in a
                             for c in calls for a in c))
        self.assertTrue(any(c[0] == "ffmpeg" for c in calls))

    def test_piper_failure_falls_back_to_pocket_with_note(self):
        def runner(argv, inp):
            if "piper_tts" in argv:
                raise RuntimeError("piper down")
            return _fake_voice_runner(argv, inp)
        with tempfile.TemporaryDirectory() as tmp:
            meta = {}
            ogg = worker.generate_voice_file(
                "سلام حسین", runner=runner, out_dir=Path(tmp),
                engine_fa="piper", allow_cloud=False, meta=meta)
            self.assertTrue(ogg.is_file())
            self.assertEqual(meta["engine"], "pocket")
            self.assertIn("piper", meta["fallback_from"])

    def test_gemini_and_pocket_failure_fall_back_to_piper(self):
        def runner(argv, inp):
            if any("gemini_tts" in a or "tts_onnx" in a for a in argv):
                raise RuntimeError("down")
            return _fake_voice_runner(argv, inp)
        with tempfile.TemporaryDirectory() as tmp:
            meta = {}
            ogg = worker.generate_voice_file(
                "سلام حسین", runner=runner, out_dir=Path(tmp),
                engine_fa="gemini", allow_cloud=True, meta=meta)
            self.assertTrue(ogg.is_file())
            self.assertEqual(meta["engine"], "piper")
            self.assertIn("gemini", meta["fallback_from"])
            self.assertIn("pocket", meta["fallback_from"])

    def test_pocket_failure_falls_back_to_piper(self):
        def runner(argv, inp):
            if any("tts_onnx" in a for a in argv):
                raise RuntimeError("pocket down")
            return _fake_voice_runner(argv, inp)
        with tempfile.TemporaryDirectory() as tmp:
            meta = {}
            ogg = worker.generate_voice_file(
                "سلام حسین", runner=runner, out_dir=Path(tmp),
                engine_fa="pocket", allow_cloud=False, meta=meta)
            self.assertTrue(ogg.is_file())
            self.assertEqual(meta["engine"], "piper")
            self.assertIn("pocket", meta["fallback_from"])

    def test_voice_engine_config_validation(self):
        self.assertEqual(Config({}).voice_engine_fa, "pocket")
        self.assertEqual(
            Config({"voice_engine_fa": "piper"}).voice_engine_fa, "piper")
        self.assertEqual(
            Config({"voice_engine_fa": "bogus"}).voice_engine_fa, "pocket")
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config({"owner_ids": [OWNER]},
                         path=Path(tmp) / "local.json")
            self.assertEqual(cfg.set_voice_engine_fa("Piper"), "piper")
            self.assertEqual(Config.load(cfg.path).voice_engine_fa, "piper")
            with self.assertRaises(ValueError):
                cfg.set_voice_engine_fa("espeak")

    def test_post_single_channel_and_channels_command(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        self.store.record_channel_post(
            {"message_id": 5, "date": 1700000000, "text": "x",
             "chat": {"id": -100555, "type": "channel",
                      "title": "Shop Channel"}})
        counters = listener.process_updates([
            update(1, text="/channels"),
            update(2, text="/post hello channel"),
        ])
        self.assertEqual(counters["commands"], 2)
        self.assertEqual(counters["queued"], 0)
        sends = [c for c in client.calls if c[0] == "sendMessage"]
        self.assertIn("Shop Channel", sends[0][2])
        self.assertEqual(sends[1][1], -100555)
        self.assertEqual(sends[1][2], "hello channel")
        self.assertIn("Posted to «Shop Channel»", sends[2][2])
        self.assertIn("message 999", sends[2][2])

    def test_post_multiple_channels_requires_id(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        for cid, title in ((-1001, "One"), (-1002, "Two")):
            self.store.record_channel_post(
                {"message_id": 1, "date": 1700000000,
                 "chat": {"id": cid, "type": "channel", "title": title}})
        listener.process_updates([update(1, text="/post ambiguous")])
        sends = [c for c in client.calls if c[0] == "sendMessage"]
        # Only the refusal reply to owner; nothing posted to a channel.
        self.assertEqual(len(sends), 1)
        self.assertIn("Several channels", sends[0][2])
        listener.process_updates([update(2, text="/post -1002 chosen")])
        sends = [c for c in client.calls if c[0] == "sendMessage"]
        self.assertTrue(any(c[1] == -1002 and c[2] == "chosen"
                            for c in sends))

    def test_post_non_owner_not_instant(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        counters = listener.process_updates([
            update(1, chat_id=STRANGER, from_id=STRANGER,
                   text="/post spam")])
        self.assertEqual(counters["commands"], 0)

    def test_inline_query_owner_and_stranger(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        counters = listener.process_updates([
            {"update_id": 1, "inline_query": {
                "id": "q1", "from": {"id": OWNER}, "query": "weather"}},
            {"update_id": 2, "inline_query": {
                "id": "q2", "from": {"id": STRANGER}, "query": "hi"}},
            {"update_id": 1, "inline_query": {
                "id": "q1", "from": {"id": OWNER}, "query": "weather"}},
        ])
        self.assertEqual(counters["inline_queries"], 2)
        self.assertEqual(counters["duplicates"], 1)
        self.assertEqual(counters["queued"], 0)
        answers = [c for c in client.calls if c[0] == "answerInlineQuery"]
        self.assertEqual(len(answers), 2)
        owner_results = answers[0][2]
        self.assertEqual(owner_results[0]["title"],
                         "Ask Pishi: weather")
        self.assertEqual(
            owner_results[0]["input_message_content"]["rich_message"]
            ["markdown"],
            "Pishi, weather")
        self.assertEqual(answers[1][2], [])
        self.assertIn("Private bot", answers[1][3])

    def test_poll_requests_inline_query_updates(self):
        client = FakeClient(batches=[[]])
        listener, cfg = self.make_listener(client)
        listener.poll_once()
        self.assertIn("inline_query", client.last_allowed_updates)


class TestSecondOwnerAndEnglishSystemText(TempStoreMixin, unittest.TestCase):
    OWNER2 = 333

    def cfg2(self):
        return make_cfg(owner_ids=[OWNER, self.OWNER2],
                        bot_name_keywords=["Pishi", "پیشی"])

    def listener2(self, client):
        cfg = self.cfg2()
        return Listener(client, self.store, lambda: cfg)

    def test_second_owner_private_group_and_callback(self):
        cfg = self.cfg2()
        rec = normalize_update(update(1, chat_id=self.OWNER2,
                                      from_id=self.OWNER2))
        self.assertEqual(relevance(rec, cfg), ("queue", "owner_private"))
        rec = normalize_update(update(2, chat_id=GROUP, chat_type="group",
                                      from_id=self.OWNER2, text="Pishi hi"))
        self.assertEqual(relevance(rec, cfg), ("queue", "group_keyword"))
        rec = normalize_update(update(3, chat_id=-100123, chat_type="group",
                                      from_id=self.OWNER2, text="پیشی سلام"))
        self.assertEqual(relevance(rec, cfg), ("queue", "group_discovery"))

    def test_second_owner_instant_start_help_and_inline(self):
        client = FakeClient()
        listener = self.listener2(client)
        listener.process_updates([
            update(1, chat_id=self.OWNER2, from_id=self.OWNER2, text="/start"),
            update(2, chat_id=self.OWNER2, from_id=self.OWNER2, text="/help"),
            {"update_id": 3, "inline_query": {
                "id": "q1", "from": {"id": self.OWNER2}, "query": "weather"}},
        ])
        sent = [c for c in client.calls if c[0] == "sendMessage"]
        self.assertEqual(sent[0][2], OWNER_WELCOME_TEXT)
        self.assertIn("full owner access", sent[0][2])
        self.assertTrue(any("\u0600" <= ch <= "\u06ff" for ch in sent[0][2]))
        # /start is a greeting only; the command list lives in /help.
        self.assertNotIn("Commands:", sent[0][2])
        self.assertNotIn("/help", sent[0][2])
        self.assertNotIn("/post", sent[0][2])
        self.assertIn("/help", sent[1][2])
        answers = [c for c in client.calls if c[0] == "answerInlineQuery"]
        self.assertIn("Ask Pishi", answers[0][2][0]["title"])
        self.assertEqual(self.store.summary()["counts"], {})

    def test_stranger_start_notice_always_in_own_language(self):
        client = FakeClient()
        listener = self.listener2(client)
        listener.process_updates([
            update(1, chat_id=STRANGER, from_id=STRANGER, text="/start"),
            update(2, chat_id=STRANGER, from_id=STRANGER, text="/start"),
        ])
        notices = [c[2] for c in client.calls if c[0] == "sendMessage"]
        self.assertEqual(len(notices), 2)  # /start always explained
        for notice in notices:
            self.assertEqual(notice, contact_text("request", "en"))
            self.assertIn("private assistant", notice)
            self.assertNotIn("Commands:", notice)

    def test_approved_start_in_own_language(self):
        client = FakeClient()
        cfg = make_cfg(owner_ids=[OWNER], approved_contact_ids=[STRANGER])
        listener = Listener(client, self.store, lambda: cfg)
        listener.process_updates([
            update(1, chat_id=STRANGER, from_id=STRANGER, text="/start")])
        sent = [c[2] for c in client.calls if c[0] == "sendMessage"]
        self.assertEqual(sent, [contact_text("approved", "en")])

    def test_contact_texts_localized(self):
        for kind in ("request", "reminder", "approved", "declined"):
            text = contact_text(kind, "en")
            self.assertFalse(any("\u0600" <= ch <= "\u06ff" for ch in text))
            self.assertGreater(len(text), 50)
            self.assertNotIn("Commands:", text)
            self.assertNotIn("/help", text)
            for lang in ("fa", "ar", "ru", "tr", "es", "de", "zh"):
                self.assertNotEqual(contact_text(kind, lang), text)
            # Unknown language falls back to English.
            self.assertEqual(contact_text(kind, "xx"), text)

    def test_add_owner_and_remove_contact(self):
        cfg_path = Path(self.tmp.name) / "local.json"
        cfg_path.write_text(json.dumps(
            {"owner_ids": [OWNER], "state_dir": str(self.state_dir)}),
            encoding="utf-8")
        cfg = Config.load(cfg_path)
        self.assertEqual(cfg.add_owner(self.OWNER2), [OWNER, self.OWNER2])
        self.assertEqual(Config.load(cfg_path).owner_ids,
                         [OWNER, self.OWNER2])
        self.store.update_contact(self.OWNER2, status="pending",
                                  pending_update_ids=[42])
        removed = self.store.remove_contact(self.OWNER2)
        self.assertTrue(removed["removed"])
        self.assertEqual(removed["pending_update_ids"], [42])
        self.assertIsNone(self.store.get_contact(self.OWNER2))


def _fake_voice_runner(argv, inp):
    """Pretend tts/pocket + ffmpeg succeeded, creating the output file."""
    import subprocess as _sp
    if any("gemini_tts" in a for a in argv):
        Path(argv[argv.index("--out") + 1]).write_bytes(b"ogg")
    elif "piper_tts" in argv:
        # piper: python -m piper_tts -m model.onnx -f out.wav -- text
        Path(argv[argv.index("-f") + 1]).write_bytes(b"wav")
    elif any("tts_onnx" in a for a in argv):
        # pocket: python tts_onnx.py <text> <voice.wav> <out.wav> --seed 42
        Path(argv[-3]).write_bytes(b"wav")
    elif "tts" in argv[0]:
        Path(argv[argv.index("--output") + 1]).write_bytes(b"mp3")
    else:  # ffmpeg ... in.mp3/in.wav ... out.ogg
        Path(argv[-1]).write_bytes(b"ogg")
    return _sp.CompletedProcess(argv, 0, stdout="", stderr="")


class TestInlineFirstAndChosen(TempStoreMixin, unittest.TestCase):
    def make_listener(self, client):
        cfg = make_cfg(); cfg.state_dir = self.state_dir
        return Listener(client, self.store, lambda: cfg), cfg

    def test_inline_answered_before_slow_instant_command(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        counters = listener.process_updates([
            update(1, chat_id=OWNER, from_id=OWNER, text="/status"),
            {"update_id": 2, "inline_query": {
                "id": "q1", "from": {"id": OWNER},
                "query": "از کجا میتونم فیلم قلب رقه رو ببینم"}},
        ])
        kinds = [c[0] for c in client.calls]
        self.assertLess(kinds.index("answerInlineQuery"),
                        kinds.index("sendMessage"))
        self.assertEqual(counters["inline_queries"], 1)
        self.assertEqual(counters["commands"], 1)
        # Offset advanced past both, in order, nothing lost.
        self.assertEqual(self.store.offset(), 3)

    def test_inline_long_query_title_truncated_and_empty_query(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        listener.process_updates([
            {"update_id": 1, "inline_query": {
                "id": "q1", "from": {"id": OWNER},
                "query": "فیلم " * 60}},
            {"update_id": 2, "inline_query": {
                "id": "q2", "from": {"id": OWNER}, "query": ""}},
        ])
        answers = [c for c in client.calls if c[0] == "answerInlineQuery"]
        self.assertEqual(len(answers), 2)
        self.assertLessEqual(len(answers[0][2][0]["title"]), 80)
        self.assertTrue(answers[0][2][0]["title"].endswith("…"))
        self.assertEqual(answers[1][2][0]["title"], "Ask Pishi")
        self.assertEqual(
            answers[1][2][0]["input_message_content"]["rich_message"]
            ["markdown"],
            "Pishi, hello")

    def test_inline_non_owner_button_and_chosen_result(self):
        client = FakeClient(batches=[[]])
        listener, cfg = self.make_listener(client)
        counters = listener.process_updates([
            {"update_id": 1, "inline_query": {
                "id": "q1", "from": {"id": STRANGER}, "query": "hi"}},
            {"update_id": 2, "chosen_inline_result": {
                "result_id": "ask-pishi", "from": {"id": OWNER},
                "query": "weather"}},
            {"update_id": 2, "chosen_inline_result": {
                "result_id": "ask-pishi", "from": {"id": OWNER},
                "query": "weather"}},
        ])
        answers = [c for c in client.calls if c[0] == "answerInlineQuery"]
        self.assertEqual(answers[0][2], [])
        self.assertEqual(answers[0][4]["button"],
                         {"text": "Private bot — message Pishi",
                          "start_parameter": "start"})
        self.assertNotIn("switch_pm_text", answers[0][4])
        self.assertEqual(counters["chosen_inline_results"], 1)
        self.assertEqual(counters["duplicates"], 1)
        self.assertEqual(counters["queued"], 0)
        listener.poll_once()
        self.assertIn("chosen_inline_result",
                      client.last_allowed_updates)

    def test_inline_redelivery_answered_once_across_batches(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        batch = [{"update_id": 7, "inline_query": {
            "id": "q1", "from": {"id": OWNER}, "query": "weather"}}]
        listener.process_updates(batch)
        counters = listener.process_updates(batch)
        answers = [c for c in client.calls if c[0] == "answerInlineQuery"]
        self.assertEqual(len(answers), 1)
        self.assertEqual(counters["duplicates"], 1)


def chosen(uid, *, from_id=OWNER, query="weather in Amol",
           inline_message_id="im-1", result_id="ask-pishi"):
    result = {"result_id": result_id, "from": {"id": from_id},
              "query": query}
    if inline_message_id is not None:
        result["inline_message_id"] = inline_message_id
    return {"update_id": uid, "chosen_inline_result": result}


class TestInlineAnswers(TempStoreMixin, unittest.TestCase):
    """Inline answers by editing, without bot group membership."""

    def make_listener(self, client):
        cfg = make_cfg(bot_name_keywords=["Pishi", "پیشی"])
        cfg.state_dir = self.state_dir
        return Listener(client, self.store, lambda: cfg), cfg

    def test_owner_chosen_queues_inline_question(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        counters = listener.process_updates([chosen(1), chosen(1)])
        self.assertEqual(counters["queued"], 1)
        self.assertEqual(counters["chosen_inline_results"], 1)
        self.assertEqual(counters["duplicates"], 1)
        record = self.store.get_record(1)
        self.assertEqual(record["kind"], "inline_question")
        self.assertEqual(record["reason"], "inline_question")
        self.assertEqual(record["query"], "weather in Amol")
        self.assertEqual(record["text"], "weather in Amol")
        self.assertEqual(record["inline_message_id"], "im-1")
        self.assertEqual(record["result_id"], "ask-pishi")
        self.assertIsNone(record["chat_id"])
        self.assertTrue(record["is_owner"])

    def test_non_owner_empty_and_uneditable_chosen_dropped(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        counters = listener.process_updates([
            chosen(1, from_id=STRANGER),
            chosen(2, query="   "),
            chosen(3, inline_message_id=None),
            chosen(4, from_id=STRANGER, query=""),
        ])
        self.assertEqual(counters["queued"], 0)
        self.assertEqual(counters["chosen_inline_results"], 4)
        self.assertEqual(counters["dropped"], 4)
        reasons = self.store.summary()["dropped_reasons"]
        self.assertEqual(reasons["chosen_inline_not_owner"], 2)
        self.assertEqual(reasons["chosen_inline_empty_query"], 1)
        self.assertEqual(reasons["chosen_inline_no_message_id"], 1)
        self.assertEqual(self.store.summary()["counts"], {})

    def test_inline_result_has_keyboard_and_description(self):
        # The inline keyboard is what makes Telegram attach an
        # inline_message_id to the chosen result (Bot API docs).
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        listener.process_updates([{"update_id": 1, "inline_query": {
            "id": "q1", "from": {"id": OWNER}, "query": "weather"}}])
        result = [c for c in client.calls
                  if c[0] == "answerInlineQuery"][0][2][0]
        self.assertEqual(
            result["description"],
            "Pishi answers by editing this message — works in any chat")
        button = result["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["callback_data"], "pishi-inline-wait")

    def test_wait_button_click_acknowledged_not_queued(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        counters = listener.process_updates([{
            "update_id": 1, "callback_query": {
                "id": "cb9", "from": {"id": STRANGER},
                "inline_message_id": "im-1", "data": "pishi-inline-wait"}}])
        self.assertEqual(counters["queued"], 0)
        self.assertEqual(counters["dropped"], 1)
        answers = [c for c in client.calls
                   if c[0] == "answerCallbackQuery"]
        self.assertEqual(answers[0][1], "cb9")
        self.assertIn("thinking", answers[0][2])

    def claim_one(self):
        claimed = self.store.claim(limit=10)
        return claimed["claim_token"], claimed["records"]

    def test_reply_edits_inline_message_and_marks_handled(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        listener.process_updates([chosen(1)])
        token, records = self.claim_one()
        log_path = Path(self.tmp.name) / "conversation.md"
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=token,
            text="Sunny, 12 degrees.", client=client, log_path=log_path)
        self.assertTrue(result["ok"])
        self.assertTrue(result["edited"])
        edits = [c for c in client.calls if c[0] == "editMessageText"]
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0][1], "im-1")          # inline_message_id
        self.assertIsNone(edits[0][2])                  # no chat_id
        self.assertEqual(
            edits[0][4],
            "Assistant, weather in Amol\n\n🐱 Sunny, 12 degrees.")
        self.assertEqual(edits[0][6], [])               # button removed
        self.assertEqual([c for c in client.calls
                          if c[0] == "sendMessage"], [])
        self.assertEqual(self.store.status_of(1), "handled")
        self.assertIn("Sunny", log_path.read_text(encoding="utf-8"))

    def test_edit_failure_not_handled_no_fallback(self):
        client = FakeClient()
        client.edit_error = tg.TelegramError(
            "Telegram API error 400: message to edit not found",
            error_code=400, description="message to edit not found")
        listener, cfg = self.make_listener(client)
        listener.process_updates([chosen(1)])
        token, records = self.claim_one()
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=token, text="answer",
            client=client, log_path=Path(self.tmp.name) / "c.md")
        self.assertFalse(result["ok"])
        self.assertFalse(result["edited"])
        self.assertNotEqual(self.store.status_of(1), "handled")
        info = self.store.status_info(1)
        self.assertIn("inline edit failed", info["last_error"])
        # No private-chat fallback send.
        self.assertEqual([c for c in client.calls
                          if c[0] == "sendMessage"], [])

    def test_edit_429_hard_stop_leaves_claim(self):
        client = FakeClient()
        client.edit_error = tg.RateLimitError(30)
        listener, cfg = self.make_listener(client)
        listener.process_updates([chosen(1)])
        token, records = self.claim_one()
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=token, text="answer",
            client=client, log_path=Path(self.tmp.name) / "c.md")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "rate_limited")
        self.assertEqual(result["retry_after"], 30)
        self.assertEqual(self.store.status_of(1), "claimed")

    def test_recent_same_query_flag_and_duplicate_suppression(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        # Same question visible in the allowlisted group, then chosen.
        listener.process_updates([
            update(1, chat_id=GROUP, chat_type="supergroup",
                   from_id=OWNER, text="Pishi, weather in Amol"),
            chosen(2),
        ])
        record = self.store.get_record(2)
        # Still pending: not proof of an answer, must not suppress.
        self.assertIsNone(self.store.recent_same_query(
            record, owner_ids=cfg.owner_ids, group_ids=cfg.group_ids))
        token, records = self.claim_one()
        # Group copy successfully answered -> now it suppresses.
        self.assertTrue(self.store.mark_handled(1, token)["ok"])
        duplicate = self.store.recent_same_query(
            record, owner_ids=cfg.owner_ids, group_ids=cfg.group_ids)
        self.assertIsNotNone(duplicate)
        self.assertEqual(duplicate["update_id"], 1)
        self.assertEqual(duplicate["_status"]["status"], "handled")
        result = worker.do_reply(
            self.store, cfg, update_id=2, token=token, text="Sunny.",
            client=client, log_path=Path(self.tmp.name) / "c.md")
        self.assertTrue(result["ok"])
        self.assertTrue(result["duplicate_suppressed"])
        self.assertFalse(result["edited"])
        self.assertEqual([c for c in client.calls
                          if c[0] == "editMessageText"], [])
        self.assertEqual(self.store.status_of(2), "handled")

    def test_recent_same_query_only_matches_handled(self):
        # Incident 2026-12-27: a pending group copy whose reply later
        # 403'd suppressed the inline edit, leaving no answer anywhere.
        for status in ("pending", "claimed", "failed", "cancelled",
                       "handled"):
            with self.subTest(status=status), \
                    tempfile.TemporaryDirectory() as td:
                store = QueueStore(Path(td) / "state")
                cfg = make_cfg(bot_name_keywords=["Pishi", "پیشی"])
                cfg.state_dir = Path(td) / "state"
                listener = Listener(FakeClient(), store, lambda: cfg)
                listener.process_updates([
                    update(1, chat_id=GROUP, chat_type="supergroup",
                           from_id=OWNER, text="Pishi, weather in Amol"),
                    chosen(2),
                ])
                if status != "pending":
                    if status == "cancelled":
                        store.cancel_record(1, "test")
                    else:
                        token = store.claim(limit=1)["claim_token"]
                        if status == "failed":
                            store.mark_failed(1, token, "403 not a member",
                                              max_attempts=1)
                        elif status == "handled":
                            store.mark_handled(1, token)
                self.assertEqual(store.status_of(1), status)
                duplicate = store.recent_same_query(
                    store.get_record(2), owner_ids=cfg.owner_ids,
                    group_ids=cfg.group_ids)
                if status == "handled":
                    self.assertIsNotNone(duplicate)
                    self.assertEqual(duplicate["update_id"], 1)
                else:
                    self.assertIsNone(duplicate)

    def test_inline_reply_edits_when_duplicate_pending(self):
        # Regression: group copy pending with a 403 last_error (bot left
        # the group) must not suppress the inline edit.
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        listener.process_updates([
            update(1, chat_id=GROUP, chat_type="supergroup",
                   from_id=OWNER, text="Pishi, weather in Amol"),
            chosen(2),
        ])
        token, records = self.claim_one()
        failed = self.store.mark_failed(
            1, token, "403 bot is not a member of the supergroup chat",
            max_attempts=cfg.max_attempts)
        self.assertEqual(failed["status"], "pending")
        result = worker.do_reply(
            self.store, cfg, update_id=2, token=token, text="Sunny.",
            client=client, log_path=Path(self.tmp.name) / "c.md")
        self.assertTrue(result["ok"])
        self.assertTrue(result["edited"])
        self.assertNotIn("duplicate_suppressed", result)
        self.assertEqual(
            len([c for c in client.calls if c[0] == "editMessageText"]), 1)
        self.assertEqual(self.store.status_of(2), "handled")

    def test_cancel_record_tombstones_stuck_record(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        listener.process_updates([
            update(1, chat_id=GROUP, chat_type="supergroup",
                   from_id=OWNER, text="Pishi, weather in Amol"),
            chosen(2),
        ])
        result = self.store.cancel_record(1, "403; answered via inline")
        self.assertTrue(result["ok"])
        self.assertEqual(result["previous_status"], "pending")
        self.assertEqual(self.store.status_of(1), "cancelled")
        info = self.store.status_info(1)
        self.assertTrue(info["tombstone"])
        self.assertEqual(info["cancel_reason"], "403; answered via inline")
        # Idempotent; handled and unknown records are refused.
        self.assertTrue(self.store.cancel_record(1)["already_cancelled"])
        token, records = self.claim_one()
        self.assertEqual([r["update_id"] for r in records], [2])
        self.store.mark_handled(2, token)
        self.assertFalse(self.store.cancel_record(2)["ok"])
        self.assertFalse(self.store.cancel_record(999)["ok"])
        self.assertEqual(
            self.store.summary()["counts"],
            {"cancelled": 1, "handled": 1})

    def test_recent_same_query_ignores_old_and_unlisted(self):
        client = FakeClient()
        listener, cfg = self.make_listener(client)
        listener.process_updates([
            update(1, chat_id=-100123, chat_type="supergroup",
                   from_id=OWNER, text="Pishi, weather in Amol"),
            chosen(2),
        ])
        record = self.store.get_record(2)
        # Unlisted group copy does not suppress the edit.
        self.assertIsNone(self.store.recent_same_query(
            record, owner_ids=cfg.owner_ids, group_ids=cfg.group_ids))
        # Nor does a copy outside the 3-minute window.
        stale = dict(record)
        stale["received_at"] = record["received_at"] + 1000
        self.assertIsNone(self.store.recent_same_query(
            stale, owner_ids=cfg.owner_ids,
            group_ids=[GROUP, -100123]))

    def test_tg_edit_message_payloads(self):
        sent = []

        def transport(method, payload, files):
            sent.append((method, payload))
            return True

        client = tg.TelegramClient(transport=transport)
        client.edit_message_text("hi", inline_message_id="im-9",
                                 buttons=[])
        self.assertEqual(sent[-1][0], "editMessageText")
        self.assertEqual(sent[-1][1]["inline_message_id"], "im-9")
        self.assertNotIn("chat_id", sent[-1][1])
        self.assertEqual(sent[-1][1]["reply_markup"],
                         {"inline_keyboard": []})
        client.edit_message_text("hi", chat_id=OWNER, message_id=5,
                                 parse_mode="HTML")
        self.assertEqual(sent[-1][1]["chat_id"], OWNER)
        self.assertEqual(sent[-1][1]["message_id"], 5)
        self.assertNotIn("reply_markup", sent[-1][1])
        with self.assertRaises(ValueError):
            client.edit_message_text("hi")  # no addressing
        with self.assertRaises(ValueError):
            client.edit_message_text("hi", inline_message_id="x",
                                     chat_id=OWNER, message_id=5)
        with self.assertRaises(ValueError):
            client.edit_message_text("x" * 32769, inline_message_id="x")
        with self.assertRaises(ValueError):
            client.edit_message_text("x" * 4097, inline_message_id="x",
                                     rich=False)
        with self.assertRaises(ValueError):
            client.edit_message_text("", inline_message_id="x")

    def test_tg_set_inline_feedback_payload(self):
        sent = []

        def transport(method, payload, files):
            sent.append((method, payload))
            return True

        client = tg.TelegramClient(transport=transport)
        self.assertTrue(client.set_inline_feedback(1))
        self.assertEqual(sent[-1], ("setMySettings", {
            "inline_feedback_share_denominator": 1}))
        with self.assertRaises(ValueError):
            client.set_inline_feedback(2)


class TestLunaAdditions(TempStoreMixin, unittest.TestCase):
    """Menu/quick actions/chat access/reminders/drafts/buttons/backlog.

    Adapted from Yebe Khe/Luna's bridge additions; callback prefix is
    pishi: and menu callbacks are owner-private only.
    """

    def cfg_file(self, **overrides):
        data = {"owner_ids": [OWNER], "group_ids": [GROUP],
                "bot_username": "assistant_bot", "bot_id": BOT_ID,
                "bot_name_keywords": ["Muse"],
                "state_dir": str(self.state_dir)}
        data.update(overrides)
        path = Path(self.tmp.name) / "local.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return Config.load(path)

    def listener(self, client, cfg):
        return Listener(client, self.store, lambda: cfg)

    def test_menu_callback_owner_private_only(self):
        client = FakeClient()
        cfg = self.cfg_file()
        listener = self.listener(client, cfg)
        counters = listener.process_updates([
            callback_update(1, data="pishi:ui:main"),
            callback_update(2, chat_id=STRANGER, from_id=STRANGER,
                            data="pishi:ui:main"),
            callback_update(3, chat_id=GROUP, chat_type="supergroup",
                            data="pishi:ui:main"),
        ])
        self.assertEqual(counters["commands"], 3)
        edits = [c for c in client.calls if c[0] == "editMessageText"]
        self.assertEqual(len(edits), 1)  # only the owner-private click
        self.assertEqual(edits[0][2], OWNER)
        datas = [b["callback_data"] for row in edits[0][6] for b in row]
        self.assertTrue(all(d.startswith("pishi:") for d in datas))
        self.assertEqual(self.store.list_by_status("pending"), [])

    def test_quick_action_queues_owner_record_only(self):
        client = FakeClient()
        cfg = self.cfg_file()
        listener = self.listener(client, cfg)
        counters = listener.process_updates([
            callback_update(1, data="pishi:quick:weather"),
            callback_update(2, chat_id=STRANGER, from_id=STRANGER,
                            data="pishi:quick:weather"),
        ])
        self.assertEqual(counters["queued"], 1)
        self.assertEqual(counters["dropped"], 1)
        pending = self.store.list_by_status("pending")
        self.assertEqual(pending[0]["quick_action"], "weather")
        self.assertTrue(pending[0]["is_owner"])

    def test_chat_access_relevance_cap_and_expiry(self):
        client = FakeClient()
        cfg = self.cfg_file(
            chat_contact_ids=[STRANGER], approved_contact_ids=[STRANGER],
            chat_limits={str(STRANGER): {"daily_cap": 1}})
        listener = self.listener(client, cfg)
        rec = normalize_update(update(9, chat_id=STRANGER,
                                      from_id=STRANGER, text="hi"))
        self.assertEqual(relevance(rec, cfg), ("queue", "contact_chat"))
        counters = listener.process_updates([
            update(1, chat_id=STRANGER, from_id=STRANGER, text="one"),
            update(2, chat_id=STRANGER, from_id=STRANGER, text="two"),
        ])
        self.assertEqual(counters["queued"], 1)  # daily cap = 1
        self.assertEqual(counters["dropped"], 1)
        # Expiry: grant lapses, contact is removed and told once.
        cfg.set_chat_limit(STRANGER, daily_cap=50,
                           expires_at=time.time() - 1)
        counters = listener.process_updates([
            update(3, chat_id=STRANGER, from_id=STRANGER, text="three")])
        self.assertEqual(counters["dropped"], 1)
        self.assertNotIn(STRANGER, cfg.chat_contact_ids)

    def test_chat_access_grant_and_revoke_via_menu(self):
        client = FakeClient()
        cfg = self.cfg_file()
        listener = self.listener(client, cfg)
        listener.process_updates([
            update(1, chat_id=STRANGER, from_id=STRANGER, text="hello")])
        listener.process_updates([
            callback_update(2, data=f"pishi:access:toggle:{STRANGER}")])
        self.assertIn(STRANGER, cfg.chat_contact_ids)
        self.assertIn(STRANGER, cfg.approved_contact_ids)
        notices = [c for c in client.calls
                   if c[0] == "sendMessage" and c[1] == STRANGER]
        self.assertTrue(notices)  # grant notice to the contact
        listener.process_updates([
            callback_update(3, data=f"pishi:access:toggle:{STRANGER}")])
        self.assertNotIn(STRANGER, cfg.chat_contact_ids)

    def test_reminders_parse_persian_times(self):
        client = FakeClient()
        cfg = self.cfg_file()
        listener = self.listener(client, cfg)
        before = time.time()
        msg = listener._add_reminder("۱۰ دقیقه دیگه به علی زنگ بزن", OWNER)
        self.assertIn("ثبت شد", msg)
        items = listener._load_reminders()
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["due_at"], before + 600, delta=5)
        self.assertEqual(items[0]["chat_id"], OWNER)
        msg = listener._add_reminder("ساعت ۱۸:۳۰ دارو", OWNER)
        self.assertIn("ثبت شد", msg)
        self.assertEqual(len(listener._load_reminders()), 2)
        self.assertIn("نفهمیدم", listener._add_reminder("یه چیزی", OWNER))

    def test_decision_buttons_owner_only_and_callback_fields(self):
        record = normalize_update(callback_update(5, data="pishi:d5:yes"))
        self.assertEqual(record["decision_id"], "d5")
        self.assertEqual(record["decision_value"], "yes")
        client = FakeClient()
        cfg = self.cfg_file()
        self.store.ingest(1, normalize_update(update(1, text="choose")))
        claim = self.store.claim(limit=1)
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=claim["claim_token"],
            text="pick one", client=client,
            log_path=Path(self.tmp.name) / "c.md",
            buttons=[[{"text": "Yes", "callback_data": "pishi:d1:yes"}]])
        self.assertTrue(result["ok"])
        sent = [c for c in client.calls if c[0] == "sendMessage"]
        self.assertEqual(sent[0][6][0][0]["callback_data"], "pishi:d1:yes")
        # Buttons in a group reply are refused without sending.
        self.store.ingest(2, normalize_update(update(
            2, chat_id=GROUP, chat_type="supergroup", text="@assistant_bot hi")))
        claim = self.store.claim(limit=1)
        result = worker.do_reply(
            self.store, cfg, update_id=2, token=claim["claim_token"],
            text="pick", client=client,
            log_path=Path(self.tmp.name) / "c.md",
            buttons=[[{"text": "Yes", "callback_data": "pishi:d2:yes"}]])
        self.assertFalse(result["ok"])
        self.assertFalse(result["sent"])

    def test_reply_chat_must_match_triggering_chat(self):
        client = FakeClient()
        cfg = self.cfg_file()
        self.store.ingest(1, normalize_update(update(1, text="hi")))
        claim = self.store.claim(limit=1)
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=claim["claim_token"],
            chat_id=STRANGER, text="wrong chat", client=client,
            log_path=Path(self.tmp.name) / "c.md")
        self.assertFalse(result["ok"])
        self.assertEqual([c for c in client.calls
                          if c[0] == "sendMessage"], [])

    def test_backlog_drop_cancels_pending_and_drains(self):
        cfg = self.cfg_file()
        self.store.ingest(1, normalize_update(update(1, text="old")))
        client = FakeClient(batches=[[update(2, text="older")]])
        listener = self.listener(client, cfg)
        dropped = listener.drop_backlog()
        self.assertEqual(dropped, 2)
        self.assertEqual(self.store.status_of(1), "cancelled")
        self.assertEqual(self.store.list_by_status("pending"), [])

    def test_music_toggle_via_menu_edits_owner_chat(self):
        client = FakeClient()
        cfg = self.cfg_file()
        self.store.record_channel_post(
            {"message_id": 5, "date": 1700000000,
             "chat": {"id": -100555, "type": "channel", "title": "Music"}})
        listener = self.listener(client, cfg)
        listener.process_updates([
            callback_update(1, data="pishi:music:toggle:-100555")])
        self.assertEqual(cfg.music_channel_ids, [-100555])
        edits = [c for c in client.calls if c[0] == "editMessageText"]
        self.assertEqual(edits[0][2], OWNER)  # not the channel id
        listener.process_updates([
            callback_update(2, data="pishi:music:toggle:-100555")])
        self.assertEqual(cfg.music_channel_ids, [])

    def test_voice_toggle_persists_and_replies_with_voice(self):
        client = FakeClient()
        cfg = self.cfg_file()
        listener = self.listener(client, cfg)
        listener.process_updates([
            callback_update(1, data="pishi:ui:voice_toggle")])
        self.assertTrue(cfg.voice_reply)
        self.assertTrue(Config.load(cfg.path).voice_reply)
        self.store.ingest(2, normalize_update(update(2, text="hi")))
        claim = self.store.claim(limit=1)
        result = worker.do_reply(
            self.store, cfg, update_id=2, token=claim["claim_token"],
            text="hello there", client=client,
            log_path=Path(self.tmp.name) / "c.md",
            voice_runner=_fake_voice_runner)
        self.assertTrue(result["ok"])
        self.assertTrue(result["voice"]["ok"])

    def test_voice_engine_toggle_persists(self):
        client = FakeClient()
        cfg = self.cfg_file()
        self.assertEqual(cfg.voice_engine_fa, "pocket")
        listener = self.listener(client, cfg)
        listener.process_updates([
            callback_update(1, data="pishi:ui:voice_engine_toggle")])
        self.assertEqual(cfg.voice_engine_fa, "gemini")
        self.assertEqual(Config.load(cfg.path).voice_engine_fa, "gemini")
        # Cycle: pocket -> Gemini Kore -> Piper آفلاین سریع ->
        # pocket آفلاین -> Gemini Kore ...
        listener.process_updates([
            callback_update(2, data="pishi:ui:voice_engine_toggle")])
        self.assertEqual(cfg.voice_engine_fa, "piper")
        self.assertEqual(Config.load(cfg.path).voice_engine_fa, "piper")
        _, rows = listener._menu_screen("quick", cfg)
        labels = [b["text"] for row in rows for b in row]
        self.assertTrue(any("Piper آفلاین سریع" in t for t in labels))
        listener.process_updates([
            callback_update(3, data="pishi:ui:voice_engine_toggle")])
        self.assertEqual(cfg.voice_engine_fa, "pocket")
        _, rows = listener._menu_screen("quick", cfg)
        labels = [b["text"] for row in rows for b in row]
        self.assertTrue(any("pocket آفلاین" in t for t in labels))
        listener.process_updates([
            callback_update(4, data="pishi:ui:voice_engine_toggle")])
        self.assertEqual(cfg.voice_engine_fa, "gemini")
        _, rows = listener._menu_screen("quick", cfg)
        labels = [b["text"] for row in rows for b in row]
        self.assertTrue(any("Gemini Kore" in t for t in labels))

    def test_status_keeper_sends_draft_until_handled(self):
        client = FakeClient()
        self.store.ingest(1, normalize_update(update(1, text="hi")))
        keeper = StatusKeeper(client, self.store, max_seconds=3)
        keeper.start(OWNER, 1)
        deadline = time.time() + 2
        while time.time() < deadline and not client.calls:
            time.sleep(0.05)
        drafts = [c for c in client.calls if c[0] == "sendMessageDraft"]
        self.assertTrue(drafts)
        self.assertEqual(drafts[0][2], 1)  # draft_id = update_id

    def test_tg_draft_and_markup_payloads(self):
        sent = []

        def transport(method, payload, files):
            sent.append((method, payload))
            return True

        client = tg.TelegramClient(transport=transport)
        self.assertTrue(client.send_message_draft(OWNER, 42, "working"))
        self.assertEqual(sent[-1][0], "sendRichMessageDraft")
        self.assertEqual(sent[-1][1]["rich_message"]["markdown"],
                         "working")
        with self.assertRaises(ValueError):
            client.send_message_draft(OWNER, 0, "x")
        client.edit_message_reply_markup(OWNER, 7, [])
        self.assertEqual(sent[-1][0], "editMessageReplyMarkup")

    def test_public_dict_hides_owner_ids(self):
        cfg = self.cfg_file(chat_contact_ids=[STRANGER])
        public = cfg.public_dict()
        self.assertNotIn("owner_ids", public)
        self.assertEqual(public["owner_count"], 1)
        self.assertEqual(public["chat_contact_ids"], [STRANGER])


class TestUrlKeywordAndGuardian(unittest.TestCase):
    """2026-12-30 regressions: URL-only group message + guardian restart."""

    def group_rec(self, uid, text, from_id=OWNER, **extra):
        return normalize_update(update(
            uid, chat_id=GROUP, chat_type="supergroup",
            from_id=from_id, text=text, **extra))

    def test_url_only_group_message_not_addressed(self):
        cfg = make_cfg(bot_name_keywords=["Muse", "Pishi"])
        rec = self.group_rec(1, "https://muse.ai/peer/accept?pv=abc#x")
        self.assertEqual(relevance(rec, cfg),
                         ("drop", "group_not_addressed"))
        rec = self.group_rec(2, "muse.ai/peer/accept")
        self.assertEqual(relevance(rec, cfg),
                         ("drop", "group_not_addressed"))
        rec = self.group_rec(3, "www.muse.ai")
        self.assertEqual(relevance(rec, cfg),
                         ("drop", "group_not_addressed"))

    def test_keyword_plus_url_still_queued(self):
        cfg = make_cfg(bot_name_keywords=["Muse", "Pishi"])
        rec = self.group_rec(1, "Pishi https://muse.ai/peer/accept?pv=abc")
        self.assertEqual(relevance(rec, cfg), ("queue", "group_keyword"))
        rec = self.group_rec(2, "Muse, look https://example.com/x")
        self.assertEqual(relevance(rec, cfg), ("queue", "group_keyword"))

    def test_url_in_caption_not_addressed(self):
        cfg = make_cfg(bot_name_keywords=["Muse", "Pishi"])
        rec = self.group_rec(1, "", caption="https://muse.ai/peer/accept")
        self.assertEqual(relevance(rec, cfg),
                         ("drop", "group_not_addressed"))
        rec = self.group_rec(2, "", caption="Pishi https://muse.ai/x")
        self.assertEqual(relevance(rec, cfg), ("queue", "group_keyword"))

    def test_mention_inside_url_not_addressed(self):
        cfg = make_cfg(bot_name_keywords=["Muse", "Pishi"])
        rec = self.group_rec(
            1, f"https://example.com/@{cfg.bot_username}")
        self.assertEqual(relevance(rec, cfg),
                         ("drop", "group_not_addressed"))
        rec = self.group_rec(2, f"@{cfg.bot_username} hi")
        self.assertEqual(relevance(rec, cfg), ("queue", "group_mention"))

    def test_conversation_log_uses_actual_sender_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "conversation.md"
            record = {"update_id": 7, "text": "hello link",
                      "from_name": "Naku", "from_username": "someone",
                      "is_owner": False}
            self.assertTrue(worker.append_conversation_log(
                log, record, "reply", GROUP))
            text = log.read_text(encoding="utf-8")
            self.assertIn("**Naku:** hello link", text)
            record2 = {"update_id": 8, "text": "anon", "is_owner": False}
            worker.append_conversation_log(log, record2, "reply", GROUP)
            self.assertIn("**Unknown sender:** anon",
                          log.read_text(encoding="utf-8"))

    def decide(self, **kw):
        base = dict(pending_ids=[], stale_claimed_ids=[], reasons={},
                    heartbeat_age=1, meta={}, now=100000.0)
        base.update(kw)
        return hook_decision(**base)

    def test_stale_heartbeat_always_restart_first(self):
        for age in (91, 600, 5000):
            result = self.decide(heartbeat_age=age)
            self.assertEqual(result["decision"], "wake")
            self.assertEqual(result["reason"], "telegram_listener_stale")
            self.assertEqual(result["payload"]["action"],
                             "restart_listener_first")

    def test_fresh_heartbeat_no_stale_wake(self):
        for age in (0, 75, 90):
            self.assertEqual(
                self.decide(heartbeat_age=age)["decision"], "silent")

    def test_stale_heartbeat_rewakes_after_120s_not_600(self):
        meta = {"last_stale_wake": 100000.0 - 60}
        self.assertEqual(self.decide(heartbeat_age=300, meta=meta)
                         ["decision"], "silent")
        meta = {"last_stale_wake": 100000.0 - 121}
        result = self.decide(heartbeat_age=300, meta=meta)
        self.assertEqual(result["decision"], "wake")
        self.assertEqual(result["payload"]["action"],
                         "restart_listener_first")

    def test_pending_with_stale_heartbeat_carries_restart_action(self):
        meta = {"last_stale_wake": 100000.0 - 10}
        result = self.decide(pending_ids=[5],
                             reasons={5: "owner_private"},
                             heartbeat_age=300, meta=meta)
        self.assertEqual(result["reason"], "telegram_pending")
        self.assertEqual(result["payload"]["action"],
                         "restart_listener_first")

    def test_start_listener_dry_run_decisions(self):
        import os
        import shutil
        import subprocess
        if not shutil.which("pgrep"):
            self.skipTest("pgrep unavailable")
        script_src = BRIDGE_DIR / "start_listener.sh"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shutil.copy(script_src, base / "start_listener.sh")
            (base / "state").mkdir()
            env = dict(os.environ, TG_BRIDGE_DRY_RUN="1")
            # No listener, stale heartbeat -> would start.
            (base / "state" / "heartbeat.json").write_text(
                json.dumps({"ts": time.time() - 5000}))
            out = subprocess.run(
                ["bash", str(base / "start_listener.sh")],
                capture_output=True, text=True, env=env, timeout=30)
            self.assertIn("would start listener", out.stdout)
            # Fake listener process whose cmdline contains the path.
            fake = subprocess.Popen(
                ["bash", "-c", 'exec -a "$0" sleep 30',
                 str(base / "listener.py")])
            try:
                time.sleep(0.3)
                out = subprocess.run(
                    ["bash", str(base / "start_listener.sh")],
                    capture_output=True, text=True, env=env, timeout=30)
                self.assertIn("would restart stale listener", out.stdout)
                # Fresh heartbeat -> leave it alone.
                (base / "state" / "heartbeat.json").write_text(
                    json.dumps({"ts": time.time()}))
                out = subprocess.run(
                    ["bash", str(base / "start_listener.sh")],
                    capture_output=True, text=True, env=env, timeout=30)
                self.assertIn("already running", out.stdout)
            finally:
                fake.terminate()
                fake.wait(timeout=10)


class TestDeleteOwnMessage(TempStoreMixin, unittest.TestCase):
    def make_listener(self, client, **cfg_over):
        cfg = make_cfg(**cfg_over)
        cfg.state_dir = self.state_dir
        return Listener(client, self.store, lambda: cfg)

    def reply_update(self, uid, *, target_id=900, target_from=BOT_ID,
                     **kw):
        return update(uid, reply_to_message={
            "message_id": target_id,
            "from": {"id": target_from, "is_bot": target_from == BOT_ID}},
            **kw)

    def test_parse_delete_command(self):
        self.assertEqual(parse_delete_command("/delete"), (None, False, None, False))
        self.assertEqual(parse_delete_command("/delete 42"), (42, False, None, False))
        self.assertEqual(parse_delete_command("Delete"), (None, False, None, False))
        self.assertEqual(parse_delete_command("حذف"), (None, True, None, False))
        self.assertEqual(parse_delete_command("پاک کن"), (None, True, None, False))
        self.assertIsNone(parse_delete_command("delete this please"))
        self.assertIsNone(parse_delete_command("/delete abc"))
        self.assertIsNone(parse_delete_command("/delete@other_bot 1",
                                               "my_bot"))

    def test_owner_reply_delete_private_and_group(self):
        client = FakeClient()
        listener = self.make_listener(client)
        counters = listener.process_updates([
            self.reply_update(1, text="حذف"),
            self.reply_update(2, chat_id=GROUP, chat_type="supergroup",
                              text="/delete"),
        ])
        self.assertEqual(counters["commands"], 2)
        self.assertEqual(counters["queued"], 0)
        deletes = [c for c in client.calls if c[0] == "deleteMessage"]
        # target + owner's command message, in each chat
        self.assertEqual(deletes, [
            ("deleteMessage", OWNER, 900), ("deleteMessage", OWNER, 10),
            ("deleteMessage", GROUP, 900), ("deleteMessage", GROUP, 20)])
        sent = [c[2] for c in client.calls if c[0] == "sendMessage"]
        self.assertEqual(sent, ["حذف شد 🗑️", "Deleted 🗑️"])

    def test_delete_by_id_and_api_failure_honest(self):
        client = FakeClient()
        listener = self.make_listener(client)
        listener.process_updates([update(1, text="/delete 777")])
        self.assertIn(("deleteMessage", OWNER, 777), client.calls)
        client2 = FakeClient()
        client2.delete_error = tg.TelegramError(
            "Bad Request: message can't be deleted")
        listener2 = self.make_listener(client2)
        listener2.process_updates([update(2, text="/delete 778")])
        sent = [c[2] for c in client2.calls if c[0] == "sendMessage"]
        self.assertEqual(len(sent), 1)
        self.assertIn("Couldn't delete", sent[0])
        self.assertNotIn("Deleted 🗑️", sent)

    def test_non_owner_and_non_bot_target_never_delete(self):
        client = FakeClient()
        listener = self.make_listener(client)
        counters = listener.process_updates([
            self.reply_update(1, chat_id=GROUP, chat_type="supergroup",
                              from_id=STRANGER, text="delete"),
            self.reply_update(2, chat_id=GROUP, chat_type="supergroup",
                              from_id=STRANGER, text="/delete 900"),
            # owner replying to someone else's message: silent in group
            self.reply_update(3, chat_id=GROUP, chat_type="supergroup",
                              target_from=STRANGER, text="delete"),
            # owner in a non-allowlisted group: silent
            self.reply_update(4, chat_id=-100123, chat_type="supergroup",
                              text="delete"),
        ])
        self.assertEqual(counters["queued"], 0)
        self.assertEqual(
            [c for c in client.calls if c[0] == "deleteMessage"], [])
        self.assertEqual(
            [c for c in client.calls if c[0] == "sendMessage"], [])
        # private owner reply to non-bot: brief note, no delete
        listener.process_updates([
            self.reply_update(5, target_from=STRANGER, text="delete")])
        sent = [c[2] for c in client.calls if c[0] == "sendMessage"]
        self.assertEqual(sent, ["I can only delete my own messages."])

    def test_tg_client_delete_message(self):
        sent = []
        client = tg.TelegramClient(
            transport=lambda m, p, f: sent.append((m, p)) or True)
        self.assertTrue(client.delete_message(OWNER, 42))
        self.assertEqual(sent, [("deleteMessage", {
            "chat_id": OWNER, "message_id": 42})])
        with self.assertRaises(ValueError):
            client.delete_message(None, 42)


class TestBulkDeleteAndTracking(TempStoreMixin, unittest.TestCase):
    def make_listener(self, client):
        cfg = make_cfg()
        cfg.state_dir = self.state_dir
        return Listener(client, self.store, lambda: cfg)

    def test_parse_bulk_forms(self):
        self.assertEqual(parse_delete_command("delete your messages"),
                         (None, False, None, True))
        self.assertEqual(parse_delete_command("delete your last message"),
                         (None, False, 1, False))
        self.assertEqual(
            parse_delete_command("delete your last 5 messages"),
            (None, False, 5, False))
        self.assertEqual(parse_delete_command("delete all your messages"),
                         (None, False, None, True))
        self.assertEqual(parse_delete_command("پیام‌هات رو پاک کن"),
                         (None, True, None, True))
        self.assertEqual(parse_delete_command("آخرین پیامت رو حذف کن"),
                         (None, True, 1, False))
        self.assertEqual(parse_delete_command("۵ پیام آخرت رو پاک کن"),
                         (None, True, 5, False))
        self.assertIsNone(parse_delete_command("delete messages"))
        self.assertIsNone(parse_delete_command("delete your message please now ok"))

    def test_tracking_record_recent_forget(self):
        self.store.record_sent_messages(OWNER, [1, 2, 3])
        self.store.record_sent_messages(GROUP, [9])
        self.assertEqual(self.store.recent_sent_messages(OWNER, 2), [3, 2])
        self.store.forget_sent_messages(OWNER, [3])
        self.assertEqual(self.store.recent_sent_messages(OWNER, 10), [2, 1])
        self.assertEqual(self.store.recent_sent_messages(GROUP, 10), [9])

    def test_tracked_client_records_sends(self):
        from bridge_lib import TrackedClient
        client = TrackedClient(FakeClient(), self.store)
        client.send_message(OWNER, "hi")
        self.assertEqual(self.store.recent_sent_messages(OWNER, 10), [999])
        client.delete_message(OWNER, 999)
        self.assertEqual(self.store.recent_sent_messages(OWNER, 10), [])

    def test_bulk_delete_owner_and_non_owner(self):
        client = FakeClient()
        listener = self.make_listener(client)
        self.store.record_sent_messages(OWNER, [101, 102, 103])
        counters = listener.process_updates([
            update(1, text="delete your last 2 messages"),
            update(2, chat_id=GROUP, chat_type="supergroup",
                   from_id=STRANGER, text="delete your messages"),
        ])
        self.assertEqual(counters["queued"], 0)
        deletes = [c for c in client.calls if c[0] == "deleteMessage"]
        self.assertEqual(deletes, [("deleteMessage", OWNER, 103),
                                   ("deleteMessage", OWNER, 102),
                                   ("deleteMessage", OWNER, 10)])
        sent = [c[2] for c in client.calls if c[0] == "sendMessage"]
        self.assertEqual(sent, ["Deleted 2 of my messages 🗑️"])
        # Remaining tracked: 101 plus the confirmation (999).
        self.assertEqual(self.store.recent_sent_messages(OWNER, 10),
                         [999, 101])

    def test_bulk_delete_failures_counted_and_none_tracked(self):
        client = FakeClient()
        listener = self.make_listener(client)
        listener.process_updates([update(1, text="پیام‌هات رو پاک کن")])
        sent = [c[2] for c in client.calls if c[0] == "sendMessage"]
        self.assertIn("همه پیام‌هام", sent[0])
        self.assertIn("0", sent[0])
        self.store.record_sent_messages(OWNER, [201, 202])
        client.delete_error = tg.TelegramError("message can't be deleted")
        listener.process_updates(
            [update(2, text="delete your messages")])
        sent = [c[2] for c in client.calls if c[0] == "sendMessage"]
        self.assertIn("Deleted all my messages here: 0", sent[-1])
        # 201, 202 and the tracked earlier confirmation (999)
        self.assertIn("3 couldn't be deleted", sent[-1])


class TestDeleteSweep(TempStoreMixin, unittest.TestCase):
    def seed_group(self):
        for i, mid in enumerate([1000, 2000]):
            self.store.ingest(i + 1, {"update_id": i + 1, "chat_id": GROUP,
                                      "message_id": mid,
                                      "reply_to_message_id": 900 + i})

    def test_sweep_plain_member_windows(self):
        self.seed_group()
        self.store.record_sent_messages(GROUP, [5000])
        client = FakeClient(); client.member = {"status": "member"}
        result = delete_sweep(self.store, make_cfg(), client, GROUP,
                              is_group=True)
        self.assertTrue(result["ok"])
        deletes = [c[2] for c in client.calls if c[0] == "deleteMessage"]
        self.assertIn(1001, deletes)      # window after incoming
        self.assertIn(998, deletes)       # window -2
        self.assertIn(900, deletes)       # replied-to
        self.assertIn(5000, deletes)      # tracked
        self.assertEqual(result["deleted"], len(deletes))
        self.assertEqual(result["failed"], 0)

    def test_sweep_refuses_delete_admin(self):
        self.seed_group()
        for member in ({"status": "administrator",
                        "can_delete_messages": True},
                       {"status": "creator"}):
            client = FakeClient(); client.member = member
            result = delete_sweep(self.store, make_cfg(), client, GROUP,
                                  is_group=True)
            self.assertEqual(result["refused"], "delete_admin_right")
            self.assertEqual(
                [c for c in client.calls if c[0] == "deleteMessage"], [])

    def test_sweep_admin_without_delete_right_ok(self):
        self.seed_group()
        client = FakeClient()
        client.member = {"status": "administrator",
                         "can_delete_messages": False}
        result = delete_sweep(self.store, make_cfg(), client, GROUP,
                              is_group=True)
        self.assertTrue(result["ok"])

    def test_sweep_refuses_not_member(self):
        self.seed_group()
        for member in ({"status": "left"}, {"status": "kicked"}):
            client = FakeClient(); client.member = member
            result = delete_sweep(self.store, make_cfg(), client, GROUP,
                                  is_group=True)
            self.assertEqual(result["refused"], "not_member")
            self.assertEqual(
                [c for c in client.calls if c[0] == "deleteMessage"], [])
        client = FakeClient()
        client.member_error = tg.TelegramError("bot is not a member")
        result = delete_sweep(self.store, make_cfg(), client, GROUP,
                              is_group=True)
        self.assertEqual(result["refused"], "not_member")

    def test_sweep_cap_and_429_stop(self):
        self.seed_group()
        client = FakeClient(); client.member = {"status": "restricted"}
        result = delete_sweep(self.store, make_cfg(), client, GROUP,
                              is_group=True, cap=10)
        self.assertEqual(result["attempted"], 10)
        client2 = FakeClient(); client2.member = {"status": "member"}
        client2.delete_error = tg.RateLimitError(30)
        result = delete_sweep(self.store, make_cfg(), client2, GROUP,
                              is_group=True)
        self.assertEqual(result["refused"], "rate_limited")
        self.assertEqual(result["attempted"], 1)
        self.assertEqual(result["deleted"], 0)

    def test_delete_all_tracked_no_cap_listener(self):
        cfg = make_cfg(); cfg.state_dir = self.state_dir
        client = FakeClient()
        listener = Listener(client, self.store, lambda: cfg)
        self.store.record_sent_messages(GROUP, list(range(1000, 1120)))
        listener.process_updates([update(
            1, chat_id=GROUP, chat_type="supergroup",
            text="delete your messages")])
        deletes = [c for c in client.calls if c[0] == "deleteMessage"]
        self.assertEqual(len(deletes), 121)  # 120 tracked + command
        sent = [c[2] for c in client.calls if c[0] == "sendMessage"]
        self.assertIn("Deleted all my messages here: 120", sent[-1])
        # non-owner all-delete ignored
        client2 = FakeClient()
        listener2 = Listener(client2, self.store, lambda: cfg)
        self.store.record_sent_messages(GROUP, [777])
        listener2.process_updates([update(
            2, chat_id=GROUP, chat_type="supergroup", from_id=STRANGER,
            text="delete all your messages")])
        self.assertEqual(
            [c for c in client2.calls if c[0] == "deleteMessage"], [])


class TestMtprotoDisabledByDefault(unittest.TestCase):
    """Optional MTProto: disabled, no login, no secrets, no network."""

    def test_config_defaults_disabled(self):
        cfg = Config({})
        self.assertFalse(cfg.mtproto_enabled)
        self.assertEqual(cfg.mtproto_session_path, "state/mtproto.session")
        self.assertFalse(cfg.public_dict()["mtproto_enabled"])
        self.assertNotIn("api_hash", json.dumps(cfg.public_dict()))

    def test_status_safe_and_no_secret_leakage(self):
        import os
        from unittest import mock
        import mtproto_client
        env = {"TG_MTPROTO_API_ID": "123456",
               "TG_MTPROTO_API_HASH": "deadbeefsecret"}
        with mock.patch.dict(os.environ, env):
            st = mtproto_client.status({})
        self.assertFalse(st["mtproto_enabled"])
        self.assertTrue(st["api_credentials_in_env"])
        self.assertNotIn("deadbeefsecret", json.dumps(st))
        self.assertNotIn("123456", json.dumps(st))

    def test_all_actions_refuse_when_disabled(self):
        import io
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        import mtproto_client
        # Isolated empty config: live local.json may have MTProto enabled
        # by the owner, which must not change this disabled-path test.
        empty = Path(tempfile.mkdtemp()) / "empty.json"
        empty.write_text("{}", encoding="utf-8")
        for argv in (["connect"], ["whoami"], ["list-chats"],
                     ["read-history", "123"], ["send", "123", "hi"],
                     ["delete", "123", "1"]):
            argv = ["--config", str(empty)] + argv
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mtproto_client.main(argv)
            self.assertEqual(rc, 3, argv)
            self.assertIn("disabled", buf.getvalue())

    def test_enabled_without_credentials_or_library_refuses(self):
        import mtproto_client
        with self.assertRaises(mtproto_client.MtprotoNoCredentials):
            import os
            from unittest import mock
            with mock.patch.dict(os.environ, {}, clear=True):
                mtproto_client.credentials()

    def test_interactive_credentials_prompt_not_stored(self):
        import os
        from unittest import mock
        import mtproto_client
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("builtins.input", return_value="123456"), \
                mock.patch("mtproto_client.getpass.getpass",
                           return_value="deadbeefsecret"):
            self.assertEqual(
                mtproto_client.credentials(interactive=True),
                (123456, "deadbeefsecret"))
            # Prompted values are not written back to the environment.
            self.assertNotIn("TG_MTPROTO_API_HASH", os.environ)

    def test_listener_worker_do_not_import_mtproto(self):
        for name in ("listener.py", "worker.py"):
            src = (BRIDGE_DIR / name).read_text(encoding="utf-8")
            self.assertNotIn("mtproto_client", src, name)
            self.assertNotIn("telethon", src.lower(), name)


class GapBatch12Tests(unittest.TestCase):
    """Rich/RTL/splitter + polls/etc/reactions/album (2026-12-30)."""

    def _client(self, handler):
        calls = []
        def transport(method, payload, files):
            calls.append((method, payload))
            return handler(method, payload)
        return tg.TelegramClient(transport=transport), calls

    def test_fence_aware_splitter(self):
        text = "intro\n```python\n" + "x = 1\n" * 40 + "```\noutro"
        chunks = tg.chunk_text(text, limit=120)
        self.assertTrue(all(len(c) <= 120 for c in chunks))
        for c in chunks:
            self.assertEqual(c.count("```") % 2, 0, c)
        self.assertTrue(any(c.startswith("```python") for c in chunks[1:]))

    def test_rich_send_and_rtl(self):
        client, calls = self._client(
            lambda m, p: {"message_id": 7})
        out = client.send_message(1, "# سلام\n|a|b|", rich=True)
        self.assertEqual(out[0]["message_id"], 7)
        self.assertEqual(calls[0][0], "sendRichMessage")
        self.assertTrue(calls[0][1]["rich_message"]["is_rtl"])
        self.assertTrue(tg.is_rtl_text("سلام دنیا"))
        self.assertTrue(tg.apply_auto_rtl("سلام").startswith("\u200f"))
        self.assertTrue(tg.looks_rich("# title"))

    def test_rich_fallback_not_429(self):
        def handler(method, payload):
            if method == "sendRichMessage":
                raise tg.TelegramError("method not found", error_code=404)
            return {"message_id": 8}
        client, calls = self._client(handler)
        out = client.send_message(1, "# hi", rich=True)
        self.assertEqual(out[0]["message_id"], 8)
        self.assertEqual([c[0] for c in calls],
                         ["sendRichMessage", "sendMessage"])
        def handler429(method, payload):
            raise tg.RateLimitError(9)
        client2, calls2 = self._client(handler429)
        with self.assertRaises(tg.RateLimitError):
            client2.send_message(1, "# hi", rich=True)
        self.assertEqual(len(calls2), 1)  # no fallback send after 429

    def test_rich_is_default_everywhere(self):
        # the owner 2026-12-31: every text output is a Rich Message
        # (Bot API 10.5) — plain send, buttons, HTML, edits, guest.
        client, calls = self._client(lambda m, p: {"message_id": 7})
        client.send_message(1, "سلام")
        self.assertEqual(calls[-1][0], "sendRichMessage")
        self.assertEqual(calls[-1][1]["rich_message"]["markdown"], "سلام")
        self.assertTrue(calls[-1][1]["rich_message"]["is_rtl"])
        client.send_message(1, "pick", buttons=[[
            {"text": "Yes", "callback_data": "y"}]])
        self.assertEqual(calls[-1][0], "sendRichMessage")
        self.assertEqual(calls[-1][1]["reply_markup"]["inline_keyboard"]
                         [0][0]["text"], "Yes")
        client.send_message(1, "<b>hi</b>", parse_mode="HTML")
        self.assertEqual(calls[-1][1]["rich_message"]["html"], "<b>hi</b>")
        client.edit_message_text("جواب", inline_message_id="im-1",
                                 buttons=[])
        self.assertEqual(calls[-1][0], "editMessageText")
        self.assertEqual(calls[-1][1]["rich_message"]["markdown"], "جواب")
        self.assertNotIn("text", calls[-1][1])
        client.answer_guest_query("g1", "hello guest")
        content = calls[-1][1]["result"]["input_message_content"]
        self.assertEqual(content["rich_message"]["markdown"],
                         "hello guest")

    def test_rich_rejection_falls_back_plain_once(self):
        def handler(method, payload):
            if "rich_message" in str(payload) or \
                    method == "sendRichMessage":
                raise tg.TelegramError("rich unsupported", error_code=400)
            return {"message_id": 8}
        client, calls = self._client(handler)
        out = client.send_message(1, "hi", buttons=[[
            {"text": "Yes", "callback_data": "y"}]])
        self.assertEqual(out[0]["message_id"], 8)
        self.assertEqual([c[0] for c in calls],
                         ["sendRichMessage", "sendMessage"])
        client.edit_message_text("hi", chat_id=1, message_id=5)
        self.assertEqual(calls[-1][1]["text"], "hi")
        client.answer_guest_query("g1", "hi guest")
        content = calls[-1][1]["result"]["input_message_content"]
        self.assertEqual(content["message_text"], "hi guest")

    def test_poll_location_dice_contact_pin_copy_media_group(self):
        client, calls = self._client(lambda m, p: {"message_id": 3})
        client.send_poll(1, "Q?", ["a", "b"], quiz=True, correct_option_id=1)
        client.stop_poll(1, 3)
        client.send_location(1, 36.5, 52.6)
        client.send_venue(1, 36.5, 52.6, "T", "Addr")
        client.send_dice(1, "🎯")
        client.send_contact(1, "+98", "A")
        client.pin_message(1, 3); client.unpin_message(1, 3)
        client.copy_message(1, 2, 3)
        client.send_media_group(1, [{"type": "photo", "media": "f1"},
                                    {"type": "photo", "media": "f2"}],
                                caption="cap")
        methods = [c[0] for c in calls]
        self.assertEqual(methods, ["sendPoll", "stopPoll", "sendLocation",
            "sendVenue", "sendDice", "sendContact", "pinChatMessage",
            "unpinChatMessage", "copyMessage", "sendMediaGroup"])
        self.assertEqual(calls[0][1]["type"], "quiz")
        self.assertEqual(calls[-1][1]["media"][0]["caption"], "cap")
        with self.assertRaises(ValueError):
            client.send_poll(1, "Q", ["only"])
        with self.assertRaises(ValueError):
            client.send_media_group(1, [{"type": "photo", "media": "f"}])

    def test_album_coalesce_and_normalize(self):
        from bridge_lib import coalesce_album_updates
        def album(uid, mid):
            return {"update_id": uid, "message": {
                "message_id": mid, "media_group_id": "g1",
                "chat": {"id": OWNER, "type": "private"},
                "from": {"id": OWNER, "first_name": "T"},
                "photo": [{"file_id": f"f{mid}", "file_size": 10}]}}
        merged = coalesce_album_updates([album(1, 10), album(2, 11),
                                         update(3)])
        self.assertTrue(merged[1]["_album_merged"])
        record = normalize_update(merged[0])
        self.assertEqual(record["media_group_id"], "g1")
        self.assertEqual(len(record["album"]), 2)

    def test_reaction_and_poll_events_policy(self):
        from bridge_lib import (event_decision, normalize_poll_update,
                                normalize_reaction_update)
        cfg = make_cfg()
        rec = normalize_reaction_update({"update_id": 1, "message_reaction": {
            "chat": {"id": GROUP, "type": "supergroup"}, "message_id": 5,
            "user": {"id": STRANGER, "first_name": "S"},
            "old_reaction": [], "new_reaction": [
                {"type": "emoji", "emoji": "❤️"}]}})
        self.assertEqual(event_decision(rec, cfg),
                         ("drop", "reaction_group_non_owner"))
        rec["from_id"] = OWNER
        self.assertEqual(event_decision(rec, cfg), ("queue", "reaction"))
        self.assertIn("❤️", rec["text"])
        rec2 = normalize_reaction_update({"update_id": 2, "message_reaction": {
            "chat": {"id": -1, "type": "supergroup"}, "message_id": 5,
            "user": {"id": STRANGER}, "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "👍"}]}})
        self.assertEqual(event_decision(rec2, cfg)[0], "drop")
        vote = normalize_poll_update({"update_id": 3, "poll_answer": {
            "poll_id": "p1", "user": {"id": OWNER}, "option_ids": [1]}})
        self.assertEqual(event_decision(vote, cfg), ("queue", "poll_answer"))

    def test_config_toggles(self):
        cfg = make_cfg()
        self.assertTrue(cfg.rich_messages); self.assertTrue(cfg.auto_rtl)
        cfg2 = make_cfg(rich_messages=False, auto_rtl=False)
        self.assertFalse(cfg2.rich_messages); self.assertFalse(cfg2.auto_rtl)


class GapBatch34Tests(TempStoreMixin, unittest.TestCase):
    """Doctor/latency + video/transcribe/stream/export (2026-12-30)."""

    def test_doctor_and_latency(self):
        from bridge_lib import doctor_report
        cfg = make_cfg(state_dir=str(self.state_dir))
        self.store.write_heartbeat({"ts": time.time(), "pid": 1})
        self.store.record_latency("ack_reaction_ms", 10)
        self.store.record_latency("ack_reaction_ms", 30)
        report = doctor_report(cfg, self.store)
        names = {c["name"]: c for c in report["checks"]}
        self.assertTrue(names["owners"]["ok"])
        self.assertTrue(names["heartbeat"]["ok"])
        self.assertEqual(report["latency"]["ack_reaction_ms"]["count"], 2)
        bad = doctor_report(make_cfg(owner_ids=[],
                                     state_dir=str(self.state_dir)),
                            self.store, now=time.time() + 10000)
        self.assertFalse(bad["ok"])
        self.assertTrue(any(c["fix"] for c in bad["checks"]))

    def test_stream_chunks_and_reply(self):
        from bridge_lib import stream_chunks
        chunks = stream_chunks("line\n" * 500)
        self.assertLessEqual(len(chunks), 8)
        self.assertTrue(all(len(c) <= 4096 for c in chunks))
        cfg = make_cfg(state_dir=str(self.state_dir))
        rec = normalize_update(update(1)); rec["reason"] = "owner_private"
        rec["is_owner"] = True
        self.store.ingest(1, rec)
        claim = self.store.claim(1)
        client = FakeClient()
        out = worker.do_reply(
            self.store, cfg, update_id=1, token=claim["claim_token"],
            text="word " * 400, client=client, stream=True,
            sleep=lambda _: None,
            log_path=Path(self.tmp.name) / "c.md")
        self.assertTrue(out["ok"], out)
        self.assertTrue(any(c[0] == "editMessageText"
                            for c in client.calls))
        self.assertIn("reply_stream_ms", self.store.latency_stats())

    def test_export_button_and_callback(self):
        cfg = make_cfg(state_dir=str(self.state_dir))
        rec = normalize_update(update(2)); rec["reason"] = "owner_private"
        rec["is_owner"] = True
        self.store.ingest(2, rec)
        claim = self.store.claim(1)
        client = FakeClient()
        out = worker.do_reply(
            self.store, cfg, update_id=2, token=claim["claim_token"],
            text="long " * 400, client=client,
            log_path=Path(self.tmp.name) / "c.md")
        self.assertTrue(out.get("export_button"), out)
        self.assertIsNotNone(self.store.export_path(2))
        listener = Listener(FakeClient(), self.store, lambda: cfg)
        cb = {"update_id": 3, "callback_query": {
            "id": "cb1", "from": {"id": OWNER},
            "data": "pishi:export:2",
            "message": {"message_id": 9,
                        "chat": {"id": OWNER, "type": "private"}}}}
        listener.process_updates([cb])
        self.assertTrue(any(c[0] == "sendDocument"
                            for c in listener.client._client.calls))
        # stranger cannot export
        cb2 = {"update_id": 4, "callback_query": {
            "id": "cb2", "from": {"id": STRANGER},
            "data": "pishi:export:2",
            "message": {"message_id": 9,
                        "chat": {"id": STRANGER, "type": "private"}}}}
        listener.process_updates([cb2])
        docs = [c for c in listener.client._client.calls
                if c[0] == "sendDocument"]
        self.assertEqual(len(docs), 1)

    def test_video_frames_fake_runner_and_transcribe(self):
        from bridge_lib import extract_video_frames, transcribe_file
        src = Path(self.tmp.name) / "clip.mp4"; src.write_bytes(b"x")
        def runner(argv):
            out = Path(argv[-1].replace("%02d", "01"))
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"jpg")
            class P: returncode = 0; stderr = ""; stdout = ""
            return P()
        out = extract_video_frames(src, Path(self.tmp.name) / "f",
                                   count=2, runner=runner)
        self.assertTrue(out["ok"], out)
        self.assertFalse(extract_video_frames(
            Path(self.tmp.name) / "no.mp4", Path(self.tmp.name))["ok"])
        audio = Path(self.tmp.name) / "a.ogg"; audio.write_bytes(b"x")
        def trunner(argv):
            class P: returncode = 0; stderr = ""; stdout = "سلام"
            return P()
        got = transcribe_file(audio, command="fake {file} {language}",
                              runner=trunner)
        self.assertEqual(got["text"], "سلام")
        self.assertFalse(make_cfg().auto_transcribe)  # off by default

    def test_set_transcript(self):
        rec = normalize_update(update(5, text="", voice={
            "file_id": "v1", "duration": 3}))
        rec["reason"] = "owner_private"; rec["is_owner"] = True
        self.store.ingest(5, rec)
        self.assertTrue(self.store.set_transcript(5, "متن", "fake"))
        got = self.store.get_record(5)
        self.assertEqual(got["transcript"], "متن")
        self.assertFalse(got["needs_transcription"])

class GapBatch56Tests(TempStoreMixin, unittest.TestCase):
    """Batch5 owner commands + batch6 failure injection (2026-12-30)."""

    def _listener(self, cfg=None):
        cfg = cfg or make_cfg(state_dir=str(self.state_dir))
        client = FakeClient()
        return Listener(client, self.store, lambda: cfg), cfg

    def _sent(self, listener):
        return [c[2] for c in listener.client._client.calls
                if c[0] == "sendMessage"]

    def test_owner_commands_parse_and_nonowner_ignored(self):
        for cmd in ("/today", "/goals", "/search x", "/lock", "/quiz",
                    "/note hi", "/version", "/ping", "/language fa",
                    "/approvals"):
            self.assertIsNotNone(parse_owner_command(cmd), cmd)
        listener, cfg = self._listener()
        listener.process_updates([update(1, from_id=STRANGER,
                                         text="/lock")])
        from owner_commands import OwnerCommands
        self.assertFalse(OwnerCommands(self.state_dir, cfg).write_locked())

    def test_ping_version_language_lock_unlock(self):
        listener, cfg = self._listener()
        listener.process_updates([update(1, text="/ping"),
                                  update(2, text="/version"),
                                  update(3, text="/language fa"),
                                  update(4, text="/lock")])
        sent = self._sent(listener)
        self.assertTrue(any("Pong" in s or "پونگ" in s for s in sent))
        self.assertTrue(any("1.6.0" in s for s in sent))
        from owner_commands import OwnerCommands
        oc = OwnerCommands(self.state_dir, cfg)
        self.assertEqual(oc.language(), "fa")
        self.assertTrue(oc.write_locked())
        listener.process_updates([update(5, text="/unlock")])
        self.assertFalse(oc.write_locked())

    def test_lock_blocks_worker_reply_and_note(self):
        listener, cfg = self._listener()
        listener.process_updates([update(1, text="/lock"),
                                  update(2, text="/note secret")])
        from owner_commands import OwnerCommands
        self.assertEqual(OwnerCommands(self.state_dir, cfg).notes(), [])
        rec = normalize_update(update(3)); rec["reason"] = "owner_private"
        rec["is_owner"] = True
        self.store.ingest(3, rec); claim = self.store.claim(1)
        out = worker.do_reply(self.store, cfg, update_id=3,
                              token=claim["claim_token"], text="hi",
                              client=FakeClient(),
                              log_path=Path(self.tmp.name) / "c.md")
        self.assertFalse(out["ok"]); self.assertIn("write lock", out["error"])
        out = worker.do_reply(self.store, cfg, update_id=3,
                              token=claim["claim_token"], text="hi",
                              client=FakeClient(), override_lock=True,
                              log_path=Path(self.tmp.name) / "c.md")
        self.assertTrue(out["ok"], out)

    def test_note_search_goals_today_approvals(self):
        home = Path(self.tmp.name) / "home"
        (home / "workspace/goals/g1").mkdir(parents=True)
        (home / "workspace/goals/g1/GOAL.md").write_text("# Learn piano\n")
        (home / "MEMORY.md").write_text("Amol weather note\n")
        cfg = make_cfg(state_dir=str(self.state_dir),
                       search_paths=[str(home / "MEMORY.md")],
                       goals_dir=str(home / "workspace/goals"))
        listener, _ = self._listener(cfg)
        listener.process_updates([
            update(1, text="/note buy tea"), update(2, text="/note list"),
            update(3, text="/search Amol"), update(4, text="/goals"),
            update(5, text="/today"), update(6, text="/approvals")])
        sent = "\n".join(self._sent(listener))
        self.assertIn("buy tea", sent); self.assertIn("Amol weather", sent)
        self.assertIn("Learn piano", sent); self.assertIn("Today", sent)
        self.assertIn("read-only", sent.lower())
        self.assertIn("never approves", sent)

    def test_preview_confirm_post_and_note_clear(self):
        cfg = make_cfg(state_dir=str(self.state_dir),
                       preview_confirm_writes=True)
        listener, _ = self._listener(cfg)
        listener.process_updates([update(1, text="/note keep"),
                                  update(2, text="/confirm")])
        from owner_commands import OwnerCommands
        oc = OwnerCommands(self.state_dir, cfg)
        self.assertEqual(len(oc.notes()), 1)
        listener.process_updates([update(3, text="/note clear"),
                                  update(4, text="/cancel-preview")])
        self.assertEqual(len(oc.notes()), 1)  # dropped, not cleared
        listener.process_updates([update(5, text="/note clear"),
                                  update(6, text="/confirm")])
        self.assertEqual(oc.notes(), [])

    def test_quiz_sends_poll(self):
        listener, cfg = self._listener()
        listener.process_updates([update(1, text="/quiz")])
        self.assertTrue(any(c[0] == "sendPoll"
                            for c in listener.client._client.calls))

    def test_failure_injection_corrupt_state_and_429(self):
        # Corrupt local files degrade honestly, never crash commands.
        (self.state_dir / "write_lock.json").write_text("{broken")
        (self.state_dir / "pending_approvals.json").write_text("nope")
        (self.state_dir / "notes.jsonl").write_text("{bad\n")
        listener, cfg = self._listener()
        listener.process_updates([update(1, text="/approvals"),
                                  update(2, text="/ping"),
                                  update(3, text="/note list")])
        self.assertTrue(self._sent(listener))
        # 429 on instant command: logged, no retry loop, no crash.
        class RateLimited(FakeClient):
            def send_message(self, *a, **k):
                raise tg.RateLimitError("slow down", retry_after=30)
        listener2 = Listener(RateLimited(), self.store, lambda: cfg)
        listener2.process_updates([update(4, text="/ping")])
        # Send failure in worker reply: not marked handled blindly.
        rec = normalize_update(update(5)); rec["reason"] = "owner_private"
        rec["is_owner"] = True
        self.store.ingest(5, rec); claim = self.store.claim(1)
        class Boom(FakeClient):
            def send_message(self, *a, **k):
                raise RuntimeError("network down")
        with self.assertRaises(RuntimeError):
            worker.do_reply(self.store, cfg, update_id=5,
                            token=claim["claim_token"], text="hi",
                            client=Boom(),
                            log_path=Path(self.tmp.name) / "c.md")
        # uncertain send is NOT marked handled
        self.assertNotEqual(self.store.status_info(5).get("status"),
                            "handled")


class GapBatch78Tests(TempStoreMixin, unittest.TestCase):
    """Batch7 routing/webhook/mod/ambient + batch8 pairing/rotation/
    task-board/console/keepawake (2026-12-30)."""

    def _listener(self, cfg=None):
        cfg = cfg or make_cfg(state_dir=str(self.state_dir))
        client = FakeClient()
        client.restrict_chat_member = lambda *a, **k: (
            client.calls.append(("restrictChatMember", a, k)) or True)
        client.ban_chat_member = lambda *a, **k: (
            client.calls.append(("banChatMember", a, k)) or True)
        client.unban_chat_member = lambda *a, **k: (
            client.calls.append(("unbanChatMember", a, k)) or True)
        return Listener(client, self.store, lambda: cfg), cfg

    def _sent(self, listener):
        return [c[2] for c in listener.client._client.calls
                if c[0] == "sendMessage"]

    def test_side_chat_routing_labels_records(self):
        listener, cfg = self._listener()
        listener.process_updates([update(1, text="/new project-x"),
                                  update(2, text="hello there"),
                                  update(3, text="/chats"),
                                  update(4, text="/main"),
                                  update(5, text="back home")])
        claim = self.store.claim(10)
        labels = [r.get("target_label") for r in claim["records"]]
        self.assertEqual(labels, ["project-x", "main"])
        self.assertTrue(any("project-x" in s for s in self._sent(listener)))

    def test_ambient_buffer_opt_in_and_attach(self):
        cfg = make_cfg(state_dir=str(self.state_dir),
                       ambient_group_buffer=True)
        listener, _ = self._listener(cfg)
        listener.process_updates([
            update(1, chat_id=GROUP, chat_type="supergroup",
                   from_id=STRANGER, text="ambient chatter one"),
            update(2, chat_id=GROUP, chat_type="supergroup",
                   from_id=OWNER, text="Muse what was said?")])
        claim = self.store.claim(10)
        self.assertEqual(len(claim["records"]), 1)
        ctx = claim["records"][0].get("ambient_context") or []
        self.assertTrue(any("ambient chatter" in r["text"] for r in ctx))
        # Default OFF: nothing buffered.
        listener2, _ = self._listener()
        listener2.process_updates([
            update(3, chat_id=GROUP, chat_type="supergroup",
                   from_id=STRANGER, text="not stored")])
        from gap78 import AmbientBuffer
        texts = [r["text"] for r in
                 AmbientBuffer(self.state_dir).recent(GROUP)]
        self.assertNotIn("not stored", texts)

    def test_moderation_confirm_first_and_admin_check(self):
        listener, cfg = self._listener()
        reply = {"reply_to_message": {
            "message_id": 50, "text": "spam",
            "from": {"id": STRANGER, "first_name": "Bad"}}}
        listener.client._client.member = {
            "status": "administrator", "can_restrict_members": True}
        listener.process_updates([
            update(1, chat_id=GROUP, chat_type="supergroup",
                   text="/warn", **reply),
            update(2, chat_id=GROUP, chat_type="supergroup",
                   text="/mute", **reply)])
        calls = [c[0] for c in listener.client._client.calls]
        self.assertNotIn("restrictChatMember", calls)  # confirm first
        listener.process_updates([
            update(3, chat_id=GROUP, chat_type="supergroup",
                   text="/confirm-mod")])
        calls = [c[0] for c in listener.client._client.calls]
        self.assertIn("restrictChatMember", calls)
        self.assertTrue(any("Warning 1" in s for s in self._sent(listener)))
        # Non-owner cannot moderate; non-admin bot refuses honestly.
        listener.process_updates([
            update(4, chat_id=GROUP, chat_type="supergroup",
                   from_id=STRANGER, text="/kick", **reply)])
        self.assertNotIn("banChatMember",
                         [c[0] for c in listener.client._client.calls])
        listener.client._client.member = {"status": "member"}
        listener.process_updates([
            update(5, chat_id=GROUP, chat_type="supergroup",
                   text="/kick", **reply),
            update(6, chat_id=GROUP, chat_type="supergroup",
                   text="/confirm-mod")])
        self.assertTrue(any("not a group admin" in s
                            for s in self._sent(listener)))

    def test_summarize_reply_and_keepawake(self):
        listener, cfg = self._listener()
        long_text = ("First point here. " + "Filler sentence. " * 20
                     + "Important decision must ship Friday.")
        listener.process_updates([
            update(1, text="/summarize", reply_to_message={
                "message_id": 9, "text": long_text,
                "from": {"id": STRANGER, "first_name": "A"}}),
            update(2, text="/keepawake"), update(3, text="/awake")])
        sent = "\n".join(self._sent(listener))
        self.assertIn("Summary", sent)
        self.assertIn("can't control VM", sent)

    def test_webhook_in_token_and_queue(self):
        import os as _os
        from gap78 import make_webhook_handler, serve_localhost
        import threading, urllib.request, urllib.error
        _os.environ["TG_WEBHOOK_TOKEN"] = "test-token-78"
        srv = serve_localhost(make_webhook_handler(self.store), 0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def post(token):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/webhook",
                    data=json.dumps({"source": "github",
                                     "title": "CI",
                                     "text": "build ok"}).encode(),
                    headers={"X-Webhook-Token": token,
                             "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    return e.code
            self.assertEqual(post("wrong"), 401)
            self.assertEqual(post("test-token-78"), 200)
        finally:
            srv.shutdown(); _os.environ.pop("TG_WEBHOOK_TOKEN", None)
        claim = self.store.claim(5)
        self.assertEqual(claim["records"][0]["kind"], "webhook_in")
        self.assertEqual(claim["records"][0]["target_label"], "github")

    def test_pairing_lock_opt_in(self):
        from gap78 import PairingLock
        cfg = make_cfg(state_dir=str(self.state_dir),
                       pairing_lock_enabled=True)
        listener, _ = self._listener(cfg)
        listener.process_updates([update(1, text="hello locked")])
        self.assertEqual(self.store.claim(5)["records"], [])
        code = PairingLock(self.state_dir).new_code()
        listener.process_updates([update(2, text=f"/pair {code}"),
                                  update(3, text="hello unlocked")])
        claim = self.store.claim(5)
        self.assertEqual(len(claim["records"]), 1)
        self.assertIn("unlocked", claim["records"][0]["text"])

    def test_rotation_and_short_memory(self):
        cfg = make_cfg(state_dir=str(self.state_dir),
                       chat_rotation_messages=2)
        listener, _ = self._listener(cfg)
        listener.process_updates([update(1, text="/new topic"),
                                  update(2, text="first about tea"),
                                  update(3, text="second about tea"),
                                  update(4, text="third")])
        claim = self.store.claim(10)
        labels = [r.get("target_label") for r in claim["records"]]
        self.assertEqual(labels[0], "topic")
        self.assertTrue(any(r.get("rotated_to") for r in claim["records"]))
        self.assertTrue(claim["records"][-1].get("short_memory"))

    def test_agent_task_board_and_quiet_hours(self):
        from gap78 import in_quiet_hours, parse_agent_task
        self.assertTrue(in_quiet_hours("23-7", hour=1))
        self.assertFalse(in_quiet_hours("23-7", hour=12))
        task = parse_agent_task("[AGENT-TASK]\nto: pishi\nDo the thing")
        self.assertEqual(task["headers"]["to"], "pishi")
        cfg = make_cfg(state_dir=str(self.state_dir),
                       bot_task_board_enabled=True)
        listener, _ = self._listener(cfg)
        bot_msg = update(1, chat_id=GROUP, chat_type="supergroup",
                         from_id=999, text="[AGENT-TASK]\nReview PR")
        bot_msg["message"]["from"]["is_bot"] = True
        listener.process_updates([bot_msg])
        claim = self.store.claim(5)
        self.assertEqual(claim["records"][0]["reason"], "agent_task")
        # Disabled by default: dropped.
        listener2, _ = self._listener()
        bot_msg2 = update(2, chat_id=GROUP, chat_type="supergroup",
                          from_id=999, text="[AGENT-TASK]\nNope")
        bot_msg2["message"]["from"]["is_bot"] = True
        listener2.process_updates([bot_msg2])
        self.assertEqual(self.store.claim(5)["records"], [])

    def test_console_stats_readonly_localhost(self):
        from gap78 import console_stats, make_console_handler, serve_localhost
        import threading, urllib.request
        cfg = make_cfg(state_dir=str(self.state_dir))
        stats = console_stats(self.store, cfg)
        self.assertIn("queue", stats)
        srv = serve_localhost(make_console_handler(self.store, cfg), 0)
        self.assertEqual(srv.server_address[0], "127.0.0.1")
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/stats", timeout=5) as r:
                self.assertIn("queue", json.loads(r.read()))
        finally:
            srv.shutdown()

    def test_config_defaults_off(self):
        cfg = make_cfg()
        for attr in ("ambient_group_buffer", "webhook_in_enabled",
                     "web_console_enabled", "pairing_lock_enabled",
                     "bot_task_board_enabled"):
            self.assertFalse(getattr(cfg, attr), attr)
        self.assertEqual(cfg.chat_rotation_messages, 0)


class Gap9Tests(unittest.TestCase):
    def test_fast_lane_canned_only_greetings(self):
        from gap9 import fast_lane_reply
        self.assertIn("🐱", fast_lane_reply("سلام"))
        self.assertIn("🐱", fast_lane_reply("Pishi, hello!"))
        self.assertIsNone(fast_lane_reply("what is the weather in Amol?"))
        self.assertIsNone(fast_lane_reply("سلام حسین چطوری امروز چه خبر"))

    def test_fast_lane_external_gated(self):
        from gap9 import fast_lane_external
        calls = []
        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self):
                return json.dumps({"choices": [{"message":
                    {"content": "سلام 🐱"}}]}).encode()
        def opener(req, timeout=None):
            calls.append(req); return Resp()
        env = {"TG_FAST_LANE_API_KEY": "k",
               "TG_FAST_LANE_API_URL": "https://example.com/v1/chat"}
        self.assertIsNone(fast_lane_external(
            "hi", enabled=False, env=env, opener=opener))
        self.assertIsNone(fast_lane_external(
            "hi", enabled=True, env={}, opener=opener))
        self.assertEqual(calls, [])
        self.assertEqual(fast_lane_external(
            "hi", enabled=True, env=env, opener=opener), "سلام 🐱")

    def test_sticker_receive_and_send_payload(self):
        rec = normalize_update({"update_id": 1, "message": {
            "message_id": 5, "date": 1,
            "chat": {"id": 111, "type": "private"},
            "from": {"id": 111, "first_name": "O"},
            "sticker": {"file_id": "STK", "emoji": "🐱",
                        "set_name": "Cats", "is_animated": True}}})
        from gap9 import sticker_summary
        s = sticker_summary(rec["media"])
        self.assertEqual(s["set_name"], "Cats")
        self.assertEqual(s["emoji"], "🐱")
        sent = []
        client = tg.TelegramClient(
            transport=lambda method, payload, files=None: sent.append(
                (method, payload)) or {"message_id": 9})
        client.send_sticker(111, "STK", emoji="🐱")
        self.assertEqual(sent[0][0], "sendSticker")
        client.get_sticker_set("Cats")
        self.assertEqual(sent[1][0], "getStickerSet")

    def test_screen_honest_stub_and_tool(self):
        from gap9 import take_screenshot
        r = take_screenshot("https://example.com", "/tmp/x.png",
                            which=lambda n: None)
        self.assertFalse(r["ok"]); self.assertIn("no local", r["error"])
        self.assertFalse(take_screenshot("file:///etc/passwd", "/tmp/x.png",
                                         which=lambda n: "/bin/chromium")["ok"])
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "s.png"
            def runner(cmd, **kw):
                out.write_bytes(b"PNG")
                class P: returncode = 0
                return P()
            r = take_screenshot("https://example.com", out,
                                which=lambda n: "/bin/chromium"
                                if n == "chromium" else None,
                                runner=runner)
            self.assertTrue(r["ok"]); self.assertEqual(r["bytes"], 3)

    def test_memory_export_import_merge_no_secrets(self):
        from gap9 import memory_export, memory_import
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state"; state.mkdir()
            (state / "notes.json").write_text('{"a": 1}')
            (state / "local.json").write_text('{"token": "SECRET"}')
            out = Path(td) / "mem.json"
            r = memory_export(state, out)
            self.assertEqual(r["files"], ["notes.json"])
            self.assertNotIn("SECRET", out.read_text())
            state2 = Path(td) / "s2"; state2.mkdir()
            (state2 / "notes.json").write_text('{"b": 2}')
            r2 = memory_import(state2, out)
            self.assertTrue(r2["ok"])
            merged = json.loads((state2 / "notes.json").read_text())
            self.assertEqual(merged, {"a": 1, "b": 2})
            bad = Path(td) / "bad.json"; bad.write_text('{"format": "x"}')
            self.assertFalse(memory_import(state2, bad)["ok"])

    def test_multi_bot_and_topic_labels(self):
        from gap9 import TopicLabels, multi_bot_status
        cfg = make_cfg()
        st = multi_bot_status(cfg, env={})
        self.assertFalse(st["multi_bot_enabled"])
        self.assertFalse(st["running"])
        with tempfile.TemporaryDirectory() as td:
            labels = TopicLabels(td)
            labels.set_label(-100, 7, "account-a")
            self.assertEqual(labels.label_for(-100, 7), "account-a")
            labels.set_label(-100, 7, "")
            self.assertIsNone(labels.label_for(-100, 7))

    def test_gap9_config_defaults_off(self):
        cfg = make_cfg()
        for attr in ("fast_lane_enabled", "fast_lane_external_enabled",
                     "screen_enabled", "multi_bot_enabled"):
            self.assertFalse(getattr(cfg, attr), attr)
        self.assertEqual(cfg.topic_labels, {})


class LinkAnalysisTests(TempStoreMixin, unittest.TestCase):
    def make_listener(self, client, cfg=None):
        return Listener(client, self.store, lambda: cfg or make_cfg())

    def test_extract_and_classify_blocked(self):
        from link_analysis import classify_url, extract_urls
        urls = extract_urls("ببین https://example.com/a?x=1. و www.test.ir/b")
        self.assertEqual(urls, ["https://example.com/a?x=1",
                                "https://www.test.ir/b"])
        self.assertTrue(classify_url("http://127.0.0.1/admin")["blocked"])
        self.assertTrue(classify_url("http://192.168.1.1/")["blocked"])
        self.assertTrue(classify_url("https://user:pw@example.com/")["blocked"])
        self.assertTrue(classify_url("file:///etc/passwd")["blocked"])
        self.assertFalse(classify_url("https://example.com/")["blocked"])

    def test_owner_private_url_queued_with_link_analysis(self):
        client = FakeClient()
        listener = self.make_listener(client)
        listener.process_updates([update(
            1, text="اینو ببین https://example.com/post")])
        rec = self.store.get_record(1)
        self.assertEqual(rec["kind"], "link_analysis")
        self.assertEqual(rec["urls"], ["https://example.com/post"])
        self.assertEqual(rec["link_analysis"]["summary_language"], "fa")
        self.assertEqual(rec["reason"], "owner_private")

    def test_group_and_contact_urls_not_link_analysis(self):
        client = FakeClient()
        cfg = make_cfg(approved_contact_ids=[STRANGER])
        listener = self.make_listener(client, cfg)
        listener.process_updates([
            update(2, chat_id=GROUP, chat_type="supergroup",
                   text="Pishi https://example.com/x"),
            update(3, chat_id=STRANGER, from_id=STRANGER,
                   text="https://example.com/y")])
        self.assertNotEqual((self.store.get_record(2) or {}).get("kind"),
                            "link_analysis")
        self.assertNotEqual((self.store.get_record(3) or {}).get("kind"),
                            "link_analysis")

    def test_link_button_queues_action_and_close_denies_stranger(self):
        client = FakeClient()
        listener = self.make_listener(client)
        cfg = make_cfg()
        listener.process_updates([update(
            1, text="https://example.com/post")])
        cb = {"update_id": 2, "callback_query": {
            "id": "cb1", "data": "pishi:link:download:1",
            "from": {"id": OWNER, "first_name": "O"},
            "message": {"message_id": 99,
                        "chat": {"id": OWNER, "type": "private"}}}}
        listener.process_updates([cb])
        rec = self.store.get_record(2)
        self.assertEqual(rec["kind"], "link_action")
        self.assertEqual(rec["link_action"], "download")
        self.assertEqual(rec["urls"], ["https://example.com/post"])
        # Stranger tap: denied, nothing queued.
        cb2 = {"update_id": 3, "callback_query": {
            "id": "cb2", "data": "pishi:link:save:1",
            "from": {"id": STRANGER, "first_name": "S"},
            "message": {"message_id": 99,
                        "chat": {"id": STRANGER, "type": "private"}}}}
        listener.process_updates([cb2])
        self.assertIsNone(self.store.get_record(3))
        # Close: keyboard removed, nothing queued.
        cb3 = {"update_id": 4, "callback_query": {
            "id": "cb3", "data": "pishi:link:close:1",
            "from": {"id": OWNER, "first_name": "O"},
            "message": {"message_id": 99,
                        "chat": {"id": OWNER, "type": "private"}}}}
        listener.process_updates([cb3])
        self.assertIsNone(self.store.get_record(4))
        self.assertIn(("editMessageReplyMarkup", OWNER, 99, []),
                      client.calls)

    def test_reply_attaches_link_buttons_and_quick_link(self):
        client = FakeClient()
        listener = self.make_listener(client)
        cfg = make_cfg()
        listener.process_updates([update(
            1, text="خلاصه کن https://example.com/post")])
        claim = self.store.claim(1)
        result = worker.do_reply(
            self.store, cfg, update_id=1, token=claim["claim_token"],
            chat_id=OWNER, text="خلاصهٔ لینک 🐱", client=client)
        self.assertTrue(result["ok"])
        sent = [c for c in client.calls if c[0] == "sendMessage"][-1]
        datas = [b["callback_data"] for row in sent[6] for b in row]
        self.assertEqual(datas, ["pishi:link:download:1",
                                 "pishi:link:fulltext:1",
                                 "pishi:link:translate:1",
                                 "pishi:link:save:1",
                                 "pishi:link:close:1"])
        self.assertIn("link", Listener.QUICK_PROMPTS)
        screen, buttons = listener._menu_screen("quick", cfg)
        flat = [b["callback_data"] for row in buttons for b in row]
        self.assertIn("pishi:quick:link", flat)

    def test_link_command_and_config_off(self):
        client = FakeClient()
        listener = self.make_listener(client)
        listener.process_updates([update(
            1, text="/link https://example.com/a")])
        self.assertEqual(self.store.get_record(1)["kind"], "link_analysis")
        listener2 = self.make_listener(
            client, make_cfg(link_analysis=False))
        listener2.process_updates([update(
            2, text="https://example.com/b")])
        self.assertNotEqual(self.store.get_record(2).get("kind"),
                            "link_analysis")


class ScaffoldTests(TempStoreMixin, unittest.TestCase):
    def test_multi_platform_status_and_normalize(self):
        from multi_platform import (PlatformAdapter,
                                    normalize_platform_payload,
                                    platform_status)
        cfg = make_cfg()
        st = platform_status(cfg, env={})
        for name in ("discord", "whatsapp", "slack"):
            self.assertFalse(st["platforms"][name]["enabled"])
            self.assertFalse(st["platforms"][name]["ready"])
        rec = normalize_platform_payload("discord", {
            "id": "9", "channel_id": "c1", "content": "hi",
            "author": {"id": "u1", "username": "Ann"}}, cfg)
        self.assertEqual(rec["kind"], "platform_message")
        self.assertEqual(rec["reason"], "platform_discord")
        self.assertFalse(rec["is_owner"])
        self.assertIsNone(normalize_platform_payload("discord", {
            "author": {"bot": True}, "content": "x"}, cfg))
        rec = normalize_platform_payload("slack", {"event": {
            "ts": "1.2", "channel": "C", "user": "U", "text": "yo"}}, cfg)
        self.assertEqual(rec["text"], "yo")
        rec = normalize_platform_payload("whatsapp", {"entry": [{
            "changes": [{"value": {
                "messages": [{"id": "w1", "from": "98",
                              "text": {"body": "salam"}}],
                "contacts": [{"profile": {"name": "H"}}]}}]}]}, cfg)
        self.assertEqual(rec["from_name"], "H")
        # Send refuses disabled, then tokenless, never sends.
        self.assertFalse(PlatformAdapter("discord", cfg, env={})
                         .send_message("c", "hi")["ok"])
        cfg2 = make_cfg(discord_enabled=True)
        self.assertIn("missing", PlatformAdapter("discord", cfg2, env={})
                      .send_message("c", "hi")["error"])

    def test_second_bot_status_config_and_transport(self):
        from second_bot import (build_second_config, env_token_transport,
                                second_bot_status)
        cfg = make_cfg(second_bot_username="second_bot")
        st = second_bot_status(cfg, env={})
        self.assertFalse(st["ready"])
        self.assertTrue(st["second_state_dir"].endswith("state-second"))
        cfg2 = build_second_config(cfg)
        self.assertEqual(cfg2.bot_username, "second_bot")
        self.assertTrue(str(cfg2.state_dir).endswith("state-second"))
        with self.assertRaises(RuntimeError):
            env_token_transport(env={})("getMe", {}, None)
        seen = {}
        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok": true, "result": {"id": 7}}'
        def opener(req, timeout=None):
            seen["url"] = req.full_url; return Resp()
        out = env_token_transport(
            env={"TG_SECOND_BOT_TOKEN": "T"}, opener=opener)(
            "getMe", {}, None)
        self.assertEqual(out, {"id": 7})
        self.assertIn("/botT/getMe", seen["url"])

    def test_miniapp_readonly_default_and_decide_queue(self):
        from miniapp import menu_button_payload, miniapp_status
        cfg = make_cfg()
        self.assertFalse(miniapp_status(cfg, env={})["hosted"])
        self.assertFalse(menu_button_payload(cfg, env={})["ok"])
        cfg2 = make_cfg(miniapp_enabled=True,
                        miniapp_url="https://example.com/app")
        self.assertTrue(menu_button_payload(cfg2, env={})["ok"])
        client = FakeClient()
        listener = Listener(client, self.store, lambda: cfg)
        upd = update(1, text="", web_app_data={"data": json.dumps({
            "action": "miniapp_decide", "id": "a1",
            "decision": "approve"})})
        listener.process_updates([upd])
        self.assertIsNone(self.store.get_record(1))  # read-only default
        cfg3 = make_cfg(miniapp_decide_enabled=True)
        listener3 = Listener(client, self.store, lambda: cfg3)
        upd2 = update(2, text="", web_app_data={"data": json.dumps({
            "action": "miniapp_decide", "id": "a1",
            "decision": "approve"})})
        listener3.process_updates([upd2])
        rec = self.store.get_record(2)
        self.assertEqual(rec["kind"], "miniapp_decision")
        self.assertIn("still requires normal", rec["text"])

    def test_scaffold_config_defaults_off(self):
        cfg = make_cfg()
        for attr in ("discord_enabled", "whatsapp_enabled",
                     "slack_enabled", "second_bot_enabled",
                     "miniapp_enabled", "miniapp_decide_enabled"):
            self.assertFalse(getattr(cfg, attr), attr)
