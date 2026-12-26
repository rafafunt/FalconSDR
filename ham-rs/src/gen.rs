//! Test signals: the transmit side of each mode, from the same specifications. Used by --selftest, --generate and the tests.

use crate::dsp::FS;
use crate::sstv::{Kind, Mode};
use crate::tables::{ITA2_FIGS, ITA2_FIGURES, ITA2_LETTERS, ITA2_LTRS, MORSE, VARICODE};
use std::f64::consts::PI;

/// Appends tones with a continuous phase; durations add up exactly (no rounding drift).
#[derive(Default)]
pub struct Synth {
    pub out: Vec<f32>,
    phase: f64,
    t: f64,
}

impl Synth {
    pub fn tone(&mut self, hz: f64, ms: f64) {
        self.t += ms * FS as f64 / 1000.0;
        while (self.out.len() as f64) < self.t {
            self.phase = (self.phase + 2.0 * PI * hz / FS as f64) % (2.0 * PI);
            self.out.push(0.5 * self.phase.sin() as f32);
        }
    }
    pub fn silence(&mut self, ms: f64) {
        self.t += ms * FS as f64 / 1000.0;
        while (self.out.len() as f64) < self.t {
            self.out.push(0.0);
        }
    }
}

/// Small repeatable noise source (xorshift), Gaussian by summing.
pub fn add_noise(x: &mut [f32], rms: f32) {
    let mut s = 0x9E37_79B9_7F4A_7C15u64;
    for v in x {
        let mut g = 0.0;
        for _ in 0..12 {
            s ^= s << 13;
            s ^= s >> 7;
            s ^= s << 17;
            g += (s >> 40) as f32 / (1u64 << 24) as f32;
        }
        *v += (g - 6.0) * rms;
    }
}

/// The test card: colour bars above a grey ramp.
pub fn card(m: &Mode, x: usize, y: usize) -> [f64; 3] {
    if y * 4 < m.h * 3 {
        let b = 7 - x * 8 / m.w;
        [(b >> 1 & 1) as f64 * 200.0 + 25.0, (b >> 2 & 1) as f64 * 200.0 + 25.0, (b & 1) as f64 * 200.0 + 25.0]
    } else {
        [x as f64 * 255.0 / m.w as f64; 3]
    }
}

fn to_ycc([r, g, b]: [f64; 3]) -> [f64; 3] {
    [
        16.0 + 0.003906 * (65.738 * r + 129.057 * g + 25.064 * b),
        128.0 + 0.003906 * (112.439 * r - 94.154 * g - 18.285 * b),
        128.0 + 0.003906 * (-37.945 * r - 74.494 * g + 112.439 * b),
    ]
}

pub fn sstv_header(s: &mut Synth, vis: u8) {
    for (hz, ms) in [(1900.0, 300.0), (1200.0, 10.0), (1900.0, 300.0), (1200.0, 30.0)] {
        s.tone(hz, ms);
    }
    for i in 0..7 {
        s.tone(if vis >> i & 1 == 1 { 1100.0 } else { 1300.0 }, 30.0);
    }
    s.tone(if vis.count_ones() % 2 == 1 { 1100.0 } else { 1300.0 }, 30.0);
    s.tone(1200.0, 30.0);
}

/// `clock` stretches every duration (a transmitter whose sound card runs slow), `offset` shifts every tone.
pub fn sstv(m: &Mode, header: bool, lines: usize, clock: f64, offset: f64) -> Vec<f32> {
    let mut s = Synth::default();
    if header {
        let mut h = Synth::default();
        sstv_header(&mut h, m.vis);
        s = if offset == 0.0 { h } else {
            let mut o = Synth::default();
            for (hz, ms) in [(1900.0, 300.0), (1200.0, 10.0), (1900.0, 300.0), (1200.0, 30.0)] {
                o.tone(hz + offset, ms);
            }
            for i in 0..8 {
                let one = if i < 7 { m.vis >> i & 1 == 1 } else { m.vis.count_ones() % 2 == 1 };
                o.tone(if one { 1100.0 } else { 1300.0 } + offset, 30.0);
            }
            o.tone(1200.0 + offset, 30.0);
            o
        };
        if m.lead_in() > 0.0 {
            s.tone(1200.0 + offset, m.lead_in() * clock);
        }
    }
    let hz = |v: f64| 1500.0 + v * 3.137_254_9 + offset;
    let scan = |s: &mut Synth, ms: f64, v: &dyn Fn(usize) -> f64| {
        for x in 0..m.w {
            s.tone(hz(v(x)), ms * clock / m.w as f64);
        }
    };
    let t = |s: &mut Synth, f: f64, ms: f64| s.tone(f + offset, ms * clock);
    for n in 0..lines {
        let px = |c: usize| move |x: usize| card(m, x, n)[c];
        let yc = |c: usize, y: usize| move |x: usize| to_ycc(card(m, x, y))[c];
        match m.kind {
            Kind::Gbr if m.sync_at > 0.0 => {
                t(&mut s, 1500.0, 1.5);
                scan(&mut s, m.scan, &px(1));
                t(&mut s, 1500.0, 1.5);
                scan(&mut s, m.scan, &px(2));
                t(&mut s, 1200.0, 9.0);
                t(&mut s, 1500.0, 1.5);
                scan(&mut s, m.scan, &px(0));
            }
            Kind::Gbr => {
                t(&mut s, 1200.0, 4.862);
                t(&mut s, 1500.0, 0.572);
                for c in [1, 2, 0] {
                    scan(&mut s, m.scan, &px(c));
                    t(&mut s, 1500.0, 0.572);
                }
            }
            Kind::Robot36 => {
                t(&mut s, 1200.0, 9.0);
                t(&mut s, 1500.0, 3.0);
                scan(&mut s, 88.0, &yc(0, n));
                t(&mut s, if n % 2 == 0 { 1500.0 } else { 2300.0 }, 4.5);
                t(&mut s, 1900.0, 1.5);
                scan(&mut s, 44.0, &yc(1 + n % 2, n));
            }
            Kind::Robot72 => {
                t(&mut s, 1200.0, 9.0);
                t(&mut s, 1500.0, 3.0);
                scan(&mut s, 138.0, &yc(0, n));
                t(&mut s, 1500.0, 4.5);
                t(&mut s, 1900.0, 1.5);
                scan(&mut s, 69.0, &yc(1, n));
                t(&mut s, 2300.0, 4.5);
                t(&mut s, 1500.0, 1.5);
                scan(&mut s, 69.0, &yc(2, n));
            }
            Kind::Pd => {
                t(&mut s, 1200.0, 20.0);
                t(&mut s, 1500.0, 2.08);
                scan(&mut s, m.scan, &yc(0, 2 * n));
                scan(&mut s, m.scan, &yc(1, 2 * n));
                scan(&mut s, m.scan, &yc(2, 2 * n));
                scan(&mut s, m.scan, &yc(0, 2 * n + 1));
            }
        }
    }
    s.out
}

pub fn cw(text: &str, wpm: f32, tone: f32) -> Vec<f32> {
    let dit = 1200.0 / wpm as f64;
    let mut s = Synth::default();
    s.silence(300.0);
    for ch in text.to_uppercase().chars() {
        if ch == ' ' {
            s.silence(4.0 * dit);
            continue;
        }
        let Some((_, code)) = MORSE.iter().find(|(t, _)| t.chars().eq([ch])) else { continue };
        for c in code.chars() {
            s.phase = 0.0;
            s.tone(tone as f64, if c == '.' { dit } else { 3.0 * dit });
            s.silence(dit);
        }
        s.silence(2.0 * dit);
    }
    s.silence(12.0 * dit);
    s.out
}

pub fn rtty(text: &str, baud: f32, low: f32, shift: f32, reverse: bool) -> Vec<f32> {
    let bit = 1000.0 / baud as f64;
    let mut s = Synth::default();
    let hz = |mark: bool| (if mark != reverse { low + shift } else { low }) as f64;
    s.tone(hz(true), 600.0);
    let mut codes = Vec::new();
    let mut figures = false;
    for b in text.to_uppercase().bytes() {
        let find = |t: &[u8; 32]| t.iter().position(|&c| c == b).map(|i| i as u8);
        match (find(ITA2_LETTERS), find(ITA2_FIGURES)) {
            (Some(c), f) if !figures || f.is_none() => {
                if figures {
                    codes.push(ITA2_LTRS);
                }
                figures = false;
                codes.push(c);
            }
            (_, Some(c)) => {
                if !figures {
                    codes.push(ITA2_FIGS);
                }
                figures = c != 4;
                codes.push(c);
            }
            _ => {}
        }
    }
    for c in codes {
        s.tone(hz(false), bit);
        for i in 0..5 {
            s.tone(hz(c >> i & 1 == 1), bit);
        }
        s.tone(hz(true), 1.5 * bit);
    }
    s.tone(hz(true), 300.0);
    s.out
}

pub fn psk(text: &str, baud: f32, tone: f32) -> Vec<f32> {
    let mut bits = vec![false; 48];
    for b in text.bytes().filter(|b| *b < 128) {
        bits.extend(VARICODE[b as usize].bytes().map(|c| c == b'1'));
        bits.extend([false, false]);
    }
    bits.extend([true; 24]);
    let sps = (FS / baud) as usize;
    let mut sign = 1.0f64;
    let mut out = Vec::with_capacity(bits.len() * sps);
    for (n, _) in bits.iter().enumerate() {
        let next = bits.get(n + 1).copied().unwrap_or(true);
        for i in 0..sps {
            // The amplitude follows a cosine through zero whenever the phase is about to turn.
            let a = if next { 1.0 } else { (PI * i as f64 / sps as f64).cos() };
            let t = out.len() as f64 / FS as f64;
            out.push((0.5 * sign * a * (2.0 * PI * tone as f64 * t).sin()) as f32);
        }
        if !next {
            sign = -sign;
        }
    }
    out
}
