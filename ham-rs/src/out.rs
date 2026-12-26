//! JSON lines without a JSON library: the few shapes the decoders emit.

pub fn esc(s: &str) -> String {
    let mut o = String::with_capacity(s.len() + 2);
    for c in s.chars() {
        match c {
            '"' => o.push_str("\\\""),
            '\\' => o.push_str("\\\\"),
            '\n' => o.push_str("\\n"),
            '\r' => o.push_str("\\r"),
            '\t' => o.push_str("\\t"),
            c if (c as u32) < 0x20 => o.push_str(&format!("\\u{:04x}", c as u32)),
            c => o.push(c),
        }
    }
    o
}

pub fn base64(data: &[u8]) -> String {
    const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut o = String::with_capacity(data.len().div_ceil(3) * 4);
    for c in data.chunks(3) {
        let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
        for i in 0..4 {
            o.push(if i <= c.len() { T[(n >> (18 - 6 * i)) as usize & 63] as char } else { '=' });
        }
    }
    o
}

pub fn text(s: &str) -> String {
    format!("{{\"type\":\"text\",\"text\":\"{}\"}}", esc(s))
}

/// `speed` is WPM for CW and baud for the others.
pub fn status(mode: &str, locked: bool, tone_hz: f32, speed: f32, quality: f32) -> String {
    format!(
        "{{\"type\":\"status\",\"mode\":\"{}\",\"locked\":{},\"tone_hz\":{:.0},\"speed\":{:.2},\"quality\":{:.2}}}",
        esc(mode), locked, tone_hz, speed, quality
    )
}
