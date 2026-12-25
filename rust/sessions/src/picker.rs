//! The picker's state and keys, apart from the terminal: `press` takes one
//! key and returns what it chose, `frame` lays out the screen as lines.

use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::Arc;
use std::time::{Duration, Instant};

use rusqlite::Connection;

use crate::index::{self, Hit};
use crate::query::{self, Query};
use crate::session::{Kind, Row, Session, display_name};
use crate::settings::{Settings, Sort};
use crate::text::{self, clock_text, excerpt, fit, length_text, ljust, point_label, rjust, when_text};

/// Search hits whose matching row is looked up; the rest show without one.
pub const HIT_LINES: usize = 300;
/// Search expressions whose scores and matching rows the picker keeps.
const EXPRESSIONS_KEPT: usize = 16;
const PAGE: i64 = 10;
const WHEN: usize = 12;
const MODE: usize = 4;
const AGENT: usize = 16;
const DIR: usize = 28;
const TURNS: usize = 5;
const LENGTH: usize = 6;
const SPEAKER: usize = 10;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Screen {
    List,
    Search,
    Messages,
    Info,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum View {
    Flat,
    Dir,
    Agent,
}

impl View {
    fn name(self) -> &'static str {
        match self {
            View::Flat => "flat",
            View::Dir => "by dir",
            View::Agent => "by agent",
        }
    }

    fn next(self) -> View {
        match self {
            View::Flat => View::Dir,
            View::Dir => View::Agent,
            View::Agent => View::Flat,
        }
    }
}

/// A key as the picker reads it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Key {
    Char(char),
    Up,
    Down,
    PageUp,
    PageDown,
    Home,
    End,
    Enter,
    Escape,
    Backspace,
    CtrlC,
    CtrlD,
    CtrlU,
    CtrlW,
}

/// What the operator picked.
#[derive(Debug, Clone, PartialEq)]
pub enum Choice {
    Resume(usize),
    Branch { session: usize, number: i64, id: Option<String> },
}

pub enum Outcome {
    Open,
    Closed,
    Chosen(Choice),
}

/// A style class of a span of text.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Style {
    Plain,
    Title,
    Keys,
    Query,
    Parse,
    Columns,
    Group,
    Selected,
    Hit,
    Match,
    Preview,
    Label,
}

pub type Line = Vec<(Style, String)>;

#[derive(Debug, Clone)]
enum Item {
    Group(String),
    Session(usize),
}

/// What a search hit shows under its session.
#[derive(Debug, Clone)]
pub struct HitLine {
    number: Option<i64>,
    who: String,
    text: String,
    spans: Vec<(usize, usize)>,
}

impl HitLine {
    pub fn of(hit: Hit) -> HitLine {
        let (text, spans) =
            if hit.line.is_empty() { (String::new(), Vec::new()) } else { excerpt(&hit.line, &hit.spans, 30, 160) };
        HitLine { number: hit.number, who: hit.who, text, spans }
    }
}

/// A request for the matching rows of the listed hits.
pub struct RowsJob {
    pub generation: u64,
    pub expression: String,
    pub paths: Vec<String>,
}

pub struct Picker {
    pub sessions: Vec<Session>,
    pub settings: Settings,
    pub cwd: String,
    pub home: String,
    /// The resolved sessions directory, the root of the index's paths.
    pub root: String,
    pub now: f64,
    pub screen: Screen,
    view: View,
    show_all: bool,
    pub query_text: String,
    query: Query,
    /// The order the operator chose, and whether words rank by match.
    sort: Sort,
    by_match: bool,
    items: Vec<Item>,
    pub cursor: usize,
    /// Expression -> scores, the matching rows read so far, kept for the
    /// last expressions typed.
    found: VecDeque<Found>,
    /// Scores of the one-character searches, run ahead of time.
    prefetched: HashMap<String, Scores>,
    /// Session path -> its index in `sessions`.
    pub by_path: Arc<HashMap<String, usize>>,
    expression: Option<String>,
    hit_paths: HashSet<String>,
    pub pending: HashSet<String>,
    pub generation: u64,
    pub job: Option<RowsJob>,
    rows: Vec<Row>,
    message_cursor: usize,
    message_positions: HashMap<String, usize>,
    /// It shows one chat's messages and nothing else (`open_chat`).
    pub one_chat: bool,
    /// The ^C or ^D whose second press closes the picker, and when it came.
    closing: Option<(&'static str, Instant)>,
}

/// A search expression, its scores, and the matching rows read so far.
type Found = (String, Scores, HashMap<String, HitLine>);

/// BM25 scores by session index (lower ranks higher); NaN for a session
/// the search did not find.
pub type Scores = Vec<f64>;

/// The one-character searches the picker runs ahead of time, most used
/// first: BM25 over every session holding a word with that first letter
/// costs more than a keystroke may take.
pub const PREFETCHED: &str = "etaoinsrhldcumfpgwybvkxjqz0123456789";

/// The expression a search is kept under: one term is lowercased, as FTS5
/// matches it.
pub fn search_key(expression: &str) -> String {
    if expression.contains(" AND ") { expression.to_string() } else { expression.to_lowercase() }
}

/// Scores by session index from scores by path; NaN where none.
pub fn scores_by_index(by_path: &HashMap<String, usize>, sessions: usize, found: &HashMap<String, f64>) -> Scores {
    let mut scores = vec![f64::NAN; sessions];
    for (path, score) in found {
        if let Some(&at) = by_path.get(path) {
            scores[at] = *score;
        }
    }
    scores
}

fn plural(n: i64, word: &str) -> String {
    if n == 1 { format!("{n} {word}") } else { format!("{n} {word}s") }
}

pub fn short_dir(path: Option<&str>, home: &str) -> String {
    let Some(path) = path else { return "-".into() };
    let home = home.trim_end_matches('/');
    if !home.is_empty() && (path == home || path.starts_with(&format!("{home}/"))) {
        format!("~{}", &path[home.len()..])
    } else {
        path.to_string()
    }
}

impl Picker {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        sessions: Vec<Session>,
        settings: Settings,
        cwd: &str,
        home: &str,
        root: &str,
        now: f64,
        query_text: &str,
        connection: &Connection,
    ) -> Picker {
        let cwd = match cwd.trim_end_matches('/') {
            "" => "/".to_string(),
            c => c.to_string(),
        };
        let sort = settings.sort;
        let by_path = Arc::new(sessions.iter().enumerate().map(|(i, s)| (s.path.clone(), i)).collect());
        let mut picker = Picker {
            by_path,
            sessions,
            settings,
            cwd,
            home: home.to_string(),
            root: root.to_string(),
            now,
            screen: Screen::List,
            view: View::Flat,
            show_all: false,
            query_text: query_text.to_string(),
            query: Query::default(),
            sort,
            by_match: true,
            items: Vec::new(),
            cursor: 0,
            found: VecDeque::new(),
            prefetched: HashMap::new(),
            expression: None,
            hit_paths: HashSet::new(),
            pending: HashSet::new(),
            generation: 0,
            job: None,
            rows: Vec::new(),
            message_cursor: 0,
            message_positions: HashMap::new(),
            one_chat: false,
            closing: None,
        };
        picker.refresh(connection, None);
        picker
    }

    /// List `sessions`, read from the index again, in place of the ones listed.
    pub fn read_again(&mut self, sessions: Vec<Session>, connection: &Connection, keep: Option<String>) {
        self.by_path = Arc::new(sessions.iter().enumerate().map(|(i, s)| (s.path.clone(), i)).collect());
        self.sessions = sessions;
        self.found.clear();
        self.prefetched.clear();
        self.refresh(connection, keep);
        if self.screen == Screen::Messages
            && let Some(i) = self.current()
        {
            self.rows = index::rows(connection, &self.sessions[i].path);
            self.message_cursor = self.message_cursor.min(self.rows.len().saturating_sub(1));
        }
    }

    /// The order the list is in now.
    pub fn order(&self) -> Sort {
        if self.query.ranked() && self.by_match { Sort::Match } else { self.sort }
    }

    /// Scores by session index from scores by path; NaN where none.
    fn scores_of(&self, found: &HashMap<String, f64>) -> Scores {
        scores_by_index(&self.by_path, self.sessions.len(), found)
    }

    /// The scores of a search run ahead of time (`PREFETCHED`).
    pub fn add_prefetched(&mut self, expression: String, scores: Scores) {
        self.prefetched.insert(expression, scores);
    }

    /// The `found` entry of `expression`'s scores, searched for now when they
    /// are neither kept nor prefetched.
    fn scores_for(&mut self, connection: &Connection, expression: &str) -> usize {
        if let Some(at) = self.found.iter().position(|(e, _, _)| e == expression) {
            let entry = self.found.remove(at).unwrap();
            self.found.push_back(entry);
        } else {
            let scores = match self.prefetched.get(expression) {
                Some(scores) => scores.clone(),
                None => self.scores_of(&index::search(connection, expression, &self.root).unwrap_or_default()),
            };
            self.found.push_back((expression.to_string(), scores, HashMap::new()));
            while self.found.len() > EXPRESSIONS_KEPT {
                self.found.pop_front();
            }
        }
        self.found.len() - 1
    }

    /// Rebuild the list from the query, the view, the sort and `a`. The
    /// cursor stays on the session `keep` names when it is still listed.
    pub fn refresh(&mut self, connection: &Connection, keep: Option<String>) {
        let was_ranked = self.query.ranked();
        self.query = query::parse(&self.query_text, self.now, &self.home, &self.cwd);
        if self.query.ranked() && !was_ranked {
            self.by_match = true;
        }
        let expression = query::fts_expression(&self.query).map(|e| search_key(&e));
        let found = expression.as_deref().map(|e| self.scores_for(connection, e));
        let scores = found.map(|at| self.found[at].1.as_slice());
        let chosen = query::select(&self.sessions, &self.query, self.show_all, &self.settings, scores, self.order());
        self.items = self.build_items(&chosen);
        self.hit_paths.clear();
        self.pending.clear();
        self.generation += 1;
        self.job = None;
        if let (Some(at), Some(expression)) = (found, expression.as_ref()) {
            self.hit_paths = chosen.iter().take(HIT_LINES).map(|&i| self.sessions[i].path.clone()).collect();
            let hits = &self.found[at].2;
            let wanted: Vec<String> = chosen
                .iter()
                .take(HIT_LINES)
                .map(|&i| self.sessions[i].path.clone())
                .filter(|p| !hits.contains_key(p))
                .collect();
            self.pending = wanted.iter().cloned().collect();
            if !wanted.is_empty() {
                self.job = Some(RowsJob { generation: self.generation, expression: expression.clone(), paths: wanted });
            }
        }
        self.expression = expression;
        let selectable = self.selectable();
        self.cursor = selectable.first().copied().unwrap_or(0);
        if let Some(keep) = keep
            && let Some(at) = selectable.iter().find(|&&i| self.session_at(i).is_some_and(|s| s.path == keep))
        {
            self.cursor = *at;
        }
    }

    /// A matching row the reader found for the job `generation`.
    pub fn add_hit(&mut self, generation: u64, expression: &str, path: String, hit: HitLine) {
        if let Some(entry) = self.found.iter_mut().find(|(e, _, _)| e == expression) {
            entry.2.insert(path.clone(), hit);
        }
        if generation == self.generation {
            self.pending.remove(&path);
        }
    }

    /// The reader finished (or gave up on) the job `generation`.
    pub fn rows_done(&mut self, generation: u64) {
        if generation == self.generation {
            self.pending.clear();
        }
    }

    fn hits(&self) -> Option<&HashMap<String, HitLine>> {
        let expression = self.expression.as_ref()?;
        self.found.iter().find(|(e, _, _)| e == expression).map(|(_, _, h)| h)
    }

    fn build_items(&self, chosen: &[usize]) -> Vec<Item> {
        if self.view == View::Flat {
            return chosen.iter().map(|&i| Item::Session(i)).collect();
        }
        let mut order: Vec<String> = Vec::new();
        let mut groups: HashMap<String, Vec<usize>> = HashMap::new();
        for &i in chosen {
            let s = &self.sessions[i];
            let key = match self.view {
                View::Dir => short_dir(s.cwd.as_deref(), &self.home),
                _ => s.agent.clone().unwrap_or_else(|| "-".into()),
            };
            if !groups.contains_key(&key) {
                order.push(key.clone());
            }
            groups.entry(key).or_default().push(i);
        }
        let mut items = Vec::new();
        for key in order {
            items.push(Item::Group(format!("[{key}]")));
            items.extend(groups[&key].iter().map(|&i| Item::Session(i)));
        }
        items
    }

    fn session_at(&self, item: usize) -> Option<&Session> {
        match self.items.get(item) {
            Some(Item::Session(i)) => Some(&self.sessions[*i]),
            _ => None,
        }
    }

    fn selectable(&self) -> Vec<usize> {
        (0..self.items.len()).filter(|&i| matches!(self.items[i], Item::Session(_))).collect()
    }

    /// The highlighted session's index in `sessions`.
    pub fn current(&self) -> Option<usize> {
        match self.items.get(self.cursor) {
            Some(Item::Session(i)) => Some(*i),
            _ => None,
        }
    }

    /// The listed sessions, as indexes into `sessions`.
    pub fn shown(&self) -> Vec<usize> {
        self.items.iter().filter_map(|i| if let Item::Session(s) = i { Some(*s) } else { None }).collect()
    }

    /// The path of the highlighted session.
    pub fn keep(&self) -> Option<String> {
        self.current().map(|i| self.sessions[i].path.clone())
    }

    fn move_by(&mut self, delta: i64) {
        let selectable = self.selectable();
        if selectable.is_empty() {
            return;
        }
        let position = selectable.iter().position(|&i| i == self.cursor).unwrap_or(0) as i64;
        let target = (position + delta).clamp(0, selectable.len() as i64 - 1);
        self.cursor = selectable[target as usize];
    }

    fn jump(&mut self, last: bool) {
        let selectable = self.selectable();
        if let Some(&at) = if last { selectable.last() } else { selectable.first() } {
            self.cursor = at;
        }
    }

    fn open_messages(&mut self, connection: &Connection, session: usize) {
        let path = self.sessions[session].path.clone();
        self.rows = index::rows(connection, &path);
        let last = self.rows.len().saturating_sub(1);
        self.message_cursor = self.message_positions.get(&path).copied().unwrap_or(last).min(last);
        self.screen = Screen::Messages;
    }

    /// Show only the messages numbered in `numbers` of the one session listed,
    /// and after them where the chat is now, with the cursor on it.
    pub fn open_chat(&mut self, connection: &Connection, numbers: &HashSet<i64>) {
        self.one_chat = true;
        self.show_all = true;
        self.refresh(connection, None);
        self.screen = Screen::Messages;
        self.rows = index::rows(connection, &self.sessions[0].path);
        self.rows.retain(|row| numbers.contains(&row.number));
        self.message_cursor = self.rows.len();
        self.rows.push(Row { number: 0, ts: None, who: String::new(), heading: "(current)".into(), id: None });
    }

    /// How long the hint of a first ^C still stands.
    pub fn closing_for(&self) -> Option<Duration> {
        self.closing.map(|(_, since)| self.settings.second_press.saturating_sub(since.elapsed()))
    }

    /// Take the hint off once its time is over: whether it did.
    pub fn stop_closing(&mut self) -> bool {
        self.closing_for().is_some_and(|left| left.is_zero()) && self.closing.take().is_some()
    }

    fn back(&mut self) {
        if self.screen == Screen::Messages
            && let Some(i) = self.current()
        {
            self.message_positions.insert(self.sessions[i].path.clone(), self.message_cursor);
        }
        self.screen = Screen::List;
    }

    fn movement(key: &Key, vi: bool) -> Option<i64> {
        match key {
            Key::Up => Some(-1),
            Key::Down => Some(1),
            Key::PageUp => Some(-PAGE),
            Key::PageDown => Some(PAGE),
            Key::Char('k') if vi => Some(-1),
            Key::Char('j') if vi => Some(1),
            _ => None,
        }
    }

    /// Apply one key.
    pub fn press(&mut self, connection: &Connection, key: Key) -> Outcome {
        if let Some(name) = match key {
            Key::CtrlC => Some("Ctrl-C"),
            Key::CtrlD => Some("Ctrl-D"),
            _ => None,
        } {
            if self.closing_for().is_some_and(|left| !left.is_zero()) {
                return Outcome::Closed;
            }
            self.closing = Some((name, Instant::now()));
            return Outcome::Open;
        }
        match self.screen {
            Screen::List => self.list_key(connection, key),
            Screen::Search => {
                self.search_key(connection, key);
                Outcome::Open
            }
            Screen::Messages => self.messages_key(key),
            Screen::Info => match key {
                Key::Enter => self.current().map_or(Outcome::Open, |i| Outcome::Chosen(Choice::Resume(i))),
                Key::Escape | Key::Char('q') | Key::Char('i') => {
                    self.back();
                    Outcome::Open
                }
                _ => Outcome::Open,
            },
        }
    }

    fn list_key(&mut self, connection: &Connection, key: Key) -> Outcome {
        if let Some(delta) = Self::movement(&key, true) {
            self.move_by(delta);
            return Outcome::Open;
        }
        let session = self.current();
        match key {
            Key::Home | Key::Char('g') => self.jump(false),
            Key::End | Key::Char('G') => self.jump(true),
            Key::Enter => {
                return session.map_or(Outcome::Open, |i| Outcome::Chosen(Choice::Resume(i)));
            }
            Key::Char('v') => {
                self.view = self.view.next();
                let keep = self.keep();
                self.refresh(connection, keep);
            }
            Key::Char('s') => {
                if self.query.ranked() && self.by_match {
                    self.by_match = false;
                } else {
                    self.sort = self.sort.next();
                }
                let keep = self.keep();
                self.refresh(connection, keep);
            }
            Key::Char('/') => self.screen = Screen::Search,
            Key::Char('b') => {
                if let Some(i) = session {
                    self.open_messages(connection, i);
                }
            }
            Key::Char('i') => {
                if session.is_some() {
                    self.screen = Screen::Info;
                }
            }
            Key::Char('a') => {
                self.show_all = !self.show_all;
                let keep = self.keep();
                self.refresh(connection, keep);
            }
            Key::Escape => {
                if self.query_text.is_empty() {
                    return Outcome::Closed;
                }
                self.query_text.clear();
                let keep = self.keep();
                self.refresh(connection, keep);
            }
            Key::Char('q') => return Outcome::Closed,
            _ => {}
        }
        Outcome::Open
    }

    fn search_key(&mut self, connection: &Connection, key: Key) {
        if let Some(delta) = Self::movement(&key, false) {
            self.move_by(delta);
            return;
        }
        let before = self.query_text.clone();
        match key {
            Key::Enter => {
                self.screen = Screen::List;
                return;
            }
            Key::Escape => {
                self.query_text.clear();
                self.screen = Screen::List;
            }
            Key::Backspace => {
                self.query_text.pop();
            }
            Key::CtrlU => self.query_text.clear(),
            Key::CtrlW => {
                let trimmed = self.query_text.trim_end();
                let last = trimmed.rsplit(' ').next().unwrap_or("");
                self.query_text = trimmed[..trimmed.len() - last.len()].to_string();
            }
            Key::Char(c) if !c.is_control() => self.query_text.push(c),
            _ => {}
        }
        if self.query_text != before {
            self.refresh(connection, None);
        }
    }

    fn messages_key(&mut self, key: Key) -> Outcome {
        let last = self.rows.len().saturating_sub(1) as i64;
        if let Some(delta) = Self::movement(&key, true) {
            self.message_cursor = (self.message_cursor as i64 + delta).clamp(0, last) as usize;
            return Outcome::Open;
        }
        let session = self.current();
        match key {
            Key::Escape | Key::Char('q') if self.one_chat => return Outcome::Closed,
            Key::Char('r' | 'b') if self.one_chat => {}
            Key::Home | Key::Char('g') => self.message_cursor = 0,
            Key::End | Key::Char('G') => self.message_cursor = last as usize,
            Key::Enter => {
                if self.one_chat && self.message_cursor as i64 == last {
                    return Outcome::Closed;
                }
                if let (Some(i), Some(row)) = (session, self.rows.get(self.message_cursor)) {
                    return Outcome::Chosen(Choice::Branch { session: i, number: row.number, id: row.id.clone() });
                }
            }
            Key::Char('r') => {
                if let Some(i) = session {
                    return Outcome::Chosen(Choice::Resume(i));
                }
            }
            Key::Escape | Key::Char('q') | Key::Char('b') => self.back(),
            _ => {}
        }
        Outcome::Open
    }

    // -- the screen -------------------------------------------------------------

    fn kind_label(&self, s: &Session) -> String {
        let mut parts: Vec<String> = Vec::new();
        if let Some(name) = &s.name {
            parts.push(name.clone());
        }
        let kind = s.kind(&self.settings);
        if kind != Kind::Shown {
            parts.push(kind.name().to_string());
        }
        if s.branch_of.is_some() {
            parts.push(format!("⎇ {}", s.branch_point.map_or("-".into(), point_label)));
        }
        if parts.is_empty() { "-".into() } else { parts.join(" · ") }
    }

    /// The time a row shows: when it started under the start sort, else when
    /// it was last written to.
    fn row_time(&self, s: &Session) -> f64 {
        if self.order() == Sort::Started { s.when() } else { s.active() }
    }

    fn session_line(&self, s: &Session, marker: &str) -> String {
        format!(
            "{marker} {}  {}  {}  {} {}  {} {}",
            ljust(&when_text(Some(self.row_time(s)), self.now), WHEN),
            fit(s.mode.as_deref().unwrap_or("-"), MODE),
            fit(s.agent.as_deref().unwrap_or("-"), AGENT),
            fit(&short_dir(s.cwd.as_deref(), &self.home), DIR),
            rjust(&s.turns.to_string(), TURNS),
            ljust(&length_text(s.started, s.last), LENGTH),
            self.kind_label(s),
        )
    }

    fn header_line(&self) -> String {
        let when = if self.order() == Sort::Started { "started" } else { "last" };
        format!(
            "  {}  {}  {}  {} {}  {} name",
            ljust(when, WHEN),
            ljust("mode", MODE),
            ljust("agent", AGENT),
            ljust("dir", DIR),
            rjust("turns", TURNS),
            ljust("length", LENGTH)
        )
    }

    fn order_text(&self) -> &'static str {
        match self.order() {
            Sort::Match => "best match first",
            Sort::Last => "last used first",
            Sort::Started => "newest start first",
            Sort::Name => "by name",
            Sort::Turns => "most turns first",
        }
    }

    fn title(&self) -> Line {
        let current = self.current().map(|i| &self.sessions[i]);
        let (text, keys) = match (self.screen, current) {
            _ if self.one_chat => {
                (" REWIND  to before this message".into(), "enter=go back, its text in the input  esc=close")
            }
            (Screen::Messages, Some(s)) => (
                format!(
                    " MESSAGES  {} · {} · {} · {}",
                    when_text(Some(s.when()), self.now),
                    s.agent.as_deref().unwrap_or("-"),
                    short_dir(s.cwd.as_deref(), &self.home),
                    plural(s.turns, "turn")
                ),
                "enter=branch here  r=resume at end  esc=back",
            ),
            (Screen::Info, Some(s)) => (
                format!(
                    " INFO  {} · {} · {}",
                    when_text(Some(s.when()), self.now),
                    s.agent.as_deref().unwrap_or("-"),
                    short_dir(s.cwd.as_deref(), &self.home)
                ),
                "enter=resume  esc=back",
            ),
            _ => (
                format!(
                    " SESSIONS  {} · {} · {} · {}",
                    self.shown().len(),
                    self.view.name(),
                    self.order_text(),
                    if self.show_all { "all dirs · every kind" } else { "all dirs" }
                ),
                if self.screen == Screen::Search {
                    "enter=keep  esc=clear"
                } else {
                    "v=view  s=sort  /=search  b=messages  i=info  a=all  esc=close"
                },
            ),
        };
        let keys = self.closing.map_or(keys.into(), |(name, _)| format!("{name} again to close"));
        vec![(Style::Title, text), (Style::Plain, "    ".into()), (Style::Keys, keys)]
    }

    fn subtitle(&self) -> Vec<Line> {
        if !matches!(self.screen, Screen::List | Screen::Search) {
            return Vec::new();
        }
        let mut out = Vec::new();
        if self.screen == Screen::Search || !self.query_text.is_empty() {
            let cursor = if self.screen == Screen::Search { "▏" } else { "" };
            out.push(vec![(Style::Query, format!(" / {}{cursor}", self.query_text))]);
            out.push(vec![(Style::Parse, format!("   {}", query::describe(&self.query)))]);
        }
        out.push(vec![(Style::Columns, self.header_line())]);
        out
    }

    fn preview_lines(&self, s: &Session) -> Vec<Line> {
        let mut out = Vec::new();
        for (who, said) in [("you", &s.preview_user), (s.agent.as_deref().unwrap_or("-"), &s.preview_agent)] {
            if !said.is_empty() {
                out.push(vec![(Style::Preview, format!("        {who}: {said}"))]);
            }
        }
        out
    }

    fn hit_line(&self, hit: &HitLine) -> Line {
        let head = match hit.number {
            Some(n) if n > 0 => format!("{} ", point_label(n)),
            _ => String::new(),
        };
        let mut out = vec![(Style::Hit, format!("        {head}{}  ", hit.who))];
        let chars: Vec<char> = hit.text.chars().collect();
        let mut position = 0;
        for &(start, end) in &hit.spans {
            let (start, end) = (start.min(chars.len()).max(position), end.min(chars.len()));
            out.push((Style::Hit, chars[position..start].iter().collect()));
            if end > start {
                out.push((Style::Match, chars[start..end].iter().collect()));
            }
            position = end.max(start);
        }
        out.push((Style::Hit, chars[position.min(chars.len())..].iter().collect()));
        out
    }

    /// How many lines item `index` takes in the list body.
    fn item_height(&self, index: usize, hits: Option<&HashMap<String, HitLine>>) -> usize {
        let Item::Session(i) = self.items[index] else {
            return 1;
        };
        let s = &self.sessions[i];
        let mut lines = 1;
        if index == self.cursor {
            lines += [&s.preview_user, &s.preview_agent].iter().filter(|t| !t.is_empty()).count();
        }
        if self.hit_paths.contains(&s.path) {
            match hits.and_then(|h| h.get(&s.path)) {
                Some(hit) if !hit.text.is_empty() => lines += 1,
                None if self.pending.contains(&s.path) => lines += 1,
                _ => {}
            }
        }
        lines
    }

    fn item_lines(&self, index: usize, hits: Option<&HashMap<String, HitLine>>) -> Vec<Line> {
        let i = match &self.items[index] {
            Item::Group(name) => return vec![vec![(Style::Group, name.clone())]],
            Item::Session(i) => *i,
        };
        let s = &self.sessions[i];
        let selected = index == self.cursor;
        let here = s.cwd.as_deref().is_some_and(|c| {
            let c = c.trim_end_matches('/');
            (if c.is_empty() { "/" } else { c }) == self.cwd
        });
        let marker = if selected {
            ">"
        } else if here {
            "•"
        } else {
            " "
        };
        let style = if selected { Style::Selected } else { Style::Plain };
        let mut out = vec![vec![(style, self.session_line(s, marker))]];
        if selected {
            out.extend(self.preview_lines(s));
        }
        if self.hit_paths.contains(&s.path) {
            match hits.and_then(|h| h.get(&s.path)) {
                Some(hit) if !hit.text.is_empty() => out.push(self.hit_line(hit)),
                None if self.pending.contains(&s.path) => out.push(Vec::new()),
                _ => {}
            }
        }
        out
    }

    fn info_rows(&self, s: &Session) -> Vec<(&'static str, String)> {
        let changes: Vec<(String, i64)> = if s.model_changes.is_empty() {
            s.models.iter().map(|m| (m.clone(), 0)).collect()
        } else {
            s.model_changes.clone()
        };
        let models: Vec<String> =
            changes.iter().map(|(m, n)| if *n != 0 { format!("{m} {}", point_label(*n)) } else { m.clone() }).collect();
        let stamp: Vec<String> = s.last_stamp.iter().map(|(k, v)| format!("{k} {v}")).collect();
        let branch = match &s.branch_of {
            Some(parent) => format!(
                "from {} at {}",
                display_name(parent, &self.root),
                s.branch_point.map_or("-".into(), point_label)
            ),
            None => "-".into(),
        };
        let or_dash = |t: String| if t.is_empty() { "-".to_string() } else { t };
        let mut rows = vec![
            ("file", s.path.clone()),
            ("title", s.title.clone().unwrap_or_else(|| "-".into())),
            ("agent", s.agent.clone().unwrap_or_else(|| "-".into())),
            ("dir", s.cwd.clone().unwrap_or_else(|| "-".into())),
            ("mode", s.mode.clone().unwrap_or_else(|| "-".into())),
            ("command", or_dash(s.command.join(" "))),
            ("started", format!("{}   last {}", when_text(s.started, self.now), when_text(s.last, self.now))),
            (
                "size",
                format!(
                    "{} · {} · {}",
                    plural(s.turns, "turn"),
                    plural(s.messages, "message"),
                    plural(s.tool_calls, "tool call")
                ),
            ),
            ("models", or_dash(models.join(" → "))),
            ("last stamp", or_dash(stamp.join(" · "))),
            ("branched", branch),
        ];
        if let Some(parent) = &s.parent {
            rows.push(("subagent of", parent.clone()));
        }
        rows.push(("kind", s.kind(&self.settings).name().to_string()));
        rows
    }

    fn message_lines(&self, s: &Session) -> Vec<String> {
        let mut shown_model: Option<&str> = None;
        self.rows
            .iter()
            .map(|row| {
                if self.one_chat && row.number == 0 {
                    return row.heading.clone();
                }
                let heading = row.heading.split_whitespace().collect::<Vec<_>>().join(" ");
                let mut line = format!(
                    "{} {} {} | {heading}",
                    point_label(row.number),
                    clock_text(row.ts),
                    ljust(&row.who, SPEAKER)
                );
                if row.who != "you" && row.who != "system" {
                    let model = s.model_changes.iter().rev().find(|(_, n)| *n <= row.number).map(|(m, _)| m.as_str());
                    if let Some(model) = model
                        && Some(model) != shown_model
                    {
                        shown_model = Some(model);
                        line.push_str(&format!("  [{model}]"));
                    }
                }
                line
            })
            .collect()
    }

    /// The screen as lines for a terminal of `height` rows: the title, the
    /// subtitle, and the window of the body that keeps the cursor (and what
    /// shows under it) in view, from the body line `top`. Returns the lines
    /// and the new `top`.
    pub fn frame(&self, height: usize, top: usize) -> (Vec<Line>, usize) {
        let mut lines = vec![self.title()];
        lines.extend(self.subtitle());
        let room = height.saturating_sub(lines.len()).max(1);
        let current = self.current().map(|i| &self.sessions[i]);
        let body: Vec<Line> = match (self.screen, current) {
            (Screen::Messages, Some(s)) => {
                if self.rows.is_empty() {
                    vec![vec![(Style::Parse, "  This session has no messages.".into())]]
                } else {
                    let texts = self.message_lines(s);
                    let start = top.min(self.message_cursor);
                    let start =
                        if self.message_cursor >= start + room { self.message_cursor + 1 - room } else { start };
                    let body: Vec<Line> = texts
                        .iter()
                        .enumerate()
                        .skip(start)
                        .take(room)
                        .map(|(i, t)| {
                            let selected = i == self.message_cursor;
                            let style = if selected { Style::Selected } else { Style::Plain };
                            vec![(style, format!("{} {t}", if selected { ">" } else { " " }))]
                        })
                        .collect();
                    lines.extend(body);
                    return (lines, start);
                }
            }
            (Screen::Info, Some(s)) => self
                .info_rows(s)
                .into_iter()
                .map(|(label, value)| vec![(Style::Label, format!("  {} ", ljust(label, 12))), (Style::Plain, value)])
                .collect(),
            _ => {
                if self.items.is_empty() {
                    vec![vec![(Style::Parse, "  No sessions match.".into())]]
                } else {
                    let hits = self.hits();
                    // Lines before the cursor's item, and what it takes.
                    let mut cursor_line = 0;
                    for index in 0..self.cursor.min(self.items.len()) {
                        cursor_line += self.item_height(index, hits);
                    }
                    let below = self.item_height(self.cursor.min(self.items.len() - 1), hits) - 1;
                    let start = top.min(cursor_line);
                    let start = if cursor_line + below >= start + room {
                        (cursor_line + below + 1).saturating_sub(room)
                    } else {
                        start
                    };
                    // Lay out only the items that reach the window.
                    let mut body = Vec::new();
                    let mut line = 0;
                    for index in 0..self.items.len() {
                        let h = self.item_height(index, hits);
                        if line + h > start {
                            for (offset, l) in self.item_lines(index, hits).into_iter().enumerate() {
                                if line + offset >= start && body.len() < room {
                                    body.push(l);
                                }
                            }
                        }
                        line += h;
                        if body.len() >= room {
                            break;
                        }
                    }
                    lines.extend(body);
                    return (lines, start);
                }
            }
        };
        lines.extend(body.into_iter().take(room));
        (lines, 0)
    }

    /// The JSON line js reads for a choice.
    pub fn choice_json(&self, choice: &Choice) -> serde_json::Value {
        let (session, mut value) = match choice {
            Choice::Resume(i) => (&self.sessions[*i], serde_json::json!({"action": "resume"})),
            Choice::Branch { session, number, id } => {
                (&self.sessions[*session], serde_json::json!({"action": "branch", "message": number, "message_id": id}))
            }
        };
        value["path"] = session.path.clone().into();
        value["cwd"] = session.cwd.clone().into();
        value["agent"] = session.agent.clone().into();
        value["jailed"] = session.jailed().into();
        value
    }
}

/// The line cut to the width of a terminal.
pub fn clip_line(line: &Line, columns: usize) -> Line {
    let mut out = Vec::new();
    let mut left = columns;
    for (style, t) in line {
        if left == 0 {
            break;
        }
        let (cut, used) = text::clip(t, left);
        out.push((*style, cut.to_string()));
        left -= used;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::session::Session;

    const ROOT: &str = "/h/.js/var/sessions";

    fn plain(line: &Line) -> String {
        line.iter().map(|(_, t)| t.as_str()).collect()
    }

    fn connection() -> Connection {
        let c = Connection::open_in_memory().unwrap();
        c.execute_batch(
            "CREATE TABLE sessions (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, size INTEGER NOT NULL, \
             mtime_ns INTEGER NOT NULL, info TEXT NOT NULL, rows TEXT NOT NULL DEFAULT '[]');
             CREATE VIRTUAL TABLE docs USING fts5(text, lines UNINDEXED, \
             tokenize='porter unicode61 remove_diacritics 2', prefix='1 2 3');",
        )
        .unwrap();
        c
    }

    fn session(name: &str, started: f64, last: f64, turns: i64) -> Session {
        let path = format!("{ROOT}/-home-op-js/{name}/session.jsonl");
        let summary = serde_json::json!({
            "agent": "defaultagent", "cwd": "/home/op/js", "mode": "repl", "started": started, "last": last,
            "turns": turns, "messages": turns * 2, "tool_calls": 3, "replied": true, "final_len": 5000,
            "preview": ["what the operator said", "what the agent said"],
        });
        Session::from_summary(path, &summary, None, ROOT)
    }

    fn picker(sessions: Vec<Session>, c: &Connection) -> Picker {
        Picker::new(sessions, Settings::default(), "/home/op/js", "/home/op", ROOT, 2_000_000_000.0, "", c)
    }

    fn listed(p: &Picker) -> Vec<String> {
        p.shown().into_iter().map(|i| p.sessions[i].stem.clone()).collect()
    }

    #[test]
    fn the_list_opens_last_written_first_and_shows_that_time() {
        let c = connection();
        let day = 86_400.0;
        let old_but_resumed = session("resumed", 1_000_000_000.0, 1_999_990_000.0, 9);
        let new = session("new", 1_999_000_000.0, 1_999_000_100.0, 4);
        let older = session("older", 1_900_000_000.0, 1_900_000_000.0 + day, 20);
        let p = picker(vec![older, new, old_but_resumed], &c);
        assert_eq!(listed(&p), vec!["resumed", "new", "older"]);
        let (lines, _) = p.frame(30, 0);
        assert!(plain(&lines[0]).contains("last used first"));
        assert!(plain(&lines[1]).trim_start().starts_with("last"));
        // The resumed session shows when it was last written to, not 2001.
        let row = plain(&lines[2]);
        assert!(row.starts_with("> "));
        assert_eq!(&row[2..14].trim_end(), &text::when_text(Some(1_999_990_000.0), 2_000_000_000.0));
        // Its preview sits under it.
        assert_eq!(plain(&lines[3]).trim(), "you: what the operator said");
        assert_eq!(plain(&lines[4]).trim(), "defaultagent: what the agent said");
    }

    #[test]
    fn s_cycles_the_sort_and_the_header_names_it() {
        let c = connection();
        let a = session("alpha", 1_000.0, 9_000.0, 5);
        let b = session("bravo", 3_000.0, 4_000.0, 50);
        let mut p = picker(vec![b, a], &c);
        assert_eq!(listed(&p), vec!["alpha", "bravo"]);
        p.press(&c, Key::Char('s'));
        assert_eq!(listed(&p), vec!["bravo", "alpha"]);
        assert!(plain(&p.frame(30, 0).0[0]).contains("newest start first"));
        assert!(plain(&p.frame(30, 0).0[1]).trim_start().starts_with("started"));
        p.press(&c, Key::Char('s'));
        assert_eq!(listed(&p), vec!["alpha", "bravo"]);
        assert!(plain(&p.frame(30, 0).0[0]).contains("by name"));
        p.press(&c, Key::Char('s'));
        assert_eq!(listed(&p), vec!["bravo", "alpha"]);
        assert!(plain(&p.frame(30, 0).0[0]).contains("most turns first"));
        p.press(&c, Key::Char('s'));
        assert!(plain(&p.frame(30, 0).0[0]).contains("last used first"));
    }

    #[test]
    fn the_setting_picks_the_order_it_opens_in() {
        let c = connection();
        let settings = Settings { sort: Sort::Turns, ..Settings::default() };
        let sessions = vec![session("few", 1.0, 9.0, 2), session("many", 2.0, 3.0, 90)];
        let p = Picker::new(sessions, settings, "/", "/home/op", ROOT, 10.0, "", &c);
        assert_eq!(listed(&p), vec!["many", "few"]);
    }

    #[test]
    fn hidden_kinds_show_with_a_and_the_cursor_keeps_its_session() {
        let c = connection();
        let mut quick = session("quick", 5.0, 50.0, 1);
        quick.final_len = 10;
        quick.tool_calls = 0;
        let mut p = picker(vec![session("shown", 1.0, 10.0, 5), quick], &c);
        assert_eq!(listed(&p), vec!["shown"]);
        p.press(&c, Key::Char('a'));
        assert_eq!(listed(&p), vec!["quick", "shown"]);
        assert_eq!(p.sessions[p.current().unwrap()].stem, "shown");
        assert!(plain(&p.frame(30, 0).0[0]).contains("every kind"));
    }

    #[test]
    fn keys_choose_resume_branch_or_close() {
        let c = connection();
        let mut p = picker(vec![session("one", 1.0, 10.0, 5), session("two", 1.0, 5.0, 5)], &c);
        p.press(&c, Key::Down);
        let Outcome::Chosen(choice) = p.press(&c, Key::Enter) else { panic!() };
        let json = p.choice_json(&choice);
        assert_eq!(json["action"], "resume");
        assert!(json["path"].as_str().unwrap().contains("/two/"));
        assert_eq!(json["cwd"], "/home/op/js");
        assert!(matches!(p.press(&c, Key::Char('q')), Outcome::Closed));
        assert!(matches!(p.press(&c, Key::Escape), Outcome::Closed));
        assert!(matches!(p.press(&c, Key::CtrlC), Outcome::Open));
        assert!(matches!(p.press(&c, Key::CtrlC), Outcome::Closed));
        p.settings.second_press = Duration::ZERO;
        p.press(&c, Key::CtrlC);
        assert!(matches!(p.press(&c, Key::CtrlC), Outcome::Open));
    }

    #[test]
    fn slash_types_a_filter_and_escape_clears_it() {
        let c = connection();
        let mut p = picker(vec![session("one", 1.0, 10.0, 5), session("two", 1.0, 5.0, 40)], &c);
        p.press(&c, Key::Char('/'));
        for ch in ">10".chars() {
            p.press(&c, Key::Char(ch));
        }
        assert_eq!(listed(&p), vec!["two"]);
        let (lines, _) = p.frame(30, 0);
        assert_eq!(plain(&lines[1]), " / >10▏");
        assert_eq!(plain(&lines[2]).trim(), "turns >10");
        p.press(&c, Key::Backspace);
        p.press(&c, Key::Backspace);
        p.press(&c, Key::Backspace);
        assert_eq!(listed(&p), vec!["one", "two"]);
        p.press(&c, Key::Char('x'));
        p.press(&c, Key::Escape);
        assert_eq!(p.screen, Screen::List);
        assert!(p.query_text.is_empty());
    }

    #[test]
    fn the_window_follows_the_cursor() {
        let c = connection();
        let sessions: Vec<Session> = (0..50).map(|i| session(&format!("s{i:02}"), 1.0, 1000.0 - i as f64, 5)).collect();
        let mut p = picker(sessions, &c);
        let mut top = 0;
        for _ in 0..30 {
            p.press(&c, Key::Down);
            let (lines, new_top) = p.frame(12, top);
            top = new_top;
            assert_eq!(lines.len(), 12);
            assert!(lines.iter().any(|l| plain(l).starts_with("> ")));
            // The preview under the cursor stays on screen.
            assert!(plain(&lines[11]).contains("agent said") || lines.iter().any(|l| plain(l).contains("agent said")));
        }
    }
}
