//! Which images Pi takes for one, by their first bytes and never by name.

pub const SNIFF_BYTES: usize = 4100;

pub fn kind(head: &[u8]) -> Option<&'static str> {
    if head.starts_with(&[0xFF, 0xD8, 0xFF]) {
        return (head.get(3) != Some(&0xF7)).then_some("image/jpeg");
    }
    if head.starts_with(b"\x89PNG\r\n\x1a\n") {
        return still_png(head).then_some("image/png");
    }
    if head.starts_with(b"GIF87a") || head.starts_with(b"GIF89a") {
        return Some("image/gif");
    }
    if head.starts_with(b"RIFF") && head.get(8..12) == Some(b"WEBP") {
        return Some("image/webp");
    }
    (head.starts_with(b"BM") && bmp(head)).then_some("image/bmp")
}

fn big(bytes: &[u8], at: usize) -> usize {
    bytes[at..at + 4].iter().fold(0, |sum, b| sum << 8 | *b as usize)
}

fn little(bytes: &[u8], at: usize, count: usize) -> usize {
    bytes[at..at + count].iter().rev().fold(0, |sum, b| sum << 8 | *b as usize)
}

/// A PNG with a proper header that is not animated.
fn still_png(head: &[u8]) -> bool {
    if head.len() < 16 || big(head, 8) != 13 || &head[12..16] != b"IHDR" {
        return false;
    }
    let mut at = 8;
    while at + 8 <= head.len() {
        match &head[at + 4..at + 8] {
            b"acTL" => return false,
            b"IDAT" => return true,
            _ => at += 12 + big(head, at),
        }
    }
    true
}

fn bmp(head: &[u8]) -> bool {
    if head.len() < 26 {
        return false;
    }
    let (size, pixels, header) = (little(head, 2, 4), little(head, 10, 4), little(head, 14, 4));
    if (size != 0 && (size < 26 || pixels >= size)) || pixels < 14 + header {
        return false;
    }
    let planes = match header {
        12 => 22,
        40..=124 if head.len() >= 30 => 26,
        _ => return false,
    };
    little(head, planes, 2) == 1 && matches!(little(head, planes + 2, 2), 1 | 4 | 8 | 16 | 24 | 32)
}
