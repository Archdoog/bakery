//! Status command.

use crate::{host, models::FleetConfig, state::tracked_state_if_any, tart};
use anyhow::Result;

/// Print the host pause policy and tracked runner VM status for `cfg`.
///
/// # Errors
/// Returns an error if a required host, configuration, or service operation fails.
pub(super) fn run(cfg: &FleetConfig) -> Result<u8> {
    if let Some(reason) = host::pause_reason(cfg.host, false)? {
        println!("Host policy paused runner admission: {reason}.");
    }
    let tracked = tracked_state_if_any()?;
    if tracked.is_empty() {
        println!("no runners tracked");
        return Ok(0);
    }
    for s in tracked {
        let running = tart::is_running(&s.name).unwrap_or(false);
        let ip = if s.ip.is_empty() { "?".into() } else { s.ip };
        println!(
            "{name:<22} group={group:<14} kind={kind:<5} ip={ip:<15} running={running} pause={pause}",
            name = s.name,
            group = s.group,
            kind = s.kind,
            running = if running { "yes" } else { "no" },
            pause = s.pause_reason.as_deref().unwrap_or("none"),
        );
    }
    Ok(0)
}
