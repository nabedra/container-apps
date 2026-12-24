//! Identify the listener for a port that systemd cannot open.

use std::collections::BTreeSet;

const LISTEN: &str = "0A";

/// Inodes of TCP listeners on this port.
fn sockets(wanted: u16) -> BTreeSet<u64> {
    let mut inodes = BTreeSet::new();
    for file in ["/proc/net/tcp", "/proc/net/tcp6"] {
        let Ok(text) = std::fs::read_to_string(file) else {
            continue;
        };
        for line in text.lines().skip(1) {
            // sl local_address rem_address st tx:rx tr:when retrnsmt uid timeout inode
            let fields: Vec<&str> = line.split_whitespace().take(10).collect();
            let (Some(local), Some(st), Some(inode)) =
                (fields.get(1), fields.get(3), fields.get(9))
            else {
                continue;
            };
            let port = local
                .rsplit_once(':')
                .and_then(|(_, port)| u16::from_str_radix(port, 16).ok());
            if *st == LISTEN && port == Some(wanted) {
                inodes.extend(inode.parse::<u64>().ok().filter(|i| *i != 0));
            }
        }
    }
    inodes
}

fn sockets_of(pid: u32) -> BTreeSet<u64> {
    let mut inodes = BTreeSet::new();
    let Ok(entries) = std::fs::read_dir(format!("/proc/{pid}/fd")) else {
        return inodes;
    };
    for entry in entries.flatten() {
        let link = std::fs::read_link(entry.path()).unwrap_or_default();
        inodes.extend::<Option<u64>>(
            link.to_str()
                .and_then(|l| l.strip_prefix("socket:[")?.strip_suffix(']')?.parse().ok()),
        );
    }
    inodes
}

/// Every process with its name.
fn programs() -> Vec<(u32, String)> {
    let Ok(entries) = std::fs::read_dir("/proc") else {
        return Vec::new();
    };
    entries
        .flatten()
        .filter_map(|e| e.file_name().to_str()?.parse::<u32>().ok())
        .filter_map(|pid| {
            let name = std::fs::read_to_string(format!("/proc/{pid}/comm")).ok()?;
            Some((pid, name.trim().to_string()))
        })
        .collect()
}

/// The program that listens on `port`.
pub(super) fn holder(port: u16) -> Option<String> {
    let listening = sockets(port);
    if listening.is_empty() {
        return None;
    }
    // systemd holds sockets for others: the program that uses it is the better answer.
    let mut programs = programs();
    programs.sort_by_key(|(pid, _)| *pid == 1);
    programs
        .into_iter()
        .find(|(pid, _)| !sockets_of(*pid).is_disjoint(&listening))
        .map(|(_, name)| name)
}
