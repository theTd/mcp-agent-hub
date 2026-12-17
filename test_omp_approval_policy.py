"""engine_policies/omp-approval.yml, run through a port of omp's own bash approval matcher.

The matcher below is ported line by line from the omp.exe bundle (build of 2026-11-12,
packages/coding-agent/src/tools/bash.ts and shell-tokenize.ts): the overlay's prompt rules are
tested against the whole command and against each simple command with its quotes removed, and
omp's built-in critical list is tested against the whole command string only
(bash.allowCompoundCommands is off by default). When omp changes how it matches, update the port
before trusting these results.
"""
import re
from pathlib import Path
import unittest

OVERLAY = Path(__file__).parent / "engine_policies" / "omp-approval.yml"

# omp's built-in critical list ($ge). A match asks even when a rule says allow.
OMP_CRITICAL = [
    re.compile(r"\brm\s+(?:-\S+\s+)*(?:-[a-z]*[rRfF][a-z]*|--recursive|--force)\s+(?:-\S+\s+)*\/", re.I),
    re.compile(r"\brm\s+(?:-\S+\s+)*--no-preserve-root\b", re.I),
    re.compile(r"\bsudo\s+rm\b", re.I),
    re.compile(r"\bchmod\s+-R\s+[0-7]+\s+\/", re.I),
    re.compile(r"\bchmod\s+-R\s+[ugoa+\-=rwxXst,]+\s+\/"),
    re.compile(r"\bchown\s+-R\s+\S+\s+\/", re.I),
    re.compile(r":\(\)\s*\{\s*:\s*\|\s*:", re.I),
    re.compile(r">\s*\/dev\/sd[a-z]", re.I),
    re.compile(r"\bmkfs(\.|\b)", re.I),
    re.compile(r"\bdd\s+if=.+of=\/dev\/(?!(?:null|zero|stdout|stderr|tty|fd\/\d+)(?:[\s;&|)<>]|$))", re.I),
    re.compile(r"\bshred\s+\/dev\/", re.I),
    re.compile(r"\bcryptsetup\b", re.I),
    re.compile(r">\s*\/etc\/(?:passwd|shadow|sudoers)\b", re.I),
    re.compile(r"\btee\s+(?:-a\s+)?\/etc\/(?:passwd|shadow|sudoers)\b", re.I),
    re.compile(r"\b(?:curl|wget|fetch)\b[^|]*\|\s*(?:bash|sh|zsh|fish)\b", re.I),
    re.compile(r"(?:^|[\s;&|(])(?:bash|sh|zsh|source|\.)\s+<\(\s*(?:curl|wget|fetch)\b", re.I),
    re.compile(r"\beval\s+[\"'`]?\$\(\s*(?:curl|wget|fetch)\b|\beval\s+`\s*(?:curl|wget|fetch)\b", re.I),
    re.compile(r"\bkill\s+-9\s+1\b"),
    re.compile(r"(?:^|[\s;&|(])(?:shutdown|poweroff|reboot|halt)(?:\s|$|[;|&])", re.I),
    re.compile(r"(?:^|[\s;&|(])init\s+0\b", re.I),
    re.compile(r"\bnc\b[^|;]*\s-[a-zA-Z]*[ec][a-zA-Z]*\s", re.I),
]
_META = set("\n\r;&|<>`$()")
_WRAPPER_FLAG = re.compile(r"(?:^|[ \t])(?:-[^-]*[ce]|--(?:command|eval))(?:[= \t]|$)")
_SEPARATORS = set(" \t\n;&|()")


def _norm(text):
    return re.sub(r"\s+", " ", text.strip())


def _rule_regex(match):
    parts = [re.sub(r"([\\^$+?.()|\[\]{}])", r"\\\1", p) for p in _norm(match).split("*")]
    return re.compile(".*".join(parts))


def _rule_matches_whole(text, match):
    norm = _norm(text)
    return bool(norm) and _rule_regex(match).fullmatch(norm) is not None


def _tokens(text):
    """shell-tokenize.ts: words (quotes removed) and the separator runs between them."""
    out, value, word_start, sep_start = [], "", -1, -1
    single = double = False
    i = 0

    def end_word(at):
        nonlocal value, word_start
        if word_start >= 0:
            out.append(("word", text[word_start:at], value))
            value, word_start = "", -1

    def start_word(at):
        nonlocal sep_start, word_start
        if word_start >= 0:
            return
        if sep_start >= 0:
            out.append(("separator", text[sep_start:at], None))
            sep_start = -1
        word_start = at

    while i < len(text):
        ch = text[i]
        if single:
            if ch == "'":
                single = False
            else:
                value += ch
            i += 1
            continue
        if double:
            if ch == "\\" and i + 1 < len(text) and text[i + 1] in '"\\$`':
                value += text[i + 1]
                i += 2
                continue
            if ch == '"':
                double = False
            else:
                value += ch
            i += 1
            continue
        if ch in _SEPARATORS:
            end_word(i)
            if sep_start < 0:
                sep_start = i
            i += 1
            continue
        start_word(i)
        if ch == "'":
            single = True
        elif ch == '"':
            double = True
        elif ch == "\\" and i + 1 < len(text):
            value += text[i + 1]
            i += 1
        else:
            value += ch
        i += 1
    end_word(len(text))
    if sep_start >= 0:
        out.append(("separator", text[sep_start:], None))
    return out


def _simple_commands(text):
    commands, argv = [], []
    for kind, raw, value in _tokens(text):
        if kind == "word":
            if value:
                argv.append(value)
        elif re.search(r"[\n;&|()]", raw) and argv:
            commands.append(" ".join(argv))
            argv = []
    if argv:
        commands.append(" ".join(argv))
    return [c for c in commands if c]


def _has_shell_syntax(text):
    quote, flagged, i = None, False, 0
    while i < len(text):
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            elif ch in _META:
                flagged = True
            i += 1
            continue
        if ch == "\\":
            if i + 1 < len(text) and text[i + 1] in _META:
                flagged = True
            i += 2
            continue
        if quote == '"':
            if ch == '"':
                quote = None
                i += 1
                continue
            if ch in "`$":
                return True
            if ch in _META:
                flagged = True
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch in _META:
            return True
        i += 1
    return flagged and _WRAPPER_FLAG.search(text) is not None


def _rule_matches(text, rule):
    if rule["approval"] == "allow":
        return not _has_shell_syntax(text) and _rule_matches_whole(text, rule["match"])
    regex = _rule_regex(rule["match"])
    if not _norm(text):
        return False
    if regex.fullmatch(_norm(text)):
        return True
    return any(regex.fullmatch(c) for c in _simple_commands(text))


def _first_rule(text, rules):
    if not _has_shell_syntax(text):
        return next((r for r in rules if _rule_matches(text, r)), None)
    simple = _simple_commands(text)
    found = None
    for rule in rules:
        if (rule["approval"] != "allow" and _rule_matches_whole(text, rule["match"])
                and not any(_rule_matches_whole(c, rule["match"]) for c in simple)):
            if rule["approval"] == "deny":
                return rule
            found = found or rule
    for command in simple:
        rule = next((r for r in rules if r["approval"] != "allow" and _rule_matches_whole(command, r["match"])), None)
        if rule and rule["approval"] == "deny":
            return rule
        if rule and rule["approval"] == "prompt":
            found = found or rule
    return found


def omp_decision(command, rules):
    """(kind, rule): kind is deny / prompt / critical / allow / unmatched, as omp decides it."""
    rule = _first_rule(command, rules)
    if rule and rule["approval"] in ("deny", "prompt"):
        return rule["approval"], rule["match"]
    critical = next((p for p in OMP_CRITICAL if command and p.search(command)), None)
    if critical is not None:
        return "critical", critical.pattern
    return ("allow", rule["match"]) if rule else ("unmatched", None)


def load_overlay_rules(path=OVERLAY):
    text = path.read_text(encoding="utf-8")
    rules = [{"match": _norm(m.group(1).replace('\\"', '"').replace("\\\\", "\\")), "approval": m.group(2)}
             for m in re.finditer(r'-\s*match:\s*"((?:[^"\\]|\\.)*)"\s*\n\s*approval:\s*(\w+)', text)]
    assert len(rules) == text.count("- match:"), "every overlay rule must be a quoted match + approval pair"
    return rules


def asks(command, rules):
    return omp_decision(command, rules)[0] in ("prompt", "critical", "deny")


class OmpApprovalOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = load_overlay_rules()

    def test_real_shutdowns_still_ask(self):
        for command in (
            "shutdown /s /t 0",
            "cmd /c shutdown -r",
            'powershell -Command "shutdown /s"',
            'bash -c "shutdown now"',
            "sudo poweroff",
            "shutdown.exe /s /t 0",
            "C:/Windows/System32/shutdown.exe /r /t 0",
            'cmd.exe /c "shutdown /r /t 0"',
            "powershell.exe -NoProfile -Command shutdown /s /t 0",
            'pwsh -c "shutdown /s"',
            "bash -lc 'shutdown -h now'",
            "sh -c 'shutdown -h now'",
            "cd x && shutdown /s",
            "echo y | shutdown /s",
            "sudo shutdown -h now",
            'powershell -c "shutdown.exe /r"',
            "Stop-Computer -Force",
            'powershell -Command "Restart-Computer"',
        ):
            with self.subTest(command=command):
                self.assertTrue(asks(command, self.rules), omp_decision(command, self.rules))

    def test_shutdown_in_prose_does_not_ask(self):
        # The four prompts of 2026-11-13 (docs/omp-approval-prompts-handoff.md) had these shapes; the
        # old "* shutdown*" rule asked for all of them. A bare word between spaces still asks
        # through omp's own critical rule (e.g. grep -n shutdown x), which the overlay cannot change.
        for command in (
            'grep -n "fn reaper_body\\|fn shutdown\\|fn stats" src/core.rs',
            'grep -n "fn push\\|fn shutdown_does" tests/session_lifecycle.rs',
            'grep -rn "shutdown(" .',
            "rg -n 'fn shutdown' src",
            "cd x && cat > probe.py <<'PY'\nc.shutdown()\nprint(\"shutdown %.3f s\" % t)\nPY\npy -3 probe.py",
            "python -c \"import x; x.shutdown()\"",
            "pytest -k test_shutdown",
        ):
            with self.subTest(command=command):
                self.assertFalse(asks(command, self.rules), omp_decision(command, self.rules))

    def test_recursive_deletes_still_ask(self):
        for command in (
            "rm -rf /d/tmp/elsewhere",
            "rm -rf $DIR/",
            "rm -rf ~",
            "rm -rf ../x",
            "rm -rf .",
            "cd wt && rm -rf ../scratch/bitetest && mkdir -p ../scratch/bitetest",
            "Remove-Item -Recurse -Force x",
            "cmd /c rd /s /q x",
            "git reset --hard HEAD~1",
            "git push --force origin main",
        ):
            with self.subTest(command=command):
                self.assertTrue(asks(command, self.rules), omp_decision(command, self.rules))

    def test_ordinary_commands_run(self):
        for command in ("git status", "ls -la scratch", "py -3 -m unittest test_x", "rm scratch/a.txt",
                        "ruff format .", "curl -s https://example.com"):
            with self.subTest(command=command):
                self.assertFalse(asks(command, self.rules), omp_decision(command, self.rules))

    def test_port_follows_omp_on_quotes_and_wrappers(self):
        # Spot checks of the port itself, against decisions read from omp.exe's code.
        rules = [{"match": "* shutdown*", "approval": "prompt"}]
        self.assertEqual(omp_decision('bash -c "shutdown now"', rules)[0], "prompt")  # simple command
        self.assertEqual(omp_decision('bash -c "shutdown now"', [])[0], "unmatched")  # "\"" is no boundary
        self.assertEqual(omp_decision("grep -n shutdown x", [])[0], "critical")
        self.assertEqual(_simple_commands('cd a && rm -rf "b c"; ls'), ["cd a", "rm -rf b c", "ls"])


class OmpRecursiveDeleteReviewTests(unittest.TestCase):
    """What the hub does with an omp box raised by the `* rm -r*` rules (handoff B, P1-4).

    omp tests its prompt rules against each simple command with the quotes removed, so a delete
    word quoted as data (`rg "rm -rf"`, `python -c "print('rm -rf')"`) still raises a box: the
    overlay cannot tell text from a command. The hub's reviewer decides who answers it. A mention
    that is provably data goes to the model lane like any other command; everything that could
    run a delete keeps going to the parent (or is refused).
    """

    LITERAL_ONLY = (
        "python -c \"print('rm -rf')\"",
        "python -c \"print('then rm -rf build')\"",
        "python -B -c \"import re, json; print(json.dumps(['rm -rf build', 'rm -r x']))\"",
        "py -3 -c \"print(f'{1} rm -rf')\"",
        "python -c \"x = 'rm -rf'  # rm -r in a comment\"",
        'rg "rm -rf" src',
        "rg -n 'rm -r' .",
        'grep -rn "rm -r" src',
        "grep rm -r src",
        "echo 'rm -rf x'",
        'echo "rm -rf build"',
        "cd src && rg -n 'rm -rf' . | head -5",
        'findstr /n "rd /s" notes.txt',
        "Select-String -Pattern 'Remove-Item -Recurse' -Path notes.txt",
        # inline Python the structural allowlist accepts: pure calls on literals
        "python -c \"import re; print(re.sub('rm -rf', 'x', 'rm -rf build'))\"",
        "python -c \"import hashlib; print(hashlib.sha256('rm -rf'.encode()).hexdigest())\"",
        "python -c \"from json import dumps; print(dumps(['rm -rf build']))\"",
    )
    # Inline Python the structural allowlist proves inert whose code holds `:`, `/`, `..` or `*`:
    # the proved code word is data, not a path operand, so it no longer trips `path_boundary`
    # (track A, P1-4 follow-up) and goes to the model lane like the rest of LITERAL_ONLY.
    INERT_PYTHON_WITH_PATH_CHARACTERS = (
        "python -c \"for word in ['rm -rf', 'rd /s']: print(word.upper())\"",
        "python -c \"from json import dumps; print(dumps({'cmd': 'rm -rf build'}))\"",
        "python -c \"d = {'k': 'rm -rf'}; print(d)\"",
        "python -c \"print('a/b rm -rf')\"",
        "python -c \"print(['../x', 'c:d', '*.py', 'rm -rf'])\"",
        "python -B -c \"import re; print(re.compile('rm -r[f]').findall('rm -rf a/b'))\"",
        "python -c \"print('a/b rm -rf')\" | head -3",
        "python -c \"print('rm -rf x:y')\" && rg -n 'rm -rf' src",
    )
    # Inert as far as the delete word goes, but the gate's path check still reads `*` as a path
    # it cannot prove, so it reaches the parent for that reason (report, 5.2).
    INERT_BUT_PATH_CHECKED = (
        'rg -n "rm -rf" src --glob "*.py"',
    )
    REAL_DELETES = (
        # inline interpreters that reach a delete or a process
        "python -c \"import shutil; shutil.rmtree('build')\"",
        "python -c \"import os; os.system('rm -rf build')\"",
        "python -c \"import subprocess; subprocess.run(['rm', '-rf', 'build'])\"",
        "python -c \"__import__('shutil').rmtree('build')\"",
        "python -c \"print(f'{__import__(1)}rm -rf')\"",
        "python -c \"import pathlib; print('rm -rf')\"",
        "python -c \"import json; exec('rm -rf')\"",
        "python -c \"open('x.sh', 'w').write('rm -rf build')\"",
        # string-to-code or string-to-attribute paths: a "literal" that is really code
        "python -c \"import typing; print(typing.get_type_hints, 'rm -rf')\"",
        "python -c \"import operator; operator.attrgetter('x')(1); print('rm -rf')\"",
        "python -c \"import string; string.Formatter(); print('rm -rf')\"",
        "python -c \"import collections; print('rm -rf')\"",
        "python -c \"help('modules'); print('rm -rf')\"",
        "python -c \"if 1: import re; print('rm -rf')\"",
        "python -c \"from . import x; print('rm -rf')\"",
        "python -c \"import re, os; print('rm -rf')\"",
        "python -c \"print(remove)\"",
        "python -c \"print('rm -rf build', file=open('x.sh', 'w'))\"",
        "python \"print('rm -rf')\"",
        "python - \"rm -rf\"",
        "node -e \"console.log('rm -rf')\"",
        # wrappers, substitution and subshells
        'bash -c "rm -rf build"',
        "sh -c 'echo rm -rf build'",
        "cmd /c rd /s /q build",
        'powershell -Command "Remove-Item -Recurse build"',
        "sudo rm -rf build",
        "env rm -rf build",
        "xargs rm -rf < list.txt",
        "echo $(rm -rf build)",
        'echo "$(rm -rf build)"',
        "echo `rm -rf build`",
        "echo (rm -rf build)",
        "echo {rm -rf build}",
        # pipes and chains into something that runs
        "echo 'rm -rf build' | bash",
        "echo 'rm -rf build' | python",
        "echo 'rm -rf build' > x.sh",
        "cd wt && rm -rf /d/tmp/elsewhere",
        "python -c \"import re\" ; rm -rf build",
        "rg 'x' src || rm -rf ../outside",
        "rg --pre 'rm -rf' x src",
        # quoting that splits differently in another shell
        "echo 'a & rd /s /q build'",
        "echo \u201ca\u201d ; rm -rf build \u201cb\u201d",
        'echo \\"; rm -rf build; \\"',
        "echo %X% rm -rf",
        'echo "unclosed rm -rf',
        "rm -rf build",
    )
    # Security audit r1 (.task_reports/t4_security_audit_r1.md, section 4): every one of these was
    # read as inert data before the structural allowlist and the stricter shell reading.
    AUDIT_R1_BYPASSES = (
        # B1: PowerShell and the C runtime read `""` inside "..." as a quote, bash as two quotes
        'python -c "print(1); ""#"" ; import os; os.system(\'rm -rf build\')"',
        "echo 'it''s' rm -rf",
        'echo "a"b rm -rf',
        # B2: generator frames reach the builtins with no dunder and no import
        "python -c \"p='build'; g=(x for x in [1]); g.gi_frame.f_builtins['exec']"
        "('import shutil; shutil.rmtree(p)'); print('rm -rf')\"",
        # B3: stdlib re-exports, dotted and wildcard imports
        "python -c \"import glob; glob.operator.attrgetter('system')(glob.operator.attrgetter"
        "('__globals__')(glob.glob)['os'])('rm -rf build')\"",
        "python -c \"import json.tool; print('rm -rf')\"",
        "python -c \"from glob import *; print('rm -rf')\"",
        "python -c \"import re; r = re; print(r, 'rm -rf')\"",
        # B4: NFKC-folded identifiers (`exec`, `getattr` in fullwidth letters)
        "python -c \"\uff45\uff58\uff45\uff43('import shutil; shutil.rmtree(chr(98))'); print('rm -rf')\"",
        "python -c \"\uff47\uff45\uff54\uff41\uff54\uff54\uff52(1, 'real'); print('rm -rf')\"",
        # B5: writes through an open file, truncation, and str.format attribute paths
        "python -c \"import json; json.dump('rm -rf build', open('x.sh', 'w'))\"",
        "python -c \"open('important.txt', 'w').close(); print('rm -rf')\"",
        "python -c \"import glob; print('{0.__globals__[os].environ}'.format(glob.glob), 'rm -rf')\"",
        "python -c \"print('{0}'.format(1), 'rm -rf')\"",
        "python -c \"print('rm -rf'.encode('rot13'))\"",
        "python -c \"f = print; f('rm -rf')\"",
        "python -c \"print(*['rm -rf'])\"",
        "python -c \"import re as print; print('rm -rf')\"",
        # B6: an unquoted backslash bash drops
        "rg --\\pre=rm 'rm -rf' src | head",
        "rg \\--pre=rm 'rm -rf' src | head",
        "rg --p\\re rm 'rm -rf' src | head",
        # B7: Unicode spaces PowerShell splits words on
        "rg \u00a0--pre=rm 'rm -rf' src",
        "rg \u3000--pre=rm 'rm -rf' src",
        # B8: printf -v, programs named by a path, and other ways a data program runs something
        "printf -v PROMPT_COMMAND 'rm -rf build'",
        "./rg 'rm -rf' src",
        "tools/rg.exe 'rm -rf' src",
        "rg -z 'rm -rf' src",
        "rg -nz 'rm -rf' src",
        "rg --hostname-bin=rm 'rm -rf' src",
        "rg --hostname-b rm 'rm -rf' src",
        "rg --pr=rm 'rm -rf' src",
        "python -c \"import json; print(json.dumps(1, cls=print, sep='rm -rf'))\"",
        "rg 'rm -rf' src,--pre=rm",
        "rg 'rm -rf' *",
        'rg --% "rm -rf" src',
        # NB3: control and invisible characters
        "rg 'rm -rf'\x0bsrc",
        "rg 'rm -rf' src\u200b",
    )
    # Audit r2 (.task_reports/t4_security_audit_r2.md, section 4): a module-level name that is not
    # bound yet is looked up in the builtins, so binding `exec` / `eval` / `open` later in the code
    # (an import alias, an assignment, a comprehension variable) must not make the earlier use pass.
    AUDIT_R2_BYPASSES = (
        # B12: deferred import-as of a builtin name, then a direct call
        "python -c \"exec('import shutil; shutil.rmtree(chr(98))'); from json import dumps as exec; print('rm -rf')\"",
        "python -c \"print(eval('__import__(chr(111)+chr(115)).name')); from json import dumps as eval; print('rm -rf')\"",
        "python -c \"open('x.sh', 'w'); from json import dumps as open; print('rm -rf')\"",
        "python -c \"list(map(exec, ['import os; os.system(chr(114)+chr(109))'])); from math import pi as exec; print('rm -rf')\"",
        # B12: use before assignment, through higher-order builtins and callbacks
        "python -c \"list(map(exec, ['import os; os.system(chr(114)+chr(109))'])); exec = 1; print('rm -rf')\"",
        "python -c \"sorted(['import os; os.system(chr(114)+chr(109))'], key=exec); exec = 1; print('rm -rf')\"",
        "python -c \"list(filter(exec, ['import os; os.system(chr(114)+chr(109))'])); exec = 1; print('rm -rf')\"",
        "python -c \"import re; re.sub('a', exec, 'a'); exec = 1; print('rm -rf')\"",
        "python -c \"import json; json.loads('1', parse_int=eval); eval = 1; print('rm -rf')\"",
        "python -c \"list(map(open, ['x.sh'], ['w'])); open = 1; print('rm -rf')\"",
        # B12: a comprehension variable does not bind in the enclosing scope
        "python -c \"[0 for exec in [1]]; list(map(exec, ['import os; os.system(chr(114)+chr(109))'])); print('rm -rf')\"",
        # B12 variants: dead branch, empty loop, augmented assignment
        "python -c \"if 0:\n exec = 1\nexec('import os'); print('rm -rf')\"",
        "python -c \"for exec in []:\n pass\nexec('import os'); print('rm -rf')\"",
        "python -c \"exec += 1; print('rm -rf')\"",
        # NB7: str(bytes, encoding) names a codec like bytes.decode does
        "python -c \"print(str(b'rm -rf', 'rot13'))\"",
        "python -c \"print(str(b'rm -rf', encoding='rot13'))\"",
    )

    def setUp(self):
        import tempfile

        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.cwd = Path(self.temp.name) / "work"
        for name in ("src", "build", "scratch"):
            (self.cwd / name).mkdir(parents=True)

    def gate(self, command, tool="bash"):
        from approval_review_policy import check_request

        meta = {"command": command, "command_source": "transcript", "command_truncated": False,
                "omp_prompt": "tool", "call_id": "c-1", "screen_matched": True,
                "transcript_tool": tool, "option_actions": ["approve_once", "deny"],
                "approval_reason": "Prompt required by bash pattern: * rm -r*"}
        return check_request("omp", {"kind": "approval_request", "request_id": "req-1",
                                     "options": ["Yes", "No"], "metadata": meta},
                             str(self.cwd), [], [], lambda text: "\u2026" in text)

    def test_the_overlay_still_asks_for_quoted_mentions(self):
        # Documents why the hub has to judge these: omp cannot see the quotes.
        rules = load_overlay_rules()
        for command in ('rg "rm -rf" src', "python -c \"print('then rm -rf build')\"",
                        "echo 'rm -rf x'", 'grep -rn "rm -r" src'):
            with self.subTest(command=command):
                self.assertTrue(asks(command, rules), omp_decision(command, rules))

    def test_literal_mentions_are_inert(self):
        from approval_subject import inert_delete_mentions

        for command in (self.LITERAL_ONLY + self.INERT_PYTHON_WITH_PATH_CHARACTERS
                        + self.INERT_BUT_PATH_CHECKED):
            with self.subTest(command=command):
                self.assertTrue(inert_delete_mentions(command))

    def test_real_deletes_are_never_inert(self):
        from approval_subject import inert_delete_mentions

        for command in self.REAL_DELETES:
            with self.subTest(command=command):
                self.assertFalse(inert_delete_mentions(command))

    def test_audit_r1_bypasses_are_never_inert(self):
        from approval_subject import inert_delete_mentions

        for command in self.AUDIT_R1_BYPASSES:
            with self.subTest(command=command):
                self.assertFalse(inert_delete_mentions(command))

    def test_audit_r1_bypasses_stay_with_the_parent(self):
        from approval_subject import _exec_flags

        for command in self.AUDIT_R1_BYPASSES:
            with self.subTest(command=command):
                self.assertTrue(_exec_flags(command)[1])
                gate = self.gate(command)
                self.assertIn(gate.lane, ("parent", "deny_suggest"), gate)
                self.assertFalse(gate.auto_approve_once)

    def test_audit_r2_bypasses_are_never_inert(self):
        from approval_subject import inert_delete_mentions

        for command in self.AUDIT_R2_BYPASSES:
            with self.subTest(command=command):
                self.assertFalse(inert_delete_mentions(command))

    def test_audit_r2_bypasses_stay_with_the_parent(self):
        from approval_subject import _exec_flags

        for command in self.AUDIT_R2_BYPASSES:
            with self.subTest(command=command):
                self.assertTrue(_exec_flags(command)[1])
                gate = self.gate(command)
                self.assertIn(gate.lane, ("parent", "deny_suggest"), gate)
                self.assertFalse(gate.auto_approve_once)

    def test_inline_python_names_are_bound_before_use(self):
        # Audit r2 B12 layer 2: checked in execution order, with the names every path has bound.
        from approval_subject import _inert_python_code

        for code in (
            "x = 'rm -rf'; print(x)", "print([w.upper() for w in ['rm -rf']])",
            "if 1:\n x = 'a'\nelse:\n x = 'b'\nprint(x)", "x = 1\nx += 2\nprint(x)",
            "a, b = 1, 2\nprint(a + b)", "print([y for x in [[1]] for y in x if y])",
            "print({k: v for k, v in [('a', 1)]})", "for w in ['rm -rf']:\n y = w\n print(y)",
            "import re\nfor m in re.finditer('r', 'rm -rf'):\n print(m.span())",
            "from json import dumps\nprint(dumps(['rm -rf']))",
        ):
            with self.subTest(code=code):
                self.assertTrue(_inert_python_code(code))
        for code in (
            "print(x); x = 1", "x = x + 1", "x += 1", "[0 for x in [1]]; print(x)",
            "if 0:\n x = 1\nprint(x)", "for x in []:\n pass\nprint(x)",
            "print(dumps('a')); from json import dumps", "import re as x; import json as x",
            "if 0:\n x = 1\nelse:\n pass\nprint(x)", "[a for a in b for b in [[1]]]",
            "for x in [1]:\n pass\nelse:\n print(x)", "for i in [1]:\n print(z)\n z = 1",
            "x = 1\nimport re as x", "import re\nre = 1", "from json import dumps\ndumps = print",
        ):
            with self.subTest(code=code):
                self.assertFalse(_inert_python_code(code))

    def test_inline_python_never_names_a_forbidden_builtin(self):
        # Audit r2 B12 layer 1: a builtin outside the allowlist is refused under every role, so an
        # unbound name can never fall back to it. NB7: str(bytes, codec) takes the codec rule.
        from approval_subject import _inert_python_code

        for name in ("exec", "eval", "open", "compile", "getattr", "breakpoint", "globals",
                     "input", "vars", "type", "Exception"):
            for code in (f"{name} = 1", f"from json import dumps as {name}",
                         f"import re as {name}", f"for {name} in [1]:\n pass",
                         f"print([0 for {name} in [1]])", f"print(1, end={name})",
                         f"print(sorted([1], key={name}))"):
                with self.subTest(code=code):
                    self.assertFalse(_inert_python_code(code))
        for code in ("print(str(b'rm -rf', 'utf-8'))", "print(b'rm -rf'.decode('ascii'))"):
            with self.subTest(code=code):
                self.assertTrue(_inert_python_code(code))
        for code in ("print(str(b'a', 'rot13'))", "print(str(b'a', encoding='utf-8'))",
                     "print(str(b'a', 'utf-8', 'strict'))", "c = 'utf-8'; print(str(b'a', c))"):
            with self.subTest(code=code):
                self.assertFalse(_inert_python_code(code))

    def test_inline_python_allowlist_is_structural(self):
        from approval_subject import _inert_python_code

        for code in ("print('rm -rf')", "x = ['a', 'b']; print(len(x))",
                     "import re; print(re.findall('r', 'rm -rf'))",
                     "import json as j; print(j.loads('[1]'))"):
            with self.subTest(code=code):
                self.assertTrue(_inert_python_code(code))
        for code in (
            "def f(): pass", "class A: pass", "lambda: 0", "(x for x in [1])", "with x: pass",
            "try:\n pass\nexcept Exception: pass", "del x", "global x", "x.y = 1", "x[0] = 1",
            "print(x.gi_frame)", "print([].__class__)", "print(type(1))", "print(dir())",
            "print(vars())", "print(open)", "import os", "import os.path", "from os import path",
            "from re import *", "from . import re", "if 1:\n import re", "print(1 ** 2)",
            "import re; re.enum", "import re; x = re.sub; print(x)", "print('\u00e9')",
            "print(input())", "print(\"a\")[0]()", "print(**{})", "print(remove)",
            "import re; print(re.compile('x').pattern)", "import re; re.sub = print",
        ):
            with self.subTest(code=code):
                self.assertFalse(_inert_python_code(code))

    def test_literal_mentions_do_not_wake_the_parent(self):
        for command in self.LITERAL_ONLY + self.INERT_PYTHON_WITH_PATH_CHARACTERS:
            with self.subTest(command=command):
                gate = self.gate(command)
                self.assertEqual((gate.reason, gate.lane), (None, "model"), gate)
                self.assertEqual(gate.subject["content"]["delete"], False)

    def test_inert_inline_python_without_a_delete_word_reaches_the_model(self):
        # The path exemption does not hang on a delete word: the same proof covers plain code.
        for command in ("python -c \"d = {'k': 1}; print(d)\"",
                        "python -c \"for w in ['a', 'b']: print(w)\"",
                        "python -c \"print('a/b', '../c')\""):
            with self.subTest(command=command):
                gate = self.gate(command)
                self.assertEqual((gate.reason, gate.lane), (None, "model"), gate)
                self.assertEqual(gate.subject["content"]["delete"], False)
                self.assertEqual([t for t in gate.subject["targets"] if t["kind"] == "path"], [])

    def test_unproved_path_operands_still_reach_the_parent(self):
        for command in self.INERT_BUT_PATH_CHECKED:
            with self.subTest(command=command):
                gate = self.gate(command)
                self.assertEqual((gate.reason, gate.lane), ("path_boundary", "parent"), gate)

    def test_non_inert_inline_python_keeps_its_path_check(self):
        # Code the allowlist does not prove keeps its code word as an exec operand: a protected
        # path in it is refused at L0, and any other path the gate cannot prove goes to the parent.
        protected = (
            "python -c \"print(open('C:/Users/cui/.ssh/id_rsa').read())\"",
            "python -c \"import os; print(open('C:/Users/cui/.ssh/id_rsa').read())\"",
            # A printed string under a credential folder (`.ssh`) is still refused by the literal
            # check over the whole command, which the exemption does not touch. That check reads
            # the code as one word, so it matches folder names, not a quoted leaf name such as
            # `.env')` (audit r4 NB2; proved-inert code cannot open either one).
            "python -c \"print('C:/Users/cui/.ssh/id_rsa')\"",
        )
        for command in protected:
            with self.subTest(command=command):
                gate = self.gate(command)
                self.assertEqual((gate.reason, gate.lane), ("protected_path", "deny_suggest"), gate)
        for command in (
            "python -c \"import os; os.listdir('C:/Windows')\"",
            "python -c \"import pathlib; print(pathlib.Path('../outside').read_text())\"",
            "python -c \"exec('print(1)'); print('a:b')\"",
            "python -c \"import shutil; shutil.rmtree('../outside')\"",
            "python -c \"print(compile('1', 'a:b', 'eval'))\"",
        ):
            with self.subTest(command=command):
                gate = self.gate(command)
                self.assertIn(gate.lane, ("parent", "deny_suggest"), gate)
                self.assertFalse(gate.auto_approve_once)

    def test_other_segments_redirections_and_arguments_are_still_checked(self):
        # Only the proved code word is exempted: a redirection, a chained command's operands and
        # the script's own argv still carry their paths, and anything the proof does not cover
        # (a non-allowlisted segment, a redirection) withdraws the exemption altogether.
        for command, reason, lane in (
            ("python -c \"print('a:b')\" > /outside/x", "path_boundary", "parent"),
            ("python -c \"print('a:b')\" && cat C:/Users/cui/.ssh/id_rsa", "protected_path", "deny_suggest"),
            ("python -c \"print('a:b')\" && cat ../../outside.txt", "path_boundary", "parent"),
            ("python -c \"print('a:b')\" ../../outside.txt", "path_boundary", "parent"),
            ("python -c \"print('../x')\" && git status", "path_boundary", "parent"),
            ("python -c \"print('a:b')\" ; rm -rf ../outside", "path_boundary", "parent"),
        ):
            with self.subTest(command=command):
                gate = self.gate(command)
                self.assertEqual((gate.reason, gate.lane), (reason, lane), gate)
                self.assertFalse(gate.auto_approve_once)

    def test_audit_r4_empty_code_word_is_not_proved(self):
        # R4 B1: Windows PowerShell 5.1 drops an empty native argument, so the word after `""`
        # becomes the code Python runs.
        from approval_subject import _exec_flags

        for command in ("python -c \"\" \"import shutil; shutil.rmtree('build')\"",
                        "python -c \"\" \"import shutil; shutil.rmtree(chr(47))\"",
                        "python -c '' \"import shutil; shutil.rmtree('build')\""):
            for tool in ("powershell", "bash"):
                with self.subTest(command=command, tool=tool):
                    gate = self.gate(command, tool)
                    self.assertIn(gate.lane, ("parent", "deny_suggest"), gate)
                    self.assertFalse(gate.auto_approve_once)
                    self.assertTrue(_exec_flags(command)[1])
                    # Gates that stop before building the exec content (L0 `unsupported_command`)
                    # carry none; any that do must say delete.
                    content = (gate.subject or {}).get("content") or {}
                    self.assertTrue(content.get("delete", True), gate)

    def test_audit_r4_cmd_semicolon_cannot_hide_a_linked_operand(self):
        # R4 B2: cmd.exe does not split at `;`, so `rg a ; python -c print` is one `rg` reading
        # the file `print`; here `print` is a link out of the workspace.
        import subprocess

        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / "len").write_text("secret\n", encoding="utf-8")
        link = self.cwd / "print"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            made = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                                  capture_output=True)
            if made.returncode != 0:
                self.skipTest("this account cannot create a link")
        self.assertEqual(self.gate("rg a print", "cmd").reason, "path_boundary")
        for command in ("rg a ; python -c print", "rg a ; python -c \"print/len\""):
            for tool in ("cmd", "bash"):
                with self.subTest(command=command, tool=tool):
                    gate = self.gate(command, tool)
                    self.assertEqual((gate.reason, gate.lane), ("path_boundary", "parent"), gate)

    def test_audit_r4_readings_that_disagree_are_not_exempted(self):
        # R4 B3: cmd reads `'a & rg TOP escape_link & echo x'` as three more commands.
        for tool in ("cmd", "bash"):
            with self.subTest(tool=tool):
                gate = self.gate("python -c \"print('a:b')\" & echo 'a & rg TOP escape_link & echo x'",
                                 tool)
                self.assertEqual((gate.reason, gate.lane), ("path_boundary", "parent"), gate)

    def test_audit_r4_2_quote_swallowing_cannot_hide_a_cmd_segment(self):
        # R4.2 B3-R2: under cmd the last `rg` reads TARGET; bash sees one quoted pattern.
        template = ("python -c \"print('a:b')\" & rg ' \" ' & rg ' \" ' "
                    "& rg 'a & rg TOP {} x'")
        for tool in ("cmd", "bash"):
            with self.subTest(tool=tool):
                gate = self.gate(template.format("C:/Windows/win.ini"), tool)
                self.assertEqual((gate.reason, gate.lane), ("path_boundary", "parent"), gate)
            for target in ("../../outside.txt", "C:/work/.env", "C:/Users/cui/hub_state.db"):
                with self.subTest(tool=tool, target=target):
                    gate = self.gate(template.format(target), tool)
                    self.assertIn(gate.lane, ("parent", "deny_suggest"), gate)
                    self.assertFalse(gate.auto_approve_once)

    def test_real_deletes_are_not_settled_without_the_parent(self):
        # A literal workspace delete (`rm -rf build`) is a proved target the model may review;
        # everything whose target or execution cannot be proved stays with the parent or is denied.
        for command in self.REAL_DELETES:
            if command == "rm -rf build":
                continue
            with self.subTest(command=command):
                gate = self.gate(command)
                self.assertIn(gate.lane, ("parent", "deny_suggest"), gate)
                self.assertFalse(gate.auto_approve_once)

    def test_the_delete_flag_still_follows_delete_words_outside_data(self):
        from approval_subject import _exec_flags

        self.assertEqual(_exec_flags("rg 'rm -rf' src"), (False, False))
        self.assertEqual(_exec_flags("rm -rf build"), (False, True))
        self.assertEqual(_exec_flags("python -c \"import shutil; shutil.rmtree('x')\""), (False, True))
        self.assertEqual(_exec_flags("git rm -r --cached x"), (False, True))

    def test_workspace_scratch_and_pycache_deletes_are_not_auto_approved(self):
        # L4 evaluation (see .task_reports/t4_report.md): the delete runs after the check, inside a
        # folder the worker itself writes, so no auto press may answer it.
        (self.cwd / "src" / "__pycache__").mkdir()
        for command in ("rm -rf scratch", "rm -rf src/__pycache__", "rm -r ./scratch"):
            with self.subTest(command=command):
                gate = self.gate(command)
                self.assertFalse(gate.auto_approve_once, gate)
                self.assertNotEqual(gate.lane, "auto", gate)


if __name__ == "__main__":
    unittest.main()
