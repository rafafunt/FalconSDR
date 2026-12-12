"""Recording sorting: moves loose .wav files from the scanner's root output
directory into date subfolders (local time embedded in the filename)."""
from __future__ import annotations

import logging
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List

from falconsdr.playback.config import DATE_DIR_FORMAT, FILENAME_REGEX, FALCONSDR_DIR
from falconsdr.playback.models import MANUAL_FREQ_KHZ

logger = logging.getLogger(__name__)

_NAME_RE = re.compile(FILENAME_REGEX)


def format_freq_tag(freq_hz: int | float) -> str:
    """Filename frequency tag in kHz: whole integer when exact (121500), trimmed
    fractional kHz otherwise (140237.5, 446006.25). 0 -> 'session' (gotcha 19)."""
    hz = round(freq_hz)
    if hz <= 0:
        return "session"
    if hz % 1000 == 0:
        return str(hz // 1000)
    return f"{hz / 1000:.3f}".rstrip("0").rstrip(".")


def format_freq_label(freq_hz: int) -> str:
    """Human-readable MHz label preserving 12.5/6.25 kHz precision (or Manual recording for 0)."""
    from falconsdr.i18n import tr
    if freq_hz == 0:
        return tr("Manual recording")
    mhz = freq_hz / 1_000_000.0
    if freq_hz % 100:
        return f"{mhz:.5f} MHz"
    if freq_hz % 1000:
        return f"{mhz:.4f} MHz"
    return f"{mhz:.3f} MHz"


def lookup_freq_name(names: dict[int, str], freq_hz: int) -> str:
    """Look up a Memory List name by exact Hz first, falling back to rounded kHz for legacy whole-kHz files."""
    if not names or not freq_hz:
        return ""
    if freq_hz in names:
        return names[freq_hz]
    if freq_hz % 1000 == 0:
        return names.get(freq_hz // 1000, "")
    return ""


@dataclass
class ParsedName:
    dt_local: datetime
    freq_khz: int
    freq_hz: int = 0

    def __post_init__(self) -> None:
        if not self.freq_hz and self.freq_khz:
            self.freq_hz = self.freq_khz * 1000
        elif self.freq_hz and not self.freq_khz:
            self.freq_khz = round(self.freq_hz / 1000)


def parse_filename(name: str) -> ParsedName | None:
    """Extracts the date/time (local time) and frequency (Hz / rounded kHz) from a
    filename. Microseconds (see FILENAME_REGEX) are optional - filenames
    from before that change still parse, just with zero microseconds."""
    m = _NAME_RE.match(name)
    if not m:
        return None
    year, month, day, hour, minute, second, micros, freq = m.groups()
    try:
        dt_local = datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second),
            microsecond=int(micros) if micros else 0,
        ).astimezone()  # the recorder names files in this computer's local time (recorder.py)
    except (ValueError, OSError):
        return None
    # freq is None for a "..._session.wav" name (manual/"Single File" mode -
    # see FILENAME_REGEX's own comment) - no single fixed frequency, so
    # MANUAL_FREQ_KHZ (0, never a real radio frequency) stands in for it.
    if freq is None:
        freq_hz = 0
        freq_khz = MANUAL_FREQ_KHZ
    else:
        freq_hz = round(float(freq) * 1000)
        freq_khz = round(freq_hz / 1000)
    return ParsedName(dt_local=dt_local, freq_khz=freq_khz, freq_hz=freq_hz)


def organize(root: Path = FALCONSDR_DIR) -> List[Path]:
    """Moves .wav files sitting loose directly in `root` into
    `root/YYYY-MM-DD/` subfolders matching the local date from the filename.

    Returns the list of moved files' new paths. Safe to run repeatedly
    (idempotent) - files already in a date subfolder are left alone.
    """
    root = Path(root)
    if not root.is_dir():
        logger.warning("Directory %s doesn't exist", root)
        return []

    moved: List[Path] = []

    loose_files = [p for p in root.iterdir() if p.is_file() and p.suffix.lower() in (".wav", ".mp3")]

    for path in sorted(loose_files):
        parsed = parse_filename(path.name)
        if parsed is None:
            logger.debug("Skipping file with an unrecognized name: %s", path.name)
            continue

        date_dir = root / parsed.dt_local.strftime(DATE_DIR_FORMAT)
        date_dir.mkdir(exist_ok=True)
        dest = date_dir / path.name

        if dest.exists():
            if dest.resolve() == path.resolve():
                continue
            # Name already taken by another file - bump the microsecond field so the
            # moved file still matches FILENAME_REGEX and stays visible in the library.
            tag = format_freq_tag(parsed.freq_hz)
            base_stamp = parsed.dt_local.strftime("%Y-%m-%d_%H-%M-%S")
            us = parsed.dt_local.microsecond
            while dest.exists() and us < 999_999:
                us += 1
                dest = date_dir / f"{base_stamp}-{us:06d}_{tag}{dest.suffix}"
            if dest.exists():
                stem, suffix = dest.stem, dest.suffix
                i = 1
                while dest.exists():
                    dest = date_dir / f"{stem}_dup{i}{suffix}"
                    i += 1
            logger.warning("Name collision, saving as %s", dest.name)

        shutil.move(str(path), str(dest))
        moved.append(dest)
        logger.info("Moved %s -> %s", path.name, dest.relative_to(root))

    return moved


def iter_all_recordings(root: Path = FALCONSDR_DIR):
    """Returns the paths of every .wav/.mp3 file in the root directory and
    every date subfolder (sorted by name, i.e. chronologically)."""
    root = Path(root)
    if not root.is_dir():
        return []
    return sorted(list(root.glob("**/*.wav")) + list(root.glob("**/*.mp3")))
