//! The pipe to the desktop app that started this hub. The owner's requests go
//! out on stdout, what became of them comes back on stdin.
use super::Runtime;
use crate::{
    contract::*,
    desktop::{self, Payload, Report, Request, State, MAX_LINE},
    store::Receipt,
};
use serde_json::{json, Value};
use std::{
    fs::File,
    io::{self, BufRead, BufReader, Read, Write},
    os::windows::io::{FromRawHandle, IntoRawHandle},
    thread,
};
use tokio::sync::mpsc;
use windows::Win32::{
    Foundation::{SetHandleInformation, HANDLE, HANDLE_FLAGS, HANDLE_FLAG_INHERIT},
    System::Console::{
        GetStdHandle, SetStdHandle, STD_HANDLE, STD_INPUT_HANDLE, STD_OUTPUT_HANDLE,
    },
};

/// The desktop works on one request at a time. More than these are refused.
pub const WAITING: usize = 8;

pub struct Pipe {
    input: File,
    output: File,
}
impl Pipe {
    /// To be called before the first child exists. A child that held either end
    /// could pose as this hub, so it finds them neither as its own streams nor
    /// among the handles it inherits.
    pub fn take() -> io::Result<Self> {
        Ok(Self {
            input: take(STD_INPUT_HANDLE)?,
            output: take(STD_OUTPUT_HANDLE)?,
        })
    }
    /// Announce this hub, then serve both directions on threads of their own: a
    /// desktop that does not read holds up nothing else. The reports end when
    /// the desktop closes its end.
    pub fn start(
        mut self,
        announcement: &str,
        requests: mpsc::Receiver<Request>,
    ) -> io::Result<mpsc::Receiver<Report>> {
        self.output.write_all(announcement.as_bytes())?;
        let (reports, inbox) = mpsc::channel(WAITING);
        let undelivered = reports.downgrade();
        thread::Builder::new()
            .name("hub-requests".into())
            .spawn(move || send(self.output, requests, undelivered))?;
        thread::Builder::new()
            .name("hub-supervisor".into())
            .spawn(move || listen(self.input, reports))?;
        Ok(inbox)
    }
}
fn take(slot: STD_HANDLE) -> io::Result<File> {
    let nothing = File::options().read(true).write(true).open("NUL")?;
    // SAFETY: the process got this stream for itself. Its slot is given another
    // one, so the returned file is the only owner.
    unsafe {
        let stream = GetStdHandle(slot)?;
        if stream.is_invalid() {
            return Err(io::ErrorKind::NotConnected.into());
        }
        SetHandleInformation(stream, HANDLE_FLAG_INHERIT.0, HANDLE_FLAGS(0))?;
        SetStdHandle(slot, HANDLE(nothing.into_raw_handle()))?;
        Ok(File::from_raw_handle(stream.0))
    }
}

fn send(
    mut output: impl Write,
    mut requests: mpsc::Receiver<Request>,
    reports: mpsc::WeakSender<Report>,
) {
    while let Some(request) = requests.blocking_recv() {
        if output.write_all(request.line().as_bytes()).is_ok() {
            continue;
        }
        // Nobody reads any more. How much of this one arrived is unknown.
        requests.close();
        let mut lost = Some(request);
        while let Some(request) = lost {
            if let Some(reports) = reports.upgrade() {
                let _ = reports.blocking_send(Report::new(&request.id, State::Unconfirmed));
            }
            lost = requests.blocking_recv();
        }
    }
}
fn listen(input: impl Read, reports: mpsc::Sender<Report>) {
    let mut input = BufReader::new(input);
    let mut line = vec![];
    loop {
        line.clear();
        let limit = MAX_LINE as u64;
        match input.by_ref().take(limit).read_until(b'\n', &mut line) {
            Ok(0) | Err(_) => return,
            // Too long, or cut off by the end. Neither is a message.
            Ok(_) if line.last() != Some(&b'\n') => drop(input.skip_until(b'\n')),
            Ok(_) => {
                if let Some(report) = Report::read(&line) {
                    if reports.blocking_send(report).is_err() {
                        return;
                    }
                }
            }
        }
    }
}

impl Runtime {
    /// Pass a request of the owner on, once. A repeat finds the receipt.
    pub(super) fn relay(&mut self, actor: &str, c: &Command) -> Result<Value> {
        self.owner(actor, &c.target)?;
        let payload = Payload::parse(&c.payload)
            .filter(|_| desktop::request_id(&c.command_id))
            .ok_or(INVALID)?;
        // The place comes first, so whatever is recorded is also sent.
        let place = self.desktop.as_ref().and_then(|d| d.try_reserve().ok());
        let place = place.ok_or(Error(409, "desktop_unavailable"))?;
        let body = json!({"v":1,"command_id":c.command_id,"op":payload.op,"state":State::Accepted});
        self.store.record(Receipt {
            actor,
            command: c,
            body: &body,
        })?;
        place.send(Request {
            id: c.command_id.clone(),
            payload,
        });
        Ok(body)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn request(id: &str) -> Request {
        let payload = Payload::parse(&json!({"op":"restart"})).unwrap();
        Request {
            id: id.into(),
            payload,
        }
    }

    #[test]
    fn only_whole_short_lines_of_the_desktop_are_reports() {
        let good = Report::new("a", State::Working).line();
        let long = format!("{}{}", " ".repeat(MAX_LINE), good);
        let cut = good.trim_end();
        let input = format!("{long}noise\n{good}{}{good}{cut}", request("a").line());
        let (tx, mut rx) = mpsc::channel(WAITING);
        listen(input.as_bytes(), tx);
        for _ in 0..2 {
            assert_eq!(rx.blocking_recv(), Report::read(good.as_bytes()));
        }
        assert_eq!(rx.blocking_recv(), None);
    }

    #[test]
    fn a_broken_pipe_leaves_no_request_without_an_outcome() {
        struct Broken;
        impl Write for Broken {
            fn write(&mut self, _: &[u8]) -> io::Result<usize> {
                Err(io::ErrorKind::BrokenPipe.into())
            }
            fn flush(&mut self) -> io::Result<()> {
                Ok(())
            }
        }
        let (tx, rx) = mpsc::channel(WAITING);
        let (reports, mut inbox) = mpsc::channel(WAITING);
        // A place that was reserved before the pipe broke still counts.
        let place = tx.clone().try_reserve_owned().unwrap();
        tx.try_send(request("a")).unwrap();
        tx.try_send(request("b")).unwrap();
        let weak = reports.downgrade();
        let writer = thread::spawn(move || send(Broken, rx, weak));
        let unconfirmed = |id| Some(Report::new(id, State::Unconfirmed));
        assert_eq!(inbox.blocking_recv(), unconfirmed("a"));
        assert_eq!(inbox.blocking_recv(), unconfirmed("b"));
        assert!(tx.try_reserve().is_err(), "the desktop is gone");
        place.send(request("c"));
        assert_eq!(inbox.blocking_recv(), unconfirmed("c"));
        writer.join().unwrap();
        // The writer does not keep the reports open: their end stops the hub.
        drop(reports);
        assert_eq!(inbox.blocking_recv(), None);
    }
}
