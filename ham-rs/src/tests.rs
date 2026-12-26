use crate::gen;
use crate::sstv::{Mode, MODES};
use crate::{run, text_of};

fn noisy(mut x: Vec<f32>, rms: f32) -> Vec<f32> {
    x.extend([0.0; 5000]);
    gen::add_noise(&mut x, rms);
    x
}

fn unbase64(s: &str) -> Vec<u8> {
    let val = |c: u8| match c {
        b'A'..=b'Z' => c - b'A',
        b'a'..=b'z' => c - b'a' + 26,
        b'0'..=b'9' => c - b'0' + 52,
        b'+' => 62,
        _ => 63,
    } as u32;
    let mut out = Vec::new();
    for c in s.as_bytes().chunks(4) {
        let n = c.iter().fold(0u32, |n, &b| n << 6 | if b == b'=' { 0 } else { val(b) });
        let keep = 3 - c.iter().filter(|b| **b == b'=').count();
        out.extend(&[(n >> 16) as u8, (n >> 8) as u8, n as u8][..keep]);
    }
    out
}

fn field<'a>(line: &'a str, key: &str) -> &'a str {
    let at = line.find(&format!("\"{key}\":")).expect(key) + key.len() + 3;
    line[at..].split([',', '}']).next().unwrap().trim_matches('"')
}

/// Mean error against the test card, away from the edges of the bars.
fn picture_error(m: &Mode, line: &str, margin: usize) -> f64 {
    let rgb = unbase64(field(line, "rgb"));
    let (mut sum, mut n) = (0.0, 0);
    for y in 2..field(line, "rows").parse::<usize>().unwrap() - 2 {
        let near_edge = |x: usize| (x + margin) * 8 / m.w != x.saturating_sub(margin) * 8 / m.w;
        for x in (margin..m.w - margin).filter(|x| !near_edge(*x)) {
            let want = gen::card(m, x, y);
            for c in 0..3 {
                sum += (rgb[(y * m.w + x) * 3 + c] as f64 - want[c]).abs();
                n += 1;
            }
        }
    }
    sum / n as f64
}

fn image(got: &[String]) -> &String {
    got.iter().find(|l| l.starts_with("{\"type\":\"image\",")).unwrap_or_else(|| panic!("no picture: {:?}", got.iter().filter(|l| !l.contains("row")).collect::<Vec<_>>()))
}

#[test]
fn every_sstv_mode_gives_the_card_back() {
    for m in &MODES {
        // The quick large modes have only 2-3 samples per pixel: noise shows more there, so they get a wider limit.
        for (noise, limit) in [(0.0005, 3.5), (0.02, 8.0)] {
            let got = run("--mode sstv", &noisy(gen::sstv(m, true, m.lines(), 1.0, 0.0), noise));
            let im = image(&got);
            assert_eq!((field(im, "mode"), field(im, "complete")), (m.name, "true"));
            let e = picture_error(m, im, 4); // four pixels from every edge: a shifted picture fails
            println!("{} {noise} {e:.1}", m.name);
            assert!(e < limit, "{}: mean error {e:.1}", m.name);
        }
    }
}

#[test]
fn sstv_corrects_a_slanted_and_mistuned_picture() {
    for (i, clock, offset) in [(2, 1.0005, 60.0), (4, 0.9995, -80.0), (0, 1.0003, 40.0), (9, 1.0004, -50.0)] {
        let m = &MODES[i];
        let got = run("--mode sstv", &noisy(gen::sstv(m, true, m.lines(), clock, offset), 0.05));
        let im = image(&got);
        let ppm: f64 = field(im, "slant_ppm").parse().unwrap();
        assert!((ppm - (clock - 1.0) * 1e6).abs() < 40.0, "{}: {ppm} ppm", m.name);
        let e = picture_error(m, im, 8);
        assert!(e < 17.0, "{}: mean error {e:.1}", m.name);
    }
}

#[test]
fn sstv_without_its_header_is_recognised_by_the_line_syncs() {
    for m in &MODES {
        let lines = 40.min(m.lines());
        let got = run("--mode sstv", &noisy(gen::sstv(m, false, lines, 1.0, 0.0), 0.03));
        let im = image(&got);
        assert_eq!((field(im, "mode"), field(im, "complete")), (m.name, "false"));
    }
}

#[test]
fn a_transmission_that_breaks_off_keeps_what_was_received() {
    let m = &MODES[2];
    let got = run("--mode sstv", &noisy(gen::sstv(m, true, 100, 1.0, 0.0), 0.02));
    let rows: usize = field(image(&got), "rows").parse().unwrap();
    assert!((98..=102).contains(&rows), "{rows}");
}

#[test]
fn noise_speech_like_tones_and_silence_are_not_pictures() {
    let mut x = vec![0.0; 12_500 * 60];
    gen::add_noise(&mut x, 0.3);
    assert!(run("--mode sstv", &x).iter().all(|l| !l.contains("\"type\":\"image\"")));
    assert!(run("--mode sstv", &vec![0.0; 50_000]).is_empty());
}

const MSG: &str = "CQ CQ DE SP0ABC SP0ABC PSE K";

#[test]
fn cw_at_every_common_speed() {
    for wpm in [8.0, 13.0, 20.0, 28.0, 40.0] {
        for tone in [450.0, 700.0, 1100.0] {
            let got = text_of(&run("--mode cw", &noisy(gen::cw(MSG, wpm, tone), 0.1)));
            assert!(got.contains("DE SP0ABC SP0ABC PSE K"), "{wpm} wpm, {tone} Hz: {got}");
        }
    }
}

#[test]
fn cw_pauses_are_not_read_as_noise() {
    // Two calls 10 s apart, 0 dB in 2.5 kHz: as heard on 80 m, where the pause became a stream of E, I and T.
    let call = gen::cw("CQ CQ DE SP0ABC SP0ABC K", 20.0, 700.0);
    let mut x = call.clone();
    x.extend(vec![0.0; 125_000]);
    x.extend(call);
    let got = text_of(&run("--mode cw", &noisy(x, 0.8)));
    assert_eq!(got.matches("SP0ABC SP0ABC K").count(), 2, "{got}");
    assert!(got.split_whitespace().count() <= 14, "{got}");
}

#[test]
fn cw_slow_keeps_its_words() {
    let got = text_of(&run("--mode cw", &noisy(gen::cw("PARIS PARIS PARIS TEST", 6.0, 700.0), 0.1)));
    assert!(got.trim().ends_with("PARIS PARIS TEST"), "{got}");
}

#[test]
fn cw_with_fixed_speed_and_tone() {
    let got = text_of(&run("--mode cw --wpm 25 --tone 800 --threshold 0.5", &noisy(gen::cw(MSG, 25.0, 800.0), 0.05)));
    assert_eq!(got.trim(), MSG);
}

#[test]
fn rtty_finds_shift_speed_and_polarity() {
    for (baud, shift, reverse) in [(45.45, 170.0, false), (45.45, 170.0, true), (50.0, 450.0, false), (75.0, 170.0, true), (50.0, 850.0, true)] {
        let x = noisy(gen::rtty("RYRYRY CQ DE SP0ABC 599 599 TEST TEST THE QUICK BROWN FOX", baud, 1000.0, shift, reverse), 0.12);
        let got = text_of(&run("--mode rtty", &x));
        assert!(got.contains("CQ DE SP0ABC 599 599 TEST TEST THE QUICK BROWN FOX"), "{baud} Bd {shift} Hz {reverse}: {got}");
    }
}

#[test]
fn rtty_with_everything_fixed() {
    let x = noisy(gen::rtty(MSG, 45.45, 2125.0, 170.0, false), 0.1);
    assert!(text_of(&run("--mode rtty --baud 45.45 --shift 170 --reverse no --tone 2210", &x)).contains(MSG));
}

#[test]
fn psk31_and_psk63_with_offset_and_noise() {
    let msg = "CQ CQ de SP0ABC, the quick brown fox jumps over 599 lazy dogs!";
    for baud in [31.25, 62.5] {
        for tone in [500.0, 1003.7, 2211.0] {
            let got = text_of(&run("--mode psk", &noisy(gen::psk(msg, baud, tone), 0.12)));
            assert!(got.contains(&msg[6..]), "{baud} Bd, {tone} Hz: {got}");
        }
    }
}

#[test]
fn noise_does_not_become_text() {
    let mut x = vec![0.0; 12_500 * 60];
    gen::add_noise(&mut x, 0.2);
    for mode in ["cw", "rtty", "psk"] {
        let got = text_of(&run(&format!("--mode {mode}"), &x));
        assert!(got.trim().len() < 6, "{mode}: {got}");
    }
}

#[test]
fn bad_arguments_are_refused() {
    for a in ["--mode x", "--mode cw --wpm 900", "--mode rtty --reverse maybe", "--mode psk --baud x"] {
        assert!(crate::build(&a.split(' ').map(String::from).collect::<Vec<_>>()).is_err(), "{a}");
    }
}
