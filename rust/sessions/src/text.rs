//! How times, lengths and cells read on the picker's rows.

use chrono::{Datelike, Local, TimeZone};
use unicode_width::UnicodeWidthChar;

fn local(ts: f64) -> Option<chrono::DateTime<Local>> {
    let secs = ts.floor();
    let nanos = ((ts - secs) * 1e9) as u32;
    Local.timestamp_opt(secs as i64, nanos.min(999_999_999)).single()
}

/// `Sep 29 08:02` this year, `Sep 29 2025` before it.
pub fn when_text(ts: Option<f64>, now: f64) -> String {
    let (Some(moment), Some(today)) = (ts.and_then(local), local(now)) else {
        return "-".into();
    };
    if moment.year() == today.year() {
        moment.format("%b %d %H:%M").to_string()
    } else {
        moment.format("%b %d %Y").to_string()
    }
}

pub fn clock_text(ts: Option<f64>) -> String {
    ts.and_then(local).map_or_else(|| "--:--:--".into(), |m| m.format("%H:%M:%S").to_string())
}

/// How long the session ran, in its largest unit.
pub fn length_text(started: Option<f64>, last: Option<f64>) -> String {
    let (Some(started), Some(last)) = (started, last) else {
        return "-".into();
    };
    let seconds = (last - started).max(0.0) as i64;
    for (unit, size) in [("d", 86400), ("h", 3600), ("m", 60)] {
        if seconds >= size {
            return format!("{}{unit}", seconds / size);
        }
    }
    format!("{seconds}s")
}

/// `text` on one line, cut with `…` or padded to `width` characters.
pub fn fit(text: &str, width: usize) -> String {
    let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
    let count = text.chars().count();
    if count > width {
        let mut cut: String = text.chars().take(width.saturating_sub(1)).collect();
        cut.push('…');
        cut
    } else {
        format!("{text}{}", " ".repeat(width - count))
    }
}

/// Left-justify to `width` characters, as Python's `ljust`.
pub fn ljust(text: &str, width: usize) -> String {
    let count = text.chars().count();
    if count >= width { text.to_string() } else { format!("{text}{}", " ".repeat(width - count)) }
}

pub fn rjust(text: &str, width: usize) -> String {
    let count = text.chars().count();
    if count >= width { text.to_string() } else { format!("{}{text}", " ".repeat(width - count)) }
}

pub fn point_label(number: i64) -> String {
    if number < 0 { format!("#-{:03}", -number) } else { format!("#{number:04}") }
}

/// The part of a matched row to show: from a little before the first match,
/// at most `width` characters, with the match spans (character offsets)
/// moved to fit.
pub fn excerpt(text: &str, spans: &[(usize, usize)], lead: usize, width: usize) -> (String, Vec<(usize, usize)>) {
    let chars: Vec<char> = text.chars().collect();
    let start = spans.first().map_or(0, |s| s.0.saturating_sub(lead));
    let head = if start > 0 { "…" } else { "" };
    let end = (start + width).min(chars.len());
    let cut: String = chars[start.min(chars.len())..end].iter().collect();
    let tail = if start + width < chars.len() { "…" } else { "" };
    let head_len = head.chars().count();
    let cut_len = end.saturating_sub(start);
    let shift = start as i64 - head_len as i64;
    let moved = spans
        .iter()
        .filter(|(a, b)| *b as i64 - shift > head_len as i64 && (*a as i64 - shift) < (head_len + cut_len) as i64)
        .map(|(a, b)| ((*a as i64 - shift).max(0) as usize, ((*b as i64 - shift) as usize).min(head_len + cut_len)))
        .collect();
    (format!("{head}{cut}{tail}"), moved)
}

/// `text` cut to `columns` terminal columns.
pub fn clip(text: &str, columns: usize) -> (&str, usize) {
    let mut used = 0;
    for (index, ch) in text.char_indices() {
        let w = ch.width().unwrap_or(0);
        if used + w > columns {
            return (&text[..index], used);
        }
        used += w;
    }
    (text, used)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lengths_use_the_largest_unit() {
        assert_eq!(length_text(Some(0.0), Some(59.0)), "59s");
        assert_eq!(length_text(Some(0.0), Some(3600.0 * 5.5)), "5h");
        assert_eq!(length_text(Some(0.0), Some(86400.0 * 3.0)), "3d");
        assert_eq!(length_text(None, Some(1.0)), "-");
    }

    #[test]
    fn fit_cuts_and_pads_by_characters() {
        assert_eq!(fit("a  b", 5), "a b  ");
        assert_eq!(fit("abcdef", 4), "abc…");
    }

    #[test]
    fn an_excerpt_starts_near_the_first_match_and_moves_its_spans() {
        let text = format!("{} niri here", "x".repeat(500));
        let start = text.find("niri").unwrap();
        let (shown, spans) = excerpt(&text, &[(start, start + 4)], 30, 80);
        assert_eq!(spans.len(), 1);
        let chars: Vec<char> = shown.chars().collect();
        assert_eq!(chars[spans[0].0..spans[0].1].iter().collect::<String>(), "niri");
        assert!(chars.len() <= 82);
    }

    #[test]
    fn clip_counts_wide_characters() {
        assert_eq!(clip("ab日本", 4), ("ab日", 4));
        assert_eq!(clip("abc", 10), ("abc", 3));
    }
}
