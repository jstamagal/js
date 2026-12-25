//! The chats on disk, in exactly the shapes js makes
//! (`session_store.chats`): `<project>/<chat>/session.jsonl`,
//! `<project>/<swarm or bench run>/<member>/session.jsonl`, and
//! `agents/<name>/session.jsonl` under any of them, each live or rotated into
//! the archive tree (`var/archive/sessions/...session.jsonl.xz` or `.gz`).

use std::collections::{BTreeSet, HashMap};
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};

use rayon::prelude::*;
use serde_json::{Map, Value, json};

use crate::session::{display_name, is_generated};

const SESSION_FILE: &str = "session.jsonl";
const RUN_KINDS: [&str; 2] = ["swarm", "bench"];
const ARCHIVE_SUFFIXES: [&str; 2] = [".xz", ".gz"];

/// One chat's record: its live path (under the sessions directory js
/// names), the file that holds its bytes, and that file's stat.
pub struct Record {
    pub live: PathBuf,
    pub archived: bool,
    pub size: i64,
    pub mtime_ns: i64,
    pub mtime: f64,
}

/// A directory and its mirror in the archive tree.
#[derive(Clone)]
struct Place {
    live: PathBuf,
    archive: PathBuf,
}

impl Place {
    fn join(&self, name: &str) -> Place {
        Place { live: self.live.join(name), archive: self.archive.join(name) }
    }

    /// The directories in it, live or only in the archive, hidden names
    /// and symlinks left out, sorted.
    fn child_dirs(&self) -> Vec<String> {
        let mut names = BTreeSet::new();
        for dir in [&self.live, &self.archive] {
            let Ok(entries) = fs::read_dir(dir) else {
                continue;
            };
            for entry in entries.flatten() {
                let Ok(kind) = entry.file_type() else {
                    continue;
                };
                let name = entry.file_name().to_string_lossy().into_owned();
                if kind.is_dir() && !name.starts_with('.') {
                    names.insert(name);
                }
            }
        }
        names.into_iter().collect()
    }

    /// The record in this chat directory, when it exists live or rotated.
    fn record(&self) -> Option<Record> {
        let live = self.live.join(SESSION_FILE);
        if let Ok(info) = fs::metadata(&live)
            && info.is_file()
        {
            return Some(stat(live, false, &info));
        }
        for suffix in ARCHIVE_SUFFIXES {
            let archived = self.archive.join(format!("{SESSION_FILE}{suffix}"));
            if let Ok(info) = fs::symlink_metadata(&archived)
                && info.is_file()
            {
                return Some(stat(live, true, &info));
            }
        }
        None
    }
}

fn stat(live: PathBuf, archived: bool, info: &fs::Metadata) -> Record {
    Record {
        live,
        archived,
        size: info.size() as i64,
        mtime_ns: info.mtime() * 1_000_000_000 + info.mtime_nsec(),
        mtime: info.mtime() as f64 + info.mtime_nsec() as f64 * 1e-9,
    }
}

fn chat_kind(name: &str) -> Option<&str> {
    if is_generated(name) { name.split('-').next() } else { None }
}

/// The record of `chat` and of every subagent run inside it.
fn with_runs(chat: &Place, record: Record, out: &mut Vec<Record>) {
    out.push(record);
    let agents = chat.join("agents");
    for name in agents.child_dirs() {
        let run = agents.join(&name);
        if let Some(record) = run.record() {
            with_runs(&run, record, out);
        }
    }
}

fn chats_in(folder: &Place) -> Vec<Record> {
    let mut out = Vec::new();
    for name in folder.child_dirs() {
        let entry = folder.join(&name);
        if let Some(record) = entry.record() {
            with_runs(&entry, record, &mut out);
        } else if chat_kind(&name).is_some_and(|kind| RUN_KINDS.contains(&kind)) {
            for member in entry.child_dirs() {
                let place = entry.join(&member);
                if let Some(record) = place.record() {
                    with_runs(&place, record, &mut out);
                }
            }
        }
    }
    out
}

/// The home's sessions directory and its archive mirror.
pub fn roots(home: &Path) -> (PathBuf, PathBuf) {
    (home.join("var").join("sessions"), home.join("var").join("archive").join("sessions"))
}

/// The sessions directory as the index names its files: resolved.
pub fn resolved_root(root: &Path) -> String {
    fs::canonicalize(root).unwrap_or_else(|_| root.to_path_buf()).to_string_lossy().into_owned()
}

/// Every chat record under the home, project directories in parallel.
pub fn records(home: &Path) -> Vec<Record> {
    let (live, archive) = roots(home);
    let root = Place { live, archive };
    let folders: Vec<String> = root.child_dirs().into_iter().filter(|name| name.starts_with('-')).collect();
    folders.par_iter().flat_map_iter(|name| chats_in(&root.join(name))).collect()
}

/// The index key of a live path: the same path under the resolved root.
pub fn key(live: &Path, root: &Path, resolved: &str) -> String {
    match live.strip_prefix(root) {
        Ok(relative) => format!("{}/{}", resolved.trim_end_matches('/'), relative.to_string_lossy()),
        Err(_) => live.to_string_lossy().into_owned(),
    }
}

/// What js must index before the index is current: the records whose size
/// or mtime differ from what is stored or that are not stored, and the
/// stored ones whose record is gone.
pub fn stale(home: &Path, stored: &HashMap<String, (i64, i64)>, resolved: &str) -> Value {
    let (root, _) = roots(home);
    let mut seen = std::collections::HashSet::new();
    let mut changed = Vec::new();
    for record in records(home) {
        let key = key(&record.live, &root, resolved);
        if stored.get(&key) != Some(&(record.size, record.mtime_ns)) {
            changed.push(record.live.to_string_lossy().into_owned());
        }
        seen.insert(key);
    }
    let mut gone: Vec<&String> = stored.keys().filter(|k| !seen.contains(*k)).collect();
    gone.sort();
    json!({"stale": changed, "gone": gone})
}

/// Whether a process holds the chat directory (`oslock.locked`): an
/// exclusive non-blocking flock on it fails.
fn in_flight(chat: &Path) -> bool {
    let Ok(dir) = fs::File::open(chat) else {
        return false;
    };
    // SAFETY: flock on a descriptor this function owns; closing it releases.
    let taken = unsafe { libc::flock(dir.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
    taken != 0 && std::io::Error::last_os_error().raw_os_error() == Some(libc::EWOULDBLOCK)
}

/// `js --list-sessions --json`: every chat, newest file first, with what its
/// last start record says (from the index summary) and whether it is live.
pub fn list(home: &Path, summaries: &HashMap<String, Value>, resolved: &str) -> Value {
    let (root, _) = roots(home);
    let root_text = root.to_string_lossy().into_owned();
    let mut records = records(home);
    records.sort_by(|a, b| b.mtime.partial_cmp(&a.mtime).unwrap_or(std::cmp::Ordering::Equal));
    let rows: Vec<Value> = records
        .par_iter()
        .map(|record| {
            let live = record.live.to_string_lossy().into_owned();
            let summary = summaries.get(&key(&record.live, &root, resolved));
            let start = summary.and_then(|s| s.get("start")).filter(|s| s.is_object());
            let field = |name: &str| start.and_then(|s| s.get(name)).cloned().unwrap_or(Value::Null);
            let folder = record
                .live
                .strip_prefix(&root)
                .ok()
                .and_then(|r| r.components().next())
                .map_or(String::new(), |c| c.as_os_str().to_string_lossy().into_owned());
            let chat = fs::canonicalize(record.live.parent().unwrap_or(&record.live))
                .unwrap_or_else(|_| record.live.parent().unwrap_or(&record.live).to_path_buf());
            let title = summary.and_then(|s| s.get("title")).filter(|t| t.is_string()).cloned().unwrap_or(Value::Null);
            let turns = summary.and_then(|s| s.get("user_records")).and_then(Value::as_i64).unwrap_or(0);
            let mut row = Map::new();
            row.insert("agent".into(), field("agent"));
            row.insert("name".into(), json!(display_name(&live, &root_text)));
            row.insert("folder".into(), json!(folder));
            row.insert("path".into(), json!(live));
            row.insert("mtime".into(), json!(record.mtime));
            row.insert("size".into(), json!(record.size));
            row.insert("user_turns".into(), json!(turns));
            row.insert("in_flight".into(), json!(in_flight(&chat)));
            row.insert("archived".into(), json!(record.archived));
            row.insert("cwd".into(), field("cwd"));
            row.insert("caller_key".into(), field("caller_key"));
            row.insert("job_id".into(), field("job_id"));
            row.insert("model".into(), field("model"));
            row.insert("mode".into(), field("mode"));
            row.insert("title".into(), title);
            Value::Object(row)
        })
        .collect();
    Value::Array(rows)
}
