//! Pi's `read`: whole lines up to so many lines or bytes, and where to go on.

use std::fs::File;
use std::io::{self, Read};
use std::mem::ManuallyDrop;
use std::os::fd::FromRawFd;
use std::os::unix::fs::FileExt;

use memchr::{memchr, memchr_iter};

use crate::{errno, image};

/// How much of a file one page shows.
#[derive(Clone, Copy)]
pub struct Room {
    pub bytes: usize,
    pub lines: usize,
}

/// What a file's bytes come from.
pub enum Source<'a> {
    Held(&'a [u8]),
    /// js keeps the descriptor and closes it.
    Open(i32),
}

pub enum Found {
    Page(Page),
    Image(&'static str),
    Binary,
}

pub struct Page {
    pub text: String,
    /// The bytes of the text that are the file's.
    pub body: usize,
    pub first: f64,
    pub total: f64,
}

/// How much of the text fits.
struct Cut {
    size: usize,
    lines: usize,
    by: Option<By>,
}

#[derive(PartialEq)]
enum By {
    Lines,
    Bytes,
    /// The first line alone is too long, so nothing is shown.
    FirstLine,
}

fn cut(text: &str, room: Room) -> Cut {
    let body = text.strip_suffix('\n').unwrap_or(text);
    let lines = if text.is_empty() { 0 } else { memchr_iter(b'\n', body.as_bytes()).count() + 1 };
    if lines <= room.lines && text.len() <= room.bytes {
        return Cut { size: text.len(), lines, by: None };
    }
    let (mut size, mut shown, mut by) = (0, 0, By::Lines);
    for line in body.split('\n').take(room.lines) {
        let more = line.len() + usize::from(shown > 0);
        if size + more > room.bytes {
            by = if shown == 0 { By::FirstLine } else { By::Bytes };
            break;
        }
        size += more;
        shown += 1;
    }
    Cut { size, lines: shown, by: Some(by) }
}

/// The size of text decoded in pieces, with U+FFFD for what is not UTF-8.
#[derive(Default)]
struct DecodedSize {
    size: usize,
    unfinished: Vec<u8>,
}

impl DecodedSize {
    fn add(&mut self, piece: &[u8]) {
        let mut bytes = std::mem::take(&mut self.unfinished);
        bytes.extend_from_slice(piece);
        let mut rest = &bytes[..];
        while let Err(error) = std::str::from_utf8(rest) {
            self.size += error.valid_up_to();
            rest = &rest[error.valid_up_to()..];
            let Some(bad) = error.error_len() else {
                self.unfinished = rest.to_vec();
                return;
            };
            self.size += '\u{FFFD}'.len_utf8();
            rest = &rest[bad..];
        }
        self.size += rest.len();
    }

    fn total(&self) -> usize {
        self.size + if self.unfinished.is_empty() { 0 } else { '\u{FFFD}'.len_utf8() }
    }
}

/// The chosen lines, or as many as decide what is shown.
struct Picked {
    text: String,
    file_lines: f64,
    first_line_bytes: usize,
}

/// Picks lines `start..end`, counted from 0, out of a file fed in pieces. Memory does not grow with the file: past what
/// can be shown, lines are only counted.
struct Picker {
    start: u64,
    end: u64,
    room: Room,
    kept: Vec<u8>,
    breaks: usize,
    line: u64,
    first: DecodedSize,
}

impl Picker {
    fn feed(&mut self, chunk: &[u8]) {
        let mut at = 0;
        while at < chunk.len() {
            // A little over both limits, so that `cut` decides as it would on all of the text.
            let full = self.kept.len() > self.room.bytes + 8 || self.breaks > self.room.lines + 1;
            if self.line >= self.end || (full && self.line > self.start) {
                self.line += memchr_iter(b'\n', &chunk[at..]).count() as u64;
                break;
            }
            if self.line < self.start {
                // The lines before the page are counted, not looked at.
                let left = (self.start - self.line - 1).try_into().unwrap_or(usize::MAX);
                match memchr_iter(b'\n', &chunk[at..]).nth(left) {
                    Some(newline) => {
                        self.line = self.start;
                        at += newline + 1;
                        continue;
                    }
                    None => {
                        self.line += memchr_iter(b'\n', &chunk[at..]).count() as u64;
                        break;
                    }
                }
            }
            let newline = memchr(b'\n', &chunk[at..]).map(|i| at + i);
            let stop = newline.unwrap_or(chunk.len());
            if self.line == self.start {
                self.first.add(&chunk[at..stop]);
            }
            if !full {
                self.kept.extend_from_slice(&chunk[at..stop]);
                if newline.is_some() && self.line + 1 < self.end {
                    self.kept.push(b'\n');
                    self.breaks += 1;
                }
            }
            self.line += u64::from(newline.is_some());
            at = stop + 1;
        }
    }

    fn done(self) -> Picked {
        let text = String::from_utf8(self.kept).unwrap_or_else(|e| String::from_utf8_lossy(e.as_bytes()).into_owned());
        Picked { text, file_lines: self.line as f64 + 1.0, first_line_bytes: self.first.total() }
    }
}

/// As Node reads a file: a regular one up to its size when opened, anything else to its end.
fn in_pieces(file: &File, mut take: impl FnMut(&[u8])) -> io::Result<()> {
    let found = file.metadata()?;
    let size = if found.is_file() && found.len() > 0 { found.len() } else { u64::MAX };
    let (mut source, mut buffer) = (file.take(size), vec![0; 1 << 16]);
    loop {
        match source.read(&mut buffer) {
            Ok(0) => return Ok(()),
            Ok(count) => take(&buffer[..count]),
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(error) => return Err(error),
        }
    }
}

/// Fractions and negative limits select what JavaScript's `slice` does.
fn pick_unusual(bytes: &[u8], start: f64, limit: Option<f64>, room: Room) -> Result<Picked, String> {
    let text = String::from_utf8_lossy(bytes);
    let lines: Vec<&str> = text.split('\n').collect();
    let count = lines.len() as f64;
    let index = |at: f64| if at.trunc() < 0.0 { (count + at.trunc()).max(0.0) } else { at.trunc().min(count) } as usize;
    let (from, to) = (index(start), limit.map_or(lines.len(), |l| index((start + l).min(count))));
    let text = lines.get(from..to).unwrap_or_default().join("\n");
    let mut first_line_bytes = 0;
    if cut(&text, room).by == Some(By::FirstLine) {
        if start.fract() != 0.0 {
            let wanted = "The \"string\" argument must be of type string or an instance of Buffer or ArrayBuffer.";
            return Err(format!("{wanted} Received undefined"));
        }
        first_line_bytes = lines[from].len();
    }
    Ok(Picked { text, file_lines: count, first_line_bytes })
}

/// A number as JavaScript prints it.
fn number(value: f64) -> String {
    if value != 0.0 && !(1e-6..1e21).contains(&value.abs()) {
        let text = format!("{value:e}");
        return if value.abs() >= 1.0 { text.replace('e', "e+") } else { text };
    }
    format!("{}", if value == 0.0 { 0.0 } else { value })
}

fn size(bytes: usize) -> String {
    // JavaScript's `toFixed(1)` rounds a half up.
    let tenths = |unit: usize| (bytes * 20 + unit) / (unit * 2);
    match bytes {
        0..1024 => format!("{bytes}B"),
        1024..1_048_576 => format!("{}.{}KB", tenths(1024) / 10, tenths(1024) % 10),
        _ => format!("{}.{}MB", tenths(1_048_576) / 10, tenths(1_048_576) % 10),
    }
}

/// The page that starts with `picked` at line `first`: what fits, and where the rest is.
fn page(picked: Picked, first: f64, limit: Option<f64>, room: Room, shown: &str) -> Page {
    let Picked { mut text, file_lines: total, first_line_bytes } = picked;
    let part = cut(&text, room);
    text.truncate(part.size);
    let body = part.size;
    match part.by {
        None => {
            let start = first - 1.0;
            let taken = limit.map(|l| (start + l).min(total) - start).filter(|taken| start + taken < total);
            if let Some(taken) = taken {
                let (left, next) = (number(total - (start + taken)), number(start + taken + 1.0));
                text += &format!("\n\n[{left} more lines in file. Use offset={next} to continue.]");
            }
        }
        Some(By::FirstLine) => {
            let (line, long, cap) = (number(first), size(first_line_bytes), size(room.bytes));
            let hint = format!("Use bash: sed -n '{line}p' {shown} | head -c {}", room.bytes);
            text = format!("[Line {line} is {long}, exceeds {cap} limit. {hint}]");
        }
        Some(by) => {
            let last = first + part.lines as f64 - 1.0;
            let cap = if by == By::Bytes { format!(" ({} limit)", size(room.bytes)) } else { String::new() };
            let range = format!("{}-{} of {}{cap}", number(first), number(last), number(total));
            text += &format!("\n\n[Showing lines {range}. Use offset={} to continue.]", number(last + 1.0));
        }
    }
    Page { text, body, first, total }
}

pub fn read(source: Source, offset: Option<f64>, limit: Option<f64>, room: Room, shown: &str) -> Result<Found, String> {
    let failed = |error: io::Error| errno::fault(error.raw_os_error().unwrap_or(0), "read", "");
    let mut bytes = [0; image::SNIFF_BYTES];
    // SAFETY: js holds the descriptor open during the call, and `ManuallyDrop` leaves the closing to it.
    let open = |fd| ManuallyDrop::new(unsafe { File::from_raw_fd(fd) });
    let head = match source {
        Source::Held(data) => &data[..data.len().min(image::SNIFF_BYTES)],
        Source::Open(fd) => {
            let count = open(fd).read_at(&mut bytes, 0).map_err(failed)?;
            &bytes[..count]
        }
    };
    if let Some(kind) = image::kind(head) {
        return Ok(Found::Image(kind));
    }
    if memchr(0, head).is_some() {
        return Ok(Found::Binary);
    }
    let start = offset.filter(|o| *o != 0.0).map_or(0.0, |o| (o - 1.0).max(0.0));
    let whole = |n: f64| n.fract() == 0.0;
    let picked = if offset.is_none_or(whole) && limit.is_none_or(|l| whole(l) && l >= 0.0) {
        let end = limit.map_or(u64::MAX, |l| (start + l) as u64);
        let mut picker = Picker {
            start: start as u64,
            end,
            room,
            kept: Vec::new(),
            breaks: 0,
            line: 0,
            first: DecodedSize::default(),
        };
        match source {
            Source::Held(data) => picker.feed(data),
            Source::Open(fd) => in_pieces(&open(fd), |piece| picker.feed(piece)).map_err(failed)?,
        }
        picker.done()
    } else {
        match source {
            Source::Held(data) => pick_unusual(data, start, limit, room)?,
            Source::Open(fd) => {
                let mut all = Vec::new();
                in_pieces(&open(fd), |piece| all.extend_from_slice(piece)).map_err(failed)?;
                pick_unusual(&all, start, limit, room)?
            }
        }
    };
    let total = picked.file_lines;
    if start >= total {
        let offset = number(offset.unwrap_or(0.0));
        return Err(format!("Offset {offset} is beyond end of file ({} lines total)", number(total)));
    }
    Ok(Found::Page(page(picked, start + 1.0, limit, room, shown)))
}

/// The page `body`, which starts at line `first` of a file with `total` lines, made to fit in `most` bytes.
pub fn shorten(body: &str, first: f64, total: f64, most: usize, shown: &str) -> Page {
    let room = Room { bytes: most, lines: usize::MAX };
    let first_line_bytes = body.find('\n').unwrap_or(body.len());
    page(Picked { text: body.to_string(), file_lines: total, first_line_bytes }, first, None, room, shown)
}
