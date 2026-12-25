//! Where a path given to a tool leads, and the other spellings tried when nothing is there.

use icu_normalizer::DecomposingNormalizerBorrowed;
use url::Url;

/// Node's `path.posix.resolve(base, path)`.
fn join(base: &str, path: &str) -> String {
    let mut names: Vec<&str> = Vec::new();
    let from = if path.starts_with('/') { "" } else { base };
    for name in from.split('/').chain(path.split('/')) {
        match name {
            "" | "." => {}
            ".." => drop(names.pop()),
            _ => names.push(name),
        }
    }
    format!("/{}", names.join("/"))
}

/// The path as written, in `cwd`, with `~` and `file://` understood.
fn resolve(path: &str, cwd: &str) -> Result<String, String> {
    if path == "~" || path.starts_with("~/") {
        let home = std::env::home_dir().unwrap_or_default();
        return Ok(join(cwd, &format!("{}{}", home.display(), &path[1..])));
    }
    if path.starts_with("file://") {
        return Ok(join(cwd, &url_path(path)?));
    }
    Ok(join(cwd, path))
}

/// Node's `fileURLToPath`.
fn url_path(href: &str) -> Result<String, String> {
    let url = Url::parse(href).map_err(|_| "Invalid URL")?;
    if url.host_str().is_some_and(|host| !host.is_empty()) {
        return Err("File URL host must be \"localhost\" or empty on linux".to_string());
    }
    if url.path().to_ascii_lowercase().contains("%2f") {
        return Err("File URL path must not include encoded / characters".to_string());
    }
    decode(url.path()).ok_or_else(|| "URI malformed".to_string())
}

/// JavaScript's `decodeURIComponent`; `None` where it throws.
fn decode(text: &str) -> Option<String> {
    let mut bytes = Vec::with_capacity(text.len());
    let mut rest = text.bytes();
    while let Some(byte) = rest.next() {
        bytes.push(match byte {
            b'%' => {
                let mut digit = || (rest.next()? as char).to_digit(16);
                (digit()? * 16 + digit()?) as u8
            }
            _ => byte,
        });
    }
    String::from_utf8(bytes).ok()
}

/// JavaScript's `encodeURIComponent`, with `:` left as it is.
fn encode(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for byte in text.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' => out.push(byte as char),
            b'-' | b'_' | b'.' | b'!' | b'~' | b'*' | b'\'' | b'(' | b')' | b':' => out.push(byte as char),
            _ => out.push_str(&format!("%{byte:02X}")),
        }
    }
    out
}

/// A narrow no-break space before `AM.` and `PM.`, as macOS names screenshots.
fn narrow_am_pm(path: &str) -> String {
    let mut out = String::with_capacity(path.len());
    let mut at = 0;
    while let Some(space) = path[at..].find(' ').map(|i| at + i) {
        out.push_str(&path[at..space]);
        let next = &path.as_bytes()[space + 1..];
        let half = next.len() > 2
            && matches!(next[0], b'A' | b'a' | b'P' | b'p')
            && matches!(next[1], b'M' | b'm')
            && next[2] == b'.';
        out.push(if half { '\u{202F}' } else { ' ' });
        at = space + 1;
    }
    out + &path[at..]
}

fn variants(path: &str) -> [String; 5] {
    let decomposed = DecomposingNormalizerBorrowed::new_nfd().normalize(path).into_owned();
    let curly = |text: &str| text.replace('\'', "\u{2019}");
    [path.to_string(), narrow_am_pm(path), decomposed.clone(), curly(path), curly(&decomposed)]
}

/// The path's variants, then those of the path with its Unicode spaces as plain ones: always ten.
fn forms(path: &str) -> Vec<String> {
    let spaces = |c| matches!(c, '\u{A0}' | '\u{2000}'..='\u{200A}' | '\u{202F}' | '\u{205F}' | '\u{3000}');
    variants(path).into_iter().chain(variants(&path.replace(spaces, " "))).collect()
}

/// The changed spellings of a file URL, each name varied and written back percent-encoded.
fn url_forms(href: &str) -> Vec<String> {
    let Ok(url) = Url::parse(href) else { return Vec::new() };
    let names: Option<Vec<Vec<String>>> = url.path().split('/').map(|name| decode(name).map(|n| forms(&n))).collect();
    let Some(names) = names else { return Vec::new() };
    let changed = (1..names[0].len()).filter(|&form| names.iter().any(|name| name[form] != name[0]));
    changed
        .map(|form| {
            let mut varied = url.clone();
            varied.set_path(&names.iter().map(|name| encode(&name[form])).collect::<Vec<_>>().join("/"));
            varied.to_string()
        })
        .collect()
}

/// Text as Node's `util.inspect` quotes it, cut at 128 characters.
fn quoted(text: &str) -> String {
    let quote = match (text.contains('\''), text.contains('"'), text.contains('`') || text.contains("${")) {
        (true, false, _) => '"',
        (true, true, false) => '`',
        _ => '\'',
    };
    let mut out = String::from(quote);
    for c in text.chars() {
        match c {
            '\n' => out.push_str("\\n"),
            '\t' => out.push_str("\\t"),
            '\r' => out.push_str("\\r"),
            '\x08' => out.push_str("\\b"),
            '\x0C' => out.push_str("\\f"),
            '\\' => out.push_str("\\\\"),
            _ if c == quote => out.extend(['\\', c]),
            '\0'..='\x1F' | '\x7F'..='\u{9F}' => out.push_str(&format!("\\x{:02X}", c as u32)),
            _ => out.push(c),
        }
    }
    out.push(quote);
    let units: Vec<u16> = out.encode_utf16().collect();
    if units.len() > 128 { String::from_utf16_lossy(&units[..128]) + "..." } else { out }
}

/// Where the path may lead, in the order tried, as written first and each place once: a spelling of the path, which is
/// what messages show, and the absolute path it means, by turns.
pub fn places(path: &str, cwd: &str) -> Result<Vec<String>, String> {
    // No other spelling of a path without quotes, spaces or accents.
    let plain = path.bytes().all(|b| b.is_ascii() && b != b' ' && b != b'\'');
    let spellings = match path.starts_with("file://") {
        true => std::iter::once(path.to_string()).chain(url_forms(path)).collect(),
        false if plain => vec![path.to_string()],
        false => forms(path),
    };
    let mut found: Vec<String> = Vec::new();
    for spelling in spellings {
        let absolute = resolve(&spelling, cwd)?;
        if absolute.contains('\0') {
            // Node refuses it before it asks the system.
            let wanted = "The argument 'path' must be a string, Uint8Array, or URL without null bytes.";
            return Err(format!("{wanted} Received {}", quoted(&absolute)));
        }
        if !found.chunks(2).any(|place| place[1] == absolute) {
            found.extend([spelling, absolute]);
        }
    }
    Ok(found)
}
