//! Shared signal helpers. Everything runs at the scanner's audio rate (12.5 kS/s mono).

use std::f32::consts::PI;

pub const RATE: usize = 12_500;
pub const FS: f32 = RATE as f32;

#[derive(Clone, Copy, Debug, Default)]
pub struct C32 {
    pub re: f32,
    pub im: f32,
}

impl C32 {
    pub fn new(re: f32, im: f32) -> Self {
        Self { re, im }
    }
    pub fn polar(a: f32) -> Self {
        Self::new(a.cos(), a.sin())
    }
    pub fn mul(self, o: C32) -> C32 {
        C32::new(self.re * o.re - self.im * o.im, self.re * o.im + self.im * o.re)
    }
    pub fn add(self, o: C32) -> C32 {
        C32::new(self.re + o.re, self.im + o.im)
    }
    pub fn sub(self, o: C32) -> C32 {
        C32::new(self.re - o.re, self.im - o.im)
    }
    pub fn scale(self, k: f32) -> C32 {
        C32::new(self.re * k, self.im * k)
    }
    pub fn conj(self) -> C32 {
        C32::new(self.re, -self.im)
    }
    pub fn pow2(self) -> f32 {
        self.re * self.re + self.im * self.im
    }
    pub fn abs(self) -> f32 {
        self.pow2().sqrt()
    }
    pub fn arg(self) -> f32 {
        self.im.atan2(self.re)
    }
}

/// Mixes real audio down by an adjustable frequency, keeping the phase across calls.
pub struct Nco {
    phase: f32,
    step: f32,
}

impl Nco {
    pub fn new(hz: f32) -> Self {
        Self { phase: 0.0, step: 2.0 * PI * hz / FS }
    }
    pub fn shift(&mut self, hz: f32) {
        self.step += 2.0 * PI * hz / FS;
    }
    pub fn hz(&self) -> f32 {
        self.step * FS / (2.0 * PI)
    }
    pub fn mix(&mut self, x: f32) -> C32 {
        let c = C32::polar(-self.phase).scale(x);
        self.phase += self.step;
        if self.phase > PI {
            self.phase -= 2.0 * PI;
        }
        c
    }
}

pub fn hann(n: usize, i: usize) -> f32 {
    0.5 - 0.5 * (2.0 * PI * (i as f32 + 0.5) / n as f32).cos()
}

/// Windowed-sinc low-pass with decimation, complex in and out.
pub struct FirDecimator {
    taps: Vec<f32>,
    buf: Vec<C32>,
    pos: usize,
    factor: usize,
    count: usize,
}

impl FirDecimator {
    pub fn new(cutoff_hz: f32, taps: usize, factor: usize) -> Self {
        let mid = (taps - 1) as f32 / 2.0;
        let fc = cutoff_hz / FS;
        let mut h: Vec<f32> = (0..taps)
            .map(|i| {
                let t = i as f32 - mid;
                let s = if t.abs() < 1e-6 { 2.0 * fc } else { (2.0 * PI * fc * t).sin() / (PI * t) };
                s * hann(taps, i)
            })
            .collect();
        let sum: f32 = h.iter().sum();
        h.iter_mut().for_each(|x| *x /= sum);
        Self { buf: vec![C32::default(); taps], taps: h, pos: 0, factor, count: 0 }
    }
    pub fn push(&mut self, x: C32) -> Option<C32> {
        self.buf[self.pos] = x;
        self.pos = (self.pos + 1) % self.buf.len();
        self.count += 1;
        if self.count < self.factor {
            return None;
        }
        self.count = 0;
        // Symmetric taps: the order of the delay line does not matter. Two runs instead of a modulo per tap.
        let (new, old) = self.buf.split_at(self.pos);
        let mut acc = C32::default();
        for (z, h) in old.iter().chain(new.iter()).zip(&self.taps) {
            acc.re += z.re * h;
            acc.im += z.im * h;
        }
        Some(acc)
    }
}

/// In-place radix-2 FFT (length must be a power of two).
pub fn fft(a: &mut [C32]) {
    let n = a.len();
    let mut j = 0;
    for i in 1..n {
        let mut bit = n >> 1;
        while j & bit != 0 {
            j ^= bit;
            bit >>= 1;
        }
        j |= bit;
        if i < j {
            a.swap(i, j);
        }
    }
    let mut len = 2;
    while len <= n {
        let w: Vec<C32> = (0..len / 2).map(|k| C32::polar(-2.0 * PI * k as f32 / len as f32)).collect();
        for block in a.chunks_exact_mut(len) {
            let (lo, hi) = block.split_at_mut(len / 2);
            for k in 0..len / 2 {
                let t = hi[k].mul(w[k]);
                hi[k] = lo[k].sub(t);
                lo[k] = lo[k].add(t);
            }
        }
        len <<= 1;
    }
}

/// Averaged power spectrum of real audio: `n / 2` bins, each `FS / n` wide.
pub fn power_spectrum(x: &[f32], n: usize) -> Vec<f32> {
    let mut out = vec![0.0f32; n / 2];
    if x.len() < n {
        return out;
    }
    let mut blocks = 0;
    for start in (0..=x.len() - n).step_by(n / 4) {
        let mut a: Vec<C32> = (0..n).map(|i| C32::new(x[start + i] * hann(n, i), 0.0)).collect();
        fft(&mut a);
        for (o, z) in out.iter_mut().zip(&a) {
            *o += z.pow2();
        }
        blocks += 1;
    }
    out.iter_mut().for_each(|o| *o /= blocks as f32);
    out
}

pub fn median(v: &mut [f64]) -> f64 {
    if v.is_empty() {
        return 0.0;
    }
    v.sort_by(|a, b| a.total_cmp(b));
    v[v.len() / 2]
}

/// Median power of the bins between two frequencies: the noise floor next to a narrow signal.
pub fn floor_power(spec: &[f32], lo_hz: f32, hi_hz: f32, bin_hz: f32) -> f32 {
    let lo = (lo_hz / bin_hz) as usize;
    let hi = ((hi_hz / bin_hz) as usize).min(spec.len());
    let mut v: Vec<f64> = spec[lo.min(hi)..hi].iter().map(|&x| x as f64).collect();
    median(&mut v) as f32
}
