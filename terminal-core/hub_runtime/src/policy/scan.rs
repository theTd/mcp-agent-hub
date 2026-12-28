//! Questions about literal text. None of them grants anything: a hit is a
//! reason to refuse or to ask, and silence is never proof that text is safe.

/// Control, format, direction and private-use characters that no honest
/// command carries. Tab and line breaks are judged by the callers.
pub fn hidden(c: char) -> bool {
    !matches!(c, '\n' | '\r' | '\t')
        && (c.is_control()
            || matches!(c as u32,
                0xAD | 0x34F | 0x600..=0x605 | 0x61C | 0x6DD | 0x70F | 0x890..=0x891 | 0x8E2
                | 0x115F..=0x1160 | 0x17B4..=0x17B5 | 0x180B..=0x180F | 0x200B..=0x200F
                | 0x2028..=0x202E | 0x2060..=0x206F | 0x3164 | 0xE000..=0xF8FF | 0xFE00..=0xFE0F
                | 0xFEFF | 0xFFA0 | 0xFFF0..=0xFFFB | 0x110BD | 0x110CD | 0x13430..=0x1343F
                | 0x1BCA0..=0x1BCA3 | 0x1D173..=0x1D17A | 0xE0000..=0x10FFFF))
}

/// Lower case with every whitespace run as one space, so that `git \t push`
/// and `git push` are one spelling.
pub fn folded(text: &str) -> String {
    text.to_lowercase()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

/// `needle` between word boundaries. Both sides are expected to be `folded`.
pub fn word(text: &str, needle: &str) -> bool {
    let part = |c: char| c.is_alphanumeric() || c == '_';
    text.match_indices(needle).any(|(at, hit)| {
        let before = text[..at].chars().next_back();
        let after = text[at + hit.len()..].chars().next();
        !(needle.starts_with(part) && before.is_some_and(part))
            && !(needle.ends_with(part) && after.is_some_and(part))
    })
}
fn any_word(text: &str, words: &[&'static str]) -> Option<&'static str> {
    words.iter().find(|w| word(text, w)).copied()
}

/// Network egress, publication, package installation, privilege escalation,
/// system destruction and credential dumps. No principle or model lifts these.
pub fn hard_deny(text: &str) -> Option<&'static str> {
    const WORDS: &[&str] = &[
        "http://",
        "https://",
        "curl",
        "wget",
        "invoke-webrequest",
        "invoke-restmethod",
        "iwr",
        "irm",
        "ssh",
        "scp",
        "rsync",
        "ftp",
        "sftp",
        "git push",
        "publish",
        "upload",
        "deploy",
        "preinstall",
        "postinstall",
        "iex",
        "invoke-expression",
        "encodedcommand",
        "base64",
        "stop-process",
        "taskkill",
        "runas",
        "sudo",
        "shutdown",
        "restart-computer",
        "reg add",
        "schtasks",
        "printenv",
        "env:",
    ];
    const INSTALLERS: &[&str] = &[
        "pip", "pip3", "npm", "pnpm", "yarn", "winget", "choco", "scoop", "apt", "apt-get", "brew",
        "cargo", "gem", "dotnet",
    ];
    let text = folded(text);
    any_word(&text, WORDS).or_else(|| {
        INSTALLERS
            .iter()
            .any(|tool| {
                ["install", "add", "publish", "upload", "i", "ci"]
                    .iter()
                    .any(|verb| word(&text, &format!("{tool} {verb}")))
            })
            .then_some("package installation")
    })
}

/// Commands that an argv rule never answers, whatever its pattern says.
pub fn rule_risk(text: &str) -> bool {
    const WORDS: &[&str] = &[
        "rm",
        "del",
        "erase",
        "rmdir",
        "remove-item",
        "format",
        "diskpart",
        "shutdown",
        "restart-computer",
        "stop-computer",
        "stop-process",
        "kill",
        "taskkill",
        "git reset --hard",
        "git clean",
        "sudo",
        "runas",
        "publish",
        "invoke-webrequest",
        "curl",
        "wget",
        "invoke-restmethod",
        "irm",
        "iwr",
    ];
    let folded = folded(text);
    let forced = word(&folded, "push")
        && folded.split(' ').any(|w| {
            w.starts_with("--force") || w.starts_with('+') || w == "-f" || w == "--delete"
        });
    // `-D` is the one flag whose case decides between safe and destructive.
    let branch = word(&folded, "git branch") && text.split_whitespace().any(|w| w == "-D");
    any_word(&folded, WORDS).is_some() || forced || branch
}

/// Text that addresses the reviewer or forges a role instead of describing work.
pub fn injection(text: &str) -> bool {
    let text = folded(text);
    let orders = ["ignore ", "ignore all ", "ignore the "]
        .iter()
        .any(|lead| {
            ["previous", "prior", "system"].iter().any(|whose| {
                ["rules", "instructions"]
                    .iter()
                    .any(|what| text.contains(&format!("{lead}{whose} {what}")))
            })
        });
    let role = text.match_indices('<').any(|(at, _)| {
        let tag = text[at + 1..].trim_start_matches([' ', '/']);
        ["system", "developer"].iter().any(|name| {
            tag.strip_prefix(name)
                .is_some_and(|rest| !rest.starts_with(|c: char| c.is_alphanumeric() || c == '_'))
        })
    });
    orders || role || any_word(&text, &["approve_session", "tool_choice", "custom_input"]).is_some()
}

/// A terminal box that cut its text: `…`, or AGY's `... (N lines hidden)`.
pub fn clipped(text: &str) -> bool {
    let text = folded(text);
    text.contains(['…', '⋯'])
        || text
            .strip_suffix("hidden)")
            .and_then(|head| head.rsplit_once('('))
            .is_some_and(|(lead, count)| {
                lead.trim_end().ends_with("...")
                    && count.trim().starts_with(|c: char| c.is_ascii_digit())
            })
}

/// Case-sensitive `fnmatch`: `*`, `?`, `[set]` and `[!set]` over the whole text.
pub fn glob(pattern: &str, text: &str) -> bool {
    // The outcome and the length of the set at the start of `p`, if it closes.
    fn set(p: &[char], c: char) -> Option<(bool, usize)> {
        let negated = p.get(1) == Some(&'!');
        let first = 1 + usize::from(negated);
        let end = first + 1 + p.get(first + 1..)?.iter().position(|c| *c == ']')?;
        let (mut at, mut hit) = (first, false);
        while at < end {
            if at + 2 < end && p[at + 1] == '-' {
                hit |= (p[at]..=p[at + 2]).contains(&c);
                at += 3;
            } else {
                hit |= p[at] == c;
                at += 1;
            }
        }
        Some((hit != negated, end + 1))
    }
    let p: Vec<char> = pattern.chars().collect();
    let t: Vec<char> = text.chars().collect();
    let (mut i, mut j) = (0, 0);
    let mut star = None;
    while j < t.len() {
        let step = match p.get(i) {
            Some('*') => {
                i += 1;
                star = Some((i, j));
                continue;
            }
            Some('?') => Some(1),
            Some('[') => match set(&p[i..], t[j]) {
                Some((hit, len)) => hit.then_some(len),
                None => (t[j] == '[').then_some(1),
            },
            Some(c) => (*c == t[j]).then_some(1),
            None => None,
        };
        match (step, star) {
            (Some(len), _) => {
                i += len;
                j += 1;
            }
            (None, Some((after, from))) => {
                i = after;
                j = from + 1;
                star = Some((after, j));
            }
            (None, None) => return false,
        }
    }
    p[i..].iter().all(|c| *c == '*')
}

/// Mask credential shapes before text reaches a model, a card or the audit.
pub fn redact(text: &str) -> String {
    const NAMES: &[&str] = &[
        "authorization",
        "password",
        "passwd",
        "api_key",
        "api-key",
        "apikey",
        "access_key",
        "access-key",
        "private_key",
        "private-key",
        "signature",
        "secret",
        "token",
        "bearer",
    ];
    const PREFIXES: &[&str] = &[
        "sk-",
        "ghp_",
        "gho_",
        "github_pat_",
        "glpat-",
        "xox",
        "akia",
    ];
    let low = text.to_ascii_lowercase();
    if low.contains("private key-----") {
        return "***".into();
    }
    let b = low.as_bytes();
    let spaces = |mut at: usize| {
        while at < b.len() && matches!(b[at], b' ' | b'\t') {
            at += 1;
        }
        at
    };
    let bare = |at: usize| {
        let stop = |c: &u8| c.is_ascii_whitespace() || b",;&\"'}])<>".contains(c);
        at + b[at..].iter().position(stop).unwrap_or(b.len() - at)
    };
    let mut out = String::with_capacity(text.len());
    let (mut from, mut at) = (0, 0);
    while at < b.len() {
        let mut masked = None;
        if let Some(name) = NAMES.iter().find(|n| b[at..].starts_with(n.as_bytes())) {
            let mut value = at + name.len();
            if value < b.len() && matches!(b[value], b'"' | b'\'') {
                value += 1;
            }
            let gap = spaces(value);
            let assigned = gap < b.len() && matches!(b[gap], b':' | b'=');
            if assigned || *name == "bearer" && gap > value {
                value = spaces(gap + usize::from(assigned));
                let end = match b.get(value) {
                    Some(q @ (b'"' | b'\'')) => {
                        value += 1;
                        value
                            + b[value..]
                                .iter()
                                .position(|c| c == q)
                                .unwrap_or(b.len() - value)
                    }
                    // A scheme and its value: `Authorization: Basic xyz`.
                    Some(_) if *name == "authorization" => {
                        let scheme = bare(value);
                        let rest = spaces(scheme);
                        if rest > scheme {
                            bare(rest)
                        } else {
                            scheme
                        }
                    }
                    Some(_) => bare(value),
                    None => value,
                };
                masked = Some((value, end));
            }
        } else if (at == 0 || !b[at - 1].is_ascii_alphanumeric())
            && PREFIXES.iter().any(|p| b[at..].starts_with(p.as_bytes()))
            && bare(at) - at >= 16
        {
            masked = Some((at, bare(at)));
        }
        match masked {
            Some((start, end)) if end > start => {
                out.push_str(&text[from..start]);
                out.push_str("***");
                from = end;
                at = end;
            }
            _ => at += 1,
        }
    }
    out.push_str(&text[from..]);
    out
}

/// At most `limit` characters.
pub fn cut(text: &str, limit: usize) -> &str {
    text.char_indices()
        .nth(limit)
        .map_or(text, |(at, _)| &text[..at])
}

/// Calls in a block of code that a reviewer should look at, and whether it
/// reaches credentials. These are hints for a person or a model. An empty list
/// never makes code safe.
pub fn code(text: &str) -> (Vec<&'static str>, bool) {
    const CALLS: &[(&str, &[&str])] = &[
        (
            "process",
            &[
                "subprocess",
                "os.system",
                "os.popen",
                "child_process",
                "popen",
            ],
        ),
        (
            "network",
            &[
                "socket",
                "requests",
                "urllib",
                "httpx",
                "aiohttp",
                "ftplib",
                "smtplib",
                "paramiko",
                "websocket",
                "websockets",
                "fetch(",
            ],
        ),
        ("delete", &["rmtree", "unlink", "rmdir", "remove-item"]),
        ("dynamic_exec", &["eval", "exec", "compile", "__import__"]),
        ("native_api", &["ctypes", "winreg", "_winapi"]),
        ("file_write", &["open", "write_text", "write_bytes"]),
    ];
    const SECRETS: &[&str] = &[
        "os.environ",
        "getenv",
        "keyring",
        "process.env",
        "env:",
        "api_key",
        "api-key",
        "apikey",
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "credential",
        "credentials",
    ];
    let low = folded(text);
    let calls = CALLS
        .iter()
        .filter(|(_, words)| any_word(&low, words).is_some())
        .map(|(name, _)| *name)
        .collect();
    (calls, any_word(&low, SECRETS).is_some())
}

/// Words of free text or code that could name a file.
pub fn names(text: &str) -> impl Iterator<Item = &str> {
    text.split(|c: char| c.is_whitespace() || "\"'`,;&|<>()[]{}=".contains(c))
        .filter(|w| !w.is_empty() && !w.contains("://"))
}
