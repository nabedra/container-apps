//! (1.3.1) Which pod goes first when this machine runs out of memory and one of its pods has no
//! memory maximum.
//!
//! The kernel compares single processes: each by its own use against what its pod reserves
//! ([`burst_oom_score_adj`]). A pod that fills the machine with many small processes has none that
//! is large, and the kernel would stop a larger process of a pod that is within its reservation.
//! A maximum bounds that; a pod without one can take the whole machine. So every 2 seconds each of
//! these pods is looked at, and while it uses more than it reserves, all its processes have the
//! highest value and go before any other. The kernel then also stops the pod as a whole
//! (`memory.oom.group`): one small process at a time, a program that starts new ones keeps the
//! machine full, and nothing on it answers, the ingress neither. For the same reason a pod that the
//! kernel can't stop as a whole does not go first: its processes keep the usual value, or get it
//! back.
//!
//! What is left is a pod that gets from within its reservation to a full machine between two looks,
//! in many processes; a container that was just made is first looked at after the next pass of the
//! reconciler, at most 5 seconds later.
//!
//! Everything is read from the kernel and nothing is remembered: after a restart of the daemon the
//! first look puts every process right.

use super::reconciler::AllocKey;
use crate::contract::validate::MIN_MEMORY;
use crate::contract::wire::PodResources;
use crate::docker::{burst_oom_score_adj, cgroup};
use crate::types::*;
use std::collections::BTreeSet;
use std::path::Path;
use std::time::Duration;
use tokio::sync::watch;

const EVERY: Duration = Duration::from_secs(2);
/// The kernel's highest `oom_score_adj`.
const FIRST: i64 = 1000;

/// A container without a memory limit.
#[derive(Clone, Debug, PartialEq)]
pub(super) struct Unlimited {
    id: String,
    instance: InstanceId,
    reserved: u64,
}

/// Also one that ended, which the reconciler may start again.
pub(super) fn unlimited(view: &View, observed: &[ContainerStatus]) -> Vec<Unlimited> {
    let mut pods = Vec::new();
    for a in &view.allocations {
        if PodResources::from_template(a.pod.resources.as_ref()).unlimited_memory {
            let key = Some(AllocKey::of(a));
            let container = observed.iter().find(|c| AllocKey::of_container(c) == key);
            pods.extend(container.map(|c| Unlimited {
                id: c.id.0.clone(),
                instance: a.record.instance.clone(),
                reserved: a.record.memory_bytes.max(MIN_MEMORY),
            }));
        }
    }
    pods
}

/// Looks after the pods the reconciler names, until it is gone. Without one it only waits.
pub(super) async fn run(mut pods: watch::Receiver<Vec<Unlimited>>) {
    // The containers whose cgroup did not take the value, to say it once for each.
    let mut refused = BTreeSet::new();
    loop {
        let now = pods.borrow_and_update().clone();
        let none = now.is_empty();
        if !none {
            let mut said = std::mem::take(&mut refused);
            let look = move || {
                said.retain(|id| now.iter().any(|pod| pod.id == *id));
                if let Some(total) = super::facts::mem_total() {
                    for pod in &now {
                        let _ = put_in_order(pod, total, &mut said);
                    }
                }
                said
            };
            match tokio::task::spawn_blocking(look).await {
                Ok(said) => refused = said,
                Err(e) => {
                    tracing::warn!("could not look at the pods without a memory maximum: {e}");
                }
            }
        }
        tokio::select! {
            changed = pods.changed() => if changed.is_err() { return; },
            _ = tokio::time::sleep(EVERY), if !none => {}
        }
    }
}

/// `None`: the container ended.
fn put_in_order(pod: &Unlimited, total: u64, refused: &mut BTreeSet<String>) -> Option<()> {
    let group = cgroup(&pod.id)?;
    let read = |file| std::fs::read_to_string(group.join(file)).ok();
    let used = used(&read("memory.current")?, &read("memory.stat")?)?;
    let over = used > pod.reserved;
    let whole = stop_as_a_whole(&group, over);
    if let Err(error) = &whole
        && group.is_dir()
        && refused.insert(pod.id.clone())
    {
        tracing::warn!(instance = %pod.instance, %error, "the kernel can't stop this pod as a whole");
    }
    let first = over && whole.is_ok();
    let usual = burst_oom_score_adj(pod.reserved, total);
    for process in read("cgroup.procs")?.lines() {
        // One that ended meanwhile is no error.
        let file = format!("/proc/{process}/oom_score_adj");
        let Some(value) = std::fs::read_to_string(&file)
            .ok()
            .and_then(|v| v.trim().parse::<i64>().ok())
        else {
            continue;
        };
        let wanted = if first {
            FIRST
        } else if value == FIRST {
            usual
        } else {
            // The usual one, or a higher one that the program gave itself.
            value
        };
        if wanted != value {
            let _ = std::fs::write(&file, wanted.to_string());
        }
    }
    Some(())
}

/// Whether the kernel, when it stops one process of this cgroup for memory, stops all of them.
fn stop_as_a_whole(group: &Path, wanted: bool) -> std::io::Result<()> {
    let file = group.join("memory.oom.group");
    let wanted = if wanted { "1" } else { "0" };
    if std::fs::read_to_string(&file)?.trim() != wanted {
        std::fs::write(&file, wanted)?;
    }
    Ok(())
}

/// The bytes of a cgroup that the kernel can't take back: all but the cache of files.
fn used(current: &str, stat: &str) -> Option<u64> {
    let files: u64 = stat
        .lines()
        .filter_map(|l| {
            l.strip_prefix("inactive_file ")
                .or_else(|| l.strip_prefix("active_file "))
        })
        .filter_map(|bytes| bytes.parse::<u64>().ok())
        .sum();
    Some(current.trim().parse::<u64>().ok()?.saturating_sub(files))
}
