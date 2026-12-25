//! js-sessions: js's session catalog and picker. See README.md for the
//! contract with js.

mod index;
mod picker;
mod query;
mod session;
mod settings;
mod text;
mod tui;
mod walk;

use std::collections::{HashMap, HashSet};
use std::io::Write;
use std::path::PathBuf;
use std::process::ExitCode;

use serde_json::{Value, json};

use crate::settings::{Settings, Sort, Theme};

const USAGE: &str = "usage: js-sessions stale|list|query|pick --home DIR [--cwd DIR] [--user-home DIR] \
[--query TEXT] [--all] [--sort SORT] [--settings JSON] [--theme JSON] [--now SECONDS] [--catching-up] \
[--chat PATH --messages N,N]";

struct Args {
    mode: String,
    home: PathBuf,
    cwd: String,
    user_home: String,
    query: String,
    all: bool,
    sort: Option<Sort>,
    settings: Settings,
    theme: Theme,
    now: f64,
    catching_up: bool,
    chat: Option<String>,
    messages: HashSet<i64>,
}

fn parse_args() -> Result<Args, String> {
    let mut argv = std::env::args().skip(1);
    let mode = argv.next().ok_or(USAGE)?;
    if !["stale", "list", "query", "pick"].contains(&mode.as_str()) {
        return Err(USAGE.into());
    }
    let mut values: HashMap<String, String> = HashMap::new();
    let (mut all, mut catching_up) = (false, false);
    while let Some(flag) = argv.next() {
        match flag.as_str() {
            "--all" => all = true,
            "--catching-up" => catching_up = true,
            "--home" | "--cwd" | "--user-home" | "--query" | "--sort" | "--settings" | "--theme" | "--now"
            | "--chat" | "--messages" => {
                let value = argv.next().ok_or_else(|| format!("{flag} needs a value"))?;
                values.insert(flag, value);
            }
            _ => return Err(format!("unknown argument {flag}\n{USAGE}")),
        }
    }
    let home = PathBuf::from(values.remove("--home").ok_or("--home is required")?);
    let settings = match values.get("--settings") {
        Some(text) => Settings::from_json(text)?,
        None => Settings::default(),
    };
    let sort = match values.get("--sort") {
        Some(text) => Some(
            Sort::parse(text).ok_or_else(|| format!("--sort takes match, last, started, name or turns, not {text}"))?,
        ),
        None => None,
    };
    let theme = match values.get("--theme") {
        Some(text) => Theme::from_json(text)?,
        None => Theme::default(),
    };
    let now = match values.get("--now") {
        Some(text) => text.parse().map_err(|_| format!("--now is not a number: {text}"))?,
        None => std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64()),
    };
    let cwd = values
        .remove("--cwd")
        .unwrap_or_else(|| std::env::current_dir().map(|d| d.to_string_lossy().into_owned()).unwrap_or_default());
    let user_home = values.remove("--user-home").unwrap_or_else(|| std::env::var("HOME").unwrap_or_default());
    Ok(Args {
        mode,
        home,
        cwd,
        user_home,
        query: values.remove("--query").unwrap_or_default(),
        all,
        sort,
        settings,
        theme,
        now,
        catching_up,
        chat: values.remove("--chat"),
        messages: values.get("--messages").map_or(Ok(HashSet::new()), |numbers| {
            numbers
                .split(',')
                .map(|n| n.parse().map_err(|_| format!("--messages takes message numbers, not {numbers}")))
                .collect()
        })?,
    })
}

fn print(value: &Value) -> Result<(), String> {
    let mut out = std::io::stdout().lock();
    serde_json::to_writer(&mut out, value).map_err(|e| e.to_string())?;
    out.write_all(b"\n").map_err(|e| e.to_string())
}

fn run() -> Result<(), String> {
    let args = parse_args()?;
    let (root, _) = walk::roots(&args.home);
    let resolved = walk::resolved_root(&root);
    match args.mode.as_str() {
        "stale" => {
            let stored = if index::db_path(&args.home).exists() {
                index::entries(&index::open(&args.home)?, &resolved)?
            } else {
                HashMap::new()
            };
            print(&walk::stale(&args.home, &stored, &resolved))
        }
        "list" => {
            let connection = index::open(&args.home)?;
            let summaries: HashMap<String, Value> =
                index::summaries(&connection, &resolved)?.into_iter().map(|(path, _, _, s)| (path, s)).collect();
            print(&walk::list(&args.home, &summaries, &resolved))
        }
        "query" => {
            let connection = index::open(&args.home)?;
            let sessions = index::sessions(&connection, &resolved, &root.to_string_lossy())?;
            let parsed = query::parse(&args.query, args.now, &args.user_home, &args.cwd);
            let scores: Option<Vec<f64>> = match query::fts_expression(&parsed) {
                Some(expression) => {
                    let found = index::search(&connection, &expression, &resolved).map_err(|e| e.to_string())?;
                    Some(sessions.iter().map(|s| found.get(&s.path).copied().unwrap_or(f64::NAN)).collect())
                }
                None => None,
            };
            let sort = args.sort.unwrap_or(if parsed.ranked() { Sort::Match } else { args.settings.sort });
            let chosen = query::select(&sessions, &parsed, args.all, &args.settings, scores.as_deref(), sort);
            let rows: Vec<Value> = chosen
                .into_iter()
                .map(|i| {
                    let s = &sessions[i];
                    let mut row = json!({"path": s.path, "kind": s.kind(&args.settings).name()});
                    if let Some(score) = scores.as_ref().map(|scores| scores[i]) {
                        row["score"] = json!(score);
                    }
                    row
                })
                .collect();
            print(&Value::Array(rows))
        }
        _ => {
            let connection = index::open(&args.home)?;
            let sessions_root = root.to_string_lossy();
            let mut sessions = index::sessions(&connection, &resolved, &sessions_root)?;
            if let Some(chat) = &args.chat {
                sessions.retain(|s| s.path == *chat);
                if sessions.is_empty() {
                    return Err(format!("not in the index: {chat}"));
                }
            }
            let mut settings = args.settings.clone();
            if let Some(sort) = args.sort.filter(|s| *s != Sort::Match) {
                settings.sort = sort;
            }
            let mut picker = picker::Picker::new(
                sessions,
                settings,
                &args.cwd,
                &args.user_home,
                &resolved,
                args.now,
                &args.query,
                &connection,
            );
            if args.chat.is_some() {
                picker.open_chat(&connection, &args.messages);
            }
            let choice =
                tui::run(picker, connection, args.home.clone(), &sessions_root, &args.theme, args.catching_up)?;
            print(&choice)
        }
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(message) => {
            eprintln!("js-sessions: {message}");
            ExitCode::from(2)
        }
    }
}
