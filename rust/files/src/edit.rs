//! Pi's `edit`: each old text must be in the file once, exactly or in plain characters.

use std::borrow::Cow;

use icu_normalizer::ComposingNormalizerBorrowed;
use memchr::memmem;

pub struct Edit<'a> {
    pub old: &'a str,
    pub new: &'a str,
}

/// `new` in place of the bytes `start..end`.
struct Change {
    start: usize,
    end: usize,
    new: String,
}

/// Every line break as `\n`.
fn plain_breaks(text: &str) -> Cow<'_, str> {
    if !text.contains('\r') {
        return Cow::Borrowed(text);
    }
    Cow::Owned(text.replace("\r\n", "\n").replace('\r', "\n"))
}

/// What JavaScript's `trimEnd` takes off.
fn js_space(c: char) -> bool {
    matches!(c, '\t'..='\r' | ' ' | '\u{A0}' | '\u{1680}' | '\u{2000}'..='\u{200A}')
        || matches!(c, '\u{2028}' | '\u{2029}' | '\u{202F}' | '\u{205F}' | '\u{3000}' | '\u{FEFF}')
}

/// Whether `loose` would change nothing.
fn is_plain(text: &str) -> bool {
    let bytes = text.as_bytes();
    let mut ends = memchr::memchr_iter(b'\n', bytes).chain([bytes.len()]);
    text.is_ascii() && !ends.any(|end| end > 0 && matches!(bytes[end - 1], b'\t' | b'\x0B'..=b'\r' | b' '))
}

/// The text in plain characters: NFKC, no trailing spaces, straight quotes, `-` for dashes, plain spaces. Without
/// `fuzzy`, the text as it is.
fn loose(text: &str, fuzzy: bool) -> Cow<'_, str> {
    if !fuzzy || is_plain(text) {
        return Cow::Borrowed(text);
    }
    let mut out = String::with_capacity(text.len());
    for (index, line) in text.split('\n').enumerate() {
        if index > 0 {
            out.push('\n');
        }
        // A line break composes with nothing, so each line is composed alone.
        if line.is_ascii() {
            out.push_str(line.trim_end_matches(js_space));
            continue;
        }
        let line = ComposingNormalizerBorrowed::new_nfkc().normalize(line);
        out.extend(line.trim_end_matches(js_space).chars().map(|c| match c {
            '\u{2018}'..='\u{201B}' => '\'',
            '\u{201C}'..='\u{201F}' => '"',
            '\u{2010}'..='\u{2015}' | '\u{2212}' => '-',
            '\u{A0}' | '\u{2002}'..='\u{200A}' | '\u{202F}' | '\u{205F}' | '\u{3000}' => ' ',
            _ => c,
        }));
    }
    Cow::Owned(out)
}

fn position(text: &str, part: &str) -> Option<usize> {
    let (text, part) = (text.as_bytes(), part.as_bytes());
    // Up to 32 bytes are looked for in whole vectors, more of them byte by byte. So the start of a long part is looked
    // for, until too much time went into starts that were not it.
    let head = memmem::Finder::new(&part[..part.len().min(32)]);
    let (mut at, mut spent) = (0, 0);
    while spent <= text.len() {
        at += head.find(&text[at..])?;
        if text[at..].starts_with(part) {
            return Some(at);
        }
        at += 1;
        spent += part.len();
    }
    memmem::find(&text[at..], part).map(|found| at + found)
}

/// How often `part` is in `text`, as JavaScript's `text.split(part).length - 1` counts.
fn occurrences(text: &str, part: &str) -> usize {
    if part.is_empty() {
        return text.encode_utf16().count().saturating_sub(1);
    }
    let (mut count, mut at) = (0, 0);
    while let Some(found) = position(&text[at..], part) {
        count += 1;
        at += found + part.len();
    }
    count
}

/// The text with the changes made. They are sorted and apart; `from` is where `text` starts in what they count from.
fn apply(text: &str, changes: &[Change], from: usize) -> String {
    let (gone, come) = changes.iter().fold((0, 0), |(gone, come), c| (gone + c.end - c.start, come + c.new.len()));
    let mut out = String::with_capacity(text.len() - gone + come);
    let mut at = 0;
    for change in changes {
        out.push_str(&text[at..change.start - from]);
        out.push_str(&change.new);
        at = change.end - from;
    }
    out + &text[at..]
}

/// Where each line starts and ends, its line break included.
fn line_spans(text: &str) -> Vec<(usize, usize)> {
    let mut at = 0;
    let ends = text.split_inclusive('\n').map(|line| {
        at += line.len();
        (at - line.len(), at)
    });
    ends.collect()
}

/// Changes found in the loose text, widened to whole lines of the real one. Those lines are written back loose.
fn widen(text: &str, base: &str, changes: Vec<Change>) -> Result<Vec<Change>, String> {
    let (real, lines) = (line_spans(text), line_spans(base));
    if real.len() != lines.len() {
        return Err("Cannot preserve unchanged lines because the base content has a different line count.".to_string());
    }
    let mut groups: Vec<(usize, usize, Vec<Change>)> = Vec::new();
    for change in changes {
        let first = lines.partition_point(|line| line.1 <= change.start);
        let last = first + lines.get(first..).unwrap_or_default().partition_point(|line| line.1 < change.end);
        if last >= lines.len() {
            return Err("Replacement range is outside the base content.".to_string());
        }
        match groups.last_mut() {
            Some(group) if first <= group.1 => {
                group.1 = group.1.max(last);
                group.2.push(change);
            }
            _ => groups.push((first, last, vec![change])),
        }
    }
    let widened = groups.into_iter().map(|(first, last, changes)| Change {
        start: real[first].0,
        end: real[last].1,
        new: apply(&base[lines[first].0..lines[last].1], &changes, lines[first].0),
    });
    Ok(widened.collect())
}

/// The line break of the line at `offset`, or of the one before for an unfinished last line. A lone `\r` counts only
/// in a file without any `\n`.
fn line_break_at(text: &str, offset: usize) -> &'static str {
    let bytes = text.as_bytes();
    let after = memchr::memchr(b'\n', &bytes[offset..]).map(|i| offset + i);
    match after.or_else(|| memchr::memrchr(b'\n', &bytes[..offset])) {
        None if text.contains('\r') => "\r",
        Some(at) if at > 0 && bytes[at - 1] == b'\r' => "\r\n",
        _ => "\n",
    }
}

/// The changes, found in text with plain line breaks, made in the real text. The rest keeps its line breaks, and new
/// text gets those of the line it starts on.
fn apply_to_original(text: &str, changes: &[Change]) -> String {
    let mut pairs = memmem::find_iter(text.as_bytes(), b"\r\n").peekable();
    let mut passed = 0;
    let mut original = |offset: usize| {
        while pairs.next_if(|pair| pair - passed < offset).is_some() {
            passed += 1;
        }
        offset + passed
    };
    let mut out = String::with_capacity(text.len());
    let mut push = |part: &str| {
        // A kept `\r` and a new `\n` after it would become one line break.
        if out.ends_with('\r') && part.starts_with('\n') {
            out.push('\n');
        }
        out.push_str(part);
    };
    let mut at = 0;
    for change in changes {
        let start = original(change.start);
        push(&text[at..start]);
        push(&change.new.replace('\n', line_break_at(text, start)));
        at = original(change.end);
    }
    push(&text[at..]);
    out
}

/// Every edit's place in `text`, all looked up in the same text. One loose match makes all of them loose.
fn changes(text: &str, edits: &[Edit], fuzzy: bool, path: &str) -> Result<Vec<Change>, String> {
    let one = edits.len() == 1;
    let edits: Vec<(Cow<str>, Cow<str>)> = edits.iter().map(|e| (plain_breaks(e.old), plain_breaks(e.new))).collect();
    if let Some(index) = edits.iter().position(|(old, _)| old.is_empty()) {
        let which = if one { "oldText".to_string() } else { format!("edits[{index}].oldText") };
        return Err(format!("{which} must not be empty in {path}."));
    }
    let mut plain = loose(text, fuzzy);
    let exact: Vec<_> = edits.iter().map(|(old, _)| position(text, old)).collect();
    let is_loose =
        edits.iter().zip(&exact).any(|((old, _), at)| at.is_none() && position(&plain, &loose(old, fuzzy)).is_some());
    let base = if is_loose { Cow::Owned(std::mem::take(&mut plain).into_owned()) } else { Cow::Borrowed(text) };
    if is_loose {
        plain = loose(&base, fuzzy);
    }
    let mut found: Vec<(usize, Change)> = Vec::new();
    for (index, (old, new)) in edits.iter().enumerate() {
        let plain_old = loose(old, fuzzy);
        let place = if is_loose { position(&base, old) } else { exact[index] }.map(|at| (at, old.len()));
        let Some((start, length)) = place.or_else(|| position(&plain, &plain_old).map(|at| (at, plain_old.len())))
        else {
            let (what, text) =
                if one { ("the exact text".to_string(), "old text") } else { (format!("edits[{index}]"), "oldText") };
            let rule = format!("The {text} must match exactly including all whitespace and newlines.");
            return Err(format!("Could not find {what} in {path}. {rule}"));
        };
        let count = match (&plain, &plain_old) {
            // The loose texts are the real ones, and up to `start` there is none.
            (Cow::Borrowed(_), Cow::Borrowed(_)) => 1 + occurrences(&plain[start + length..], &plain_old),
            _ => occurrences(&plain, &plain_old),
        };
        if count > 1 {
            let (what, text) =
                if one { ("the text".to_string(), "The text") } else { (format!("edits[{index}]"), "Each oldText") };
            let rule = format!("{text} must be unique. Please provide more context to make it unique.");
            return Err(format!("Found {count} occurrences of {what} in {path}. {rule}"));
        }
        found.push((index, Change { start, end: start + length, new: new.to_string() }));
    }
    found.sort_by_key(|(_, change)| change.start);
    if let Some(pair) = found.windows(2).find(|pair| pair[0].1.end > pair[1].1.start) {
        let both = format!("edits[{}] and edits[{}] overlap in {path}.", pair[0].0, pair[1].0);
        return Err(format!("{both} Merge them into one edit or target disjoint regions."));
    }
    let found = found.into_iter().map(|(_, change)| change).collect();
    if is_loose { widen(text, &base, found) } else { Ok(found) }
}

/// The file's new text. An old text that is not in it exactly is looked for in plain characters when `fuzzy`.
pub fn edited(raw: &str, edits: &[Edit], fuzzy: bool, path: &str) -> Result<String, String> {
    let (bom, text) = raw.split_at(if raw.starts_with('\u{FEFF}') { '\u{FEFF}'.len_utf8() } else { 0 });
    let plain = plain_breaks(text);
    let changes = changes(&plain, edits, fuzzy, path)?;
    let new = apply(&plain, &changes, 0);
    if new == plain {
        let why = match edits.len() {
            1 => {
                "The replacement produced identical content. This might indicate an issue with special characters or the text not existing as expected."
            }
            _ => "The replacements produced identical content.",
        };
        return Err(format!("No changes made to {path}. {why}"));
    }
    let new = if matches!(plain, Cow::Borrowed(_)) { new } else { apply_to_original(text, &changes) };
    Ok(if bom.is_empty() { new } else { format!("{bom}{new}") })
}
