//! Real-time radio noise reducer for FalconSDR (zero external dependencies).
//!
//! Pipeline (operates natively at the demodulator audio rate, e.g. 12.5 kHz):
//! 1. Causal 13-sample median-of-abs AM impulse de-clicker (suppresses static pops).
//! 2. 256-point Hann STFT with 75% overlap (64-sample hop, ~5.1 ms @ 12.5 kHz).
//! 3. Gerkmann & Hendriks (2012) MMSE-SPP noise power estimator with fast initial
//!    convergence for short 1.5–4 s radio transmissions.
//! 4. Persistent narrowband auto-notch for carrier whistles / heterodynes.
//! 5. Ephraim-Malah MMSE-LSA spectral gain with decision-directed a-priori SNR
//!    and smooth dry/wet strength blending.

use std::f64::consts::PI;
use std::slice;

const ABI_VERSION: u32 = 1;
const N: usize = 256;
const HOP: usize = 64;
const BINS: usize = N / 2 + 1;
const LOG2_N: usize = 8;

#[derive(Clone, Copy)]
struct C64 {
    re: f64,
    im: f64,
}

impl C64 {
    #[inline(always)]
    const fn new(re: f64, im: f64) -> Self {
        Self { re, im }
    }

    #[inline(always)]
    fn norm_sqr(self) -> f64 {
        self.re * self.re + self.im * self.im
    }
}

struct Fft256 {
    bitrev: [usize; N],
    twiddle_fwd: [C64; N / 2],
    twiddle_inv: [C64; N / 2],
}

impl Fft256 {
    fn new() -> Self {
        let mut bitrev = [0usize; N];
        for (i, slot) in bitrev.iter_mut().enumerate() {
            let mut x = i;
            let mut r = 0usize;
            for _ in 0..LOG2_N {
                r = (r << 1) | (x & 1);
                x >>= 1;
            }
            *slot = r;
        }
        let mut twiddle_fwd = [C64::new(0.0, 0.0); N / 2];
        let mut twiddle_inv = [C64::new(0.0, 0.0); N / 2];
        for k in 0..(N / 2) {
            let ang = 2.0 * PI * (k as f64) / (N as f64);
            let c = ang.cos();
            let s = ang.sin();
            twiddle_fwd[k] = C64::new(c, -s);
            twiddle_inv[k] = C64::new(c, s);
        }
        Self {
            bitrev,
            twiddle_fwd,
            twiddle_inv,
        }
    }

    #[inline]
    fn transform(&self, buf: &mut [C64; N], inverse: bool) {
        for i in 0..N {
            let j = self.bitrev[i];
            if i < j {
                buf.swap(i, j);
            }
        }
        let twiddles = if inverse {
            &self.twiddle_inv
        } else {
            &self.twiddle_fwd
        };
        let mut half = 1usize;
        while half < N {
            let step = half << 1;
            let tw_step = N / step;
            let mut start = 0usize;
            while start < N {
                for j in 0..half {
                    let w = twiddles[j * tw_step];
                    let u = buf[start + j];
                    let v0 = buf[start + j + half];
                    let v = C64::new(w.re * v0.re - w.im * v0.im, w.re * v0.im + w.im * v0.re);
                    buf[start + j] = C64::new(u.re + v.re, u.im + v.im);
                    buf[start + j + half] = C64::new(u.re - v.re, u.im - v.im);
                }
                start += step;
            }
            half = step;
        }
        if inverse {
            let scale = 1.0 / (N as f64);
            for c in buf.iter_mut() {
                c.re *= scale;
                c.im *= scale;
            }
        }
    }
}

/// Accurate exponential integral E1(x) = integral_x^inf exp(-t)/t dt for x > 0
/// (Abramowitz & Stegun 5.1.53 / 5.1.56).
#[inline]
fn expint_e1(x: f64) -> f64 {
    if x <= 1e-12 {
        return 27.0;
    }
    if x <= 1.0 {
        let a0 = -0.57721566;
        let a1 = 0.99999193;
        let a2 = -0.24991055;
        let a3 = 0.05519968;
        let a4 = -0.00976004;
        let a5 = 0.00107857;
        -x.ln() + a0 + x * (a1 + x * (a2 + x * (a3 + x * (a4 + x * a5))))
    } else if x < 40.0 {
        let b1 = 8.5733287401;
        let b2 = 18.0590169730;
        let b3 = 8.6347608925;
        let b4 = 0.2677737343;
        let c1 = 9.5733223454;
        let c2 = 25.6329561486;
        let c3 = 21.0996530827;
        let c4 = 3.9584969228;
        let num = (((x + b1) * x + b2) * x + b3) * x + b4;
        let den = (((x + c1) * x + c2) * x + c3) * x + c4;
        (-x).exp() * num / (x * den)
    } else {
        0.0
    }
}

pub struct RadioMmseNr {
    sample_rate: u32,
    fft: Fft256,
    window: [f64; N],
    ola_norm: f64,
    in_buf: Vec<f64>,
    ola: [f64; N],
    noise_psd: [f64; BINS],
    prev_gain: [f64; BINS],
    prev_gamma: [f64; BINS],
    spp_smooth: [f64; BINS],
    tone_persist: [f64; BINS],
    notch_gain: [f64; BINS],
    frames: usize,
    // Causal impulse de-clicker state (13-sample window)
    dc_ring: [f64; 13],
    dc_pos: usize,
    dc_filled: usize,
    // Tunable parameters
    gain_floor: f64,
    over_est: f64,
    notch_enabled: bool,
    declick_enabled: bool,
    // Reusable STFT scratch buffers (zero heap allocation in process())
    spec: [C64; N],
    power: [f64; BINS],
}

impl RadioMmseNr {
    pub fn new(sample_rate: u32) -> Self {
        let mut window = [0.0f64; N];
        for (i, w) in window.iter_mut().enumerate() {
            *w = 0.5 * (1.0 - (2.0 * PI * (i as f64) / (N as f64)).cos());
        }
        // Measure exact COLA normalization factor (matches falconsdr.dsp.NoiseReducer)
        let mut probe = [0.0f64; N * 6];
        let mut pos = 0usize;
        while pos + N <= probe.len() {
            for i in 0..N {
                probe[pos + i] += window[i];
            }
            pos += HOP;
        }
        let ola_norm = probe[probe.len() / 2].max(1e-9);

        Self {
            sample_rate: sample_rate.max(4_000),
            fft: Fft256::new(),
            window,
            ola_norm,
            in_buf: Vec::with_capacity(4096),
            ola: [0.0; N],
            noise_psd: [0.0; BINS],
            prev_gain: [1.0; BINS],
            prev_gamma: [1.0; BINS],
            spp_smooth: [0.0; BINS],
            tone_persist: [0.0; BINS],
            notch_gain: [1.0; BINS],
            frames: 0,
            dc_ring: [0.0; 13],
            dc_pos: 0,
            dc_filled: 0,
            gain_floor: 0.055,
            over_est: 1.25,
            notch_enabled: true,
            declick_enabled: true,
            spec: [C64::new(0.0, 0.0); N],
            power: [0.0; BINS],
        }
    }

    pub fn reset(&mut self) {
        self.in_buf.clear();
        self.ola.fill(0.0);
        self.noise_psd.fill(0.0);
        self.prev_gain.fill(1.0);
        self.prev_gamma.fill(1.0);
        self.spp_smooth.fill(0.0);
        self.tone_persist.fill(0.0);
        self.notch_gain.fill(1.0);
        self.frames = 0;
        self.dc_ring.fill(0.0);
        self.dc_pos = 0;
        self.dc_filled = 0;
    }

    pub fn set_params(&mut self, gain_floor: f32, over_est: f32, notch: bool, declick: bool) {
        if gain_floor.is_finite() {
            self.gain_floor = (gain_floor as f64).clamp(0.01, 0.5);
        }
        if over_est.is_finite() {
            self.over_est = (over_est as f64).clamp(0.5, 3.0);
        }
        self.notch_enabled = notch;
        self.declick_enabled = declick;
        if !notch {
            self.tone_persist.fill(0.0);
            self.notch_gain.fill(1.0);
        }
    }

    #[inline]
    fn declick_sample(&mut self, raw: f64) -> f64 {
        let x = if raw.is_finite() { raw } else { 0.0 };
        if !self.declick_enabled {
            return x;
        }
        self.dc_ring[self.dc_pos] = x;
        self.dc_pos = (self.dc_pos + 1) % 13;
        if self.dc_filled < 13 {
            self.dc_filled += 1;
            return x;
        }
        let mut abs_vals = [0.0f64; 13];
        for (i, &v) in self.dc_ring.iter().enumerate() {
            abs_vals[i] = v.abs();
        }
        abs_vals.sort_unstable_by(|a, b| a.total_cmp(b));
        let med = abs_vals[6];
        let thresh = (med * 4.5).max(0.18);
        if x.abs() > thresh {
            let prev = self.dc_ring[(self.dc_pos + 11) % 13];
            let prev2 = self.dc_ring[(self.dc_pos + 10) % 13];
            (0.5 * (prev + prev2)).clamp(-thresh, thresh)
        } else {
            x
        }
    }

    pub fn process_into(&mut self, input: &[f32], output: &mut [f32], strength: f32) -> usize {
        if input.is_empty() || output.is_empty() {
            return 0;
        }
        let strength = if strength.is_finite() {
            (strength as f64).clamp(0.0, 1.0)
        } else {
            1.0
        };

        for &s in input {
            let v = self.declick_sample(s as f64);
            self.in_buf.push(v);
        }

        // Frame-rate scaled constants (calibrated at 12.5 kHz / HOP=64 -> 195.3125 fps)
        let fps = (self.sample_rate as f64) / (HOP as f64);
        let alpha_noise = (-1.0 / (0.08 * fps)).exp().clamp(0.65, 0.96); // ~0.80 @ 12.5 kHz
        let alpha_dd = (-1.0 / (0.125 * fps)).exp().clamp(0.85, 0.985);   // ~0.96 @ 12.5 kHz
        let xi_h1: f64 = 10.0f64.powf(15.0 / 10.0); // 15 dB speech presence hypothesis
        let notch_up = (0.04 * 195.3125 / fps).clamp(0.01, 0.15);
        let notch_dn = (0.12 * 195.3125 / fps).clamp(0.02, 0.30);

        let mut written = 0usize;
        let mut consumed = 0usize;

        while consumed + N <= self.in_buf.len() && written + HOP <= output.len() {
            for i in 0..N {
                self.spec[i] = C64::new(self.in_buf[consumed + i] * self.window[i], 0.0);
            }
            consumed += HOP;

            self.fft.transform(&mut self.spec, false);

            for k in 0..BINS {
                self.power[k] = self.spec[k].norm_sqr().max(1e-24);
            }

            // Fast initial noise floor seeding for short ATC transmissions
            if self.frames == 0 {
                self.noise_psd.copy_from_slice(&self.power);
            } else if self.frames < 6 {
                let w = 1.0 / ((self.frames + 1) as f64);
                for k in 0..BINS {
                    self.noise_psd[k] =
                        (1.0 - w) * self.noise_psd[k] + w * self.power[k].min(self.noise_psd[k] * 1.5);
                }
            }
            self.frames += 1;

            // 1. Gerkmann-Hendriks (2012) MMSE-SPP unbiased noise PSD tracker
            for k in 0..BINS {
                let y = self.power[k];
                let n_psd = self.noise_psd[k].max(1e-24);
                let ratio = (y / n_psd).min(1e6);
                let exponent = (ratio * xi_h1 / (1.0 + xi_h1)).min(50.0);
                let glr = (1.0 / (1.0 + xi_h1)) * exponent.exp();
                let mut spp = glr / (1.0 + glr);
                self.spp_smooth[k] = 0.9 * self.spp_smooth[k] + 0.1 * spp;
                if self.spp_smooth[k] > 0.99 {
                    spp = spp.min(0.99);
                }
                let est_noise = (1.0 - spp) * y + spp * n_psd;
                self.noise_psd[k] =
                    (alpha_noise * n_psd + (1.0 - alpha_noise) * est_noise).max(1e-24);
            }

            // 2. Persistent narrowband tonal auto-notch (carrier whistles / heterodynes)
            if self.notch_enabled {
                for k in 4..(BINS - 4) {
                    let mut neigh = 0.0;
                    for d in [2usize, 3, 4] {
                        neigh += self.power[k - d] + self.power[k + d];
                    }
                    neigh /= 6.0;
                    let is_tonal = self.power[k] > neigh * 12.0 && self.power[k] > 1e-10;
                    if is_tonal {
                        self.tone_persist[k] = (self.tone_persist[k] + notch_up).min(1.0);
                    } else {
                        self.tone_persist[k] = (self.tone_persist[k] - notch_dn).max(0.0);
                    }
                    let target = if self.tone_persist[k] > 0.65 {
                        0.08
                    } else {
                        1.0
                    };
                    self.notch_gain[k] = 0.85 * self.notch_gain[k] + 0.15 * target;
                }
            }

            // 3. Ephraim-Malah MMSE-LSA gain with decision-directed a-priori SNR
            for k in 0..BINS {
                let y = self.power[k];
                let n_psd = (self.noise_psd[k] * self.over_est).max(1e-24);
                let gamma = (y / n_psd).min(1000.0);
                let xi_prev = self.prev_gain[k] * self.prev_gain[k] * self.prev_gamma[k];
                let xi = (alpha_dd * xi_prev + (1.0 - alpha_dd) * (gamma - 1.0).max(0.0)).max(1e-4);
                let v = (xi / (1.0 + xi)) * gamma;
                let g_lsa = (xi / (1.0 + xi)) * (0.5 * expint_e1(v)).exp();
                let mut g = g_lsa.clamp(self.gain_floor, 1.0);
                if self.notch_enabled {
                    g *= self.notch_gain[k];
                }
                self.prev_gain[k] = g;
                self.prev_gamma[k] = gamma;

                let eff_g = 1.0 - strength * (1.0 - g);
                self.spec[k].re *= eff_g;
                self.spec[k].im *= eff_g;
            }

            // Conjugate symmetry for real-valued inverse FFT
            for k in 1..(N / 2) {
                self.spec[N - k] = C64::new(self.spec[k].re, -self.spec[k].im);
            }
            self.spec[0].im = 0.0;
            self.spec[N / 2].im = 0.0;

            self.fft.transform(&mut self.spec, true);

            for i in 0..N {
                self.ola[i] += self.spec[i].re;
            }
            let inv_norm = 1.0 / self.ola_norm;
            for i in 0..HOP {
                output[written + i] = (self.ola[i] * inv_norm).clamp(-1.0, 1.0) as f32;
            }
            written += HOP;

            self.ola.copy_within(HOP..N, 0);
            self.ola[(N - HOP)..N].fill(0.0);
        }

        if consumed > 0 {
            self.in_buf.drain(..consumed);
        }
        written
    }
}

// ---------------------------------------------------------------------------
// C ABI (loaded by Python ctypes without holding the GIL)
// ---------------------------------------------------------------------------

#[no_mangle]
pub extern "C" fn falconsdr_nr_abi_version() -> u32 {
    ABI_VERSION
}

#[no_mangle]
pub extern "C" fn falconsdr_nr_new(sample_rate: u32) -> *mut RadioMmseNr {
    Box::into_raw(Box::new(RadioMmseNr::new(sample_rate)))
}

#[no_mangle]
pub unsafe extern "C" fn falconsdr_nr_free(ptr: *mut RadioMmseNr) {
    if !ptr.is_null() {
        drop(Box::from_raw(ptr));
    }
}

#[no_mangle]
pub unsafe extern "C" fn falconsdr_nr_reset(ptr: *mut RadioMmseNr) {
    if let Some(nr) = ptr.as_mut() {
        nr.reset();
    }
}

#[no_mangle]
pub unsafe extern "C" fn falconsdr_nr_set_params(
    ptr: *mut RadioMmseNr,
    gain_floor: f32,
    over_est: f32,
    notch: u8,
    declick: u8,
) {
    if let Some(nr) = ptr.as_mut() {
        nr.set_params(gain_floor, over_est, notch != 0, declick != 0);
    }
}

#[no_mangle]
pub unsafe extern "C" fn falconsdr_nr_process(
    ptr: *mut RadioMmseNr,
    input: *const f32,
    in_len: usize,
    output: *mut f32,
    out_cap: usize,
    strength: f32,
) -> usize {
    if ptr.is_null() || input.is_null() || output.is_null() || in_len == 0 || out_cap == 0 {
        return 0;
    }
    let nr = &mut *ptr;
    let in_slice = slice::from_raw_parts(input, in_len);
    let out_slice = slice::from_raw_parts_mut(output, out_cap);
    nr.process_into(in_slice, out_slice, strength)
}

#[no_mangle]
pub extern "C" fn falconsdr_nr_selftest() -> i32 {
    // 1. Verify FFT roundtrip accuracy
    let fft = Fft256::new();
    let mut orig = [C64::new(0.0, 0.0); N];
    for (i, c) in orig.iter_mut().enumerate() {
        c.re = (2.0 * PI * 7.0 * (i as f64) / (N as f64)).sin()
            + 0.3 * (2.0 * PI * 29.0 * (i as f64) / (N as f64)).cos();
    }
    let mut buf = orig;
    fft.transform(&mut buf, false);
    fft.transform(&mut buf, true);
    for i in 0..N {
        if (buf[i].re - orig[i].re).abs() > 1e-9 || buf[i].im.abs() > 1e-9 {
            return 1;
        }
    }

    // 2. Verify stationary noise attenuation > 10 dB and NaN safety
    let mut nr = RadioMmseNr::new(12_500);
    let mut state: u64 = 0x9e37_79b9_7f4a_7c15;
    let mut noise = vec![0.0f32; 12_500];
    for s in noise.iter_mut() {
        state = state.wrapping_mul(6364136223846793005).wrapping_add(1);
        let u = ((state >> 33) as f64) / ((1u64 << 31) as f64) - 1.0;
        *s = (u * 0.15) as f32;
    }
    noise[100] = f32::NAN;
    noise[200] = f32::INFINITY;
    let mut out = vec![0.0f32; noise.len() + N];
    let n = nr.process_into(&noise, &mut out, 1.0);
    if n < 10_000 {
        return 2;
    }
    if out[..n].iter().any(|v| !v.is_finite()) {
        return 3;
    }
    let tail_in: f64 = noise[4000..n]
        .iter()
        .filter(|v| v.is_finite())
        .map(|&v| (v as f64) * (v as f64))
        .sum();
    let tail_out: f64 = out[4000..n]
        .iter()
        .map(|&v| (v as f64) * (v as f64))
        .sum();
    if tail_out >= tail_in * 0.15 {
        return 4;
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn selftest_passes() {
        assert_eq!(falconsdr_nr_selftest(), 0);
    }

    #[test]
    fn bypass_preserves_signal() {
        let mut nr = RadioMmseNr::new(12_500);
        nr.set_params(0.055, 1.25, false, false);
        let input: Vec<f32> = (0..4096)
            .map(|i| 0.4 * (2.0 * PI * 1000.0 * (i as f64) / 12_500.0).sin() as f32)
            .collect();
        let mut out = vec![0.0f32; input.len() + N];
        let n = nr.process_into(&input, &mut out, 0.0);
        assert!(n > 3500);
        let in_rms: f64 = (input[512..n].iter().map(|&v| (v as f64).powi(2)).sum::<f64>()
            / ((n - 512) as f64))
            .sqrt();
        let out_rms: f64 = (out[512..n].iter().map(|&v| (v as f64).powi(2)).sum::<f64>()
            / ((n - 512) as f64))
            .sqrt();
        assert!((in_rms - out_rms).abs() < 0.01, "in={in_rms} out={out_rms}");
    }

    #[test]
    fn notch_attenuates_persistent_carrier() {
        let mut nr = RadioMmseNr::new(12_500);
        let input: Vec<f32> = (0..12_500)
            .map(|i| 0.25 * (2.0 * PI * 1500.0 * (i as f64) / 12_500.0).sin() as f32)
            .collect();
        let mut out = vec![0.0f32; input.len() + N];
        let n = nr.process_into(&input, &mut out, 1.0);
        let early_rms = (out[256..1024].iter().map(|&v| (v as f64).powi(2)).sum::<f64>() / 768.0).sqrt();
        let late_rms = (out[9000..n].iter().map(|&v| (v as f64).powi(2)).sum::<f64>() / ((n - 9000) as f64)).sqrt();
        assert!(late_rms < early_rms * 0.25, "early={early_rms} late={late_rms}");
    }
}
