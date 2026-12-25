//! The picker on the terminal: raw mode on `/dev/tty`, the alternate
//! screen, keys in, frames out. Matching rows for search hits are read by
//! reader threads, each with its own index connection, in list order, so
//! the list redraws while they come and the rows on screen come first.

use std::collections::{HashMap, VecDeque};
use std::fs::{File, OpenOptions};
use std::io::Write;
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

use crossterm::event::{self, Event, KeyCode, KeyEvent, KeyEventKind, KeyModifiers};
use crossterm::terminal;
use rusqlite::InterruptHandle;

use crate::index;
use crate::picker::{
    Choice, HitLine, Key, Line, Outcome, PREFETCHED, Picker, RowsJob, Scores, Style, clip_line, scores_by_index,
};
use crate::settings::Theme;

/// What the row reader sends back.
enum Found {
    Hit { generation: u64, expression: String, path: String, hit: HitLine },
    Done(u64),
}

/// The job the readers share: the paths still to read, in list order.
struct Queue {
    generation: u64,
    expression: String,
    paths: VecDeque<String>,
    busy: usize,
}

struct Reader {
    queue: Arc<(Mutex<Queue>, Condvar)>,
    found: Receiver<Found>,
    interrupts: Vec<InterruptHandle>,
}

impl Reader {
    const THREADS: usize = 4;

    fn start(home: PathBuf) -> Result<Reader, String> {
        let queue = Arc::new((
            Mutex::new(Queue { generation: 0, expression: String::new(), paths: VecDeque::new(), busy: 0 }),
            Condvar::new(),
        ));
        let (outbox, found) = mpsc::channel::<Found>();
        let mut interrupts = Vec::new();
        for _ in 0..Self::THREADS {
            let connection = index::open(&home)?;
            interrupts.push(connection.get_interrupt_handle());
            let (queue, outbox) = (Arc::clone(&queue), outbox.clone());
            std::thread::spawn(move || read_rows(&connection, &queue, &outbox));
        }
        Ok(Reader { queue, found, interrupts })
    }

    /// Read `job` in place of what is being read.
    fn submit(&self, job: RowsJob) {
        let (lock, ready) = &*self.queue;
        let mut queue = lock.lock().unwrap();
        queue.generation = job.generation;
        queue.expression = job.expression;
        queue.paths = job.paths.into();
        for interrupt in &self.interrupts {
            interrupt.interrupt();
        }
        ready.notify_all();
    }
}

/// One reader: take the next path of the job, read its matching row, send
/// it; the reader that ends a job's last read says the job is done.
fn read_rows(connection: &rusqlite::Connection, queue: &(Mutex<Queue>, Condvar), outbox: &Sender<Found>) {
    let (lock, ready) = queue;
    loop {
        let (generation, expression, path) = {
            let mut queue = lock.lock().unwrap();
            while queue.paths.is_empty() {
                queue = ready.wait(queue).unwrap();
            }
            queue.busy += 1;
            (queue.generation, queue.expression.clone(), queue.paths.pop_front().unwrap())
        };
        let hit = index::matching_line(connection, &expression, &path).ok().flatten();
        if let Some(hit) = hit
            && outbox.send(Found::Hit { generation, expression, path, hit: HitLine::of(hit) }).is_err()
        {
            return;
        }
        let mut queue = lock.lock().unwrap();
        queue.busy -= 1;
        if queue.paths.is_empty() && queue.busy == 0 && queue.generation == generation {
            let _ = outbox.send(Found::Done(generation));
        }
    }
}

/// Raw mode and the alternate screen for as long as it lives.
struct Terminal {
    tty: File,
}

impl Terminal {
    fn enter() -> Result<Terminal, String> {
        let tty =
            OpenOptions::new().read(true).write(true).open("/dev/tty").map_err(|e| format!("no terminal: {e}"))?;
        terminal::enable_raw_mode().map_err(|e| format!("cannot set raw mode: {e}"))?;
        end_with(tty.try_clone().map_err(|e| format!("no terminal: {e}"))?);
        let mut term = Terminal { tty };
        term.write(b"\x1b[?1049h\x1b[?25l\x1b[2J");
        Ok(term)
    }

    fn write(&mut self, bytes: &[u8]) {
        let _ = self.tty.write_all(bytes);
        let _ = self.tty.flush();
    }
}

/// Ends the program when `tty` closes: crossterm's read then finds the end of
/// the input over and over and does not return.
fn end_with(tty: File) {
    std::thread::spawn(move || {
        let mut closed = libc::pollfd { fd: tty.as_raw_fd(), events: 0, revents: 0 };
        while unsafe { libc::poll(&mut closed, 1, -1) } < 1 {}
        std::process::exit(1);
    });
}

impl Drop for Terminal {
    fn drop(&mut self) {
        self.write(b"\x1b[0m\x1b[?25h\x1b[?1049l");
        let _ = terminal::disable_raw_mode();
    }
}

fn key_of(event: KeyEvent) -> Option<Key> {
    if event.kind != KeyEventKind::Press {
        return None;
    }
    let control = event.modifiers.contains(KeyModifiers::CONTROL);
    Some(match event.code {
        KeyCode::Char('c') if control => Key::CtrlC,
        KeyCode::Char('d') if control => Key::CtrlD,
        KeyCode::Char('u') if control => Key::CtrlU,
        KeyCode::Char('w') if control => Key::CtrlW,
        KeyCode::Char('h') if control => Key::Backspace,
        KeyCode::Char('j') | KeyCode::Char('m') if control => Key::Enter,
        KeyCode::Char(c) if !control && !event.modifiers.contains(KeyModifiers::ALT) => Key::Char(c),
        KeyCode::Enter => Key::Enter,
        KeyCode::Esc => Key::Escape,
        KeyCode::Backspace => Key::Backspace,
        KeyCode::Up => Key::Up,
        KeyCode::Down => Key::Down,
        KeyCode::PageUp => Key::PageUp,
        KeyCode::PageDown => Key::PageDown,
        KeyCode::Home => Key::Home,
        KeyCode::End => Key::End,
        _ => return None,
    })
}

fn rgb(hex: &str) -> Option<(u8, u8, u8)> {
    let hex = hex.strip_prefix('#')?;
    if hex.len() != 6 {
        return None;
    }
    let part = |i: usize| u8::from_str_radix(&hex[i..i + 2], 16).ok();
    Some((part(0)?, part(2)?, part(4)?))
}

/// The SGR parameters of each style, from the theme.
struct Palette {
    codes: Vec<(Style, String)>,
}

impl Palette {
    fn new(theme: &Theme) -> Palette {
        let fg = |hex: &str| rgb(hex).map(|(r, g, b)| format!(";38;2;{r};{g};{b}")).unwrap_or_default();
        let codes = vec![
            (Style::Plain, String::new()),
            (Style::Title, format!("{};1", fg(&theme.accent))),
            (Style::Keys, fg(&theme.ok)),
            (Style::Query, ";1".into()),
            (Style::Parse, fg(&theme.dim)),
            (Style::Columns, fg(&theme.dim)),
            (Style::Group, format!("{};1", fg(&theme.accent))),
            (Style::Selected, ";7".into()),
            (Style::Hit, fg(&theme.dim)),
            (Style::Match, format!("{};1", fg(&theme.warn))),
            (Style::Preview, fg(&theme.dim)),
            (Style::Label, fg(&theme.dim)),
        ];
        Palette { codes }
    }

    fn sgr(&self, style: Style) -> &str {
        self.codes.iter().find(|(s, _)| *s == style).map_or("", |(_, c)| c.as_str())
    }
}

/// One frame, every row rewritten in place, as one synchronized update.
fn paint(lines: &[Line], columns: usize, rows: usize, palette: &Palette) -> Vec<u8> {
    let mut out = String::with_capacity(rows * (columns + 16));
    out.push_str("\x1b[?2026h");
    for row in 0..rows {
        out.push_str(&format!("\x1b[{};1H\x1b[0m", row + 1));
        if let Some(line) = lines.get(row) {
            for (style, text) in clip_line(line, columns) {
                let code = palette.sgr(style);
                if code.is_empty() {
                    out.push_str(&text);
                } else {
                    out.push_str(&format!("\x1b[0{code}m{text}\x1b[0m"));
                }
            }
        }
        out.push_str("\x1b[K");
    }
    out.push_str("\x1b[?2026l");
    out.into_bytes()
}

/// Ends when js has brought the index up to date: it closes its end of the
/// pipe on stdin then.
fn caught_up() -> Receiver<()> {
    let (outbox, inbox) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = std::io::copy(&mut std::io::stdin(), &mut std::io::sink());
        let _ = outbox.send(());
    });
    inbox
}

/// Run the picker until a choice or a close. The choice comes back as the
/// JSON line js reads. While js is `catching_up` it lists and searches what
/// the index has, and reads all of it again at the end.
pub fn run(
    mut picker: Picker,
    mut connection: rusqlite::Connection,
    home: PathBuf,
    sessions_root: &str,
    theme: &Theme,
    catching_up: bool,
) -> Result<serde_json::Value, String> {
    let mut catching_up = catching_up.then(caught_up);
    let mut touched = false;
    let palette = Palette::new(theme);
    let mut term = Terminal::enter()?;
    let mut top = 0usize;
    let mut dirty = true;
    // Started once the first frame is up and the index is up to date.
    let mut reader: Option<Reader> = None;
    let mut prefetch: Option<Receiver<(String, Scores)>> = None;
    loop {
        if let Some(reader) = &reader {
            if let Some(job) = picker.job.take() {
                reader.submit(job);
            }
            while let Ok(found) = reader.found.try_recv() {
                match found {
                    Found::Hit { generation, expression, path, hit } => {
                        picker.add_hit(generation, &expression, path, hit)
                    }
                    Found::Done(generation) => picker.rows_done(generation),
                }
                dirty = true;
            }
        }
        if catching_up.as_ref().is_some_and(|caught_up| caught_up.try_recv().is_ok()) {
            catching_up = None;
            // Opened anew: js replaces the file when it finds it damaged.
            connection = index::open(&home)?;
            let sessions = index::sessions(&connection, &picker.root, sessions_root)?;
            let keep = if touched { picker.keep() } else { None };
            picker.read_again(sessions, &connection, keep);
            dirty = true;
        }
        if dirty {
            let (columns, rows) = terminal::size().map(|(c, r)| (c as usize, r as usize)).unwrap_or((80, 24));
            let (lines, new_top) = picker.frame(rows, top);
            top = new_top;
            term.write(&paint(&lines, columns, rows, &palette));
            dirty = false;
        }
        if reader.is_none() && catching_up.is_none() {
            reader = Some(Reader::start(home.clone())?);
            prefetch = (!picker.one_chat).then(|| start_prefetch(&home, &picker.root, Arc::clone(&picker.by_path)));
            continue;
        }
        let waiting = catching_up.is_some() || !picker.pending.is_empty();
        let wait = if waiting { Duration::from_millis(15) } else { Duration::from_secs(3600) };
        let wait = picker.closing_for().map_or(wait, |left| wait.min(left));
        if !event::poll(wait).map_err(|e| e.to_string())? {
            dirty = picker.stop_closing();
            continue;
        }
        match event::read().map_err(|e| e.to_string())? {
            Event::Key(key) => {
                let Some(key) = key_of(key) else { continue };
                if let Some(prefetched) = &prefetch {
                    while let Ok((expression, scores)) = prefetched.try_recv() {
                        picker.add_prefetched(expression, scores);
                    }
                }
                touched = true;
                let before = picker.screen;
                match picker.press(&connection, key) {
                    Outcome::Open => {}
                    Outcome::Closed => return Ok(serde_json::json!({"action": "cancel"})),
                    Outcome::Chosen(choice) => return Ok(choice_value(&picker, &choice)),
                }
                if picker.screen != before {
                    top = 0;
                }
                dirty = true;
            }
            Event::Resize(_, _) => dirty = true,
            _ => {}
        }
    }
}

fn choice_value(picker: &Picker, choice: &Choice) -> serde_json::Value {
    picker.choice_json(choice)
}

/// Threads that each search a share of the one-character prefixes
/// (`PREFETCHED`) on a connection of their own and send back the scores.
fn start_prefetch(home: &Path, root: &str, by_path: Arc<HashMap<String, usize>>) -> Receiver<(String, Scores)> {
    const THREADS: usize = 4;
    let (outbox, inbox) = mpsc::channel();
    let letters: Vec<char> = PREFETCHED.chars().collect();
    for share in 0..THREADS {
        let (outbox, home, root, by_path) =
            (outbox.clone(), home.to_path_buf(), root.to_string(), Arc::clone(&by_path));
        let mine: Vec<char> = letters.iter().skip(share).step_by(THREADS).copied().collect();
        std::thread::spawn(move || {
            let Ok(connection) = index::open(&home) else { return };
            for letter in mine {
                let expression = format!("\"{letter}\"*");
                let Ok(found) = index::search(&connection, &expression, &root) else { continue };
                if outbox.send((expression, scores_by_index(&by_path, by_path.len(), &found))).is_err() {
                    return;
                }
            }
        });
    }
    inbox
}
