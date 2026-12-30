//! What a shell command names: programs, literal operands and their direction.
//! This is not a shell. Whatever it cannot read literally is reported as
//! composed or unproven, and neither ever leads to an automatic key press.
use super::{assets, scan};

const META: &[char] = &[
    ';', ',', '&', '|', '<', '>', '`', '$', '%', '!', '*', '?', '[', ']', '{', '}', '(', ')', '^',
    '@', '#', '‘', '’', '“', '”', '\n', '\r',
];
pub const SCRIPTS: &[&str] = &[
    ".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".sh", ".ps1", ".bat", ".cmd", ".rb", ".pl",
    ".lua", ".jar",
];
const DELETES: &[&str] = &[
    "rm",
    "remove-item",
    "del",
    "rmdir",
    "rd",
    "erase",
    "ri",
    "unlink",
    "rimraf",
];
const WRITES: &[&str] = &[
    "touch",
    "mkdir",
    "md",
    "set-content",
    "add-content",
    "clear-content",
    "out-file",
    "new-item",
    "tee",
    "tee-object",
    "truncate",
    "chmod",
    "chown",
];
const COPIES: &[&str] = &["cp", "copy", "copy-item", "xcopy", "robocopy", "install"];
const MOVES: &[&str] = &["mv", "move", "move-item", "rename", "rename-item", "ren"];
const READS: &[&str] = &[
    "get-item",
    "get-content",
    "get-childitem",
    "test-path",
    "ls",
    "cat",
    "type",
    "dir",
    "stat",
    "head",
    "tail",
    "wc",
];
const SEARCHES: &[&str] = &["rg", "grep", "findstr", "select-string"];
const PRINTERS: &[&str] = &["echo", "write-host", "write-output"];
const PIPE_FILTERS: &[&str] = &["select-object", "sort-object", "measure-object"];
const INTERPRETERS: &[&str] = &[
    "python",
    "node",
    "bash",
    "powershell",
    "cmd",
    "ruby",
    "perl",
    "lua",
];
const GIT_READS: &[&str] = &[
    "status",
    "diff",
    "log",
    "show",
    "rev-parse",
    "branch",
    "grep",
    "rev-list",
    "diff-tree",
    "ls-files",
    "ls-tree",
    "cat-file",
    "describe",
    "for-each-ref",
    "name-rev",
    "merge-base",
    "shortlog",
    "blame",
    "show-ref",
    "check-ignore",
];

/// How a tool's shell reads backslashes and spells the flags of a delete.
#[derive(Clone, Copy, PartialEq)]
enum Shell {
    Posix,
    Pwsh,
    Cmd,
    Unknown,
}
impl Shell {
    fn of(tool: &str) -> Self {
        match tool {
            "bash" | "sh" | "zsh" => Self::Posix,
            "powershell" | "pwsh" | "run_command" => Self::Pwsh,
            "cmd" => Self::Cmd,
            _ => Self::Unknown,
        }
    }
    fn delete_flags(self, name: &str) -> &'static [&'static str] {
        match self {
            Self::Posix => &["-r", "-rf", "-fr", "-f"],
            Self::Pwsh => &["-r", "-recurse", "-force", "-path", "-literalpath"],
            Self::Cmd if name == "del" => &["/s", "/q", "/f"],
            Self::Cmd if name == "rmdir" => &["/s", "/q"],
            Self::Cmd => &[],
            Self::Unknown => &["-r"],
        }
    }
}

#[derive(Default)]
struct Segment {
    words: Vec<String>,
    redirects: Vec<(String, &'static str)>,
}

/// Quotes are removed and adjacent parts joined, as every shell does. An
/// unclosed quote or here-document has no literal reading at all; POSIX
/// backslash escapes are recorded so mutations still fail closed while
/// read-only commands and inline scripts can reach the reviewer.
fn lex(command: &str, shell: Shell) -> Option<(Vec<Segment>, bool, bool)> {
    let escapes = matches!(shell, Shell::Posix | Shell::Unknown);
    let mut escaped = false;
    let mut escaped_program = false;
    let mut segments = vec![Segment::default()];
    let mut word: Option<String> = None;
    let mut target: Option<&'static str> = None;
    let mut chars = command.chars().peekable();
    fn end(segments: &mut [Segment], word: &mut Option<String>, target: &mut Option<&'static str>) {
        if let Some(text) = word.take() {
            let last = segments.last_mut().unwrap();
            match target.take() {
                Some(direction) => last.redirects.push((text, direction)),
                None => last.words.push(text),
            }
        }
    }
    while let Some(c) = chars.next() {
        match c {
            '"' | '\'' => {
                let text = word.get_or_insert_default();
                loop {
                    match chars.next()? {
                        q if q == c => break,
                        '\\' if escapes
                            && c == '"'
                            && matches!(chars.peek(), Some('"' | '$' | '`' | '\\')) =>
                        {
                            escaped = true;
                            text.push(chars.next()?);
                        }
                        inner => text.push(inner),
                    }
                }
            }
            ' ' | '\t' => end(&mut segments, &mut word, &mut target),
            ';' | '&' | '|' | '\n' | '\r' | '(' | ')' | '`' => {
                end(&mut segments, &mut word, &mut target);
                target = None;
                segments.push(Segment::default());
            }
            '<' | '>' => {
                // `2>file`: the number is a stream, not an operand.
                if word
                    .as_ref()
                    .is_some_and(|w| w.chars().all(|c| c.is_ascii_digit()))
                {
                    word = None;
                }
                end(&mut segments, &mut word, &mut target);
                if c == '<' && chars.peek() == Some(&'<') {
                    return None;
                }
                while chars.next_if(|n| matches!(n, '>' | '|')).is_some() {}
                if chars.next_if_eq(&'&').is_some() {
                    while chars.next_if(|n| n.is_ascii_digit() || *n == '-').is_some() {}
                } else {
                    target = Some(if c == '<' { "read" } else { "write" });
                }
            }
            '\\' if escapes => {
                escaped = true;
                if target.is_none() && segments.last().is_some_and(|s| s.words.is_empty()) {
                    escaped_program = true;
                }
                word.get_or_insert_default().push(chars.next()?);
            }
            _ => word.get_or_insert_default().push(c),
        }
    }
    end(&mut segments, &mut word, &mut target);
    segments.retain(|s| !s.words.is_empty() || !s.redirects.is_empty());
    Some((segments, escaped, escaped_program))
}

fn version_suffix(rest: &str) -> bool {
    !rest.is_empty() && rest.bytes().all(|b| b.is_ascii_digit() || b == b'.')
}

/// The bare program name: no folder, no `.exe`, one name for its aliases.
pub fn program(word: &str) -> String {
    let leaf = word
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or(word)
        .to_lowercase();
    let leaf = leaf.strip_suffix(".exe").unwrap_or(&leaf);
    if leaf
        .strip_prefix("pythonw")
        .or_else(|| leaf.strip_prefix("python"))
        .or_else(|| leaf.strip_prefix("py"))
        .is_some_and(version_suffix)
    {
        return "python".into();
    }
    match leaf {
        "py" | "python3" | "pythonw" => "python",
        "nodejs" => "node",
        "pwsh" => "powershell",
        "sh" | "zsh" | "dash" | "ash" | "ksh" => "bash",
        other => other,
    }
    .into()
}

pub fn is_script(word: &str) -> bool {
    let low = word.to_lowercase();
    SCRIPTS
        .iter()
        .any(|s| low.len() > s.len() && low.ends_with(s))
}

/// Code handed to another interpreter as text, such as `bash -lc '…'`.
pub fn wraps_code(argv: &[String]) -> bool {
    let Some(first) = argv.first() else {
        return false;
    };
    let args = || argv[1..].iter().map(|a| a.to_lowercase());
    match program(first).as_str() {
        "bash" => args().any(|a| a.starts_with('-') && !a.starts_with("--") && a.contains('c')),
        "cmd" => args().any(|a| a.starts_with("/c") || a.starts_with("/k")),
        "powershell" => args().any(|a| a.starts_with("-c") || a.starts_with("-e")),
        _ => false,
    }
}

/// The argv of a POSIX command made only of plain words. Quotes, escapes,
/// expansions and assignments are ambiguous in text, so they yield nothing.
pub fn plain_argv(tool: &str, command: &str) -> Option<Vec<String>> {
    let plain = |c: char| c.is_alphanumeric() || "_./:=@%+-, ".contains(c);
    if !matches!(tool, "bash" | "sh" | "zsh") || !command.chars().all(plain) {
        return None;
    }
    let argv: Vec<String> = command
        .split(' ')
        .filter(|w| !w.is_empty())
        .map(Into::into)
        .collect();
    (!argv.first()?.contains('=')).then_some(argv)
}

#[derive(Default)]
pub struct Exec {
    pub argv: Vec<String>,
    pub program: String,
    pub script: String,
    /// Literal operands with `read|write|delete|exec|stage|unknown`.
    pub targets: Vec<(String, &'static str)>,
    /// Every literal word, for the protected-name check.
    pub words: Vec<String>,
    /// The text needs a shell to be understood.
    pub composed: bool,
    /// A mutation whose targets are not literal.
    pub unproven: bool,
    /// Inline interpreter code (`python -c`, `node -e`, ...) reaches credentials.
    pub inline_creds: bool,
    /// Every segment is a proven non-executing read/search/filter/git-read command.
    pub pure_read_scripts: bool,
    /// Normalized `(folder, leaf_glob)` pairs to verify on disk during `inspect`.
    pub read_globs: Vec<(String, String)>,
    /// One command, with no assignment or redirection.
    pub simple: bool,
    /// One simple command of the bounded v1 grammar.
    pub bounded: bool,
    pub tags: Vec<&'static str>,
}

pub fn read(tool: &str, command: &str) -> Exec {
    let shell = Shell::of(tool);
    let mut out = Exec {
        composed: command.contains(META),
        ..Exec::default()
    };
    let Some((segments, escaped, escaped_program)) = lex(command, shell) else {
        out.composed = true;
        out.unproven = true;
        return out;
    };
    if escaped {
        out.composed = true;
    }
    out.pure_read_scripts = !segments.is_empty();
    let single = segments.len() == 1;
    let mut mutation = false;
    let mut mentions = false;
    for segment in &segments {
        let mut words = segment.words.as_slice();
        // `NAME=value program …` runs the program.
        while words.len() > 1 && words[0].contains('=') && !words[0].starts_with('-') {
            out.words.push(words[0].clone());
            words = &words[1..];
            out.composed = true;
        }
        let first = words.first();
        let name = first.map(|w| program(w));
        let is_interp = name
            .as_deref()
            .is_some_and(|n| INTERPRETERS.contains(&n));
        if is_interp {
            out.pure_read_scripts = false;
        }
        for (path, direction) in &segment.redirects {
            if !matches!(path.to_lowercase().as_str(), "/dev/null" | "nul") {
                if *direction != "read" {
                    out.pure_read_scripts = false;
                }
                let dir = if is_interp && *direction == "read" {
                    out.pure_read_scripts = false;
                    "exec"
                } else {
                    *direction
                };
                out.targets.push((path.clone(), dir));
            }
            out.words.push(path.clone());
        }
        let (Some(first), Some(name)) = (first, name) else {
            out.pure_read_scripts = false;
            continue;
        };
        out.words.extend(words.iter().cloned());
        if first.contains(['/', '\\']) || is_script(first) {
            out.targets.push((first.clone(), "exec"));
            out.pure_read_scripts = false;
        }
        let args = &words[1..];
        let kind = operands(&name, args, shell, &mut out);
        mutation |= kind == Some(true);
        // `rg --pre cmd` starts a program.
        out.unproven |=
            SEARCHES.contains(&name.as_str()) && args.iter().any(|a| a.starts_with("--pre"));
        // `xargs rm`, `find -exec rm`: a delete word this reading cannot place.
        mentions |= kind.is_none()
            && args.iter().any(|a| {
                let low = scan::folded(a);
                DELETES.iter().any(|d| scan::word(&low, d))
                    || ["-delete", "rmtree", "remove", "delete", "purge"]
                        .iter()
                        .any(|d| scan::word(&low, d))
            });
        if out.program.is_empty() {
            out.bounded = single && !out.composed && bounded(&name, args);
            out.script = words
                .iter()
                .find(|w| !w.starts_with('-') && is_script(w))
                .cloned()
                .unwrap_or_default();
            out.simple =
                single && segment.redirects.is_empty() && words.len() == segment.words.len();
            out.argv = words.to_vec();
            out.program = name;
        }
    }
    let changes_files = mutation
        || out
            .targets
            .iter()
            .any(|(_, d)| matches!(*d, "write" | "delete" | "stage"));
    out.unproven |= mentions
        || (mutation && (out.composed || !single))
        || (escaped && changes_files)
        || escaped_program;
    if out.unproven {
        out.pure_read_scripts = false;
    }
    out
}

fn flag(arg: &str) -> bool {
    arg.starts_with(['-', '–', '—', '―'])
}

/// Record the operands of one simple command. `Some(true)` is a delete or a
/// staging whose exact targets matter, `Some(false)` a command without one.
fn operands(name: &str, args: &[String], shell: Shell, out: &mut Exec) -> Option<bool> {
    let plain: Vec<&String> = args.iter().filter(|a| !flag(a) && !a.is_empty()).collect();
    if DELETES.contains(&name) {
        out.pure_read_scripts = false;
        let flags = shell.delete_flags(name);
        out.unproven |= !["rm", "remove-item", "del", "rmdir"].contains(&name);
        let targets = out.targets.len();
        for arg in args {
            let low = arg.to_lowercase();
            if flags.contains(&low.as_str()) {
                if matches!(low.as_str(), "-r" | "-rf" | "-fr" | "-recurse" | "/s") {
                    out.tags.push("recursive_delete");
                }
            } else if flag(arg) || arg.is_empty() || shell == Shell::Cmd && arg.starts_with('/') {
                out.unproven = true;
            } else {
                out.targets.push((arg.clone(), "delete"));
            }
        }
        out.unproven |= out.targets.len() == targets;
        out.tags.push("delete");
        return Some(true);
    }
    if name == "git" {
        return git(args, out);
    }
    if PRINTERS.contains(&name) {
        return Some(false);
    }
    if PIPE_FILTERS.contains(&name) {
        if args
            .iter()
            .any(|a| a.contains(['{', '}', '&']) || is_script(a))
        {
            out.unproven = true;
        }
        return Some(false);
    }
    if name == "xargs" {
        return xargs(args, shell, out);
    }
    if SEARCHES.contains(&name) {
        return search_operands(name, args, out);
    }
    if MOVES.contains(&name) || COPIES.contains(&name) {
        out.pure_read_scripts = false;
        let recursive = args.iter().any(|a| {
            matches!(
                a.to_lowercase().as_str(),
                "-r" | "-a" | "-rf" | "-recurse" | "--recursive" | "/e" | "/s" | "/mir"
            )
        });
        out.unproven |= recursive;
        for (i, arg) in plain.iter().enumerate() {
            let direction = if i + 1 == plain.len() && i > 0 {
                "write"
            } else if MOVES.contains(&name) {
                "delete"
            } else {
                "read"
            };
            out.targets.push(((*arg).clone(), direction));
        }
        return Some(false);
    }
    if INTERPRETERS.contains(&name) {
        out.pure_read_scripts = false;
        return interpreter_operands(name, args, out);
    }
    if matches!(name, "get-childitem" | "dir" | "ls") {
        let mut i = 0;
        while let Some(arg) = args.get(i) {
            let low = arg.to_lowercase();
            if matches!(
                low.as_str(),
                "-filter" | "-include" | "-exclude" | "-depth" | "-attributes" | "-erroraction"
            ) {
                i += 2;
                continue;
            }
            if low.starts_with("-path:") || low.starts_with("-literalpath:") {
                let plen = if low.starts_with("-literalpath:") {
                    13
                } else {
                    6
                };
                push_read_target(&arg[plen..], out);
                i += 1;
                continue;
            }
            if !flag(arg) && !arg.is_empty() {
                push_read_target(arg, out);
            }
            i += 1;
        }
        return Some(false);
    }
    if matches!(name, "head" | "tail") {
        let mut i = 0;
        while let Some(arg) = args.get(i) {
            if matches!(arg.as_str(), "-n" | "-c" | "--lines" | "--bytes") {
                i += 2;
                continue;
            }
            if !flag(arg) && !arg.is_empty() {
                push_read_target(arg, out);
            }
            i += 1;
        }
        return Some(false);
    }
    let direction = if WRITES.contains(&name) {
        out.pure_read_scripts = false;
        "write"
    } else if READS.contains(&name) {
        "read"
    } else if name == "find" {
        out.pure_read_scripts = false;
        "read"
    } else {
        out.pure_read_scripts = false;
        "unknown"
    };
    for arg in plain {
        let value = match arg.split_once('=') {
            Some((_, value)) if !arg.contains("://") => value,
            _ => arg,
        };
        // Go's own wildcard names the folder in front of it.
        let value = match value.strip_suffix("/...") {
            Some(folder) if name == "go" => folder,
            _ => value,
        };
        // Pytest nodeids (`tests/a.py::test_x`) address a test inside the file.
        let value = if name == "pytest" {
            value.split_once("::").map_or(value, |(file, _)| file)
        } else {
            value
        };
        // Prose and inline code have no separator or no plain spelling. A word
        // that could be a file name stays a target.
        let prose = value.contains(char::is_whitespace) && !value.contains(['/', '\\']);
        if value.is_empty() || direction == "unknown" && prose {
            continue;
        }
        if direction == "read" {
            push_read_target(value, out);
        } else {
            out.targets.push((value.into(), direction));
        }
    }
    (direction != "unknown" && name != "find").then_some(false)
}

/// Normalize a safe relative read-only glob (e.g. `*.py`, `src/*.py`) to its
/// static parent directory so path-boundary validation checks the folder
/// without rejecting wildcards on read-only commands. Any suspicious spelling
/// (`..`, `:`, leading `/` or `~`, env/subshell/class tokens, or a segment that
/// could match a protected asset) is kept verbatim so L0 rejects it.
fn push_read_target(raw: &str, out: &mut Exec) {
    if raw.is_empty() {
        return;
    }
    let text = raw.replace('\\', "/");
    let parts: Vec<&str> = text.split('/').filter(|p| !p.is_empty()).collect();
    let first_wild = parts.iter().position(|p| p.contains(['*', '?']));
    let single_leaf_wild = first_wild.is_some_and(|at| at + 1 == parts.len());
    let safe_glob = single_leaf_wild
        && !text.starts_with(['/', '~'])
        && !text.contains([':', '<', '>', '"', '|', '$', '%', '`', '[', ']', '{', '}'])
        && !text.chars().any(char::is_control)
        && !parts
            .iter()
            .any(|p| *p == ".." || (*p != "." && p.ends_with(['.', ' '])))
        && first_wild.is_some_and(|at| !assets::glob_matches_protected(parts[at]));
    if safe_glob {
        let at = first_wild.unwrap_or(0);
        let folder = if at == 0 {
            ".".to_owned()
        } else {
            parts[..at].join("/")
        };
        out.read_globs.push((folder.clone(), parts[at].to_owned()));
        out.targets.push((folder, "read"));
    } else {
        out.targets.push((raw.into(), "read"));
    }
}

fn inspect_inline_code(code: &str, out: &mut Exec) {
    let (calls, creds) = scan::code(code);
    out.inline_creds |= creds;
    out.tags.push("eval_code");
    let low_code = scan::folded(code);
    if calls.contains(&"delete")
        || low_code.contains(".rm(")
        || [
            "os.remove",
            "os.removedirs",
            "shutil.rmtree",
            "path.unlink",
            "rmsync",
            "unlinksync",
            "rmdirsync",
            "fs.rm",
            "fs.unlink",
            "fs.rmdir",
        ]
        .iter()
        .any(|d| scan::word(&low_code, d))
    {
        out.unproven = true;
    }
    out.tags.extend(calls);
}

fn interpreter_operands(name: &str, args: &[String], out: &mut Exec) -> Option<bool> {
    const SAFE_PY_MODULES: &[&str] = &[
        "pytest",
        "unittest",
        "py_compile",
        "compileall",
        "json.tool",
        "json",
        "dis",
        "ast",
    ];
    let mut i = 0;
    let mut seen_inline = false;
    let mut options_done = false;
    let mut shell_inline = false;
    let mut is_pytest_mod = false;
    while let Some(arg) = args.get(i) {
        let low = arg.to_lowercase();
        if !options_done {
            match name {
                "python" => {
                    if arg == "--" {
                        options_done = true;
                        i += 1;
                        continue;
                    }
                    // `py` launcher version selectors like `-3`, `-2.7`, `-3.11-64`.
                    if arg.starts_with('-')
                        && arg[1..].starts_with(|c: char| c.is_ascii_digit())
                        && arg[1..]
                            .bytes()
                            .all(|b| b.is_ascii_digit() || matches!(b, b'.' | b'-'))
                    {
                        i += 1;
                        continue;
                    }
                    if arg.starts_with("--") {
                        if matches!(
                            arg.as_str(),
                            "--version"
                                | "--help"
                                | "--help-env"
                                | "--help-xoptions"
                                | "--help-all"
                        ) || arg.starts_with("--check-hash-based-pycs=")
                        {
                            i += 1;
                        } else if arg == "--check-hash-based-pycs" {
                            i += 2;
                        } else {
                            out.unproven = true;
                            i += 1;
                        }
                        continue;
                    }
                    if arg.starts_with('-') && arg.len() > 1 {
                        let mut step = 1usize;
                        for (idx, ch) in arg[1..].char_indices() {
                            let rest = &arg[1 + idx + ch.len_utf8()..];
                            match ch {
                                'B' | 'b' | 'd' | 'E' | 'i' | 'I' | 'O' | 'P' | 'q' | 's' | 'S'
                                | 'u' | 'v' | 'x' | 'V' | 'h' => {}
                                'W' | 'X' => {
                                    step = if rest.is_empty() { 2 } else { 1 };
                                    break;
                                }
                                'c' => {
                                    seen_inline = true;
                                    options_done = true;
                                    if !rest.is_empty() {
                                        inspect_inline_code(rest, out);
                                        step = 1;
                                    } else if let Some(code) = args.get(i + 1) {
                                        inspect_inline_code(code, out);
                                        step = 2;
                                    } else {
                                        out.unproven = true;
                                        step = 1;
                                    }
                                    break;
                                }
                                'm' => {
                                    options_done = true;
                                    let (module, s) = if !rest.is_empty() {
                                        (Some(rest), 1)
                                    } else {
                                        (args.get(i + 1).map(String::as_str), 2)
                                    };
                                    match module {
                                        Some(m) if SAFE_PY_MODULES.contains(&m) => {
                                            is_pytest_mod = m == "pytest";
                                        }
                                        _ => out.unproven = true,
                                    }
                                    step = s;
                                    break;
                                }
                                _ => {
                                    out.unproven = true;
                                    step = 1;
                                    break;
                                }
                            }
                        }
                        i += step;
                        continue;
                    }
                }
                "node" => {
                    if arg == "--" {
                        options_done = true;
                        i += 1;
                        continue;
                    }
                    if matches!(arg.as_str(), "-e" | "-p" | "--eval" | "--print") {
                        seen_inline = true;
                        if let Some(code) = args.get(i + 1) {
                            inspect_inline_code(code, out);
                            i += 2;
                        } else {
                            out.unproven = true;
                            i += 1;
                        }
                        continue;
                    }
                    if let Some(code) = arg
                        .strip_prefix("--eval=")
                        .or_else(|| arg.strip_prefix("--print="))
                    {
                        seen_inline = true;
                        inspect_inline_code(code, out);
                        i += 1;
                        continue;
                    }
                    if matches!(
                        arg.as_str(),
                        "-r" | "--require" | "--import" | "--loader" | "--experimental-loader"
                    ) {
                        if let Some(path) = args.get(i + 1) {
                            if !path.is_empty() {
                                out.targets.push((path.clone(), "exec"));
                            } else {
                                out.unproven = true;
                            }
                            i += 2;
                        } else {
                            out.unproven = true;
                            i += 1;
                        }
                        continue;
                    }
                    if let Some(path) = arg
                        .strip_prefix("--require=")
                        .or_else(|| arg.strip_prefix("--import="))
                        .or_else(|| arg.strip_prefix("--loader="))
                        .or_else(|| arg.strip_prefix("--experimental-loader="))
                    {
                        if !path.is_empty() {
                            out.targets.push((path.into(), "exec"));
                        } else {
                            out.unproven = true;
                        }
                        i += 1;
                        continue;
                    }
                    if arg.starts_with('-') && !arg.starts_with("--") && arg.len() > 1 {
                        let mut step = 1usize;
                        for (idx, ch) in arg[1..].char_indices() {
                            let rest = &arg[1 + idx + ch.len_utf8()..];
                            match ch {
                                'c' | 'i' | 'v' | 'h' => {}
                                'e' | 'p' => {
                                    seen_inline = true;
                                    if !rest.is_empty() {
                                        inspect_inline_code(rest, out);
                                        step = 1;
                                    } else if let Some(code) = args.get(i + 1) {
                                        inspect_inline_code(code, out);
                                        step = 2;
                                    } else {
                                        out.unproven = true;
                                        step = 1;
                                    }
                                    break;
                                }
                                'r' => {
                                    if !rest.is_empty() {
                                        out.targets.push((rest.into(), "exec"));
                                        step = 1;
                                    } else if let Some(path) = args.get(i + 1) {
                                        out.targets.push((path.clone(), "exec"));
                                        step = 2;
                                    } else {
                                        out.unproven = true;
                                        step = 1;
                                    }
                                    break;
                                }
                                _ => {
                                    out.unproven = true;
                                    step = 1;
                                    break;
                                }
                            }
                        }
                        i += step;
                        continue;
                    }
                }
                "bash" => {
                    if arg == "--" {
                        options_done = true;
                        i += 1;
                        continue;
                    }
                    if matches!(arg.as_str(), "-o" | "+o") {
                        i += 2;
                        continue;
                    }
                    if arg.starts_with('-') && !arg.starts_with("--") && arg.len() > 1 {
                        let mut step = 1usize;
                        for (idx, ch) in arg[1..].char_indices() {
                            let rest = &arg[1 + idx + ch.len_utf8()..];
                            match ch {
                                'l' | 'e' | 'u' | 'x' | 'f' | 'h' | 'i' | 'm' | 'n' | 'p' | 'r'
                                | 's' | 'v' | 'a' | 'b' | 'k' | 't' | 'B' | 'C' | 'H' | 'P'
                                | 'T' => {}
                                'o' => {
                                    step = if rest.is_empty() { 2 } else { 1 };
                                    break;
                                }
                                'c' => {
                                    seen_inline = true;
                                    options_done = true;
                                    if !rest.is_empty() {
                                        out.unproven = true;
                                        out.inline_creds |= scan::code(rest).1;
                                        step = 1;
                                    } else if let Some(code) = args.get(i + 1) {
                                        shell_inline = true;
                                        out.inline_creds |= scan::code(code).1;
                                        if scan::hard_deny(&code.replace('\\', "")).is_some() {
                                            out.unproven = true;
                                        }
                                        step = 2;
                                    } else {
                                        out.unproven = true;
                                        step = 1;
                                    }
                                    break;
                                }
                                _ => {
                                    out.unproven = true;
                                    step = 1;
                                    break;
                                }
                            }
                        }
                        i += step;
                        continue;
                    }
                }
                "cmd" => {
                    if low.starts_with("/c") || low.starts_with("/k") {
                        seen_inline = true;
                        options_done = true;
                        if low.len() == 2 {
                            if let Some(code) = args.get(i + 1) {
                                shell_inline = true;
                                out.inline_creds |= scan::code(code).1;
                                if scan::hard_deny(&code.replace('^', "")).is_some() {
                                    out.unproven = true;
                                }
                                i += 2;
                            } else {
                                out.unproven = true;
                                i += 1;
                            }
                        } else {
                            out.unproven = true;
                            i += 1;
                        }
                        continue;
                    }
                }
                "powershell" => {
                    let opt = low.split([':', '=']).next().unwrap_or(low.as_str());
                    let is_encoded = matches!(opt, "-e" | "-ec" | "/e" | "/ec")
                        || (opt.starts_with("-en") && "-encodedcommand".starts_with(opt))
                        || (opt.starts_with("/en") && "/encodedcommand".starts_with(opt))
                        || opt.starts_with("-encoded")
                        || opt.starts_with("/encoded");
                    if is_encoded {
                        seen_inline = true;
                        options_done = true;
                        out.unproven = true;
                        i += 1;
                        continue;
                    }
                    if matches!(low.as_str(), "-ep" | "-executionpolicy")
                        || (low.starts_with("-ex") && "-executionpolicy".starts_with(low.as_str()))
                    {
                        if args.get(i + 1).is_some_and(|v| !flag(v)) {
                            i += 2;
                        } else {
                            out.unproven = true;
                            i += 1;
                        }
                        continue;
                    }
                    if low.starts_with("-c") || low.starts_with("/c") {
                        seen_inline = true;
                        options_done = true;
                        if matches!(low.as_str(), "-c" | "-command") {
                            if let Some(code) = args.get(i + 1) {
                                shell_inline = true;
                                out.inline_creds |= scan::code(code).1;
                                if scan::hard_deny(&code.replace('`', "").replace('\\', ""))
                                    .is_some()
                                {
                                    out.unproven = true;
                                }
                                i += 2;
                            } else {
                                out.unproven = true;
                                i += 1;
                            }
                        } else {
                            out.unproven = true;
                            i += 1;
                        }
                        continue;
                    }
                    if let Some(colon) = low.find(':') {
                        let opt_part = &low[..colon];
                        if opt_part.starts_with("-f") && "-file".starts_with(opt_part) {
                            options_done = true;
                            let orig = &arg[colon + 1..];
                            if !orig.is_empty() {
                                out.targets.push((orig.into(), "exec"));
                            }
                            i += 1;
                            continue;
                        }
                    }
                    if low.starts_with("-f") && "-file".starts_with(low.as_str()) {
                        options_done = true;
                        if let Some(path) = args.get(i + 1) {
                            if !path.is_empty() {
                                out.targets.push((path.clone(), "exec"));
                            } else {
                                out.unproven = true;
                            }
                            i += 2;
                        } else {
                            out.unproven = true;
                            i += 1;
                        }
                        continue;
                    }
                }
                "ruby" => {
                    if arg == "--" {
                        options_done = true;
                        i += 1;
                        continue;
                    }
                    if arg.starts_with('-') && !arg.starts_with("--") && arg.len() > 1 {
                        let mut step = 1usize;
                        for (idx, ch) in arg[1..].char_indices() {
                            let rest = &arg[1 + idx + ch.len_utf8()..];
                            match ch {
                                'w' | 'v' | 'd' | 'n' | 'p' | 'a' | 'l' | 's' | 'c' | 'S' | 'W'
                                | 'h' => {}
                                'E' | 'I' | 'F' | 'K' | 'x' => {
                                    step = if rest.is_empty() { 2 } else { 1 };
                                    break;
                                }
                                'C' => {
                                    if !rest.is_empty() {
                                        out.targets.push((rest.into(), "read"));
                                        step = 1;
                                    } else if let Some(dir) = args.get(i + 1) {
                                        out.targets.push((dir.clone(), "read"));
                                        step = 2;
                                    } else {
                                        out.unproven = true;
                                        step = 1;
                                    }
                                    break;
                                }
                                'r' => {
                                    if !rest.is_empty() {
                                        out.targets.push((rest.into(), "exec"));
                                        step = 1;
                                    } else if let Some(path) = args.get(i + 1) {
                                        out.targets.push((path.clone(), "exec"));
                                        step = 2;
                                    } else {
                                        out.unproven = true;
                                        step = 1;
                                    }
                                    break;
                                }
                                'e' => {
                                    seen_inline = true;
                                    if !rest.is_empty() {
                                        inspect_inline_code(rest, out);
                                        step = 1;
                                    } else if let Some(code) = args.get(i + 1) {
                                        inspect_inline_code(code, out);
                                        step = 2;
                                    } else {
                                        out.unproven = true;
                                        step = 1;
                                    }
                                    break;
                                }
                                _ => {
                                    out.unproven = true;
                                    step = 1;
                                    break;
                                }
                            }
                        }
                        i += step;
                        continue;
                    }
                }
                "perl" => {
                    if arg == "--" {
                        options_done = true;
                        i += 1;
                        continue;
                    }
                    if arg.starts_with('-') && !arg.starts_with("--") && arg.len() > 1 {
                        let mut step = 1usize;
                        for (idx, ch) in arg[1..].char_indices() {
                            let rest = &arg[1 + idx + ch.len_utf8()..];
                            match ch {
                                'w' | 'n' | 'p' | 'a' | 'l' | 's' | 'T' | 't' | 'v' | 'c' | 'h'
                                | '0' => {}
                                'I' | 'F' => {
                                    step = if rest.is_empty() { 2 } else { 1 };
                                    break;
                                }
                                'e' | 'E' => {
                                    seen_inline = true;
                                    if !rest.is_empty() {
                                        inspect_inline_code(rest, out);
                                        step = 1;
                                    } else if let Some(code) = args.get(i + 1) {
                                        inspect_inline_code(code, out);
                                        step = 2;
                                    } else {
                                        out.unproven = true;
                                        step = 1;
                                    }
                                    break;
                                }
                                _ => {
                                    out.unproven = true;
                                    step = 1;
                                    break;
                                }
                            }
                        }
                        i += step;
                        continue;
                    }
                }
                _ => {
                    // `lua` and any other case-sensitive script interpreter.
                    if arg == "--" {
                        options_done = true;
                        i += 1;
                        continue;
                    }
                    if arg.starts_with('-') && !arg.starts_with("--") && arg.len() > 1 {
                        let mut step = 1usize;
                        for (idx, ch) in arg[1..].char_indices() {
                            let rest = &arg[1 + idx + ch.len_utf8()..];
                            match ch {
                                'i' | 'v' | 'W' | 'E' => {}
                                'e' => {
                                    seen_inline = true;
                                    if !rest.is_empty() {
                                        inspect_inline_code(rest, out);
                                        step = 1;
                                    } else if let Some(code) = args.get(i + 1) {
                                        inspect_inline_code(code, out);
                                        step = 2;
                                    } else {
                                        out.unproven = true;
                                        step = 1;
                                    }
                                    break;
                                }
                                _ => {
                                    out.unproven = true;
                                    step = 1;
                                    break;
                                }
                            }
                        }
                        i += step;
                        continue;
                    }
                }
            }
        }
        if !flag(arg) && !arg.is_empty() {
            if !seen_inline {
                options_done = true;
            }
            let value = match arg.split_once('=') {
                Some((_, value)) if !arg.contains("://") => value,
                _ => arg,
            };
            let value = if is_pytest_mod {
                value.split_once("::").map_or(value, |(file, _)| file)
            } else {
                value
            };
            let prose = value.contains(char::is_whitespace) && !value.contains(['/', '\\']);
            if !value.is_empty() && !prose {
                let dir = if seen_inline { "unknown" } else { "exec" };
                out.targets.push((value.into(), dir));
            }
        }
        i += 1;
    }
    if shell_inline {
        // Keep `mentions` active on `sh -c ...` / `cmd /c ...` so delete wrappers fail closed.
        return None;
    }
    Some(false)
}

fn xargs(args: &[String], shell: Shell, out: &mut Exec) -> Option<bool> {
    let mut i = 0;
    while let Some(arg) = args.get(i) {
        if arg == "-a" || arg == "--arg-file" {
            if let Some(p) = args.get(i + 1) {
                push_read_target(p, out);
            }
            i += 2;
            continue;
        }
        if let Some(p) = arg.strip_prefix("--arg-file=") {
            push_read_target(p, out);
            i += 1;
            continue;
        }
        if arg.starts_with("-a") && arg.len() > 2 {
            push_read_target(&arg[2..], out);
            i += 1;
            continue;
        }
        if matches!(
            arg.as_str(),
            "-I" | "-L"
                | "-n"
                | "-P"
                | "-d"
                | "-s"
                | "-E"
                | "--max-lines"
                | "--max-args"
                | "--max-procs"
                | "--delimiter"
                | "--max-chars"
        ) {
            i += 2;
            continue;
        }
        if !arg.starts_with("--")
            && arg.len() > 2
            && matches!(
                arg.get(..2),
                Some("-I" | "-L" | "-n" | "-P" | "-d" | "-s" | "-E")
            )
        {
            i += 1;
            continue;
        }
        if matches!(
            arg.as_str(),
            "-0" | "--null"
                | "-r"
                | "--no-run-if-empty"
                | "-t"
                | "--verbose"
                | "-x"
                | "--exit"
                | "-p"
                | "--interactive"
                | "-o"
                | "--open-tty"
                | "--replace"
                | "--eof"
                | "--"
        ) || [
            "--replace=",
            "--max-lines=",
            "--max-args=",
            "--max-procs=",
            "--delimiter=",
            "--max-chars=",
            "--eof=",
            "--process-slot-var=",
        ]
        .iter()
        .any(|p| arg.starts_with(p))
        {
            let stop = arg == "--";
            i += 1;
            if stop {
                break;
            }
            continue;
        }
        if flag(arg) {
            out.unproven = true;
            i += 1;
            continue;
        }
        break;
    }
    let Some(arg) = args.get(i) else {
        out.pure_read_scripts = false;
        return None;
    };
    let inner = program(arg);
    if !(READS.contains(&inner.as_str())
        || SEARCHES.contains(&inner.as_str())
        || PRINTERS.contains(&inner.as_str())
        || PIPE_FILTERS.contains(&inner.as_str()))
    {
        out.pure_read_scripts = false;
    }
    if arg.contains(['/', '\\']) || is_script(arg) {
        out.targets.push((arg.clone(), "exec"));
        out.pure_read_scripts = false;
    }
    let inner_args = &args[i + 1..];
    if INTERPRETERS.contains(&inner.as_str())
        && !inner_args.iter().any(|a| {
            let low = a.to_lowercase();
            matches!(low.as_str(), "-c" | "-e" | "-p" | "/c" | "/k" | "-command")
        })
    {
        out.unproven = true;
    }
    let tags_before = out.tags.len();
    let kind = operands(&inner, inner_args, shell, out);
    // If xargs invokes a delete/staging/write/copy/move/git_write command, its targets come from stdin and are not literal.
    if kind == Some(true)
        || WRITES.contains(&inner.as_str())
        || MOVES.contains(&inner.as_str())
        || COPIES.contains(&inner.as_str())
        || out.tags[tags_before..].contains(&"git_write")
    {
        out.unproven = true;
    }
    kind
}

enum ShortOpt<'a> {
    Consumed,
    TakesNext,
    Pattern { takes_next: bool },
    PatternFile(Option<&'a str>),
    Unknown,
}

fn walk_search_short<'a>(arg: &'a str, bools: &str, values: &str) -> ShortOpt<'a> {
    for (idx, ch) in arg[1..].char_indices() {
        let rest = &arg[1 + idx + ch.len_utf8()..];
        if ch == 'e' {
            return ShortOpt::Pattern {
                takes_next: rest.is_empty(),
            };
        }
        if ch == 'f' {
            return ShortOpt::PatternFile((!rest.is_empty()).then_some(rest));
        }
        if values.contains(ch) {
            return if rest.is_empty() {
                ShortOpt::TakesNext
            } else {
                ShortOpt::Consumed
            };
        }
        if bools.contains(ch) {
            continue;
        }
        return ShortOpt::Unknown;
    }
    ShortOpt::Consumed
}

fn search_operands(name: &str, args: &[String], out: &mut Exec) -> Option<bool> {
    if args.iter().any(|a| a == "--pre" || a.starts_with("--pre=")) {
        out.unproven = true;
    }
    if name == "select-string" {
        let mut i = 0;
        let mut has_pattern = args.iter().any(|a| {
            let low = a.to_lowercase();
            low == "-pattern" || low.starts_with("-pattern:")
        });
        while let Some(arg) = args.get(i) {
            let low = arg.to_lowercase();
            if matches!(
                low.as_str(),
                "-pattern" | "-encoding" | "-context" | "-exclude" | "-include"
            ) {
                i += 2;
                continue;
            }
            if matches!(low.as_str(), "-path" | "-literalpath") {
                if let Some(p) = args.get(i + 1) {
                    push_read_target(p, out);
                }
                i += 2;
                continue;
            }
            if low.starts_with("-path:") || low.starts_with("-literalpath:") {
                let plen = if low.starts_with("-literalpath:") {
                    13
                } else {
                    6
                };
                push_read_target(&arg[plen..], out);
                i += 1;
                continue;
            }
            if !flag(arg) && !arg.is_empty() {
                if !has_pattern {
                    has_pattern = true;
                } else {
                    push_read_target(arg, out);
                }
            }
            i += 1;
        }
        return Some(false);
    }
    if name == "findstr" {
        let mut skipped_pattern = false;
        for arg in args {
            let low = arg.to_lowercase();
            if flag(arg) || low.starts_with('/') {
                if low.starts_with("/c:") || low.starts_with("/g:") {
                    skipped_pattern = true;
                }
                if let Some(path) = arg.strip_prefix("/g:").or_else(|| arg.strip_prefix("/G:")) {
                    push_read_target(path, out);
                }
                if let Some(path) = arg.strip_prefix("/f:").or_else(|| arg.strip_prefix("/F:")) {
                    push_read_target(path, out);
                    out.unproven = true;
                }
                continue;
            }
            if !skipped_pattern {
                skipped_pattern = true;
                continue;
            }
            push_read_target(arg, out);
        }
        return Some(false);
    }
    // `rg` and `grep`
    let (bools, values) = if name == "rg" {
        ("abcFHhIiLlNnoPpQqSsUuvVwxz0.", "ABCdEgjMmrtT")
    } else {
        ("abcEFGHhIiLlnoPQRrsTUuvVwxZz0123456789", "ABCDdm")
    };
    let takes_long_value = |arg: &str| {
        matches!(
            arg,
            "--regexp"
                | "--glob"
                | "--iglob"
                | "--type"
                | "--type-not"
                | "--after-context"
                | "--before-context"
                | "--context"
                | "--max-count"
                | "--max-depth"
                | "--sort"
                | "--sortr"
                | "--encoding"
                | "--threads"
                | "--include"
                | "--exclude"
                | "--exclude-dir"
                | "--label"
        ) || (name == "rg" && arg == "--color")
    };
    let pre_sep = args
        .iter()
        .position(|a| a == "--")
        .map_or(args, |at| &args[..at]);
    let mut has_pattern = false;
    let mut j = 0;
    while let Some(arg) = pre_sep.get(j) {
        if matches!(arg.as_str(), "--files" | "--regexp" | "--file")
            || arg.starts_with("--regexp=")
            || arg.starts_with("--file=")
        {
            has_pattern = true;
            j += if matches!(arg.as_str(), "--regexp" | "--file") {
                2
            } else {
                1
            };
        } else if arg.starts_with('-') && !arg.starts_with("--") && arg.len() > 1 {
            match walk_search_short(arg, bools, values) {
                ShortOpt::Pattern { takes_next } => {
                    has_pattern = true;
                    j += if takes_next { 2 } else { 1 };
                }
                ShortOpt::PatternFile(attached) => {
                    has_pattern = true;
                    j += if attached.is_some() { 1 } else { 2 };
                }
                ShortOpt::TakesNext => j += 2,
                ShortOpt::Consumed | ShortOpt::Unknown => j += 1,
            }
        } else if takes_long_value(arg) {
            j += 2;
        } else {
            j += 1;
        }
    }
    let mut i = 0;
    let mut after_sep = false;
    while let Some(arg) = args.get(i) {
        if !after_sep && arg == "--" {
            after_sep = true;
            i += 1;
            continue;
        }
        if !after_sep && flag(arg) {
            if arg == "--file" {
                has_pattern = true;
                if let Some(p) = args.get(i + 1) {
                    push_read_target(p, out);
                } else {
                    out.unproven = true;
                }
                i += 2;
                continue;
            }
            if let Some(p) = arg.strip_prefix("--file=") {
                has_pattern = true;
                push_read_target(p, out);
                i += 1;
                continue;
            }
            if arg.starts_with('-') && !arg.starts_with("--") && arg.len() > 1 {
                match walk_search_short(arg, bools, values) {
                    ShortOpt::Pattern { takes_next } => {
                        has_pattern = true;
                        i += if takes_next { 2 } else { 1 };
                    }
                    ShortOpt::PatternFile(Some(p)) => {
                        has_pattern = true;
                        push_read_target(p, out);
                        i += 1;
                    }
                    ShortOpt::PatternFile(None) => {
                        has_pattern = true;
                        if let Some(p) = args.get(i + 1) {
                            push_read_target(p, out);
                        } else {
                            out.unproven = true;
                        }
                        i += 2;
                    }
                    ShortOpt::TakesNext => i += 2,
                    ShortOpt::Consumed => i += 1,
                    ShortOpt::Unknown => {
                        out.unproven = true;
                        i += 1;
                    }
                }
                continue;
            }
            i += if takes_long_value(arg) { 2 } else { 1 };
            continue;
        }
        if !has_pattern {
            has_pattern = true;
            i += 1;
            continue;
        }
        if !arg.is_empty() && arg != "{}" {
            push_read_target(arg, out);
        }
        i += 1;
    }
    Some(false)
}

fn git(args: &[String], out: &mut Exec) -> Option<bool> {
    if args.iter().any(|a| a == "push") {
        out.tags.push("git_push");
    }
    let mut i = 0;
    while let Some(arg) = args.get(i) {
        match arg.as_str() {
            "--no-optional-locks"
            | "--no-pager"
            | "-p"
            | "--paginate"
            | "-P"
            | "--literal-pathspecs"
            | "--glob-pathspecs"
            | "--noglob-pathspecs"
            | "--icase-pathspecs"
            | "--no-replace-objects"
            | "--no-lazy-fetch" => i += 1,
            "-C" => {
                let Some(dir) = args.get(i + 1) else {
                    out.unproven = true;
                    return None;
                };
                out.targets.push((dir.clone(), "read"));
                i += 2;
            }
            _ if arg.starts_with("-C") && arg.len() > 2 => {
                out.targets.push((arg[2..].to_owned(), "read"));
                i += 1;
            }
            _ => break,
        }
    }
    let Some(sub) = args.get(i) else {
        return Some(false);
    };
    let rest = &args[i + 1..];
    let mut add = |direction: &'static str| {
        let mut skip = false;
        for arg in rest {
            let message = std::mem::replace(&mut skip, matches!(arg.as_str(), "-m" | "--message"));
            if !message && !arg.starts_with('-') && !arg.is_empty() {
                // `HEAD:path` and `rev:path` name content inside the repository.
                let path = arg
                    .split_once(':')
                    .filter(|(rev, _)| rev.len() > 1)
                    .map_or(arg.as_str(), |(_, path)| path);
                if !path.is_empty() {
                    out.targets.push((path.into(), direction));
                }
            }
        }
    };
    match sub.as_str() {
        s if GIT_READS.contains(&s) => {
            let sep = rest.iter().position(|a| a == "--");
            let flags_part = sep.map_or(rest, |at| &rest[..at]);
            let opt_matches = |arg: &str, full: &str, min_prefix: &str| {
                let name = arg.split('=').next().unwrap_or(arg);
                name.starts_with(min_prefix) && full.starts_with(name)
            };
            const BRANCH_READ_LONG: &[&str] = &[
                "--all",
                "--remotes",
                "--verbose",
                "--list",
                "--quiet",
                "--ignore-case",
                "--show-current",
                "--color",
                "--no-color",
                "--column",
                "--no-column",
                "--abbrev",
                "--no-abbrev",
                "--format",
                "--sort",
                "--contains",
                "--no-contains",
                "--merged",
                "--no-merged",
                "--points-at",
                "--omit-empty",
                "--forked",
            ];
            let branch_flag_safe = |a: &str| {
                if a.starts_with("--") {
                    let name = a.split('=').next().unwrap_or(a);
                    BRANCH_READ_LONG.contains(&name)
                } else if a.starts_with('-') && a.len() > 1 {
                    a[1..].chars().all(|c| "arvlqi".contains(c))
                } else {
                    false
                }
            };
            let branch_unsafe = s == "branch"
                && flags_part
                    .iter()
                    .any(|a| a.starts_with('-') && !branch_flag_safe(a));
            let has_list = flags_part.iter().any(|a| {
                a == "--list"
                    || (a.starts_with('-')
                        && !a.starts_with("--")
                        && a[1..].chars().all(|c| "arvlqi".contains(c))
                        && a[1..].contains('l'))
            });
            // Listing is a query. Creating, modifying or deleting a branch is not.
            let query = s != "branch"
                || (!branch_unsafe
                    && sep.is_none()
                    && (has_list || flags_part.iter().all(|a| a.starts_with('-'))));
            let unsafe_flag = flags_part.iter().any(|a| {
                a.starts_with("-O")
                    || (s == "grep"
                        && a.starts_with('-')
                        && !a.starts_with("--")
                        && a[1..].contains('O'))
                    || a.starts_with("--output")
                    || a.starts_with("--open-files-in-pager")
                    || a.starts_with("--ext-diff")
                    || a.starts_with("--textconv")
                    || opt_matches(a, "--output", "--out")
                    || opt_matches(a, "--open-files-in-pager", "--op")
                    || opt_matches(a, "--ext-diff", "--ext")
                    || opt_matches(a, "--textconv", "--textc")
            });
            let changes = branch_unsafe || unsafe_flag || (s == "branch" && !query);
            if query && !changes {
                out.tags.push("git_read");
            } else {
                out.pure_read_scripts = false;
            }
            out.unproven |= changes;
            git_read_targets(s, rest, out);
            Some(false)
        }
        "add" => {
            out.pure_read_scripts = false;
            add("stage");
            out.unproven |= rest.iter().any(|a| a.starts_with('-') && a != "--")
                || rest.iter().all(|a| a.starts_with('-'));
            out.tags.push("git_stage");
            Some(true)
        }
        "commit" | "checkout" | "switch" | "worktree" => {
            out.pure_read_scripts = false;
            let creates = matches!(
                (sub.as_str(), rest.first().map(String::as_str)),
                ("commit", Some("-m" | "--message"))
                    | ("checkout", Some("-b"))
                    | ("switch", Some("-c"))
                    | ("worktree", Some("add"))
            );
            if sub == "worktree" && creates {
                if let Some(path) = rest[1..].iter().find(|a| !a.starts_with('-')) {
                    out.targets.push((path.clone(), "write"));
                }
            }
            out.unproven |= !creates;
            out.tags.push("git_write");
            Some(false)
        }
        // Everything else may rewrite the tree, the index or a remote.
        _ => {
            out.pure_read_scripts = false;
            add("unknown");
            out.unproven = true;
            None
        }
    }
}

fn git_read_targets(sub: &str, rest: &[String], out: &mut Exec) {
    let sep = rest.iter().position(|a| a == "--");
    let before = sep.map_or(rest, |at| &rest[..at]);
    let after = sep.map_or(&[][..], |at| &rest[at + 1..]);
    for path in after {
        push_read_target(path, out);
    }
    if sub == "grep" {
        const GG_BOOLS: &str = "acEFGhHIilLnopPqrvVwWz0123456789";
        const GG_VALUES: &str = "ABCm";
        let takes_gg_long = |arg: &str| {
            matches!(
                arg,
                "--max-count"
                    | "--max-depth"
                    | "--threads"
                    | "--after-context"
                    | "--before-context"
                    | "--context"
            )
        };
        let mut has_pattern = false;
        let mut j = 0;
        while let Some(arg) = before.get(j) {
            if arg.starts_with('-') && !arg.starts_with("--") && arg.len() > 1 {
                match walk_search_short(arg, GG_BOOLS, GG_VALUES) {
                    ShortOpt::Pattern { takes_next } => {
                        has_pattern = true;
                        j += if takes_next { 2 } else { 1 };
                    }
                    ShortOpt::PatternFile(attached) => {
                        has_pattern = true;
                        j += if attached.is_some() { 1 } else { 2 };
                    }
                    ShortOpt::TakesNext => j += 2,
                    ShortOpt::Consumed | ShortOpt::Unknown => j += 1,
                }
            } else if takes_gg_long(arg) {
                j += 2;
            } else {
                j += 1;
            }
        }
        let mut i = 0;
        while let Some(arg) = before.get(i) {
            if arg.starts_with('-') && !arg.starts_with("--") && arg.len() > 1 {
                match walk_search_short(arg, GG_BOOLS, GG_VALUES) {
                    ShortOpt::Pattern { takes_next } => {
                        has_pattern = true;
                        i += if takes_next { 2 } else { 1 };
                    }
                    ShortOpt::PatternFile(Some(p)) => {
                        has_pattern = true;
                        push_read_target(p, out);
                        i += 1;
                    }
                    ShortOpt::PatternFile(None) => {
                        has_pattern = true;
                        if let Some(p) = before.get(i + 1) {
                            push_read_target(p, out);
                        } else {
                            out.unproven = true;
                        }
                        i += 2;
                    }
                    ShortOpt::TakesNext => i += 2,
                    ShortOpt::Consumed => i += 1,
                    ShortOpt::Unknown => {
                        out.unproven = true;
                        i += 1;
                    }
                }
                continue;
            }
            if takes_gg_long(arg) {
                i += 2;
                continue;
            }
            if flag(arg) {
                i += 1;
                continue;
            }
            if !has_pattern {
                has_pattern = true;
                i += 1;
                continue;
            }
            // Only positional args after `--` or after the pattern when `--` is omitted are pathspecs.
            if sep.is_none() {
                push_read_target(arg, out);
            }
            i += 1;
        }
        return;
    }
    let mut i = 0;
    while let Some(arg) = before.get(i) {
        if matches!(
            arg.as_str(),
            "-n" | "--max-count"
                | "--skip"
                | "-S"
                | "-G"
                | "-L"
                | "--format"
                | "--grep"
                | "--author"
                | "--committer"
                | "--since"
                | "--until"
                | "--after"
                | "--before"
                | "--exclude"
        ) {
            i += 2;
            continue;
        }
        if matches!(arg.as_str(), "--exclude-from" | "-X") {
            if let Some(p) = before.get(i + 1) {
                push_read_target(p, out);
            }
            i += 2;
            continue;
        }
        if flag(arg) || arg.is_empty() {
            i += 1;
            continue;
        }
        // `HEAD:path`, `rev:path`, or staged `:path` / `:0:path` names repository content; inspect its path component.
        if let Some((rev, path)) = arg.split_once(':') {
            if rev.len() > 1 && !path.is_empty() {
                push_read_target(path, out);
                i += 1;
                continue;
            }
            if rev.is_empty() && matches!(sub, "show" | "cat-file") && !path.is_empty() {
                let staged = path
                    .strip_prefix("0:")
                    .or_else(|| path.strip_prefix("1:"))
                    .or_else(|| path.strip_prefix("2:"))
                    .or_else(|| path.strip_prefix("3:"))
                    .unwrap_or(path);
                if !staged.is_empty() {
                    push_read_target(staged, out);
                    i += 1;
                    continue;
                }
            }
        }
        // Commit ranges (`A..B`, `A...B`) without path separators are revisions, not files; bare `..` is a parent pathspec.
        if arg.contains("..") && arg.chars().any(|c| c != '.') && !arg.contains(['/', '\\']) {
            i += 1;
            continue;
        }
        // When `--` is present, non-flag args before `--` are revisions/refs rather than pathspecs.
        if sep.is_none() {
            push_read_target(arg, out);
        }
        i += 1;
    }
}

/// The command groups v1 admitted to review, without its rarer flags: cleanup,
/// local builds and tests, inspection and local Git.
fn bounded(name: &str, args: &[String]) -> bool {
    let only = |args: &[String], flags: &[&str]| {
        args.iter().all(|a| !flag(a) || flags.contains(&a.as_str()))
    };
    let (first, rest) = match args {
        [] => return matches!(name, "ls" | "dir" | "get-childitem" | "pytest"),
        [first, rest @ ..] => (first.as_str(), rest),
    };
    let word = |s: &str| {
        s.starts_with(|c: char| c.is_ascii_alphanumeric() || c == '_')
            && s.chars()
                .all(|c| c.is_ascii_alphanumeric() || "_./:-".contains(c))
    };
    match name {
        _ if DELETES.contains(&name) => true,
        "ls" => only(args, &["-l", "-a", "-la"]),
        "cat" | "type" | "dir" | "stat" | "mkdir" | "touch" | "get-item" | "get-content"
        | "get-childitem" | "test-path" => only(args, &[]),
        "rg" => only(args, &["--files", "-n", "-i", "-F", "-l", "-c"]) && (rest.len() > 1),
        "pytest" => only(args, &["-q", "-v", "-vv", "-x", "-s"]),
        "python" => {
            first == "-m"
                && match rest.first().map(String::as_str) {
                    Some("pytest" | "unittest") => only(&rest[1..], &["-q", "-v"]),
                    Some("py_compile" | "compileall") => only(&rest[1..], &["-q"]),
                    _ => false,
                }
        }
        "cargo" => {
            const FLAGS: &[&str] = &[
                "--offline",
                "--locked",
                "--all-targets",
                "--workspace",
                "--release",
            ];
            matches!(first, "build" | "check" | "test" | "clippy")
                && rest.iter().all(|a| FLAGS.contains(&a.as_str()))
        }
        "npm" => {
            const REMOTE: &[&str] = &[
                "publish", "deploy", "release", "push", "install", "upload", "download",
            ];
            match (first, rest) {
                ("test", []) => true,
                ("run", [script]) => {
                    let low = script.to_lowercase();
                    word(script)
                        && !script.contains('/')
                        && !REMOTE.iter().any(|bad| low.contains(bad))
                }
                _ => false,
            }
        }
        "dotnet" => {
            matches!(first, "build" | "test")
                && only(rest, &["--no-restore", "--no-build", "--nologo"])
        }
        "git" => match (first, rest) {
            ("status", _) => rest
                .iter()
                .all(|a| matches!(a.as_str(), "--short" | "-s" | "-b" | "--porcelain")),
            ("diff" | "log" | "show", _) => rest
                .iter()
                .all(|a| matches!(a.as_str(), "--stat" | "--name-only")),
            ("branch", _) => {
                !rest.is_empty()
                    && rest
                        .iter()
                        .all(|a| matches!(a.as_str(), "-a" | "--list" | "-v"))
            }
            ("add", _) => only(rest, &["--"]),
            ("commit", [m, message]) => m == "-m" && !message.is_empty() && !flag(message),
            ("checkout", [b, name]) => b == "-b" && word(name),
            ("switch", [c, name]) => c == "-c" && word(name),
            ("worktree", [add, path]) => add == "add" && !flag(path),
            _ => false,
        },
        _ => false,
    }
}
