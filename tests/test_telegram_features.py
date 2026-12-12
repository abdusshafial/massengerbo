import base64
import hmac
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.parse import urlencode

import app as web
import assistant_service as assistant
import bot

TOKEN = "123:mock-bot-token"


def telegram_headers(user_id: int, *, auth_date: int | None = None) -> dict[str, str]:
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "fake-query",
        "user": json.dumps({"id": user_id}),
    }
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.digest(b"WebAppData", TOKEN.encode(), "sha256")
    fields["hash"] = hmac.digest(secret, check_string.encode(), "sha256").hex()
    return {"Authorization": "tma " + urlencode(fields)}


def ai_response(text: str) -> dict:
    return {"output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}


class MiniAppChatTests(unittest.TestCase):
    def setUp(self):
        database_dir = tempfile.TemporaryDirectory()
        self.addCleanup(database_dir.cleanup)
        database = patch.object(assistant, "CHAT_DB_PATH", Path(database_dir.name) / "chat.db")
        credentials = patch.multiple(web, TELEGRAM_TOKEN=TOKEN, OPENAI_API_KEY="fake-key")
        for replacement in (database, credentials):
            replacement.start()
            self.addCleanup(replacement.stop)
        self.client = web.app.test_client()
        self.path = "/miniapp/chat"
        self.headers = telegram_headers(42)

    def test_rejects_tampered_and_expired_sessions(self):
        tampered = self.headers["Authorization"].replace("%3A+42%7D", "%3A+43%7D")
        self.assertNotEqual(tampered, self.headers["Authorization"])
        expired = telegram_headers(42, auth_date=int(time.time()) - 86401)
        with patch.object(web, "ai_reply") as reply:
            for headers in ({"Authorization": tampered}, expired, {}):
                response = self.client.post(self.path, headers=headers, json={"text": "hello"})
                self.assertEqual(response.status_code, 401)
            reply.assert_not_called()

    def test_oversized_request_returns_a_json_error(self):
        with patch.object(web, "ai_reply") as reply:
            response = self.client.post(self.path, headers=self.headers, json={"text": "a" * 32_768})
        self.assertEqual(response.status_code, 413)
        self.assertTrue(response.get_json()["error"])
        reply.assert_not_called()

    def test_saves_context_and_scopes_it_to_the_signed_user(self):
        ai_inputs = []

        def append_input(_url, payload, _headers):
            ai_inputs.append([message["content"] for message in payload["input"]])
            return ai_response("reply")

        with patch.object(assistant, "api_request", side_effect=append_input):
            response = self.client.post(self.path, headers=self.headers, json={"text": "first"})
            self.assertEqual(response.get_json(), {"reply": "reply"})
            response = self.client.post(self.path, headers=self.headers, json={"text": "second"})
            self.assertEqual(response.status_code, 200)
        self.assertEqual(ai_inputs, [["first"], ["first", "reply", "second"]])

        history = self.client.get(self.path, headers=self.headers)
        self.assertEqual(history.headers["Cache-Control"], "no-store")
        self.assertEqual(len(history.get_json()["messages"]), 4)
        other = self.client.get(self.path, headers=telegram_headers(43))
        self.assertEqual(other.get_json(), {"messages": []})

        self.assertEqual(self.client.delete(self.path, headers=self.headers).status_code, 204)
        self.assertEqual(assistant.read_conversation(42)[1], [])

    def test_reset_during_an_answer_keeps_the_chat_empty(self):
        def reset_then_answer(*_args):
            assistant.reset_conversation(42)
            return ai_response("stale reply")

        with patch.object(assistant, "api_request", side_effect=reset_then_answer):
            response = self.client.post(self.path, headers=self.headers, json={"text": "first"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(assistant.read_conversation(42)[1], [])


    def test_pdf_captions_and_replies_send_the_document_to_openai(self):
        document = {"file_id": "file-id", "file_name": "notes.PDF"}
        pdf = b"%PDF-1.7 test data"
        chat = {"id": 42, "type": "private"}
        file_info = {"result": {"file_path": "documents/file.pdf"}}
        updates = [
            ({"document": document}, bot.PDF_SUMMARY),
            ({"document": document, "caption": "  Explain page one  "}, "Explain page one"),
            ({"text": "Make a quiz", "reply_to_message": {"document": document}}, "Make a quiz"),
        ]
        with (
            patch.object(bot, "telegram", return_value=file_info) as telegram,
            patch.object(bot.urllib.request, "urlopen", side_effect=lambda *a, **kw: io.BytesIO(pdf)),
            patch.object(assistant, "api_request", return_value=ai_response("answer")) as api,
        ):
            for update, question in updates:
                with self.subTest(question=question):
                    bot.handle_message({"chat": chat, **update})
                    latest = api.call_args.args[1]["input"][-1]["content"]
                    self.assertEqual(latest[0]["type"], "input_file")
                    encoded = latest[0]["file_data"].removeprefix("data:application/pdf;base64,")
                    self.assertEqual(base64.b64decode(encoded), pdf)
                    self.assertEqual(latest[1], {"type": "input_text", "text": question})
                    telegram.assert_any_call("getFile", {"file_id": "file-id"})

        _, history = assistant.read_conversation(42)
        self.assertEqual([message["content"] for message in history[::2]], [q for _, q in updates])

    def test_invalid_pdf_is_rejected_before_calling_openai(self):
        document = {"file_id": "file-id", "mime_type": "application/pdf"}
        with (
            patch.object(bot, "telegram"),
            patch.object(bot, "download_telegram_file", return_value=("file.pdf", b"not a PDF")) as download,
            patch.object(assistant, "api_request") as api,
            patch.object(bot, "send") as send,
        ):
            bot.handle_message({"chat": {"id": 42}, "document": document})
            self.assertIn("বৈধ PDF", send.call_args.args[1])
            bot.handle_message({
                "chat": {"id": 42},
                "document": {**document, "file_size": bot.MAX_FILE_BYTES + 1},
            })
            self.assertIn("২০ MB", send.call_args.args[1])
            download.assert_called_once()
            api.assert_not_called()


    def test_photo_and_image_document_send_the_image_with_the_question(self):
        photo = {"file_id": "large", "width": 1200, "height": 800}
        photo_message = {"photo": [photo, {"file_id": "small", "width": 20, "height": 30}]}
        document = {"file_id": "original", "file_name": "notes.PNG"}
        image = b"\x89PNG\r\n\x1a\n test data"
        messages = [
            (photo_message, bot.IMAGE_SUMMARY, "large"),
            ({**photo_message, "caption": " What does it say? "}, "What does it say?", "large"),
            ({"text": "Explain the equation", "reply_to_message": photo_message}, "Explain the equation", "large"),
            ({"document": document, "caption": "Translate the note"}, "Translate the note", "original"),
        ]
        with (
            patch.object(bot, "telegram"),
            patch.object(bot, "download_telegram_file", return_value=("image.png", image)) as download,
            patch.object(assistant, "api_request", return_value=ai_response("reply")) as api,
        ):
            for update, question, file_id in messages:
                with self.subTest(question=question):
                    bot.handle_message({"chat": {"id": 42}, **update})
                    download.assert_called_with(file_id, max_bytes=bot.MAX_IMAGE_BYTES)
                    attachment, prompt = api.call_args.args[1]["input"][-1]["content"]
                    self.assertEqual(attachment["type"], "input_image")
                    prefix, encoded = attachment["image_url"].split(",", 1)
                    self.assertEqual(prefix, "data:image/png;base64")
                    self.assertEqual(base64.b64decode(encoded), image)
                    self.assertEqual(prompt, {"type": "input_text", "text": question})

        _, history = assistant.read_conversation(42)
        self.assertEqual([message["content"] for message in history[::2]], [q for _, q, _ in messages])


class TelegramFeatureTests(unittest.TestCase):
    def test_rejects_oversized_and_unsupported_images_without_calling_ai(self):
        document = {"file_id": "photo", "mime_type": "image/jpeg"}
        with (
            patch.object(bot, "telegram"),
            patch.object(bot, "download_telegram_file", return_value=("file.jpg", b"not an image")) as download,
            patch.object(bot, "ai_reply") as reply,
            patch.object(bot, "send") as send,
        ):
            bot.handle_message({"chat": {"id": 42}, "document": document})
            self.assertIn("JPG, PNG", send.call_args.args[1])
            oversized = {**document, "file_size": bot.MAX_IMAGE_BYTES + 1}
            bot.handle_message({"chat": {"id": 42}, "document": oversized})
            self.assertIn("১৫ MB", send.call_args.args[1])
            download.assert_called_once()
            reply.assert_not_called()

    def test_typing_indicator_failure_does_not_prevent_a_reply(self):
        with (
            patch.object(bot, "telegram", side_effect=[URLError("typing unavailable"), {}]) as telegram,
            patch.object(bot, "ai_reply", return_value="answer") as reply,
        ):
            bot.handle_message({"chat": {"id": 42}, "text": "hello"})

        reply.assert_called_once_with(42, "hello", task="")
        self.assertEqual(telegram.call_args.args[0], "sendMessage")
        self.assertEqual(telegram.call_args.args[1]["text"], "answer")

    def test_callback_action_runs_when_acknowledgement_fails(self):
        callback = {
            "id": "callback",
            "data": "shortcut:translate",
            "message": {"message_id": 11, "chat": {"id": 42}},
        }
        with patch.object(bot, "telegram", side_effect=[URLError("unavailable"), {}]) as telegram:
            bot.handle_callback(callback)

        self.assertEqual(telegram.call_count, 2)
        method, payload = telegram.call_args.args
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["reply_markup"], {"force_reply": True})
        self.assertEqual(payload["reply_parameters"], {"message_id": 11})

    def test_shortcut_uses_force_reply_and_passes_the_task_to_ai(self):
        _, prompt, task = bot.SHORTCUTS["translate"]
        callback = {
            "id": "callback",
            "data": "shortcut:translate",
            "message": {"message_id": 11, "chat": {"id": 42}},
        }
        with patch.object(bot, "telegram") as telegram:
            bot.handle_callback(callback)
        self.assertEqual(telegram.call_args.args[0], "sendMessage")
        self.assertEqual(telegram.call_args.args[1]["reply_markup"], {"force_reply": True})

        message = {
            "chat": {"id": 42, "type": "private"},
            "text": "Translate this",
            "reply_to_message": {"from": {"id": 123}, "text": prompt},
        }
        with patch.object(bot, "TELEGRAM_TOKEN", TOKEN), patch.object(bot, "answer_user") as answer:
            bot.handle_message(message)
        answer.assert_called_once_with(42, "Translate this", task=task)

    def test_oversized_voice_download_gets_a_size_error(self):
        voice = {"file_id": "voice-id"}
        with (
            patch.object(bot, "MAX_FILE_BYTES", 4),
            patch.object(bot, "telegram"),
            patch.object(bot, "download_telegram_file", return_value=("voice.oga", b"audio")),
            patch.object(bot.requests, "post") as post,
            patch.object(bot, "send") as send,
        ):
            bot.handle_message({"chat": {"id": 42}, "voice": voice})

        post.assert_not_called()
        send.assert_called_once_with(42, bot.VOICE_SIZE_ERROR, plain=True)

    def test_telegram_audio_attachment_is_transcribed_as_wav(self):
        audio = {"file_id": "recording"}
        with patch.object(bot, "answer_user") as answer:
            bot.handle_message({"chat": {"id": 42, "type": "private"}, "audio": audio})
        answer.assert_called_once_with(42, "", task="", voice=audio)

        transcription = Mock()
        transcription.json.return_value = {"text": "spoken text"}
        with (
            patch.object(bot, "download_telegram_file", return_value=("music/track.wav", b"audio")),
            patch.object(bot.requests, "post", return_value=transcription) as post,
        ):
            self.assertEqual(bot.transcribe_voice("recording"), "spoken text")
        self.assertEqual(post.call_args.kwargs["files"]["file"], ("voice.wav", b"audio", "audio/wav"))

    def test_voice_download_and_transcription_feed_the_assistant(self):
        transcription = Mock()
        transcription.json.return_value = {"text": "ভয়েস থেকে লেখা"}
        voice = {"file_id": "voice-id", "file_size": 5}
        file_info = {"result": {"file_path": "voice/file.oga"}}
        with (
            patch.object(bot, "telegram", side_effect=[{}, file_info]) as telegram,
            patch.object(bot.urllib.request, "urlopen", return_value=io.BytesIO(b"audio")),
            patch.object(bot.requests, "post", return_value=transcription) as post,
            patch.object(bot, "ai_reply", return_value="উত্তর") as reply,
            patch.object(bot, "send") as send,
        ):
            bot.handle_message({"chat": {"id": 42}, "voice": voice})

        telegram.assert_any_call("getFile", {"file_id": "voice-id"})
        self.assertEqual(post.call_args.kwargs["files"]["file"], ("voice.ogg", b"audio", "audio/ogg"))
        reply.assert_called_once_with(42, "ভয়েস থেকে লেখা", task="")
        self.assertEqual(send.call_args.args, (42, "উত্তর"))
        self.assertTrue(send.call_args.kwargs["plain"])
