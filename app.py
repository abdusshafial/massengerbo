import json
import os
import sqlite3
import urllib.error
from typing import Any, Dict, List

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, render_template, request, send_from_directory
from werkzeug.exceptions import RequestEntityTooLarge

from assistant_service import (
    MAX_INPUT,
    OPENAI_API_KEY,
    ConversationChanged,
    ai_reply,
    read_conversation,
    reset_conversation,
)
from miniapp_auth import telegram_user_id

load_dotenv()

app = Flask(__name__)

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "demo_verify_token")
PAGE_ACCESS_TOKEN = os.getenv("PAGE_ACCESS_TOKEN", "")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "5000"))


def normalize_text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def send_messenger_reply(recipient_id: str, message_text: str) -> bool:
    if not PAGE_ACCESS_TOKEN:
        return False

    payload = {
        "recipient": {"id": recipient_id},
        "message": {"text": message_text},
    }

    try:
        response = requests.post(
            f"https://graph.facebook.com/v19.0/me/messages?access_token={PAGE_ACCESS_TOKEN}",
            json=payload,
            timeout=10,
        )
    except requests.RequestException as exc:
        app.logger.warning("Messenger reply failed: %s", type(exc).__name__)
        return False

    if response.status_code >= 400:
        app.logger.warning("Messenger reply failed: %s %s", response.status_code, response.text)
        return False

    return True


def handle_incoming_message(event: Dict[str, Any]) -> str:
    sender = event.get("sender")
    message = event.get("message")
    if not isinstance(sender, dict) or not isinstance(message, dict):
        return ""
    if message.get("is_echo"):
        return ""

    sender_id = sender.get("id")
    text = normalize_text(message.get("text"))
    if not sender_id or not text:
        return ""

    reply = f"Echo: {text}"
    send_messenger_reply(sender_id, reply)
    return reply


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/miniapp")
def miniapp():
    return redirect("/miniapp/")


@app.get("/miniapp/")
def miniapp_index():
    return send_from_directory(os.path.join(app.root_path, "webapp"), "index.html")


@app.get("/miniapp/<path:filename>")
def miniapp_asset(filename: str):
    return send_from_directory(os.path.join(app.root_path, "webapp"), filename)


@app.route("/miniapp/chat", methods=["GET", "POST", "DELETE"])
def miniapp_chat():
    if not TELEGRAM_TOKEN or not OPENAI_API_KEY:
        return jsonify(error="AI চ্যাটের সেটআপ সম্পূর্ণ হয়নি।"), 503

    scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
    user_id = telegram_user_id(init_data, TELEGRAM_TOKEN) if scheme.lower() == "tma" else None
    if user_id is None:
        return jsonify(error="Telegram থেকে Mini App আবার খুলুন।"), 401

    try:
        if request.method in ("GET", "HEAD"):
            _, messages = read_conversation(user_id)
            response = jsonify(messages=messages)
            response.headers["Cache-Control"] = "no-store"
            return response
        if request.method == "DELETE":
            reset_conversation(user_id)
            return "", 204

        request.max_content_length = 32_768
        data = request.get_json(silent=True)
        text = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text, str) or not 0 < len(text.strip()) <= MAX_INPUT:
            return jsonify(error=f"১ থেকে {MAX_INPUT} অক্ষরের একটি মেসেজ লিখুন।"), 400
        return jsonify(reply=ai_reply(user_id, text.strip()))
    except RequestEntityTooLarge:
        return jsonify(error="বার্তাটি অনেক বড়। ছোট করে আবার পাঠান।"), 413
    except ConversationChanged:
        return jsonify(error="চ্যাটে আরেকটি পরিবর্তন হয়েছে। আবার পাঠান।"), 409
    except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError, sqlite3.Error) as exc:
        app.logger.warning("Mini App chat failed: %s", type(exc).__name__)
        return jsonify(error="এখন উত্তর পাওয়া যাচ্ছে না। একটু পরে আবার চেষ্টা করুন।"), 502


@app.get("/health")
def health():
    return jsonify({"status": "ok", "name": "MessengerBo"})


@app.route("/webhook", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge")

        if mode == "subscribe" and token == VERIFY_TOKEN and challenge:
            return challenge, 200

        return "Forbidden", 403

    data = request.get_json(silent=True)
    entries = data.get("entry") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return "OK", 200

    for entry in entries:
        messaging_events = entry.get("messaging") if isinstance(entry, dict) else None
        if not isinstance(messaging_events, list):
            continue
        for event in messaging_events:
            if isinstance(event, dict):
                handle_incoming_message(event)

    return "OK", 200


@app.post("/message")
def local_message():
    payload = request.get_json(silent=True)
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str) or not text.strip():
        return jsonify({"reply": "Please send a text message."}), 400
    text = text.strip()
    if len(text) > MAX_INPUT:
        return jsonify({"reply": f"Please use at most {MAX_INPUT} characters."}), 400

    return jsonify({"reply": f"Echo: {text}"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, debug=True)
