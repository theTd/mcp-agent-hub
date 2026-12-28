//! Which shell commands Claude must ask about, and which need no question.
//! Listed destructive commands ask. Only what is proven to read is allowed.
//! Everything else is left to the native mode of the session.
#[derive(Debug, PartialEq, Clone, Copy)]
pub enum Verdict {
    Ask,
    Native,
    Allow,
}

const DESTRUCTIVE: &str = "remove-item rm ri del erase rmdir rd clear-disk format-volume \
    format.com diskpart shutdown restart-computer stop-computer";
const NESTED: &str = "bash sh zsh dash cmd pwsh powershell wsl eval iex invoke-expression \
    bash.exe sh.exe cmd.exe pwsh.exe powershell.exe wsl.exe";
/// Commands that cannot write, whatever their arguments are.
const READS: &str =
    "cd ls dir cat head tail wc grep egrep fgrep cut tr nl tac rev seq pwd echo type \
    stat du df basename dirname realpath readlink which where whoami uname id diff cmp comm \
    md5sum sha1sum sha256sum jq true false test sleep";
const PWSH_READS: &str = "set-location get-location get-content get-childitem get-item \
    get-itemproperty get-process get-service get-date get-command get-filehash get-acl \
    select-object select-string sort-object where-object group-object measure-object \
    compare-object format-table format-list out-string out-null out-host write-output write-host \
    test-path resolve-path split-path join-path convertfrom-json convertto-json \
    gci gc gi gp gl ft fl sls select measure gps gsv ?";
const GIT_READS: &str = "status log diff show rev-parse ls-files blame describe shortlog cat-file";

/// The native rules that ask, also where the hook of a session cannot run.
/// Each `BOTH` text is one rule at the start of a command and one behind it.
const BOTH: &str = "git push --force|git push -f|git push * --force|git push * -f|git push * +|\
    git reset --hard|git reset * --hard|git clean -*f|git branch -D|git branch * -D|npm publish|\
    pnpm publish|yarn publish|yarn npm publish|diskpart|shutdown";
const BASH: &str = "rm -r|rm -R|rm -f|rm --recursive|rm --force|rd /s|rd /S|rd /q /s|rmdir /s|\
    rmdir /S|rmdir /q /s|del /s|del /S";
const BASH_ONLY: &str = "*Remove-Item*|*remove-item*|format *|*Format-Volume*|*Clear-Disk*|\
    *Restart-Computer*|*restart-computer*|*Stop-Computer*|*stop-computer*";
const PWSH_ONLY: &str =
    "Remove-Item *|*Remove-Item*|rm *|ri *|del *|rmdir *|rd *|erase *|format *|\
    Clear-Disk*|*Clear-Disk*|Format-Volume*|*Format-Volume*|Restart-Computer*|*Restart-Computer*|\
    Stop-Computer*|*Stop-Computer*";
pub fn ask_rules() -> Vec<String> {
    let pairs = |tool: &'static str, list: &'static str| {
        list.split('|')
            .flat_map(move |cmd| [format!("{tool}({cmd}*)"), format!("{tool}(* {cmd}*)")])
    };
    let single = |tool: &'static str, list: &'static str| {
        list.split('|').map(move |cmd| format!("{tool}({cmd})"))
    };
    pairs("Bash", BOTH)
        .chain(pairs("Bash", BASH))
        .chain(pairs("PowerShell", BOTH))
        .chain(single("Bash", BASH_ONLY))
        .chain(single("PowerShell", PWSH_ONLY))
        .collect()
}

fn word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

/// Command names, each with the text up to the next separator. A quote starts
/// a command only where a nested shell would run its content, so that merely
/// searching for a listed name does not ask.
fn commands(cmd: &str) -> Vec<(String, &str)> {
    let split = |quotes: bool| {
        let mut out = Vec::new();
        let mut start = true;
        for (at, c) in cmd.char_indices() {
            if start {
                let rest = &cmd[at..];
                let end = rest
                    .find(|c: char| c.is_whitespace() || "\"'`;&|(){}".contains(c))
                    .unwrap_or(rest.len());
                let name = rest[..end].to_lowercase();
                let name = name.strip_prefix('\\').unwrap_or(&name);
                let name = name.rsplit_once("bin/").map_or(name, |(_, tail)| tail);
                let len = name
                    .find(|c: char| !word(c) && !matches!(c, '-' | '.'))
                    .unwrap_or(name.len());
                if len > 0 {
                    out.push((name[..len].to_owned(), &rest[end..]));
                }
            }
            start = c.is_whitespace() || ";&|(){`".contains(c) || quotes && matches!(c, '"' | '\'');
        }
        out
    };
    let plain = split(false);
    if plain.iter().any(|(name, _)| listed(NESTED, name)) {
        return split(true);
    }
    plain
}
fn arguments(rest: &str) -> impl Iterator<Item = &str> {
    rest.split([';', '&', '|', ')', '\n'])
        .next()
        .unwrap_or_default()
        .split(|c: char| c.is_whitespace() || matches!(c, '"' | '\'' | '`'))
        .filter(|w| !w.is_empty())
}
fn listed(list: &str, name: &str) -> bool {
    // `rm.` is not a name, but `format.com` and `reg.exe` are.
    list.split_ascii_whitespace()
        .any(|w| w == name || w == name.trim_end_matches('.'))
}

fn destructive(name: &str, rest: &str) -> bool {
    match name {
        "git" | "git.exe" => git(arguments(rest)),
        "npm" | "pnpm" | "yarn" => arguments(rest)
            .find(|a| !a.eq_ignore_ascii_case("npm"))
            .is_some_and(|a| a.eq_ignore_ascii_case("publish")),
        _ => listed(DESTRUCTIVE, name),
    }
}
fn git<'a>(mut args: impl Iterator<Item = &'a str>) -> bool {
    let sub = loop {
        match args.next() {
            Some("-C" | "-c" | "--git-dir" | "--work-tree" | "--namespace") => {
                args.next();
            }
            Some(option) if option.starts_with('-') => {}
            Some(sub) => break sub.to_lowercase(),
            None => return false,
        }
    };
    match sub.as_str() {
        "reset" => args.any(|a| a.starts_with("--hard")),
        "clean" => args.any(|a| {
            a.starts_with("--force")
                || a.starts_with('-') && !a.starts_with("--") && a.contains('f')
        }),
        "push" => {
            args.any(|a| a.starts_with("--force") || a.starts_with("-f") || a.starts_with('+'))
        }
        "branch" => args.any(|a| a.eq_ignore_ascii_case("-d") || a == "--delete"),
        _ => false,
    }
}
/// `[type]::Method(` calls as (text before `::`, method), lower case.
fn static_calls(cmd: &str) -> Vec<(String, String)> {
    let lower = cmd.to_lowercase();
    lower
        .match_indices("::")
        .filter_map(|(at, _)| {
            let rest = lower[at + 2..].trim_start();
            let len = rest.find(|c| !word(c)).unwrap_or(rest.len());
            rest[len..]
                .trim_start()
                .starts_with('(')
                .then(|| (lower[..at].to_owned(), rest[..len].to_owned()))
        })
        .collect()
}
/// Whether every command in the line is known to read only. Whatever this small
/// grammar does not cover is not proven, so the native mode decides about it.
fn readonly(cmd: &str, pwsh: bool) -> bool {
    let c = cmd.chars().chain(['\n']).collect::<Vec<_>>();
    // Substitutions, escaped quotes, and signs that only a shell takes for a
    // quote, a space or the end of a line.
    let strange = |c: &char| match c {
        '\n' | '\t' => false,
        c if c.is_ascii() => c.is_control(),
        c => !c.is_alphanumeric(),
    };
    if c.iter().any(strange)
        || ["`", "$(", "${", "$[", "<", "@"]
            .iter()
            .any(|s| cmd.contains(s))
        || !pwsh && ["\\\"", "\\'"].iter().any(|s| cmd.contains(s))
    {
        return false;
    }
    let mut segment: Vec<String> = Vec::new();
    let mut word = String::new();
    let mut moved = false;
    let mut at = 0;
    while at < c.len() {
        let next = c.get(at + 1).copied().unwrap_or(' ');
        match c[at] {
            quote @ ('"' | '\'') => {
                let Some(len) = c[at + 1..].iter().position(|&c| c == quote) else {
                    return false;
                };
                // The mark keeps a quoted text from passing for an expression.
                word.push('"');
                word.extend(&c[at + 1..at + 1 + len]);
                at += len + 1;
            }
            '#' if word.is_empty() => return false,
            '>' | '&' if c[at] == '>' || next == '>' => {
                if !matches!(word.as_str(), "" | "1" | "2" | "*") {
                    segment.push(std::mem::take(&mut word));
                }
                word.clear();
                let rest = c[at..].iter().collect::<String>();
                let rest = rest.trim_start_matches(['>', '&']).trim_start_matches(' ');
                let end = rest.find(|c: char| c.is_whitespace() || ";|&)}".contains(c));
                let target = &rest[..end.unwrap_or(rest.len())];
                let merge = next == '&' && matches!(target, "1" | "2");
                let null = if pwsh { "$null" } else { "/dev/null" };
                if !merge && !target.eq_ignore_ascii_case(null) {
                    return false;
                }
                at = c.len() - rest[target.len()..].chars().count();
                continue;
            }
            // In PowerShell a bracket behind a name calls a method.
            '(' | ')' | '{' | '}' if !pwsh || c[at] == '(' && !word.is_empty() => return false,
            // And there a single one runs whatever text follows.
            '&' if pwsh && next != '&' && (at == 0 || c[at - 1] != '&') => return false,
            ';' | '|' | '&' | '\n' | '(' | ')' | '{' | '}' => {
                segment.extend(Some(std::mem::take(&mut word)).filter(|w| !w.is_empty()));
                let name = segment.first().map_or(String::new(), |w| w.to_lowercase());
                // Git runs what the settings of the other place tell it to.
                if !reads(&segment, pwsh) || moved && name == "git" {
                    return false;
                }
                moved |= matches!(name.as_str(), "cd" | "set-location");
                segment.clear();
            }
            space if space.is_whitespace() => {
                segment.extend(Some(std::mem::take(&mut word)).filter(|w| !w.is_empty()))
            }
            other => word.push(other),
        }
        at += 1;
    }
    true
}
fn reads(segment: &[String], pwsh: bool) -> bool {
    let Some((name, args)) = segment.split_first() else {
        return true;
    };
    let name = name.to_lowercase();
    // An option may be quoted in part, or come out of a variable or pattern.
    let none = |bad: &[&str]| {
        !args.iter().any(|a| {
            let arg = a.replace(['"', '\\'], "");
            let open = arg.starts_with('-') && arg.contains(['*', '?', '[']);
            open || a.contains('$')
                || a.starts_with(['*', '?', '['])
                || bad.iter().any(|b| arg.starts_with(b))
        })
    };
    let first = args.first().map_or("", String::as_str);
    match name.as_str() {
        // Its value is only printed or compared: no call and no assignment.
        _ if pwsh && name.starts_with(['$', '"']) => segment.iter().all(|w| {
            let plain = |c: char| c.is_alphanumeric() || "_$.:-*\\/,".contains(c);
            w.starts_with('"') || w.chars().all(plain)
        }),
        // Git takes the start of a long option for the whole.
        "git" => listed(GIT_READS, first) && none(&["--ou", "--ext", "--te"]),
        "reg" => first == "query",
        "find" => none(&["-exec", "-ok", "-delete", "-fprint", "-fls"]),
        "rg" => none(&["--pre", "--hostname-bin"]),
        // It can set a variable, such as the search path of the next command.
        "printf" => none(&["-v"]),
        // With a word instead of a block they call a member of each object.
        "foreach-object" | "foreach" | "%" if pwsh => args.is_empty(),
        _ => listed(READS, &name) || pwsh && listed(PWSH_READS, &name),
    }
}

pub fn evaluate(cmd: &str, pwsh: bool) -> Verdict {
    let deletes = |(owner, method): &(String, String)| {
        method == "delete"
            && ["directory", "file", "directoryinfo", "fileinfo"]
                .iter()
                .any(|kind| owner.ends_with(&format!("io.{kind}]")))
    };
    if commands(cmd).iter().any(|(n, a)| destructive(n, a)) || static_calls(cmd).iter().any(deletes)
    {
        Verdict::Ask
    } else if !cmd.trim().is_empty() && readonly(cmd, pwsh) {
        Verdict::Allow
    } else {
        Verdict::Native
    }
}

#[cfg(test)]
mod tests {
    use super::{evaluate, Verdict::*};

    #[test]
    fn destructive_commands_ask_in_every_position() {
        for cmd in [
            "rm x",
            "RM -rf build",
            "cd a && rm -r b",
            "ls; (del x)",
            "$(Remove-Item x)",
            "foreach($f in ls){Remove-Item $f}",
            "xargs rm",
            "sudo rm -rf /x",
            "/bin/rm -rf x",
            "\\rm x",
            "bash -c \"rm -rf x\"",
            "cmd /c 'rd /s x'",
            "echo `rm x`",
            "format.com d:",
            "shutdown /s",
            "git reset --hard",
            "git reset HEAD~1 --hard",
            "git -C repo clean -fd",
            "git clean -xdf",
            "git push --force-with-lease",
            "git push origin +main",
            "git push origin main -f",
            "git branch -D old",
            "npm publish",
            "yarn npm publish",
            "[System.IO.File]::Delete('x')",
            "[IO.Directory]:: Delete ( 'x' )",
            "ls\nrm x",
        ] {
            assert_eq!(
                (evaluate(cmd, false), evaluate(cmd, true)),
                (Ask, Ask),
                "{cmd}"
            );
        }
    }
    #[test]
    fn only_a_proven_read_is_allowed() {
        for cmd in [
            "",
            "Set-Content a b",
            "echo x > a",
            "echo x>>a",
            "echo sample 1>result.txt",
            "echo x 2>err.txt",
            "echo x &>a",
            "ls >&a",
            "ls 2>&1 >a",
            "ls 2>/dev/null/../a",
            "touch result.txt",
            "mkdir a",
            "ls; touch a",
            "ls\ntouch a",
            "ls & touch a",
            "cat x | tee y",
            "cat x | sh",
            "sed -i s/a/b/ f",
            "sed -n 'w out' f",
            "awk 'BEGIN{system(\"x\")}'",
            "sort -o a b",
            "find . -name x -exec touch {} +",
            "find . -fprint a",
            "rg --pre ./x y",
            "X=1 ls",
            "PATH=. ls",
            "echo $(touch a)",
            "echo \"`touch a`\"",
            "echo ${x:=y}",
            "ls # '\ntouch a # '",
            "echo 'a\u{2019}; touch a; '",
            "ls 'open",
            "cat < a",
            "cat <<E\nE",
            "./ls",
            "git diff --output=a",
            "git diff --outpu a",
            "git diff --ext-diff",
            "git -c core.pager=x log",
            "git checkout a",
            "git push origin main",
            "git reset --soft HEAD",
            "npm run build",
            "reg add HKCU\\x",
            "curl http://127.0.0.1",
            "[IO.File]::WriteAllText('a','b')",
            "$f.MoveTo('b')",
            "$x = touch a",
            "gci | % MoveTo",
            "gci | % { $_.IsReadOnly = $false }",
            "gci | % { touch $_ }",
            "& ./x",
            "& \"x.exe\"",
            "find . -ex\"ec\" touch a",
            "find . -e\\xec touch a",
            "git diff $x",
            "find . -ex$'\\x65'c touch a",
            "find . -e[x]ec touch a",
            "printf -v PATH .; ls",
            "cd /x && git status",
            "ls \\\n-la",
            "rg x *",
            ". ./x",
        ] {
            assert_eq!(
                (evaluate(cmd, false), evaluate(cmd, true)),
                (Native, Native),
                "{cmd}"
            );
        }
        for cmd in [
            "ls -la",
            "cd src && ls | head -5; pwd",
            "git status 2>&1",
            "git log --oneline -5",
            "echo 'a > b; touch c'",
            "cat docs/rm",
            "cat 说明.md",
            "grep -n \"rm x\" file",
            "find . -name '*.rs'",
            "echo a-rm; printf %s arm",
            "reg query HKCU",
        ] {
            assert_eq!(
                (evaluate(cmd, false), evaluate(cmd, true)),
                (Allow, Allow),
                "{cmd}"
            );
        }
        for cmd in ["ls 2>/dev/null", "ls >/dev/null 2>&1 | wc -l", "ls & pwd"] {
            assert_eq!(evaluate(cmd, false), Allow, "{cmd}");
        }
        // An escaped quote opens nothing in Bash, and PowerShell names are not its own.
        for cmd in [
            "$x",
            "gci",
            "? a",
            "\"my tool\" x",
            "echo \\\"; touch a; echo \\\"",
        ] {
            assert_eq!(evaluate(cmd, false), Native, "{cmd}");
        }
        for cmd in [
            "$x",
            "Get-Content rm-notes.txt",
            "Get-ChildItem *>$null",
            "$x | ForEach-Object { $_.Name }",
            "gci -r | ? { $_.Length -gt 10 -and $_.Name -match 'a b' } | select Name",
            "(Get-Content a) | Measure-Object",
        ] {
            assert_eq!(evaluate(cmd, true), Allow, "{cmd}");
        }
    }
    /// The digest is that of the sorted list in `claude-approval.json`, the
    /// template of the Python Hub.
    #[test]
    fn the_native_rules_are_those_of_the_old_hub() {
        let mut rules = super::ask_rules();
        rules.sort_unstable();
        assert_eq!(rules.len(), 116);
        assert_eq!(
            crate::contract::digest(&rules),
            "1cdce3c688e34725b3303f1f7687431d51a17482d4061d7401e4ad3fe7983ac1"
        );
    }
}
