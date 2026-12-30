//! Sandbox control plane. Paths, command bytes and credentials never travel in a report.
use super::*;
use crate::contract::wire::ImageCredentials;

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct SandboxGrant {
    pub labels: Labels,
    pub secrets: Vec<String>,
    pub connects_to: Vec<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum SandboxInternet {
    Enabled(bool),
    Allow(Vec<String>),
}

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum SandboxValue {
    Plain(String),
    Secret {
        secret: String,
        #[serde(default)]
        only_for: Option<Vec<String>>,
    },
}

impl fmt::Debug for SandboxValue {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("***")
    }
}

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct SandboxSpec {
    pub image: Option<String>,
    pub image_credentials: Option<ImageCredentials>,
    pub snapshot: Option<String>,
    pub setup: Option<String>,
    pub cpu: u32,
    pub memory: u64,
    pub disk: u64,
    pub env: BTreeMap<String, SandboxValue>,
    pub files: BTreeMap<String, SandboxValue>,
    pub labels: Labels,
    pub internet: SandboxInternet,
    pub connects_to: Vec<String>,
    pub sleep_after: Option<Millis>,
    pub remove_after: Option<Millis>,
}

impl fmt::Debug for SandboxSpec {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SandboxSpec")
            .field("cpu", &self.cpu)
            .field("memory", &self.memory)
            .field("disk", &self.disk)
            .finish_non_exhaustive()
    }
}

impl Default for SandboxSpec {
    fn default() -> Self {
        Self {
            image: None,
            image_credentials: None,
            snapshot: None,
            setup: None,
            cpu: 2,
            memory: 4 << 30,
            disk: 20 << 30,
            env: BTreeMap::new(),
            files: BTreeMap::new(),
            labels: Labels::new(),
            internet: SandboxInternet::Enabled(true),
            connects_to: Vec::new(),
            sleep_after: Some(600_000),
            remove_after: None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SandboxState {
    Pending,
    Starting,
    Running,
    Asleep,
    Failed,
    Removing,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum SandboxTask {
    Sleep,
    Save { id: String, name: String },
    Resize { cpu: u32, memory: u64, disk: u64 },
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SandboxRecord {
    /// Rights inherited from the image and source disk. Keep out of public views.
    pub requires: SandboxRights,
    pub id: String,
    pub name: String,
    pub spec: SandboxSpec,
    pub state: SandboxState,
    pub reason: Option<String>,
    pub machine: Option<MachineId>,
    pub ip: Option<Ipv4Addr>,
    pub incarnation: u64,
    pub copied_at: Option<Millis>,
    /// Opaque immutable store manifest. A generation with no copied_at can
    /// seed an incremental upload but can never authorize disk release.
    #[serde(default)]
    pub generation: Option<String>,
    #[serde(default)]
    pub restore: bool,
    /// A sleeping worker must acknowledge removal before its disk space is free.
    #[serde(default)]
    pub evicting: bool,
    /// Uploads can finish out of order. Remember when the VM actually slept.
    #[serde(default)]
    pub slept_at: Option<Millis>,
    pub restarted_at: Option<Millis>,
    pub created_at: Millis,
    pub used_at: Millis,
    pub version: LogIndex,
    pub task: Option<SandboxTask>,
    /// Immutable IDs, used only until the initial disk is materialised.
    pub fork_of: Option<String>,
    pub snapshot_id: Option<String>,
    /// Removing a sleeping disk must never reacquire compute quota.
    pub stopping_vm: bool,
    /// Only the URL policy is replicated. A fork starts with no shared ports.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub urls: BTreeMap<String, SandboxUrl>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SandboxUrl {
    pub domain: String,
    pub public: bool,
    pub revision: LogIndex,
}

/// Exactly one DNS label. A port has just one spelling, even with numeric names.
pub(crate) fn sandbox_address(host: &str) -> Option<(&str, u16, &str)> {
    let (label, domain) = host.split_once('.')?;
    let (name, port) = label.rsplit_once('-')?;
    if name.len() > 40
        || !crate::contract::validate::is_dns_label(name)
        || port.starts_with('0')
        || !port.bytes().all(|b| b.is_ascii_digit())
    {
        return None;
    }
    Some((name, port.parse().ok()?, domain))
}

impl SandboxRecord {
    pub fn has_copy(&self) -> bool {
        self.copied_at.is_some() && self.generation.is_some()
    }

    pub fn can_release(&self) -> bool {
        self.state == SandboxState::Asleep && self.has_copy()
    }

    pub fn holds_cpu(&self) -> bool {
        (matches!(self.state, SandboxState::Starting | SandboxState::Running) || self.stopping_vm)
            && self.machine.is_some()
    }
    /// Reservations include growth in progress. Sleep holds only disk.
    pub fn reservation(&self) -> Quantity {
        let (cpu, memory, disk) = match self.task {
            Some(SandboxTask::Resize { cpu, memory, disk }) => (cpu, memory, disk),
            _ => (self.spec.cpu, self.spec.memory, self.spec.disk),
        };
        Quantity {
            cpu_milli: if self.holds_cpu() {
                u64::from(cpu) * 250
            } else {
                0
            },
            memory_bytes: if self.holds_cpu() { memory } else { 0 },
            disk_bytes: if self.machine.is_some() { disk } else { 0 },
            gpu: 0,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SandboxSnapshot {
    pub requires: SandboxRights,
    pub id: String,
    pub name: String,
    pub labels: Labels,
    pub size: u64,
    pub machines: Vec<MachineId>,
    pub stored: bool,
    #[serde(default)]
    pub generation: Option<String>,
    pub created_at: Millis,
}

impl SandboxSnapshot {
    pub fn has_copy(&self) -> bool {
        self.stored && self.generation.is_some()
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct SandboxRights {
    pub secrets: std::collections::BTreeSet<String>,
    pub connects_to: std::collections::BTreeSet<String>,
    pub machine_role: bool,
}

impl SandboxRights {
    pub fn allowed(&self, grant: &SandboxGrant) -> bool {
        !self.machine_role
            && self.secrets.iter().all(|n| grant.secrets.contains(n))
            && self
                .connects_to
                .iter()
                .all(|n| grant.connects_to.contains(n))
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum SandboxRequest {
    /// The caller sets remove_after to one day for anonymous creates unless explicitly disabled.
    Create {
        name: Option<String>,
        spec: Box<SandboxSpec>,
    },
    Remove {
        name: String,
    },
    Wake {
        name: String,
    },
    Url {
        name: String,
        port: u16,
        public: bool,
        domain: String,
    },
    Sleep {
        name: String,
    },
    Resize {
        name: String,
        cpu: Option<u32>,
        memory: Option<u64>,
        disk: Option<u64>,
    },
    Fork {
        name: String,
        target: Option<String>,
    },
    Save {
        name: String,
        target: String,
    },
    RemoveSnapshot {
        name: String,
    },
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum SandboxOp {
    Request {
        actor: TokenId,
        action: SandboxRequest,
        expected_id: Option<String>,
    },
    /// Placement and scheduling decisions refer to a particular snapshot of a row.
    Place {
        id: String,
        version: LogIndex,
        machine: MachineId,
    },
    Waiting {
        id: String,
        version: LogIndex,
        reason: String,
    },
    Expire {
        id: String,
        version: LogIndex,
    },
    Evict {
        id: String,
        version: LogIndex,
    },
    Report {
        id: String,
        machine: MachineId,
        incarnation: u64,
        version: LogIndex,
        report: SandboxReport,
    },
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case", deny_unknown_fields)]
pub enum SandboxReport {
    Running {
        ip: Option<Ipv4Addr>,
        restarted: bool,
    },
    /// When the last use ended, on the machine's clock.
    Used {
        at: Millis,
    },
    Idle,
    Asleep,
    Resized,
    Saved {
        size: u64,
        stored: bool,
        #[serde(default)]
        generation: Option<String>,
        #[serde(default)]
        bucket: Option<String>,
    },
    Copied {
        at: Millis,
        generation: String,
        bucket: String,
    },
    CopyFailed,
    /// The VM has stopped, or never ran. `disk` says whether its disk is on
    /// the machine. It remains until Removed.
    Failed {
        reason: String,
        #[serde(default)]
        disk: bool,
    },
    /// A failed operation left the VM running in its previous state.
    TaskFailed {
        reason: String,
    },
    Removed,
}
