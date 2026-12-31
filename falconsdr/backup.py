"""Backup of the settings: one JSON file with everything that is not a recording - the config, the Memory List, the
blacklist and the band presets (the page adds this browser's own preferences under "ui").

A restore checks the whole file first and applies it only when every part is good, so a damaged or foreign file changes
nothing; the settings it replaces are saved to CONFIG_DIR/backups before that. Never in the file: the access password.
Keys and tokens are left out unless asked for - the file is meant to be kept, mailed, attached to an issue."""
from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import asdict, dataclass, fields, is_dataclass
from datetime import datetime, timezone
from typing import Any

from . import __version__, military_presets
from .addons.manager import METER_KEY_MASK, OPTION_DEFAULTS, SPECS, clean_options
from .config import CONFIG_DIR, AppConfig, ScheduleEntry, VfoRangeConfig, atomic_write_text
from .i18n import tr
from .military_presets import BandPreset
from .models import BlacklistEntry, Channel, Modulation
from .notifier import MASK, SECRET_KEYS, clean_channel, normalize

APP_ID = "falconsdr-settings"
FORMAT = 1                 # raised only when an older FalconSDR could no longer read the file
KEEP_COPIES = 5
_MAX_HZ = 10_000_000_000
_MODULATIONS = {m.value for m in Modulation}


@dataclass
class Backup:
    config: AppConfig
    channels: list[Channel]
    blacklist: list[BlacklistEntry]
    presets: list[BandPreset]
    hidden_presets: set[str]
    created: str
    version: str
    has_secrets: bool

    def summary(self) -> dict:
        return {"created": self.created, "version": self.version, "secrets": self.has_secrets, "bands": len(self.config.bands),
                "channels": len(self.channels), "blacklist": len(self.blacklist), "presets": len(self.presets)}


# -- writing ----------------------------------------------------------------------------------------------------
def export(config: AppConfig, channels: list[Channel], blacklist: list[BlacklistEntry], secrets: bool = False) -> dict:
    data = copy.deepcopy(asdict(config))
    data.pop("access_token", None)
    data.pop("local_only", None)
    data.pop("remote_receiver", None)         # which server this computer works for is not a setting to move elsewhere
    if not secrets:
        for channel in data["notify"]["channels"]:
            for key in SECRET_KEYS & set(channel.get("settings", {})):
                if channel["settings"][key]:
                    channel["settings"][key] = MASK
        for meter in (data["addons"]["options"].get("wmbusmeters") or {}).get("meters", []):
            if meter.get("key") not in ("", "NOKEY"):
                meter["key"] = METER_KEY_MASK
    return {
        "app": APP_ID, "format": FORMAT, "version": __version__, "secrets": secrets,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config": data,
        "channels": [{**asdict(c), "modulation": c.modulation.value} for c in channels],
        "blacklist": [asdict(b) for b in blacklist],
        "presets": [p.to_dict() for p in military_presets.load_user_presets()],
        "hidden_presets": sorted(military_presets.load_hidden_builtin_ids()),
    }


def save_copy(data: dict) -> None:
    """The settings about to be replaced, next to config.json (readable by the owner only: this one has the keys)."""
    folder = CONFIG_DIR / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S-%f")
    # Suffix avoids overwriting on Windows, where datetime.now() can share the same 15 ms tick.
    n = 0
    while (path := folder / f"before-restore-{stamp}-{n:03d}.json").exists():
        n += 1
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False), private=True)
    for old in sorted(folder.glob("before-restore-*.json"))[:-KEEP_COPIES]:
        old.unlink(missing_ok=True)


# -- reading ----------------------------------------------------------------------------------------------------
def _bad(where: str) -> ValueError:
    return ValueError(tr("The backup is damaged: {where} has a wrong value. Nothing was changed.").format(where=where))


_TYPES = {"str": str, "bool": bool, "int": int, "float": (int, float), "list": list, "dict": dict}


def _check(obj: Any, raw: Any, where: str) -> None:
    """Every value the file has for a config dataclass must have that field's type (its annotation). Unknown keys come from
    another version and are ignored, missing ones get their default."""
    if not isinstance(raw, dict):
        raise _bad(where)
    for f in fields(obj):
        if f.name not in raw:
            continue
        value, name, kind = raw[f.name], f"{where}.{f.name}".lstrip("."), str(f.type)
        if is_dataclass(getattr(obj, f.name)):
            _check(getattr(obj, f.name), value, name)
            continue
        if value is None:
            if "None" not in kind:
                raise _bad(name)
            continue
        base = kind.split("|")[0].split("[")[0].strip()
        wanted = _TYPES.get(base)
        if wanted and (not isinstance(value, wanted) or (isinstance(value, bool) and base != "bool")):
            raise _bad(name)
        if isinstance(value, float) and not math.isfinite(value):
            raise _bad(name)
        inner = re.search(r"list\[(str|int)\]", kind)
        if inner and any(not isinstance(v, _TYPES[inner[1]]) or isinstance(v, bool) for v in value):
            raise _bad(name)


def _check_range(raw: dict, where: str) -> None:
    start, stop, step = raw["start_hz"], raw["stop_hz"], raw["step_hz"]
    if not 0 < start <= stop <= _MAX_HZ or step <= 0 or raw["modulation"] not in _MODULATIONS:
        raise _bad(where)


def _config(raw: Any) -> AppConfig:
    default = AppConfig()
    _check(default, raw, "")
    for i, band in enumerate(raw.get("bands", [])):
        _check(VfoRangeConfig(), band, f"bands[{i + 1}]")
        _check_range({**asdict(VfoRangeConfig()), **band}, f"bands[{i + 1}]")
    for i, entry in enumerate((raw.get("schedule") or {}).get("entries", [])):
        _check(ScheduleEntry(), entry, f"schedule.entries[{i + 1}]")
        for key in ("start", "end"):
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", entry.get(key, "08:00")):
                raise _bad(f"schedule.entries[{i + 1}].{key}")
    config = AppConfig.from_raw(raw)
    addons = config.addons
    addons.enabled = [a for a in addons.enabled if a in SPECS]
    for spec in SPECS.values():
        if spec.frequencies and any(isinstance(f, bool) or not isinstance(f, int) or not 0 < f <= _MAX_HZ for f in getattr(addons, spec.frequencies)):
            raise _bad(f"addons.{spec.frequencies}")
    for name in ("paths", "extra_args"):
        if any(not isinstance(v, str) for v in getattr(addons, name).values()):
            raise _bad(f"addons.{name}")
    for addon_id, options in addons.options.items():
        if addon_id in OPTION_DEFAULTS:
            meters = options.get("meters", []) if isinstance(options, dict) else None
            if not isinstance(meters, list):
                raise _bad(f"addons.options.{addon_id}")
            try:      # a key left out of the file is filled in later (restore)
                clean_options(addon_id, {}, {**options, **({"meters": [{**m, "key": "NOKEY"} if m.get("key") == METER_KEY_MASK else m for m in meters]} if meters else {})})
            except (ValueError, TypeError, AttributeError) as exc:
                raise _bad(f"addons.options.{addon_id}") from exc
    if any(not isinstance(d, dict) for d in config.device.extra_devices):
        raise _bad("device.extra_devices")
    if any(not isinstance(c, dict) or not isinstance(c.get("settings", {}), dict) for c in config.notify.channels) or any(
            not isinstance(r, dict) for r in config.notify.rules):
        raise _bad("notify")
    return config


def parse(raw: Any, channel_from_dict) -> Backup:
    """The file as objects, or a ValueError that says what is wrong with it. Changes nothing."""
    if not isinstance(raw, dict) or raw.get("app") != APP_ID or not isinstance(raw.get("format"), int):
        raise ValueError(tr("This is not a FalconSDR settings backup. Nothing was changed."))
    if raw["format"] > FORMAT:
        raise ValueError(tr("This backup was made by a newer FalconSDR ({version}) - update this one first. Nothing was changed.").format(
            version=str(raw.get("version", "?"))[:20]))
    for key, kind in (("config", dict), ("channels", list), ("blacklist", list), ("presets", list), ("hidden_presets", list)):
        if not isinstance(raw.get(key), kind):
            raise _bad(key)
    config = _config(raw["config"])
    channels, blacklist, presets = [], [], []
    for i, item in enumerate(raw["channels"]):
        try:
            channel = channel_from_dict(item)
            if not 0 < channel.freq_hz <= _MAX_HZ or str(item.get("modulation", "AM")) not in _MODULATIONS:
                raise ValueError
            channels.append(channel)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise _bad(f"channels[{i + 1}]") from exc
    for i, item in enumerate(raw["blacklist"]):
        try:
            blacklist.append(BlacklistEntry(
                freq_hz=int(item["freq_hz"]),
                margin_hz=int(item.get("margin_hz", 5000)),
                label=str(item.get("label", "")),
                date_added=str(item.get("date_added", "")),
                enabled=bool(item.get("enabled", True)),
                folder=str(item.get("folder", "")),
            ))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise _bad(f"blacklist[{i + 1}]") from exc
    for i, item in enumerate(raw["presets"]):
        try:
            preset = BandPreset.from_dict(item)
            _check_range(preset.to_dict(), "")
            presets.append(preset)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise _bad(f"presets[{i + 1}]") from exc
    return Backup(config, channels, blacklist, presets, {str(x) for x in raw["hidden_presets"]},
                  str(raw.get("created", ""))[:40], str(raw.get("version", ""))[:20], bool(raw.get("secrets")))


def adopt(backup: Backup, current: AppConfig, trusted: bool) -> list[str]:
    """Fits the file's config to this computer (in place) and says what could not be taken over. ``trusted``: may this
    caller set programs and their options (server.may_change_command_line)?"""
    new, notes = backup.config, []
    new.local_only = current.local_only
    new.access_token = current.access_token          # a restore must never lock anyone out, or open a protected receiver
    new.remote_receiver = current.remote_receiver
    if not trusted and (new.addons.paths != current.addons.paths or new.addons.extra_args != current.addons.extra_args):
        new.addons.paths, new.addons.extra_args = current.addons.paths, current.addons.extra_args
        notes.append(tr("Add-on program paths and options were not taken over: that needs an access password or this computer."))
    # Keys the file was made without: this computer's own, when it has them for the same channel or meter.
    old_channels = {c.get("id"): c for c in current.notify.channels}
    channels = []
    for channel in new.notify.channels:
        old = old_channels.get(channel.get("id"))
        kept = (old or {}).get("settings", {})
        without_key = [k for k, v in channel.get("settings", {}).items() if k in SECRET_KEYS and v == MASK and not kept.get(k)]
        for key in without_key:
            channel["settings"][key] = ""
        try:
            channels.append(clean_channel({**channel, "enabled": bool(channel.get("enabled", True)) and not without_key}, old))
        except (ValueError, TypeError, AttributeError):      # Telegram cannot even be stored without its token
            notes.append(tr("The notification channel “{name}” was left out - add it again with its key.").format(name=channel.get("name", "")))
            continue
        if without_key:
            notes.append(tr("The notification channel “{name}” is switched off until you type its key again.").format(name=channel.get("name", "")))
    new.notify.channels = channels
    old_meters = {m.get("id"): m.get("key") for m in (current.addons.options.get("wmbusmeters") or {}).get("meters", [])}
    for meter in (new.addons.options.get("wmbusmeters") or {}).get("meters", []):
        if meter.get("key") == METER_KEY_MASK:
            meter["key"] = old_meters.get(meter.get("id")) or "NOKEY"
            if meter["key"] == "NOKEY":
                notes.append(tr("The meter “{name}” needs its key again: the backup was made without keys.").format(name=meter.get("name", "")))
    for addon_id, options in list(new.addons.options.items()):
        if addon_id in OPTION_DEFAULTS:
            new.addons.options[addon_id] = clean_options(addon_id, {}, options)
    normalize(new.notify)
    return notes
