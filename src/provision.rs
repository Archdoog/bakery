//! SSH into a guest and run the appropriate provision script.

use std::io;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitStatus};
use std::thread::sleep;
use std::time::{Duration, Instant};

use thiserror::Error;

/// Common SSH options: no host-key prompts, short connect timeout, and force
/// password auth so sshd doesn't count agent keys against MaxAuthTries.
const SSH_OPTS: &[&str] = &[
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "LogLevel=ERROR",
    "-o",
    "ConnectTimeout=15",
    "-o",
    "PubkeyAuthentication=no",
    "-o",
    "PreferredAuthentications=password",
    "-o",
    "IdentitiesOnly=yes",
];

#[derive(Debug, Error)]
pub enum ProvisionError {
    #[error("provision script missing: {0}")]
    ScriptMissing(PathBuf),
    #[error("spawning {cmd}")]
    Spawn {
        cmd: String,
        #[source]
        source: io::Error,
    },
    #[error("ssh to {host} exited {status}")]
    SshFailed { host: String, status: ExitStatus },
    #[error("scp {src} -> {dest} exited {status}")]
    ScpFailed {
        src: PathBuf,
        dest: String,
        status: ExitStatus,
    },
    #[error("Cannot create diagnostic archive {path}")]
    ArchiveFile {
        path: PathBuf,
        #[source]
        source: io::Error,
    },
    #[error("Diagnostic collection from {host} exceeded its time limit.")]
    ArchiveTimeout { host: String },
    #[error("SSH to {host} never came up after {after_s}s")]
    Timeout { host: String, after_s: u64 },
}

pub type Result<T> = std::result::Result<T, ProvisionError>;

/// Returns an `ssh` or `scp` command, named by `program`, that logs in with
/// `password`. The working directory must be the repo root.
pub(crate) fn guest_command(program: &str, password: &str) -> Command {
    // On a macOS 27 host, sshpass fails about 1 login in 4: ssh logs "can't open
    // /dev/tty", sends empty passwords, and sshd answers "Permission denied".
    let askpass = std::env::current_dir()
        .unwrap_or_default()
        .join("scripts/bake/guest-askpass.sh");
    let mut cmd = Command::new(program);
    cmd.env("SSH_ASKPASS", askpass)
        .env("SSH_ASKPASS_REQUIRE", "force")
        .env("BAKE_GUEST_PASS", password)
        .args(SSH_OPTS);
    cmd
}

/// Poll SSH until the guest *reliably* accepts authenticated connections.
/// `tart ip` returns as soon as DHCP hands out the address — well before sshd
/// is up, and on a cold macOS clone well before `opendirectory` can actually
/// authenticate the guest password.
///
/// Two hazards shape the loop:
///   - While the guest is half-up, password auth fails. OpenSSH 9.8+ (shipped
///     in current macOS) enables `PerSourcePenalties`, so each failed attempt
///     jails *this host's* IP for an escalating interval — and tight retries
///     dig the hole deeper, which is what makes the subsequent `scp` fail with
///     "Permission denied" even once the guest is ready. So we back OFF after a
///     failure to let any penalty decay, rather than hammering every 2s. (The
///     golden also bakes `PerSourcePenalties no`, but this keeps already-baked
///     goldens provisionable.)
///   - sshd can accept one probe and then flap as auth subsystems settle, so a
///     single success doesn't mean provisionable. We require `READY_STREAK`
///     consecutive successes before returning Ok.
pub fn wait_for_ssh(host: &str, user: &str, password: &str, timeout_s: u64) -> Result<()> {
    // Consecutive OK probes required before we trust the guest for scp.
    const READY_STREAK: u32 = 3;
    // Gap between probes while building a streak (guest already looks healthy).
    const OK_GAP: Duration = Duration::from_secs(3);
    // Backoff after a failed probe: start here, double up to the cap. Slow
    // retries keep us from re-arming PerSourcePenalties on the host IP.
    const FAIL_BACKOFF_START_S: u64 = 8;
    const FAIL_BACKOFF_MAX_S: u64 = 30;

    let deadline = Instant::now() + Duration::from_secs(timeout_s);
    let mut streak = 0u32;
    let mut fail_backoff = FAIL_BACKOFF_START_S;
    while Instant::now() < deadline {
        let ok = guest_command("ssh", password)
            .arg(format!("{user}@{host}"))
            .arg("true")
            .status()
            .is_ok_and(|s| s.success());
        if ok {
            streak += 1;
            if streak >= READY_STREAK {
                return Ok(());
            }
            // Recovered — reset the penalty backoff for any future stumble.
            fail_backoff = FAIL_BACKOFF_START_S;
            sleep(OK_GAP);
        } else {
            streak = 0;
            sleep(Duration::from_secs(fail_backoff));
            fail_backoff = (fail_backoff * 2).min(FAIL_BACKOFF_MAX_S);
        }
    }
    Err(ProvisionError::Timeout {
        host: host.into(),
        after_s: timeout_s,
    })
}

pub struct ProvisionArgs<'a> {
    pub kind: &'a str,
    pub host: &'a str,
    pub user: &'a str,
    pub password: &'a str,
    pub org: &'a str,
    pub token: &'a str,
    pub name: &'a str,
    pub labels: &'a [String],
    pub ephemeral: bool,
    pub runner_version: &'a str,
    pub metadata: &'a str,
    pub scripts_dir: &'a Path,
}

pub fn provision(args: ProvisionArgs<'_>) -> Result<()> {
    let script = args.scripts_dir.join(format!("provision-{}.sh", args.kind));
    if !script.exists() {
        return Err(ProvisionError::ScriptMissing(script));
    }

    // Cold macOS clones can flap auth for several minutes; the backoff in
    // wait_for_ssh needs headroom beyond the old 180s to ride that out.
    wait_for_ssh(args.host, args.user, args.password, 300)?;

    let remote_path = format!("/tmp/provision-{}.sh", args.kind);
    scp(
        args.password,
        &script,
        &format!("{}@{}:{}", args.user, args.host, remote_path),
    )?;

    let readiness = args.scripts_dir.join("guest-readiness.py");
    scp(
        args.password,
        &readiness,
        &format!("{}@{}:/tmp/bakery-readiness.py", args.user, args.host),
    )?;

    let labels_csv = args.labels.join(",");
    let remote_cmd = format!(
        "chmod +x {remote} && BAKERY_RUNNER_METADATA={metadata} {remote} {org} {token} {name} {labels} {ver} {ephemeral}",
        remote = remote_path,
        metadata = shell_quote(args.metadata),
        org = shell_quote(args.org),
        token = shell_quote(args.token),
        name = shell_quote(args.name),
        labels = shell_quote(&labels_csv),
        ver = shell_quote(args.runner_version),
        ephemeral = args.ephemeral,
    );
    ssh_run(
        args.password,
        &format!("{}@{}", args.user, args.host),
        &remote_cmd,
    )
}

/// Ask the in-guest runner to de-register itself. Best-effort.
///
/// Order matters: the runner is installed as a launchd service via
/// `svc.sh install` during `bakery up`, and `config.sh remove` refuses
/// to run while that service still exists ("Uninstall service first").
/// Each step is `|| true` because de-registration is best-effort — a
/// subsequent `bakery up` still handles stale registrations via
/// `config.sh --replace`.
pub fn remove(host: &str, user: &str, password: &str, token: &str) -> Result<()> {
    let cmd = format!(
        "cd ~/actions-runner 2>/dev/null && \
         sudo ./svc.sh stop 2>/dev/null || true; \
         sudo ./svc.sh uninstall 2>/dev/null || true; \
         pkill -f Runner.Listener || true; \
         ./config.sh remove --token {} || true",
        shell_quote(token)
    );
    let _ = guest_command("ssh", password)
        .arg(format!("{user}@{host}"))
        .arg(&cmd)
        .status();
    Ok(())
}

fn ssh_run(password: &str, dest: &str, cmd: &str) -> Result<()> {
    let status = guest_command("ssh", password)
        .arg(dest)
        .arg(cmd)
        .status()
        .map_err(|source| ProvisionError::Spawn {
            cmd: "ssh".into(),
            source,
        })?;
    if !status.success() {
        return Err(ProvisionError::SshFailed {
            host: dest.into(),
            status,
        });
    }
    Ok(())
}

fn wait_for_archive(
    child: &mut std::process::Child,
    host: &str,
    timeout: Duration,
) -> Result<ExitStatus> {
    let deadline = Instant::now() + timeout;
    loop {
        if let Some(status) = child.try_wait().map_err(|source| ProvisionError::Spawn {
            cmd: "ssh".into(),
            source,
        })? {
            return Ok(status);
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            return Err(ProvisionError::ArchiveTimeout { host: host.into() });
        }
        sleep(Duration::from_millis(100));
    }
}

fn scp(password: &str, src: &Path, dest: &str) -> Result<()> {
    let status = guest_command("scp", password)
        .arg(src)
        .arg(dest)
        .status()
        .map_err(|source| ProvisionError::Spawn {
            cmd: "scp".into(),
            source,
        })?;
    if !status.success() {
        return Err(ProvisionError::ScpFailed {
            src: src.to_path_buf(),
            dest: dest.into(),
            status,
        });
    }
    Ok(())
}

/// POSIX shell single-quote: wrap in `'…'` and escape embedded single
/// quotes. Matches the semantics of Python's `shlex.quote`.
fn shell_quote(s: &str) -> String {
    if !s.is_empty() && s.bytes().all(is_shell_safe) {
        return s.to_string();
    }
    let mut out = String::with_capacity(s.len() + 2);
    out.push('\'');
    for ch in s.chars() {
        if ch == '\'' {
            out.push_str("'\"'\"'");
        } else {
            out.push(ch);
        }
    }
    out.push('\'');
    out
}

fn is_shell_safe(b: u8) -> bool {
    matches!(
        b,
        b'a'..=b'z' | b'A'..=b'Z' | b'0'..=b'9'
            | b'@' | b'%' | b'+' | b'=' | b':' | b',' | b'.' | b'/' | b'-' | b'_'
    )
}

/// Copy diagnostics from `host` to `destination` with the guest `user` and `password`.
///
/// # Errors
/// Returns an error if collection exceeds 30 seconds, SSH fails, or a local file operation fails.
pub fn archive_logs(host: &str, user: &str, password: &str, destination: &Path) -> Result<()> {
    let archive_error = |source| ProvisionError::ArchiveFile {
        path: destination.to_path_buf(),
        source,
    };
    let temp = tempfile::NamedTempFile::new_in(destination.parent().unwrap_or(Path::new(".")))
        .map_err(archive_error)?;
    let mut child = guest_command("ssh", password)
        .arg(format!("{user}@{host}"))
        .arg(ARCHIVE_LOGS_COMMAND)
        .stdout(temp.as_file().try_clone().map_err(archive_error)?)
        .spawn()
        .map_err(|source| ProvisionError::Spawn {
            cmd: "ssh".into(),
            source,
        })?;
    let status = wait_for_archive(&mut child, host, Duration::from_secs(30))?;
    if !status.success() {
        return Err(ProvisionError::SshFailed {
            host: host.into(),
            status,
        });
    }
    temp.persist(destination)
        .map_err(|error| archive_error(error.error))?;
    Ok(())
}

const ARCHIVE_LOGS_COMMAND: &str = r#"set --; for diagnostic_dir in actions-runner/_diag bakery-diagnostics; do if [ -d "$HOME/$diagnostic_dir" ]; then set -- "$@" "$diagnostic_dir"; fi; done; tar -czf - -C "$HOME" -T /dev/null "$@""#;

#[cfg(test)]
mod diagnostic_tests {
    #[test]
    fn stalled_collection_is_terminated_and_success_is_preserved() {
        use super::*;
        let mut child = Command::new("sh")
            .args(["-c", "exec sleep 60"])
            .spawn()
            .unwrap();
        assert!(matches!(
            wait_for_archive(&mut child, "test", Duration::from_millis(1)),
            Err(ProvisionError::ArchiveTimeout { .. })
        ));
        assert!(child.try_wait().unwrap().is_some());
        let mut child = Command::new("sh").args(["-c", "exit 0"]).spawn().unwrap();
        assert!(wait_for_archive(&mut child, "test", Duration::from_secs(2))
            .unwrap()
            .success());
    }
    use super::ARCHIVE_LOGS_COMMAND;
    use std::{fs, process::Command};

    #[test]
    fn archives_startup_logs_without_runner_registration() {
        let home = tempfile::tempdir().unwrap();
        fs::create_dir(home.path().join("bakery-diagnostics")).unwrap();
        fs::write(
            home.path().join("bakery-diagnostics/startup.log"),
            "overload",
        )
        .unwrap();
        let archive = home.path().join("logs.tgz");
        let file = fs::File::create(&archive).unwrap();
        assert!(Command::new("sh")
            .args(["-c", ARCHIVE_LOGS_COMMAND])
            .env("HOME", home.path())
            .stdout(file)
            .status()
            .unwrap()
            .success());
        let listing = Command::new("tar")
            .arg("-tzf")
            .arg(archive)
            .output()
            .unwrap();
        assert!(listing.status.success());
        assert!(String::from_utf8(listing.stdout)
            .unwrap()
            .contains("bakery-diagnostics/startup.log"));
    }

    #[test]
    fn missing_diagnostic_directories_do_not_block_replacement() {
        let home = tempfile::tempdir().unwrap();
        let output = Command::new("sh")
            .args(["-c", ARCHIVE_LOGS_COMMAND])
            .env("HOME", home.path())
            .output()
            .unwrap();
        assert!(output.status.success());
        assert!(!output.stdout.is_empty());
    }
}
