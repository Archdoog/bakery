//! Watch command.

use crate::{
    host,
    models::{runner_names, FleetConfig},
    paths::logs_dir,
    runner::{bring_up, pause},
};
use anyhow::{bail, Result};
use std::{collections::HashSet, fs, thread::sleep, time::Duration};

/// Maintain ephemeral runners from `cfg` selected by `only`, with `interval` seconds between checks.
/// Use `force` to proceed when the fleet exceeds the host budget.
///
/// # Errors
/// Returns an error if a required host, configuration, or service operation fails.
pub(super) fn run(
    cfg: &FleetConfig,
    only: Option<HashSet<String>>,
    interval: u64,
    force: bool,
) -> Result<u8> {
    let targets: Vec<_> = cfg
        .groups()
        .iter()
        .filter(|g| g.ephemeral)
        .flat_map(|g| runner_names(g).map(move |name| (g, name)))
        .filter(|(g, name)| {
            only.as_ref()
                .is_none_or(|f| f.contains(name) || f.contains(&g.name))
        })
        .collect();
    if targets.is_empty() {
        bail!("No ephemeral runners match the selection. Set ephemeral: true in runners.yaml.");
    }
    let hr = host::detect()?;
    let problems = host::check_fit(hr, cfg.reserve(), cfg.groups(), host::DEFAULT_OVERCOMMIT);
    if !problems.is_empty() {
        if !force {
            bail!("The fleet exceeds the host budget: {problems:?}. Use --force to proceed.");
        }
        println!("Fleet does NOT fit (proceeding with --force):");
        for problem in &problems {
            println!("  ! {problem}");
        }
    }
    let pat = cfg.pat()?;
    fs::create_dir_all(logs_dir())?;
    println!("Watching ephemeral runners. Stop this command before you run down or recycle.");
    let mut last_reason = None;
    loop {
        for (group, name) in &targets {
            let result = (|| -> Result<()> {
                let resuming = last_reason.is_some()
                    || crate::state::state_read(name)?
                        .is_some_and(|state| state.pause_reason.is_some());
                let reason = host::pause_reason(cfg.host, resuming)?;
                if reason != last_reason {
                    match &reason {
                        Some(reason) => println!("Host policy paused runner admission: {reason}."),
                        None => println!("Host policy permits runner admission."),
                    }
                    last_reason = reason.clone();
                }
                match reason {
                    Some(reason) => pause(cfg, name, &pat, &reason),
                    None => bring_up(cfg, group, name, &pat),
                }
            })();
            if let Err(error) = result {
                eprintln!("[{name}] {error:#}. The watcher will retry.");
            }
        }
        sleep(Duration::from_secs(interval));
    }
}
