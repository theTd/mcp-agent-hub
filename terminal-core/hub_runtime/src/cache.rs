//! A single bounded worker per cache. Readers only copy shared values.
use std::{
    collections::HashMap,
    sync::{
        mpsc::{sync_channel, SyncSender},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};
struct Entry<T> {
    value: Arc<T>,
    at: Option<Instant>,
    busy: bool,
}
pub struct Cache<T> {
    entries: Arc<Mutex<HashMap<String, Entry<T>>>>,
    queue: SyncSender<String>,
}
impl<T: Default + Send + Sync + 'static> Cache<T> {
    pub fn new(scan: fn(&str) -> T) -> Self {
        let (queue, jobs) = sync_channel::<String>(128);
        let entries = Arc::new(Mutex::new(HashMap::<String, Entry<T>>::new()));
        let worker = entries.clone();
        std::thread::spawn(move || {
            for key in jobs {
                let value = Arc::new(scan(&key));
                if let Some(entry) = worker.lock().unwrap().get_mut(&key) {
                    entry.value = value;
                    entry.at = Some(Instant::now());
                    entry.busy = false;
                }
            }
        });
        Self { entries, queue }
    }
    pub fn get(&self, key: &str, ttl: Duration) -> (Arc<T>, bool) {
        let mut entries = self.entries.lock().unwrap();
        if entries.len() >= 512 && !entries.contains_key(key) {
            if let Some(k) = entries
                .iter()
                .filter(|(_, v)| !v.busy)
                .min_by_key(|(_, v)| v.at)
                .map(|(k, _)| k.clone())
            {
                entries.remove(&k);
            }
        }
        let e = entries.entry(key.into()).or_insert_with(|| Entry {
            value: Arc::default(),
            at: None,
            busy: false,
        });
        if !e.busy && e.at.is_none_or(|t| t.elapsed() >= ttl) {
            e.busy = self.queue.try_send(key.into()).is_ok();
        }
        (e.value.clone(), e.busy)
    }
}
