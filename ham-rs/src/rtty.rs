//! RTTY (Baudot/ITA2 over FSK): tone-pair search, two matched filters, and a start/stop bit receiver.

use crate::dsp::{floor_power, power_spectrum, FirDecimator, Nco, C32, FS};
use crate::out;
use crate::tables::{ITA2_FIGS, ITA2_FIGURES, ITA2_LETTERS, ITA2_LTRS};
use std::collections::VecDeque;

const N: usize = 2048;
const DECIM: usize = 10;
const R: f32 = FS / DECIM as f32; // 1250 Hz
const SHIFTS: [f32; 5] = [170.0, 200.0, 425.0, 450.0, 850.0];
const BAUDS: [f32; 4] = [45.45, 50.0, 75.0, 100.0];

/// One start-stop receiver for a given speed and polarity. Several run side by side until one proves right.
struct Uart {
    baud: f32,
    reverse: bool,
    d: VecDeque<f32>,
    state: f32, // samples left to the next decision, < 0 = waiting for a start bit
    bit: usize,
    value: u8,
    figures: bool,
    text: String,
    good: f32,
    bad: f32,
}

impl Uart {
    fn new(baud: f32, reverse: bool) -> Self {
        Self { baud, reverse, d: VecDeque::new(), state: -1.0, bit: 0, value: 0, figures: false, text: String::new(), good: 0.0, bad: 0.0 }
    }

    /// `x` > 0 = mark. Characters are appended to `text`.
    fn push(&mut self, x: f32) {
        let x = if self.reverse { -x } else { x };
        let len = R / self.baud;
        // Average over one bit: the decisions are taken at the end of each bit.
        self.d.push_back(x);
        while self.d.len() > len.round() as usize {
            self.d.pop_front();
        }
        if self.state < 0.0 {
            // Start bit: a whole bit of space right after mark.
            let n = self.d.len();
            if n < len.round() as usize {
                return;
            }
            let sum: f32 = self.d.iter().sum::<f32>() / n as f32;
            if sum < -0.35 && self.d.iter().filter(|v| **v < 0.0).count() * 10 >= n * 8 {
                self.state = len;
                self.bit = 0;
                self.value = 0;
            }
            return;
        }
        self.state -= 1.0;
        if self.state > 0.0 {
            return;
        }
        let mean: f32 = self.d.iter().sum::<f32>() / self.d.len() as f32;
        if self.bit < 5 {
            if mean > 0.0 {
                self.value |= 1 << self.bit;
            }
            self.bit += 1;
            self.state += len;
            return;
        }
        // Stop bit: mark. At least one long; the next start bit is searched from here on.
        self.state = -1.0;
        self.good *= 0.96;
        self.bad *= 0.96;
        if mean > 0.15 {
            self.good += 1.0;
            self.decode();
        } else {
            self.bad += 1.0;
        }
        self.d.clear();
    }

    fn decode(&mut self) {
        match self.value {
            ITA2_FIGS => self.figures = true,
            ITA2_LTRS => self.figures = false,
            v => {
                let c = if self.figures { ITA2_FIGURES } else { ITA2_LETTERS }[v as usize];
                if v == 4 {
                    self.figures = false; // unshift on space, as amateur stations do
                }
                if c != 0 && c != 7 && c != b'\r' {
                    self.text.push(c as char);
                }
            }
        }
    }

    fn score(&self) -> f32 {
        if self.good + self.bad < 4.0 { 0.0 } else { self.good / (self.good + self.bad) }
    }
}

struct Pair {
    mark: (Nco, FirDecimator),
    space: (Nco, FirDecimator),
    env: (f32, f32),
}

pub struct Rtty {
    baud: Option<f32>,
    shift: Option<f32>,
    reverse: Option<bool>,
    /// Centre between the tones, when the user knows it.
    centre: Option<f32>,
    audio: VecDeque<f32>,
    since_look: usize,
    pair: Option<Pair>,
    found: (f32, f32), // low tone, shift
    uarts: Vec<Uart>,
    best: Option<usize>,
    missing: u32,
    snr_db: f32,
}

impl Rtty {
    pub fn new(baud: Option<f32>, shift: Option<f32>, reverse: Option<bool>, centre: Option<f32>) -> Self {
        Self { baud, shift, reverse, centre, audio: VecDeque::new(), since_look: 0, pair: None, found: (0.0, 0.0), uarts: Vec::new(), best: None, missing: 0, snr_db: 0.0 }
    }

    pub fn feed(&mut self, audio: &[f32], emit: &mut dyn FnMut(String)) {
        for &x in audio {
            self.audio.push_back(x);
            if self.audio.len() > N * 5 {
                self.audio.pop_front();
            }
            self.since_look += 1;
            if self.since_look >= N * 2 && self.audio.len() >= N * 3 {
                self.since_look = 0;
                self.look(emit);
            }
            self.sample(x);
        }
        self.publish(emit);
    }

    /// Looks for two tones the right distance apart that stand out of the noise by a similar amount.
    fn look(&mut self, emit: &mut dyn FnMut(String)) {
        let x: Vec<f32> = self.audio.iter().copied().collect();
        let spec = power_spectrum(&x, N);
        let bin = FS / N as f32;
        let floor = floor_power(&spec, 250.0, 2900.0, bin).max(1e-12);
        let at = |hz: f32| {
            let k = (hz / bin).round() as usize;
            (k.saturating_sub(1)..=k + 1).filter_map(|i| spec.get(i)).sum::<f32>() / 3.0
        };
        let shifts: Vec<f32> = self.shift.map_or(SHIFTS.to_vec(), |s| vec![s]);
        let mut best = (0.0f32, 0.0f32, 0.0f32);
        for &s in &shifts {
            let (lo, hi) = match self.centre {
                Some(c) => (c - s / 2.0 - 40.0, c - s / 2.0 + 40.0),
                None => (300.0, 2900.0 - s),
            };
            let mut f = lo.max(200.0);
            while f <= hi {
                let (a, b) = (at(f), at(f + s));
                // Between the tones there must be a dip, or a single wide signal would pass for a pair.
                let dip = at(f + s / 2.0);
                let weak = a.min(b);
                if weak > 2.0 * dip && weak * 12.0 > a.max(b) && weak > best.0 {
                    best = (weak, f, s);
                }
                f += bin / 2.0;
            }
        }
        let snr = 10.0 * (best.0 / floor).max(1e-6).log10();
        if snr > 9.0 {
            self.missing = 0;
            self.snr_db = snr;
            let moved = (best.1 - self.found.0).abs() > 25.0 || (best.2 - self.found.1).abs() > 25.0;
            let sure = self.best.is_some_and(|b| self.uarts[b].score() > 0.85);
            if self.pair.is_none() || (moved && !sure) {
                self.tune(best.1, best.2);
                // Run the kept audio through the new filters, so the beginning is not lost.
                for v in x {
                    self.sample(v);
                }
            }
        } else {
            self.missing += 1;
            if self.missing > 6 {
                self.publish(emit);
                self.pair = None;
                self.best = None;
                self.uarts.clear();
            }
        }
        let (baud, q) = self.best.map_or((self.baud.unwrap_or(0.0), 0.0), |b| (self.uarts[b].baud, self.uarts[b].score()));
        let name = if self.found.1 > 0.0 { format!("RTTY {:.0} Hz", self.found.1) } else { "RTTY".into() };
        emit(out::status(&name, self.pair.is_some() && self.best.is_some(), self.found.0 + self.found.1 / 2.0, baud, q));
    }

    fn tune(&mut self, low: f32, shift: f32) {
        self.found = (low, shift);
        let width = self.baud.unwrap_or(75.0).max(45.0) * 0.8;
        let tone = |hz: f32| (Nco::new(hz), FirDecimator::new(width.min(shift * 0.45), 201, DECIM));
        // On USB the mark is the higher tone; LSB (the convention below 30 MHz) puts it lower. Both are tried unless told.
        self.pair = Some(Pair { mark: tone(low + shift), space: tone(low), env: (0.0, 0.0) });
        let bauds = self.baud.map_or(BAUDS.to_vec(), |b| vec![b]);
        let ways = self.reverse.map_or(vec![false, true], |r| vec![r]);
        self.uarts = bauds.iter().flat_map(|&b| ways.iter().map(move |&w| Uart::new(b, w))).collect();
        self.best = (self.uarts.len() == 1).then_some(0);
    }

    fn sample(&mut self, x: f32) {
        let Some(p) = &mut self.pair else { return };
        let m = p.mark.1.push(p.mark.0.mix(x)).map(C32::abs);
        let s = p.space.1.push(p.space.0.mix(x)).map(C32::abs);
        let (Some(m), Some(s)) = (m, s) else { return };
        // Each tone has its own level, so selective fading of one of them does not shift the decision.
        let track = |e: f32, v: f32| if v > e { e + (v - e) * 0.1 } else { e * 0.9985 };
        p.env = (track(p.env.0, m), track(p.env.1, s));
        let top = p.env.0.max(p.env.1) * 0.1;
        let x = m / p.env.0.max(top).max(1e-9) - s / p.env.1.max(top).max(1e-9);
        for u in &mut self.uarts {
            u.push(x.clamp(-1.0, 1.0));
        }
    }

    fn publish(&mut self, emit: &mut dyn FnMut(String)) {
        if self.uarts.is_empty() {
            return;
        }
        let rank = |u: &Uart| u.score() * (1.0 + 0.02 * (u.good + u.bad).min(10.0)) + if u.baud == 45.45 && !u.reverse { 0.01 } else { 0.0 };
        let top = (0..self.uarts.len()).max_by(|&a, &b| rank(&self.uarts[a]).total_cmp(&rank(&self.uarts[b]))).unwrap_or(0);
        let u = &self.uarts[top];
        let sure = u.good + u.bad >= 8.0 && u.score() > 0.8;
        match self.best {
            None if sure => self.best = Some(top),
            Some(b) if sure && top != b && self.uarts[b].score() < 0.6 => self.best = Some(top),
            _ => {}
        }
        if let Some(b) = self.best {
            let ok = self.uarts[b].score() > 0.6;
            if ok && !self.uarts[b].text.is_empty() {
                emit(out::text(&std::mem::take(&mut self.uarts[b].text)));
            }
            for (i, u) in self.uarts.iter_mut().enumerate() {
                if (i != b || !ok) && u.text.len() > 400 {
                    u.text.clear();
                }
            }
        }
    }

    pub fn finish(&mut self, emit: &mut dyn FnMut(String)) {
        // A short message may end before the receiver is sure: the best guess is still better than nothing.
        if self.best.is_none() {
            self.best = (0..self.uarts.len())
                .filter(|&i| self.uarts[i].score() > 0.85)
                .max_by(|&a, &b| (self.uarts[a].good * self.uarts[a].score()).total_cmp(&(self.uarts[b].good * self.uarts[b].score())));
        }
        self.publish(emit);
    }
}
