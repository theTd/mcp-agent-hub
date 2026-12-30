//! Single-owner Hub runtime for the Windows terminal workspace.
mod api;
mod cache;
mod caller;
mod config;
pub mod contract;
mod critic;
mod discovery;
// The desktop app compiles the same file and uses its other half.
#[allow(dead_code)]
mod desktop;
pub mod engines;
pub mod import;
mod insights;
mod omp;
mod policy;
mod pwsh;
mod routing;
mod runtime;
mod store;
mod watch;
pub use api::serve;

/// Only the local CLI calls this. No runtime or HTTP command invokes login.
pub fn account(args: &[String]) -> std::result::Result<(), String> {
    config::accounts::login(args, engines::retire_account_daemon)
}
/// The approval policy as a pure function, for a replay of recorded requests.
/// It reads no file, calls no model and stores nothing.
pub mod replay {
    pub use crate::policy::{evaluate, replay_recorded};
}
