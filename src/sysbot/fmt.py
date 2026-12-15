"""Small formatting helpers shared by rendering, alerts and Telegram."""
import html
import re

GiB = 2**30


def esc(s):
    """Escape text for Telegram's HTML parse mode."""
    return html.escape(str(s), quote=False)


def strip_html(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s))


def gib(b, digits=1):
    if b is None:
        return "?"
    if abs(b) >= 1024 * GiB:
        return "%.*fT" % (digits, b / 1024 / GiB)
    if abs(b) >= GiB:
        return "%.*fG" % (digits, b / GiB)
    return "%dM" % round(b / 2**20)


def dur(s):
    s = int(max(0, s))
    if s < 60:
        return "%ds" % s
    if s < 3600:
        return "%dm" % (s // 60)
    if s < 86400:
        return "%dh%02dm" % (s // 3600, s % 3600 // 60)
    return "%dd%02dh" % (s // 86400, s % 86400 // 3600)


def bar(pct, width=10):
    pct = max(0.0, min(100.0, pct or 0.0))
    full = int(round(pct / 100 * width))
    return "█" * full + "░" * (width - full)


def short(s, n):
    s = str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def split_html(text, limit=3900):
    """Split a message on line boundaries to fit Telegram's 4096-char limit, closing and reopening
    <pre> blocks across chunks so every chunk is valid HTML."""
    if len(text) <= limit:
        return [text]
    chunks, cur, in_pre = [], "", False
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit and cur:
            chunks.append(cur + ("</pre>" if in_pre else ""))
            cur = "<pre>" if in_pre else ""
        cur += ("\n" if cur and cur != "<pre>" else "") + line[:limit]
        if "<pre>" in line or "</pre>" in line:
            in_pre = line.rfind("<pre>") > line.rfind("</pre>")
    if cur:
        chunks.append(cur)
    return chunks
