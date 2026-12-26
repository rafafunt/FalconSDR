//! SSTV: subcarrier FM demodulator, VIS header, line-sync tracking and the colour modes.
//!
//! Written from J. L. Barber (N7CXI), "Proposal for SSTV Mode Specifications" (Dayton 2000): the timings, VIS codes and
//! colour matrix below are the ones printed there. No code comes from another decoder.
//!
//! An image starts from its VIS header, or - when the scanner arrived too late for it - from the spacing of the line
//! sync pulses, which is different for every mode. The rows are sent as they arrive with the best timing known so far;
//! once the picture is over, the clock error (slant) is fitted over all the sync pulses and the whole picture is
//! decoded again.

use crate::dsp::{median, C32, FirDecimator, Nco, FS};
use crate::out::base64;
use std::f32::consts::PI;

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Kind {
    /// Green, blue, red scans.
    Gbr,
    /// Y, then R-Y on one line and B-Y on the next.
    Robot36,
    /// Y, R-Y, B-Y.
    Robot72,
    /// Y of the odd row, R-Y, B-Y, Y of the even row: two rows per line.
    Pd,
}

#[derive(Debug)]
pub struct Mode {
    pub name: &'static str,
    pub vis: u8,
    pub w: usize,
    pub h: usize,
    pub kind: Kind,
    /// Milliseconds, from the start of a line.
    pub line: f64,
    pub sync_at: f64,
    pub sync: f64,
    /// Start of each scan and the length of the long and of the short (chroma) ones.
    pub scans: [f64; 4],
    pub scan: f64,
    pub chroma: f64,
}

impl Mode {
    pub fn lines(&self) -> usize {
        if self.kind == Kind::Pd { self.h / 2 } else { self.h }
    }
    /// Time between the end of the VIS stop bit and the first line (Scottie sends one extra sync there).
    pub fn lead_in(&self) -> f64 {
        if self.sync_at > 0.0 { 9.0 } else { 0.0 }
    }
}

const fn martin(name: &'static str, vis: u8, s: f64) -> Mode {
    let g = 4.862 + 0.572;
    Mode { name, vis, w: 320, h: 256, kind: Kind::Gbr, line: g + 3.0 * (s + 0.572), sync_at: 0.0, sync: 4.862,
           scans: [g, g + s + 0.572, g + 2.0 * (s + 0.572), 0.0], scan: s, chroma: s }
}
const fn scottie(name: &'static str, vis: u8, s: f64) -> Mode {
    Mode { name, vis, w: 320, h: 256, kind: Kind::Gbr, line: 3.0 * s + 13.5, sync_at: 3.0 + 2.0 * s, sync: 9.0,
           scans: [1.5, 3.0 + s, 13.5 + 2.0 * s, 0.0], scan: s, chroma: s }
}
const fn pd(name: &'static str, vis: u8, w: usize, h: usize, s: f64) -> Mode {
    Mode { name, vis, w, h, kind: Kind::Pd, line: 22.08 + 4.0 * s, sync_at: 0.0, sync: 20.0,
           scans: [22.08, 22.08 + s, 22.08 + 2.0 * s, 22.08 + 3.0 * s], scan: s, chroma: s }
}

pub static MODES: [Mode; 14] = [
    Mode { name: "Robot 36", vis: 8, w: 320, h: 240, kind: Kind::Robot36, line: 150.0, sync_at: 0.0, sync: 9.0,
           scans: [12.0, 106.0, 0.0, 0.0], scan: 88.0, chroma: 44.0 },
    Mode { name: "Robot 72", vis: 12, w: 320, h: 240, kind: Kind::Robot72, line: 300.0, sync_at: 0.0, sync: 9.0,
           scans: [12.0, 156.0, 231.0, 0.0], scan: 138.0, chroma: 69.0 },
    martin("Martin M1", 44, 146.432),
    martin("Martin M2", 40, 73.216),
    scottie("Scottie S1", 60, 138.240),
    scottie("Scottie S2", 56, 88.064),
    scottie("Scottie DX", 76, 345.6),
    pd("PD50", 93, 320, 256, 91.520),
    pd("PD90", 99, 320, 256, 170.240),
    pd("PD120", 95, 640, 496, 121.600),
    pd("PD160", 98, 512, 400, 195.584),
    pd("PD180", 96, 640, 496, 183.040),
    pd("PD240", 97, 640, 496, 244.480),
    pd("PD290", 94, 800, 616, 228.800),
];

const CENTRE_HZ: f32 = 1750.0; // middle of 1200 (sync) ... 2300 (white)
const MS: f64 = FS as f64 / 1000.0;
const HISTORY: usize = 7 * FS as usize; // five lines of the slowest mode
const MAX_OFFSET_HZ: f64 = 200.0; // SSB tuning error that is still corrected
const LOST_LINES: usize = 12;
const MIN_LINES: usize = 16;

/// Running integral of the demodulated frequency, so that any time span is averaged in constant time.
struct Track {
    sum: Vec<f64>,
    base: usize,
}

impl Track {
    fn end(&self) -> usize {
        self.base + self.sum.len() - 1
    }
    fn at(&self, t: f64) -> f64 {
        let p = (t - self.base as f64).clamp(0.0, (self.sum.len() - 1) as f64);
        let i = (p as usize).min(self.sum.len().saturating_sub(2));
        let next = self.sum.get(i + 1).copied().unwrap_or(self.sum[i]);
        self.sum[i] + (next - self.sum[i]) * (p - i as f64)
    }
    fn mean(&self, a: f64, b: f64) -> f64 {
        (self.at(b) - self.at(a)) / (b - a)
    }
    fn forget(&mut self, keep_from: usize) {
        if keep_from > self.base + 4 * FS as usize {
            self.sum.drain(..(keep_from - self.base).min(self.sum.len() - 1));
            self.base = keep_from.min(self.base + usize::MAX / 2);
        }
    }
}

struct Image {
    mode: &'static Mode,
    offset_hz: f64,
    /// Estimated start of line 0 and length of a line, in samples.
    t0: f64,
    period: f64,
    /// (line, start of the line according to its own sync pulse)
    syncs: Vec<(usize, f64)>,
    next: usize,
    last_good: usize,
    rows: Vec<u8>,
    /// Robot 36: votes for "R-Y is on the even lines".
    parity: i32,
    from_header: bool,
}

pub struct Sstv {
    nco: Nco,
    lpf: FirDecimator,
    prev: C32,
    track: Track,
    image: Option<Image>,
    vis: Option<(f64, f64, f64, &'static Mode, usize)>, // error, end of the header, offset, mode, decide at
    pulses: Vec<(f64, f64, f64)>,                       // start, length, frequency
    in_pulse: Option<f64>,
    next_check: usize,
    /// No second header right after one.
    quiet_until: usize,
}

impl Default for Sstv {
    fn default() -> Self {
        Self::new()
    }
}

impl Sstv {
    pub fn new() -> Self {
        Self {
            nco: Nco::new(CENTRE_HZ),
            lpf: FirDecimator::new(950.0, 41, 1),
            prev: C32::default(),
            track: Track { sum: vec![0.0], base: 0 },
            image: None,
            vis: None,
            pulses: Vec::new(),
            in_pulse: None,
            next_check: 0,
            quiet_until: 0,
        }
    }

    pub fn feed(&mut self, audio: &[f32], emit: &mut dyn FnMut(String)) {
        for &x in audio {
            let z = self.lpf.push(self.nco.mix(x)).unwrap_or_default();
            let hz = z.mul(self.prev.conj()).arg() * FS / (2.0 * PI) + CENTRE_HZ;
            self.prev = z;
            let last = *self.track.sum.last().unwrap_or(&0.0);
            self.track.sum.push(last + hz.clamp(800.0, 2700.0) as f64);
            let now = self.track.end();
            if now >= self.next_check {
                self.next_check = now + 12; // about 1 ms
                self.look_for_header(now, emit);
                if self.image.is_none() {
                    self.look_for_syncs(now, emit);
                }
                self.decode(now, emit);
            }
        }
        let keep = match &self.image {
            Some(im) => im.t0 as usize,
            None => self.track.end().saturating_sub(HISTORY),
        };
        self.track.forget(keep.saturating_sub(FS as usize / 10));
    }

    /// The transmission is over: what has been received becomes the picture.
    pub fn finish(&mut self, emit: &mut dyn FnMut(String)) {
        self.feed(&[0.0; 200], emit); // the last line may be complete but not decoded yet
        self.close(emit);
    }

    // -- the header ----------------------------------------------------------------------------------------------
    fn look_for_header(&mut self, now: usize, emit: &mut dyn FnMut(String)) {
        if now >= self.quiet_until && now - self.track.base > (470.0 * MS) as usize {
            if let Some((err, off, mode)) = self.vis_ending_at(now as f64) {
                match &mut self.vis {
                    Some(v) if v.0 <= err => {}
                    Some(v) => (v.0, v.1, v.2, v.3) = (err, now as f64, off, mode),
                    None => self.vis = Some((err, now as f64, off, mode, now + (16.0 * MS) as usize)),
                }
            }
        }
        if let Some((_, end, off, mode, decide)) = self.vis {
            if now >= decide {
                self.vis = None;
                self.quiet_until = now + (200.0 * MS) as usize;
                self.close(emit);
                self.open(mode, end + mode.lead_in() * MS, off, true, emit);
            }
        }
    }

    /// Reads the ten 30 ms cells (start, 7 bits, parity, stop) that would end at `e`; also asks for the leader before them.
    fn vis_ending_at(&self, e: f64) -> Option<(f64, f64, &'static Mode)> {
        let cell = |k: usize, trim: f64| {
            let a = e - (300.0 - 30.0 * k as f64) * MS;
            self.track.mean(a + trim * MS, a + (30.0 - trim) * MS)
        };
        if (cell(0, 6.0) - 1200.0).abs() > MAX_OFFSET_HZ + 50.0 {
            return None;
        }
        let lead = |a: f64, b: f64| self.track.mean(e - a * MS, e - b * MS);
        let leader = lead(420.0, 310.0);
        let off = leader - 1900.0;
        if off.abs() > MAX_OFFSET_HZ || (0..4).any(|i| (lead(420.0 - 27.0 * i as f64, 393.0 - 27.0 * i as f64) - leader).abs() > 50.0) {
            return None;
        }
        let mut err = 0.0;
        let (mut code, mut ones) = (0u8, 0);
        for k in 0..10 {
            let f = cell(k, 6.0) - off;
            let nominal = if k == 0 || k == 9 { 1200.0 } else if f < 1200.0 { 1100.0 } else { 1300.0 };
            if (f - nominal).abs() > 45.0 {
                return None;
            }
            if nominal == 1100.0 {
                ones += 1;
                if k <= 7 {
                    code |= 1 << (k - 1);
                }
            }
            err += (cell(k, 0.5) - off - nominal).abs(); // the whole cell: smallest when the edges are where we think
        }
        if ones % 2 != 0 {
            return None;
        }
        MODES.iter().find(|m| m.vis == code).map(|m| (err, off, m))
    }

    // -- no header: the spacing of the sync pulses tells the mode ---------------------------------------------------
    fn look_for_syncs(&mut self, now: usize, emit: &mut dyn FnMut(String)) {
        let t = now as f64;
        let low = self.track.mean(t - 3.0 * MS, t) < 1350.0;
        match (low, self.in_pulse) {
            (true, None) => self.in_pulse = Some(t - 1.5 * MS),
            (false, Some(start)) => {
                self.in_pulse = None;
                let len = t - 1.5 * MS - start;
                if !(3.0 * MS..=26.0 * MS).contains(&len) {
                    return;
                }
                let hz = self.track.mean(start + 0.25 * len, start + 0.75 * len);
                self.pulses.push((start, len, hz));
                self.pulses.retain(|p| p.0 > t - HISTORY as f64);
                let hit = |m: &&'static Mode| {
                    let ok_len = |l: f64| (l / MS - m.sync).abs() < 0.35 * m.sync + 0.6;
                    ok_len(len)
                        && (1..=4).all(|k| {
                            let want = start - k as f64 * m.line * MS;
                            self.pulses.iter().any(|p| (p.0 - want).abs() < 2.0 * MS && ok_len(p.1))
                        })
                };
                // The shortest line that fits: Robot 36 (150 ms) also fits the grid of Robot 72 (300 ms).
                if let Some(m) = MODES.iter().filter(hit).min_by(|a, b| a.line.total_cmp(&b.line)) {
                    let first = start - 4.0 * m.line * MS - m.sync_at * MS;
                    self.pulses.clear();
                    let first = if first < self.track.base as f64 { first + m.line * MS } else { first };
                    self.open(m, first, hz - 1200.0, false, emit);
                }
            }
            _ => {}
        }
    }

    // -- a picture ----------------------------------------------------------------------------------------------------
    fn open(&mut self, mode: &'static Mode, t0: f64, offset_hz: f64, from_header: bool, emit: &mut dyn FnMut(String)) {
        emit(format!("{{\"type\":\"image_start\",\"mode\":\"{}\",\"w\":{},\"h\":{},\"header\":{}}}", mode.name, mode.w, mode.h, from_header));
        self.image = Some(Image {
            mode, offset_hz, t0, period: mode.line * MS, syncs: Vec::new(), next: 0, last_good: 0,
            rows: vec![0; mode.w * mode.h * 3], parity: 0, from_header,
        });
        self.pulses.clear();
        self.in_pulse = None;
    }

    fn decode(&mut self, now: usize, emit: &mut dyn FnMut(String)) {
        loop {
            let Some(im) = &mut self.image else { return };
            let n = im.next;
            if n >= im.mode.lines() || (n > im.last_good + LOST_LINES) {
                return self.close(emit);
            }
            if (now as f64) < im.t0 + (n + 1) as f64 * im.period + 8.0 * MS {
                return;
            }
            if let Some(s) = im.find_sync(&self.track, n) {
                im.syncs.push((n, s));
                im.last_good = n;
                im.fit();
            }
            im.vote_parity(&self.track, n);
            let rows = im.decode_line(&self.track, n);
            im.next += 1;
            for y in rows {
                let w = im.mode.w * 3;
                emit(format!("{{\"type\":\"row\",\"y\":{},\"rgb\":\"{}\"}}", y, base64(&im.rows[y * w..(y + 1) * w])));
            }
        }
    }

    fn close(&mut self, emit: &mut dyn FnMut(String)) {
        let Some(mut im) = self.image.take() else { return };
        let lines = if im.next >= im.mode.lines() && im.last_good + LOST_LINES >= im.mode.lines() { im.mode.lines() } else { (im.last_good + 1).min(im.next) };
        if lines < MIN_LINES || im.syncs.len() * 3 < lines {
            emit("{\"type\":\"image_drop\"}".to_string()); // a false start, or nothing worth keeping
            return;
        }
        im.fit();
        for n in 0..lines {
            im.decode_line(&self.track, n);
        }
        let per = im.mode.h / im.mode.lines();
        let rows = lines * per;
        emit(format!(
            "{{\"type\":\"image\",\"mode\":\"{}\",\"w\":{},\"h\":{},\"rows\":{},\"complete\":{},\"quality\":{:.2},\"slant_ppm\":{:.0},\"rgb\":\"{}\"}}",
            im.mode.name, im.mode.w, im.mode.h, rows, im.from_header && lines == im.mode.lines(), im.syncs.len() as f64 / lines as f64,
            (im.period / (im.mode.line * MS) - 1.0) * 1e6, base64(&im.rows[..rows * im.mode.w * 3])
        ));
    }
}

impl Image {
    /// The start of line `n` as its sync pulse shows it: the place where the pulse is lowest against its surroundings.
    fn find_sync(&self, track: &Track, n: usize) -> Option<f64> {
        let k = self.period / self.mode.line; // samples per nominal millisecond
        let len = self.mode.sync * k;
        let want = self.t0 + n as f64 * self.period + self.mode.sync_at * k;
        let reach = if self.syncs.len() < 4 { 5.0 } else { 3.0 } * MS;
        let side = 2.0 * MS;
        let mut best = (f64::MAX, 0.0);
        let mut o = -reach;
        while o <= reach {
            let s = want + o;
            let inside = track.mean(s, s + len);
            // Black (1500 Hz) is contrast enough: brighter neighbours must not pull the pulse towards them.
            let black = |a: f64| track.mean(a, a + side).min(1500.0 + self.offset_hz);
            let around = 0.5 * (black(s - side) + black(s + len));
            let score = inside - 0.5 * around;
            if score < best.0 {
                best = (score, s);
            }
            o += 0.5;
        }
        let s = best.1;
        let level = track.mean(s + 0.15 * len, s + 0.85 * len) - self.offset_hz;
        ((level - 1200.0).abs() < 90.0).then_some(s - self.mode.sync_at * k)
    }

    /// Start and line length from all the pulses so far, by medians: a few wrong ones do not matter.
    fn fit(&mut self) {
        let nominal = self.mode.line * MS;
        let n = self.syncs.len();
        if n == 0 {
            return;
        }
        if n >= 12 {
            let half = n / 2;
            let mut slopes: Vec<f64> = (0..n - half)
                .map(|i| {
                    let (a, b) = (self.syncs[i], self.syncs[i + half]);
                    (b.1 - a.1) / (b.0 - a.0) as f64
                })
                .collect();
            self.period = median(&mut slopes).clamp(nominal * 0.998, nominal * 1.002);
        }
        let mut starts: Vec<f64> = self.syncs.iter().map(|&(i, t)| t - i as f64 * self.period).collect();
        self.t0 = median(&mut starts);
    }

    fn vote_parity(&mut self, track: &Track, n: usize) {
        if self.mode.kind == Kind::Robot36 {
            let k = self.period / self.mode.line;
            let a = self.t0 + n as f64 * self.period;
            let odd = track.mean(a + 100.8 * k, a + 103.8 * k) - self.offset_hz > 1900.0; // 1500 = R-Y, 2300 = B-Y
            self.parity += if odd == (n % 2 == 1) { 1 } else { -1 };
        }
    }

    /// `blur` averages over that many pixels: colour differences need less detail than brightness, and carry more noise.
    fn scan(&self, track: &Track, n: usize, start: f64, len: f64, blur: f64) -> Vec<f64> {
        let k = self.period / self.mode.line;
        let a = self.t0 + n as f64 * self.period + start * k;
        let step = len * k / self.mode.w as f64;
        let width = (step * blur).max(2.0);
        (0..self.mode.w)
            .map(|x| {
                let mid = a + (x as f64 + 0.5) * step;
                (track.mean(mid - width / 2.0, mid + width / 2.0) - self.offset_hz - 1500.0) / 3.137_254_9
            })
            .collect()
    }

    fn put(&mut self, y: usize, px: impl Fn(usize) -> [f64; 3]) {
        let w = self.mode.w;
        for x in 0..w {
            for (c, v) in px(x).into_iter().enumerate() {
                self.rows[(y * w + x) * 3 + c] = v.round().clamp(0.0, 255.0) as u8;
            }
        }
    }

    /// Decodes line `n` into `rows` and returns the rows that are now complete.
    fn decode_line(&mut self, track: &Track, n: usize) -> Vec<usize> {
        let m = self.mode;
        match m.kind {
            Kind::Gbr => {
                let [g, b, r] = [0, 1, 2].map(|i| self.scan(track, n, m.scans[i], m.scan, 1.0));
                self.put(n, |x| [r[x], g[x], b[x]]);
                vec![n]
            }
            Kind::Robot72 => {
                let y = self.scan(track, n, m.scans[0], m.scan, 1.0);
                let [ry, by] = [1, 2].map(|i| self.scan(track, n, m.scans[i], m.chroma, 3.0));
                self.put(n, |x| ycc(y[x], ry[x], by[x]));
                vec![n]
            }
            Kind::Pd => {
                let [y0, ry, by, y1] = [0, 1, 2, 3].map(|i| self.scan(track, n, m.scans[i], m.scan, if i % 3 == 0 { 1.0 } else { 3.0 }));
                self.put(2 * n, |x| ycc(y0[x], ry[x], by[x]));
                self.put(2 * n + 1, |x| ycc(y1[x], ry[x], by[x]));
                vec![2 * n, 2 * n + 1]
            }
            Kind::Robot36 => {
                // A colour pair is an R-Y line and the B-Y line after it; after a late start the pairs may begin on odd rows.
                let shift = usize::from(self.parity < 0);
                if (n + shift) % 2 == 0 || n == 0 {
                    return Vec::new();
                }
                let ry = self.scan(track, n - 1, m.scans[1], m.chroma, 3.0);
                let by = self.scan(track, n, m.scans[1], m.chroma, 3.0);
                for row in [n - 1, n] {
                    let y = self.scan(track, row, m.scans[0], m.scan, 1.0);
                    self.put(row, |x| ycc(y[x], ry[x], by[x]));
                }
                vec![n - 1, n]
            }
        }
    }
}

fn ycc(y: f64, ry: f64, by: f64) -> [f64; 3] {
    let (y, ry, by) = (298.082 * (y - 16.0), ry - 128.0, by - 128.0);
    [0.003906 * (y + 408.583 * ry), 0.003906 * (y - 100.291 * by - 208.12 * ry), 0.003906 * (y + 516.411 * by)]
}
