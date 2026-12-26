"""Notifications with rules (an add-on of its own, AGENTS.md gotcha 59).

A rule says WHEN something is worth a message - a decoded message that matches (add-ons), a recording on a frequency,
a word in a transcript, a receiver or add-on that failed - and WHERE it goes (ntfy, Telegram, a webhook, MQTT; always
also the in-app list and a toast). Nothing is sent anywhere until the user adds a channel; a message's text then
goes to that service, which the page says. Delivery is on a worker thread with short timeouts and never touches the
scanner. Secrets (tokens, passwords) live in config.json (private) and are masked towards the browser."""
from __future__ import annotations

import json
import math
import queue
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime
from typing import Callable
from urllib.parse import quote, urlencode, urlparse

from .i18n import tr
from .models import fmt_channel

MASK = "••••••••"
SECRET_KEYS = {"token", "password", "header_value", "secret"}
CHANNEL_TYPES = ("ntfy", "telegram", "webhook", "mqtt")
SOURCES = ("message", "recording", "transcript", "system")
SYSTEM_EVENTS = ("receiver_lost", "addon_failed", "disk_low", "worker_offline")
BACK_EVENTS = {"receiver_back": "receiver_lost", "worker_back": "worker_offline"}   # "...and when it is back" of a rule
IMPORTANCE = ("low", "normal", "high")           # low = always silent, high = with sound even in quiet hours
DELIVERIES = ("now", "hourly", "daily")          # hourly/daily = counted and sent as one summary
TRANSCRIPT_WAITS = (0, 60, 300, 900)             # how long a recording notice may wait for its transcript
SPEECH_PROB = 0.5                                # audio_analysis' speech probability: a logistic fit, 0.5 = its own boundary
ATTACH_LIMIT = {"telegram": 50 << 20, "ntfy": 15 << 20, "discord": 10 << 20}   # what the services accept (ntfy.sh, an unboosted Discord server)
FREQ_TOLERANCE_HZ = 4200
_RATE_PER_MINUTE = 6           # most notifications one rule may send in a minute, whatever its cooldown says
MIN_COOLDOWN_S = 30            # a rule can never be 'no limit': a busy channel or sensor would send one message per reception
_TIMEOUT_S = 10.0
_RETRY_AFTER_S = (30, 120, 600)   # a notification that did not get through is tried again after these times
_MAX_RETRYING = 50             # ...at most so many at once: a long outage must not end in a flood
# What a webhook sends: "auto" = Discord/Slack recognised by the address, otherwise our own JSON.
WEBHOOK_FORMATS = ("auto", "falconsdr", "slack", "discord", "teams", "pagerduty", "template")
PAGERDUTY_URL = "https://events.pagerduty.com/v2/enqueue"
PAGERDUTY_SEVERITIES = ("info", "warning", "error", "critical")
TEMPLATE_FIELDS = ("title", "message", "rule", "source", "frequency_mhz", "time", "event", "link", "importance", "secret")
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_]+)\s*\}\}")


# -- validation ---------------------------------------------------------------------------------------------
def _text(v, limit: int = 300) -> str:
    return str(v if v is not None else "").strip()[:limit]


def _num(v, default: float = 0.0) -> float:
    try:
        return float(str(v).replace(",", "."))
    except ValueError:
        return default


def clean_channel(raw: dict, old: dict | None = None) -> dict:
    """One channel from the browser. A secret that arrives masked is kept as it was."""
    kind = _text(raw.get("type"), 20)
    if kind not in CHANNEL_TYPES:
        raise ValueError("unknown channel type")
    s = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
    old_s = (old or {}).get("settings", {})
    out: dict = {}
    for key in ({"ntfy": ("server", "topic", "token", "priority"), "telegram": ("token", "chat_id", "api_base"),
                 "webhook": ("url", "format", "header_name", "header_value", "secret", "severity", "template"),
                 "mqtt": ("host", "port", "tls", "username", "password", "topic")}[kind]):
        value = s.get(key, "")
        if key in SECRET_KEYS:
            out[key] = old_s.get(key, "") if value == MASK else _text(value, 500)
        elif key == "tls":
            out[key] = bool(value)
        elif key in ("port", "priority"):
            out[key] = int(_num(value, 0)) or (1883 if key == "port" else 3)
        elif key == "template":
            out[key] = str(value or "").strip()[:4000]
        else:
            out[key] = _text(value, 300)
    if kind == "ntfy":
        out["server"] = out["server"] or "https://ntfy.sh"
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", out["topic"]):
            raise ValueError("ntfy: the topic is letters, digits, - and _ (up to 64)")
        out["priority"] = min(5, max(1, out["priority"]))
    if kind == "telegram":
        out["api_base"] = out["api_base"] or "https://api.telegram.org"
    if kind == "webhook":
        out["format"] = out["format"] if out["format"] in WEBHOOK_FORMATS else "auto"
        out["severity"] = out["severity"] if out["severity"] in PAGERDUTY_SEVERITIES else "warning"
        if out["format"] == "pagerduty":
            out["url"] = out["url"] or PAGERDUTY_URL
            if not out["secret"]:
                raise ValueError("PagerDuty: an integration key is needed")
        if out["format"] == "template":
            check_template(out["template"])
    if kind in ("ntfy", "webhook", "telegram"):
        url = {"ntfy": out.get("server"), "webhook": out.get("url"), "telegram": out.get("api_base")}[kind]
        if urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc:
            raise ValueError(f"{kind}: the address must start with http:// or https://")
    if kind == "webhook" and out.get("header_name"):
        if not re.fullmatch(r"[A-Za-z0-9-]+", out["header_name"]):
            raise ValueError("webhook: invalid header name")
        if any(c in out.get("header_value", "") for c in ("\r", "\n")):
            raise ValueError("webhook: invalid header value")
    if kind == "telegram":
        if not out["token"] or not out["chat_id"]:
            raise ValueError("telegram: a bot token and a chat id are needed")
    if kind == "mqtt":
        out["topic"] = out["topic"] or "falconsdr/notify"
        if not out["host"]:
            raise ValueError("mqtt: a broker address is needed")
        out["port"] = out["port"] if 0 < out["port"] < 65536 else (8883 if out["tls"] else 1883)
    return {"id": _text(raw.get("id"), 20) or secrets.token_hex(4), "type": kind, "name": _text(raw.get("name"), 60) or kind,
            "enabled": bool(raw.get("enabled", True)), "settings": out}


def parse_freqs(raw) -> list[float]:
    """Frequencies in MHz from a list or from what was typed: "121.5, 126,8; 130.875" (a decimal comma is fine)."""
    items = raw if isinstance(raw, list) else re.findall(r"\d+(?:[.,]\d+)?", str(raw or ""))
    out: list[float] = []
    for item in items:
        mhz = _num(item)
        if 0.01 <= mhz <= 10000 and mhz not in out:
            out.append(round(mhz, 6))
    return out[:30]


def clean_rule(raw: dict, channel_ids: set[str]) -> dict:
    source = _text(raw.get("source"), 20)
    if source not in SOURCES:
        raise ValueError("unknown rule source")
    words = [w.strip() for w in re.split(r"[,;\n]+", _text(raw.get("text_any"), 500)) if w.strip()][:20]
    op = raw.get("op") if raw.get("op") in ("<", ">") else "<"
    # Rules made from an example before 1.8 kept the example's hint in their name: "... (set it below)" was every notice's title.
    name = re.sub(r"\s*\([^)]*(?:below|poniżej)\)\s*$", "", _text(raw.get("name"), 80))
    wait = int(_num(raw.get("transcript_wait_s"), 0))
    out = {
        "id": _text(raw.get("id"), 20) or secrets.token_hex(4), "name": name or "Rule", "enabled": bool(raw.get("enabled", True)),
        "source": source, "channels": [c for c in raw.get("channels", []) if c in channel_ids],
        "cooldown_s": int(min(86400, max(MIN_COOLDOWN_S, _num(raw.get("cooldown_s"), 300)))),
        "addons": [a for a in raw.get("addons", []) if a in ("acars", "aprs", "vdl2", "rtl_433", "sstv", "cw", "rtty", "psk")],
        "text_any": ", ".join(words), "who": _text(raw.get("who"), 80), "label": _text(raw.get("label"), 10),
        "freqs": parse_freqs(raw["freqs"] if "freqs" in raw else [raw.get("freq_mhz")]), "folder": _text(raw.get("folder"), 80),
        "metric": _text(raw.get("metric"), 40), "op": op,
        "value": _num(raw.get("value")), "within_km": max(0.0, _num(raw.get("within_km"))),
        "event": raw.get("event") if raw.get("event") in SYSTEM_EVENTS else "receiver_lost",
        "also_back": bool(raw.get("also_back", True)), "disk_gb": min(10000.0, max(0.1, _num(raw.get("disk_gb"), 5))),
        "speech_only": bool(raw.get("speech_only", False)), "min_duration_s": min(600.0, max(0.0, _num(raw.get("min_duration_s")))),
        "attach_audio": bool(raw.get("attach_audio", False)), "transcript_wait_s": wait if wait in TRANSCRIPT_WAITS else 0,
        "importance": raw.get("importance") if raw.get("importance") in IMPORTANCE else "normal",
        "delivery": raw.get("delivery") if raw.get("delivery") in DELIVERIES else "now",
    }
    return out


def clean_options(raw: dict) -> dict:
    """The card's own settings: quiet hours, links, the time of the daily summary."""
    def hhmm(v, default):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(v or "").strip())
        return f"{int(m.group(1)):02d}:{m.group(2)}" if m and int(m.group(1)) < 24 and int(m.group(2)) < 60 else default
    link = raw.get("link") if raw.get("link") in ("auto", "custom", "off") else "auto"
    url = _text(raw.get("link_url"), 200).rstrip("/")
    seen = _text(raw.get("seen"), 200)          # set by the server (Controller.remember_address), not by the page
    if link == "custom" and (urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc):
        raise ValueError("links: the address must start with http:// or https://")
    return {"quiet": bool(raw.get("quiet", False)), "quiet_from": hhmm(raw.get("quiet_from"), "22:00"), "quiet_to": hhmm(raw.get("quiet_to"), "07:00"),
            "quiet_mode": raw.get("quiet_mode") if raw.get("quiet_mode") in ("silent", "skip") else "silent",
            "link": link, "link_url": url, "digest_at": hhmm(raw.get("digest_at"), "08:00"),
            "seen": seen if urlparse(seen).scheme in ("http", "https") else ""}


def normalize(notify) -> None:
    """Rules and channels saved by an older version get the fields this one reads; one that no longer passes stays as it was."""
    ids = {c.get("id") for c in notify.channels}
    rules = []
    for r in notify.rules:
        try:
            rules.append(clean_rule(r, ids))
        except (ValueError, TypeError, AttributeError):
            rules.append(r)
    notify.rules = rules
    notify.options = clean_options(notify.options if isinstance(notify.options, dict) else {})


def mask(channels: list[dict]) -> list[dict]:
    out = []
    for c in channels:
        s = {k: (MASK if k in SECRET_KEYS and v else v) for k, v in c.get("settings", {}).items()}
        out.append({**c, "settings": s})
    return out


# -- matching -----------------------------------------------------------------------------------------------
def _haystack(e: dict) -> str:
    parts = [e.get("summary"), e.get("text"), e.get("comment"), e.get("registration"), e.get("flight"), e.get("source"),
             e.get("model"), e.get("label"), e.get("src"), e.get("dst"), e.get("type")]
    return " ".join(str(p) for p in parts if p).lower()


def _who(e: dict) -> str:
    if e.get("kind") == "sensor":
        return f"{e.get('model', '')} #{e.get('device_id')}"
    return str(e.get("registration") or e.get("source") or e.get("src") or e.get("name") or e.get("freq_hz") or "")


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def _freq_ok(rule: dict, hz: float, folders: dict[str, list[int]]) -> bool:
    """Any of the rule's frequencies, or any channel of its Memory List folder; neither set = any frequency."""
    targets = [f * 1e6 for f in rule.get("freqs") or []]
    if rule.get("folder"):
        targets += folders.get(rule["folder"], [])
    elif not targets:
        return True
    return any(abs(hz - t) <= FREQ_TOLERANCE_HZ for t in targets)


def quality_ok(rule: dict, e: dict) -> bool:
    """A recording rule's sound checks; the event carries the library's measurement (duration, speech)."""
    if rule.get("min_duration_s") and float(e.get("duration") or 0) < rule["min_duration_s"]:
        return False
    return not rule.get("speech_only") or float(e.get("speech") or 0) >= SPEECH_PROB


def needs_quality(rule: dict) -> bool:
    return rule["source"] == "recording" and bool(rule.get("speech_only") or rule.get("min_duration_s"))


def matches(rule: dict, source: str, e: dict, home: tuple[float, float] = (0.0, 0.0), folders: dict | None = None) -> bool:
    if rule["source"] != source:
        return False
    if source == "system":
        if rule["event"] == "disk_low":
            return e.get("event") == "disk_low" and float(e.get("free_gb", 1e9)) < rule.get("disk_gb", 5)
        return e.get("event") == rule["event"] or (BACK_EVENTS.get(e.get("event")) == rule["event"] and rule.get("also_back", True))
    if source == "message":
        if rule["addons"] and e.get("addon") not in rule["addons"]:
            return False
    if not _freq_ok(rule, float(e.get("freq_hz") or 0), folders or {}):
        return False
    if source in ("message", "transcript"):
        words = [w.strip().lower() for w in rule["text_any"].split(",") if w.strip()]
        text = _haystack(e) if source == "message" else str(e.get("text", "")).lower()
        if words and not any(w in text for w in words):
            return False
    if source == "message":
        if rule["who"] and rule["who"].lower() not in " ".join(str(e.get(k, "")) for k in ("registration", "flight", "source", "src", "dst", "model", "device_id")).lower() + " " + _who(e).lower():
            return False
        if rule["label"] and str(e.get("label", "")) != rule["label"]:
            return False
        if rule["metric"]:
            value = (e.get("fields") or {}).get(rule["metric"]) if e.get("kind") == "sensor" else None
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return False
            if not (value < rule["value"] if rule["op"] == "<" else value > rule["value"]):
                return False
        if rule["within_km"]:
            lat, lon = e.get("lat"), e.get("lon")
            if lat is None or lon is None or not (home[0] or home[1]):
                return False
            if _km(home[0], home[1], float(lat), float(lon)) > rule["within_km"]:
                return False
    return True


# -- delivery -----------------------------------------------------------------------------------------------
def _contexts():
    try:
        from .digital_voice import _ssl_contexts      # the certificate fallbacks of a packaged build
        yield from _ssl_contexts()
    except Exception:  # noqa: BLE001
        yield None


class SendError(RuntimeError):
    """A refused request; ``status`` is the HTTP code (0 = no answer at all)."""
    def __init__(self, text: str, status: int = 0) -> None:
        super().__init__(text)
        self.status = status


def _post(url: str, data: bytes, headers: dict, method: str = "POST") -> None:
    request = urllib.request.Request(url, data=data, headers={"User-Agent": "FalconSDR", **headers}, method=method)
    timeout = max(_TIMEOUT_S, len(data) / 100_000)          # an attached recording on a slow uplink: 100 kB/s at worst
    error = None
    for context in _contexts():
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=context if url.startswith("https") else None) as resp:
                resp.read(2048)
            return
        except urllib.error.HTTPError as exc:
            try:
                why = exc.read(300).decode("utf-8", "replace").strip().replace("\n", " ")     # e.g. Discord: "Cannot send an empty message"
            except OSError:
                why = ""
            finally:
                exc.close()
            raise SendError(f"HTTP {exc.code}" + (f": {why[:150]}" if why else ""), exc.code) from exc
        except urllib.error.URLError as exc:
            if not isinstance(exc.reason, ssl.SSLCertVerificationError):
                raise SendError(str(exc.reason)) from exc
            error = error or exc
        except OSError as exc:              # a timeout while the body was still going out
            raise SendError(str(exc) or type(exc).__name__) from exc
    raise SendError(str(error))


def _multipart(fields: dict, file_field: str, filename: str, data: bytes, ctype: str) -> tuple[bytes, str]:
    """multipart/form-data for one file and a few text fields - all Telegram and Discord need, no dependency."""
    boundary = "falconsdr" + secrets.token_hex(12)
    out = bytearray()
    for name, value in fields.items():
        out += f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + str(value).encode("utf-8") + b"\r\n"
    out += (f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


class TooLarge(Exception):
    """An attachment over the service's limit; ``mb`` = its (estimated) size."""
    def __init__(self, size: float) -> None:
        super().__init__(f"{size / 1e6:.0f} MB")
        self.mb = size / 1e6


def audio_file(source, want_mp3: bool = False, limit: int = 0) -> tuple[str, bytes, str]:
    """(filename, bytes, MIME type) of a recording to attach; ``source`` is a path or (filename, WAV bytes).
    ``want_mp3``: a WAV goes through ffmpeg (smaller, and Telegram's player takes only MP3/M4A); without ffmpeg the
    WAV itself goes. A file is sized before it is read, never loaded whole when it cannot go anyway (gotcha 52:
    a 9.5 h recording is 850 MB): TooLarge over ``limit``. Raises OSError when the file is gone."""
    from pathlib import Path
    if isinstance(source, tuple):
        (name, data), path, size = source, None, len(source[1])
    else:
        path = Path(source)
        name, data, size = path.name, None, path.stat().st_size
    ffmpeg = None
    if want_mp3 and name.lower().endswith(".wav"):
        from .audio_transcode import ffmpeg_exe
        ffmpeg = ffmpeg_exe()
    if limit and (size / 3 if ffmpeg else size) > limit:       # a 12.5 kHz WAV is 200 kbit/s, the MP3 64 kbit/s
        raise TooLarge(size / 3 if ffmpeg else size)
    if ffmpeg:
        import subprocess
        from .audio_transcode import NO_WINDOW, system_env
        try:
            done = subprocess.run([ffmpeg, "-loglevel", "error", "-f", "wav", "-i", "pipe:0" if path is None else str(path),
                                   "-codec:a", "libmp3lame", "-b:a", "64k", "-f", "mp3", "pipe:1"],
                                  input=data, capture_output=True, timeout=120, creationflags=NO_WINDOW, env=system_env(), check=True)
            if done.stdout:
                return name[:-4] + ".mp3", done.stdout, "audio/mpeg"
        except (subprocess.SubprocessError, OSError):
            pass
        if limit and size > limit:            # the MP3 failed and the WAV itself is too big
            raise TooLarge(size)
    if data is None:
        data = path.read_bytes()
    return name, data, "audio/mpeg" if name.lower().endswith(".mp3") else "audio/wav"


def _varlen(n: int) -> bytes:
    out = bytearray()
    while True:
        digit, n = n % 128, n // 128
        out.append(digit | (128 if n else 0))
        if not n:
            return bytes(out)


def _mqtt_string(s: str) -> bytes:
    raw = s.encode("utf-8")
    return len(raw).to_bytes(2, "big") + raw


def _tls_socket(host: str, port: int):
    """A TLS connection, trying the certificate fallbacks of a packaged build when the default store does not know the broker's CA."""
    error: Exception | None = None
    for context in _contexts():
        sock = socket.create_connection((host, port), timeout=_TIMEOUT_S)
        try:
            return (context or ssl.create_default_context()).wrap_socket(sock, server_hostname=host)
        except ssl.SSLCertVerificationError as exc:
            sock.close()
            error = error or exc
        except OSError:
            sock.close()
            raise
    raise error or RuntimeError("TLS failed")


def mqtt_publish(host: str, port: int, tls: bool, username: str, password: str, topic: str, payload: bytes) -> None:
    """One QoS 0 message over MQTT 3.1.1 (CONNECT, PUBLISH, DISCONNECT) - all this needs, no dependency."""
    sock = _tls_socket(host, port) if tls else socket.create_connection((host, port), timeout=_TIMEOUT_S)
    try:
        flags = 0x02 | (0x80 if username else 0) | (0x40 if username and password else 0)
        body = _mqtt_string("MQTT") + bytes([4, flags]) + (30).to_bytes(2, "big") + _mqtt_string("falconsdr-" + secrets.token_hex(3))
        if username:
            body += _mqtt_string(username) + (_mqtt_string(password) if password else b"")
        sock.sendall(bytes([0x10]) + _varlen(len(body)) + body)
        ack = b""
        while len(ack) < 4:
            chunk = sock.recv(4 - len(ack))
            if not chunk:
                raise SendError("the broker closed the connection")
            ack += chunk
        if ack[0] != 0x20 or ack[3] != 0:
            raise RuntimeError(f"the broker refused the connection (code {ack[3] if len(ack) > 3 else '?'})")
        packet = _mqtt_string(topic) + payload
        sock.sendall(bytes([0x30]) + _varlen(len(packet)) + packet + bytes([0xE0, 0x00]))
    except OSError as exc:
        raise SendError(str(exc) or type(exc).__name__) from exc
    finally:
        sock.close()


def check_template(template: str) -> None:
    """A template must be JSON and name only known fields - a typo is reported when saving, not when an alert is lost."""
    if not template:
        raise ValueError("webhook: the JSON template is empty")
    try:
        json.loads(template)
    except ValueError as exc:
        raise ValueError(f"webhook: the template is not valid JSON ({exc})") from None
    unknown = sorted({name for name in _PLACEHOLDER.findall(template) if name not in TEMPLATE_FIELDS})
    if unknown:
        raise ValueError("webhook: unknown template field " + ", ".join("{{%s}}" % n for n in unknown))


def fill_template(template: str, values: dict):
    """Fills the parsed JSON, never the text: a quote or brace in a decoded message cannot change the JSON around it.
    A string that is only one field ("{{event}}", "{{frequency_mhz}}") becomes that value itself (object, number)."""
    def fill(node):
        if isinstance(node, dict):
            return {k: fill(v) for k, v in node.items()}
        if isinstance(node, list):
            return [fill(v) for v in node]
        if not isinstance(node, str):
            return node
        whole = _PLACEHOLDER.fullmatch(node.strip())
        if whole:
            return values.get(whole.group(1))
        return _PLACEHOLDER.sub(lambda m: "" if values.get(m.group(1)) is None else
                                (values[m.group(1)] if isinstance(values[m.group(1)], str) else json.dumps(values[m.group(1)], ensure_ascii=False)), node)
    return fill(json.loads(template))


def webhook_format(settings: dict) -> str:
    """A webhook's format with "auto" resolved: Discord and Slack are recognised by their address."""
    fmt = settings.get("format") or "auto"
    if fmt != "auto":
        return fmt
    parts = urlparse(settings.get("url", ""))
    host = (parts.hostname or "").lower()
    if (host == "discord.com" or host.endswith(".discord.com") or host in ("discordapp.com", "www.discordapp.com")) and parts.path.startswith("/api/webhooks/"):
        return "discord"
    return "slack" if host == "hooks.slack.com" else "falconsdr"


def _with_link(message: str, x: dict, angle: bool = False) -> str:
    """The message with its "listen" link on a line of its own (angle brackets keep Discord from previewing it)."""
    if not x.get("link"):
        return message
    return f"{message}\n▶ {x.get('link_label') or 'FalconSDR'}: " + (f"<{x['link']}>" if angle else x["link"])


def webhook_body(url: str, title: str, message: str, payload: dict, settings: dict | None = None, extras: dict | None = None):
    """The JSON a webhook sends, by its `format`. Discord and Slack accept only their own JSON (Discord answers 400
    "Cannot send an empty message" to anything without `content`); "auto" recognises them by the address. A decoded
    message is untrusted text, so Discord is told not to ping anybody."""
    s = {"url": url, **(settings or {})}
    x = extras or {}
    link, label = x.get("link", ""), x.get("link_label", "") or "FalconSDR"
    fmt = webhook_format(s)
    if fmt == "discord":
        body = {"content": _with_link(f"**{title}**\n{message}", x, angle=True)[:2000], "allowed_mentions": {"parse": []}}
        if x.get("silent"):
            body["flags"] = 4096          # SUPPRESS_NOTIFICATIONS: posted, but nobody's phone rings
        return body
    if fmt == "slack":            # also Mattermost, Rocket.Chat, Google Chat and Zulip's Slack-compatible webhooks
        return {"text": f"*{title}*\n{message}" + (f"\n<{link}|▶ {label}>" if link else "")}
    event = payload.get("event") or {}
    if fmt == "teams":            # a Teams "Workflows" webhook takes an Adaptive Card
        card = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4",
                "body": [{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True},
                         {"type": "TextBlock", "text": message, "wrap": True}]}
        if link:
            card["actions"] = [{"type": "Action.OpenUrl", "title": label, "url": link}]
        return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    if fmt == "pagerduty":        # Events API v2; a lost receiver/computer is one alert, resolved when it is back
        body = {"routing_key": s.get("secret", ""), "event_action": "trigger", "client": "FalconSDR",
                "payload": {"summary": f"{title}: {message}"[:1024], "source": "FalconSDR", "timestamp": now,
                            "severity": "info" if payload.get("source") == "test" else s.get("severity") or "warning",
                            "custom_details": payload}}
        kind = event.get("event", "")
        if payload.get("source") == "system" and kind in (*BACK_EVENTS, *BACK_EVENTS.values()):
            body["dedup_key"] = f"falconsdr-{BACK_EVENTS.get(kind, kind)}-{event.get('name', '')}"
            if kind in BACK_EVENTS:
                body["event_action"] = "resolve"
        if link:
            body["links"] = [{"href": link, "text": label}]
        return body
    if fmt == "template":
        freq = event.get("freq_hz")
        return fill_template(s.get("template", ""), {
            "title": title, "message": message, "rule": payload.get("rule", ""), "source": payload.get("source", ""),
            "frequency_mhz": round(freq / 1e6, 4) if freq else None, "time": now, "event": event, "secret": s.get("secret", ""),
            "link": link, "importance": x.get("importance", "normal")})
    return {"title": title, "message": message, **payload, **({"link": link} if link else {})}


def _ntfy_priority(base: int, x: dict) -> int:
    if x.get("silent"):
        return min(base, 2)               # ntfy "low": no sound, no vibration
    return max(base, 4) if x.get("importance") == "high" else base


def _attach_target(channel: dict) -> str:
    """Which service an attached recording would go to ("" = this channel carries only text and the link)."""
    if channel["type"] == "webhook":
        return "discord" if webhook_format(channel["settings"]) == "discord" else ""
    return channel["type"] if channel["type"] in ATTACH_LIMIT else ""


def _send_audio(target: str, channel: dict, title: str, message: str, payload: dict, x: dict, file: tuple[str, bytes, str]) -> None:
    s = channel["settings"]
    name, data, ctype = file
    if target == "telegram":
        method, field = ("sendAudio", "audio") if ctype == "audio/mpeg" else ("sendDocument", "document")
        fields = {"chat_id": s["chat_id"], "caption": f"{title}\n{_with_link(message, x)}"[:1024],
                  "disable_notification": "true" if x.get("silent") else "false"}
        if field == "audio":
            fields.update(title=title[:60], performer="FalconSDR")
        body, ctype_body = _multipart(fields, field, name, data, ctype)
        _post(f"{s['api_base'].rstrip('/')}/bot{s['token']}/{method}", body, {"Content-Type": ctype_body})
    elif target == "ntfy":
        # A file is published with PUT and the text goes in the query string (any language, no header encoding).
        q = {"title": title, "message": message[:3000], "priority": _ntfy_priority(s["priority"], x), "tags": "satellite_antenna", "filename": name}
        if x.get("link"):
            q.update(click=x["link"], actions=f"view, {x.get('link_label') or 'FalconSDR'}, {x['link']}")
        headers = {"Authorization": f"Bearer {s['token']}"} if s.get("token") else {}
        _post(f"{s['server'].rstrip('/')}/{s['topic']}?{urlencode(q)}", data, headers, method="PUT")
    else:                         # Discord
        body, ctype_body = _multipart({"payload_json": json.dumps(webhook_body(s["url"], title, message, payload, s, x), ensure_ascii=False)},
                                      "files[0]", name, data, ctype)
        _post(s["url"], body, {"Content-Type": ctype_body})


def _send_text(channel: dict, title: str, message: str, payload: dict, x: dict) -> None:
    s = channel["settings"]
    kind = channel["type"]
    if kind == "ntfy":
        body = {"topic": s["topic"], "title": title, "message": message, "priority": _ntfy_priority(s["priority"], x), "tags": ["satellite_antenna"]}
        if x.get("link"):
            body["click"] = x["link"]
            body["actions"] = [{"action": "view", "label": x.get("link_label") or "FalconSDR", "url": x["link"]}]
        headers = {"Content-Type": "application/json"}
        if s.get("token"):
            headers["Authorization"] = f"Bearer {s['token']}"
        _post(s["server"].rstrip("/") + "/", json.dumps(body).encode(), headers)
    elif kind == "telegram":
        _post(f"{s['api_base'].rstrip('/')}/bot{s['token']}/sendMessage",
              json.dumps({"chat_id": s["chat_id"], "text": f"{title}\n{_with_link(message, x)}"[:4096], "disable_notification": bool(x.get("silent")),
                          "link_preview_options": {"is_disabled": True}}).encode(), {"Content-Type": "application/json"})
    elif kind == "webhook":
        headers = {"Content-Type": "application/json"}
        if s.get("header_name"):
            headers[s["header_name"]] = s.get("header_value", "")
        _post(s["url"], json.dumps(webhook_body(s["url"], title, message, payload, s, x), ensure_ascii=False).encode("utf-8"), headers)
    elif kind == "mqtt":
        extra = {"link": x["link"]} if x.get("link") else {}
        mqtt_publish(s["host"], s["port"], s["tls"], s.get("username", ""), s.get("password", ""), s["topic"],
                     json.dumps({"title": title, "message": message, **payload, **extra, "importance": x.get("importance", "normal")},
                                ensure_ascii=False).encode("utf-8"))


def send(channel: dict, title: str, message: str, payload: dict, extras: dict | None = None) -> str:
    """Delivers one notification; raises SendError/RuntimeError with a short reason. Returns "" or why the recording
    in ``extras["audio"]`` (a path, or (name, bytes) for the test) did not go with it - the text went anyway."""
    x = extras or {}
    target = _attach_target(channel) if x.get("audio") else ""
    note = ""
    if target:
        try:
            file = audio_file(x["audio"], want_mp3=True, limit=ATTACH_LIMIT[target])
            if len(file[1]) > ATTACH_LIMIT[target]:
                note = tr("recording too large to attach ({mb} MB)").format(mb=f"{len(file[1]) / 1e6:.0f}")
            else:
                try:
                    _send_audio(target, channel, title, message, payload, x, file)
                    return ""
                except SendError as exc:
                    if not 400 <= exc.status < 500:          # the service is down: the text would not get through either
                        raise
                    note = tr("the service refused the recording ({why})").format(why=str(exc)[:100])
        except TooLarge as exc:
            note = tr("recording too large to attach ({mb} MB)").format(mb=f"{exc.mb:.0f}")
        except OSError:
            note = tr("the recording is no longer there")
    _send_text(channel, title, message, payload, x)
    return note


def is_temporary(exc: Exception) -> bool:
    """No answer, "too many requests" or trouble on the service's side - not a refusal, which would only be repeated."""
    if isinstance(exc, SendError):
        return exc.status in (0, 408, 429) or exc.status >= 500
    return isinstance(exc, OSError)


def in_quiet_hours(options: dict, now: datetime | None = None) -> bool:
    if not options.get("quiet"):
        return False
    t = (now or datetime.now()).strftime("%H:%M")
    start, end = options.get("quiet_from", "22:00"), options.get("quiet_to", "07:00")
    return start <= t < end if start <= end else (t >= start or t < end)


def place(freq_hz: float, name: str = "") -> str:
    return f"{name} · {fmt_channel(freq_hz)} MHz" if name else f"{fmt_channel(freq_hz)} MHz"


def preview(rule: dict, history: list[tuple[float, dict]], home=(0.0, 0.0), folders: dict | None = None) -> dict:
    """What a rule would have done with past events ((unix time, event), oldest first): how many matched and how many
    notices that would have been after the cooldown and the per-minute limit (quiet hours left out)."""
    matched = sent = 0
    examples: list[dict] = []
    last: dict = {}
    minute: deque = deque()
    for ts, e in history:
        if not matches(rule, rule["source"], e, home, folders) or (rule["source"] == "recording" and not quality_ok(rule, e)):
            continue
        matched += 1
        key = _who(e) or e.get("event", "")
        while minute and ts - minute[0] > 60:
            minute.popleft()
        if ts - last.get(key, -1e12) < rule["cooldown_s"] or len(minute) >= _RATE_PER_MINUTE:
            continue
        last[key] = ts
        minute.append(ts)
        sent += 1
        examples.append({"ts": ts, "text": str(e.get("summary") or e.get("text") or "")[:160], "rel": e.get("rel", "")})
    return {"matched": matched, "sent": sent if rule.get("delivery", "now") == "now" else 0, "examples": examples[-5:][::-1]}


class Notifier:
    """Rules -> notices -> channels. Engine, decoder and library threads only hand events in; recordings wait on the
    notifier's own timer thread (sound check, transcript), sending happens on its worker thread."""

    def __init__(self, config, home: Callable[[], tuple[float, float]] = lambda: (0.0, 0.0), sender=send, *,
                 folders: Callable[[], dict] = dict, link_base: Callable[[], tuple[str, str]] = lambda: ("", ""),
                 recording_info: Callable[[str, bool], dict] | None = None, transcriber_ready: Callable[[], bool] = lambda: False,
                 probe: Callable[[], dict] | None = None, state_file=None):
        self._config = config
        self._home = home
        self._send = sender
        self._folders = folders
        self._link_base = link_base
        self._recording_info = recording_info
        self._transcriber_ready = transcriber_ready
        self._probe = probe
        self._state_file = state_file
        self._lock = threading.Lock()
        self._cooldown: dict[tuple, float] = {}
        self._held: dict[tuple, int] = {}      # matches swallowed per (rule, who) since its last notice
        self._rate: dict[str, deque] = {}
        self._counts: dict[str, list] = {}     # rule id -> [day, matched, sent]
        self._pending: dict[str, list] = {}    # recording (relative path) -> notices waiting for its transcript
        self._workers_seen: dict[str, bool] = {}
        self.recent: deque[dict] = deque(maxlen=100)
        self._seq = int(time.time() * 1000)          # same reason as EventHub ids: one number line across restarts
        self._queue: queue.Queue = queue.Queue()
        self._jobs: queue.Queue = queue.Queue()
        self._retrying = 0
        self._digest, self._last_hour, self._last_day = self._load_digest()
        self._digest_dirty = False
        threading.Thread(target=self._worker, daemon=True, name="notifier").start()
        threading.Thread(target=self._timer, daemon=True, name="notifier-timer").start()

    @property
    def seq(self) -> int:
        return self._seq

    # -- inputs ------------------------------------------------------------------------------------------------
    def on_message(self, event: dict) -> None:
        self._dispatch("message", event)

    def on_recording(self, freq_hz: int, name: str, path: str, rel: str = "") -> None:
        self._dispatch("recording", {"freq_hz": freq_hz, "name": name, "abs_path": path, "rel": rel, "summary": place(freq_hz, name)})

    def on_transcript(self, freq_hz: int, text: str, path: str, rel: str = "", status: str = "ok", name: str = "") -> None:
        """Every finished transcription (any status): it releases the recording notices waiting for it, and a real
        text is an event of its own for the transcript rules."""
        with self._lock:
            waiting = self._pending.pop(rel, []) if rel else []
        spoken = status in ("ok", "low_confidence") and bool(text)
        for rule, source, event, held, _deadline in waiting:
            event["transcript_status"] = status
            if spoken:
                event["transcript"] = text
            self._fire(rule, source, event, held)
        if spoken:
            self._dispatch("transcript", {"freq_hz": freq_hz, "text": text, "name": name, "abs_path": path, "rel": rel,
                                          "summary": f"{place(freq_hz, name)}: {text[:200]}"})

    def on_system(self, event: str, detail: str, name: str = "") -> None:
        self._dispatch("system", {"event": event, "summary": detail, "name": name})

    # -- rules ----------------------------------------------------------------------------------------------------
    def _dispatch(self, source: str, event: dict) -> None:
        cfg = self._config.notify
        if not cfg.enabled:
            return
        try:
            rules = [r for r in cfg.rules if r.get("enabled") and r.get("source") == source]
            folders = self._folders() if any(r.get("folder") for r in rules) else {}
            for rule in rules:
                if not matches(rule, source, event, self._home(), folders):
                    continue
                if source == "recording":
                    self._jobs.put((rule, source, dict(event)))      # sound check / transcript: never on the engine's thread
                else:
                    self._admit(rule, source, dict(event))
        except Exception:  # noqa: BLE001 - a bad rule must never reach the decoder that called us
            import traceback
            traceback.print_exc()

    def _prepare(self, rule: dict, source: str, event: dict) -> None:
        if needs_quality(rule):
            info = self._recording_info(event["abs_path"], True) if self._recording_info else {}
            event.update(info or {})
            if not quality_ok(rule, event):
                return
        self._admit(rule, source, event)

    def _admit(self, rule: dict, source: str, event: dict) -> None:
        repeated = event.get("event") == "disk_low"      # re-checked every minute: counted only when let through
        if not repeated:
            self._count(rule["id"], 1, 0)
        if rule.get("delivery", "now") != "now" and source != "system":
            self._add_to_digest(rule, source, event)
            return
        held = self._allowed(rule, event)
        if held is None:
            return
        if repeated:
            self._count(rule["id"], 1, 0)
        wait = rule.get("transcript_wait_s", 0) if source == "recording" else 0
        if wait and event.get("rel") and self._transcriber_ready():
            known = self._recording_info(event["abs_path"], False) if self._recording_info else {}
            if known.get("transcript_status"):          # already transcribed (a fast computer, a short recording)
                event["transcript_status"] = known["transcript_status"]
                if known.get("transcript"):
                    event["transcript"] = known["transcript"]
            else:
                with self._lock:
                    self._pending.setdefault(event["rel"], []).append((rule, source, event, held, time.monotonic() + wait))
                return
        self._fire(rule, source, event, held)

    def _allowed(self, rule: dict, event: dict) -> int | None:
        """None = swallowed (counted, mentioned in the next notice); else how many matches were swallowed since the last one."""
        now = time.monotonic()
        with self._lock:
            key = (rule["id"], _who(event) or "", event.get("event", ""))
            recent = self._rate.setdefault(rule["id"], deque())
            while recent and now - recent[0] > 60:
                recent.popleft()
            if now - self._cooldown.get(key, -1e9) < rule["cooldown_s"] or len(recent) >= _RATE_PER_MINUTE:
                self._held[key] = self._held.get(key, 0) + 1
                return None
            recent.append(now)
            self._cooldown[key] = now
            if len(self._cooldown) > 5000:
                self._cooldown = {k: v for k, v in self._cooldown.items() if now - v < 86400}
                self._held = {k: v for k, v in self._held.items() if k in self._cooldown}
            return self._held.pop(key, 0)

    def _count(self, rule_id: str, matched: int, sent: int) -> None:
        day = time.strftime("%Y-%m-%d")
        with self._lock:
            c = self._counts.get(rule_id)
            if c is None or c[0] != day:
                c = self._counts[rule_id] = [day, 0, 0]
            c[1] += matched
            c[2] += sent

    def counts(self) -> dict:
        day = time.strftime("%Y-%m-%d")
        with self._lock:
            return {rid: {"matched": c[1], "sent": c[2]} for rid, c in self._counts.items() if c[0] == day}

    def _link(self, source: str, event: dict) -> tuple[str, str]:
        base, label = self._link_base()
        if not base:
            return "", ""
        if source in ("recording", "transcript") and event.get("rel"):
            return f"{base}/#/recordings?play={quote(event['rel'], safe='')}", label
        return f"{base}/#/{'messages' if source == 'message' else 'listen'}", label

    def _fire(self, rule: dict, source: str, event: dict, held: int = 0) -> None:
        title = rule["name"]
        message = str(event.get("summary") or event.get("text") or "")[:500]
        if source == "message" and event.get("freq_hz") and fmt_channel(event["freq_hz"]) not in message:
            message = f"{message}  ({fmt_channel(event['freq_hz'])} MHz)"
        if source == "recording" and event.get("duration"):
            message += f" · {event['duration']:.0f} s"
        if event.get("transcript"):
            message += "\n" + tr("Transcript") + ": " + str(event["transcript"])[:600]
        elif (source == "recording" and rule.get("transcript_wait_s") and event.get("rel") and not event.get("transcript_status")
              and self._transcriber_ready()):
            message += "\n" + tr("(no transcript in time)")
        if held:
            message += "  " + tr("(+{n} more since the last notice)").format(n=held)
        importance = rule.get("importance", "normal")
        options = self._config.notify.options or {}
        quiet = importance != "high" and in_quiet_hours(options)
        link, label = self._link(source, event)
        extras = {"link": link, "link_label": label, "importance": importance, "silent": importance == "low" or quiet,
                  "audio": event.get("abs_path") if rule.get("attach_audio") and source in ("recording", "transcript") else None}
        skip = quiet and options.get("quiet_mode") == "skip"
        with self._lock:
            self._seq += 1
            item = {"id": self._seq, "ts": round(time.time(), 1), "rule": rule["name"], "rule_id": rule["id"], "title": title,
                    "message": message, "source": source, "link": link, "audio": bool(extras["audio"]), "quiet": skip, "results": {}}
            self.recent.append(item)
        if skip:
            return
        self._count(rule["id"], 0, 1)
        channels = {c["id"]: c for c in self._config.notify.channels if c.get("enabled")}
        payload = {"rule": rule["name"], "source": source, "event": {k: v for k, v in event.items() if k not in ("path", "abs_path")}}
        for cid in rule["channels"]:
            if cid in channels:
                self._queue.put((item, channels[cid], payload, extras, 0))

    # -- summaries ----------------------------------------------------------------------------------------------
    def _add_to_digest(self, rule: dict, source: str, event: dict) -> None:
        who = (place(event["freq_hz"], event.get("name", "")) if source in ("recording", "transcript") and event.get("freq_hz")
               else _who(event) or str(event.get("summary", ""))[:40])
        value = (event.get("fields") or {}).get(rule.get("metric")) if rule.get("metric") else None
        with self._lock:
            d = self._digest.setdefault(rule["id"], {"count": 0, "who": {}, "min": None, "max": None})
            d["count"] += 1
            if who and (who in d["who"] or len(d["who"]) < 200):
                d["who"][who] = d["who"].get(who, 0) + 1
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                d["min"] = value if d["min"] is None else min(d["min"], value)
                d["max"] = value if d["max"] is None else max(d["max"], value)
            self._digest_dirty = True

    def _digest_line(self, rule: dict, d: dict) -> str:
        top = sorted(d["who"].items(), key=lambda kv: -kv[1])[:5]
        line = f"{rule['name']}: {d['count']}×"
        if top:
            line += " - " + ", ".join(f"{w} ×{n}" if n > 1 else w for w, n in top)
        if d.get("min") is not None:
            line += " " + tr("(from {lo} to {hi})").format(lo=d["min"], hi=d["max"])
        return line

    def _flush_digest(self, kind: str, title: str) -> bool:
        """Sends the summary of every rule delivered as `kind`; False = quiet hours hold it back."""
        options = self._config.notify.options or {}
        quiet = in_quiet_hours(options)
        if quiet and options.get("quiet_mode") == "skip":
            return False
        rules = {r["id"]: r for r in self._config.notify.rules if r.get("delivery") == kind and r.get("enabled")}
        with self._lock:
            due = [(rules[rid], self._digest.pop(rid)) for rid in list(self._digest) if rid in rules]
            for rid in [rid for rid in self._digest if not any(r["id"] == rid for r in self._config.notify.rules)]:
                self._digest.pop(rid)          # a deleted rule
            self._digest_dirty = True
        if not due:
            return True
        by_channel: dict[str, list[str]] = {}
        for rule, d in due:
            for cid in rule["channels"]:
                by_channel.setdefault(cid, []).append(self._digest_line(rule, d))
        base, label = self._link_base()
        extras = {"link": base and f"{base}/#/recordings", "link_label": label, "importance": "normal", "silent": quiet, "audio": None}
        with self._lock:
            self._seq += 1
            item = {"id": self._seq, "ts": round(time.time(), 1), "rule": title, "rule_id": "", "title": title,
                    "message": "\n".join(self._digest_line(r, d) for r, d in due), "source": "summary", "link": extras["link"],
                    "audio": False, "quiet": False, "results": {}}
            self.recent.append(item)
        channels = {c["id"]: c for c in self._config.notify.channels if c.get("enabled")}
        for cid, lines in by_channel.items():
            if cid in channels:
                self._queue.put((item, channels[cid], {"rule": title, "source": "summary", "event": {}}, {**extras, "text": "\n".join(lines)}, 0))
        return True

    def _maybe_digest(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        hour, day = now.strftime("%Y-%m-%d %H"), now.strftime("%Y-%m-%d")
        if hour != self._last_hour and self._flush_digest("hourly", tr("Summary of the last hour")):
            self._last_hour = hour
            self._digest_dirty = True
        at = (self._config.notify.options or {}).get("digest_at", "08:00")
        if day != self._last_day and now.strftime("%H:%M") >= at and self._flush_digest("daily", tr("Daily summary")):
            self._last_day = day
            self._digest_dirty = True

    def _load_digest(self) -> tuple[dict, str, str]:
        now = datetime.now()
        hour, day = now.strftime("%Y-%m-%d %H"), now.strftime("%Y-%m-%d")
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8")) if self._state_file else {}
        except (OSError, ValueError):
            raw = {}
        return raw.get("rules", {}) if isinstance(raw.get("rules"), dict) else {}, raw.get("last_hour", hour), raw.get("last_day", day)

    def _save_digest(self) -> None:
        if self._state_file is None:
            return
        with self._lock:
            data = json.dumps({"rules": self._digest, "last_hour": self._last_hour, "last_day": self._last_day}, ensure_ascii=False)
            self._digest_dirty = False
        try:
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(data, encoding="utf-8")
            tmp.replace(self._state_file)
        except OSError:
            pass

    # -- the timer thread: recordings being checked, transcripts not coming, system checks, summaries -----------
    def _timer(self) -> None:
        last_probe = last_save = 0.0
        while True:
            try:
                job = self._jobs.get(timeout=1.0)
            except queue.Empty:
                job = None
            try:
                if job is not None:
                    try:
                        self._prepare(*job)
                    finally:
                        self._jobs.task_done()
                now = time.monotonic()
                self._expire_waits(now)
                if self._probe is not None and now - last_probe >= 60:
                    last_probe = now
                    self._check_system()
                if self._config.notify.enabled:
                    self._maybe_digest()
                if self._digest_dirty and now - last_save >= 60:
                    last_save = now
                    self._save_digest()
            except Exception:  # noqa: BLE001 - one bad recording or probe must not end the thread
                import traceback
                traceback.print_exc()

    def settle(self) -> None:
        """Waits until every recording handed in has been checked (tests; the preview of a rule)."""
        self._jobs.join()

    def _expire_waits(self, now: float) -> None:
        with self._lock:
            late = [(rel, w) for rel, ws in self._pending.items() for w in ws if w[4] <= now]
            for rel, w in late:
                self._pending[rel].remove(w)
                if not self._pending[rel]:
                    del self._pending[rel]
        for _rel, (rule, source, event, held, _deadline) in late:
            self._fire(rule, source, event, held)

    def _check_system(self) -> None:
        info = self._probe() or {}
        free = info.get("disk_free_gb")
        if free is not None:
            self._dispatch("system", {"event": "disk_low", "free_gb": free, "name": "disk",
                                      "summary": tr("Only {gb} GB left on the recordings disk.").format(gb=f"{free:.1f}")})
        workers = info.get("workers") or {}
        for name, online in workers.items():
            before = self._workers_seen.get(name)
            if before is True and not online:
                self.on_system("worker_offline", tr("The computer {name} stopped responding - nothing is transcribed there.").format(name=name), name)
            elif before is False and online:
                self.on_system("worker_back", tr("The computer {name} is back.").format(name=name), name)
        self._workers_seen = dict(workers)

    # -- sending ------------------------------------------------------------------------------------------------
    def _worker(self) -> None:
        while True:
            item, channel, payload, extras, tries = self._queue.get()
            name = channel["name"]
            if tries:
                with self._lock:
                    self._retrying -= 1
                # The channel as it is now: corrected in the meantime, switched off or removed.
                now = next((c for c in self._config.notify.channels if c.get("id") == channel.get("id")), None)
                if now is None or not now.get("enabled") or not self._config.notify.enabled:
                    with self._lock:
                        item["results"][name] = item["results"].get(name, "").replace("retry: ", "error: ", 1)
                    continue
                channel = now
            try:
                note = self._send(channel, item["title"], extras.get("text") or item["message"], payload, extras)
                status = f"ok: {note}" if note else "ok"
            except Exception as exc:  # noqa: BLE001
                status = f"error: {exc}"
                if is_temporary(exc) and tries < len(_RETRY_AFTER_S):
                    with self._lock:
                        again = self._retrying < _MAX_RETRYING
                        self._retrying += again
                    if again:
                        status = f"retry: {exc}"
                        later = threading.Timer(_RETRY_AFTER_S[tries], self._queue.put, [(item, channel, payload, extras, tries + 1)])
                        later.daemon = True
                        later.start()
            with self._lock:
                item["results"][name] = status

    def test(self, channel: dict) -> str:
        """Sends a test message right now (with a short tone where the channel takes recordings, and the link when
        links are on); returns "" or the reason it failed - or why only the text went."""
        base, label = self._link_base()
        extras = {"link": base and f"{base}/#/listen", "link_label": label, "importance": "normal", "silent": False,
                  "audio": ("falconsdr-test.wav", _test_tone()) if _attach_target(channel) else None}
        try:
            note = self._send(channel, "FalconSDR", tr("Test notification - it works."), {"rule": "test", "source": "test"}, extras)
            return tr("The text arrived, but {why}.").format(why=note) if note else ""
        except Exception as exc:  # noqa: BLE001
            return str(exc)

    def since(self, after: int = 0) -> list[dict]:
        with self._lock:
            return [{**i, "results": dict(i["results"])} for i in self.recent if i["id"] > after]      # the worker still fills results


def _test_tone() -> bytes:
    """One second of a soft 1 kHz beep as a WAV: what "Send a test" attaches, so the attachment is tested too."""
    import io
    import wave
    rate = 12500
    frames = b"".join(int(6000 * math.sin(2 * math.pi * 1000 * i / rate) * min(1.0, i / 400, (rate - i) / 400)).to_bytes(2, "little", signed=True)
                      for i in range(rate))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return buf.getvalue()
