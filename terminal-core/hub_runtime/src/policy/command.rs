//! What a shell command names: programs, literal operands and their direction.
//! This is not a shell. Whatever it cannot read literally is reported as
//! composed or unproven, and neither ever leads to an automatic key press.
use super::scan;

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
const SEARCHES: &[&str] = &["rg", "grep", "findstr"];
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
const GIT_READS: &[&str] = &["status", "diff", "log", "show", "rev-parse", "branch"];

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
/// unclosed quote, a here-document or a backslash that may be an escape has no
/// literal reading at all.
fn lex(command: &str, shell: Shell) -> Option<Vec<Segment>> {
    let escapes = matches!(shell, Shell::Posix | Shell::Unknown);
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
                            return None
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
            '\\' if escapes => return None,
            _ => word.get_or_insert_default().push(c),
        }
    }
    end(&mut segments, &mut word, &mut target);
    segments.retain(|s| !s.words.is_empty() || !s.redirects.is_empty());
    Some(segments)
}

/// The bare program name: no folder, no `.exe`, one name for its aliases.
pub fn program(word: &str) -> String {
    let leaf = word
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or(word)
        .to_lowercase();
    let leaf = leaf.strip_suffix(".exe").unwrap_or(&leaf);
    match leaf {
        "py" | "python3" | "pythonw" => "python",
        "nodejs" => "node",
        "pwsh" => "powershell",
        "sh" | "zsh" | "dash" => "bash",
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
    let Some(segments) = lex(command, shell) else {
        out.composed = true;
        out.unproven = true;
        return out;
    };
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
        for (path, direction) in &segment.redirects {
            if !matches!(path.to_lowercase().as_str(), "/dev/null" | "nul") {
                out.targets.push((path.clone(), *direction));
            }
            out.words.push(path.clone());
        }
        let Some(first) = words.first() else {
            continue;
        };
        out.words.extend(words.iter().cloned());
        let name = program(first);
        if first.contains(['/', '\\']) || is_script(first) {
            out.targets.push((first.clone(), "exec"));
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
    out.unproven |= mentions || mutation && (out.composed || !single);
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
    if MOVES.contains(&name) || COPIES.contains(&name) {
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
    let search = SEARCHES.contains(&name);
    let direction = if WRITES.contains(&name) {
        "write"
    } else if READS.contains(&name) || search || name == "find" {
        "read"
    } else if INTERPRETERS.contains(&name) {
        "exec"
    } else {
        "unknown"
    };
    let inline = INTERPRETERS.contains(&name)
        && args
            .iter()
            .any(|a| matches!(a.as_str(), "-c" | "-e" | "-p" | "--eval" | "-m"));
    // Only a search with known switches has a pattern in front of its paths.
    let switches: &[&str] = match name {
        "rg" => &[
            "-n",
            "--line-number",
            "-i",
            "-F",
            "-l",
            "-c",
            "--no-heading",
        ],
        "findstr" => &["/i", "/n", "/l", "/r", "/m"],
        _ => &[],
    };
    let switch = |a: &String| flag(a) || name == "findstr" && a.starts_with('/');
    let known = !switches.is_empty()
        && args
            .iter()
            .all(|a| !switch(a) || switches.contains(&a.as_str()));
    let paths = plain.into_iter().filter(|a| !known || !switch(a));
    for arg in paths.skip(usize::from(known)) {
        let value = match arg.split_once('=') {
            Some((_, value)) if !arg.contains("://") => value,
            _ => arg,
        };
        // Go's own wildcard names the folder in front of it.
        let value = match value.strip_suffix("/...") {
            Some(folder) if name == "go" => folder,
            _ => value,
        };
        // Prose and inline code have no separator or no plain spelling. A word
        // that could be a file name stays a target.
        let prose = value.contains(char::is_whitespace) && !value.contains(['/', '\\']);
        if value.is_empty() || (direction == "unknown" || inline) && prose || name == "echo" {
            continue;
        }
        out.targets.push((value.into(), direction));
    }
    (direction != "unknown" && !inline && name != "find").then_some(false)
}

fn git(args: &[String], out: &mut Exec) -> Option<bool> {
    let Some(sub) = args.first() else {
        return Some(false);
    };
    let rest = &args[1..];
    if args.iter().any(|a| a == "push") {
        out.tags.push("git_push");
    }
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
            add("read");
            // Listing is a query. Creating or deleting a branch is not.
            let query = s != "branch" || rest.iter().all(|a| a.starts_with('-'));
            let changes = rest.iter().any(|a| {
                matches!(a.as_str(), "-d" | "-D" | "-m" | "-M" | "-f")
                    || a.starts_with("--output")
                    || a == "--ext-diff"
                    || a == "--textconv"
            });
            if query && !changes {
                out.tags.push("git_read");
            }
            out.unproven |= changes;
            Some(false)
        }
        "add" => {
            add("stage");
            out.unproven |= rest.iter().any(|a| a.starts_with('-') && a != "--")
                || rest.iter().all(|a| a.starts_with('-'));
            out.tags.push("git_stage");
            Some(true)
        }
        "commit" | "checkout" | "switch" | "worktree" => {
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
            add("unknown");
            out.unproven = true;
            None
        }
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
