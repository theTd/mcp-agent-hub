"""Parity gate for the Wave 0 design tokens (Slice 0C-1).

`static/css/tokens.css` is the only authored stylesheet allowed to hold raw colour literals.
`desktop/splash/tokens.css` is a byte-identical LF copy of it, and the console/splash stylesheets
must consume tokens only, so a stray `#hex` or `rgba()` is a theme-drift bug rather than a style
preference. The light token block is duplicated once, for the no-JS `prefers-color-scheme`
fallback; these tests keep the two copies from drifting apart.

Run: python -B -m unittest test_splash_tokens_sync -v
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent

TOKENS_CSS = ROOT / "static/css/tokens.css"
SPLASH_TOKENS_CSS = ROOT / "desktop/splash/tokens.css"
TOKEN_FREE_STYLESHEETS = (
    *sorted(path for path in (ROOT / "static/css").glob("*.css") if path != TOKENS_CSS),
    ROOT / "desktop/splash/splash.css",
    # Recursive: a future subfolder under console-ui/src is covered without editing this gate.
    *sorted((ROOT / "console-ui/src").rglob("*.css")),
)

LIGHT_SELECTOR = re.compile(r':root\[data-theme="light"\]\s*\{')
DARK_SELECTOR = re.compile(r':root\s*,\s*:root\[data-theme="dark"\]\s*\{')
FALLBACK_MEDIA = re.compile(r"@media\s*\(prefers-color-scheme:\s*light\)\s*\{")
FALLBACK_SELECTOR = re.compile(r":root:not\(\[data-theme\]\)\s*\{")

RAW_HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")
RAW_RGB = re.compile(r"\brgba?\(")
ENCODED_HEX = re.compile(r"%23[0-9a-fA-F]{3,8}")
PULSE_KEYFRAMES = re.compile(r"@keyframes\s+pulse\b")
PULSE_ANIMATION = re.compile(r"animation(?:-name)?\s*:[^;{}]*\bpulse\b")
FROZEN_MOTION = re.compile(r"animation-duration\s*:\s*0\.01ms\b")
ITALIC = re.compile(r"font-style\s*:\s*italic\b", re.IGNORECASE)
TOAST = re.compile(r"\btoast\s*\(")


def strip_css_comments(text):
    """Blank out `/* ... */` comments while keeping the line numbering intact."""
    lines = []
    in_comment = False
    for line in text.splitlines():
        kept = []
        index = 0
        while index < len(line):
            if in_comment:
                end = line.find("*/", index)
                if end == -1:
                    index = len(line)
                else:
                    in_comment = False
                    index = end + 2
            else:
                start = line.find("/*", index)
                if start == -1:
                    kept.append(line[index:])
                    index = len(line)
                else:
                    kept.append(line[index:start])
                    in_comment = True
                    index = start + 2
        lines.append("".join(kept))
    return lines


def read_css(path):
    return path.read_text(encoding="utf-8")


def block_body(text, selector, what):
    """Return the body of the first block matching `selector` (which must end in an open brace)."""
    match = selector.search(text)
    if match is None:
        raise AssertionError(f"{what} block not found")
    depth = 0
    for index in range(match.end() - 1, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[match.end():index]
    raise AssertionError(f"{what} block is unbalanced")


def fallback_body(text):
    """The `:root:not([data-theme])` body inside the `prefers-color-scheme: light` media query."""
    outer = block_body(text, FALLBACK_MEDIA, "prefers-color-scheme: light")
    return block_body(outer, FALLBACK_SELECTOR, ":root:not([data-theme])")


def declarations(body):
    """Normalized declaration list: whitespace-insensitive, order-preserving, comments dropped."""
    body = "\n".join(strip_css_comments(body))
    out = []
    for chunk in body.split(";"):
        declaration = re.sub(r"\s+", " ", chunk).strip()
        if declaration:
            out.append(declaration)
    return out


def declaration_map(body):
    pairs = {}
    for declaration in declarations(body):
        name, _, value = declaration.partition(":")
        pairs[name.strip()] = value.strip()
    return pairs


class SplashTokensSyncTest(unittest.TestCase):
    def test_token_copies_are_byte_identical(self):
        source = TOKENS_CSS.read_bytes()
        splash = SPLASH_TOKENS_CSS.read_bytes()
        self.assertEqual(
            source,
            splash,
            "desktop/splash/tokens.css must be a byte-identical copy of static/css/tokens.css",
        )
        self.assertGreater(len(source), 0, "static/css/tokens.css is empty")

    def test_token_files_use_lf_only(self):
        for path in (TOKENS_CSS, SPLASH_TOKENS_CSS):
            with self.subTest(path=str(path.relative_to(ROOT))):
                data = path.read_bytes()
                self.assertNotIn(b"\r", data, f"{path.name} must use LF line endings only")
                self.assertTrue(data.endswith(b"\n"), f"{path.name} must end with a newline")

    def test_new_z_indices_are_theme_independent(self):
        text = read_css(TOKENS_CSS)
        independent = declaration_map(block_body(text, re.compile(r"(?m)^:root\s*\{"), "layout"))
        self.assertEqual(independent.get("--z-workbench"), "100")
        self.assertEqual(independent.get("--z-confirm"), "350")
        for selector in (DARK_SELECTOR, LIGHT_SELECTOR):
            body = declaration_map(block_body(text, selector, "theme"))
            self.assertNotIn("--z-workbench", body)
            self.assertNotIn("--z-confirm", body)

    def test_shared_splash_renders_recovery_and_reports_paint(self):
        splash = ROOT / "desktop/splash"
        html = (splash / "index.html").read_text(encoding="utf-8")
        js = (splash / "splash.js").read_text(encoding="utf-8")
        css = read_css(splash / "splash.css")
        self.assertIn('role="status"', html)
        self.assertIn('role="alert"', html)
        self.assertIn("正在恢复控制台窗口…", js)
        self.assertIn("Hub 与会话不受影响", js)
        self.assertIn("重试恢复控制台窗口", js)
        self.assertIn("retry_webview", js)
        self.assertIn("splash_surface_ready", js)
        self.assertIn("await stylesLoaded", js)
        self.assertIn("requestAnimationFrame", js)
        self.assertIn("var(--fs-heading)", css)
        self.assertIn("var(--lh-heading)", css)
        self.assertIn("var(--danger-soft)", css)
        self.assertIn("var(--track)", css)
        self.assertNotRegex(css, RAW_HEX)
        self.assertNotRegex(css, RAW_RGB)
        self.assertNotRegex(css, ITALIC)
        self.assertNotRegex(css, PULSE_KEYFRAMES)

    def test_light_block_matches_no_js_fallback(self):
        text = read_css(TOKENS_CSS)
        light = declarations(block_body(text, LIGHT_SELECTOR, ':root[data-theme="light"]'))
        fallback = declarations(fallback_body(text))
        self.assertTrue(light, "the light token block is empty")
        self.assertEqual(
            light,
            fallback,
            "the prefers-color-scheme fallback must repeat the light block verbatim",
        )
        self.assertEqual(
            declaration_map(block_body(text, LIGHT_SELECTOR, ':root[data-theme="light"]')),
            declaration_map(fallback_body(text)),
            "the fallback must declare exactly the light token values",
        )

    def test_terminal_background_matches_app_background(self):
        text = read_css(TOKENS_CSS)
        blocks = {
            "dark": block_body(text, DARK_SELECTOR, "dark"),
            "light": block_body(text, LIGHT_SELECTOR, "light"),
        }
        for name, body in blocks.items():
            with self.subTest(theme=name):
                values = declaration_map(body)
                self.assertIn("--term-bg", values, f"the {name} block has no --term-bg")
                self.assertIn("--bg-term", values, f"the {name} block has no --bg-term")
                self.assertEqual(
                    values["--term-bg"],
                    values["--bg-term"],
                    f"xterm must paint the pane background in the {name} theme",
                )

    def test_console_and_splash_css_have_no_raw_colour_literals(self):
        offenders = []
        for path in TOKEN_FREE_STYLESHEETS:
            for number, line in enumerate(strip_css_comments(read_css(path)), 1):
                if RAW_HEX.search(line) or RAW_RGB.search(line) or ENCODED_HEX.search(line):
                    offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
        self.assertEqual(
            offenders,
            [],
            "raw colour literals outside tokens.css:\n" + "\n".join(offenders),
        )

    def test_no_pulse_animations_or_frozen_motion(self):
        offenders = []
        for path in TOKEN_FREE_STYLESHEETS:
            for number, line in enumerate(strip_css_comments(read_css(path)), 1):
                if (
                    PULSE_KEYFRAMES.search(line)
                    or PULSE_ANIMATION.search(line)
                    or FROZEN_MOTION.search(line)
                ):
                    offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
        self.assertEqual(
            offenders,
            [],
            "pulse animations and the 0.01ms motion freeze are retired:\n" + "\n".join(offenders),
        )

    def test_console_sources_use_tokenized_palette_and_current_feedback(self):
        for path in TOKEN_FREE_STYLESHEETS:
            with self.subTest(path=str(path.relative_to(ROOT))):
                css = "\n".join(strip_css_comments(read_css(path)))
                self.assertNotRegex(css, ITALIC)
                self.assertNotRegex(css, TOAST)
        for path in (ROOT / "console-ui/src").rglob("*"):
            if path.suffix in {".ts", ".tsx"}:
                with self.subTest(path=path.name):
                    self.assertNotRegex(path.read_text(encoding="utf-8"), TOAST)
        self.assertNotRegex(
            (ROOT / "console-ui/src/terminal-theme.ts").read_text(encoding="utf-8"), RAW_HEX,
        )


if __name__ == "__main__":
    unittest.main()
