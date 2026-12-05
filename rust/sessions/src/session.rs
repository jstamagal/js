//! One session as the index summarises it, and the kind rules that hide
//! some of them until `a`.

use serde_json::Value;

use crate::settings::Settings;

/// The names a generated chat starts with (`paths.CHAT_KINDS`).
const CHAT_KINDS: [&str; 6] = ["prompt", "repl", "pipe", "task", "swarm", "bench"];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Shown,
    Empty,
    Quick,
    Subagent,
    Script,
}

impl Kind {
    pub fn name(self) -> &'static str {
        match self {
            Kind::Shown => "shown",
            Kind::Empty => "empty",
            Kind::Quick => "quick",
            Kind::Subagent => "subagent",
            Kind::Script => "script",
        }
    }
}

/// A message row of the session as the messages screen lists it.
#[derive(Debug, Clone)]
pub struct Row {
    pub number: i64,
    pub ts: Option<f64>,
    pub who: String,
    pub heading: String,
    pub id: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct Session {
    /// The index key: the resolved path of the chat's `session.jsonl`.
    pub path: String,
    pub agent: Option<String>,
    pub cwd: Option<String>,
    pub mode: Option<String>,
    pub command: Vec<String>,
    pub title: Option<String>,
    pub parent: Option<String>,
    pub branch_of: Option<String>,
    pub branch_point: Option<i64>,
    pub started: Option<f64>,
    pub last: Option<f64>,
    pub mtime: Option<f64>,
    pub turns: i64,
    pub messages: i64,
    pub tool_calls: i64,
    pub replied: bool,
    pub final_len: i64,
    pub models: Vec<String>,
    pub model_changes: Vec<(String, i64)>,
    /// (key, value) pairs of the last stamp, in its order.
    pub last_stamp: Vec<(String, String)>,
    pub preview_user: String,
    pub preview_agent: String,
    /// The chat directory's name and whether it is filed as a subagent run.
    pub stem: String,
    pub filed_as_subagent: bool,
    /// The name `--session` takes when someone gave the chat one.
    pub name: Option<String>,
}

fn text(value: Option<&Value>) -> Option<String> {
    match value {
        Some(Value::String(s)) if !s.is_empty() => Some(s.clone()),
        _ => None,
    }
}

fn number(value: Option<&Value>) -> Option<f64> {
    match value {
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::Bool(b)) => Some(if *b { 1.0 } else { 0.0 }),
        _ => None,
    }
}

fn count(value: Option<&Value>) -> i64 {
    match value {
        Some(Value::Number(n)) => n.as_i64().unwrap_or_else(|| n.as_f64().map_or(0, |f| f as i64)),
        Some(Value::Bool(b)) => i64::from(*b),
        _ => 0,
    }
}

fn truthy(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// A JSON scalar as Python's `str()` writes it, for the stamp row.
pub fn scalar_text(value: &Value) -> String {
    match value {
        Value::String(s) => s.clone(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Null => "None".into(),
        other => other.to_string(),
    }
}

/// Whether a chat name is one js generated (`session_store.is_generated`).
pub fn is_generated(name: &str) -> bool {
    let Some((kind, rest)) = name.split_once('-') else {
        return false;
    };
    if !CHAT_KINDS.contains(&kind) {
        return false;
    }
    // YYYY-MM-DD-HH-MM, then optionally -N.
    let parts: Vec<&str> = rest.split('-').collect();
    let widths = [4, 2, 2, 2, 2];
    if parts.len() != 5 && parts.len() != 6 {
        return false;
    }
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    for (part, width) in parts.iter().zip(widths) {
        if part.len() != width || !digits(part) {
            return false;
        }
    }
    parts.len() == 5 || digits(parts[5])
}

/// A subagent run's directory name: anything, a dash, two or more digits.
fn is_run_name(name: &str) -> bool {
    match name.rfind('-') {
        Some(dash) if dash > 0 => {
            let tail = &name[dash + 1..];
            tail.len() >= 2 && tail.bytes().all(|b| b.is_ascii_digit())
        }
        _ => false,
    }
}

/// The chat directory's name, whether it is filed as a subagent run, and
/// the name `--session` takes for it when it has a given one.
pub fn chat_identity(path: &str, sessions_root: &str) -> (String, bool, Option<String>) {
    let chat = path.rsplit_once('/').map_or("", |(dir, _)| dir);
    let (above, stem) = chat.rsplit_once('/').unwrap_or(("", chat));
    let filed = above.rsplit('/').next() == Some("agents") && is_run_name(stem);
    let named = !stem.is_empty() && !is_generated(stem) && !filed;
    let name = if named { Some(display_name(path, sessions_root)) } else { None };
    (stem.to_string(), filed, name)
}

/// The chat's path under its project's directory (`session_store.display_name`).
pub fn display_name(path: &str, sessions_root: &str) -> String {
    let chat = path.rsplit_once('/').map_or(path, |(dir, _)| dir);
    let prefix = format!("{}/", sessions_root.trim_end_matches('/'));
    match chat.strip_prefix(&prefix) {
        Some(relative) => match relative.split_once('/') {
            Some((_, rest)) => rest.to_string(),
            None => relative.to_string(),
        },
        None => path.to_string(),
    }
}

impl Session {
    /// The session from its index key, stored summary and stored mtime.
    pub fn from_summary(path: String, summary: &Value, mtime: Option<f64>, sessions_root: &str) -> Session {
        let get = |key: &str| summary.get(key);
        let models = match get("models") {
            Some(Value::Array(items)) => items.iter().filter(|item| truthy(Some(item))).map(scalar_text).collect(),
            _ => Vec::new(),
        };
        let model_changes = match get("model_changes") {
            Some(Value::Array(items)) => items
                .iter()
                .filter_map(|pair| match pair {
                    Value::Array(p) if p.len() == 2 && p[1].is_i64() => {
                        Some((scalar_text(&p[0]), p[1].as_i64().unwrap_or(0)))
                    }
                    _ => None,
                })
                .collect(),
            _ => Vec::new(),
        };
        let last_stamp = match get("last_stamp") {
            Some(Value::Object(map)) => map
                .iter()
                .filter(|(_, value)| truthy(Some(value)))
                .map(|(key, value)| (key.clone(), scalar_text(value)))
                .collect(),
            _ => Vec::new(),
        };
        let command = match get("command") {
            Some(Value::Array(items)) => items.iter().map(scalar_text).collect(),
            _ => Vec::new(),
        };
        let (preview_user, preview_agent) = match get("preview") {
            Some(Value::Array(p)) if p.len() == 2 => {
                (p[0].as_str().unwrap_or("").to_string(), p[1].as_str().unwrap_or("").to_string())
            }
            _ => (String::new(), String::new()),
        };
        let (stem, filed_as_subagent, name) = chat_identity(&path, sessions_root);
        Session {
            agent: text(get("agent")),
            cwd: text(get("cwd")),
            mode: text(get("mode")),
            command,
            title: text(get("title")),
            parent: text(get("parent")),
            branch_of: text(get("branch_of")),
            branch_point: get("branch_point").and_then(Value::as_i64),
            started: number(get("started")),
            last: number(get("last")),
            mtime,
            turns: count(get("turns")),
            messages: count(get("messages")),
            tool_calls: count(get("tool_calls")),
            replied: truthy(get("replied")),
            final_len: count(get("final_len")),
            models,
            model_changes,
            last_stamp,
            preview_user,
            preview_agent,
            stem,
            filed_as_subagent,
            name,
            path,
        }
    }

    /// When the session started.
    pub fn when(&self) -> f64 {
        self.started.or(self.last).or(self.mtime).unwrap_or(0.0)
    }

    /// When the session was last written to.
    pub fn active(&self) -> f64 {
        self.last.unwrap_or_else(|| self.when())
    }

    /// Whether it started under `-C`, which jails it in its start directory.
    pub fn jailed(&self) -> bool {
        self.command.iter().skip(1).any(|part| part == "-C" || (part.starts_with("-C") && !part.starts_with("--")))
    }

    /// Subagent and script runs first, then empty, then quick
    /// (`session_query.kind`).
    pub fn kind(&self, rules: &Settings) -> Kind {
        let task = is_generated(&self.stem) && self.stem.starts_with("task-");
        if self.mode.as_deref() == Some("subagent") || self.parent.is_some() || self.filed_as_subagent || task {
            return Kind::Subagent;
        }
        if rules.script_modes.iter().any(|mode| mode.as_deref() == self.mode.as_deref()) {
            return Kind::Script;
        }
        if !self.replied {
            return Kind::Empty;
        }
        if self.turns <= rules.quick_turns_max
            && self.tool_calls <= rules.quick_tool_calls_max
            && self.final_len < rules.quick_reply_characters_max
        {
            return Kind::Quick;
        }
        Kind::Shown
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const ROOT: &str = "/h/.js/var/sessions";

    fn session(relative: &str, summary: Value) -> Session {
        Session::from_summary(format!("{ROOT}/{relative}/session.jsonl"), &summary, None, ROOT)
    }

    fn base() -> Value {
        json!({"mode": "repl", "turns": 5, "tool_calls": 4, "replied": true, "final_len": 2000})
    }

    #[test]
    fn generated_names() {
        assert!(is_generated("repl-2026-09-29-08-00"));
        assert!(is_generated("task-2026-09-29-08-00-3"));
        assert!(!is_generated("repl-2026-09-29-08"));
        assert!(!is_generated("modelswap"));
        assert!(!is_generated("chat-2026-09-29-08-00"));
    }

    #[test]
    fn kinds_follow_the_rules() {
        let rules = Settings::default();
        assert_eq!(session("-p/a", base()).kind(&rules), Kind::Shown);
        assert_eq!(session("-p/a", json!({"replied": false, "turns": 1})).kind(&rules), Kind::Empty);
        let quick = json!({"replied": true, "turns": 1, "tool_calls": 2, "final_len": 999});
        assert_eq!(session("-p/a", quick).kind(&rules), Kind::Quick);
        let long = json!({"replied": true, "turns": 1, "tool_calls": 0, "final_len": 1000});
        assert_eq!(session("-p/a", long).kind(&rules), Kind::Shown);
        assert_eq!(session("-p/a", json!({"mode": "commit", "replied": false})).kind(&rules), Kind::Script);
        assert_eq!(session("-p/a", json!({"mode": "subagent"})).kind(&rules), Kind::Subagent);
        assert_eq!(session("-p/a", json!({"parent": "/x"})).kind(&rules), Kind::Subagent);
        assert_eq!(session("-p/repl-2026-09-29-08-00/agents/explore-01", base()).kind(&rules), Kind::Subagent);
        assert_eq!(session("-p/task-2026-09-29-08-00", base()).kind(&rules), Kind::Subagent);
    }

    #[test]
    fn only_given_names_are_names() {
        assert_eq!(session("-p/modelswap", base()).name.as_deref(), Some("modelswap"));
        assert_eq!(session("-p/repl-2026-09-29-08-00", base()).name, None);
        assert_eq!(session("-p/modelswap/agents/explore-01", base()).name, None);
        assert_eq!(
            session("-p/swarm-2026-09-29-08-00/kivu", base()).name.as_deref(),
            Some("swarm-2026-09-29-08-00/kivu")
        );
    }

    #[test]
    fn jailed_by_dash_c() {
        let mut s = session("-p/a", base());
        s.command = vec!["js".into(), "-C".into(), "/x".into()];
        assert!(s.jailed());
        s.command = vec!["js".into(), "--cd".into()];
        assert!(!s.jailed());
    }
}
