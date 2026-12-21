//! (1.2.3) The deterministic core of `SealUsage` (plan "Inside the daemon"): records in, the
//! exact bytes of each delivery batch out. Apply (`state/usage.rs`) reads the accumulator and
//! the allocations at the entry's leader-stamped time and calls this, so every controller
//! builds byte-identical batches. Nothing here reads a clock or the database.
//!
//! Wire form (CONTRACT.md "A delivery"): a batch is `{"id", "cluster_id", "split",
//! "records"}`, its `id` `<cluster_id>.<series>.<seq>`, each record's `id` `<batch id>.<index>`.
//! Records are sorted by (`split_by` value, kind, resource id, start, labels, machine labels) and cut
//! every `batch_records` records and at every new `split_by` value.

use crate::types::*;
use serde::Serialize;
use serde_json::{Map, Value};

/// What a resource holds at the end of its record (CONTRACT.md `held`): placed pods and their
/// reservations and limits (`app`, `job`, and the pods on a `machine`), or a volume's size.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Held {
    pub pods: u64,
    pub reserved_cpu_milli: u64,
    pub max_cpu_milli: u64,
    pub reserved_memory: u64,
    pub max_memory: u64,
    pub disk: u64,
}

impl Held {
    pub fn add(&mut self, o: &Held) {
        self.pods += o.pods;
        self.reserved_cpu_milli += o.reserved_cpu_milli;
        self.max_cpu_milli += o.max_cpu_milli;
        self.reserved_memory += o.reserved_memory;
        self.max_memory += o.max_memory;
        self.disk += o.disk;
    }

    fn wire(&self) -> WireHeld {
        WireHeld {
            pods: self.pods,
            reserved_cpu: self.reserved_cpu_milli as f64 / 1000.0,
            max_cpu: self.max_cpu_milli as f64 / 1000.0,
            reserved_memory: self.reserved_memory,
            max_memory: self.max_memory,
            disk: self.disk,
        }
    }
}

/// One record before it is numbered: one resource under one set of labels and machine labels.
#[derive(Clone, Debug)]
pub struct Record {
    /// The `usage_days` kind (`app`, `cron`, `volume`, `machine`).
    pub kind: String,
    pub resource_id: String,
    pub labels: Labels,
    pub machine_labels: Labels,
    pub start: Millis,
    pub end: Millis,
    /// The delta of every quantity column ([`USAGE_COLUMNS`] order).
    pub usage: UsageQuantities,
    pub held: Held,
}

impl Record {
    /// The value of the `split_by` label (`None` without `split_by` or without the label).
    pub fn split(&self, split_by: Option<&str>) -> Option<String> {
        split_by.and_then(|k| self.labels.get(k).cloned())
    }

    /// Whether every quantity is zero (such a record is not sent).
    pub fn is_empty(&self) -> bool {
        self.usage.iter().all(|v| *v == 0)
    }
}

/// The kind a record carries on the wire: a cron run is a `job`.
pub fn wire_kind(kind: &str) -> &str {
    if kind == "cron" { "job" } else { kind }
}

/// The key of column `column` in the `usage` of a record of `kind`: a machine's reserved
/// columns hold its allocatable capacity.
pub fn usage_key(kind: &str, column: &'static str) -> &'static str {
    match (kind, column) {
        ("machine", "cpu_reserved_core_ms") => "cpu_capacity_core_ms",
        ("machine", "memory_reserved_mib_ms") => "memory_capacity_mib_ms",
        _ => column,
    }
}

/// Sorts `records` and cuts them into batches of at most `max` records with one `split`
/// value each: `(split, records)`, in sealing order.
pub fn batches(
    mut records: Vec<Record>,
    split_by: Option<&str>,
    max: usize,
) -> Vec<(Option<String>, Vec<Record>)> {
    let max = max.max(1);
    records.retain(|r| !r.is_empty());
    let mut keyed: Vec<(Option<String>, Record)> = records
        .into_iter()
        .map(|r| (r.split(split_by), r))
        .collect();
    // A resource's records in the order of their time (a relabel cuts them).
    keyed.sort_by(|(sa, a), (sb, b)| {
        (
            sa,
            wire_kind(&a.kind),
            &a.resource_id,
            a.start,
            &a.labels,
            &a.machine_labels,
        )
            .cmp(&(
                sb,
                wire_kind(&b.kind),
                &b.resource_id,
                b.start,
                &b.labels,
                &b.machine_labels,
            ))
    });
    let mut out: Vec<(Option<String>, Vec<Record>)> = Vec::new();
    for (split, record) in keyed {
        match out.last_mut() {
            Some((s, rs)) if *s == split && rs.len() < max => rs.push(record),
            _ => out.push((split, vec![record])),
        }
    }
    out
}

/// The id of batch `seq` of `series`.
pub fn batch_id(cluster_id: &str, series: u64, seq: u64) -> String {
    format!("{cluster_id}.{series}.{seq}")
}

#[derive(Serialize)]
struct WireHeld {
    pods: u64,
    reserved_cpu: f64,
    max_cpu: f64,
    reserved_memory: u64,
    max_memory: u64,
    disk: u64,
}

#[derive(Serialize)]
struct WireRecord<'a> {
    id: String,
    kind: &'a str,
    resource_id: &'a str,
    labels: &'a Labels,
    machine_labels: &'a Labels,
    start: Millis,
    end: Millis,
    usage: Map<String, Value>,
    held: WireHeld,
}

#[derive(Serialize)]
struct WireBatch<'a> {
    id: &'a str,
    cluster_id: &'a str,
    split: Option<&'a str>,
    records: Vec<WireRecord<'a>>,
}

/// The exact bytes of a batch: the same on every controller and on every attempt.
pub fn body(id: &str, cluster_id: &str, split: Option<&str>, records: &[Record]) -> Vec<u8> {
    let records = records
        .iter()
        .enumerate()
        .map(|(i, r)| {
            let mut usage = Map::new();
            for (column, value) in USAGE_COLUMNS.iter().zip(r.usage) {
                if value != 0 {
                    usage.insert(usage_key(&r.kind, column).into(), Value::from(value));
                }
            }
            let labels: &Labels = &r.labels;
            WireRecord {
                id: format!("{id}.{i}"),
                kind: wire_kind(&r.kind),
                resource_id: &r.resource_id,
                labels,
                machine_labels: &r.machine_labels,
                start: r.start,
                end: r.end,
                usage,
                held: r.held.wire(),
            }
        })
        .collect();
    serde_json::to_vec(&WireBatch {
        id,
        cluster_id,
        split,
        records,
    })
    .unwrap_or_default()
}

/// The batch of `POST /v3/usage-webhook:test`: no records, `split` null, id
/// `<cluster_id>.test.<unix ms>`.
pub fn test_body(cluster_id: &str, at: Millis) -> Vec<u8> {
    body(&format!("{cluster_id}.test.{at}"), cluster_id, None, &[])
}
