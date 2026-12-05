//! The session index js keeps under `var/cache/sessions.sqlite`
//! (`js/session_index.py`). js writes it; this binary only reads it.
//!
//! `sessions(path, size, mtime_ns, info, rows)`: the resolved path of each
//! `session.jsonl`, the size and mtime it was indexed at, its summary (JSON),
//! and its message rows (JSON `[number, ts, who, heading, id]`).
//! `docs(text, lines)`: FTS5, one document per session (rowid = sessions.id),
//! one line per searchable row; `lines` is JSON `[number, who, ts]` per line.

use std::collections::HashMap;
use std::path::Path;

use rayon::prelude::*;
use rusqlite::{Connection, OpenFlags, params};
use serde_json::Value;

use crate::session::{Row, Session};

/// The index layout this binary reads (`session_index._SCHEMA`).
pub const SCHEMA: i64 = 3;
const MARK_OPEN: char = '\x01';
const MARK_CLOSE: char = '\x02';

pub fn db_path(home: &Path) -> std::path::PathBuf {
    home.join("var").join("cache").join("sessions.sqlite")
}

/// A read connection to the index. It is opened read-write so SQLite can
/// use the WAL files js's own connections share, and set query-only.
pub fn open(home: &Path) -> Result<Connection, String> {
    let path = db_path(home);
    if !path.exists() {
        return Err(format!("no session index at {}", path.display()));
    }
    let connection =
        Connection::open_with_flags(&path, OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX)
            .map_err(|e| format!("cannot open {}: {e}", path.display()))?;
    connection.busy_timeout(std::time::Duration::from_secs(5)).map_err(|e| e.to_string())?;
    connection.pragma_update(None, "query_only", true).map_err(|e| e.to_string())?;
    let version: i64 = connection.query_row("PRAGMA user_version", [], |r| r.get(0)).map_err(|e| e.to_string())?;
    if version != SCHEMA {
        return Err(format!(
            "the session index {} has layout {version}; this js-sessions reads layout {SCHEMA}. \
             Run js once from the same checkout to rebuild it.",
            path.display()
        ));
    }
    Ok(connection)
}

fn prefix_of(root: &str) -> String {
    format!("{}/", root.trim_end_matches('/'))
}

/// Every indexed session under `root` (the resolved sessions directory):
/// path -> (size, mtime_ns).
pub fn entries(connection: &Connection, root: &str) -> Result<HashMap<String, (i64, i64)>, String> {
    let prefix = prefix_of(root);
    let mut statement = connection
        .prepare("SELECT path, size, mtime_ns FROM sessions WHERE substr(path, 1, ?1) = ?2")
        .map_err(|e| e.to_string())?;
    let rows = statement
        .query_map(params![prefix.chars().count() as i64, prefix], |r| {
            Ok((r.get::<_, String>(0)?, (r.get::<_, i64>(1)?, r.get::<_, i64>(2)?)))
        })
        .map_err(|e| e.to_string())?;
    rows.collect::<Result<_, _>>().map_err(|e| e.to_string())
}

/// Every indexed session's summary under `root`: path -> JSON.
pub fn summaries(connection: &Connection, root: &str) -> Result<Vec<(String, i64, i64, Value)>, String> {
    let prefix = prefix_of(root);
    let mut statement = connection
        .prepare("SELECT path, size, mtime_ns, info FROM sessions WHERE substr(path, 1, ?1) = ?2")
        .map_err(|e| e.to_string())?;
    let raw: Vec<(String, i64, i64, String)> = statement
        .query_map(params![prefix.chars().count() as i64, prefix], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))
        .map_err(|e| e.to_string())?
        .collect::<Result<_, _>>()
        .map_err(|e| e.to_string())?;
    Ok(raw
        .into_par_iter()
        .map(|(path, size, mtime_ns, info)| {
            let summary = serde_json::from_str(&info).unwrap_or(Value::Null);
            (path, size, mtime_ns, summary)
        })
        .collect())
}

/// The sessions the picker lists, in index order. `root` is the resolved
/// sessions directory, `sessions_root` the one js names, which the links
/// between sessions start with.
pub fn sessions(connection: &Connection, root: &str, sessions_root: &str) -> Result<Vec<Session>, String> {
    let prefix = prefix_of(root);
    let mut statement = connection
        .prepare("SELECT path, mtime_ns, info FROM sessions WHERE substr(path, 1, ?1) = ?2 ORDER BY id")
        .map_err(|e| e.to_string())?;
    let raw: Vec<(String, i64, String)> = statement
        .query_map(params![prefix.chars().count() as i64, prefix], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
        .map_err(|e| e.to_string())?
        .collect::<Result<_, _>>()
        .map_err(|e| e.to_string())?;
    Ok(raw
        .into_par_iter()
        .filter_map(|(path, mtime_ns, info)| {
            let summary: Value = serde_json::from_str(&info).ok()?;
            let mut session = Session::from_summary(path, &summary, Some(mtime_ns as f64 / 1e9), root);
            for link in [&mut session.branch_of, &mut session.parent] {
                if let Some(target) = link.as_mut()
                    && let Some(rest) = target.strip_prefix(&prefix_of(sessions_root))
                {
                    *target = format!("{prefix}{rest}");
                }
            }
            Some(session)
        })
        .collect())
}

/// The message rows of one session.
pub fn rows(connection: &Connection, path: &str) -> Vec<Row> {
    let text: Option<String> =
        connection.query_row("SELECT rows FROM sessions WHERE path = ?1", [path], |r| r.get(0)).ok();
    let Some(Value::Array(items)) = text.and_then(|t| serde_json::from_str(&t).ok()) else {
        return Vec::new();
    };
    items
        .into_iter()
        .filter_map(|item| {
            let Value::Array(f) = item else { return None };
            Some(Row {
                number: f.first()?.as_i64()?,
                ts: f.get(1).and_then(Value::as_f64),
                who: f.get(2).and_then(Value::as_str).unwrap_or("").to_string(),
                heading: f.get(3).and_then(Value::as_str).unwrap_or("").to_string(),
                id: f.get(4).and_then(Value::as_str).map(String::from),
            })
        })
        .collect()
}

/// Session path -> BM25 score (lower ranks higher) for every session under
/// `root` whose text matches the FTS5 `expression`. An expression FTS5
/// cannot parse matches nothing.
pub fn search(connection: &Connection, expression: &str, root: &str) -> Result<HashMap<String, f64>, rusqlite::Error> {
    let prefix = prefix_of(root);
    let mut statement = connection.prepare_cached(
        "SELECT sessions.path, bm25(docs) FROM docs JOIN sessions ON sessions.id = docs.rowid \
         WHERE docs MATCH ?1 AND substr(sessions.path, 1, ?2) = ?3",
    )?;
    let rows = statement.query_map(params![expression, prefix.chars().count() as i64, prefix], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?))
    });
    match rows.and_then(|rows| rows.collect::<Result<HashMap<_, _>, _>>()) {
        Ok(found) => Ok(found),
        Err(rusqlite::Error::SqliteFailure(e, _)) if e.extended_code & 0xff == 1 => Ok(HashMap::new()),
        Err(e) => Err(e),
    }
}

/// A search hit's best-matching row: its number and speaker, its text and
/// the character spans the query matched in it.
#[derive(Debug, Clone, Default)]
pub struct Hit {
    pub number: Option<i64>,
    pub who: String,
    pub line: String,
    pub spans: Vec<(usize, usize)>,
}

/// The index of the line with the most distinct matched terms, its plain
/// text and the matched spans in it, from FTS5 `highlight()` output.
fn best_line(highlighted: &str) -> (Option<usize>, String, Vec<(usize, usize)>) {
    let mut best: (Option<usize>, usize, String, Vec<(usize, usize)>) = (None, 0, String::new(), Vec::new());
    for (index, line) in highlighted.split('\n').enumerate() {
        if !line.contains(MARK_OPEN) {
            continue;
        }
        let mut plain = String::new();
        let mut spans = Vec::new();
        let mut terms = std::collections::HashSet::new();
        let mut position = 0usize;
        let mut inside: Option<(usize, String)> = None;
        for ch in line.chars() {
            if ch == MARK_OPEN && inside.is_none() {
                inside = Some((position, String::new()));
            } else if ch == MARK_CLOSE && inside.is_some() {
                let (start, word) = inside.take().unwrap();
                spans.push((start, position));
                terms.insert(word.to_lowercase());
            } else {
                if let Some((_, word)) = inside.as_mut() {
                    word.push(ch);
                }
                plain.push(ch);
                position += 1;
            }
        }
        if let Some((start, word)) = inside {
            spans.push((start, position));
            terms.insert(word.to_lowercase());
        }
        if terms.len() > best.1 {
            best = (Some(index), terms.len(), plain, spans);
        }
    }
    (best.0, best.2, best.3)
}

/// The best-matching row of the session `path` for `expression`; None
/// when it does not match (or the expression is one FTS5 cannot parse).
pub fn matching_line(connection: &Connection, expression: &str, path: &str) -> Result<Option<Hit>, rusqlite::Error> {
    let mut statement = connection.prepare_cached(
        "SELECT highlight(docs, 0, ?1, ?2), docs.lines FROM docs \
         WHERE docs MATCH ?3 AND docs.rowid = (SELECT id FROM sessions WHERE path = ?4)",
    )?;
    let found = statement.query_row(params![MARK_OPEN.to_string(), MARK_CLOSE.to_string(), expression, path], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?))
    });
    let (highlighted, meta) = match found {
        Ok(found) => found,
        Err(rusqlite::Error::QueryReturnedNoRows) => return Ok(None),
        Err(rusqlite::Error::SqliteFailure(e, _)) if e.extended_code & 0xff == 1 => return Ok(None),
        Err(e) => return Err(e),
    };
    let meta: Value = meta.and_then(|t| serde_json::from_str(&t).ok()).unwrap_or(Value::Null);
    let (index, line, spans) = best_line(&highlighted);
    let entry = index.and_then(|i| meta.get(i));
    Ok(Some(Hit {
        number: entry.and_then(|e| e.get(0)).and_then(Value::as_i64),
        who: entry.and_then(|e| e.get(1)).and_then(Value::as_str).unwrap_or("").to_string(),
        line,
        spans,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_best_line_has_the_most_distinct_terms() {
        let text = "only \u{1}niri\u{2} here\nboth \u{1}niri\u{2} and \u{1}board\u{2}\nnothing";
        let (index, line, spans) = best_line(text);
        assert_eq!(index, Some(1));
        assert_eq!(line, "both niri and board");
        assert_eq!(spans, vec![(5, 9), (14, 19)]);
    }

    #[test]
    fn the_bundled_sqlite_has_fts5_with_porter_and_prefix_indexes() {
        let c = Connection::open_in_memory().unwrap();
        c.execute_batch(
            "CREATE VIRTUAL TABLE docs USING fts5(text, lines UNINDEXED, \
             tokenize='porter unicode61 remove_diacritics 2', prefix='1 2 3');
             INSERT INTO docs(rowid, text, lines) VALUES (1, 'running the picker', '[]');",
        )
        .unwrap();
        let n: i64 = c.query_row("SELECT count(*) FROM docs WHERE docs MATCH '\"run\"*'", [], |r| r.get(0)).unwrap();
        assert_eq!(n, 1);
    }
}
