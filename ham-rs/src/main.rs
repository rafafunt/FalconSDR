//! falconsdr-ham: reads 12.5 kS/s mono f32le audio on stdin and writes one JSON object per line on stdout.
//!
//!     falconsdr-ham --mode sstv
//!     falconsdr-ham --mode cw   [--wpm N] [--tone HZ] [--threshold 0.2..0.8]
//!     falconsdr-ham --mode rtty [--baud N] [--shift HZ] [--reverse yes|no] [--tone HZ]
//!     falconsdr-ham --mode psk  [--baud 31.25|62.5] [--tone HZ]
//!
//! Options left out are found automatically. --selftest runs every decoder on a generated signal.
//! --generate MODE [TEXT] writes such a signal to stdout (MODE: cw, rtty, psk31, psk63 or an SSTV mode name).

mod cw;
mod dsp;
mod gen;
mod out;
mod psk;
mod rtty;
mod sstv;
mod tables;
#[cfg(test)]
mod tests;

use std::io::{Read, Write};

pub enum Decoder {
    Sstv(Box<sstv::Sstv>),
    Cw(Box<cw::Cw>),
    Rtty(Box<rtty::Rtty>),
    Psk(Box<psk::Psk>),
}

impl Decoder {
    pub fn feed(&mut self, audio: &[f32], emit: &mut dyn FnMut(String)) {
        match self {
            Decoder::Sstv(d) => d.feed(audio, emit),
            Decoder::Cw(d) => d.feed(audio, emit),
            Decoder::Rtty(d) => d.feed(audio, emit),
            Decoder::Psk(d) => d.feed(audio, emit),
        }
    }
    pub fn finish(&mut self, emit: &mut dyn FnMut(String)) {
        match self {
            Decoder::Sstv(d) => d.finish(emit),
            Decoder::Cw(d) => d.finish(emit),
            Decoder::Rtty(d) => d.finish(emit),
            Decoder::Psk(d) => d.finish(emit),
        }
    }
}

fn number(args: &[String], name: &str, lo: f32, hi: f32) -> Result<Option<f32>, String> {
    let Some(i) = args.iter().position(|a| a == name) else { return Ok(None) };
    let v: f32 = args.get(i + 1).and_then(|v| v.parse().ok()).ok_or(format!("{name} needs a number"))?;
    if (lo..=hi).contains(&v) { Ok(Some(v)) } else { Err(format!("{name} must be {lo} to {hi}")) }
}

fn word<'a>(args: &'a [String], name: &str) -> Option<&'a str> {
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).map(String::as_str)
}

pub fn build(args: &[String]) -> Result<Decoder, String> {
    let tone = number(args, "--tone", 200.0, 3000.0)?;
    Ok(match word(args, "--mode") {
        Some("sstv") => Decoder::Sstv(Box::default()),
        Some("cw") => Decoder::Cw(Box::new(cw::Cw::new(
            number(args, "--wpm", 5.0, 60.0)?, tone, number(args, "--threshold", 0.2, 0.8)?.unwrap_or(0.45)))),
        Some("rtty") => {
            let reverse = match word(args, "--reverse") {
                None => None,
                Some("yes") => Some(true),
                Some("no") => Some(false),
                Some(_) => return Err("--reverse must be yes or no".into()),
            };
            Decoder::Rtty(Box::new(rtty::Rtty::new(number(args, "--baud", 40.0, 110.0)?, number(args, "--shift", 60.0, 1000.0)?, reverse, tone)))
        }
        Some("psk") => Decoder::Psk(Box::new(psk::Psk::new(number(args, "--baud", 31.0, 63.0)?, tone))),
        _ => return Err("--mode must be sstv, cw, rtty or psk".into()),
    })
}

/// Everything a decoder says about a recording, fed in blocks like the live ones.
pub fn run(args: &str, audio: &[f32]) -> Vec<String> {
    let args: Vec<String> = args.split(' ').map(String::from).collect();
    let mut d = build(&args).expect("valid arguments");
    let mut got = Vec::new();
    for block in audio.chunks(1250) {
        d.feed(block, &mut |s| got.push(s));
    }
    d.finish(&mut |s| got.push(s));
    got
}

pub fn text_of(lines: &[String]) -> String {
    lines.iter().filter_map(|l| l.strip_prefix("{\"type\":\"text\",\"text\":\"")).filter_map(|l| l.strip_suffix("\"}")).collect()
}

fn selftest() -> bool {
    let quiet = |mut x: Vec<f32>| {
        gen::add_noise(&mut x, 0.02);
        x.extend([0.0; 2500]);
        x
    };
    let mut ok = true;
    let mut check = |name: &str, good: bool| {
        println!("{name}: {}", if good { "ok" } else { "FAILED" });
        ok &= good;
    };
    check("CW", text_of(&run("--mode cw", &quiet(gen::cw("CQ CQ DE FALCON TEST", 20.0, 700.0)))).contains("DE FALCON"));
    check("RTTY", text_of(&run("--mode rtty", &quiet(gen::rtty("CQ CQ DE FALCON 599 TEST", 45.45, 1445.0, 170.0, false)))).contains("DE FALCON 599"));
    check("PSK31", text_of(&run("--mode psk", &quiet(gen::psk("CQ CQ de Falcon test", 31.25, 1000.0)))).contains("de Falcon"));
    let m = &sstv::MODES[0];
    let got = run("--mode sstv", &quiet(gen::sstv(m, true, m.lines(), 1.0, 0.0)));
    check("SSTV", got.last().is_some_and(|l| l.contains("\"complete\":true")));
    ok
}

fn write_f32(x: &[f32]) -> std::io::Result<()> {
    let bytes: Vec<u8> = x.iter().flat_map(|v| v.to_le_bytes()).collect();
    std::io::stdout().write_all(&bytes)
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.iter().any(|a| a == "--version") {
        println!("falconsdr-ham {}", env!("CARGO_PKG_VERSION"));
        return;
    }
    if args.iter().any(|a| a == "--selftest") {
        std::process::exit(if selftest() { 0 } else { 1 });
    }
    if let Some(mode) = word(&args, "--generate") {
        let i = args.iter().position(|a| a == "--generate").unwrap_or(0);
        let text = args.get(i + 2).map_or("CQ CQ DE FALCON TEST", String::as_str);
        let x = match mode {
            "cw" => gen::cw(text, 20.0, 700.0),
            "rtty" => gen::rtty(text, 45.45, 1445.0, 170.0, false),
            "psk31" => gen::psk(text, 31.25, 1000.0),
            "psk63" => gen::psk(text, 62.5, 1000.0),
            name => match sstv::MODES.iter().find(|m| m.name.eq_ignore_ascii_case(name)) {
                Some(m) => gen::sstv(m, true, m.lines(), 1.0, 0.0),
                None => {
                    eprintln!("unknown mode {name}");
                    std::process::exit(2);
                }
            },
        };
        let _ = write_f32(&x);
        return;
    }
    let mut decoder = build(&args).unwrap_or_else(|e| {
        eprintln!("{e}");
        std::process::exit(2);
    });
    let (mut stdin, mut stdout) = (std::io::stdin().lock(), std::io::stdout().lock());
    let mut buf = [0u8; 8192];
    let mut have = 0;
    let mut gone = false;
    loop {
        let n = match stdin.read(&mut buf[have..]) {
            Ok(0) | Err(_) => break,
            Ok(n) => n + have,
        };
        let whole = n - n % 4;
        let audio: Vec<f32> = buf[..whole].chunks_exact(4)
            .map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]]))
            .map(|v| if v.is_finite() { v.clamp(-4.0, 4.0) } else { 0.0 })
            .collect();
        buf.copy_within(whole..n, 0);
        have = n - whole;
        decoder.feed(&audio, &mut |s| gone |= writeln!(stdout, "{s}").is_err());
        if gone || stdout.flush().is_err() {
            return; // nobody is reading any more
        }
    }
    decoder.finish(&mut |s| gone |= writeln!(stdout, "{s}").is_err());
    let _ = stdout.flush();
}
