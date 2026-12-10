#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""تست یکپارچه forwarder با سرور جعلی تلگرام و وایب (بدون شبکه واقعی)."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

TG_TOKEN = "111111:TEST-TG-TOKEN"
VIBE_TOKEN = "222222:TEST-VIBE-TOKEN"

# وضعیت mock
received_vibe = []          # پیام‌های دریافت‌شده در «وایب»
tg_updates_queue = []       # آپدیت‌های در انتظار تلگرام
file_bytes = b"\xff\xd8\xff\xe0fake-jpeg-bytes" + b"x" * 100


class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n)

    # ---------- تلگرام ----------
    def _tg(self, method):
        if method == "getMe":
            return self._json({"ok": True, "result": {
                "id": 111, "is_bot": True, "first_name": "TG Bot",
                "username": "TGtoVB_bot"}})
        if method == "deleteWebhook":
            return self._json({"ok": True, "result": True})
        if method == "getChat":
            return self._json({"ok": True, "result": {
                "id": -100777, "type": "channel",
                "username": "car_stars_7", "title": "کاراستارز"}})
        if method == "getChatMember":
            return self._json({"ok": True, "result": {
                "status": "administrator", "user": {"id": 111, "is_bot": True}}})
        if method == "getFile":
            return self._json({"ok": True, "result": {
                "file_id": "f1", "file_unique_id": "u1",
                "file_size": 1000, "file_path": "photos/file_0.jpg"}})
        if method == "getUpdates":
            body = json.loads(self._read_body() or b"{}")
            offset = body.get("offset")
            pending = list(tg_updates_queue)
            if offset == -1:
                result = pending[-1:] if pending else []
                tg_updates_queue.clear()
            elif offset is None:
                result = pending
                tg_updates_queue.clear()
            else:
                result = [u for u in pending if u["update_id"] >= offset]
                for u in result:
                    tg_updates_queue.remove(u)
            return self._json({"ok": True, "result": result})
        return self._json({"ok": False, "error_code": 404,
                           "description": "METHOD_NOT_FOUND"}, 404)

    def _tg_file(self, path):
        # /file/bot<TOKEN>/photos/file_0.jpg
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(file_bytes)))
        self.end_headers()
        self.wfile.write(file_bytes)

    # ---------- وایب ----------
    def _vibe(self, method):
        self._read_body()
        if method == "getMe":
            return self._json({"ok": True, "result": {
                "id": 222, "is_bot": True, "first_name": "Vibe Bot",
                "username": "TGtoVB_bot"}})
        if method == "getChat":
            return self._json({"ok": True, "result": {
                "id": -100888, "type": "channel",
                "username": "car_stars_7", "title": "کاراستارز وایب"}})
        if method == "getChatMember":
            return self._json({"ok": True, "result": {
                "status": "administrator", "user": {"id": 222, "is_bot": True}}})
        if method in ("sendMessage", "sendPhoto", "sendDocument",
                      "editMessageText", "editMessageCaption", "sendPoll",
                      "sendVideo", "sendAudio", "sendVoice", "sendAnimation",
                      "sendVideoNote", "sendSticker"):
            received_vibe.append({"method": method,
                                  "headers": dict(self.headers)})
            return self._json({"ok": True, "result": {
                "message_id": len(received_vibe), "chat": {"id": -100888}}})
        return self._json({"ok": False, "error_code": 404,
                           "description": "METHOD_NOT_FOUND"}, 404)

    def _route(self):
        m = re.match(r"^/tg(?:/bot[^/]+)?/(\w+)$", self.path)
        if m:
            return self._tg(m.group(1))
        if self.path.startswith("/tg/file/"):
            return self._tg_file(self.path)
        m = re.match(r"^/vibe(?:/bot[^/]+)?/(\w+)$", self.path)
        if m:
            return self._vibe(m.group(1))
        self._json({"ok": False, "description": "not found"}, 404)

    def do_POST(self):
        self._route()

    def do_GET(self):
        self._route()


def post_text(mid, text, entities=None, message_id=1, edit=False):
    p = {"message_id": message_id, "chat": {"id": -100777, "type": "channel",
                                            "username": "car_stars_7"},
         "date": 1700000000, "text": text}
    if entities:
        p["entities"] = entities
    key = "edited_channel_post" if edit else "channel_post"
    return {"update_id": mid, key: p}


def post_photo(mid, message_id=2, caption=None):
    p = {"message_id": message_id,
         "chat": {"id": -100777, "type": "channel", "username": "car_stars_7"},
         "date": 1700000001,
         "photo": [{"file_id": "small", "file_unique_id": "s",
                    "width": 90, "height": 60, "file_size": 100},
                   {"file_id": "big", "file_unique_id": "b",
                    "width": 800, "height": 600, "file_size": 900}]}
    if caption:
        p["caption"] = caption
    return {"update_id": mid, "channel_post": p}


def main():
    server = HTTPServer(("127.0.0.1", 0), MockHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    tmp = Path(tempfile.mkdtemp(prefix="tgtovb-test-"))
    state_file = tmp / "state.json"

    # آپدیت‌ها: یک متن فارسی با entity، یک عکس با کپشن، یک ویرایش
    tg_updates_queue.extend([
        post_text(10, "پیام تستی کانال با لینک", [
            {"type": "bold", "offset": 0, "length": 4},
            {"type": "text_link", "offset": 13, "length": 4,
             "href": "https://example.com"},
        ]),
        post_photo(11, message_id=2, caption="کپشن عکس"),
        post_text(12, "پیام ویرایش‌شده", edit=True, message_id=1),
    ])

    env = {
        "TELEGRAM_BOT_TOKEN": TG_TOKEN,
        "VIBE_BOT_TOKEN": VIBE_TOKEN,
        "TG_API_BASE": f"http://127.0.0.1:{port}/tg",
        "VIBE_API_BASE": f"http://127.0.0.1:{port}/vibe",
        "TG_CHANNEL": "@car_stars_7",
        "VIBE_CHANNEL": "@car_stars_7",
        "START_MODE": "history",
        "STATE_FILE": str(state_file),
        "SEND_DELAY": "0.05",
        "LOG_LEVEL": "INFO",
        "PATH": "/usr/bin:/bin:" + __import__("os").environ.get("PATH", ""),
    }

    # اجرای اول: --once باید هر سه را فوروارد کند
    r1 = subprocess.run([sys.executable, str(REPO / "forwarder.py"), "--once"],
                        env={**__import__("os").environ, **env},
                        capture_output=True, text=True, timeout=60)
    print("--- run 1 stdout ---")
    print(r1.stdout)
    print(r1.stderr)
    assert r1.returncode == 0, f"run1 failed: {r1.returncode}"

    methods = [m["method"] for m in received_vibe]
    print("vibe methods:", methods)
    assert "sendMessage" in methods, methods
    assert "sendPhoto" in methods, methods
    assert "editMessageText" in methods, methods

    # state باید offset داشته باشد و مپ پیام ۱ را نگه داشته باشد (برای edit)
    state = json.loads(state_file.read_text())
    print("state:", state)
    assert state["offset"] == 13, state
    assert state["map"].get("1") == 1, state  # فقط message_id عددی ذخیره شود

    # اجرای دوم: نباید چیزی دوباره ارسال شود (آپدیت‌ها قبلاً confirm شده‌اند)
    n_before = len(received_vibe)
    r2 = subprocess.run([sys.executable, str(REPO / "forwarder.py"), "--once"],
                        env={**__import__("os").environ, **env},
                        capture_output=True, text=True, timeout=60)
    assert r2.returncode == 0, r2.stderr
    assert len(received_vibe) == n_before, "duplicate sends on second run!"
    print("--- run 2 (idempotency) OK ---")

    # تست ناسازگاری کانال: پست از کانال دیگر باید نادیده گرفته شود
    n_before = len(received_vibe)
    tg_updates_queue.append({"update_id": 20, "channel_post": {
        "message_id": 9, "chat": {"id": -100999, "type": "channel",
                                  "username": "other_channel"},
        "date": 1700000002, "text": "نباید فوروارد شود"}})
    r3 = subprocess.run([sys.executable, str(REPO / "forwarder.py"), "--once"],
                        env={**__import__("os").environ, **env},
                        capture_output=True, text=True, timeout=60)
    assert r3.returncode == 0, r3.stderr
    assert len(received_vibe) == n_before, "foreign channel post forwarded!"
    print("--- run 3 (channel filter) OK ---")

    # تست --check
    r4 = subprocess.run([sys.executable, str(REPO / "forwarder.py"), "--check"],
                        env={**__import__("os").environ, **env},
                        capture_output=True, text=True, timeout=60)
    assert r4.returncode == 0, r4.stderr
    print("--- run 4 (--check) OK ---")

    server.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)
    print("\n✅ همه تست‌ها پاس شدند")


if __name__ == "__main__":
    main()
