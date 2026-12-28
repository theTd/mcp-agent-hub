//! One-time import of a stopped 1.3.7 Hub into `legacy.db`, read-only afterwards.
//!
//! The source is opened immutable while writers are locked out. Everything lands in one
//! transaction that also flips `meta.state` from `importing` to `ready`, so a refused,
//! failed or killed import leaves a directory that `check` rejects.
mod delivery;
mod settings;
mod source;

use rusqlite::{params, Connection, OpenFlags, OptionalExtension};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use source::{Item, Source, TABLES};
use std::{fmt::Display, fs, io::Read, path::Path};

type Res<T> = Result<T, String>;
type Object = Map<String, Value>;

const FILE: &str = "legacy.db";
const VERSION: i64 = 1;
const PREFIX: &str = "legacy_";
const USAGE: &str = "hub import --source DIR --receipts FILE --data-dir NEW
hub import --show --data-dir DIR [--session ID | --offset N --limit N]";

fn sha(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn io<T, E: Display>(what: &str, result: Result<T, E>) -> Res<T> {
    result.map_err(|e| format!("{what}: {e}"))
}

pub fn run(args: &[String]) -> Res<()> {
    let (mut show, mut opts) = (false, Object::new());
    let mut args = args.iter();
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--show" if !show => show = true,
            "--source" | "--receipts" | "--data-dir" | "--session" | "--offset" | "--limit" => {
                let value = args.next().ok_or(USAGE)?;
                if opts.insert(arg.clone(), json!(value)).is_some() {
                    return Err(USAGE.into());
                }
            }
            _ => return Err(USAGE.into()),
        }
    }
    let get = |name: &str| opts.get(name).and_then(Value::as_str);
    let data = Path::new(get("--data-dir").ok_or(USAGE)?);
    if show {
        if get("--source").or(get("--receipts")).is_some() {
            return Err(USAGE.into());
        }
        let number = |name, default| get(name).map_or(Ok(default), |n| io(name, n.parse()));
        let out = match get("--session") {
            Some(sid) => detail(data, sid)?.ok_or("unknown session")?,
            None => {
                let db = ready(data)?.ok_or("no import in this directory")?;
                json!({"v":1,"report":meta(&db,"report")?,"settings":settings(data)?,
                    "sessions":list(data, number("--offset", 0)?, number("--limit", 50)?)?})
            }
        };
        println!("{out}");
        return Ok(());
    }
    if opts.len() != 3 {
        return Err(USAGE.into());
    }
    let (from, receipts) = (
        get("--source").ok_or(USAGE)?,
        Path::new(get("--receipts").ok_or(USAGE)?),
    );
    println!("{}", import(Path::new(from), receipts, data)?);
    Ok(())
}

fn apart(a: &Path, b: &Path) -> Res<()> {
    if a.starts_with(b) || b.starts_with(a) {
        return Err("--data-dir and --source must not contain each other".into());
    }
    Ok(())
}

const USED: &str = "--data-dir already belongs to a Hub or holds other files, use a new directory";

/// Without an import of its own, a directory may only hold the lock.
fn unused(data: &Path) -> Res<()> {
    let has = |path: &Path| io("--data-dir", path.try_exists());
    if !has(data)? || has(&data.join(FILE))? {
        return Ok(());
    }
    for entry in io("--data-dir", fs::read_dir(data))? {
        if io("--data-dir", entry)?.file_name() != "hub.lock" {
            return Err(USED.into());
        }
    }
    Ok(())
}

fn import(from: &Path, receipts: &Path, data: &Path) -> Res<Value> {
    let from = io("--source", std::path::absolute(from))?;
    let real = io("--source", fs::canonicalize(&from))?;
    let receipts = &io("--receipts", fs::canonicalize(receipts))?;
    apart(&io("--data-dir", std::path::absolute(data))?, &from)?;
    unused(data)?;
    io("--data-dir", fs::create_dir_all(data))?;
    let own = io("--data-dir", fs::canonicalize(data))?;
    apart(&own, &real)?;
    if receipts.starts_with(&own) {
        return Err("--receipts must not lie in --data-dir".into());
    }
    // The service holds the same lock for its whole life.
    let lock = io(
        "hub.lock",
        fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(data.join("hub.lock")),
    )?;
    lock.try_lock().map_err(|_| "data_in_use")?;
    unused(data)?;

    let mut db = io(FILE, Connection::open(data.join(FILE)))?;
    io(FILE, db.execute_batch("PRAGMA synchronous=FULL"))?;
    let done = state(&db)?.as_deref() == Some("ready");
    if !done {
        if data.join("runtime.db").exists() {
            return Err(USED.into());
        }
        io(
            FILE,
            db.execute_batch(&format!(
                "BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                INSERT OR IGNORE INTO meta VALUES('state','importing');
                PRAGMA user_version={VERSION};
                COMMIT;"
            )),
        )?;
    }
    let source = Source::open(&from, receipts)?;
    if done {
        if meta(&db, "source")? != source.files {
            return Err("--data-dir already holds an import of different files".into());
        }
        let mut report = meta(&db, "report")?;
        report["already_imported"] = json!(true);
        return Ok(report);
    }
    let tx = io(FILE, db.transaction())?;
    let report = fill(&tx, &source)?;
    io(FILE, tx.commit())?;
    Ok(report)
}

fn fill(db: &Connection, source: &Source) -> Res<Value> {
    let mut reasons = source.unfinished()?;
    let deliveries = delivery::check(source, &mut reasons)?;
    if !reasons.is_empty() {
        let (count, shown) = (reasons.len(), reasons.len().min(100));
        return Err(format!(
            "nothing was imported, {count} problems in the old data:\n{}",
            reasons[..shown].join("\n")
        ));
    }
    let (settings, not_applied) = settings::convert(source)?;
    io(
        FILE,
        db.execute_batch(
            "CREATE TABLE sessions(
                legacy_id TEXT PRIMARY KEY,ended REAL NOT NULL,summary TEXT NOT NULL,
                image TEXT NOT NULL,terminal BLOB);
            CREATE INDEX recent ON sessions(ended DESC,legacy_id);
            CREATE TABLE records(
                seq INTEGER PRIMARY KEY,kind TEXT NOT NULL,key TEXT NOT NULL,legacy_id TEXT,
                image TEXT NOT NULL,UNIQUE(kind,key));
            CREATE INDEX by_session ON records(legacy_id,seq);",
        ),
    )?;
    let prepare = |sql| io(FILE, db.prepare(sql));
    let mut session = prepare("INSERT INTO sessions VALUES(?,?,?,?,?)")?;
    let mut record = prepare("INSERT INTO records VALUES(NULL,?,?,?,?)")?;
    source.walk(&deliveries, &mut |item| {
        let written = match item {
            Item::Session(id, ended, summary, image, terminal) => {
                session.execute(params![id, ended, summary, image, terminal])
            }
            Item::Record(kind, key, id, image) => record.execute(params![kind, key, id, image]),
        };
        io("write", written).map(drop)
    })?;
    // Read the source again and compare it with what was really stored.
    let mut session = prepare(
        "SELECT ended=? AND summary=? AND image=? AND terminal IS ? FROM sessions
        WHERE legacy_id=?",
    )?;
    let mut record =
        prepare("SELECT legacy_id IS ? AND image=? FROM records WHERE kind=? AND key=?")?;
    source.walk(&deliveries, &mut |item| {
        let same = match item {
            Item::Session(id, ended, summary, image, terminal) => {
                session.query_row(params![ended, summary, image, terminal, id], |r| r.get(0))
            }
            Item::Record(kind, key, id, image) => {
                record.query_row(params![id, image, kind, key], |r| r.get(0))
            }
        };
        match io("verify", same)? {
            true => Ok(()),
            false => Err("verify: stored content differs from the source".into()),
        }
    })?;
    let count = |sql: &str, kind: &str| -> Res<i64> {
        io("verify", db.query_row(sql, [kind], |r| r.get(0)))
    };
    let mut counts = Object::new();
    let expected = source.counts()?.into_iter();
    for (kind, expected) in expected.chain([("deliveries", deliveries.len() as i64)]) {
        let stored = match kind {
            "sessions" => count("SELECT count(*) FROM sessions WHERE ?<>''", kind)?,
            _ => count("SELECT count(*) FROM records WHERE kind=?", kind)?,
        };
        if stored != expected {
            return Err(format!("verify: {kind} has {stored} of {expected} records"));
        }
        // Rows the old Hub kept after a session was deleted, and rows of no session.
        let loose = count(
            "SELECT count(*) FROM records r WHERE kind=? AND NOT EXISTS
            (SELECT 1 FROM sessions s WHERE s.legacy_id=r.legacy_id)",
            kind,
        )?;
        counts.insert(
            kind.into(),
            json!({"imported":stored,"without_session":loose}),
        );
    }
    let report = json!({"v":1,"state":"ready","source_instance":source.instance()?,
        "files":source.files,"counts":counts,"not_applied":not_applied});
    for (key, value) in [
        ("source", &source.files),
        ("settings", &settings),
        ("report", &report),
    ] {
        let row = params![key, value.to_string()];
        io(FILE, db.execute("INSERT INTO meta VALUES(?,?)", row))?;
    }
    io(
        FILE,
        db.execute("UPDATE meta SET value='ready' WHERE key='state'", []),
    )?;
    Ok(report)
}

/// None is a file that never got its first commit.
fn state(db: &Connection) -> Res<Option<String>> {
    let (tables, version): (i64, i64) = io(
        FILE,
        db.query_row(
            "SELECT (SELECT count(*) FROM sqlite_schema),user_version FROM pragma_user_version",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        ),
    )?;
    if tables == 0 && version == 0 {
        return Ok(None);
    }
    if version != VERSION {
        return Err(format!("{FILE}: unknown version {version}"));
    }
    let sql = "SELECT value FROM meta WHERE key='state'";
    io(FILE, db.query_row(sql, [], |r| r.get(0)).optional())
}

fn meta(db: &Connection, key: &str) -> Res<Value> {
    let sql = "SELECT value FROM meta WHERE key=?";
    let raw: String = io(FILE, db.query_row(sql, [key], |r| r.get(0)))?;
    io(FILE, serde_json::from_str(&raw))
}

fn ready(data: &Path) -> Res<Option<Connection>> {
    let path = data.join(FILE);
    if !io(FILE, path.try_exists())? {
        return Ok(None);
    }
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let db = io(FILE, Connection::open_with_flags(path, flags))?;
    match state(&db)?.as_deref() {
        Some("ready") => Ok(Some(db)),
        _ => Err("the legacy import was not verified, run it again or use a new directory".into()),
    }
}

/// Call under `hub.lock` before serving. A directory without an import passes.
pub fn check(data: &Path) -> Res<()> {
    ready(data).map(drop)
}

/// Profiles, concurrency and the other imported settings. Withheld secrets are only named.
pub fn settings(data: &Path) -> Res<Option<Value>> {
    ready(data)?.map(|db| meta(&db, "settings")).transpose()
}

/// Session summaries, newest first.
pub fn list(data: &Path, offset: usize, limit: usize) -> Res<Vec<Value>> {
    let Some(db) = ready(data)? else {
        return Ok(vec![]);
    };
    let sql = "SELECT summary FROM sessions ORDER BY ended DESC,legacy_id LIMIT ? OFFSET ?";
    let mut stmt = io(FILE, db.prepare(sql))?;
    let page = params![limit.clamp(1, 200) as i64, offset.min(1 << 40) as i64];
    let rows = io(FILE, stmt.query_map(page, |r| r.get::<_, String>(0)))?;
    rows.map(|raw| io(FILE, serde_json::from_str(&io(FILE, raw)?)))
        .collect()
}

/// One archived session with everything that was recorded for it.
pub fn detail(data: &Path, sid: &str) -> Res<Option<Value>> {
    let (Some(db), Some(id)) = (ready(data)?, sid.strip_prefix(PREFIX)) else {
        return Ok(None);
    };
    let sql = "SELECT summary,image,terminal FROM sessions WHERE legacy_id=?";
    let row = db.query_row(sql, [id], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, Option<Vec<u8>>>(2)?,
        ))
    });
    let Some((summary, image, terminal)) = io(FILE, row.optional())? else {
        return Ok(None);
    };
    let object = |raw: &str| io::<Object, _>(FILE, serde_json::from_str(raw));
    let mut out = object(&image)?;
    out.extend(object(&summary)?);
    // Old rows have only the plain column, newer ones the full compressed text.
    let plain = out.remove("scrollback_text").unwrap_or_default();
    let terminal = terminal.map(|blob| inflate(&blob).map(Value::String));
    out.insert("terminal_text".into(), terminal.unwrap_or(Ok(plain))?);
    let mut records: Object = TABLES
        .iter()
        .map(|t| (t.name.into(), json!([])))
        .chain([("deliveries".into(), json!([]))])
        .collect();
    let sql = "SELECT kind,image FROM records WHERE legacy_id=? ORDER BY seq";
    let mut stmt = io(FILE, db.prepare(sql))?;
    let mut rows = io(FILE, stmt.query([id]))?;
    while let Some(row) = io(FILE, rows.next())? {
        let (kind, raw): (String, String) = (io(FILE, row.get(0))?, io(FILE, row.get(1))?);
        let record = view(object(&raw)?);
        if let Some(Value::Array(all)) = records.get_mut(&kind) {
            all.push(record);
        }
    }
    let source = meta(&db, "report")?["source_instance"].clone();
    // The same event shape as a current archive, without the binding it never had.
    let events = records.remove("worker_events").unwrap_or_default();
    let events = events.as_array().into_iter().flatten().map(|e| {
        json!({"source_instance":source,"object_id":sid,"seq":e["seq"],"kind":e["type"],
            "at_ms":source::millis(&e["timestamp"]),"payload":e})
    });
    out.insert("events".into(), events.collect());
    out.insert("source_instance".into(), source);
    out.insert("records".into(), Value::Object(records));
    Ok(Some(Value::Object(out)))
}

/// JSON columns were stored verbatim. Text that never parsed stays text.
fn view(record: Object) -> Value {
    let parsed = record.into_iter().map(|(name, value)| {
        let short = name.strip_suffix("_json");
        let json =
            short.is_some() || matches!(name.as_str(), "event" | "body" | "scopes" | "result");
        match value.as_str().filter(|_| json).map(serde_json::from_str) {
            Some(Ok(decoded)) => (short.unwrap_or(&name).to_owned(), decoded),
            _ => (name, value),
        }
    });
    Value::Object(parsed.collect())
}

/// The old Hub stored at most 512 KiB of terminal text.
fn inflate(blob: &[u8]) -> Res<String> {
    const LIMIT: u64 = 8 << 20;
    let mut raw = vec![];
    let mut stream = flate2::read::ZlibDecoder::new(blob).take(LIMIT + 1);
    io("damaged terminal history", stream.read_to_end(&mut raw))?;
    if raw.len() as u64 > LIMIT {
        return Err("damaged terminal history: too long".into());
    }
    Ok(String::from_utf8_lossy(&raw).into_owned())
}
