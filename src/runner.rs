//! Runner provisioning and replacement.

use crate::{
    github,
    models::{FleetConfig, RunnerGroup},
    paths::{logs_dir, scripts_dir},
    provision,
    state::{state_file, state_read, state_write, StateFile},
    tart,
};
use anyhow::{bail, ensure, Result};
use chrono::Utc;
use std::{
    fs,
    thread::sleep,
    time::{Duration, Instant},
};

pub(crate) const GUEST_USER: &str = "admin";
pub(crate) const GUEST_PASS: &str = "admin";
const HEALTHCHECK_TIMEOUT_S: u64 = 90;

#[derive(Debug, PartialEq, Eq)]
enum EphemeralAction {
    Keep,
    Replace,
}

fn ephemeral_action(
    runner: Option<&github::Runner>,
    stored: Option<bool>,
) -> Result<EphemeralAction> {
    match (runner, stored) {
        (None, _) => Ok(EphemeralAction::Replace),
        (Some(_), Some(true)) => Ok(EphemeralAction::Keep),
        (Some(_), _) => bail!("An existing runner does not have tracked ephemeral mode. Recycle it when idle before you enable ephemeral mode."),
    }
}

/// Start or reconcile runner `name` from group `g` in `cfg`, with GitHub credentials `pat`.
///
/// # Errors
/// Returns an error if registration, VM operations, provisioning, or state access fails.
pub(crate) fn bring_up(cfg: &FleetConfig, g: &RunnerGroup, name: &str, pat: &str) -> Result<()> {
    println!("[{name}] bringing up...");

    if g.ephemeral {
        let existing = github::find_runner(&cfg.github.org, pat, name)?;
        let stored = state_read(name)?;
        match ephemeral_action(existing.as_ref(), stored.as_ref().map(|s| s.ephemeral))? {
            EphemeralAction::Keep => {
                if let Some(mut stored) = stored.filter(|s| s.pause_reason.is_some()) {
                    stored.pause_reason = None;
                    state_write(name, &stored)?;
                }
                return Ok(());
            }
            EphemeralAction::Replace => {
                remove_finished_vm(name, stored)?;
            }
        }
    } else if state_read(name)?.is_some_and(|s| s.ephemeral) {
        bail!("Runner {name} uses ephemeral mode. Stop the watcher and recycle this runner before you change its mode.");
    }

    let golden_fp = tart::fingerprint(&g.image);
    reclone_if_drifted(name, &g.image, golden_fp.as_deref())?;

    if !tart::exists(name)? {
        check_disk_space(crate::host::available_disk_space()?, cfg.reserve().disk_gb)?;
        println!("[{name}] cloning from {}", g.image);
        tart::clone(&g.image, name)?;
        tart::set_resources(
            name,
            g.resources.cpu,
            g.resources.memory_gb,
            g.resources.disk_floor(),
        )?;
    }

    let pid = if tart::is_running(name)? {
        println!("[{name}] VM already running");
        state_read(name)?.map(|s| s.pid).unwrap_or(0)
    } else {
        check_disk_space(crate::host::available_disk_space()?, cfg.reserve().disk_gb)?;
        let log_path = logs_dir().join(format!("{name}.log"));
        let pid = tart::start(name, &log_path)?;
        println!("[{name}] started VM (tart pid {pid}), waiting for IP...");
        pid
    };

    let guest_ip = tart::ip(name, 120)?;
    println!("[{name}] guest IP {guest_ip}");

    // Saved state does not prove that the runner is online.
    let existing = github::find_runner(&cfg.github.org, pat, name)?;
    if matches!(&existing, Some(r) if r.status == "online") {
        println!("[{name}] runner online in GitHub; skipping provision");
        state_write(
            name,
            &build_state(g, name, pid, &guest_ip, golden_fp.as_deref()),
        )?;
        return Ok(());
    }

    if let Some(r) = existing {
        println!(
            "[{name}] pruning stale GitHub registration (id={}, status={:?})",
            r.id, r.status
        );
        if let Err(e) = github::delete_runner(&cfg.github.org, pat, r.id) {
            println!("[{name}] warn: could not prune stale registration: {e}");
        }
    }

    let runner_version = &cfg.runner_version;
    println!("[{name}] provisioning runner version {runner_version}");
    let token = github::registration_token(&cfg.github.org, pat)?;
    let metadata = serde_json::json!({
        "runner": name, "image": g.image, "golden_fingerprint": golden_fp,
        "cpu": g.resources.cpu, "memory_gb": g.resources.memory_gb,
        "simulators": cfg.goldens.get(&g.image).map(|golden| &golden.simulators),
        "golden_tools": cfg.goldens.get(&g.image).cloned().unwrap_or_default(),
        "bakery_version": env!("CARGO_PKG_VERSION"),
    })
    .to_string();
    state_write(
        name,
        &build_state(g, name, pid, &guest_ip, golden_fp.as_deref()),
    )?;
    provision::provision(provision::ProvisionArgs {
        kind: g.kind.as_str(),
        host: &guest_ip,
        user: GUEST_USER,
        password: GUEST_PASS,
        org: &cfg.github.org,
        token: &token,
        name,
        labels: &g.labels,
        ephemeral: g.ephemeral,
        runner_version,
        metadata: &metadata,
        scripts_dir: &scripts_dir(),
    })?;

    if g.ephemeral {
        println!("[{name}] ephemeral runner service started");
        return Ok(());
    }

    if !wait_for_online(&cfg.github.org, pat, name, HEALTHCHECK_TIMEOUT_S)? {
        bail!(
            "runner never reported online in GitHub within {HEALTHCHECK_TIMEOUT_S}s — \
             check the VM's ~/actions-runner/_diag/Runner_*.log"
        );
    }

    state_write(
        name,
        &build_state(g, name, pid, &guest_ip, golden_fp.as_deref()),
    )?;
    println!("[{name}] runner registered and online");
    Ok(())
}

fn check_disk_space(free: u64, minimum_gib: u32) -> Result<()> {
    let gib = 1 << 30;
    ensure!(
        free >= u64::from(minimum_gib) * gib,
        "The Tart VM volume has {} GiB free. Runner admission needs at least {minimum_gib} GiB.",
        free / gib
    );
    Ok(())
}

/// Pause tracked ephemeral runner `name` for `reason`, using `cfg` and GitHub authentication `pat`.
/// Busy runners drain without a timeout. Stopped VM disks remain until admission resumes.
///
/// # Errors
/// Returns an error if ownership, deregistration, VM stopping, or state persistence fails.
pub(crate) fn pause(cfg: &FleetConfig, name: &str, pat: &str, reason: &str) -> Result<()> {
    let Some(mut stored) = state_read(name)? else {
        ensure!(!tart::exists(name)?, "Cannot pause untracked VM {name}.");
        return Ok(());
    };
    ensure!(
        stored.ephemeral,
        "Cannot pause runner {name} without tracked ephemeral mode."
    );
    let runner = github::find_runner(&cfg.github.org, pat, name)?;
    let paused = pause_when_idle(
        runner.as_ref(),
        |id| github::delete_runner(&cfg.github.org, pat, id).map_err(Into::into),
        || {
            if tart::is_running(name)? {
                if stored.pause_reason.is_none() {
                    archive_diagnostics(name, &stored);
                }
                tart::try_stop(name)?;
            }
            if stored.pause_reason.as_deref() != Some(reason) {
                stored.pause_reason = Some(reason.into());
                state_write(name, &stored)?;
            }
            Ok(())
        },
    )?;
    if !paused {
        println!("[{name}] draining active job before pause: {reason}");
    }
    Ok(())
}

fn pause_when_idle(
    runner: Option<&github::Runner>,
    unregister: impl FnOnce(u64) -> Result<()>,
    stop: impl FnOnce() -> Result<()>,
) -> Result<bool> {
    if let Some(runner) = runner {
        if runner.busy {
            return Ok(false);
        }
        unregister(runner.id)?;
    }
    stop()?;
    Ok(true)
}

fn remove_finished_vm(name: &str, stored: Option<StateFile>) -> Result<()> {
    if tart::exists(name)? {
        if let Some(state) = stored.filter(|s| s.ephemeral && s.pause_reason.is_none()) {
            archive_diagnostics(name, &state);
        }
        tart::stop(name);
        tart::try_delete(name)?;
    }
    if state_file(name).exists() {
        fs::remove_file(state_file(name))?;
    }
    Ok(())
}

fn archive_diagnostics(name: &str, state: &StateFile) {
    let archive = logs_dir().join(format!("{name}-{}.tar.gz", Utc::now().timestamp_millis()));
    match provision::archive_logs(&state.ip, GUEST_USER, GUEST_PASS, &archive) {
        Ok(()) => println!("[{name}] diagnostics saved to {}", archive.display()),
        Err(error) => {
            eprintln!("[{name}] Cannot collect diagnostics: {error}. VM cleanup will continue.");
        }
    }
}

fn reclone_if_drifted(name: &str, image: &str, golden_fp: Option<&str>) -> Result<()> {
    if !tart::exists(name)? {
        return Ok(());
    }
    let Some(stored) = state_read(name)? else {
        return Ok(());
    };
    let (Some(golden), Some(stored_fp)) = (golden_fp, not_empty(&stored.golden_fingerprint)) else {
        return Ok(());
    };
    if stored_fp == golden {
        return Ok(());
    }
    println!(
        "[{name}] golden {image:?} drifted since clone ({stored_fp} -> {golden}); \
         destroying and re-cloning"
    );
    tart::stop(name);
    tart::delete(name);
    let _ = fs::remove_file(state_file(name));
    Ok(())
}

fn not_empty(s: &str) -> Option<&str> {
    (!s.is_empty()).then_some(s)
}

fn build_state(
    g: &RunnerGroup,
    name: &str,
    pid: u32,
    ip: &str,
    golden_fp: Option<&str>,
) -> StateFile {
    StateFile {
        name: name.into(),
        vm: name.into(),
        pid,
        ip: ip.into(),
        kind: g.kind.as_str().into(),
        image: g.image.clone(),
        group: g.name.clone(),
        labels: g.labels.clone(),
        ephemeral: g.ephemeral,
        golden_fingerprint: golden_fp.unwrap_or("").into(),
        started_at: Utc::now().to_rfc3339(),
        pause_reason: None,
    }
}

fn wait_for_online(org: &str, pat: &str, name: &str, timeout_s: u64) -> Result<bool> {
    let deadline = Instant::now() + Duration::from_secs(timeout_s);
    let mut last_status = String::from("missing");
    while Instant::now() < deadline {
        last_status = match github::find_runner(org, pat, name)? {
            Some(r) if r.status == "online" => return Ok(true),
            Some(r) => r.status,
            None => "missing".into(),
        };
        sleep(Duration::from_secs(3));
    }
    println!("[{name}] runner last seen in GitHub as: {last_status}");
    Ok(false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{os::unix::fs::PermissionsExt, process::Command};

    #[test]
    fn disk_reserve_uses_available_bytes() {
        let floor = 64 * (1 << 30);
        assert!(check_disk_space(floor - 1, 64).is_err());
        assert!(check_disk_space(floor, 64).is_ok());
        assert!(check_disk_space(0, 0).is_ok());
    }

    #[test]
    fn busy_runners_drain_without_deregistration_or_vm_stop() {
        let mut runner = runner("online");
        runner.busy = true;
        assert!(!pause_when_idle(
            Some(&runner),
            |_| panic!("A busy registration must remain."),
            || panic!("A busy VM must remain running."),
        )
        .unwrap());
    }

    #[test]
    fn idle_registration_is_removed_before_the_vm_stops() {
        let calls = std::cell::RefCell::new(Vec::new());
        assert!(pause_when_idle(
            Some(&runner("online")),
            |id| {
                assert_eq!(id, 1);
                calls.borrow_mut().push("unregister");
                Ok(())
            },
            || {
                calls.borrow_mut().push("stop");
                Ok(())
            },
        )
        .unwrap());
        assert_eq!(*calls.borrow(), ["unregister", "stop"]);
    }

    #[test]
    fn rejected_deregistration_does_not_stop_the_vm() {
        assert!(pause_when_idle(
            Some(&runner("online")),
            |_| bail!("Runner acquired a job before deletion."),
            || panic!("A rejected removal must not stop the VM."),
        )
        .is_err());
    }

    #[test]
    fn missing_registration_can_stop_and_failed_vm_stop_is_reported() {
        assert!(pause_when_idle(None, |_| panic!("No registration exists."), || Ok(())).unwrap());
        assert!(pause_when_idle(None, |_| unreachable!(), || bail!("Tart stop failed.")).is_err());
    }

    #[test]
    fn finished_vm_cleanup_survives_ssh_failure() {
        if let Ok(status) = std::env::var("BAKERY_TEST_SSH_STATUS") {
            let stored = state_read("macos-1").unwrap();
            let paused = stored.as_ref().unwrap().pause_reason.is_some();
            let delete_fails = std::env::var("BAKERY_TEST_DELETE_STATUS").unwrap() != "0";
            assert_eq!(remove_finished_vm("macos-1", stored).is_err(), delete_fails);
            assert_eq!(state_file("macos-1").exists(), delete_fails);
            let archives: Vec<_> = fs::read_dir(logs_dir()).unwrap().collect();
            assert_eq!(archives.len(), usize::from(status == "0" && !paused));
            if status == "0" && !paused {
                let archive = archives.into_iter().next().unwrap().unwrap().path();
                assert_eq!(fs::read(archive).unwrap(), b"diagnostics");
            }
            return;
        }

        for (status, delete_status, paused) in [
            ("0", "0", false),
            ("255", "0", false),
            ("255", "1", false),
            ("0", "0", true),
        ] {
            let temp = tempfile::tempdir().unwrap();
            let root = temp.path();
            let bin = root.join("bin");
            fs::create_dir(&bin).unwrap();
            fs::create_dir(root.join("logs")).unwrap();
            fs::create_dir(root.join("state")).unwrap();
            fs::write(
                root.join("state/macos-1.json"),
                serde_json::json!({
                    "name": "macos-1", "vm": "macos-1", "pid": 0,
                    "ip": "192.0.2.1", "kind": "macos", "image": "macos",
                    "group": "macos", "labels": [], "ephemeral": true,
                    "pause_reason": paused.then_some("battery power"),
                    "started_at": "2026-12-02T06:48:28Z"
                })
                .to_string(),
            )
            .unwrap();
            let script = r#"#!/bin/sh
name="${0##*/}"
printf '%s %s\n' "$name" "$*" >> calls
case "$name" in
    ssh)
        printf diagnostics
        for archive in logs/*.tar.gz; do
            [ -e "$archive" ] && exit 99
        done
        exit "$BAKERY_TEST_SSH_STATUS" ;;
    tart)
        if [ "$1" = list ]; then
            printf '[{"Name":"macos-1","Source":"local","State":"running"}]'
        fi
        if [ "$1" = delete ]; then exit "$BAKERY_TEST_DELETE_STATUS"; fi ;;
esac
"#;
            for name in ["tart", "ssh"] {
                let path = bin.join(name);
                fs::write(&path, script).unwrap();
                fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
            }
            let path = std::env::join_paths(
                std::iter::once(bin)
                    .chain(std::env::split_paths(&std::env::var_os("PATH").unwrap())),
            )
            .unwrap();
            let result = Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "runner::tests::finished_vm_cleanup_survives_ssh_failure",
                    "--nocapture",
                ])
                .current_dir(root)
                .env("PATH", path)
                .env("BAKERY_TEST_SSH_STATUS", status)
                .env("BAKERY_TEST_DELETE_STATUS", delete_status)
                .output()
                .unwrap();
            assert!(
                result.status.success(),
                "{}{}",
                String::from_utf8_lossy(&result.stdout),
                String::from_utf8_lossy(&result.stderr)
            );
            let calls = fs::read_to_string(root.join("calls")).unwrap();
            assert_eq!(calls.contains("admin@192.0.2.1"), !paused);
            assert!(calls.contains("tart stop macos-1"));
            assert!(calls.contains("tart delete macos-1"));
            if status != "0" {
                assert!(
                    String::from_utf8_lossy(&result.stderr).contains("VM cleanup will continue.")
                );
            }
        }
    }

    fn runner(status: &str) -> github::Runner {
        github::Runner {
            id: 1,
            name: "ubuntu-1".into(),
            status: status.into(),
            busy: false,
        }
    }

    #[test]
    fn registered_ephemeral_runners_are_never_replaced() {
        for status in ["online", "offline", "unknown"] {
            assert_eq!(
                ephemeral_action(Some(&runner(status)), Some(true)).unwrap(),
                EphemeralAction::Keep
            );
        }
    }

    #[test]
    fn missing_registrations_require_a_fresh_vm() {
        for stored in [None, Some(false), Some(true)] {
            assert_eq!(
                ephemeral_action(None, stored).unwrap(),
                EphemeralAction::Replace
            );
        }
    }

    #[test]
    fn existing_persistent_or_untracked_runners_require_manual_conversion() {
        for stored in [None, Some(false)] {
            for status in ["online", "offline"] {
                assert!(ephemeral_action(Some(&runner(status)), stored).is_err());
            }
        }
    }
}
