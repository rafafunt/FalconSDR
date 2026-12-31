"""HTTP layer of the web UI: static files + a small JSON API over
controller.Controller, the live-audio stream, recording downloads (with
Range, so the browser's <audio> can seek) and the worker protocol (see
worker.py). Python's standard library only.

Auth: an optional shared password ("access token", Settings → Access). Off
by default - anyone who can reach the server can use it. When set, the
browser gets it once (login form, or ``#token=`` in the URL main.py opens)
and keeps it in an HttpOnly, SameSite=Strict cookie; workers send it as a
Bearer token.
"""
from __future__ import annotations

import hmac
import re
import json
import mimetypes
import os
import platform
import queue
import secrets
import socket
import sys
import threading
import time
import traceback
import zipfile
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen

from .. import autostart, digital_voice, i18n, military_presets, sdr_probe
from ..addons import install as installer
from ..addons.external import list_rtl433_protocols, list_wmbus_drivers
from ..addons.manager import mask_options
from ..addons.sensors import metrics as sensor_metrics
from ..config import AppConfig
from ..controller import Controller, _opt_float, channel_dict, channel_from_dict
from ..military_presets import BandPreset
from ..models import BlacklistEntry

STATIC_DIR = Path(__file__).resolve().parent / "static"
_COOKIE = "sst"
_MAX_JSON = 32 * 1024 * 1024
_KEEPALIVE_S = 5.0
_LOGIN_FAIL_DELAY_S = 1.0  # see GuessBrake
_MAX_WAITING_GUESSES = 20
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_LOOPBACK_IPS = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def _host_without_port(host_header: str) -> str:
    h = host_header.strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[:end + 1] if end != -1 else h
    return h.rsplit(":", 1)[0]


def may_change_command_line(token: str, client_ip: str) -> bool:
    """A program path plus arguments is a command line: only this computer, or somebody who has the access password."""
    return bool(token) or client_ip in _LOOPBACK_IPS


_TAP_STALL_S = 10.0  # a click-to-listen stream nobody reads for this long is a phone that lost its connection
_KEEPALIVE = bytes(250)  # 10 ms of silence at 12.5 kHz/16-bit: keeps idle streams alive, detects dead ones


def _drop_when_unread(conn: socket.socket) -> None:
    """Makes writing to a vanished listener fail within seconds: a click-to-listen stream keeps the scanner on one
    window, and TCP alone would keep trying for many minutes (a small buffer, so that it fills up soon)."""
    try:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32 * 1024)
        if hasattr(socket, "TCP_USER_TIMEOUT"):  # Linux: also while there is only a keepalive now and then
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, int(_TAP_STALL_S * 1000))
    except OSError:
        pass
    conn.settimeout(_TAP_STALL_S)


class App:
    """What the handler serves. ``mode``: "local" (this computer scans),
    "server" (same, reachable over the network) or "client" (this computer
    only works for another server - no controller, just a status page;
    ``worker`` is that worker). ``on_switch`` re-execs main.py after the
    mode changed (connect / disconnect)."""

    def __init__(self, config: AppConfig, controller: Optional[Controller], token: str, mode: str,
                 on_switch: Optional[Callable[[], None]] = None, worker: Any = None,
                 on_quit: Optional[Callable[[], None]] = None) -> None:
        self.config = config
        self.controller = controller
        self.token = token
        self.mode = mode
        self.on_switch = on_switch
        self.worker = worker
        self.on_quit = on_quit  # "Quit" in the UI - local/client mode only (a server is stopped by systemd)


class TooManyGuesses(Exception):
    pass


class GuessBrake:
    """Passwords from one address are checked one at a time, and a wrong one holds up the next: with the delay alone, a
    guesser simply asked a hundred times at once. The right one waits its turn too, or its quick answer would give it away."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._turns: dict[str, list] = {}      # address -> [its lock, how many are using or waiting for it]

    def check(self, address: str, supplied: str, password: str) -> bool:
        if not supplied:
            return False                       # not a guess: a page that has not logged in yet
        with self._lock:
            turn = self._turns.setdefault(address, [threading.Lock(), 0])
            if turn[1] >= _MAX_WAITING_GUESSES:
                raise TooManyGuesses
            turn[1] += 1
        try:
            with turn[0]:
                ok = hmac.compare_digest(supplied.encode(), password.encode())
                if not ok:
                    time.sleep(_LOGIN_FAIL_DELAY_S)
                return ok
        finally:
            with self._lock:
                turn[1] -= 1
                if not turn[1]:
                    self._turns.pop(address, None)


def _qs(query: dict, name: str, default: Any = None) -> Any:
    values = query.get(name)
    return values[0] if values else default


def list_dirs(path: str) -> dict:
    """Folder browser for the recordings-folder picker: the browser can't
    pick a folder on the scanning machine itself (server mode, phones). A
    not-yet-created path opens at its nearest existing parent."""
    current = Path(path).expanduser() if path.strip() else Path.home()
    while not current.is_dir() and current.parent != current:
        current = current.parent
    if not current.is_dir():
        current = Path.home()
    current = current.resolve()
    try:
        names = sorted((e.name for e in os.scandir(current) if e.is_dir() and not e.name.startswith((".", "$"))), key=str.lower)
        dirs = [{"name": n, "path": str(current / n)} for n in names]
    except OSError:
        dirs = []
    listdrives = getattr(os, "listdrives", None)  # Windows, Python 3.12+
    return {
        "path": str(current),
        "parent": str(current.parent) if current.parent != current else None,
        "dirs": dirs,
        "roots": listdrives() if listdrives else ["/"],
    }


def make_handler(app: App):
    ctl = app.controller
    lib = ctl.library if ctl is not None else None
    cfg = app.config
    # Prepared ZIP downloads: token -> (files, made at). The ids go in a POST body (a selection can be tens of
    # thousands, far beyond a URL); the download itself is a plain GET the browser can save.
    zip_jobs: dict[str, tuple[list[Path], float]] = {}
    zip_lock = threading.Lock()
    brake = GuessBrake()

    class Handler(BaseHTTPRequestHandler):
        server_version = "FalconSDR/2"

        # -- plumbing -----------------------------------------------------
        def log_message(self, _format: str, *_args: object) -> None:
            return

        def _token_ok(self) -> bool:
            if not app.token:
                return True
            supplied = ""
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                supplied = auth[7:]
            else:
                cookie = SimpleCookie(self.headers.get("Cookie", ""))
                if _COOKIE in cookie:
                    supplied = unquote(cookie[_COOKIE].value)
            return brake.check(self.client_address[0], supplied, app.token)

        def _send(self, status: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, value: Any, status: int = 200, extra: Optional[dict] = None) -> None:
            self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", extra)

        def _error(self, status: int, message: str) -> None:
            self._json({"error": message}, status)

        def _body(self) -> Any:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > _MAX_JSON:
                raise ValueError("Request too large")
            raw = self.rfile.read(length) if length else b""
            return json.loads(raw or b"{}")

        def _note_address(self) -> None:
            """The address another device opened the Notifications page at (not this computer): notification links use
            it - a machine in several networks cannot tell which one the phone is in. Only there, not on every request:
            two devices on two addresses polling would flip it (and write config.json) several times a second."""
            host = self.headers.get("Host", "")
            if (app.controller is None or app.mode != "server" or self.client_address[0] in _LOOPBACK_IPS
                    or _host_without_port(host) in _LOOPBACK_HOSTS or not re.fullmatch(r"[A-Za-z0-9.\-]+(:\d{1,5})?|\[[0-9a-fA-F:]+\](:\d{1,5})?", host)):
                return
            scheme = "https" if self.headers.get("X-Forwarded-Proto") == "https" else "http"
            app.controller.remember_address(f"{scheme}://{host}")

        def _route(self, method: str) -> None:
            url = urlparse(self.path)
            path, query = url.path, parse_qs(url.query)
            try:
                if (app.mode in ("local", "client") and not app.token
                        and _host_without_port(self.headers.get("Host", "")) not in _LOOPBACK_HOSTS):
                    return self._error(403, "Forbidden")  # localhost-only UI: refuse DNS-rebinding hosts (client mode holds the server's password)
                if cfg.local_only and (self.client_address[0] not in _LOOPBACK_IPS or "X-Forwarded-For" in self.headers):
                    # The settings file was lost, and the password with it: nobody else in the network gets in unasked.
                    return self._send(403, i18n.tr("The settings of this receiver were lost, and its password with them. Open this page on the "
                                                   "receiver itself (http://127.0.0.1:{port}) and set the password again in Settings → Access - or type it as "
                                                   "\"access_token\" into config.json there and restart FalconSDR.")
                                      .format(port=self.server.server_address[1]).encode("utf-8"), "text/plain; charset=utf-8")
                if method in ("POST", "PUT") and self.headers.get("X-FalconSDR") != "1":
                    # A custom header forces a CORS preflight this server never
                    # answers, so other websites can't trigger actions (CSRF).
                    return self._error(403, "Forbidden")
                if not path.startswith("/api/"):
                    return self._static(path)
                if path in ("/api/session", "/api/login", "/api/logout", "/api/i18n"):
                    return self._public(method, path, query)
                if not self._token_ok():
                    return self._error(401, "Unauthorized")
                if app.mode == "client" and not path.startswith("/api/client/"):
                    return self._error(404, "Not found")
                handler = ROUTES.get((method, path))
                if handler is None:
                    return self._error(404, "Not found")
                handler(self, query)
            except TooManyGuesses:
                self._error(429, i18n.tr("Too many wrong passwords at once - wait a moment."))
            except FileNotFoundError:
                self._error(404, "Not found")
            except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                self._error(400, str(exc))
            except RuntimeError as exc:
                self._error(409, str(exc))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:  # noqa: BLE001 - a bug or a full disk: answer, don't just drop the connection
                traceback.print_exc()
                try:
                    self._error(500, "Internal error")
                except OSError:
                    pass

        def do_GET(self) -> None:  # noqa: N802
            self._route("GET")

        def do_HEAD(self) -> None:  # noqa: N802
            self._route("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._route("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._route("PUT")

        # -- static files ---------------------------------------------------
        def _static(self, path: str) -> None:
            rel = "index.html" if path in ("", "/") else path.lstrip("/")
            target = (STATIC_DIR / rel).resolve()
            if STATIC_DIR not in target.parents or not target.is_file():
                target = STATIC_DIR / "index.html"  # client-side routes (#/...) all land on the app
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, target.read_bytes(), ctype)

        # -- public endpoints -------------------------------------------------
        def _public(self, method: str, path: str, query: dict) -> None:
            if path == "/api/session":
                return self._json({
                    "authenticated": self._token_ok(), "mode": app.mode,
                    "remote": cfg.remote_receiver.url if app.mode == "client" else "",
                })
            if path == "/api/i18n":
                lang = cfg.language
                if lang == i18n.AUTO:
                    wanted = str(_qs(query, "lang", "en"))[:2].lower()
                    lang = wanted if wanted in i18n.available_languages() else "en"
                return self._json({"lang": lang, "catalog": i18n.catalog_for(lang)})
            if path == "/api/logout" and method == "POST":
                return self._json({"ok": True}, extra={"Set-Cookie": f"{_COOKIE}=; Path=/; Max-Age=0"})
            if path == "/api/login" and method == "POST":
                token = str(self._body().get("token", ""))
                if app.token and not brake.check(self.client_address[0], token, app.token):
                    return self._error(401, "Wrong password")
                return self._json({"ok": True}, extra={
                    "Set-Cookie": f"{_COOKIE}={quote(token, safe='')}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict",
                })
            self._error(404, "Not found")

        # -- live -----------------------------------------------------------
        def live(self, query: dict) -> None:
            since_log = int(_qs(query, "since_log", 0) or 0)
            recv_s = _qs(query, "receiver")
            if recv_s not in (None, ""):
                self._json(ctl.live(since_log, receiver=int(recv_s)))
            else:
                self._json(ctl.live(since_log))

        def audio(self, query: dict) -> None:
            freq_s = _qs(query, "freq")
            recv_s = _qs(query, "receiver")
            recv = int(recv_s) if recv_s not in (None, "") else None
            mod = str(_qs(query, "mod", "AM") or "AM")
            tap_engine = None
            q = None
            if self.command != "HEAD":
                if freq_s not in (None, ""):
                    q, tap_engine = ctl.subscribe_tap(recv, int(round(float(freq_s))), mod)
                else:
                    q = ctl.subscribe_audio()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Sample-Rate", str(ctl.live()["audio_rate"]))
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            if tap_engine is not None:
                _drop_when_unread(self.connection)
            if self.command == "HEAD" or q is None or (freq_s not in (None, "") and tap_engine is None):
                return
            try:
                while True:
                    try:
                        first = q.get(timeout=_KEEPALIVE_S)
                    except queue.Empty:
                        first = _KEEPALIVE
                    if first is None:
                        break
                    chunks = [first]
                    eof = False
                    while True:
                        try:
                            nxt = q.get_nowait()
                        except queue.Empty:
                            break
                        if nxt is None:
                            eof = True
                            break
                        chunks.append(nxt)
                    self.wfile.write(b"".join(chunks))
                    self.wfile.flush()
                    if eof:
                        break
            except OSError:
                pass
            finally:
                if freq_s not in (None, ""):
                    ctl.unsubscribe_tap(q, tap_engine)
                else:
                    ctl.unsubscribe_audio(q)

        def scanner(self, query: dict) -> None:
            action = self.path.split("?")[0].rsplit("/", 1)[-1]
            body = self._body()
            if action == "start":
                ctl.start()
            elif action == "stop":
                ctl.stop()
            else:
                ctl.command(action, body)
            self._json(ctl.live())

        # -- settings -------------------------------------------------------
        def settings(self, query: dict) -> None:
            data = ctl.settings(refresh_devices=_qs(query, "refresh_devices") == "1")
            data["curated"] = {
                "military": [channel_dict(c) for c in military_presets.MILITARY_CHANNELS],
                "fire": [channel_dict(c) for c in military_presets.FIRE_CHANNELS],
            }
            data["mode"] = app.mode
            data["config"].pop("access_token", None)
            data["config"].pop("remote_receiver", None)   # the password of the server this computer once worked for
            data["config"].pop("notify", None)       # secrets: /api/notify serves it masked
            wmb_opts = ((data["config"].get("addons") or {}).get("options") or {}).get("wmbusmeters")
            if isinstance(wmb_opts, dict):
                data["config"]["addons"]["options"]["wmbusmeters"] = mask_options("wmbusmeters", wmb_opts)
            data["password_set"] = bool(app.token)
            self._json(data)

        def config(self, _query: dict) -> None:
            ctl.patch_config(self._body())
            self._json({"ok": True})

        def channels(self, _query: dict) -> None:
            ctl.set_channels([channel_from_dict(d) for d in self._body()])
            self._json({"ok": True})

        def blacklist(self, _query: dict) -> None:
            ctl.set_blacklist([
                BlacklistEntry(
                    freq_hz=int(d["freq_hz"]),
                    margin_hz=int(d.get("margin_hz", 5000)),
                    label=str(d.get("label", "")),
                    date_added=str(d.get("date_added", "")),
                    enabled=bool(d.get("enabled", True)),
                    folder=str(d.get("folder", "")),
                )
                for d in self._body()
            ])
            self._json({"ok": True})

        def preset_save(self, _query: dict) -> None:
            d = self._body()
            preset = military_presets.upsert_preset(BandPreset.from_dict({**d, "id": d.get("id") or ""}))
            self._json(preset.to_dict())

        def preset_delete(self, _query: dict) -> None:
            military_presets.delete_preset(str(self._body()["id"]))
            self._json({"ok": True})

        def preset_import(self, _query: dict) -> None:
            self._json({"count": military_presets.import_presets(self._body())})

        def disclaimer(self, _query: dict) -> None:
            body = self._body()
            ctl.mark_disclaimer_seen(str(body["kind"]), str(body["lang"]))
            self._json({"ok": True})

        def access(self, _query: dict) -> None:
            """Sets or clears (empty) the optional password; this browser stays logged in."""
            token = str(self._body().get("token", "")).strip()
            cfg.access_token = token
            cfg.local_only = False       # decided again, also when it stays empty
            cfg.save()
            app.token = token
            cookie = (f"{_COOKIE}={quote(token, safe='')}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict"
                      if token else f"{_COOKIE}=; Path=/; Max-Age=0")
            self._json({"ok": True}, extra={"Set-Cookie": cookie})

        def quit(self, _query: dict) -> None:
            if app.mode == "server" or app.on_quit is None:
                raise ValueError("Not available on a server")
            self._json({"ok": True})
            threading.Timer(0.3, app.on_quit).start()

        def autostart(self, _query: dict) -> None:
            # Login item of the computer the program runs on - meaningless from a server's remote UI.
            if app.mode == "server" or not autostart.supported():
                raise ValueError("Not available here")
            autostart.set_enabled(bool(self._body().get("enabled")))
            self._json({"enabled": autostart.is_enabled()})

        def digital(self, _query: dict) -> None:
            """Optional digital voice add-on (digital_voice.py) - installed on
            this machine, the one that scans."""
            action = self.path.split("?")[0].rsplit("/", 1)[-1]
            if action == "install":
                digital_voice.start_install()
            elif action == "uninstall":
                if ctl.live()["running"]:
                    raise ValueError(i18n.tr("Stop the scanner first"))
                digital_voice.uninstall()
            self._json(digital_voice.install_state())

        def addons(self, query: dict) -> None:
            """Add-ons (falconsdr/addons): the catalog and its settings, running an external program that takes
            the receiver, and the decoded messages."""
            action = self.path.split("?")[0].rsplit("/", 1)[-1]
            if action == "protocols":
                program = ctl.addons.program("rtl_433")
                self._json({"protocols": list_rtl433_protocols(program) if program else []})
                return
            if action == "wmbus-drivers":
                program = ctl.addons.program("wmbusmeters")
                self._json({"drivers": list_wmbus_drivers(program) if program else []})
                return
            if action == "metrics":
                self._json({"metrics": sensor_metrics()})
                return
            if action == "stats":
                since_s = _qs(query, "since")
                until_s = _qs(query, "until")
                self._json(ctl.addons.stats.snapshot(
                    int((query.get("days") or ["7"])[0]),
                    since=float(since_s) if since_s not in (None, "") else None,
                    until=float(until_s) if until_s not in (None, "") else None,
                ))
                return
            if action == "events":
                rows = ctl.addons.hub.since(int((query.get("since") or ["0"])[0]), (query.get("addon") or [""])[0])
                self._json({"events": rows})
                return
            if self.command == "POST":
                body = self._body()
                if action == "configure":
                    if any(k in body for k in ("path", "extra_args", "codec_path")) and not may_change_command_line(app.token, self.client_address[0]):
                        # A program path plus arguments is a command line: with no password on the network anyone could run anything.
                        return self._error(403, i18n.tr("Changing a program's path or options needs an access password (Settings) or this computer."))
                    ctl.addons.configure(str(body.get("id", "")), body)
                elif action == "run":
                    ctl.run_addon(str(body.get("id", "")), int(body["dongle"]) if body.get("dongle") is not None else None)
                elif action == "stop":
                    ctl.stop_addon(str(body.get("id", "")))
                elif action == "install":
                    installer.start(str(body.get("id", "")))
                elif action == "uninstall":
                    if str(body.get("id", "")) in ctl.addons.running_ids:
                        raise ValueError(i18n.tr("Another add-on is running - stop it first."))
                    installer.uninstall(str(body.get("id", "")))
            self._json({"addons": ctl.addons.status(), "running": ctl.addons.running_external})

        def pictures(self, query: dict) -> None:
            """What the amateur-radio decoders receive right now, and the gallery of SSTV pictures (addons/ham.py)."""
            action = self.path.split("?")[0].rsplit("/", 1)[-1]
            addons = ctl.addons
            if action == "live":
                self._json({"decoders": addons.live_decoders()})
            elif action == "live-picture":
                data = addons.live_picture(int(_qs(query, "freq") or 0))
                self._send(200, data, "image/png") if data else self._error(404, "No picture")
            elif action == "pictures":
                self._json({"pictures": addons.gallery.list()})
            elif action == "picture":
                path = addons.gallery.path(_qs(query, "id") or "")
                if path is None:
                    return self._error(404, "No such picture")
                extra = {"Content-Disposition": f'attachment; filename="sstv_{path.name}"'} if _qs(query, "download") == "1" else None
                self._send(200, path.read_bytes(), "image/png", extra)
            elif action == "delete-pictures":
                self._json({"deleted": addons.gallery.delete([str(x) for x in self._body().get("ids", [])])})

        def notify(self, query: dict) -> None:
            """Notification rules and channels (notifier.py): their own endpoints, because channels hold secrets."""
            action = self.path.split("?")[0].rsplit("/", 1)[-1]
            if action == "recent":
                self._json({"items": ctl.notifier.since(int((query.get("since") or ["0"])[0]))})
                return
            if self.command == "GET":
                self._note_address()
            if self.command == "POST":
                body = self._body()
                if action == "save":
                    self._json(ctl.notify_save(body))
                    return
                if action == "test":
                    self._json({"error": ctl.notify_test(str(body.get("id", "")), body.get("channel"))})
                    return
                if action == "preview":
                    self._json(ctl.notify_preview(body.get("rule") or {}))
                    return
            self._json(ctl.notify_state())

        def health(self, _query: dict) -> None:
            # "How it was installed" decides which gotchas apply (frozen builds: 35/43), and users rarely know it.
            how = "AppImage" if os.environ.get("APPIMAGE") else "packaged" if getattr(sys, "frozen", False) else "from source"
            system = f"{platform.platform()} · Python {platform.python_version()} · {how}"
            self._json({"receivers": ctl.health(), "system": system})

        def probe(self, _query: dict) -> None:
            if self.command == "POST":
                ctl.probe()
            self._json(sdr_probe.state())

        def updates(self, _query: dict) -> None:
            action = self.path.split("?")[0].rsplit("/", 1)[-1]
            if action == "check":
                return self._json(ctl.updates.check_now())
            if action == "install":
                # Runs a downloaded installer: only for the computer FalconSDR runs on, never over the network
                # (a server is updated by whoever runs it - systemd, a package manager).
                if app.mode != "local" or app.on_quit is None or app.on_switch is None:
                    raise ValueError(i18n.tr("Updates are installed on the computer FalconSDR runs on."))
                ctl.updates.install(quit_app=app.on_quit, restart_app=app.on_switch)
            self._json(ctl.updates.status())

        def reset(self, _query: dict) -> None:
            ctl.reset_to_defaults()
            self._json({"ok": True})

        def backup(self, query: dict) -> None:
            """The settings as a file, and back (backup.py). Keys and tokens only for whoever may set a command line."""
            trusted = may_change_command_line(app.token, self.client_address[0])
            if self.command == "GET":
                secrets = _qs(query, "secrets") == "1"
                if secrets and not trusted:
                    return self._error(403, i18n.tr("Saving keys and tokens needs an access password (Settings) or this computer."))
                self._json(ctl.backup(secrets))
                return
            body = self._body()
            if not isinstance(body, dict):
                raise ValueError("Bad request")
            self._json(ctl.restore(body.get("backup"), trusted, apply=body.get("apply") is True))

        def connect_client(self, _query: dict) -> None:
            """Local mode -> client of another FalconSDR server."""
            if app.mode != "local" or app.on_switch is None:
                raise ValueError("Only available in local mode")
            body = self._body()
            url = str(body.get("url", "")).strip().rstrip("/")
            token = str(body.get("token", "")).strip()
            if not url.startswith(("http://", "https://")):
                raise ValueError(i18n.tr("Enter the server address, e.g. http://192.168.1.10:8765"))
            try:
                with urlopen(Request(url + "/api/live", headers={"Authorization": f"Bearer {token}"}), timeout=5):
                    pass
            except OSError as exc:  # URLError, and a plain TimeoutError while reading the reply
                raise RuntimeError(i18n.tr("Can't connect: {error}").format(error=getattr(exc, "reason", exc)))
            rr = cfg.remote_receiver
            rr.enabled, rr.url, rr.token = True, url, token
            cfg.save()
            self._json({"ok": True, "url": url, "token": token})
            threading.Timer(0.5, app.on_switch).start()

        def client_status(self, _query: dict) -> None:
            w = app.worker
            self._json({
                "url": cfg.remote_receiver.url, "token": cfg.remote_receiver.token,
                "name": w.name if w else "", "connected": bool(w and w._connected),
                "info": w._info() if w else {},
            })

        def client_disconnect(self, _query: dict) -> None:
            cfg.remote_receiver.enabled = False
            cfg.save()
            self._json({"ok": True})
            if app.on_switch:
                threading.Timer(0.5, app.on_switch).start()

        # -- library --------------------------------------------------------
        def _filters(self, query: dict) -> dict:
            content = str(_qs(query, "content", "") or "")
            if content not in ("", "transcript", "no_transcript", "note", "speech", "noise"):
                content = ""
            return {
                "sel": [s for s in query.get("sel", []) if s],
                "q": str(_qs(query, "q", "")),
                "since": _opt_float(_qs(query, "since")),
                "until": _opt_float(_qs(query, "until")),
                "min_quality": float(_qs(query, "minq", 0) or 0),
                "content": content,
                "min_duration": max(0.0, float(_qs(query, "mindur", 0) or 0)),
            }

        def library(self, query: dict) -> None:
            self._json({
                **lib.query(**self._filters(query), sort=str(_qs(query, "sort", "new")),
                            offset=int(_qs(query, "offset", 0)), limit=min(int(_qs(query, "limit", 100)), 500)),
                "pending": lib.pending_count(),
            })

        def library_item(self, query: dict) -> None:
            """One recording by id - a notification's "listen" link opens it."""
            rel = str(_qs(query, "id", ""))
            rec = lib.get(rel)
            if rec is None:
                return self._error(404, "No such recording")
            self._json(lib.item(rel, rec, ctl.freq_names()))

        def library_ids(self, query: dict) -> None:
            self._json(lib.ids(**self._filters(query)))

        def facets(self, _query: dict) -> None:
            self._json(lib.facets())

        def stats(self, query: dict) -> None:
            self._json(lib.stats(sel=query.get("sel", []), utc=_qs(query, "utc") == "1",
                                 days=max(0, min(int(_qs(query, "days", 0) or 0), 3660)),
                                 day=str(_qs(query, "day", "") or ""),
                                 since=str(_qs(query, "since", "") or ""),
                                 until=str(_qs(query, "until", "") or "")))

        def _send_csv(self, text: str, filename: str) -> None:
            safe = re.sub(r"[^A-Za-z0-9._-]+", "-", filename).strip("-") or "falconsdr.csv"
            data = ("\ufeff" + text).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{safe}"')
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def stats_csv(self, query: dict) -> None:
            text = lib.export_stats_csv(
                sel=query.get("sel", []),
                utc=_qs(query, "utc") == "1",
                days=max(0, min(int(_qs(query, "days", 0) or 0), 3660)),
                day=str(_qs(query, "day", "") or ""),
                since=str(_qs(query, "since", "") or ""),
                until=str(_qs(query, "until", "") or ""),
                q=str(_qs(query, "q", "") or ""),
                only_new=_qs(query, "only_new") == "1",
            )
            self._send_csv(text, f'falconsdr-stats-{time.strftime("%Y%m%d-%H%M%S")}.csv')

        def addons_stats_csv(self, query: dict) -> None:
            since_s = _qs(query, "since")
            until_s = _qs(query, "until")
            addon = str(_qs(query, "addon", "") or "")
            text = ctl.addons.stats.export_csv(
                days=max(0, min(int(_qs(query, "days", 7) or 0), 3660)),
                since=float(since_s) if since_s not in (None, "") else None,
                until=float(until_s) if until_s not in (None, "") else None,
                addon=addon,
                utc=_qs(query, "utc") == "1",
            )
            suffix = f"-{addon}" if addon else ""
            self._send_csv(text, f'falconsdr-addon-stats{suffix}-{time.strftime("%Y%m%d-%H%M%S")}.csv')

        def dirs(self, query: dict) -> None:
            self._json(list_dirs(str(_qs(query, "path", ""))))

        def storage(self, _query: dict) -> None:
            victims = lib.retention_victims()
            sizes = sum(rec.size for rel in victims if (rec := lib.get(rel)) is not None)
            self._json({**lib.storage(), "retention_pending": len(victims), "retention_bytes": sizes})

        def lib_delete(self, _query: dict) -> None:
            self._json({"deleted": lib.delete(self._body()["ids"])})

        def lib_retention_now(self, _query: dict) -> None:
            self._json({"deleted": lib.apply_retention()})

        def lib_favorite(self, _query: dict) -> None:
            body = self._body()
            lib.set_favorite(body["ids"], bool(body.get("favorite", True)))
            self._json({"ok": True})

        def lib_zip_prepare(self, _query: dict) -> None:
            ids = self._body().get("ids")
            if not isinstance(ids, list) or not ids:
                raise ValueError("ids must be a non-empty list")
            files: list[Path] = []
            for rec_id in ids:
                try:
                    files.append(lib.path_of(str(rec_id)))
                except FileNotFoundError:
                    pass                      # deleted meanwhile
            if not files:
                raise FileNotFoundError("none of the recordings exist")
            token = secrets.token_urlsafe(16)
            with zip_lock:
                now = time.monotonic()
                for old in [t for t, (_f, made) in zip_jobs.items() if now - made > 120]:
                    del zip_jobs[old]
                zip_jobs[token] = (files, now)
            self._json({"token": token, "count": len(files), "bytes": sum(f.stat().st_size for f in files if f.exists())})

        def lib_zip(self, query: dict) -> None:
            token = str(_qs(query, "token", ""))
            with zip_lock:
                job = zip_jobs.get(token) if self.command == "HEAD" else zip_jobs.pop(token, None)
            if job is None:
                raise FileNotFoundError("download expired")
            files = job[0]
            # No length is known up front (and none is needed: HTTP/1.0 ends the body by closing the connection).
            # Stored, not deflated: mp3 gains nothing and a WAV costs CPU the scanner may need.
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="falconsdr-recordings-{time.strftime("%Y%m%d-%H%M%S")}.zip"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            seen: set[str] = set()
            with zipfile.ZipFile(self.wfile, "w", zipfile.ZIP_STORED) as zf:
                for path in files:
                    name, n = path.name, 1
                    while name in seen:
                        n += 1
                        name = f"{path.stem}-{n}{path.suffix}"
                    seen.add(name)
                    try:
                        src = path.open("rb")
                    except OSError:
                        continue              # deleted since it was prepared
                    with src:
                        info = zipfile.ZipInfo.from_file(path, name)
                        info.compress_type = zipfile.ZIP_STORED
                        with zf.open(info, "w", force_zip64=True) as out:
                            while chunk := src.read(1 << 20):
                                out.write(chunk)

        def lib_favorite_state(self, _query: dict) -> None:
            favorites, listed = lib.favorite_count(self._body()["ids"])
            self._json({"favorites": favorites, "count": listed})

        def lib_transcript(self, _query: dict) -> None:
            body = self._body()
            lib.set_transcript_text(str(body["id"]), str(body.get("text", "")))
            self._json({"ok": True})

        def lib_note(self, _query: dict) -> None:
            body = self._body()
            note = lib.set_note(str(body["id"]), str(body.get("note", "")))
            self._json({"ok": True, "note": note})

        def lib_csv(self, query: dict) -> None:
            text = lib.export_csv(
                **self._filters(query),
                sort=_qs(query, "sort", "new") or "new",
                utc=_qs(query, "utc") == "1",
            )
            self._send_csv(text, f'falconsdr-log-{time.strftime("%Y%m%d-%H%M%S")}.csv')

        def lib_transcribe(self, _query: dict) -> None:
            body = self._body()
            lib.request_transcription(body["ids"], body.get("language") or None)
            self._json({"ok": True})

        def recording(self, query: dict) -> None:
            target = lib.path_of(str(_qs(query, "id", "")))
            size = target.stat().st_size
            start, end = 0, size - 1
            rng = self.headers.get("Range", "")
            status = 200
            if rng.startswith("bytes="):
                first, _, last = rng[6:].split(",")[0].partition("-")
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                else:
                    start = max(0, size - int(last))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
            self.send_response(status)
            self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            if _qs(query, "download"):
                self.send_header("Content-Disposition", f'attachment; filename="{target.name}"')
            self.end_headers()
            if self.command == "HEAD":
                return
            with target.open("rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def peaks(self, query: dict) -> None:
            self._json(lib.peaks(str(_qs(query, "id", ""))))

        # -- computers (workers) ------------------------------------------------
        def workers(self, _query: dict) -> None:
            self._json({"workers": ctl.workers_view(), "pending": lib.pending_count()})

        def workers_update(self, _query: dict) -> None:
            body = self._body()
            ctl.update_worker(str(body["name"]), body.get("settings", {}))
            self._json({"ok": True})

        def workers_command(self, _query: dict) -> None:
            body = self._body()
            ctl.send_worker_command(str(body["name"]), str(body["command"]))
            self._json({"ok": True})

        def workers_forget(self, _query: dict) -> None:
            ctl.forget_worker(str(self._body()["name"]))
            self._json({"ok": True})

        # -- worker protocol (see worker.py) -------------------------------------
        def w_heartbeat(self, _query: dict) -> None:
            body = self._body()
            self._json(ctl.heartbeat(str(body["name"]), body.get("info", {})))

        def w_claim(self, _query: dict) -> None:
            self._json({"job": lib.claim_job(str(self._body()["name"]))})

        def w_result(self, _query: dict) -> None:
            body = self._body()
            self._json({"ok": lib.submit_result(str(body["id"]), str(body["key"]), body["result"])})

        def w_release(self, _query: dict) -> None:
            lib.release_job(str(self._body()["id"]))
            self._json({"ok": True})

        def w_files(self, _query: dict) -> None:
            self._json(lib.files())

        def w_mirrored(self, _query: dict) -> None:
            lib.mark_mirrored(self._body()["ids"])
            self._json({"ok": True})

        def w_import(self, _query: dict) -> None:
            self._json({"imported": lib.import_metadata(self._body()["items"])})

        def w_upload(self, query: dict) -> None:
            rel = str(_qs(query, "id", ""))
            target = lib.upload_target(rel)
            length = int(self.headers.get("Content-Length") or -1)
            if length < 0:
                raise ValueError("Content-Length required")
            if target.exists():  # never overwrite a recording the server already has
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                return self._json({"ok": True, "skipped": True})
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(target.name + ".part")
            try:
                with partial.open("wb") as f:
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(1 << 20, remaining))
                        if not chunk:
                            raise ValueError("Upload interrupted")
                        f.write(chunk)
                        remaining -= len(chunk)
                mtime = float(self.headers.get("X-Mtime") or 0)
                if mtime:
                    os.utime(partial, (mtime, mtime))
                partial.replace(target)
            except BaseException:
                partial.unlink(missing_ok=True)
                raise
            lib.add_file(target)
            self._json({"ok": True})

    ROUTES: dict[tuple[str, str], Callable] = {
        ("GET", "/api/live"): Handler.live,
        ("GET", "/api/audio"): Handler.audio,
        ("POST", "/api/scanner/start"): Handler.scanner,
        ("POST", "/api/scanner/stop"): Handler.scanner,
        ("POST", "/api/scanner/skip"): Handler.scanner,
        ("POST", "/api/scanner/blacklist"): Handler.scanner,
        ("POST", "/api/scanner/hold"): Handler.scanner,
        ("POST", "/api/scanner/manual_record"): Handler.scanner,
        ("POST", "/api/scanner/raw_iq"): Handler.scanner,
        ("POST", "/api/scanner/solo"): Handler.scanner,
        ("GET", "/api/settings"): Handler.settings,
        ("POST", "/api/config"): Handler.config,
        ("PUT", "/api/channels"): Handler.channels,
        ("PUT", "/api/blacklist"): Handler.blacklist,
        ("POST", "/api/presets/save"): Handler.preset_save,
        ("POST", "/api/presets/delete"): Handler.preset_delete,
        ("POST", "/api/presets/import"): Handler.preset_import,
        ("POST", "/api/disclaimer"): Handler.disclaimer,
        ("POST", "/api/reset"): Handler.reset,
        ("GET", "/api/backup"): Handler.backup,
        ("POST", "/api/backup/restore"): Handler.backup,
        ("GET", "/api/health"): Handler.health,
        ("GET", "/api/updates"): Handler.updates,
        ("POST", "/api/updates/check"): Handler.updates,
        ("POST", "/api/updates/install"): Handler.updates,
        ("GET", "/api/probe"): Handler.probe,
        ("POST", "/api/probe"): Handler.probe,
        ("POST", "/api/access"): Handler.access,
        ("POST", "/api/quit"): Handler.quit,
        ("POST", "/api/autostart"): Handler.autostart,
        ("GET", "/api/notify"): Handler.notify,
        ("GET", "/api/notify/recent"): Handler.notify,
        ("POST", "/api/notify/save"): Handler.notify,
        ("POST", "/api/notify/test"): Handler.notify,
        ("POST", "/api/notify/preview"): Handler.notify,
        ("GET", "/api/addons"): Handler.addons,
        ("GET", "/api/addons/events"): Handler.addons,
        ("GET", "/api/addons/stats"): Handler.addons,
        ("GET", "/api/addons/stats/csv"): Handler.addons_stats_csv,
        ("GET", "/api/addons/protocols"): Handler.addons,
        ("GET", "/api/addons/wmbus-drivers"): Handler.addons,
        ("GET", "/api/addons/metrics"): Handler.addons,
        ("GET", "/api/addons/live"): Handler.pictures,
        ("GET", "/api/addons/live-picture"): Handler.pictures,
        ("GET", "/api/addons/pictures"): Handler.pictures,
        ("GET", "/api/addons/picture"): Handler.pictures,
        ("POST", "/api/addons/delete-pictures"): Handler.pictures,
        ("POST", "/api/addons/configure"): Handler.addons,
        ("POST", "/api/addons/run"): Handler.addons,
        ("POST", "/api/addons/stop"): Handler.addons,
        ("POST", "/api/addons/install"): Handler.addons,
        ("POST", "/api/addons/uninstall"): Handler.addons,
        ("GET", "/api/digital"): Handler.digital,
        ("POST", "/api/digital/install"): Handler.digital,
        ("POST", "/api/digital/uninstall"): Handler.digital,
        ("POST", "/api/client/quit"): Handler.quit,
        ("POST", "/api/client/connect"): Handler.connect_client,
        ("GET", "/api/client/status"): Handler.client_status,
        ("POST", "/api/client/disconnect"): Handler.client_disconnect,
        ("GET", "/api/library"): Handler.library,
        ("GET", "/api/library/item"): Handler.library_item,
        ("GET", "/api/library/ids"): Handler.library_ids,
        ("GET", "/api/library/facets"): Handler.facets,
        ("GET", "/api/library/stats"): Handler.stats,
        ("GET", "/api/library/stats/csv"): Handler.stats_csv,
        ("GET", "/api/library/storage"): Handler.storage,
        ("GET", "/api/dirs"): Handler.dirs,
        ("POST", "/api/library/delete"): Handler.lib_delete,
        ("POST", "/api/library/retention"): Handler.lib_retention_now,
        ("POST", "/api/library/favorite"): Handler.lib_favorite,
        ("POST", "/api/library/favorite_state"): Handler.lib_favorite_state,
        ("POST", "/api/library/zip"): Handler.lib_zip_prepare,
        ("GET", "/api/library/zip"): Handler.lib_zip,
        ("GET", "/api/library/csv"): Handler.lib_csv,
        ("POST", "/api/library/note"): Handler.lib_note,
        ("POST", "/api/library/transcript"): Handler.lib_transcript,
        ("POST", "/api/library/transcribe"): Handler.lib_transcribe,
        ("GET", "/api/recording"): Handler.recording,
        ("GET", "/api/recording/peaks"): Handler.peaks,
        ("GET", "/api/workers"): Handler.workers,
        ("POST", "/api/workers/update"): Handler.workers_update,
        ("POST", "/api/workers/command"): Handler.workers_command,
        ("POST", "/api/workers/forget"): Handler.workers_forget,
        ("POST", "/api/worker/heartbeat"): Handler.w_heartbeat,
        ("POST", "/api/worker/claim"): Handler.w_claim,
        ("POST", "/api/worker/result"): Handler.w_result,
        ("POST", "/api/worker/release"): Handler.w_release,
        ("GET", "/api/worker/files"): Handler.w_files,
        ("POST", "/api/worker/mirrored"): Handler.w_mirrored,
        ("POST", "/api/worker/import"): Handler.w_import,
        ("PUT", "/api/worker/upload"): Handler.w_upload,
    }
    return Handler


class _Server(ThreadingHTTPServer):
    # socketserver's default listen backlog is 5, but one page load opens ~20
    # connections at once (HTTP/1.0: every JS module is its own request).
    # Reported on macOS: a blank page on every other load - one module never loaded.
    request_queue_size = 128


def serve(app: App, host: str, port: int) -> ThreadingHTTPServer:
    httpd = _Server((host, port), make_handler(app))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True, name="http").start()
    return httpd
