//! One answer to one card, as keys. A key goes out once, and the next one only
//! after the same card shows what the last one did. Whatever stays unproven ends
//! the plan: an Enter on the wrong row would be somebody else's consent.
use super::screen::{squash, Act, Card, Kind, Row};
use std::io;

#[derive(Clone, Copy)]
pub enum Key {
    Up,
    Down,
    Enter,
    Esc,
    /// Ctrl+S sends a form.
    Send,
    /// Ctrl+U empties a text row.
    Clear,
}
/// Keys of one session. The runtime writes the same input only once in a turn,
/// so each key has a number, in place of the scan code that nobody reads:
/// `CSI Vk;Sc;Uc;Kd;Cs;Rc _`, pressed and released. After the first one the
/// console holds a bare Esc back, so that key has to come this way, too.
#[derive(Default)]
pub struct Keys(u32);
impl Keys {
    fn event(&mut self, vk: u32, unit: u32, state: u32) -> String {
        self.0 += 1;
        let n = self.0;
        format!("\x1b[{vk};{n};{unit};1;{state};1_\x1b[{vk};{n};{unit};0;{state};1_")
    }
    pub fn press(&mut self, key: Key) -> String {
        const CTRL: u32 = 8;
        const ENHANCED: u32 = 256;
        match key {
            Key::Up => self.event(38, 0, ENHANCED),
            Key::Down => self.event(40, 0, ENHANCED),
            Key::Enter => self.event(13, 13, 0),
            Key::Esc => self.event(27, 27, 0),
            Key::Send => self.event(83, 19, CTRL),
            Key::Clear => self.event(85, 21, CTRL),
        }
    }
    /// The first character carries the number.
    fn text(&mut self, text: &str) -> String {
        let mut rest = text.chars();
        let first = rest.next().into_iter().collect::<String>();
        let first: String = first
            .encode_utf16()
            .map(|unit| self.event(0, unit.into(), 0))
            .collect();
        first + rest.as_str()
    }
}

enum Goal {
    Escape,
    Press(usize),
    Choose(usize),
    Write(usize, String),
}
/// What the card has to show before the next key.
enum Proof {
    On(usize),
    Checked,
    Typed(String),
}
pub struct Reply {
    pub approve: bool,
    /// Text of the chosen row, or the text for the question.
    pub said: String,
    pub reason: Option<String>,
    /// It ends the turn as well.
    pub stops: bool,
    /// The key that sends the answer is out.
    pub sent: bool,
    goal: Goal,
    proof: Option<Proof>,
}

fn refuse(why: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, why.to_owned())
}

/// The choices that the caller may name. `None` if a form cannot be answered.
pub fn options(card: &Card) -> Vec<String> {
    let mut all: Vec<String> = Vec::new();
    if card.question {
        let words = ["approve", "approve_session", "answer", "deny"];
        let choices = card.rows.iter().filter(|r| r.kind == Kind::Choice);
        let choices = choices.map(|r| r.label.clone());
        all.extend(choices.filter(|l| !l.is_empty() && !words.contains(&l.as_str())));
        if card.only(|r| r.kind == Kind::Text).is_some() {
            all.push("answer".into());
        }
    } else if card.button(Act::Once).is_some() {
        all.push("approve".into());
    }
    all.push("deny".into());
    all
}

impl Reply {
    pub fn new(card: &Card, decision: &str, text: Option<&str>) -> io::Result<Self> {
        let named = |names: [&str; 2]| {
            card.only(|r| {
                r.kind == Kind::Button && names.contains(&r.label.to_lowercase().as_str())
            })
        };
        let stop = card.button(Act::Stop);
        let refusal = if card.question {
            named(["skip", "跳过"])
        } else {
            card.button(Act::Deny)
        };
        let (goal, stops) = match decision {
            // Esc skips a question, but on any other card it stops the turn.
            "deny" if card.esc == "skip" => (Goal::Escape, false),
            "deny" => match (refusal, card.esc, stop) {
                (Some(row), ..) => (Goal::Press(row), false),
                (None, "stop", _) => (Goal::Escape, true),
                (None, _, Some(row)) => (Goal::Press(row), true),
                _ => return Err(refuse("this card shows no way to refuse")),
            },
            _ if !options(card).iter().any(|o| o == decision) => {
                return Err(refuse("this card does not offer that"));
            }
            "approve" if !card.question => {
                let row = card.button(Act::Once);
                (Goal::Press(row.ok_or(io::ErrorKind::InvalidInput)?), false)
            }
            "answer" => {
                let row = card.only(|r| r.kind == Kind::Text);
                let text = text.filter(|t| !t.is_empty());
                let (Some(row), Some(text)) = (row, text) else {
                    return Err(refuse("an answer needs a text"));
                };
                (Goal::Write(row, text.into()), false)
            }
            label => {
                let row = card.only(|r| r.kind == Kind::Choice && r.label == label);
                (Goal::Choose(row.ok_or(io::ErrorKind::InvalidInput)?), false)
            }
        };
        Ok(Self {
            approve: decision != "deny",
            said: text.unwrap_or(decision).into(),
            reason: None,
            stops,
            sent: false,
            goal,
            proof: None,
        })
    }

    /// The next key for this card, if the last one had its effect.
    pub fn next(&mut self, card: &Card, keys: &mut Keys) -> Option<String> {
        if self.sent {
            return None;
        }
        let row = match &self.goal {
            Goal::Escape => {
                self.sent = true;
                return Some(keys.press(Key::Esc));
            }
            Goal::Press(row) | Goal::Choose(row) | Goal::Write(row, _) => *row,
        };
        let target = card.rows.get(row)?;
        let proven = match &self.proof {
            None => true,
            Some(Proof::On(row)) => card.selected == *row,
            Some(Proof::Checked) => target.checked,
            Some(Proof::Typed(text)) => squash(&target.typed) == squash(text),
        };
        if !proven {
            return None;
        }
        if card.selected != row {
            let down = card.selected < row;
            let next = if down {
                card.selected + 1
            } else {
                card.selected - 1
            };
            self.proof = Some(Proof::On(next));
            return Some(keys.press(if down { Key::Down } else { Key::Up }));
        }
        let ready = match &self.goal {
            Goal::Choose(_) => target.checked,
            Goal::Write(_, text) => squash(&target.typed) == squash(text),
            _ => {
                self.sent = true;
                return Some(keys.press(Key::Enter));
            }
        };
        if ready {
            // The form sends everything that is marked.
            let choice = |r: &Row| r.kind == Kind::Choice && r.checked;
            let others = card.rows.iter().enumerate();
            if others.filter(|(_, r)| choice(r)).any(|(i, _)| i != row) {
                return None;
            }
            self.sent = true;
            return Some(keys.press(Key::Send));
        }
        Some(match &self.goal {
            Goal::Write(_, text) if target.typed.is_empty() => {
                self.proof = Some(Proof::Typed(text.clone()));
                keys.text(text)
            }
            Goal::Write(..) => {
                self.proof = Some(Proof::Typed(String::new()));
                keys.press(Key::Clear)
            }
            _ => {
                self.proof = Some(Proof::Checked);
                keys.press(Key::Enter)
            }
        })
    }
}

/// Whether a tool result says that nobody let the tool run.
pub fn refused(result: &str) -> bool {
    let trimmed = result.trim();
    let low = trimmed.to_lowercase();
    if [
        "reject", "denied", "declin", "cancel", "拒绝", "取消", "跳过",
    ]
    .iter()
    .any(|word| low.contains(word))
    {
        return true;
    }
    if low == "skipped" {
        return true;
    }
    [
        "user skipped",
        "skipped by user",
        "skipped by the user",
        "question skipped",
        "tool skipped",
        "permission skipped",
    ]
    .iter()
    .any(|phrase| low.contains(phrase))
}
/// Whether the CLI's own word for a tool agrees with the answer to its card.
pub fn agrees(approve: bool, fate: &str) -> bool {
    if approve {
        ["done", "completed", "failed", "error"].contains(&fate)
    } else {
        ["cancelled", "canceled", "skipped"].contains(&fate)
    }
}

#[cfg(test)]
mod tests {
    use super::super::screen::Screen;
    use super::*;

    const FOOT: &str = "\n  Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip\n";
    fn form(rows: &str) -> Card {
        let text = format!("  (required) Which one?\n{rows}  Submit\n  Skip\n{FOOT}");
        Screen::new(&text).card().unwrap()
    }
    fn confirm(rows: &str, foot: &str) -> Card {
        let text = format!("────────────\n\n  是否允许？\n{rows}\n\n  ↑↓ navigate | Enter / shortcut confirm | Esc {foot}\n");
        Screen::new(&text).card().unwrap()
    }
    /// The virtual key and the character of what `next` pressed.
    fn step(reply: &mut Reply, card: &Card, keys: &mut Keys) -> Option<(u32, u32)> {
        let raw = reply.next(card, keys)?;
        let body = raw.strip_prefix("\x1b[").unwrap();
        let mut parts = body.split(';').map(|n| n.parse().unwrap());
        Some((parts.next().unwrap(), parts.nth(1).unwrap()))
    }

    #[test]
    fn the_same_key_is_another_text_every_time() {
        let mut keys = Keys::default();
        let all = [
            keys.press(Key::Down),
            keys.press(Key::Down),
            keys.text("好 yes"),
            keys.text("好 yes"),
        ];
        assert_eq!(all[0], "\x1b[40;1;0;1;256;1_\x1b[40;1;0;0;256;1_");
        assert!(all[2].contains(";22909;1;0;1_") && all[2].ends_with("_ yes"));
        assert!(all[0] != all[1] && all[2] != all[3]);
    }

    #[test]
    fn enter_comes_only_after_the_cursor_has_arrived() {
        let mut keys = Keys::default();
        let card = |on: usize| {
            let rows = ["Always allow", "Reject", "Allow once"];
            let row = |(i, r): (usize, &&str)| format!("{} {r}\n", if i == on { "❯" } else { " " });
            confirm(
                &rows.iter().enumerate().map(row).collect::<String>(),
                "stop",
            )
        };
        let mut reply = Reply::new(&card(0), "approve", None).unwrap();
        assert_eq!(step(&mut reply, &card(0), &mut keys), Some((40, 0)));
        // Not moved yet, or moved too far: no second guess.
        assert_eq!(step(&mut reply, &card(0), &mut keys), None);
        assert_eq!(step(&mut reply, &card(2), &mut keys), None);
        assert_eq!(step(&mut reply, &card(1), &mut keys), Some((40, 0)));
        assert_eq!(step(&mut reply, &card(2), &mut keys), Some((13, 13)));
        assert!(reply.sent && step(&mut reply, &card(2), &mut keys).is_none());

        let mut reply = Reply::new(&card(2), "deny", None).unwrap();
        assert_eq!(step(&mut reply, &card(2), &mut keys), Some((38, 0)));
        assert_eq!(step(&mut reply, &card(1), &mut keys), Some((13, 13)));
        assert!(!reply.stops);
    }

    #[test]
    fn a_refusal_stops_the_turn_only_where_nothing_else_is_offered() {
        let mut keys = Keys::default();
        let mut deny = |card: &Card| {
            let mut reply = Reply::new(card, "deny", None).unwrap();
            (step(&mut reply, card, &mut keys).unwrap().0, reply.stops)
        };
        assert_eq!(
            deny(&confirm("❯ Reject\n  Reject and stop", "stop")),
            (13, false)
        );
        assert_eq!(deny(&confirm("❯ Allow similar", "stop")), (27, true));
        assert_eq!(deny(&confirm("❯ Reject and stop", "x")), (13, true));
        assert_eq!(deny(&form("❯ ( ) a\n")), (27, false));
        let none = confirm("❯ Allow similar", "x");
        assert!(Reply::new(&none, "deny", None).is_err());
        assert_eq!(options(&none), ["deny"]);
        for wrong in ["approve", "Allow similar", "approve_session", ""] {
            assert!(Reply::new(&none, wrong, None).is_err(), "{wrong}");
        }
    }

    #[test]
    fn a_form_is_sent_with_exactly_one_proven_choice() {
        let mut keys = Keys::default();
        let start = form("❯ ( ) a\n  ( ) b\n");
        assert_eq!(options(&start), ["a", "b", "deny"]);
        let mut reply = Reply::new(&start, "b", None).unwrap();
        assert_eq!(step(&mut reply, &start, &mut keys), Some((40, 0)));
        let there = form("  ( ) a\n❯ ( ) b\n");
        assert_eq!(step(&mut reply, &there, &mut keys), Some((13, 13)));
        assert_eq!(step(&mut reply, &there, &mut keys), None);
        let two = form("  (✓) a\n❯ (✓) b\n");
        assert_eq!(step(&mut reply, &two, &mut keys), None);
        let done = form("  ( ) a\n❯ (●) b\n");
        assert_eq!(step(&mut reply, &done, &mut keys), Some((83, 19)));

        // Something already stands in the text row.
        let text = |typed: &str| form(&format!("  ( ) a\n❯ ( ) Other: {typed}\n"));
        assert_eq!(options(&text("")), ["a", "answer", "deny"]);
        assert!(Reply::new(&text(""), "answer", None).is_err());
        let mut reply = Reply::new(&text("old"), "answer", Some("my own")).unwrap();
        assert_eq!(step(&mut reply, &text("old"), &mut keys), Some((85, 21)));
        let empty = text("[自定义描述...]");
        assert_eq!(step(&mut reply, &empty, &mut keys), Some((0, 109)));
        assert_eq!(step(&mut reply, &text("my"), &mut keys), None);
        assert_eq!(step(&mut reply, &text("my own"), &mut keys), Some((83, 19)));
    }
}
