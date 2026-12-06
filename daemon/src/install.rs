//! Owner: F. Plan: Contracts ("Workflow": `sudo nca install` writes the systemd unit and
//! starts the daemon uninitialised), CLI reference (Daemon group), CI `install-smoke`.
//!
//! Idempotent: running `nca install` twice leaves one unit and one running daemon.

use crate::Result;

/// The unit file text (`ExecStart=<binary> daemon`).
pub fn unit_file(binary: &std::path::Path) -> String {
    todo!("F")
}

/// Writes `/etc/systemd/system/nca.service`, `/etc/nca/config.json` if absent, the data
/// directories, then `systemctl daemon-reload` and `enable --now nca`.
pub fn install() -> Result<()> {
    todo!("F")
}

/// Stops and disables the unit and removes it. Leaves `/var/lib/nca` unless `purge`.
pub fn uninstall(purge: bool) -> Result<()> {
    todo!("F")
}
