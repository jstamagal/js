//! The js settings the picker reads, passed by js as one JSON object keyed by
//! setting name (`--settings`). A key js leaves out takes the value
//! `defaults/settings.json` ships.

use std::time::Duration;

use serde_json::Value;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Sort {
    /// Best search score first; only while the query has words.
    Match,
    /// Last written to first.
    Last,
    /// Newest start first.
    Started,
    /// By name, title or chat name, A to Z.
    Name,
    /// Most turns first.
    Turns,
}

impl Sort {
    /// The values SESSION_SORT takes, in the order `s` cycles them.
    pub const CYCLE: [Sort; 4] = [Sort::Last, Sort::Started, Sort::Name, Sort::Turns];

    pub fn parse(text: &str) -> Option<Sort> {
        match text {
            "last" => Some(Sort::Last),
            "started" => Some(Sort::Started),
            "name" => Some(Sort::Name),
            "turns" => Some(Sort::Turns),
            "match" => Some(Sort::Match),
            _ => None,
        }
    }

    pub fn next(self) -> Sort {
        let at = Sort::CYCLE.iter().position(|sort| *sort == self).unwrap_or(0);
        Sort::CYCLE[(at + 1) % Sort::CYCLE.len()]
    }
}

#[derive(Debug, Clone)]
pub struct Settings {
    pub hidden_kinds: Vec<String>,
    pub script_modes: Vec<Option<String>>,
    pub quick_turns_max: i64,
    pub quick_tool_calls_max: i64,
    pub quick_reply_characters_max: i64,
    pub sort: Sort,
    /// How long a ^C waits for its second press.
    pub second_press: Duration,
}

impl Default for Settings {
    fn default() -> Self {
        Settings {
            hidden_kinds: ["empty", "quick", "subagent", "script"].map(String::from).to_vec(),
            script_modes: vec![Some("commit".into())],
            quick_turns_max: 1,
            quick_tool_calls_max: 2,
            quick_reply_characters_max: 1000,
            sort: Sort::Last,
            second_press: Duration::from_millis(800),
        }
    }
}

fn int(value: &Value, key: &str) -> Result<i64, String> {
    value.as_i64().or_else(|| value.as_f64().map(|f| f as i64)).ok_or_else(|| format!("{key} is not a number: {value}"))
}

impl Settings {
    pub fn from_json(text: &str) -> Result<Settings, String> {
        let mut settings = Settings::default();
        let parsed: Value = serde_json::from_str(text).map_err(|e| format!("--settings is not JSON: {e}"))?;
        let Value::Object(map) = parsed else {
            return Err("--settings is not a JSON object".into());
        };
        for (key, value) in &map {
            match key.as_str() {
                "SESSION_HIDDEN_KINDS" => {
                    settings.hidden_kinds = match value {
                        Value::Array(items) => items.iter().filter_map(|i| i.as_str().map(String::from)).collect(),
                        _ => Vec::new(),
                    }
                }
                "SESSION_SCRIPT_MODES" => {
                    settings.script_modes = match value {
                        Value::Array(items) => items.iter().map(|i| i.as_str().map(String::from)).collect(),
                        _ => Vec::new(),
                    }
                }
                "SESSION_QUICK_TURNS_MAX" => settings.quick_turns_max = int(value, key)?,
                "SESSION_QUICK_TOOL_CALLS_MAX" => settings.quick_tool_calls_max = int(value, key)?,
                "SESSION_QUICK_REPLY_CHARACTERS_MAX" => settings.quick_reply_characters_max = int(value, key)?,
                "EXIT_ARM_TIMEOUT" => {
                    let seconds = value.as_f64().ok_or_else(|| format!("{key} is not a number: {value}"))?;
                    settings.second_press = Duration::try_from_secs_f64(seconds).unwrap_or(Duration::ZERO);
                }
                "SESSION_SORT" => {
                    let text = value.as_str().unwrap_or("");
                    settings.sort = match Sort::parse(text) {
                        Some(sort) if sort != Sort::Match => sort,
                        _ => {
                            return Err(format!("SESSION_SORT is {value}; it takes last, started, name or turns"));
                        }
                    }
                }
                _ => {}
            }
        }
        Ok(settings)
    }
}

/// The picker's colours: /fset's COLOR_ACCENT, COLOR_OK, COLOR_DIM and
/// COLOR_WARN as `#rrggbb`, each empty for the terminal's own.
#[derive(Debug, Clone, Default)]
pub struct Theme {
    pub accent: String,
    pub ok: String,
    pub dim: String,
    pub warn: String,
}

impl Theme {
    pub fn from_json(text: &str) -> Result<Theme, String> {
        let parsed: Value = serde_json::from_str(text).map_err(|e| format!("--theme is not JSON: {e}"))?;
        let field = |key: &str| parsed.get(key).and_then(Value::as_str).unwrap_or("").to_string();
        Ok(Theme { accent: field("accent"), ok: field("ok"), dim: field("dim"), warn: field("warn") })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn settings_read_by_name_and_default_the_rest() {
        let s = Settings::from_json(r#"{"SESSION_HIDDEN_KINDS": ["empty"], "SESSION_SORT": "turns"}"#).unwrap();
        assert_eq!(s.hidden_kinds, vec!["empty".to_string()]);
        assert_eq!(s.sort, Sort::Turns);
        assert_eq!(s.quick_turns_max, 1);
    }

    #[test]
    fn a_bad_sort_names_the_values() {
        let err = Settings::from_json(r#"{"SESSION_SORT": "size"}"#).unwrap_err();
        assert!(err.contains("last, started, name or turns"));
    }

    #[test]
    fn s_cycles_every_sort() {
        let mut sort = Sort::Last;
        let mut seen = vec![];
        for _ in 0..4 {
            seen.push(sort);
            sort = sort.next();
        }
        assert_eq!(seen, Sort::CYCLE.to_vec());
        assert_eq!(sort, Sort::Last);
    }
}
