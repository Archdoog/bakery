//! Host resource detection and fleet feasibility checks.

use std::io;
use std::num::ParseIntError;
use std::process::Command;

use thiserror::Error;

use crate::models::{HostSection, Kind, Reserve, RunnerGroup};

/// Return the policy condition that prevents runner admission on `host`, with recovery headroom when `resuming` is true.
///
/// # Errors
/// Returns an error if disk space or the enabled power source check cannot be read.
pub(crate) fn pause_reason(host: HostSection, resuming: bool) -> Result<Option<String>, Error> {
    let minimum = disk_floor(host, resuming);
    if minimum != 0 {
        let free = available_disk_space()?;
        if free < minimum * (1 << 30) {
            return Ok(Some(format!(
                "low disk space ({} GiB available, {minimum} GiB required)",
                free / (1 << 30)
            )));
        }
    }
    if host.pause_on_battery {
        let output = Command::new("pmset")
            .args(["-g", "batt"])
            .output()
            .map_err(Error::PowerSource)?;
        if !output.status.success() {
            return Err(Error::PowerCommand(
                String::from_utf8_lossy(&output.stderr).trim().into(),
            ));
        }
        if on_battery(&String::from_utf8_lossy(&output.stdout))? {
            return Ok(Some("battery power".into()));
        }
    }
    Ok(None)
}

fn disk_floor(host: HostSection, resuming: bool) -> u64 {
    let minimum = u64::from(host.reserve.disk_gb);
    minimum
        + if resuming && minimum != 0 {
            u64::from(host.resume_headroom_gb)
        } else {
            0
        }
}

/// Return available bytes on the Tart volume, including before its directory exists.
///
/// # Errors
/// Returns an error if the volume cannot be found or queried.
pub(crate) fn available_disk_space() -> Result<u64, Error> {
    let home = crate::tart::home();
    let home =
        std::path::absolute(&home).map_err(|source| Error::DiskSpace { path: home, source })?;
    let volume = home
        .ancestors()
        .find(|path| path.exists())
        .ok_or(Error::TartVolume)?;
    fs4::available_space(volume).map_err(|source| Error::DiskSpace {
        path: volume.into(),
        source,
    })
}

fn on_battery(output: &str) -> Result<bool, Error> {
    match output.lines().next().map(str::trim) {
        Some("Now drawing from 'AC Power'") => Ok(false),
        Some("Now drawing from 'Battery Power'" | "Now drawing from 'UPS Power'") => Ok(true),
        _ => Err(Error::UnknownPower),
    }
}

/// Apple's EULA caps concurrent macOS guests at 2 per host.
pub const MACOS_VM_CAP: u32 = 2;

/// Default soft over-commit allowance for CPU and RAM. Self-hosted runners
/// are usually idle and rarely all pinned simultaneously, so a strict
/// 1.0× host budget rejects fleets that work fine in practice. 1.5× is
/// the empirical headroom this host has been running at.
pub const DEFAULT_OVERCOMMIT: f64 = 1.5;

#[derive(Debug, Error)]
pub enum Error {
    #[error("Cannot read the host power source with pmset.")]
    PowerSource(#[source] io::Error),
    #[error("Cannot read the host power source: {0}")]
    PowerCommand(String),
    #[error("The host power source is unknown. Runner admission is paused.")]
    UnknownPower,
    #[error("Cannot find the Tart volume.")]
    TartVolume,
    #[error("Cannot read free space on {path}")]
    DiskSpace {
        path: std::path::PathBuf,
        #[source]
        source: io::Error,
    },
    #[error("spawning sysctl")]
    Spawn(#[from] io::Error),
    #[error("sysctl -n {key} failed: {stderr}")]
    Sysctl { key: String, stderr: String },
    #[error("parsing sysctl {key} output {value:?}")]
    Parse {
        key: String,
        value: String,
        #[source]
        source: ParseIntError,
    },
}

#[derive(Debug, Clone, Copy)]
pub struct HostResources {
    pub cpu: u32,
    pub memory_gb: u32,
}

pub fn detect() -> Result<HostResources, Error> {
    let cpu: u32 = parse_sysctl("hw.ncpu")?;
    let mem_bytes: u64 = parse_sysctl("hw.memsize")?;
    Ok(HostResources {
        cpu,
        memory_gb: (mem_bytes / (1024 * 1024 * 1024)) as u32,
    })
}

/// Effective per-resource budget after reserve and over-commit allowance.
#[derive(Debug, Clone, Copy)]
pub struct Budget {
    pub cpu: u32,
    pub memory_gb: u32,
}

pub fn budget(host: HostResources, reserve: Reserve, overcommit: f64) -> Budget {
    let avail_cpu = host.cpu.saturating_sub(reserve.cpu);
    let avail_mem = host.memory_gb.saturating_sub(reserve.memory_gb);
    Budget {
        cpu: ((avail_cpu as f64) * overcommit).floor() as u32,
        memory_gb: ((avail_mem as f64) * overcommit).floor() as u32,
    }
}

pub fn check_fit(
    host: HostResources,
    reserve: Reserve,
    groups: &[RunnerGroup],
    overcommit: f64,
) -> Vec<String> {
    let mut problems = Vec::new();

    let total_cpu: u32 = groups.iter().map(|g| g.count * g.resources.cpu).sum();
    let total_mem: u32 = groups.iter().map(|g| g.count * g.resources.memory_gb).sum();
    let b = budget(host, reserve, overcommit);

    if total_cpu > b.cpu {
        problems.push(format!(
            "CPU over budget: fleet wants {total_cpu}, host allows {budget_cpu} \
             ({host_cpu} - {reserve_cpu} reserved, {overcommit:.2}x over-commit)",
            budget_cpu = b.cpu,
            host_cpu = host.cpu,
            reserve_cpu = reserve.cpu,
        ));
    }
    if total_mem > b.memory_gb {
        problems.push(format!(
            "RAM over budget: fleet wants {total_mem} GB, host allows {budget_mem} GB \
             ({host_mem} - {reserve_mem} reserved, {overcommit:.2}x over-commit)",
            budget_mem = b.memory_gb,
            host_mem = host.memory_gb,
            reserve_mem = reserve.memory_gb,
        ));
    }

    let macos_count: u32 = groups
        .iter()
        .filter(|g| g.kind == Kind::Macos)
        .map(|g| g.count)
        .sum();
    if macos_count > MACOS_VM_CAP {
        problems.push(format!(
            "macOS VM count {macos_count} exceeds Apple's {MACOS_VM_CAP}-VM per-host cap"
        ));
    }

    problems
}

fn parse_sysctl<T>(key: &str) -> Result<T, Error>
where
    T: std::str::FromStr<Err = ParseIntError>,
{
    let out = Command::new("sysctl").args(["-n", key]).output()?;
    if !out.status.success() {
        return Err(Error::Sysctl {
            key: key.to_string(),
            stderr: String::from_utf8_lossy(&out.stderr).trim().to_string(),
        });
    }
    let value = String::from_utf8_lossy(&out.stdout).trim().to_string();
    value.parse().map_err(|source| Error::Parse {
        key: key.to_string(),
        value,
        source,
    })
}

#[cfg(test)]
mod policy_tests {
    use super::*;

    #[test]
    fn recovery_requires_extra_headroom_without_overflow_or_enabling_a_disabled_floor() {
        let mut host = HostSection::default();
        assert_eq!(disk_floor(host, false), 64);
        assert_eq!(disk_floor(host, true), 72);
        host.reserve.disk_gb = 0;
        assert_eq!(disk_floor(host, true), 0);
        host.reserve.disk_gb = u32::MAX;
        host.resume_headroom_gb = u32::MAX;
        assert_eq!(disk_floor(host, true), u64::from(u32::MAX) * 2);
    }

    #[test]
    fn power_source_uses_the_header_instead_of_the_charge_state() {
        assert!(
            !on_battery("Now drawing from 'AC Power'\n -InternalBattery-0 50%; discharging")
                .unwrap()
        );
        assert!(
            on_battery("Now drawing from 'Battery Power'\n -InternalBattery-0 100%; charged")
                .unwrap()
        );
        assert!(on_battery("Now drawing from 'UPS Power'\n").unwrap());
        for output in ["", "unknown", "No source\nNow drawing from 'AC Power'"] {
            assert!(on_battery(output).is_err());
        }
    }

    #[test]
    fn omitted_and_partial_host_configs_enable_battery_pause_and_64_gib_floor() {
        for yaml in ["{}", "reserve: {cpu: 2}"] {
            let host: HostSection = serde_yaml_ng::from_str(yaml).unwrap();
            assert!(host.pause_on_battery);
            assert_eq!(host.reserve.disk_gb, 64);
        }
        let default = HostSection::default();
        assert!(default.pause_on_battery);
        assert_eq!(default.reserve.disk_gb, 64);
        let override_: HostSection =
            serde_yaml_ng::from_str("pause_on_battery: false\nreserve: {disk_gb: 96}").unwrap();
        assert!(!override_.pause_on_battery);
        assert_eq!(override_.reserve.disk_gb, 96);
    }
}
