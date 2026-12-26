//! PSK31 / PSK63 (BPSK, varicode): carrier search, AFC, symbol timing from the envelope, differential detection.

use crate::dsp::{floor_power, power_spectrum, FirDecimator, Nco, C32, FS};
use crate::out;
use crate::tables::VARICODE;
use std::collections::{HashMap, VecDeque};
use std::f32::consts::PI;

const N: usize = 2048;
const DECIM: usize = 25; // 500 S/s: 16 samples per symbol at 31.25 baud, 8 at 62.5
const R: f32 = FS / DECIM as f32;

struct Rx {
    baud: f32,
    nco: Nco,
    lpf: FirDecimator,
    sps: usize,
    hist: VecDeque<C32>,
    energy: Vec<f32>,
    phase: usize,
    pick: usize,
    prev: C32,
    afc: f32,
    quality: f32,
    /// How strongly the envelope pulses at this symbol rate: tells PSK31 from PSK63, and both from a plain carrier.
    rhythm: f32,
    bits: u32,
    nbits: u32,
    text: String,
    held: String,
    symbols: u32,
}

impl Rx {
    fn new(baud: f32, hz: f32) -> Self {
        let sps = (R / baud).round() as usize;
        Self {
            baud, nco: Nco::new(hz), lpf: FirDecimator::new(baud * 1.1, 251, DECIM), sps,
            hist: VecDeque::new(), energy: vec![0.0; sps], phase: 0, pick: 0, prev: C32::default(),
            afc: 0.0, quality: 0.0, rhythm: 0.0, bits: 0, nbits: 0, text: String::new(), held: String::new(), symbols: 0,
        }
    }

    fn push(&mut self, x: f32, codes: &HashMap<u32, char>) {
        let Some(z) = self.lpf.push(self.nco.mix(x)) else { return };
        // Matched to the cosine-shaped symbols: half a symbol of averaging.
        self.hist.push_back(z);
        while self.hist.len() > self.sps / 2 {
            self.hist.pop_front();
        }
        let y = self.hist.iter().fold(C32::default(), |s, z| s.add(*z));
        self.phase = (self.phase + 1) % self.sps;
        let e = &mut self.energy[self.phase];
        *e = *e * 0.97 + y.pow2() * 0.03; // the envelope dips between symbols whenever the phase turns
        if self.phase == (self.pick + self.sps / 2) % self.sps {
            // The circular centre of the envelope, not just its highest sample.
            let c = self.energy.iter().enumerate().fold(C32::default(), |s, (i, e)| s.add(C32::polar(2.0 * PI * i as f32 / self.sps as f32).scale(*e)));
            self.rhythm = c.abs() / self.energy.iter().sum::<f32>().max(1e-20);
            let best = (c.arg() / (2.0 * PI) * self.sps as f32).round().rem_euclid(self.sps as f32) as usize % self.sps;
            let d = (best + self.sps - self.pick) % self.sps;
            if d != 0 {
                self.pick = if self.symbols < 24 { best } else if d <= self.sps / 2 { (self.pick + 1) % self.sps } else { (self.pick + self.sps - 1) % self.sps };
            }
        }
        if self.phase == self.pick {
            self.symbol(y, codes);
        }
    }

    fn symbol(&mut self, y: C32, codes: &HashMap<u32, char>) {
        self.symbols += 1;
        let d = y.mul(self.prev.conj());
        let size = y.abs() * self.prev.abs();
        self.prev = y;
        if size <= 1e-14 {
            return;
        }
        let one = d.re > 0.0; // no phase change = 1
        // The angle left after removing the data is the frequency error over one symbol.
        let err = if one { d.arg() } else { d.scale(-1.0).arg() };
        self.quality += ((2.0 * err).cos() - self.quality) * 0.04;
        self.afc += (err - self.afc) * 0.08;
        self.nco.shift((self.afc / (2.0 * PI) * self.baud * 0.08).clamp(-1.0, 1.0));

        self.bits = self.bits << 1 | u32::from(one);
        self.nbits += 1;
        if self.bits & 3 == 0 {
            let code = self.bits >> 2;
            if self.nbits > 2 && code != 0 {
                if let Some(c) = codes.get(&code) {
                    self.char(*c);
                }
            }
            self.bits = 0;
            self.nbits = 0;
        } else if self.nbits > 16 {
            self.bits &= 1; // an idle carrier: no character is this long
            self.nbits = 2;
        }
    }

    fn char(&mut self, c: char) {
        let c = if c == '\r' { '\n' } else { c };
        if (c as u32) < 32 && c != '\n' || c as u32 == 127 {
            return;
        }
        // Squelch: random phases decode into random letters, a real signal keeps its phase.
        if self.quality > 0.45 {
            self.text.push_str(&std::mem::take(&mut self.held));
            self.text.push(c);
        } else if self.symbols < 120 {
            self.held.push(c); // the quality is still being learned
        } else {
            self.held.clear();
        }
    }
}

pub struct Psk {
    baud: Option<f32>,
    centre: Option<f32>,
    codes: HashMap<u32, char>,
    audio: VecDeque<f32>,
    since_look: usize,
    rx: Vec<Rx>,
    best: Option<usize>,
    age: u32,
}

impl Psk {
    pub fn new(baud: Option<f32>, centre: Option<f32>) -> Self {
        let codes = VARICODE.iter().enumerate().map(|(i, s)| (s.bytes().fold(0, |v, b| v << 1 | u32::from(b == b'1')), i as u8 as char)).collect();
        Self { baud, centre, codes, audio: VecDeque::new(), since_look: 0, rx: Vec::new(), best: None, age: 0 }
    }

    pub fn feed(&mut self, audio: &[f32], emit: &mut dyn FnMut(String)) {
        for &x in audio {
            self.audio.push_back(x);
            if self.audio.len() > N * 4 {
                self.audio.pop_front();
            }
            self.since_look += 1;
            if self.since_look >= N * 2 && self.audio.len() >= N * 3 {
                self.since_look = 0;
                self.look(emit);
            }
            for r in &mut self.rx {
                r.push(x, &self.codes);
            }
        }
        self.publish(emit);
    }

    fn look(&mut self, emit: &mut dyn FnMut(String)) {
        self.age += 1;
        let steady = self.rx.iter().any(|r| r.quality > 0.6);
        if !steady && (self.rx.is_empty() || self.age >= 6) {
            let x: Vec<f32> = self.audio.iter().copied().collect();
            if let Some(hz) = self.search(&x) {
                self.publish(emit);
                self.age = 0;
                self.best = None;
                self.rx = self.baud.map_or(vec![31.25, 62.5], |b| vec![b]).into_iter().map(|b| Rx::new(b, hz)).collect();
                for v in x {
                    for r in &mut self.rx {
                        r.push(v, &self.codes);
                    }
                }
            } else if self.age >= 6 {
                self.rx.clear();
                self.best = None;
            }
        }
        let shown = self.best.or(if self.rx.is_empty() { None } else { Some(0) }).map(|i| &self.rx[i]);
        match shown {
            Some(r) => emit(out::status(if r.baud > 40.0 { "PSK63" } else { "PSK31" }, r.quality > 0.45, r.nco.hz(), r.baud, r.quality.max(0.0))),
            None => emit(out::status("PSK", false, 0.0, 0.0, 0.0)),
        }
    }

    /// The middle of the strongest narrow signal: idle and data are symmetrical around the carrier.
    fn search(&self, x: &[f32]) -> Option<f32> {
        let spec = power_spectrum(x, N);
        let bin = FS / N as f32;
        let floor = floor_power(&spec, 250.0, 2900.0, bin).max(1e-12);
        let half = (self.baud.unwrap_or(62.5) * 0.8 / bin).round() as usize;
        let (lo, hi) = match self.centre {
            Some(c) => (c - 50.0, c + 50.0),
            None => (300.0, 2700.0),
        };
        let band = |k: usize| spec[k - half..=k + half].iter().sum::<f32>();
        let k = (((lo / bin) as usize).max(half)..=((hi / bin) as usize).min(spec.len() - half - 1)).max_by(|&a, &b| band(a).total_cmp(&band(b)))?;
        if band(k) < 5.0 * floor * (2 * half + 1) as f32 {
            return None;
        }
        // Centre of gravity, twice, of what stands above the noise.
        let mut c = k as f32;
        for _ in 0..3 {
            let m = c.round() as usize;
            let r = m.saturating_sub(half)..=(m + half).min(spec.len() - 1);
            let (s, w) = r.fold((0.0, 0.0), |(s, w), i| {
                let p = (spec[i] - 2.0 * floor).max(0.0);
                (s + p * i as f32, w + p)
            });
            if w > 0.0 {
                c = s / w;
            }
        }
        Some(c * bin)
    }

    fn publish(&mut self, emit: &mut dyn FnMut(String)) {
        if self.best.is_none() {
            let q = |r: &Rx| r.quality.max(0.0) * r.rhythm;
            let ready = self.rx.iter().all(|r| r.symbols as f32 / r.baud > 1.2);
            let top = (0..self.rx.len()).max_by(|&a, &b| q(&self.rx[a]).total_cmp(&q(&self.rx[b])));
            if let Some(t) = top {
                if ready && self.rx[t].quality > 0.5 && self.rx[t].rhythm > 0.12 {
                    self.best = Some(t);
                }
            }
        }
        if let Some(b) = self.best {
            let t = std::mem::take(&mut self.rx[b].text);
            if !t.is_empty() {
                emit(out::text(&t));
            }
        }
    }

    pub fn finish(&mut self, emit: &mut dyn FnMut(String)) {
        self.publish(emit);
    }
}
