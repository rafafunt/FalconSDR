"""Data structures representing a single recording."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..i18n import tr

# Frequency of a manual "..._session" recording, which may span several
# channels (gotcha 19). 0 is never a real frequency.
MANUAL_FREQ_KHZ = 0


@dataclass(slots=True)
class QualityMetrics:
    noise_floor: float          # background (noise) amplitude - RMS, 0-32768 scale
    signal_level: float         # signal amplitude (transmission peaks) - RMS
    snr_db: float                # how many dB the signal is above the noise
    clipping_ratio: float        # fraction of clipped samples (0-1)
    quality_score: float         # overall 0-100 score, for sorting
    duration_sec: float
    readable: bool = True        # False = file corrupt/unreadable, the metrics above are placeholder zeros
    speech_prob: float = 1.0     # 0-1: how likely the signal is speech (low = data burst, hiss); 1.0 where unknown
    version: int = 0             # audio_analysis.ANALYSIS_VERSION that produced it; 0 = cached before versions existed


TRANSCRIPT_STATUSES = ("ok", "low_confidence", "no_speech", "error", "skipped_short")


@dataclass(slots=True)
class TranscriptionResult:
    text: str
    language: str                # ISO code of the detected/used language, e.g. "en", "pl"
    language_probability: float
    status: str                  # see TRANSCRIPT_STATUSES
    engine: str                  # identifier of the model used (for debugging/future changes)
    transcribed_at: str          # ISO timestamp


class Recording:
    """One closed recording in the library.

    Uses ``__slots__`` and lazy ``path`` / ``dt_utc`` derivation when indexed
    under a shared library root (``_root`` + ``_rel`` + float ``ts``) so
    140k+ recordings fit comfortably in RAM on a Raspberry Pi.
    """
    __slots__ = (
        "_path", "_root", "_rel", "dt_local", "_dt_utc", "ts",
        "freq_khz", "freq_hz", "quality", "transcript",
        "is_favorite", "note", "key", "size",
    )

    def __init__(
        self,
        path: Optional[Path],
        dt_local: Optional[datetime],
        dt_utc: Optional[datetime],
        freq_khz: int,
        quality: Optional[QualityMetrics] = None,
        transcript: Optional[TranscriptionResult] = None,
        is_favorite: bool = False,
        note: str = "",
        key: str = "",
        size: int = 0,
        freq_hz: int = 0,
        *,
        _root: Optional[Path] = None,
        _rel: str = "",
        _ts: Optional[float] = None,
    ) -> None:
        self._path = path
        self._root = _root
        self._rel = _rel
        self.dt_local = dt_local
        self._dt_utc = dt_utc
        if _ts is not None:
            self.ts = float(_ts)
        elif dt_utc is not None:
            self.ts = dt_utc.timestamp()
        elif dt_local is not None:
            self.ts = dt_local.timestamp()
        else:
            self.ts = 0.0
        self.freq_khz = freq_khz
        self.freq_hz = freq_hz
        if not self.freq_hz and self.freq_khz:
            self.freq_hz = self.freq_khz * 1000
        elif self.freq_hz and not self.freq_khz:
            self.freq_khz = round(self.freq_hz / 1000)
        self.quality = quality
        self.transcript = transcript
        self.is_favorite = is_favorite
        self.note = note
        self.key = key
        self.size = size

    @property
    def path(self) -> Path:
        if self._path is not None:
            return self._path
        return self._root / self._rel

    @path.setter
    def path(self, value: Path) -> None:
        self._path = value

    @property
    def filename(self) -> str:
        if self._rel:
            return self._rel.rsplit("/", 1)[-1]
        return self._path.name if self._path is not None else ""

    @property
    def dt_utc(self) -> Optional[datetime]:
        if self._dt_utc is not None:
            return self._dt_utc
        if self.dt_local is None:
            return None
        return datetime.fromtimestamp(self.ts, timezone.utc)

    @dt_utc.setter
    def dt_utc(self, value: Optional[datetime]) -> None:
        self._dt_utc = value
        if value is not None:
            self.ts = value.timestamp()

    @property
    def transcript_text(self) -> str:
        return self.transcript.text if self.transcript else ""

    @property
    def transcript_status(self) -> str:
        """'pending' = haven't tried transcribing yet (distinguishes it from the real statuses)."""
        return self.transcript.status if self.transcript else "pending"

    @property
    def freq_mhz(self) -> float:
        return self.freq_hz / 1_000_000.0

    @property
    def freq_label(self) -> str:
        from falconsdr.playback.organizer import format_freq_label
        return format_freq_label(self.freq_hz)

    @property
    def size_bytes(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    @property
    def duration_sec(self) -> float:
        if self.quality is not None:
            return self.quality.duration_sec
        return 0.0

    @property
    def snr_db(self) -> float:
        return self.quality.snr_db if self.quality else float("nan")

    @property
    def quality_score(self) -> float:
        return self.quality.quality_score if self.quality else float("nan")

    def cache_key(self) -> str:
        st = self.path.stat()
        return f"{self.path}|{st.st_size}|{int(st.st_mtime)}"
