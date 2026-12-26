//! Morse (CW) decoder: tone tracking, an adaptive envelope detector, and timing learned from the elements themselves.

use crate::dsp::{floor_power, power_spectrum, FirDecimator, Nco, C32, FS};
use crate::out;
use crate::tables::MORSE;
use std::collections::VecDeque;

const N: usize = 2048;
const DECIM: usize = 25; // envelope at 500 Hz: 2 ms steps
const STEP_MS: f32 = 1000.0 * DECIM as f32 / FS;

pub struct Cw {
    /// Fixed speed and tone, or None to find them.
    wpm: Option<f32>,
    tone: Option<f32>,
    /// Decision level between silence and tone, 0.2 ... 0.8.
    threshold: f32,
    nco: Nco,
    lpf: FirDecimator,
    lpf2: Vec<C32>,
    audio: VecDeque<f32>,
    /// Audio kept back until a tone is found, so the first letters are not lost.
    waiting: Vec<f32>,
    since_look: usize,
    found: bool,
    missing: u32,
    peak: f32,
    noise: f32,
    on: bool,
    run: u32,
    marks: VecDeque<f32>,
    dit: f32,
    symbol: String,
    pending: Vec<(bool, f32)>,
    spaced: bool,
    snr_db: f32,
    /// A weak tone seen by the last look: believed when the next one finds it in the same place.
    candidate: Option<f32>,
}

impl Cw {
    pub fn new(wpm: Option<f32>, tone: Option<f32>, threshold: f32) -> Self {
        Self {
            wpm, tone, threshold: threshold.clamp(0.2, 0.8),
            nco: Nco::new(tone.unwrap_or(700.0)),
            lpf: FirDecimator::new(60.0, 251, DECIM),
            lpf2: Vec::new(),
            audio: VecDeque::new(), waiting: Vec::new(), since_look: 0, found: false, missing: 0,
            peak: 0.0, noise: 0.0, on: false, run: 0,
            marks: VecDeque::new(), dit: 1200.0 / wpm.unwrap_or(20.0),
            symbol: String::new(), pending: Vec::new(), spaced: true, snr_db: 0.0,
            candidate: None,
        }
    }

    pub fn feed(&mut self, audio: &[f32], emit: &mut dyn FnMut(String)) {
        for &x in audio {
            self.audio.push_back(x);
            if self.audio.len() > N * 3 {
                self.audio.pop_front();
            }
            self.since_look += 1;
            if self.since_look >= N * 2 && self.audio.len() >= N * 3 {
                self.since_look = 0;
                self.look(emit);
            }
            if self.found {
                self.sample(x, emit);
            } else {
                self.waiting.push(x);
                if self.waiting.len() > N * 6 {
                    self.waiting.drain(..N * 2);
                }
            }
        }
    }

    /// Finds the strongest steady tone, or checks that ours is still there.
    fn look(&mut self, emit: &mut dyn FnMut(String)) {
        let x: Vec<f32> = self.audio.iter().copied().collect();
        let spec = power_spectrum(&x, N);
        let bin = FS / N as f32;
        let floor = floor_power(&spec, 250.0, 2400.0, bin).max(1e-12);
        let (lo, hi) = match self.tone {
            Some(t) => (t - 60.0, t + 60.0),
            None if self.found => (self.nco.hz() - 60.0, self.nco.hz() + 60.0),
            None => (300.0, 1500.0),
        };
        let range = (lo / bin).max(1.0) as usize..=((hi / bin) as usize).min(spec.len() - 2);
        let k = range.max_by(|&a, &b| spec[a].total_cmp(&spec[b])).unwrap_or(1);
        let (a, b, c) = (spec[k - 1].sqrt(), spec[k].sqrt(), spec[k + 1].sqrt());
        let hz = (k as f32 + if a + b + c > 0.0 { (c - a) / (a + b + c) } else { 0.0 }) * bin;
        self.snr_db = 10.0 * (spec[k] / floor).log10();
        let steady = self.candidate.is_some_and(|c| (c - hz).abs() < 5.0);
        self.candidate = (self.snr_db > 9.5).then_some(hz);
        let strong = self.snr_db > 13.0 || (self.snr_db > 9.5 && (steady || self.found));
        if self.found {
            self.missing = if strong { 0 } else { self.missing + 1 };
            if strong && self.tone.is_none() {
                self.nco.shift((hz - self.nco.hz()).clamp(-10.0, 10.0) * 0.5);
            }
            if self.missing > 1 {
                // About a second without the tone: a pause. Reading on would turn the noise into E, I and T.
                self.flush(emit);
                if !self.spaced {
                    self.spaced = true;
                    emit(out::text(" "));
                }
                self.found = false;
                self.waiting.clear();
            }
        } else if strong {
            self.found = true;
            self.missing = 0;
            self.nco = Nco::new(hz);
            // Levels of the envelope as this spectrum implies them, so the very first element is judged correctly.
            self.peak = spec[k].sqrt() / (N as f32 / 2.0);
            self.noise = (floor * 8.0 / (3.0 * N as f32) * 120.0 / FS).sqrt();
            for x in std::mem::take(&mut self.waiting) {
                self.sample(x, emit);
            }
        }
        emit(out::status("CW", self.found, self.nco.hz(), 1200.0 / self.dit, (self.snr_db / 30.0).clamp(0.0, 1.0)));
    }

    fn sample(&mut self, x: f32, emit: &mut dyn FnMut(String)) {
        let Some(z) = self.lpf.push(self.nco.mix(x)) else { return };
        // A second, short average matched to the speed: half a dit.
        let want = ((self.dit * 0.45 / STEP_MS) as usize).clamp(1, 24);
        self.lpf2.push(z);
        while self.lpf2.len() > want {
            self.lpf2.remove(0);
        }
        let env = self.lpf2.iter().fold(C32::default(), |s, z| s.add(*z)).abs() / self.lpf2.len() as f32;
        // Slow trackers of the tone level and of the noise between the elements.
        self.peak = if env > self.peak { self.peak + (env - self.peak) * 0.15 } else { self.peak * 0.9992 };
        self.noise += (env.min(self.peak * 0.5) - self.noise) * if env < self.noise { 0.05 } else { 0.004 };
        let level = self.noise + (self.peak - self.noise) * self.threshold;
        let usable = self.peak > 2.2 * self.noise && self.peak > 1e-5;
        let on = usable && if self.on { env > level * 0.85 } else { env > level * 1.1 };
        if on == self.on {
            self.run += 1;
            let ms = self.run as f32 * STEP_MS;
            if !self.on && ms > 5.0 * self.dit && !self.spaced {
                self.element(false, ms, emit);
            }
            return;
        }
        let ms = self.run as f32 * STEP_MS;
        if ms < (0.3 * self.dit).max(6.0) && !self.pending.is_empty() {
            // A glitch: join it with the run before it.
            let (was, before) = self.pending.pop().unwrap_or((on, 0.0));
            self.on = was;
            self.run = ((before + ms) / STEP_MS) as u32;
            return;
        }
        let state = self.on;
        self.on = on;
        self.run = 0;
        if let Some((s, t)) = self.pending.pop() {
            self.element(s, t, emit);
        }
        self.pending.push((state, ms));
    }

    fn element(&mut self, mark: bool, ms: f32, emit: &mut dyn FnMut(String)) {
        if mark {
            self.learn(ms);
            self.spaced = false;
            if ms > 0.35 * self.dit {
                self.symbol.push(if ms > 2.0 * self.dit { '-' } else { '.' });
            }
            return;
        }
        if ms > 2.0 * self.dit {
            // The last mark may still be waiting behind this silence.
            if let Some((true, t)) = self.pending.pop() {
                self.element(true, t, emit);
            }
            self.letter(emit);
        }
        if ms > 4.8 * self.dit && !self.spaced {
            self.spaced = true;
            emit(out::text(" "));
        }
    }

    fn letter(&mut self, emit: &mut dyn FnMut(String)) {
        if self.symbol.is_empty() {
            return;
        }
        let s = std::mem::take(&mut self.symbol);
        match MORSE.iter().find(|(_, c)| *c == s) {
            Some((t, _)) => emit(out::text(t)),
            None if s.len() <= 8 => emit(out::text("_")),
            None => {}
        }
    }

    /// Dits and dahs form two groups, 1:3; the dit is found from the split that explains the last marks best.
    fn learn(&mut self, ms: f32) {
        if self.wpm.is_some() || !(12.0..900.0).contains(&ms) {
            return;
        }
        self.marks.push_back(ms);
        if self.marks.len() > 24 {
            self.marks.pop_front();
        }
        let mut v: Vec<f32> = self.marks.iter().copied().collect();
        v.sort_by(|a, b| a.total_cmp(b));
        let cut = (1..v.len()).max_by(|&a, &b| (v[a] / v[a - 1]).total_cmp(&(v[b] / v[b - 1])));
        let dit = match cut {
            Some(c) if v[c] / v[c - 1] > 1.6 => {
                let dits: f32 = v[..c].iter().sum::<f32>() / c as f32;
                let dahs: f32 = v[c..].iter().sum::<f32>() / (v.len() - c) as f32;
                (dits + dahs / 3.0) / 2.0
            }
            // All alike: keep what fits the present speed better.
            _ => {
                let m = v[v.len() / 2];
                if m > 2.0 * self.dit { m / 3.0 } else { m }
            }
        };
        let k = if self.marks.len() < 8 { 0.6 } else { 0.25 };
        self.dit = (self.dit + (dit - self.dit) * k).clamp(1200.0 / 60.0, 1200.0 / 5.0);
    }

    fn flush(&mut self, emit: &mut dyn FnMut(String)) {
        if let Some((s, t)) = self.pending.pop() {
            self.element(s, t, emit);
        }
        if self.on && self.run > 0 {
            let ms = self.run as f32 * STEP_MS;
            self.element(true, ms, emit);
        }
        self.on = false;
        self.run = 0;
        self.letter(emit);
    }

    pub fn finish(&mut self, emit: &mut dyn FnMut(String)) {
        if !self.found {
            for x in std::mem::take(&mut self.waiting) {
                if self.snr_db > 10.0 {
                    self.sample(x, emit);
                }
            }
        }
        self.flush(emit);
    }
}
