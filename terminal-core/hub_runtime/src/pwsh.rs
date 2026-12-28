//! A shell for the owner of the Hub. It has no turns and no approvals, so it is
//! never offered to a client. Its exit code is its result.
use crate::{
    contract::Binding,
    engines::{environment, strings, Adapter, Features},
};
use conpty_session::SpawnRequest;
use serde_json::{json, Value};
use std::{fs, io, path::Path, time::Duration};

pub const FEATURES: Features = Features {
    follow_up: true,
    resume: false,
    interrupt: true,
    interactive: true,
    reserved: &[
        "-command",
        "-c",
        "-encodedcommand",
        "-file",
        "-f",
        "-noexit",
    ],
};
pub fn create() -> Box<dyn Adapter> {
    Box::new(Pwsh)
}

struct Pwsh;
impl Adapter for Pwsh {
    fn launch(
        &mut self,
        profile: &Value,
        spawn: &Value,
        runs: &Path,
        b: &Binding,
    ) -> io::Result<SpawnRequest> {
        let root = runs.join(&b.session_instance);
        fs::create_dir(&root)?;
        let field = |v: &Value, name: &str| v[name].as_str().unwrap_or_default().to_owned();
        let mut argv = vec![field(profile, "executable"), "-NoLogo".into()];
        argv.extend(strings(&profile["args"]).map(String::from));
        let task = field(spawn, "task");
        if !task.trim().is_empty() {
            argv.extend(["-NoExit".into(), "-Command".into(), task]);
        }
        let mut env = environment(profile, &root)?;
        env.insert("POWERSHELL_TELEMETRY_OPTOUT".into(), "1".into());
        env.insert("POWERSHELL_UPDATECHECK".into(), "Off".into());
        Ok(SpawnRequest {
            session_id: b.session_instance.clone(),
            argv,
            cwd: Some(field(spawn, "cwd")),
            env,
            cols: 120,
            rows: 36,
            flags: Default::default(),
            seed_history: None,
            ws_prefix: None,
        })
    }
    fn observe(&mut self, _: &Binding, _: u32, _: &str) -> io::Result<Value> {
        Ok(json!({}))
    }
    fn respond(&mut self, _: &Binding, _: &Value, _: &str, _: &str) -> io::Result<Vec<u8>> {
        Err(io::ErrorKind::Unsupported.into())
    }
    fn follow_up(&mut self, _: &Binding, text: &str) -> io::Result<Vec<u8>> {
        Ok(format!("{text}\r").into_bytes())
    }
    fn extra(&mut self, _: &Binding, command: &Value) -> io::Result<Value> {
        match command["action"].as_str() {
            Some("interrupt") => Ok(json!({"input":"\x03"})),
            _ => Err(io::ErrorKind::Unsupported.into()),
        }
    }
    fn poll(&self) -> Option<Duration> {
        None
    }
    fn watches_screen(&self) -> bool {
        false
    }
}

#[cfg(test)]
mod tests {
    //! The acceptance check uses ConPTY, including real child processes. No profile or network.
    use conpty_session::{job_tree, Core, CoreOptions, SpawnRequest};
    use std::{
        env,
        sync::mpsc,
        time::{Duration, Instant},
    };

    #[test]
    #[ignore = "requires Windows PowerShell 7 and an isolated TEMP directory"]
    fn terminal_round_trip() {
        let (tx, rx) = mpsc::sync_channel(1);
        let core = Core::new(
            Box::new(move || !matches!(tx.try_send(()), Err(mpsc::TrySendError::Disconnected(_)))),
            Box::new(|_| {}),
            CoreOptions::default(),
        )
        .unwrap();
        struct Cleanup(std::sync::Arc<Core>, std::path::PathBuf);
        impl Drop for Cleanup {
            fn drop(&mut self) {
                // A failed readiness assertion can leave the child waiting on input.
                let _ = self.0.kill_all(Duration::from_secs(2));
                self.0.shutdown();
                // PowerShell 7 may write a startup cache even with -NoProfile.
                let cache = self.1.join("AppData/Local/Microsoft/PowerShell");
                let _ = std::fs::remove_file(cache.join("StartupProfileData-Interactive"));
                for dir in cache.ancestors().take_while(|p| p.starts_with(&self.1)) {
                    let _ = std::fs::remove_dir(dir);
                }
            }
        }
        let home = env::temp_dir().join(format!("pwsh-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir(&home).unwrap();
        let cleanup = Cleanup(core.clone(), home.clone());
        let dir = home.to_str().unwrap();
        let exe = std::path::PathBuf::from(env::var_os("ProgramFiles").unwrap())
            .join("PowerShell/7/pwsh.exe");
        let sys = env::var("SystemRoot").unwrap();
        let spawn = |id: &str| {
            core.spawn(SpawnRequest {
                session_id: id.into(),
                argv: vec![
                    exe.to_str().unwrap().into(),
                    "-NoLogo".into(),
                    "-NoProfile".into(),
                    "-NoExit".into(),
                    "-Command".into(),
                    "Remove-Module PSReadLine -ErrorAction SilentlyContinue; 'READY'".into(),
                ],
                cwd: Some(dir.into()),
                env: [
                    ("SystemRoot", sys.as_str()),
                    ("WINDIR", &sys),
                    ("TEMP", dir),
                    ("TMP", dir),
                    ("APPDATA", dir),
                    ("LOCALAPPDATA", dir),
                    ("USERPROFILE", dir),
                    ("HOME", dir),
                    ("POWERSHELL_TELEMETRY_OPTOUT", "1"),
                    ("POWERSHELL_UPDATECHECK", "Off"),
                ]
                .into_iter()
                .map(|(k, v)| (k.to_owned(), v.to_owned()))
                .collect(),
                cols: 120,
                rows: 36,
                flags: core.default_flags(),
                seed_history: None,
                ws_prefix: None,
            })
            .unwrap()
            .pid
        };
        let timeout = Duration::from_secs(10);
        let until = |step: &str, mut f: Box<dyn FnMut() -> bool + '_>| {
            let end = Instant::now() + timeout;
            while !f() {
                assert!(Instant::now() < end, "terminal evidence timeout: {step}");
                let _ = rx.recv_timeout(Duration::from_millis(100));
            }
        };
        let pid = spawn("echo");
        let send = |id: &str, text: &str| {
            assert_eq!(
                core.write(id, text.as_bytes(), timeout).unwrap(),
                text.len()
            )
        };
        until(
            "echo startup",
            Box::new(|| {
                core.screen("echo", 36, timeout)
                    .unwrap()
                    .text
                    .contains("READY")
            }),
        );
        send("echo", "'HUB_' + (6 * 7)\r");
        until(
            "echo output",
            Box::new(|| {
                core.screen("echo", 36, timeout)
                    .unwrap()
                    .text
                    .contains("HUB_42")
            }),
        );
        assert_eq!(core.resize("echo", 132, 40, timeout).unwrap(), (132, 40));
        send("echo", "exit 17\r");
        until(
            "echo exit code",
            Box::new(|| {
                core.drain()
                    .iter()
                    .any(|r| r.pid == pid && !r.alive && r.exit_code == Some(17))
            }),
        );
        assert!(core.retire("echo").unwrap());
        let root = spawn("tree");
        until(
            "tree startup",
            Box::new(|| {
                core.screen("tree", 36, timeout)
                    .unwrap()
                    .text
                    .contains("READY")
            }),
        );
        // Use a console client that blocks on input. Wait for its prompt before
        // teardown so process creation alone cannot satisfy the attachment check.
        send(
            "tree",
            r#"$p=[Diagnostics.ProcessStartInfo]::new("$env:WINDIR\System32\cmd.exe",'/d /k prompt ATTACHED$G'); $p.UseShellExecute=$false; $c=[Diagnostics.Process]::Start($p); $c.WaitForExit()"#,
        );
        send("tree", "\r");
        let mut child = None;
        until(
            "child attached",
            Box::new(|| {
                let screen = core.screen("tree", 36, timeout).unwrap().text;
                if !screen.contains("ATTACHED>") {
                    return false;
                }
                child = job_tree::children_of(root)
                    .into_iter()
                    .find(|pid| job_tree::process_alive(*pid));
                child.is_some()
            }),
        );
        core.kill("tree", Duration::from_secs(3)).unwrap();
        until(
            "tree exited",
            Box::new(|| !job_tree::process_alive(root) && !job_tree::process_alive(child.unwrap())),
        );
        until(
            "death record",
            Box::new(|| core.drain().iter().any(|r| r.pid == root && !r.alive)),
        );
        assert!(core.retire("tree").unwrap());
        drop(cleanup);
        assert!(!home.exists(), "PowerShell test left files in {home:?}");
    }
}
