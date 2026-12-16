"""Minimal, dependency-free Telegram Bot API client built for unreliable networks.

Some networks drop a fraction of new TLS connections to api.telegram.org. The client therefore
keeps connections alive, uses a short connect/handshake timeout, retries on a fresh connection,
and sends from a background queue so a stalled send never blocks monitoring or commands.
"""
import http.client
import json
import logging
import queue
import re
import threading
import time

from .fmt import dur, split_html, strip_html
from .lifecycle import beat, guarded

log = logging.getLogger("sysbot.telegram")


class TelegramError(Exception):
    """Telegram answered ok=false: a request problem, not a network problem."""


class TgConn:
    HOST = "api.telegram.org"

    def __init__(self, token, connect_timeout=8):
        self.prefix = "/bot%s/" % token
        self.connect_timeout = connect_timeout
        self.conn = None

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None

    def call(self, method, params, read_timeout=15, attempts=4):
        body = json.dumps(params).encode()
        last = None
        for i in range(attempts):
            try:
                if self.conn is None:
                    c = http.client.HTTPSConnection(self.HOST, timeout=self.connect_timeout)
                    c.connect()
                    self.conn = c
                self.conn.sock.settimeout(read_timeout)
                self.conn.request("POST", self.prefix + method, body=body,
                                  headers={"Content-Type": "application/json", "Connection": "keep-alive"})
                resp = self.conn.getresponse()
                res = json.loads(resp.read())
                if resp.getheader("Connection", "").lower() == "close":
                    self.close()
            except (OSError, http.client.HTTPException, ValueError) as e:
                self.close()
                last = e
                log.warning("%s attempt %d/%d failed: %s: %s", method, i + 1, attempts, type(e).__name__, e)
                if i + 1 < attempts:
                    time.sleep(min(1 + 2 * i, 6))
                continue
            if res.get("ok"):
                return res["result"]
            retry = (res.get("parameters") or {}).get("retry_after")
            if retry and i + 1 < attempts:  # rate limited
                time.sleep(min(int(retry), 60))
                continue
            raise TelegramError("%s: %s" % (res.get("error_code"), res.get("description")))
        raise last


class Telegram:
    MAX_AGE = 24 * 3600        # give up on a message this old
    LATE_NOTE_AFTER = 120      # say when it was raised if delivered later than this

    def __init__(self, token):
        self.token = token
        self.poll_conn = TgConn(token)
        self.send_conn = TgConn(token)
        self.q = queue.Queue()
        beat("tg-sender")
        threading.Thread(target=guarded("tg-sender", self._sender), daemon=True, name="tg-sender").start()

    def call(self, method, http_timeout=15, **params):
        return self.poll_conn.call(method, params, read_timeout=http_timeout)

    def send(self, chat_id, text):
        """Queue a message (split into chunks as needed). Never blocks."""
        for chunk in split_html(text):
            self.q.put((chat_id, chunk, time.time()))

    def send_now(self, chat_ids, text):
        """Blocking best-effort send on a fresh connection, for when the process is about to exit."""
        conn = TgConn(self.token, connect_timeout=4)
        for c in chat_ids:
            try:
                conn.call("sendMessage", {"chat_id": c, "text": text, "parse_mode": "HTML"},
                          read_timeout=5, attempts=2)
            except Exception as e:
                log.warning("last-words send failed: %s", e)
        conn.close()

    def _sender(self):
        while True:
            beat("tg-sender")
            try:
                item = self.q.get(timeout=30)
            except queue.Empty:
                continue
            self._deliver(*item)

    def _deliver(self, chat_id, chunk, queued_at, sleep=time.sleep, clock=time.time):
        """Send one chunk, waiting out network outages (after a power cut the internet often returns
        minutes after the host) instead of dropping alerts. Late messages say when they were raised."""
        wait = 5
        while True:
            beat("tg-sender")
            late = clock() - queued_at
            if late > self.MAX_AGE:
                log.error("dropping a message to chat %s queued %s ago", chat_id, dur(late))
                return False
            text = chunk
            if late >= self.LATE_NOTE_AFTER:
                text = "⏳ <i>raised %s, delivered %s late</i>\n%s" % (
                    time.strftime("%H:%M", time.localtime(queued_at)), dur(late), chunk)
            try:
                self.send_conn.call("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                                    "disable_web_page_preview": True})
                if late >= self.LATE_NOTE_AFTER:
                    log.info("delivered a message %s late", dur(late))
                return True
            except TelegramError as e:  # usually HTML Telegram can't parse: resend as plain text
                log.warning("message rejected (%s); resending as plain text", e)
                try:
                    self.send_conn.call("sendMessage", {"chat_id": chat_id, "text": strip_html(text)[:4000]})
                    return True
                except Exception as e2:
                    log.error("plain-text send failed: %s", e2)
                    return False
            except Exception as e:
                log.warning("send failed (%s); retrying in %ds", e, wait)
                sleep(wait)
                wait = min(wait * 2, 60)


def command_of(text):
    """'/status@MyBot gpu-1 5' -> ('/status', ['gpu-1', '5'])."""
    parts = text.strip().split()
    if not parts or not parts[0].startswith("/"):
        return None, []
    return re.sub(r"@\S+$", "", parts[0]).lower(), parts[1:]
