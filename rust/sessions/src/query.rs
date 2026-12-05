//! The picker's query grammar, its filters and the list's order.
//!
//! Terms combine with AND:
//!
//! ```text
//! niri motherboard      words, ranked with BM25 over the conversation text
//! "exact phrase"        a phrase
//! >10  <2  >=10,<=20    turn count
//! today yesterday week  date: the session was active in that span
//! 2026  2026-09  2026-09-29
//! today:niri            the same as `today niri`
//! agent:GLOB            agent name
//! dir:~/js              started in exactly ~/js
//! dir:~/js/*  dir:~/js/**   one level under ~/js / ~/js or anywhere under it
//! mode:-p  mode:quick   how it was started, or its kind
//! model:GLOB            any message stamped with a matching model
//! ```

use std::cmp::Ordering;

use chrono::{Datelike, Local, LocalResult, NaiveDate, NaiveDateTime, TimeZone};
use regex::Regex;

use crate::session::Session;
use crate::settings::{Settings, Sort};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Depth {
    Exact,
    One,
    Any,
}

#[derive(Debug, Clone)]
pub struct DirPattern {
    pub text: String,
    pub path: String,
    pub regex: Option<Regex>,
    pub depth: Depth,
}

#[derive(Debug, Clone, Default)]
pub struct Query {
    pub words: Vec<String>,
    pub phrases: Vec<String>,
    pub counts: Vec<(String, i64)>,
    pub dates: Vec<(String, f64, f64)>,
    pub agents: Vec<String>,
    pub dirs: Vec<DirPattern>,
    pub modes: Vec<String>,
    pub models: Vec<String>,
}

impl Query {
    /// Whether the query has words, so search decides what is listed.
    pub fn ranked(&self) -> bool {
        !self.words.is_empty() || !self.phrases.is_empty()
    }
}

fn local_timestamp(moment: NaiveDateTime) -> Option<f64> {
    let local = match Local.from_local_datetime(&moment) {
        LocalResult::Single(t) => t,
        LocalResult::Ambiguous(earlier, _) => earlier,
        LocalResult::None => Local.from_local_datetime(&(moment + chrono::Duration::hours(1))).earliest()?,
    };
    Some(local.timestamp() as f64 + f64::from(local.timestamp_subsec_nanos()) / 1e9)
}

fn midnight(date: NaiveDate) -> Option<f64> {
    local_timestamp(date.and_hms_opt(0, 0, 0)?)
}

/// The dates Python's datetime can turn into a local timestamp.
fn representable(start: NaiveDate, end: NaiveDate) -> bool {
    start >= NaiveDate::from_ymd_opt(1, 1, 3).unwrap() && end <= NaiveDate::from_ymd_opt(9999, 12, 31).unwrap()
}

fn digits(text: &str, width: usize) -> Option<u32> {
    (text.len() == width && text.bytes().all(|b| b.is_ascii_digit())).then(|| text.parse().ok())?
}

/// The span a date token stands for, as local timestamps, or None.
pub fn date_span(token: &str, now: f64) -> Option<(f64, f64)> {
    let today = Local.timestamp_opt(now.floor() as i64, 0).single()?.date_naive();
    match token {
        "today" => return Some((midnight(today)?, midnight(today.succ_opt()?)?)),
        "yesterday" => return Some((midnight(today.pred_opt()?)?, midnight(today)?)),
        "week" => return Some((now - 7.0 * 86400.0, midnight(today.succ_opt()?)?)),
        _ => {}
    }
    let parts: Vec<&str> = token.split('-').collect();
    if parts.is_empty() || parts.len() > 3 {
        return None;
    }
    let year = digits(parts[0], 4)? as i32;
    let month = if parts.len() > 1 { Some(digits(parts[1], 2)?) } else { None };
    let day = if parts.len() > 2 { Some(digits(parts[2], 2)?) } else { None };
    let (start, end) = match (month, day) {
        (None, _) => (NaiveDate::from_ymd_opt(year, 1, 1)?, NaiveDate::from_ymd_opt(year + 1, 1, 1)?),
        (Some(month), None) => {
            let start = NaiveDate::from_ymd_opt(year, month, 1)?;
            let end = if month == 12 {
                NaiveDate::from_ymd_opt(year + 1, 1, 1)?
            } else {
                NaiveDate::from_ymd_opt(year, month + 1, 1)?
            };
            (start, end)
        }
        (Some(month), Some(day)) => {
            let start = NaiveDate::from_ymd_opt(year, month, day)?;
            (start, start.succ_opt()?)
        }
    };
    if !(1..=9999).contains(&start.year()) || !representable(start, end) {
        return None;
    }
    Some((midnight(start)?, midnight(end)?))
}

fn counts(token: &str) -> Option<Vec<(String, i64)>> {
    let mut tests = Vec::new();
    for part in token.split(',') {
        let op = ["<=", ">=", "<", ">", "="].into_iter().find(|op| part.starts_with(op))?;
        let number = &part[op.len()..];
        if number.is_empty() || !number.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        tests.push((op.to_string(), number.parse().ok()?));
    }
    Some(tests)
}

fn escape_class(body: &str) -> String {
    let mut out = String::new();
    for ch in body.chars() {
        if matches!(ch, '\\' | '[' | '&' | '~') {
            out.push('\\');
        }
        out.push(ch);
    }
    out
}

/// One path component of a shell glob as a regex that stays within it.
fn component(part: &str) -> String {
    let chars: Vec<char> = part.chars().collect();
    let mut out = String::new();
    let mut index = 0;
    while index < chars.len() {
        let ch = chars[index];
        match ch {
            '*' => out.push_str("[^/]*"),
            '?' => out.push_str("[^/]"),
            '[' if index + 2 < chars.len() && chars[index + 2..].contains(&']') => {
                let close = index + 2 + chars[index + 2..].iter().position(|c| *c == ']').unwrap();
                let mut body: String = chars[index + 1..close].iter().collect();
                if let Some(rest) = body.strip_prefix('!') {
                    body = format!("^{rest}");
                }
                out.push('[');
                out.push_str(&escape_class(&body));
                out.push(']');
                index = close;
            }
            _ => out.push_str(&regex::escape(&ch.to_string())),
        }
        index += 1;
    }
    out
}

fn absolute(text: &str, home: &str, cwd: &str) -> String {
    let text = if text == "~" || text.starts_with("~/") {
        format!("{home}{}", &text[1..])
    } else if !text.starts_with('/') {
        format!("{}/{text}", cwd.trim_end_matches('/'))
    } else {
        text.to_string()
    };
    let mut kept: Vec<&str> = Vec::new();
    for part in text.split('/').filter(|p| !p.is_empty() && *p != ".") {
        if part == ".." {
            kept.pop();
        } else {
            kept.push(part);
        }
    }
    format!("/{}", kept.join("/"))
}

/// `dir:` as a shell glob over start directories: `*` and `?` stay within
/// one path component, `**` spans zero or more of them.
pub fn dir_pattern(text: &str, home: &str, cwd: &str) -> DirPattern {
    let path = absolute(text, home, cwd);
    let parts: Vec<&str> = path.split('/').filter(|p| !p.is_empty()).collect();
    let regex: String = parts
        .iter()
        .map(|part| if *part == "**" { "(?:/[^/]+)*".to_string() } else { format!("/{}", component(part)) })
        .collect();
    let has_glob = |s: &str| s.contains(['*', '?', '[']);
    let plain = !parts.is_empty() && !has_glob(&parts[..parts.len() - 1].concat());
    let depth = match parts.last() {
        Some(&"**") if plain => Depth::Any,
        Some(&"*") if plain => Depth::One,
        _ => Depth::Exact,
    };
    let source = if regex.is_empty() { "/".to_string() } else { regex };
    DirPattern { text: text.to_string(), path, regex: Regex::new(&format!("^{source}$")).ok(), depth }
}

/// A shell glob over a whole name, as Python's `fnmatch` reads one.
pub fn glob(pattern: &str) -> Option<Regex> {
    let chars: Vec<char> = pattern.chars().collect();
    let mut out = String::from("(?s)^");
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        i += 1;
        match ch {
            '*' => {
                while i < chars.len() && chars[i] == '*' {
                    i += 1;
                }
                out.push_str(".*");
            }
            '?' => out.push('.'),
            '[' => {
                let mut j = i;
                if j < chars.len() && chars[j] == '!' {
                    j += 1;
                }
                if j < chars.len() && chars[j] == ']' {
                    j += 1;
                }
                while j < chars.len() && chars[j] != ']' {
                    j += 1;
                }
                if j >= chars.len() {
                    out.push_str("\\[");
                } else {
                    let stuff: String = chars[i..j].iter().collect();
                    i = j + 1;
                    if stuff.is_empty() {
                        return None;
                    } else if stuff == "!" {
                        out.push('.');
                    } else if let Some(rest) = stuff.strip_prefix('!') {
                        out.push_str(&format!("[^{}]", escape_class(rest)));
                    } else if stuff.starts_with('^') {
                        out.push_str(&format!("[\\{}]", escape_class(&stuff)));
                    } else {
                        out.push_str(&format!("[{}]", escape_class(&stuff)));
                    }
                }
            }
            _ => out.push_str(&regex::escape(&ch.to_string())),
        }
    }
    out.push('$');
    Regex::new(&out).ok()
}

fn glob_match(pattern: &str, text: &str) -> bool {
    glob(pattern).is_some_and(|re| re.is_match(text))
}

/// Whitespace-separated tokens; a double-quoted run is one, marked quoted.
fn tokens(text: &str) -> Vec<(String, bool)> {
    let mut out = Vec::new();
    let chars: Vec<char> = text.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        if chars[i].is_whitespace() {
            i += 1;
            continue;
        }
        if chars[i] == '"' {
            let start = i + 1;
            let mut j = start;
            while j < chars.len() && chars[j] != '"' {
                j += 1;
            }
            out.push((chars[start..j].iter().collect(), true));
            i = if j < chars.len() { j + 1 } else { j };
        } else {
            let start = i;
            while i < chars.len() && !chars[i].is_whitespace() {
                i += 1;
            }
            out.push((chars[start..i].iter().collect(), false));
        }
    }
    out
}

pub fn parse(text: &str, now: f64, home: &str, cwd: &str) -> Query {
    let mut query = Query::default();
    let home = match home.trim_end_matches('/') {
        "" => "/",
        h => h,
    };
    let cwd = match cwd.trim_end_matches('/') {
        "" => "/",
        c => c,
    };
    let mut pending: Vec<(String, bool)> = tokens(text).into_iter().rev().collect();
    while let Some((mut token, quoted)) = pending.pop() {
        if quoted {
            let phrase = token.split_whitespace().collect::<Vec<_>>().join(" ");
            if !phrase.is_empty() {
                query.phrases.push(phrase);
            }
            continue;
        }
        if let Some((head, rest)) = token.split_once(':')
            && date_span(&head.to_lowercase(), now).is_some()
        {
            let (head, rest) = (head.to_string(), rest.to_string());
            if !rest.is_empty() {
                pending.push((rest, false));
            }
            token = head;
        }
        let lowered = token.to_lowercase();
        if let Some((start, end)) = date_span(&lowered, now) {
            query.dates.push((lowered, start, end));
            continue;
        }
        if let Some(tests) = counts(&token) {
            query.counts.extend(tests);
            continue;
        }
        if let Some((key, rest)) = token.split_once(':')
            && !rest.is_empty()
        {
            match key.to_lowercase().as_str() {
                "agent" => {
                    query.agents.push(rest.to_string());
                    continue;
                }
                "dir" => {
                    query.dirs.push(dir_pattern(rest, home, cwd));
                    continue;
                }
                "mode" => {
                    query.modes.push(if rest == "p" { "-p".into() } else { rest.to_lowercase() });
                    continue;
                }
                "model" => {
                    query.models.push(rest.to_string());
                    continue;
                }
                _ => {}
            }
        }
        if token.chars().any(char::is_alphanumeric) {
            query.words.push(token);
        }
    }
    query
}

/// How the query was read, one clause per term.
pub fn describe(query: &Query) -> String {
    let mut parts = Vec::new();
    let mut words: Vec<String> = query.words.clone();
    words.extend(query.phrases.iter().map(|p| format!("\"{p}\"")));
    if !words.is_empty() {
        parts.push(format!("words {}", words.join(" ")));
    }
    if !query.counts.is_empty() {
        let tests: Vec<String> = query.counts.iter().map(|(op, n)| format!("{op}{n}")).collect();
        parts.push(format!("turns {}", tests.join(" ")));
    }
    for (label, _, _) in &query.dates {
        parts.push(format!("date {label}"));
    }
    parts.extend(query.agents.iter().map(|p| format!("agent {p}")));
    for pattern in &query.dirs {
        let base = if pattern.text.contains('/') {
            let trimmed = pattern.text.trim_end_matches('/');
            trimmed.rsplit_once('/').map_or(trimmed, |(b, _)| b).to_string()
        } else {
            pattern.path.clone()
        };
        parts.push(match pattern.depth {
            Depth::One => format!("dir one level under {base}"),
            Depth::Any => format!("dir {base} and anywhere under it"),
            Depth::Exact => format!("dir {}", pattern.text),
        });
    }
    parts.extend(query.modes.iter().map(|m| format!("mode {m}")));
    parts.extend(query.models.iter().map(|p| format!("model {p}")));
    if parts.is_empty() { "every session".to_string() } else { parts.join(" · ") }
}

/// The FTS5 MATCH expression for the query's words: every word as a
/// prefix, every phrase as it is, all required.
pub fn fts_expression(query: &Query) -> Option<String> {
    let mut terms: Vec<String> = query.words.iter().map(|w| format!("\"{}\"*", w.replace('"', "\"\""))).collect();
    terms.extend(query.phrases.iter().map(|p| format!("\"{}\"", p.replace('"', "\"\""))));
    (!terms.is_empty()).then(|| terms.join(" AND "))
}

fn count_ok(value: i64, op: &str, n: i64) -> bool {
    match op {
        ">" => value > n,
        "<" => value < n,
        ">=" => value >= n,
        "<=" => value <= n,
        _ => value == n,
    }
}

/// Whether the session passes every filter of the query. Words are not a
/// filter here; search decides them.
pub fn matches(session: &Session, query: &Query, rules: &Settings) -> bool {
    if !query.counts.iter().all(|(op, n)| count_ok(session.turns, op, *n)) {
        return false;
    }
    let first = session.started.unwrap_or_else(|| session.when());
    let last = session.last.unwrap_or(first);
    if !query.dates.iter().all(|(_, start, end)| first < *end && last >= *start) {
        return false;
    }
    if !query.agents.iter().all(|p| session.agent.as_deref().is_some_and(|a| glob_match(p, a))) {
        return false;
    }
    let cwd = match session.cwd.as_deref() {
        Some(c) => match c.trim_end_matches('/') {
            "" => "/",
            t => t,
        },
        None => "",
    };
    if !query.dirs.iter().all(|p| !cwd.is_empty() && p.regex.as_ref().is_some_and(|re| re.is_match(cwd))) {
        return false;
    }
    let kind = session.kind(rules).name();
    if !query.modes.iter().all(|m| session.mode.as_deref() == Some(m.as_str()) || kind == m) {
        return false;
    }
    query.models.iter().all(|pattern| {
        let pattern = pattern.to_lowercase();
        session.models.iter().any(|model| glob_match(&pattern, &model.to_lowercase()))
    })
}

/// Shown sessions always; the hidden kinds with `a`, or when the query
/// names their kind or mode.
pub fn visible(session: &Session, query: &Query, show_all: bool, rules: &Settings) -> bool {
    let kind = session.kind(rules).name();
    if show_all || !rules.hidden_kinds.iter().any(|k| k == kind) {
        return true;
    }
    query.modes.iter().any(|m| m == kind || session.mode.as_deref() == Some(m.as_str()))
}

fn desc(a: f64, b: f64) -> Ordering {
    b.partial_cmp(&a).unwrap_or(Ordering::Equal)
}

fn name_key(session: &Session) -> String {
    session.name.as_deref().or(session.title.as_deref()).unwrap_or(&session.stem).to_lowercase()
}

/// The sessions the list shows, in order, as indexes into `sessions`.
/// `scores` are the search's BM25 scores by session index, NaN where it
/// found nothing. With words only sessions with a score are listed;
/// `Sort::Match` orders them best score first (lower BM25 is better). Ties
/// keep catalog order.
pub fn select(
    sessions: &[Session],
    query: &Query,
    show_all: bool,
    rules: &Settings,
    scores: Option<&[f64]>,
    sort: Sort,
) -> Vec<usize> {
    let ranked = query.ranked();
    let scores = scores.unwrap_or(&[]);
    let score = |i: usize| scores.get(i).copied().unwrap_or(f64::NAN);
    let mut chosen: Vec<usize> = (0..sessions.len())
        .filter(|&i| {
            let s = &sessions[i];
            (!ranked || !score(i).is_nan()) && visible(s, query, show_all, rules) && matches(s, query, rules)
        })
        .collect();
    let by_time = |a: &Session, b: &Session| desc(a.active(), b.active()).then(desc(a.when(), b.when()));
    match sort {
        Sort::Match if ranked => chosen.sort_by(|&a, &b| {
            score(a).partial_cmp(&score(b)).unwrap_or(Ordering::Equal).then(by_time(&sessions[a], &sessions[b]))
        }),
        Sort::Match | Sort::Last => chosen.sort_by(|&a, &b| by_time(&sessions[a], &sessions[b])),
        Sort::Started => chosen.sort_by(|&a, &b| {
            let (x, y) = (&sessions[a], &sessions[b]);
            desc(x.when(), y.when()).then(desc(x.active(), y.active()))
        }),
        Sort::Name => chosen.sort_by(|&a, &b| {
            let (x, y) = (&sessions[a], &sessions[b]);
            name_key(x).cmp(&name_key(y)).then(by_time(x, y))
        }),
        Sort::Turns => chosen.sort_by(|&a, &b| {
            let (x, y) = (&sessions[a], &sessions[b]);
            y.turns.cmp(&x.turns).then(y.messages.cmp(&x.messages)).then(by_time(x, y))
        }),
    }
    chosen
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::NaiveDate;

    const HOME: &str = "/home/op";
    const CWD: &str = "/home/op/js";

    fn ts(y: i32, m: u32, d: u32, h: u32, mi: u32) -> f64 {
        local_timestamp(NaiveDate::from_ymd_opt(y, m, d).unwrap().and_hms_opt(h, mi, 0).unwrap()).unwrap()
    }

    fn now() -> f64 {
        ts(2026, 9, 29, 12, 0)
    }

    fn session(path: &str) -> Session {
        Session {
            path: path.into(),
            agent: Some("defaultagent".into()),
            cwd: Some(CWD.into()),
            mode: Some("repl".into()),
            started: Some(ts(2026, 9, 29, 8, 0)),
            last: Some(ts(2026, 9, 29, 9, 0)),
            turns: 5,
            messages: 12,
            tool_calls: 4,
            replied: true,
            final_len: 2000,
            models: vec!["deepseek-v4-flash".into()],
            stem: path.into(),
            ..Session::default()
        }
    }

    fn q(text: &str) -> Query {
        parse(text, now(), HOME, CWD)
    }

    fn pick(sessions: &[Session], text: &str, show_all: bool, sort: Sort) -> Vec<String> {
        select(sessions, &q(text), show_all, &Settings::default(), None, sort)
            .into_iter()
            .map(|i| sessions[i].path.clone())
            .collect()
    }

    fn sorted(mut v: Vec<String>) -> Vec<String> {
        v.sort();
        v
    }

    #[test]
    fn words_and_phrases_become_fts_terms() {
        let query = q("niri motherboard \"exact  phrase\"");
        assert_eq!(query.words, vec!["niri", "motherboard"]);
        assert_eq!(query.phrases, vec!["exact phrase"]);
        assert_eq!(fts_expression(&query).unwrap(), "\"niri\"* AND \"motherboard\"* AND \"exact phrase\"");
        assert_eq!(fts_expression(&q("it\"s")).unwrap(), "\"it\"\"s\"*");
        assert!(fts_expression(&q("agent:x >2")).is_none());
    }

    #[test]
    fn hidden_kinds_show_with_all_or_when_named() {
        let mut quick = session("q");
        quick.turns = 1;
        quick.tool_calls = 0;
        quick.final_len = 5;
        let mut empty = session("e");
        empty.replied = false;
        let mut child = session("s");
        child.mode = Some("subagent".into());
        let mut commit = session("c");
        commit.mode = Some("commit".into());
        let all = vec![quick, empty, child, commit, session("n")];
        assert_eq!(pick(&all, "", false, Sort::Last), vec!["n"]);
        assert_eq!(sorted(pick(&all, "", true, Sort::Last)), vec!["c", "e", "n", "q", "s"]);
        assert_eq!(pick(&all, "mode:quick", false, Sort::Last), vec!["q"]);
        assert_eq!(pick(&all, "mode:commit", false, Sort::Last), vec!["c"]);
    }

    #[test]
    fn the_default_order_is_last_written_first() {
        let mut resumed = session("resumed");
        resumed.started = Some(ts(2026, 7, 18, 4, 0));
        resumed.last = Some(ts(2026, 9, 29, 11, 30));
        let mut new = session("new");
        new.started = Some(ts(2026, 9, 29, 9, 0));
        new.last = Some(ts(2026, 9, 29, 9, 30));
        let mut old = session("old");
        old.started = Some(ts(2026, 9, 1, 8, 0));
        old.last = None;
        let all = vec![new, old, resumed];
        assert_eq!(pick(&all, "", false, Sort::Last), vec!["resumed", "new", "old"]);
        assert_eq!(pick(&all, "", false, Sort::Started), vec!["new", "old", "resumed"]);
    }

    #[test]
    fn name_and_turns_sorts() {
        let mut a = session("a");
        a.title = Some("Zebra".into());
        a.turns = 3;
        let mut b = session("b");
        b.name = Some("alpha".into());
        b.turns = 9;
        let mut c = session("c");
        c.stem = "middle".into();
        c.turns = 5;
        let all = vec![a, b, c];
        assert_eq!(pick(&all, "", false, Sort::Name), vec!["b", "c", "a"]);
        assert_eq!(pick(&all, "", false, Sort::Turns), vec!["b", "c", "a"]);
    }

    #[test]
    fn words_keep_only_scored_sessions_best_first_unless_sorted() {
        let mut a = session("a");
        a.last = Some(ts(2026, 9, 29, 11, 0));
        let all = vec![a, session("b"), session("c")];
        let scores = [-1.0, f64::NAN, -3.0];
        let run = |sort| -> Vec<String> {
            select(&all, &q("niri"), false, &Settings::default(), Some(&scores), sort)
                .into_iter()
                .map(|i| all[i].path.clone())
                .collect()
        };
        assert_eq!(run(Sort::Match), vec!["c", "a"]);
        assert_eq!(run(Sort::Last), vec!["a", "c"]);
    }

    #[test]
    fn counts_filter_on_turns() {
        let mut one = session("one");
        one.turns = 1;
        one.tool_calls = 5;
        let five = session("five");
        let mut many = session("many");
        many.turns = 15;
        let mut huge = session("huge");
        huge.turns = 40;
        let all = vec![one, five, many, huge];
        assert_eq!(sorted(pick(&all, ">10", false, Sort::Last)), vec!["huge", "many"]);
        assert_eq!(pick(&all, "<2", false, Sort::Last), vec!["one"]);
        assert_eq!(pick(&all, ">=10,<=20", false, Sort::Last), vec!["many"]);
        assert_eq!(pick(&all, ">=5,<=5", false, Sort::Last), vec!["five"]);
    }

    #[test]
    fn dates_match_a_session_active_in_the_span() {
        let make = |name: &str, s: f64, l: f64| {
            let mut x = session(name);
            x.started = Some(s);
            x.last = Some(l);
            x
        };
        let all = vec![
            make("today", ts(2026, 9, 29, 8, 0), ts(2026, 9, 29, 9, 0)),
            make("yesterday", ts(2026, 9, 28, 8, 0), ts(2026, 9, 28, 9, 0)),
            make("across", ts(2026, 9, 28, 23, 0), ts(2026, 9, 29, 1, 0)),
            make("august", ts(2026, 8, 10, 8, 0), ts(2026, 8, 10, 9, 0)),
            make("lastyear", ts(2025, 12, 31, 8, 0), ts(2025, 12, 31, 9, 0)),
        ];
        let p = |t: &str| sorted(pick(&all, t, false, Sort::Last));
        assert_eq!(p("today"), vec!["across", "today"]);
        assert_eq!(p("yesterday"), vec!["across", "yesterday"]);
        assert_eq!(p("week"), vec!["across", "today", "yesterday"]);
        assert_eq!(p("2026"), vec!["across", "august", "today", "yesterday"]);
        assert_eq!(p("2025"), vec!["lastyear"]);
        assert_eq!(p("2026-08"), vec!["august"]);
        assert_eq!(p("2026-09-28"), vec!["across", "yesterday"]);
        let rest = q("today:niri");
        assert_eq!(rest.dates.len(), 1);
        assert_eq!(rest.words, vec!["niri"]);
        for word in ["0001", "0001-01", "0001-01-01", "9999-12-31", "2026-13"] {
            let parsed = q(word);
            assert!(parsed.dates.is_empty(), "{word}");
            assert_eq!(parsed.words, vec![word.to_string()]);
        }
    }

    #[test]
    fn agent_and_model_take_globs() {
        let mut r = session("r");
        r.agent = Some("deep-research-2".into());
        r.models = vec!["deepseek-v4-flash".into(), "qwen/qwen3-coder".into()];
        let mut n = session("n");
        n.agent = None;
        let all = vec![session("d"), r, n];
        assert_eq!(pick(&all, "agent:defaultagent", false, Sort::Last), vec!["d"]);
        assert_eq!(pick(&all, "agent:*research*", false, Sort::Last), vec!["r"]);
        assert!(pick(&all, "agent:default", false, Sort::Last).is_empty());
        assert_eq!(pick(&all, "model:*QWEN*", false, Sort::Last), vec!["r"]);
    }

    #[test]
    fn dir_is_a_shell_glob_over_the_start_directory() {
        let make = |name: &str, cwd: &str| {
            let mut x = session(name);
            x.cwd = Some(cwd.into());
            x
        };
        let all = vec![
            make("home", HOME),
            make("js", "/home/op/js"),
            make("toolkit", "/home/op/js/toolkit"),
            make("worktree", "/home/op/js/.claude"),
            make("deep", "/home/op/js/js/toolkit"),
            make("jsjs", "/home/op/js/js"),
            make("other", "/home/op/jsother"),
        ];
        let p = |t: &str| sorted(pick(&all, t, false, Sort::Last));
        assert_eq!(p("dir:~/js"), vec!["js"]);
        assert_eq!(p("dir:~/js/*"), vec!["jsjs", "toolkit", "worktree"]);
        assert_eq!(p("dir:~/js/**"), vec!["deep", "js", "jsjs", "toolkit", "worktree"]);
        assert_eq!(p("dir:~/js/*/toolkit"), vec!["deep"]);
        assert_eq!(p("dir:~"), vec!["home"]);
        assert_eq!(p("dir:."), vec!["js"]);
        assert_eq!(p("dir:js/"), vec!["jsjs"]);
        assert_eq!(describe(&q("dir:~/js/*")), "dir one level under ~/js");
        assert_eq!(describe(&q("")), "every session");
    }
}
