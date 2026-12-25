//! Pi 1.11.0's rules for `read`, `write` and `edit`, as a library js loads (`js/toolkit/pi_text.py`): where a path
//! leads, which lines a read shows and what it says of the rest, what an edit makes of a file, and the words of every
//! error. js opens, checks and saves the files. Pi's licence is in LICENSE-PI.
//!
//! Each function fills an `Answer`, whose text goes back to `js_files_free`.

mod edit;
mod errno;
mod image;
mod paths;
mod read;

use std::panic::{AssertUnwindSafe, catch_unwind};

/// What `Answer::kind` says.
const DONE: u32 = 0;
/// The text says what is wrong, in Pi's words.
const FAILED: u32 = 1;
/// The file is an image; the text is its type.
const IMAGE: u32 = 2;
/// The file is not text: it has a NUL byte near its start, or is to be edited and is not UTF-8.
const NOT_TEXT: u32 = 3;

#[repr(C)]
pub struct Answer {
    data: *mut u8,
    size: usize,
    /// Of a page of a file, the bytes of the text that are the file's; what follows them says how to go on.
    body: usize,
    /// The number of the page's first line, and how many lines the file has.
    first: f64,
    total: f64,
    kind: u32,
}

impl Answer {
    fn new(kind: u32, text: impl Into<Vec<u8>>) -> Self {
        let text = text.into().into_boxed_slice();
        let size = text.len();
        Answer { data: Box::into_raw(text).cast(), size, body: 0, first: 0.0, total: 0.0, kind }
    }

    fn page(page: read::Page) -> Self {
        Answer { body: page.body, first: page.first, total: page.total, ..Answer::new(DONE, page.text) }
    }

    fn of(result: Result<String, String>) -> Self {
        result.map_or_else(|why| Answer::new(FAILED, why), |text| Answer::new(DONE, text))
    }
}

/// Bytes js lends for one call.
///
/// # Safety
/// `data` is null, or points at `size` bytes that stay as they are during the call.
unsafe fn lent<'a>(data: *const u8, size: usize) -> &'a [u8] {
    if data.is_null() { &[] } else { unsafe { std::slice::from_raw_parts(data, size) } }
}

/// The same for text, which js encodes as UTF-8.
///
/// # Safety
/// As `lent`.
unsafe fn lent_text<'a>(data: *const u8, size: usize) -> &'a str {
    std::str::from_utf8(unsafe { lent(data, size) }).unwrap_or_default()
}

/// Gives `answer` what `work` makes. A panic is a failed call, not the end of js.
///
/// # Safety
/// `answer` points at room for an `Answer`.
unsafe fn give(answer: *mut Answer, work: impl FnOnce() -> Answer) {
    let made = catch_unwind(AssertUnwindSafe(work));
    unsafe { answer.write(made.unwrap_or_else(|_| Answer::new(FAILED, "js-files failed on this call"))) };
}

/// The places `path` may lead from the folder `cwd`, in the order Pi tries them: a spelling, the absolute path it
/// means, the next spelling and so on, with NUL between.
///
/// # Safety
/// As `lent` and `give`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn js_files_places(
    cwd: *const u8,
    cwd_size: usize,
    path: *const u8,
    path_size: usize,
    answer: *mut Answer,
) {
    let (cwd, path) = unsafe { (lent_text(cwd, cwd_size), lent_text(path, path_size)) };
    unsafe { give(answer, || Answer::of(paths::places(path, cwd).map(|found| found.join("\0")))) }
}

/// A page of a file, held as `data` or, when that is null, open as `fd`: `limit` lines from line `offset`, each NaN
/// when the call has none, and at most `bytes` bytes and `lines` lines of them. `shown` is the path as the page spells it.
///
/// # Safety
/// As `lent` and `give`; `fd` is open for reading when `data` is null.
#[unsafe(no_mangle)]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn js_files_read(
    data: *const u8,
    size: usize,
    fd: i32,
    offset: f64,
    limit: f64,
    bytes: usize,
    lines: usize,
    shown: *const u8,
    shown_size: usize,
    answer: *mut Answer,
) {
    let source = if data.is_null() { read::Source::Open(fd) } else { read::Source::Held(unsafe { lent(data, size) }) };
    let shown = unsafe { lent_text(shown, shown_size) };
    let given = |number: f64| (!number.is_nan()).then_some(number);
    let work = || match read::read(source, given(offset), given(limit), read::Room { bytes, lines }, shown) {
        Ok(read::Found::Page(page)) => Answer::page(page),
        Ok(read::Found::Image(kind)) => Answer::new(IMAGE, kind),
        Ok(read::Found::Binary) => Answer::new(NOT_TEXT, ""),
        Err(why) => Answer::new(FAILED, why),
    };
    unsafe { give(answer, work) }
}

/// As much of a page as fits in `most` bytes, for a result that gets less room than a whole one. `body`, `first` and
/// `total` are the page's.
///
/// # Safety
/// As `lent` and `give`.
#[unsafe(no_mangle)]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn js_files_shorten(
    body: *const u8,
    size: usize,
    first: f64,
    total: f64,
    most: usize,
    shown: *const u8,
    shown_size: usize,
    answer: *mut Answer,
) {
    let (body, shown) = unsafe { (lent_text(body, size), lent_text(shown, shown_size)) };
    unsafe { give(answer, || Answer::page(read::shorten(body, first, total, most, shown))) }
}

/// The file `data` with `count` edits made, whose old texts may match in plain characters when `fuzzy`. `texts` and
/// `sizes` hold each edit's old text and then its new one.
///
/// # Safety
/// As `lent` and `give`; `texts` and `sizes` have twice `count` entries.
#[unsafe(no_mangle)]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn js_files_edit(
    data: *const u8,
    size: usize,
    shown: *const u8,
    shown_size: usize,
    texts: *const *const u8,
    sizes: *const usize,
    count: usize,
    fuzzy: bool,
    answer: *mut Answer,
) {
    let (data, shown) = unsafe { (lent(data, size), lent_text(shown, shown_size)) };
    let part = |at: usize| unsafe { lent_text(*texts.add(at), *sizes.add(at)) };
    let edits: Vec<edit::Edit> = (0..count).map(|at| edit::Edit { old: part(at * 2), new: part(at * 2 + 1) }).collect();
    let work = || match std::str::from_utf8(data) {
        Ok(text) => Answer::of(edit::edited(text, &edits, fuzzy, shown)),
        Err(_) => Answer::new(NOT_TEXT, ""),
    };
    unsafe { give(answer, work) }
}

/// What Node says when the system call `call` fails with the error `number`, on `path` unless that is empty.
///
/// # Safety
/// As `lent` and `give`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn js_files_fault(
    number: i32,
    call: *const u8,
    call_size: usize,
    path: *const u8,
    path_size: usize,
    answer: *mut Answer,
) {
    let (call, path) = unsafe { (lent_text(call, call_size), lent_text(path, path_size)) };
    unsafe { give(answer, || Answer::new(DONE, errno::fault(number, call, path))) }
}

/// Takes back an answer's text.
///
/// # Safety
/// `data` and `size` are an `Answer`'s, given back once.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn js_files_free(data: *mut u8, size: usize) {
    drop(unsafe { Box::from_raw(std::ptr::slice_from_raw_parts_mut(data, size)) });
}
