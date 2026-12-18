use std::{fs, os::unix::fs::PermissionsExt, process::Command};

fn run(host: &str, power: &str, paused: bool, admit: Option<&str>) -> std::process::Output {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    fs::create_dir(root.join("bin")).unwrap();
    fs::write(
        root.join("runners.yaml"),
        format!("github: {{org: test}}\nrunners: []\nhost:\n{host}\n"),
    )
    .unwrap();
    if let Some(kind) = admit {
        fs::write(root.join("runners.yaml"), format!("github: {{org: test}}\nrunners:\n  - name: macos\n    kind: {kind}\n    image: macos\n    count: 1\n    resources: {{cpu: 1, memory_gb: 1}}\n    labels: []\nhost:\n{host}\n")).unwrap();
    }
    for (name, script) in [
        ("sysctl", "#!/bin/sh\ncase \"$2\" in hw.ncpu) echo 8;; hw.memsize) echo 34359738368;; esac\n"),
        ("pmset", "#!/bin/sh\nif [ \"$BAKERY_TEST_POWER\" = error ]; then exit 1; fi\nprintf \"Now drawing from '%s Power'\\n\" \"$BAKERY_TEST_POWER\"\n"),
        ("tart", "#!/bin/sh\nprintf '[{\"Name\":\"macos-1\",\"Source\":\"local\",\"State\":\"stopped\"}]'\n"),
    ] {
        let path = root.join("bin").join(name);
        fs::write(&path, script).unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
    }
    if paused {
        fs::create_dir(root.join("state")).unwrap();
        fs::write(
            root.join("state/macos-1.json"),
            serde_json::json!({
                "name":"macos-1", "vm":"macos-1", "pid":0, "ip":"", "kind":"macos",
                "image":"macos", "group":"macos", "labels":[], "ephemeral":true,
                "started_at":"2026-12-18T00:00:00Z", "pause_reason":"battery power"
            })
            .to_string(),
        )
        .unwrap();
    }
    let path = std::env::join_paths(
        std::iter::once(root.join("bin"))
            .chain(std::env::split_paths(&std::env::var_os("PATH").unwrap())),
    )
    .unwrap();
    Command::new(env!("CARGO_BIN_EXE_bakery"))
        .arg(if admit.is_some() { "up" } else { "status" })
        .current_dir(root)
        .env("PATH", path)
        .env("TART_HOME", "absent-tart-home")
        .env("GH_PAT", "test-token")
        .env("BAKERY_TEST_POWER", power)
        .output()
        .unwrap()
}

fn status(host: &str, power: &str, paused: bool) -> std::process::Output {
    run(host, power, paused, None)
}

#[test]
fn low_disk_space_blocks_existing_stopped_vms_before_starting_or_registering() {
    for kind in ["macos", "linux"] {
        let output = run(
            "  reserve: {cpu: 0, memory_gb: 0, disk_gb: 4294967295}",
            "AC",
            false,
            Some(kind),
        );
        assert!(!output.status.success());
        let error = String::from_utf8(output.stderr).unwrap();
        assert!(error.contains("Runner admission needs at least"), "{error}");
    }
}

#[test]
fn battery_pause_is_visible_without_github_access_and_ac_clears_the_host_reason() {
    let host = "  reserve: {disk_gb: 0}";
    let battery = status(host, "Battery", true);
    assert!(battery.status.success());
    let text = String::from_utf8(battery.stdout).unwrap();
    assert!(text.contains("Host policy paused runner admission: battery power"));
    assert!(text.contains("running=no pause=battery power"));
    let ac = status(host, "AC", false);
    assert!(ac.status.success());
    assert!(!String::from_utf8(ac.stdout).unwrap().contains("paused"));
}

#[test]
fn disk_pause_does_not_depend_on_a_working_power_probe() {
    let output = status("  reserve: {disk_gb: 4294967295}", "error", false);
    assert!(output.status.success());
    assert!(String::from_utf8(output.stdout)
        .unwrap()
        .contains("low disk space"));
}

#[test]
fn power_probe_failure_is_reported_and_an_explicit_opt_out_skips_the_probe() {
    let failed = status("  reserve: {disk_gb: 0}", "error", false);
    assert!(!failed.status.success());
    assert!(String::from_utf8(failed.stderr)
        .unwrap()
        .contains("Cannot read the host power source"));
    assert!(status(
        "  pause_on_battery: false\n  reserve: {disk_gb: 0}",
        "error",
        false
    )
    .status
    .success());
}
