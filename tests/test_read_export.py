"""Tests for tools/read_export.py with synthetic Telegram export fixtures."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import read_export as rx  # noqa: E402

SINGLE = {
    "name": "Owner Other",
    "type": "personal_chat",
    "id": 222222222,
    "messages": [
        {"id": 1, "type": "service", "date": "2026-01-01T10:00:00",
         "actor": "Owner", "actor_id": "user111111111",
         "action": "create_group", "title": "Test", "members": ["A", "B"]},
        {"id": 2, "type": "message", "date": "2026-01-01T10:01:00",
         "from": "Owner", "from_id": "user111111111",
         "text": "salam, looking for a book"},
        {"id": 3, "type": "message", "date": "2026-01-01T10:02:00",
         "from": "Owner Other", "from_id": "user222222222",
         "text": ["check ", {"type": "link", "text": "https://example.com"},
                  " and ", {"type": "bold", "text": "this"}],
         "reply_to_message_id": 2, "edited": "2026-01-01T10:03:00",
         "reactions": [{"type": "emoji", "count": 2, "emoji": "👍"}]},
        {"id": 4, "type": "message", "date": "2026-01-02T09:00:00",
         "from": "Owner", "from_id": "user111111111",
         "photo": "photos/photo_1.jpg", "text": "the cup"},
        {"id": 5, "type": "message", "date": "2026-01-02T09:05:00",
         "from": "Owner Other", "from_id": "user222222222",
         "file": "voice_messages/audio_1.ogg",
         "file_name": "audio_1.ogg", "media_type": "voice_message",
         "duration_seconds": 12, "text": ""},
        {"id": 6, "type": "message", "date": "2026-01-03T12:00:00",
         "from": "Owner", "from_id": "user111111111",
         "forwarded_from": "Some Channel", "text": "forwarded book post"},
        {"id": 7, "type": "message", "date": "2026-01-03T12:01:00",
         "from": "Owner Other", "from_id": "user222222222",
         "media_type": "sticker", "sticker_emoji": "🐱", "text": ""},
    ],
}

FULL = {
    "about": "synthetic",
    "chats": {"about": "x", "list": [
        SINGLE,
        {"name": "Family", "type": "private_group", "id": 111,
         "messages": [{"id": 1, "type": "message",
                       "date": "2026-02-01T08:00:00", "from": "Mom",
                       "from_id": "user1", "text": "hi"}]},
    ]},
}


def write_tmp(obj=None, raw=None, suffix=".json"):
    fd, name = tempfile.mkstemp(suffix=suffix)
    with open(fd, "wb") as fh:
        fh.write(raw if raw is not None else json.dumps(obj).encode())
    return name


class LoadSelectTest(unittest.TestCase):
    def test_single_chat(self):
        chat = rx.select_chat(rx.load_export(write_tmp(SINGLE)), None)
        self.assertEqual(chat["name"], "Owner Other")

    def test_full_requires_chat(self):
        with self.assertRaises(rx.ExportError):
            rx.select_chat(rx.load_export(write_tmp(FULL)), None)

    def test_full_select_by_name_id_partial(self):
        data = rx.load_export(write_tmp(FULL))
        self.assertEqual(rx.select_chat(data, "Family")["id"], 111)
        self.assertEqual(rx.select_chat(data, "111")["name"], "Family")
        self.assertEqual(rx.select_chat(data, "owner oth")["id"], 222222222)
        with self.assertRaises(rx.ExportError):
            rx.select_chat(data, "nope")

    def test_list_chats(self):
        chats = rx.list_chats(rx.load_export(write_tmp(FULL)))
        self.assertEqual([(c["name"], c["messages"]) for c in chats],
                         [("Owner Other", 7), ("Family", 1)])

    def test_html_export_error(self):
        path = write_tmp(raw=b"<!DOCTYPE html><html>export</html>",
                         suffix=".html")
        with self.assertRaisesRegex(rx.ExportError, "JSON"):
            rx.load_export(path)
        path2 = write_tmp(raw=b"<html>export</html>")
        with self.assertRaisesRegex(rx.ExportError, "HTML"):
            rx.load_export(path2)

    def test_missing_and_bad_json(self):
        with self.assertRaises(rx.ExportError):
            rx.load_export("/nonexistent/result.json")
        with self.assertRaises(rx.ExportError):
            rx.load_export(write_tmp(raw=b"{not json"))


class NormalizeTest(unittest.TestCase):
    def setUp(self):
        self.msgs = rx.normalize_chat(SINGLE)

    def test_entity_text_flattened(self):
        self.assertEqual(self.msgs[2]["text"],
                         "check https://example.com and this")

    def test_service_message(self):
        self.assertEqual(self.msgs[0]["type"], "service")
        self.assertIn("create_group", self.msgs[0]["display"])

    def test_media_placeholders(self):
        self.assertIn("[photo: photos/photo_1.jpg] the cup",
                      self.msgs[3]["display"])
        self.assertIn("[voice 12s: audio_1.ogg]", self.msgs[4]["display"])
        self.assertIn("[sticker 🐱]", self.msgs[6]["display"])
        self.assertEqual(self.msgs[3]["media"], "photo")
        self.assertEqual(self.msgs[4]["media"], "voice_message")

    def test_forward_reply_edited_reactions(self):
        line = rx.format_transcript([self.msgs[2]])
        self.assertIn("[reply to #2]", line)
        self.assertIn("(edited)", line)
        self.assertIn("👍×2", line)
        self.assertIn("[forwarded from Some Channel]",
                      rx.format_transcript([self.msgs[5]]))

    def test_transcript_format(self):
        first = rx.format_transcript(self.msgs).splitlines()[1]
        self.assertEqual(
            first, "2026-01-01 10:01 Owner: salam, looking for a book")

    def test_json_format(self):
        rows = json.loads(rx.format_json(self.msgs))
        self.assertEqual(rows[1]["sender"], "Owner")
        self.assertNotIn("datetime", rows[1])


class FilterStatsSearchTest(unittest.TestCase):
    def setUp(self):
        self.msgs = rx.normalize_chat(SINGLE)

    def test_date_sender_limit_tail(self):
        out = rx.apply_filters(
            self.msgs,
            date_from=rx.parse_filter_date("2026-01-02"),
            date_to=rx.parse_filter_date("2026-01-02", end=True))
        self.assertEqual([m["id"] for m in out], [4, 5])
        out = rx.apply_filters(self.msgs, sender="other")
        self.assertEqual([m["id"] for m in out], [3, 5, 7])
        self.assertEqual([m["id"] for m in
                          rx.apply_filters(self.msgs, limit=2)], [1, 2])
        self.assertEqual([m["id"] for m in
                          rx.apply_filters(self.msgs, tail=1)], [7])

    def test_stats(self):
        stats = rx.format_stats(SINGLE, self.msgs)
        self.assertIn("Messages: 7 (1 service)", stats)
        self.assertIn("Owner: 4", stats)  # incl. service actor
        self.assertIn("photo: 1", stats)
        self.assertIn("2026-01-01: 3", stats)
        self.assertIn("Range: 2026-01-01 10:00 .. 2026-01-03 12:01", stats)

    def test_search_with_context(self):
        out = rx.search_messages(self.msgs, "book", context=1)
        self.assertIn("2 match(es)", out)
        self.assertIn("> 2026-01-01 10:01 Owner:", out)
        self.assertIn("no matches", rx.search_messages(self.msgs, "zzz"))
        with self.assertRaises(rx.ExportError):
            rx.search_messages(self.msgs, "[unclosed")


class CliTest(unittest.TestCase):
    def test_main_transcript_and_list(self):
        import contextlib
        import io
        path = write_tmp(FULL)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rx.main([path, "--list-chats"])
        self.assertEqual(rc, 0)
        self.assertIn("Family", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rx.main([path, "--chat", "Family"])
        self.assertEqual(rc, 0)
        self.assertIn("2026-02-01 08:00 Mom: hi", buf.getvalue())

    def test_main_error_exit_code(self):
        import contextlib
        import io
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rx.main(["/nonexistent/x.json"]), 2)


if __name__ == "__main__":
    unittest.main()
