"""DSP helpers: dBFS level detection and AM/NFM/WFM demodulation to audio.

Airband ATC voice (118-136 MHz) is AM, hence the default. WFM gets its own
wideband path (_demod_wfm): decimating to AUDIO_RATE first would filter its
+/-75 kHz deviation away.
"""
from __future__ import annotations

import numpy as np
from scipy.signal import butter, firwin, lfilter, resample_poly, upfirdn

from .models import Modulation

_EPS = 1e-12

# WFM discriminator rate - keeps broadcast FM's ~200 kHz intact (capped to
# the capture rate).
WFM_DISCRIMINATOR_RATE = 200_000
# FM (wide): amateur, GMRS and marine voice use +/-5 kHz deviation (16K0F3E, ~16 kHz occupied) - wider than the
# 12.5 kS/s complex baseband NFM is decimated to, whose filter cut the peaks (gritty audio, 4.3 % THD on a 1 kHz tone).
# FM is discriminated at 25 kS/s behind a +/-7.5 kHz channel filter, then the audio is resampled to audio_rate.
# The cutoff is a trade-off (measured, 1 kHz tone at +/-5 kHz, voice-like FM neighbour): +/-8 kHz gave 0.3 % THD but
# a neighbour 12.5/15 kHz away and 30 dB stronger took SINAD to ~5 dB; +/-7.5 kHz with 127 taps keeps 0.6 % THD, beats
# NFM with neighbours up to +20 dB at any spacing and ~doubles the margin at +30 dB. Crowded channels: stay on NFM.
FM_CHANNEL_CUTOFF_HZ = 7_500
FM_CHANNEL_TAPS = 127
FM_DISCRIMINATOR_RATE = 25_000
# De-emphasis: 50 us is the European standard (the Americas use 75 us).
WFM_DEEMPHASIS_TAU_S = 50e-6

# Output leveler (_apply_agc): tracks the RMS of the voice and scales it to one
# target level, so a distant aircraft (AM, ~-42 dBFS) and a strong NFM channel
# (~-18 dBFS) come out equally loud. A persistent envelope follower across
# calls, never a per-chunk normalization - that pulled noise-only chunks up to
# voice loudness and destroyed the real SNR (gotcha 25).
_AGC_TARGET_RMS = 0.12              # about -18 dBFS: where strong NFM speech already sat
# Fast attack so a loud burst is caught within a block or two; slow release so
# the gap between two words isn't pumped up.
_AGC_ATTACK_TAU_S = 0.03
_AGC_RELEASE_TAU_S = 0.8
# A block this far below the tracked level is a pause (or noise), not quieter
# speech: the level is held and only drifts down very slowly, so the noise
# between words is not amplified - the job the old fixed envelope floor did.
_AGC_PAUSE_RATIO = 0.2
_AGC_PAUSE_TAU_S = 8.0
# Gain limits: +21 dB for the weakest voice, -20 dB for a strong one. Beyond
# that a signal is noise or a test tone and isn't "levelled".
_AGC_MAX_GAIN = 12.0
_AGC_MIN_GAIN = 0.1
# Soft limiter above this: a burst that beats the attack never hard-clips.
_LIMITER_KNEE = 0.8
# AM carrier tracking (see demod()): the audio is divided by it, so its level
# is the modulation depth and no longer depends on how far away the aircraft is.
_CARRIER_RISE_TAU_S = 0.1
_CARRIER_FALL_TAU_S = 0.6

# SSB: Re{} of the baseband recovers the audio for either sideband; USB/LSB
# only decides which side gets centered on 0 Hz and kept by a tight lowpass,
# so the opposite side (noise, a neighbour) is rejected.
SSB_BANDWIDTH_HZ = 2700.0
_SSB_HALF_BW_HZ = SSB_BANDWIDTH_HZ / 2.0
_DIGITAL_CHANNEL_CUTOFF_HZ = 6500.0  # -6 dB of the channel filter in front of the digital-voice discriminator (12.5 kHz channel)

# AM/NFM audio lowpass after demodulation. Voice ends at ~3 kHz; above it
# real recordings held only noise (~1 dB SNR) and narrowband spikes the
# noise reducer can't track. SSB already has its own filter, WFM keeps its
# full bandwidth.
VOICE_LOWPASS_HZ = 3500.0


def level_dbfs(iq: np.ndarray) -> float:
    """RMS power of a complex baseband block, expressed in dBFS (0 dB = full scale)."""
    if iq.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.abs(iq) ** 2)))
    return 20.0 * np.log10(max(rms, _EPS))


def _resample_rate(x: np.ndarray, from_rate: float, to_rate: float) -> np.ndarray:
    up = int(round(to_rate))
    down = int(round(from_rate))
    g = np.gcd(up, down)
    return resample_poly(x, up // g, down // g)


class StreamResampler:
    """resample_poly over a stream, block by block, with the same output as
    one call on the whole stream: each block is processed with enough of the
    previous one in front that the filter never sees the zero padding at a
    block edge (resample_poly alone would put a glitch every block - harmless
    for voice, but a lost symbol every 30 ms for digital voice). The price is
    a delay of half the filter, well under a millisecond."""

    _HALF_LEN = 10  # resample_poly's default: filter half-length = 10 * max(up, down) taps
    _PRE_MIN_FACTOR = 3        # a pre-decimation by less than this is not worth a second stage
    _PRE_RATIO = 8             # the exact stage runs at about this many times the output rate
    _PRE_ATTENUATION_DB = 80.0

    def __init__(self, from_rate: float, to_rate: float, predecimate: bool = True, _taps: np.ndarray | None = None,
                 _ratio: tuple[int, int] | None = None):
        """With a large ratio (2.4 MS/s -> 12.5 kS/s is 192:1; a HackRF's 10 MS/s far more) the exact filter -
        20 multiplications per INPUT sample whatever the ratio - is run in two steps: first a short low-pass
        decimation by D to about 8x the output rate (a wide transition band is all it needs: only what could alias
        into the output band must go, 80 dB), then the same exact resampler as before on D times fewer samples.
        Same result to well below audibility, 3-5x less work. ``predecimate=False`` is the single stage."""
        up, down = _ratio or (int(round(to_rate)), int(round(from_rate)))
        self._pre: "StreamResampler | None" = None
        if _ratio is None:
            factor = int(from_rate // (self._PRE_RATIO * to_rate))
            if predecimate and factor >= self._PRE_MIN_FACTOR:
                fs2 = from_rate / factor
                width = (fs2 - to_rate) / from_rate                      # transition width relative to fs
                numtaps = int(np.ceil((self._PRE_ATTENUATION_DB - 7.95) / (2.285 * 2 * np.pi * width))) | 1
                beta = 0.1102 * (self._PRE_ATTENUATION_DB - 8.7)
                taps = firwin(numtaps, fs2 / 2, window=("kaiser", beta), fs=from_rate)
                self._pre = StreamResampler(from_rate, from_rate / factor, _taps=taps, _ratio=(1, factor))
                up, down = int(round(to_rate)) * factor, int(round(from_rate))   # exact: to_rate / (from_rate / factor)
        g = np.gcd(up, down)
        self.up, self.down = up // g, down // g
        self._taps = _taps
        if _taps is not None:
            half_up = (len(_taps) - 1) // 2
            h = np.asarray(_taps, dtype=np.float32) * np.float32(self.up)
        else:
            max_rate = max(self.up, self.down)
            half_up = self._HALF_LEN * max_rate
            if self.up == self.down == 1:
                h = np.ones(1, dtype=np.float32)
                half_up = 0
            else:
                h = (firwin(2 * half_up + 1, 1.0 / max_rate, window=("kaiser", 5.0)) * self.up).astype(np.float32)
        # Pre-pad filter taps once (mirrors scipy.signal.resample_poly) so process()
        # never recomputes firwin() or reallocates padded taps on every 30 ms tick.
        n_pre_pad = self.down - (half_up % self.down)
        self._n_pre_remove = (half_up + n_pre_pad) // self.down
        self._h32 = np.concatenate((
            np.zeros(n_pre_pad, dtype=np.float32),
            h,
            np.zeros(self.down, dtype=np.float32),
        ))
        self._half = -(-half_up // self.up)  # in input samples
        self._hist = np.zeros(0, dtype=np.complex64)
        self._start = 0   # stream index of _hist[0], always a multiple of down
        self._next = 0    # next output index to emit

    def process(self, x: np.ndarray) -> np.ndarray:
        if self._pre is not None:
            x = self._pre.process(x)
        if self._hist.size:
            seg = np.concatenate([self._hist, x])
        else:
            seg = np.asarray(x)
        end = self._start + seg.size
        first = self._start * self.up // self.down  # output index of y[0]
        last = (end - self._half) * self.up // self.down  # outputs from here on still see the edge
        lo = max(self._next, first)
        hi = max(lo, last)
        if hi <= lo:
            out = np.zeros(0, dtype=np.complex64 if np.iscomplexobj(seg) else np.float32)
        elif self.up == self.down == 1:
            out = seg[lo - first:hi - first]
        else:
            s0 = self._n_pre_remove + (lo - first)
            s1 = self._n_pre_remove + (hi - first)
            if np.iscomplexobj(seg):
                c = seg.astype(np.complex64, copy=False)
                re = upfirdn(self._h32, c.real, self.up, self.down)[s0:s1]
                im = upfirdn(self._h32, c.imag, self.up, self.down)[s0:s1]
                out = (re + 1j * im).astype(np.complex64, copy=False)
            else:
                r = seg.astype(np.float32, copy=False)
                out = upfirdn(self._h32, r, self.up, self.down)[s0:s1]
        self._next = max(self._next, last)
        keep_from = (self._next * self.down // self.up - 2 * self._half) // self.down * self.down
        keep_from = max(self._start, keep_from)
        self._hist = seg[keep_from - self._start:]
        self._start = keep_from
        return out


class Demodulator:
    """Converts IQ at `sample_rate` into mono audio at `audio_rate`, keeping
    state (DC estimate, FM phase, filter memory) across calls so a burst
    starting mid-block doesn't click.
    """

    def __init__(self, sample_rate: float, audio_rate: int = 12500):
        self.sample_rate = sample_rate
        self.audio_rate = audio_rate
        self._dc_zi = np.zeros(1)  # lfilter state for the AM DC-blocker, see demod()
        self._prev_phase = 0.0
        self._mix_index = 0
        self._mix_key: tuple | None = None   # (block size, shift) of _mix_base
        self._mix_base: np.ndarray | None = None
        self._deemph_zi = np.zeros(1)
        self._agc_level = _AGC_TARGET_RMS    # tracked voice RMS (input scale); starts "on target" = gain 1
        self._agc_gain: float | None = None  # gain at the end of the previous block
        self._carrier: float | None = None   # AM: smoothed carrier amplitude
        # Lowest carrier amplitude AM is divided by. The engine sets it just under the trigger level so that
        # noise (no carrier) is not scaled up to speech loudness; 0 = no floor.
        self.carrier_floor = 0.0
        self._last_mod: Modulation | None = None
        # Filters built on first use.
        self._ssb_ba = None
        self._ssb_zi = None
        self._ssb_mix_index = 0
        self._voice_lpf_ba = None
        self._voice_lpf_zi = None
        self._stream_resampler: StreamResampler | None = None  # discriminate() only
        self._afc_rad = 0.0        # discriminate(): frequency offset of the carrier, radians/sample
        self._afc_phase = 0.0
        self._afc_power = 0.0      # recent peak block power, to skip blocks without the carrier
        self._afc_started = False
        self._chan_taps: np.ndarray | None = None
        self._chan_zi: np.ndarray | None = None
        self._decim_resampler: StreamResampler | None = None  # _decimate() / WFM stage 1
        self._decim_rate: float | None = None
        self._audio_resampler: StreamResampler | None = None  # WFM stage 2 (real audio)
        self._fm_taps: np.ndarray | None = None               # FM: channel filter at FM_DISCRIMINATOR_RATE
        self._fm_zi: np.ndarray | None = None
        self._fm_audio_resampler: StreamResampler | None = None  # FM: 25 kS/s -> audio_rate (not WFM's, other input rate)

    def reset(self) -> None:
        self._prev_phase = 0.0
        self._mix_index = 0
        self._dc_zi = np.zeros(1)
        self._deemph_zi = np.zeros(1)
        self._agc_level = _AGC_TARGET_RMS
        self._agc_gain = None
        self._carrier = None
        self._ssb_ba = None
        self._ssb_zi = None
        self._ssb_mix_index = 0
        self._voice_lpf_ba = None
        self._voice_lpf_zi = None
        self._stream_resampler = None
        self._decim_resampler = None
        self._decim_rate = None
        self._audio_resampler = None
        self._fm_zi = None
        self._fm_audio_resampler = None
        self._afc_rad, self._afc_phase, self._afc_power, self._afc_started = 0.0, 0.0, 0.0, False
        self._chan_zi = None

    def _ensure_ssb_filter(self) -> None:
        if self._ssb_ba is not None:
            return
        nyq = self.audio_rate / 2.0
        self._ssb_ba = butter(4, min(_SSB_HALF_BW_HZ / nyq, 0.99), btype="lowpass")
        self._ssb_zi = np.zeros(max(len(self._ssb_ba[0]), len(self._ssb_ba[1])) - 1)

    def _demod_ssb(self, baseband: np.ndarray, sideband: Modulation) -> np.ndarray:
        """USB/LSB product detector. demod() has already centered the wanted
        sideband on 0 Hz; after the lowpass, that shift must be undone
        before Re{}, or the audio comes out pitch-shifted."""
        self._ensure_ssb_filter()
        baseband, self._ssb_zi = lfilter(*self._ssb_ba, baseband, zi=self._ssb_zi)

        extra = _SSB_HALF_BW_HZ if sideband == Modulation.USB else -_SSB_HALF_BW_HZ
        n = baseband.size
        rate = int(round(self.audio_rate))
        t = (self._ssb_mix_index + np.arange(n)) / self.audio_rate
        baseband = baseband * np.exp(2j * np.pi * extra * t)
        self._ssb_mix_index = (self._ssb_mix_index + n) % rate

        return baseband.real

    def _apply_voice_lowpass(self, audio: np.ndarray) -> np.ndarray:
        if self._voice_lpf_ba is None:
            nyq = self.audio_rate / 2.0
            self._voice_lpf_ba = butter(4, min(VOICE_LOWPASS_HZ / nyq, 0.99), btype="lowpass")
            self._voice_lpf_zi = np.zeros(max(len(self._voice_lpf_ba[0]), len(self._voice_lpf_ba[1])) - 1)
        audio, self._voice_lpf_zi = lfilter(*self._voice_lpf_ba, audio, zi=self._voice_lpf_zi)
        return audio

    def _decimate(self, x: np.ndarray) -> np.ndarray:
        # Resample *before* demodulating: resample_poly's anti-alias filter is
        # what keeps neighbouring channels out (gotcha 7). AM/NFM only.
        # Streamed, not per block: resample_poly on a 30 ms block sags the
        # signal at both block edges = a 33 Hz buzz on AM (gotcha 48).
        return self._stream_decimate(x, self.audio_rate)

    def _stream_decimate(self, x: np.ndarray, rate: float) -> np.ndarray:
        if self._decim_resampler is None or self._decim_rate != rate:
            self._decim_resampler = StreamResampler(self.sample_rate, rate)
            self._decim_rate = rate
        return self._decim_resampler.process(x)

    def channelize_iq(self, iq: np.ndarray, offset_hz: float, rate: int = 72_000) -> np.ndarray:
        """Mixes a channel ``offset_hz`` away from window center to baseband and
        decimates it cleanly to ``rate`` complex64 samples/s (e.g. 72 kS/s for TETRA)."""
        if iq.size == 0:
            return np.zeros(0, dtype=np.complex64)
        if offset_hz:
            iq = self._mix(iq, offset_hz)
        return np.ascontiguousarray(self._stream_decimate(iq, rate), dtype=np.complex64)

    def _deemphasize(self, audio: np.ndarray, rate: float, zi: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        dt = 1.0 / rate
        alpha = dt / (WFM_DEEMPHASIS_TAU_S + dt)
        return lfilter([alpha], [1.0, -(1.0 - alpha)], audio, zi=zi)

    def _demod_wfm(self, iq: np.ndarray) -> np.ndarray:
        # Discriminate at a wide rate (full +/-75 kHz swing), de-emphasize,
        # then narrow the audio down to audio_rate.
        intermediate_rate = min(WFM_DISCRIMINATOR_RATE, int(round(self.sample_rate)))
        baseband = self._stream_decimate(iq, intermediate_rate)
        phase = np.angle(baseband)
        phase = np.unwrap(np.concatenate(([self._prev_phase], phase)))
        self._prev_phase = phase[-1]
        composite = np.clip(np.diff(phase), -3.0, 3.0)

        audio, self._deemph_zi = self._deemphasize(composite, intermediate_rate, self._deemph_zi)
        if intermediate_rate != self.audio_rate:
            if self._audio_resampler is None:
                self._audio_resampler = StreamResampler(intermediate_rate, self.audio_rate)
            audio = self._audio_resampler.process(audio).real  # complex in, imag stays 0
        return audio

    def _demod_fm(self, iq: np.ndarray) -> np.ndarray:
        """Wide FM: discriminator at 25 kS/s behind a +/-FM_CHANNEL_CUTOFF_HZ channel filter, so +/-5 kHz deviation is
        not clipped; audio scaled to the units of NFM's 12.5 kS/s discriminator (same AGC input), then resampled."""
        rate = FM_DISCRIMINATOR_RATE
        baseband = self._stream_decimate(iq, rate)
        if baseband.size == 0:          # a block shorter than one 25 kS/s sample: lfilter() refuses an empty input
            return np.zeros(0, dtype=np.float32)
        if self._fm_taps is None or self._fm_zi is None:
            self._fm_taps = firwin(FM_CHANNEL_TAPS, FM_CHANNEL_CUTOFF_HZ, fs=rate).astype(np.float32)
            self._fm_zi = np.zeros(self._fm_taps.size - 1, dtype=np.complex64)
        baseband, self._fm_zi = lfilter(self._fm_taps, [1.0], baseband, zi=self._fm_zi)
        phase = np.unwrap(np.concatenate(([self._prev_phase], np.angle(baseband))))
        self._prev_phase = phase[-1]
        audio = np.clip(np.diff(phase), -3.0, 3.0) * (rate / self.audio_rate)
        if self._fm_audio_resampler is None:
            self._fm_audio_resampler = StreamResampler(rate, self.audio_rate)
        audio = np.real(self._fm_audio_resampler.process(audio))
        return self._apply_voice_lowpass(audio)

    def _mix(self, iq: np.ndarray, shift_hz: float) -> np.ndarray:
        """Moves the channel ``shift_hz`` away from the tuner's centre to 0 Hz, continuing the phase of the previous
        block. exp(-2j*pi*f*(i0 + k)/fs) = a constant turn per block x one vector that only depends on (f, n): the
        vector is built once per channel and reused every block - the per-sample sin/cos was a third of the cost of
        a slot at 10 MS/s. Same values as before to ~1e-7."""
        n = iq.size
        if self._mix_key != (n, shift_hz):
            self._mix_base = np.exp(-2j * np.pi * shift_hz * (np.arange(n) / self.sample_rate)).astype(np.complex64)
            self._mix_key = (n, shift_hz)
        turn = np.complex64(np.exp(-2j * np.pi * shift_hz * (self._mix_index / self.sample_rate)))
        self._mix_index = (self._mix_index + n) % int(round(self.sample_rate))
        out = iq * self._mix_base
        out *= turn
        return out

    def discriminate(self, iq: np.ndarray, offset_hz: float, rate: int) -> np.ndarray:
        """Raw FM discriminator output at ``rate`` (radians/sample) - what a
        digital voice decoder needs: no voice filter, no de-emphasis, no AGC."""
        if iq.size == 0:
            return np.zeros(0, dtype=np.float32)
        if offset_hz:
            iq = self._mix(iq, offset_hz)
        if self._stream_resampler is None:
            # Single stage on purpose: digital voice decoding is the one consumer nobody here can test against a real
            # decoder, so it keeps the filter it was built and checked with.
            self._stream_resampler = StreamResampler(self.sample_rate, rate, predecimate=False)
        baseband = self._stream_resampler.process(iq)
        if baseband.size < 2:
            return np.zeros(0, dtype=np.float32)
        baseband = self._channel_filter(self._remove_offset(baseband), rate)
        phase = np.unwrap(np.concatenate(([self._prev_phase], np.angle(baseband))))
        self._prev_phase = phase[-1]
        return np.diff(phase).astype(np.float32)

    def _remove_offset(self, bb: np.ndarray) -> np.ndarray:
        """Takes the carrier's frequency error (a dongle's ppm: ~5 kHz of discriminator DC at 450 MHz) out of the
        baseband before the channel filter: the DC would clip the int16 the decoder reads, and an offset past the
        filter edge would cut the signal. Estimate = mean phase step of the whole block (power-weighted, 4FSK
        averages to zero), smoothed; blocks without the carrier (TDMA gaps) are skipped."""
        power = float(np.mean(bb.real ** 2 + bb.imag ** 2))
        if not self._afc_started or power >= 0.25 * self._afc_power:
            est = float(np.angle(np.sum(bb[1:] * np.conj(bb[:-1]))))
            self._afc_rad = est if not self._afc_started else self._afc_rad + 0.3 * (est - self._afc_rad)
            self._afc_started = True
        self._afc_power = max(power, 0.98 * self._afc_power)
        turn = np.exp(-1j * (self._afc_phase + self._afc_rad * np.arange(bb.size))).astype(np.complex64)
        self._afc_phase = (self._afc_phase + self._afc_rad * bb.size) % (2 * np.pi)
        return bb * turn

    def _channel_filter(self, bb: np.ndarray, rate: int) -> np.ndarray:
        """One 12.5 kHz channel (DMR, C4FM) out of the 48 kHz baseband: a neighbouring channel 10 dB weaker
        otherwise wrecks the FM discriminator (capture), and the noise bandwidth is 3.7x smaller."""
        if self._chan_taps is None or self._chan_zi is None:
            self._chan_taps = firwin(101, _DIGITAL_CHANNEL_CUTOFF_HZ, fs=rate).astype(np.float32)
            self._chan_zi = np.zeros(self._chan_taps.size - 1, dtype=np.complex64)
        out, self._chan_zi = lfilter(self._chan_taps, [1.0], bb, zi=self._chan_zi)
        return out.astype(np.complex64)

    def demod(self, iq: np.ndarray, modulation: Modulation, offset_hz: float = 0.0) -> np.ndarray:
        """Returns mono audio as a 1-D float32 array."""
        if iq.size == 0:
            return np.zeros(0, dtype=np.float32)
        self._last_mod = modulation

        # USB/LSB add half the SSB bandwidth to the mix, centering the wanted
        # sideband on 0 Hz - even when offset_hz is 0.
        total_shift_hz = offset_hz
        if modulation == Modulation.USB:
            total_shift_hz += _SSB_HALF_BW_HZ
        elif modulation == Modulation.LSB:
            total_shift_hz -= _SSB_HALF_BW_HZ

        if total_shift_hz:
            # The tuner sits on the window center - mix this channel to baseband.
            iq = self._mix(iq, total_shift_hz)

        if modulation == Modulation.WFM:
            audio = self._demod_wfm(iq)
        elif modulation == Modulation.FM:
            audio = self._demod_fm(iq)
        else:
            baseband = self._decimate(iq)
            if modulation in (Modulation.USB, Modulation.LSB):
                audio = self._demod_ssb(baseband, modulation)
            elif modulation == Modulation.AM:
                # DC-block the envelope (one-pole: dc += alpha * (v - dc)).
                env = np.abs(baseband)
                alpha = 0.05
                dc, self._dc_zi = lfilter([alpha], [1.0, -(1.0 - alpha)], env, zi=self._dc_zi)
                # Divided by the carrier, like a real AM receiver's AGC: the audio is then the
                # modulation depth, the same for an aircraft 5 km or 80 km away.
                audio = (env - dc) / self._track_carrier(env)
                audio = self._apply_voice_lowpass(audio)
            else:
                phase = np.angle(baseband)
                phase = np.unwrap(np.concatenate(([self._prev_phase], phase)))
                self._prev_phase = phase[-1]
                audio = np.clip(np.diff(phase), -3.0, 3.0)
                audio = self._apply_voice_lowpass(audio)

        audio = audio.astype(np.float32)
        audio = self._apply_agc(audio)
        return np.clip(audio, -1.0, 1.0).astype(np.float32)

    def _track_carrier(self, env: np.ndarray) -> float:
        """Smoothed AM carrier amplitude: follows a stronger carrier quickly and a weaker one slowly, and
        never goes below ``carrier_floor``."""
        if env.size == 0:
            return max(self._carrier or 0.0, self.carrier_floor, 1e-6)
        mean = float(np.mean(env))
        if self._carrier is None:
            self._carrier = mean
        else:
            tau = _CARRIER_RISE_TAU_S if mean > self._carrier else _CARRIER_FALL_TAU_S
            self._carrier += (mean - self._carrier) * (1.0 - np.exp(-env.shape[0] / self.audio_rate / tau))
        return max(self._carrier, self.carrier_floor, 1e-6)

    def _apply_agc(self, audio: np.ndarray) -> np.ndarray:
        """Scales ``audio`` so the tracked voice level reaches _AGC_TARGET_RMS, then soft-limits it."""
        if audio.size == 0:
            return audio
        rms = float(np.sqrt(np.mean(audio * audio)))
        dt = audio.shape[0] / self.audio_rate
        if rms > self._agc_level:
            tau = _AGC_ATTACK_TAU_S
        elif rms > self._agc_level * _AGC_PAUSE_RATIO:
            tau = _AGC_RELEASE_TAU_S
        else:
            tau = _AGC_PAUSE_TAU_S
        self._agc_level += (rms - self._agc_level) * (1.0 - np.exp(-dt / tau))
        self._agc_level = max(self._agc_level, 1e-9)
        gain = min(max(_AGC_TARGET_RMS / self._agc_level, _AGC_MIN_GAIN), _AGC_MAX_GAIN)
        # Ramp from the previous block's gain: one step per 30 ms block is a
        # 33 Hz click train while someone speaks (gotcha 48). Smoothstep was
        # tried and measured worse.
        start = gain if self._agc_gain is None else self._agc_gain
        self._agc_gain = gain
        out = audio * np.linspace(start, gain, audio.size + 1, dtype=np.float32)[1:]
        over = np.abs(out) > _LIMITER_KNEE
        if over.any():
            room = 1.0 - _LIMITER_KNEE
            out[over] = np.sign(out[over]) * (_LIMITER_KNEE + room * np.tanh((np.abs(out[over]) - _LIMITER_KNEE) / room))
        return out

    def notify_rf_gain_change(self, linear_factor: float) -> None:
        """Pre-scales what depends on the RF level by a known RF gain step (SoftwareAgc) before audio at
        the new level arrives - otherwise the step was heard as a jump, like a different transmission
        starting. AM is divided by its carrier (carrier follows the step); SSB's audio follows the RF
        level directly; FM does not depend on it."""
        if self._carrier is not None:
            self._carrier *= linear_factor
        if self._last_mod in (Modulation.USB, Modulation.LSB):
            self._agc_level = max(self._agc_level * linear_factor, 1e-9)


class NoiseReducer:
    """Streaming spectral-gate noise reducer for demodulated audio.

    The receiver's broadband noise is in every frame, voice is intermittent.
    Per-bin noise power is estimated by minimum statistics (Martin 2001): the
    minimum of a short-EMA-smoothed power over a trailing ~1.5 s (a plain
    frame-to-frame min-follower chases random noise dips). Spectral
    subtraction with oversubtraction and a floor then attenuates bins near
    that estimate. 41 ms STFT frames at 75% overlap, stateful across calls.
    """

    FRAME_SIZE = 512
    HOP_SIZE = FRAME_SIZE // 4  # 75% overlap keeps bin-gain changes smooth
    OVER_SUBTRACTION = 2.0
    SPECTRAL_FLOOR = 0.06        # -24 dB floor: avoids gappy/gated "musical noise"
    SMOOTH_TAU_S = 0.08          # short-term power smoothing before min-tracking
    MIN_WINDOW_S = 1.5           # trailing window the noise floor is the minimum over

    def __init__(self, sample_rate: int):
        self.sample_rate = sample_rate
        from scipy.signal.windows import hann
        self._window = hann(self.FRAME_SIZE, sym=False).astype(np.float64)
        self._norm = self._measure_ola_norm()
        self._smooth_coef = self._tau_to_coef(self.SMOOTH_TAU_S)
        self._min_window_frames = max(1, round(self.MIN_WINDOW_S * self.sample_rate / self.HOP_SIZE))
        self.reset()

    def _tau_to_coef(self, tau_s: float) -> float:
        return float(np.exp(-self.HOP_SIZE / (self.sample_rate * tau_s)))

    def _measure_ola_norm(self) -> float:
        """Overlap-add of the analysis window with itself settles to a
        constant (COLA); measure it numerically instead of assuming the
        textbook constant so a future window/hop change can't go silently
        wrong.
        """
        probe_len = self.FRAME_SIZE * 6
        probe = np.zeros(probe_len)
        pos = 0
        while pos + self.FRAME_SIZE <= probe_len:
            probe[pos:pos + self.FRAME_SIZE] += self._window
            pos += self.HOP_SIZE
        return float(probe[probe_len // 2])

    def reset(self) -> None:
        self._in_buf = np.zeros(0, dtype=np.float64)
        self._ola = np.zeros(self.FRAME_SIZE, dtype=np.float64)
        self._smoothed_power: np.ndarray | None = None
        n_bins = self.FRAME_SIZE // 2 + 1
        self._min_buf = np.full((self._min_window_frames, n_bins), np.inf, dtype=np.float64)
        self._min_buf_pos = 0
        self._min_buf_filled = 0

    def process(self, audio: np.ndarray, strength: float = 1.0) -> np.ndarray:
        """Apply noise reduction; `strength` in [0, 1] blends between the
        original spectrum (0) and the fully gated one (1), so it can be
        dialled in live without clicking.
        """
        if audio.size == 0:
            return audio
        strength = float(np.clip(strength, 0.0, 1.0))
        self._in_buf = np.concatenate([self._in_buf, audio.astype(np.float64)])

        out_hops = []
        while self._in_buf.size >= self.FRAME_SIZE:
            frame = self._in_buf[: self.FRAME_SIZE]
            self._in_buf = self._in_buf[self.HOP_SIZE:]

            spec = np.fft.rfft(frame * self._window)
            power = spec.real ** 2 + spec.imag ** 2

            if self._smoothed_power is None:
                self._smoothed_power = power.copy()
            else:
                sc = self._smooth_coef
                self._smoothed_power = sc * self._smoothed_power + (1 - sc) * power

            self._min_buf[self._min_buf_pos] = self._smoothed_power
            self._min_buf_pos = (self._min_buf_pos + 1) % self._min_window_frames
            self._min_buf_filled = min(self._min_buf_filled + 1, self._min_window_frames)
            noise_power = self._min_buf[: self._min_buf_filled].min(axis=0)

            with np.errstate(divide="ignore", invalid="ignore"):
                gated_gain = 1.0 - self.OVER_SUBTRACTION * np.sqrt(
                    noise_power / np.maximum(power, 1e-20)
                )
            gated_gain = np.clip(gated_gain, self.SPECTRAL_FLOOR, 1.0)
            gain = 1.0 - strength * (1.0 - gated_gain)

            out_frame = np.fft.irfft(spec * gain, n=self.FRAME_SIZE)
            self._ola += out_frame
            out_hops.append((self._ola[: self.HOP_SIZE] / self._norm).copy())
            self._ola = np.concatenate([self._ola[self.HOP_SIZE:], np.zeros(self.HOP_SIZE)])

        if not out_hops:
            return np.zeros(0, dtype=np.float32)
        return np.clip(np.concatenate(out_hops), -1.0, 1.0).astype(np.float32)
