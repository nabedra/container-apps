//! Owner: M0 (shared; changes go through the integrator, additive changes only inside the
//! marked `// <owner>: extend here` regions). Plan: Contracts, Architecture, SDK reference.
//!
//! Every data type that crosses a module boundary. Conventions, chosen here:
//! - Times are `i64` Unix milliseconds, stamped by the proposing leader (rule "Time").
//! - Durations and sizes in specs are strings as in the SDK (`"10s"`, `"8Gi"`); use
//!   [`parse_duration`] and [`parse_bytes`]. CPU is cores as a number in specs and
//!   millicores (`cpu_milli`) once resolved.
//! - A `generation` is per pod, bumped by any change that needs new containers.
//! - `changed_at` and every view cursor is a Raft log index.

use crate::error::{Error, Result};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fmt;
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::pin::Pin;
use std::str::FromStr;
use std::time::Duration;
use uuid::Uuid;

pub use ipnet::Ipv4Net;
mod sandboxes;
pub use sandboxes::*;

pub type Labels = BTreeMap<String, String>;
pub type Env = BTreeMap<String, String>;
/// Unix milliseconds.
pub type Millis = i64;
/// A Raft log index.
pub type LogIndex = u64;

// ───────────────────────────── identifiers ─────────────────────────────

/// A machine's identity, assigned by `apply(RegisterMachine)` as the next free integer
/// (1 for the `nca setup` machine). It is also the OpenRaft node id. Shown and stored
/// (`machine.id TEXT`) as 16 lower-case hex digits.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(into = "String", try_from = "String")]
pub struct MachineId(pub u64);

impl fmt::Display for MachineId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{:016x}", self.0)
    }
}
impl FromStr for MachineId {
    type Err = Error;
    fn from_str(s: &str) -> Result<Self> {
        u64::from_str_radix(s, 16)
            .map(MachineId)
            .map_err(|_| Error::invalid(format!("bad machine id {s:?}")))
    }
}
impl From<MachineId> for String {
    fn from(m: MachineId) -> String {
        m.to_string()
    }
}
impl TryFrom<String> for MachineId {
    type Error = Error;
    fn try_from(s: String) -> Result<Self> {
        s.parse()
    }
}

/// One instance of a pod with a stable ordinal: `web/worker/0` is shown as `worker-0`.
/// Wire and database form: `"app/pod/ordinal"`.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(into = "String", try_from = "String")]
pub struct InstanceId {
    pub app: String,
    pub pod: String,
    pub ordinal: u32,
}

impl InstanceId {
    pub fn new(app: impl Into<String>, pod: impl Into<String>, ordinal: u32) -> Self {
        InstanceId {
            app: app.into(),
            pod: pod.into(),
            ordinal,
        }
    }
    /// `worker-0`, the instance name in the SDK and in DNS (`worker-0.app.internal`).
    pub fn name(&self) -> String {
        format!("{}-{}", self.pod, self.ordinal)
    }
    /// Docker container name: `nca-<app>-<pod>-<n>-g<generation>`.
    pub fn container_name(&self, generation: u64) -> String {
        format!(
            "nca-{}-{}-{}-g{}",
            self.app, self.pod, self.ordinal, generation
        )
    }
}
impl fmt::Display for InstanceId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}/{}/{}", self.app, self.pod, self.ordinal)
    }
}
impl FromStr for InstanceId {
    type Err = Error;
    fn from_str(s: &str) -> Result<Self> {
        let mut it = s.split('/');
        match (it.next(), it.next(), it.next(), it.next()) {
            (Some(a), Some(p), Some(n), None) if !a.is_empty() && !p.is_empty() => {
                let ordinal = n
                    .parse()
                    .map_err(|_| Error::invalid(format!("bad instance {s:?}")))?;
                Ok(InstanceId::new(a, p, ordinal))
            }
            _ => Err(Error::invalid(format!("bad instance {s:?}"))),
        }
    }
}
impl From<InstanceId> for String {
    fn from(i: InstanceId) -> String {
        i.to_string()
    }
}
impl TryFrom<String> for InstanceId {
    type Error = Error;
    fn try_from(s: String) -> Result<Self> {
        s.parse()
    }
}

macro_rules! string_id {
    ($(#[$m:meta])* $name:ident) => {
        $(#[$m])*
        #[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
        #[serde(transparent)]
        pub struct $name(pub String);
        impl fmt::Display for $name {
            fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { f.write_str(&self.0) }
        }
        impl From<&str> for $name { fn from(s: &str) -> Self { $name(s.to_string()) } }
        impl From<String> for $name { fn from(s: String) -> Self { $name(s) } }
    };
}

string_id!(
    /// Public id of a token (`tok_<12 hex>`); the secret part is never stored, only its hash.
    TokenId
);
string_id!(
    /// Docker's container id.
    ContainerId
);
string_id!(
    /// An image reference as written by the user: `nginx:stable`, `reg.io/a/b@sha256:..`.
    ImageRef
);
string_id!(
    /// A content digest, `sha256:<64 hex>`. A generation fixes one digest (G07).
    ImageDigest
);
string_id!(
    /// A job run id (UUID v4 string), chosen by the proposing leader.
    JobRunId
);

/// `Idempotency-Key` as replicated in an [`Entry`] (rule "Idempotency keys").
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct IdempotencyKey {
    pub key: String,
    pub token: TokenId,
    /// SHA-256 of method, path and body.
    #[serde(with = "hex_bytes")]
    pub request_hash: Vec<u8>,
}

// ───────────────────────────── log entries ─────────────────────────────

/// A private wake names the exact caller allocation and service incarnation.
/// The voter binds the machine to its peer certificate before proposing.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PrivateWake {
    pub machine: MachineId,
    pub instance: InstanceId,
    pub allocated_at: LogIndex,
    pub incarnation: u64,
    pub port: u16,
}

/// A log entry. `at` is stamped by the proposing leader; `apply` reads no clock.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Entry {
    pub at: Millis,
    pub idempotency: Option<IdempotencyKey>,
    pub command: Command,
}

/// OpenRaft requires `Display` on its app data; logs show the command tag and time only.
impl fmt::Display for Entry {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let tag = serde_json::to_value(&self.command)
            .ok()
            .and_then(|v| v.get("type").and_then(|t| t.as_str()).map(str::to_string))
            .unwrap_or_default();
        write!(f, "Entry({tag} at={})", self.at)
    }
}

/// The only way authoritative state changes. Plan: Contracts. Variants marked "(M0)" fill a
/// `..` the plan left open or add what the CLI surface needs; the rest are verbatim.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Command {
    Sandbox {
        op: Box<SandboxOp>,
    },
    /// Commits the cell intent and drains its machines in one apply transaction.
    DrainCell {
        name: String,
        membership_idx: LogIndex,
    },
    ObserveMachineSuspicion {
        machine: MachineId,
        incarnation: u64,
        machine_changed_at: LogIndex,
        term: u64,
    },
    RecordPodStart {
        machine: MachineId,
        start: PodStartReceipt,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        started_at: Option<Millis>,
    },
    RecordPodRestart {
        machine: MachineId,
        restart: PodRestartReceipt,
    },
    RecordRouteReady {
        machine: MachineId,
        route: RouteReadyReceipt,
    },
    RecordVolumeReceipt {
        machine: MachineId,
        receipt: VolumeReceipt,
    },
    /// Establish the cluster identity and immutable network settings at setup.
    InitializeCluster {
        settings: ClusterSettings,
    },
    /// Clamps the replica count to the committed policy and merges it inside `apply`.
    ScalePod {
        app: String,
        pod: String,
        replicas: u32,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        observed_at: Option<LogIndex>,
    },
    /// (1.2.2) Starts one pod of a request-woken app that runs none (`Outcome::Wake`).
    /// Proposed by a voter for an ingress or a private caller (`POST /peer/v1/wake`).
    WakeApp {
        app: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        private: Option<PrivateWake>,
    },
    /// Charges the token once per install_id and assigns the address block.
    RegisterMachine {
        install_id: Uuid,
        token: TokenId,
        info: MachineInfo,
        recipient_key: String,
    },
    SetMachineState {
        id: MachineId,
        state: Option<OperationalState>,
        reachable: Option<bool>,
        joined: Option<bool>,
        labels: Option<Labels>,
    },
    /// `machines.label`: the label change of `SetMachineState`, with the answer the serving
    /// controller built; `apply` puts in the labels this entry commits and keeps it as the
    /// answer of the key (`Outcome::Replayed`, the first time too).
    LabelMachine {
        id: MachineId,
        labels: Labels,
        answer: Value,
    },
    SetMachineOverlay {
        id: MachineId,
        identity: OverlayIdentity,
    },
    RemoveMachine {
        id: MachineId,
        force: bool,
    },
    Allocate {
        instance: InstanceId,
        machine: MachineId,
        generation: u64,
        digest: ImageDigest,
    },
    /// `confirmed = false`: stop intent; `true`: delete the row (rule "Release").
    Release {
        instance: InstanceId,
        generation: u64,
        confirmed: bool,
        /// Set on a release confirmed by a machine's report: the allocation it reported on.
        allocated_at: Option<LogIndex>,
    },
    /// (1.2.6) A verdict about one specific trial, never a later deploy of the same name.
    JudgeTrial {
        app: String,
        pod: String,
        started: LogIndex,
        generation: u64,
        verdict: TrialVerdict,
    },
    /// (1.1.0, decision 56) The leader's failure detection suspects the machine of a
    /// stateless app pod it placed there, and the machine never acknowledged it (no start
    /// receipt, status still `scheduled`): the row goes without the machine's report so the
    /// pod is placed again at once. Its reserved time ends here (`usage::stop_mark`). A pod
    /// the machine started is never released this way (it waits for `reschedule_delay`).
    ReleaseUnacknowledged {
        instance: InstanceId,
        generation: u64,
        allocated_at: LogIndex,
    },
    RecordStatus {
        instance: InstanceId,
        generation: u64,
        machine: MachineId,
        allocated_at: LogIndex,
        status: InstanceStatus,
    },
    /// (M0) One attempt of a job run. `machine` is set once the attempt is placed.
    RecordJobAttempt {
        app: String,
        job: String,
        run: JobRunId,
        attempt: u32,
        state: JobRunState,
        machine: Option<MachineId>,
        /// Set when the attempt belongs to a cron occurrence.
        cron: Option<CronOccurrenceRef>,
    },
    /// Apply decides whether the occurrence runs or skips from committed overlap state.
    RecordCronOccurrence {
        cron: String,
        scheduled_at: Millis,
    },
    /// Resume stores `Entry.at` as the cron's cursor.
    SetCronPaused {
        cron: String,
        paused: bool,
    },
    /// Reserve missing placements in the same transaction that checks the bounds.
    PlanMachines {
        by: TokenId,
        plan: PlacementRequest,
        nonce: Uuid,
    },
    /// Issue and bind a one-use invitation to a previously approved placement.
    ClaimPlacement {
        claim: PlacementClaim,
        id: TokenId,
        #[serde(with = "hex_bytes")]
        hash: Vec<u8>,
        grant: TokenGrant,
    },
    /// (M0) `hash` is SHA-256 of the token secret; `expires_at` absolute, leader-stamped.
    PutToken {
        id: TokenId,
        hash: Vec<u8>,
        expires_at: Option<Millis>,
        uses_left: Option<u32>,
        grant: TokenGrant,
    },
    /// (M0)
    RevokeToken {
        id: TokenId,
    },
    /// Bumps the generation of every pod that references the secret (rule "Secrets").
    PutSecret {
        name: String,
        ciphertext: Vec<u8>,
        /// Keyed digest for suppressing identical writes.
        #[serde(with = "hex_bytes")]
        digest: Vec<u8>,
        /// (1.2.12) For the rollouts with steps that the new value starts, once every machine
        /// knows them: each app has a token derived from it.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        token: Option<PreviewToken>,
    },
    /// (M0) Deleting a secret still referenced by a pod is `conflict`.
    DeleteSecret {
        name: String,
    },
    /// (M0) `seq` and `ts` (= `Entry.at`) are assigned by apply.
    AppendEvent {
        event_type: String,
        data: Value,
    },
    WebhookProtocol {
        action: WebhookCommand,
    },
    /// Drops idempotency rows older than `Entry.at - 24h`.
    ExpireIdempotency,
    /// Start or stop the app.
    SetStopped {
        app: String,
        stopped: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        observed_at: Option<LogIndex>,
    },
    SetMaxRuntime {
        app: String,
        activation: LogIndex,
        max_runtime: Option<Millis>,
    },
    ExpireApp {
        app: String,
        activation: LogIndex,
        expires_at: Millis,
    },
    /// Restart the app at the current revision.
    Restart {
        app: String,
        observed_at: Option<LogIndex>,
        /// (1.2.12) For the rollout with steps that this starts when the version had failed, once
        /// every machine knows them.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        token: Option<PreviewToken>,
    },
    /// One v3 desired-state write, with an optional reviewed dependency fingerprint.
    DeployResources {
        batch: DeploymentBatch,
    },
    RollbackApp {
        app: String,
        revision: u64,
        expected_revision: Option<u64>,
    },
    DisconnectApp {
        id: String,
        expected_version: Option<u64>,
    },
    /// Removal of an app (P2) or of another declaration (its package).
    RemoveDecl {
        kind: DeclKind,
        id: String,
        expected_revision: Option<u64>,
    },
    // extend here: P1 (credentials, `state/tokens.rs`)
    ConfirmToken {
        id: TokenId,
        by: TokenId,
    },
    ExpirePendingTokens {
        now: Millis,
    },
    // extend here: P0/P6/P10 (cluster settings, `state/cluster_config.rs::set`)
    SetClusterConfig {
        key: String,
        value: Value,
    },
    /// (1.2.4) `state/update.rs`.
    Update {
        op: UpdateOp,
    },
    // extend here: P6 (machines, `state/drain.rs`, `state/shortage.rs`, `state/machines.rs`)
    UpdateMachineFacts {
        machine: MachineId,
        facts: MachineFacts,
        reserve: Reserve,
    },
    StartDrain {
        machine: MachineId,
        deadline: Option<Millis>,
    },
    FinishDrain {
        machine: MachineId,
        outcome: DrainOutcome,
        message: Option<String>,
    },
    /// `id`: the episode (`None` for `Open`). `payload`: `{"zone_key"}` for `Open`; for the
    /// emitting ops `{"data", "raw", "seen", "repeat_ms"}` (`state::shortage`).
    Shortage {
        op: ShortageOp,
        id: Option<u64>,
        payload: Value,
    },
    /// `apply` renders `machine.idle` itself.
    IdleEpisode {
        machines: Vec<MachineId>,
        op: EpisodeOp,
    },
    // extend here: P7 (volumes, `state/volumes.rs`)
    VolumeRequest {
        volume_id: String,
        op: VolumeOp,
        payload: Value,
    },
    VolumeAnswer {
        volume_id: String,
        answer: VolumeAnswer,
    },
    ClaimEbs {
        machine: MachineId,
        request_id: String,
        external_id: String,
    },
    AnswerVolumeRequest {
        actor: TokenId,
        request_id: String,
        answer: VolumeReply,
    },
    RemoveRetainedVolume {
        actor: TokenId,
        volume_id: String,
    },
    LocalDiskDeleted {
        machine: MachineId,
        volume_id: String,
    },
    // extend here: P8 (handlers, `state/handlers.rs`)
    StartHandlerRun {
        app: String,
        event_seq: u64,
        job: String,
        key: HandlerRunKey,
    },
    /// Apply rechecks queue order and episode validity before consuming the sealed key.
    DispatchEventJob {
        run: JobRunId,
        attempt: u32,
        machine: Option<MachineId>,
        key: Option<HandlerRunKey>,
    },
    CancelRun {
        run: JobRunId,
    },
    FenceResponders,
    /// Carry infrastructure callers through the same commit as their mutation.
    InfrastructureAction {
        caller: TokenId,
        command: Box<Command>,
    },
    AckHandler {
        app: String,
        seq: u64,
        outcome: HandlerOutcome,
    },
    // extend here: P10 (usage, `state/usage.rs`)
    RecordUsage {
        reports: Vec<UsageReport>,
    },
    /// (1.2.3) Seals what accumulated since the last seal into delivery batches of at most
    /// `batch_records` records (`usage::seal`). Proposed by the leader every `every`.
    SealUsage {
        batch_records: u32,
    },
    /// (1.2.3) Batches the receiver acknowledged (`usage::deliver`): deleted from the outbox,
    /// their resources free for a new record. With `set_error`, `last_error` replaces the
    /// committed one. `failing` announces `usage.delivery_failing` once.
    AckUsage {
        seqs: Vec<u64>,
        #[serde(default)]
        set_error: bool,
        #[serde(default)]
        last_error: Option<String>,
        #[serde(default)]
        failing: Option<UsageFailing>,
    },
    // extend here: P3 (app runtime, `state/rollout.rs`)
    SetRolloutState {
        app: String,
        pod: String,
        generation: u64,
        state: String,
        message: Option<String>,
    },
    /// What a machine reported about the current allocation of one app pod, beyond the
    /// committed status: the status name and its reason (`state/rollout.rs`, `pod_detail`).
    RecordPodDetail {
        instance: InstanceId,
        generation: u64,
        machine: MachineId,
        allocated_at: LogIndex,
        status: InstanceStatus,
        message: Option<String>,
    },
    /// (Decision 55) Machine `machine` reports that its resolver and proxy send no new
    /// connection to a pod withdrawn at or before view index `index` (`state/alloc.rs`, the
    /// stop gate).
    RecordViewLoaded {
        machine: MachineId,
        index: LogIndex,
    },
    /// (Decision 55) The leader passes the stop gates of these allocations: 5 s went by since
    /// the withdrawal, or every machine it waits for reported (a suspected one is not waited
    /// for).
    PassStopGates {
        allocations: Vec<PodStartReceipt>,
    },
    // end of 1.1.0 commands
    // 1.2.1 certificates (`state/certificates.rs`)
    /// Stores an uploaded certificate. `row.key` is already sealed with the data key.
    /// Answers [`Outcome::Certificate`].
    PutCertificate {
        row: CertificateRow,
    },
    /// Removes a stored certificate; without `force`, refused while a route depends on it.
    DeleteCertificate {
        id: String,
        force: bool,
    },
    /// Proposed by the leader's expiry task: announce the `days` threshold (30, 14, 7, 1, 0)
    /// once.
    CertificateExpiry {
        id: String,
        days: u32,
    },
    // end of 1.2.1 commands
    // 1.2.3 label quotas (`state/quota.rs`)
    /// Replaces the whole quota of the label pair `key=value` (`value` `*`: every value of the
    /// key without its own); `None` is unlimited.
    SetQuota {
        key: String,
        value: String,
        cpu_milli: Option<u64>,
        memory_bytes: Option<u64>,
        pods: Option<u64>,
        /// (1.3.1) Only once every machine runs 1.3.1 (`state::quota::require`).
        #[serde(default, skip_serializing_if = "Option::is_none")]
        reserved_cpu_milli: Option<u64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        reserved_memory_bytes: Option<u64>,
    },
    /// Answers [`Outcome::Applied`]: whether a quota was removed.
    RemoveQuota {
        key: String,
        value: String,
    },
    /// Adds a link and its token row. Answers [`Outcome::Applied`]: `false` when a link of the
    /// same `code_hash` exists, and then nothing changed.
    PutLink {
        /// `link_<12 hex>`.
        id: String,
        url: String,
        name: Option<String>,
        /// SHA-256 (`link::token::LinkToken::code_hash`).
        #[serde(with = "hex_bytes")]
        code_hash: Vec<u8>,
        /// Sealed with the cluster data key.
        #[serde(with = "hex_bytes")]
        code: Vec<u8>,
        /// Sealed with the cluster data key.
        #[serde(with = "hex_bytes")]
        key: Vec<u8>,
        /// The hash of the token row: 32 random bytes that are the digest of nothing.
        #[serde(with = "hex_bytes")]
        token_hash: Vec<u8>,
        scope: String,
        /// The workloads of a `deploy` link.
        workloads: Vec<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        sandbox: Option<Box<SandboxGrant>>,
    },
    /// What the leader learnt from a link's website; proposed by the leader only. Answers
    /// [`Outcome::Applied`]: `false` when the link is gone.
    SetLinkState {
        id: String,
        state: LinkState,
        /// Why it is failing.
        reason: Option<String>,
        /// `None` keeps the time that is there.
        last_answer_at: Option<Millis>,
        /// The website accepted the link's key: the code is forgotten.
        connected: bool,
    },
    /// Removes a link and its token row. Answers [`Outcome::Applied`]: whether there was one.
    RemoveLink {
        id: String,
    },
    /// 1.2.5: [`Command::Allocate`] for a rollout's replacement while other pods of the app are
    /// being replaced too.
    AllocateSurge {
        instance: InstanceId,
        machine: MachineId,
        generation: u64,
        digest: ImageDigest,
    },
    /// 1.2.5: the stop intent of the outdated pod of a slot with a persistent volume, in a
    /// rollout. Applied only while every other slot serves.
    ReplaceSlot {
        instance: InstanceId,
        generation: u64,
        allocated_at: LogIndex,
    },
    /// Machine `machine` read the platform (`os/architecture`) of the image of its allocation
    /// from the image itself and did not start it: the image is recorded as that platform's
    /// by the allocation's digest (`state/alloc.rs`, `image_platform`), the first answer wins.
    RecordImagePlatform {
        instance: InstanceId,
        generation: u64,
        machine: MachineId,
        allocated_at: LogIndex,
        platform: String,
    },
    /// A machine reports a problem with its ingress. None clears it.
    ReportIngress {
        machine: MachineId,
        reason: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        probe: Option<(LogIndex, bool)>,
    },
    /// The key of the cluster's account at the authority `directory`, and its address once the
    /// authority told it. Answers [`Outcome::Applied`]: `false` when another key was first.
    PutAcmeAccount {
        directory: String,
        key: crate::state::automatic::Sealed,
        fingerprint: String,
        url: Option<String>,
    },
    /// Answers [`Outcome::Applied`]: `false` when the change no longer fits the domain's row.
    AutomaticCertificate {
        domain: String,
        change: crate::state::automatic::CertificateChange,
    },
    /// The leader creates a single signing authority for internal domains.
    SetInternalRoot {
        root: crate::state::automatic::NewRoot,
    },
    /// 1.2.6: the secret behind the keys between the machines (`state/pairs.rs`), sealed with the
    /// data key; proposed by the leader only. Answers [`Outcome::Applied`]: `false` when there is
    /// one.
    CreatePairSecret {
        id: String,
        sealed: Vec<u8>,
    },
    /// Why no machine was added for the open shortage `id` (`state/shortage.rs`). Answers
    /// [`Outcome::Applied`]: `false` when that is what it already says.
    ShortageFailed {
        id: u64,
        message: String,
    },
    /// Every job with the built-in image `image` ([`crate::builtin`]) runs `reference` from now
    /// on; proposed by the leader only. Answers [`Outcome::Applied`]: whether one had another.
    MoveBuiltinImage {
        image: String,
        reference: String,
    },
    /// Several independent commands in one log entry (a scheduler pass's placements, one
    /// status report): `apply` runs and checks each exactly as if it were its own entry, in
    /// order, and a rejected one changes nothing while the others still apply. Answers
    /// [`Outcome::Batch`], one response per command. Never nested; at most
    /// [`MAX_BATCH`] commands.
    Batch {
        commands: Vec<Command>,
    },
    /// Retain the single-use automatic invitation's eligibility. A worker-only
    /// narrowing uses the original RegisterMachine command.
    RegisterAutomaticMachine {
        install_id: Uuid,
        token: TokenId,
        info: MachineInfo,
        recipient_key: String,
    },
    /// Only binding information travels in the log. The reservation's log index
    /// is the first single-use exchange generation.
    ReserveController {
        id: MachineId,
        install_id: Uuid,
        recipient_key: String,
        membership_idx: Option<LogIndex>,
        disk_bytes: u64,
    },
    ClaimController {
        id: MachineId,
        install_id: Uuid,
        recipient_key: String,
        generation: LogIndex,
    },
    /// A renewal using the controller certificate closes the retry window.
    ConfirmController {
        id: MachineId,
        recipient_key: String,
        generation: LogIndex,
    },
    /// 1.2.12: another share of the visitors gets the new version, in a rollout with steps
    /// (`state/steps.rs`). A promote answers [`Outcome::Rollout`].
    SetShare {
        app: String,
        pod: String,
        change: ShareChange,
    },
    /// 1.2.12: the version before was kept long enough after everybody got the new one: its pods
    /// stop. `at` names the rollout's last change of the share. Proposed by the leader only.
    EndKept {
        app: String,
        pod: String,
        at: LogIndex,
    },
    /// 1.2.12: deploys the app of `batch` as a new version, even when it differs in nothing from
    /// revision `revision`, which the app must still have.
    Redeploy {
        batch: DeploymentBatch,
        revision: u64,
    },
    /// 1.3.1: the update to `generation` goes on in a slot with a disk (`state/disk_slots.rs`).
    /// Proposed by the leader only, for a slot that has a row.
    DiskSlot {
        instance: InstanceId,
        generation: u64,
        step: DiskStep,
    },
}

/// (1.3.1) How the update of a slot with a disk goes on ([`Command::DiskSlot`]). Apply checks
/// everything again.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DiskStep {
    /// It is this slot's turn: its machine downloads the new image while the old pod serves.
    Fetch,
    /// The new version works there.
    Passed,
}

/// (1.2.12) Why the share of a rollout with steps changes ([`Command::SetShare`]).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "by", rename_all = "snake_case")]
pub enum ShareChange {
    /// Somebody said so: to the next step, whose clock then runs, or to a share that stays until
    /// the next promote. `from`: the share the caller saw.
    Promote { to: Option<u32>, from: Option<u32> },
    /// The step that began at entry `at` is over. The leader saw every ingress machine in
    /// `ingress` finish observing `wave`; apply checks everything else again.
    Time {
        at: LogIndex,
        wave: TrialWave,
        ingress: Vec<MachineId>,
    },
}

/// (1.2.12) Opens the new version of an app to whoever has it (`nca-preview`), 128 random bits in
/// hex: never printed.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(transparent)]
pub struct PreviewToken(pub String);

impl fmt::Debug for PreviewToken {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("PreviewToken")
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum InstallationLayout {
    Small,
    Resilient,
    External,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlacementRequest {
    pub layout: InstallationLayout,
    pub zones: Vec<String>,
    pub budget: u64,
    pub predecessor: Option<MachineId>,
    pub expires_in: Option<Millis>,
}

/// Public launch instructions. They never convey join authority by themselves.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct LaunchPlacement {
    pub reservation: Uuid,
    pub zone: String,
    pub profile: String,
    pub predecessor: Option<MachineId>,
    pub expires_at: Millis,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlacementClaim {
    pub reservation: Uuid,
    pub instance_id: String,
}

/// The authority granted by a token. Only setup and cluster links issue active grants.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TokenGrant {
    pub scope: crate::contract::wire::Scope,
    pub state: TokenState,
    pub labels: Labels,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sandbox: Option<Box<SandboxGrant>>,
    pub created_by: Option<TokenId>,
    /// Two-step issuance: the token is `inactive` until confirmed or this time passes.
    pub pending_until: Option<Millis>,
    /// The issuance response, sealed with the data key, replayed to the same caller only.
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        with = "opt_hex_bytes"
    )]
    pub sealed_response: Option<Vec<u8>>,
}

impl TokenGrant {
    pub fn active(scope: crate::contract::wire::Scope, labels: Labels) -> Self {
        Self {
            scope,
            state: TokenState::Active,
            labels,
            sandbox: None,
            created_by: None,
            pending_until: None,
            sealed_response: None,
        }
    }
}

impl fmt::Debug for TokenGrant {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("TokenGrant")
            .field("scope", &self.scope)
            .field("state", &self.state)
            .field("labels", &self.labels)
            .field("created_by", &self.created_by)
            .field("pending_until", &self.pending_until)
            .field(
                "sealed_response",
                &self.sealed_response.as_ref().map(|_| ".."),
            )
            .finish()
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TokenState {
    Active,
    Inactive,
}

/// (1.2.5) Where a cluster link stands.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LinkState {
    /// The website has not accepted the link's key yet.
    Connecting,
    /// The last call was answered.
    Connected,
    /// The last call failed; the reason says how.
    Failing,
}

impl LinkState {
    pub fn as_str(self) -> &'static str {
        match self {
            LinkState::Connecting => "connecting",
            LinkState::Connected => "connected",
            LinkState::Failing => "failing",
        }
    }

    pub fn parse(s: &str) -> Option<LinkState> {
        [Self::Connecting, Self::Connected, Self::Failing]
            .into_iter()
            .find(|state| state.as_str() == s)
    }
}

// ───────────────────── 1.2.1 certificates (plans/1.2.1/implementation.md) ─────────────────────

/// What a stored certificate is, without its chain or key: the input of
/// `certificates::select::select` and the basis of every read.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CertificateMeta {
    /// First 12 lowercase hex characters of SHA-256 over the leaf DER.
    pub id: String,
    /// DNS subject alternative names, lowercased, deduplicated and sorted; may hold
    /// `*.example.com`.
    pub domains: Vec<String>,
    /// Organization of the issuer, or its common name.
    pub issuer: String,
    /// `rsa-2048`, `rsa-3072`, `rsa-4096`, `ecdsa-p256`, `ecdsa-p384` or `ed25519`.
    pub key_type: String,
    pub not_before: Millis,
    pub not_after: Millis,
    pub created_at: Millis,
}

/// One row of the `certificate` table, as `PutCertificate` commits it. `Debug` leaves the
/// sealed key out.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CertificateRow {
    pub id: String,
    /// SHA-256 of the leaf DER.
    #[serde(with = "hex_bytes")]
    pub fingerprint: Vec<u8>,
    /// Sorted, as in [`CertificateMeta::domains`]; a JSON array in the table.
    pub domains: Vec<String>,
    pub issuer: String,
    pub key_type: String,
    pub not_before: Millis,
    pub not_after: Millis,
    pub created_at: Millis,
    /// PEM, leaf first, then intermediates in order; public.
    pub chain: String,
    /// PKCS#8 PEM sealed with the data key.
    #[serde(with = "hex_bytes")]
    pub key: Vec<u8>,
    /// Smallest day threshold already announced by `CertificateExpiry`.
    pub warned: Option<u32>,
}

impl CertificateRow {
    pub fn meta(&self) -> CertificateMeta {
        CertificateMeta {
            id: self.id.clone(),
            domains: self.domains.clone(),
            issuer: self.issuer.clone(),
            key_type: self.key_type.clone(),
            not_before: self.not_before,
            not_after: self.not_after,
            created_at: self.created_at,
        }
    }
}

impl fmt::Debug for CertificateRow {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("CertificateRow")
            .field("id", &self.id)
            .field("domains", &self.domains)
            .field("issuer", &self.issuer)
            .field("key_type", &self.key_type)
            .field("not_before", &self.not_before)
            .field("not_after", &self.not_after)
            .field("created_at", &self.created_at)
            .field("key", &"..")
            .field("warned", &self.warned)
            .finish_non_exhaustive()
    }
}

/// Sorted by kind and id. All declarations use the same normalized spec and pin envelope.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct DeploymentBatch {
    pub actor: TokenId,
    pub resources: Vec<(DeclKind, AppDecl)>,
    pub positions: Vec<usize>,
    pub adopt: Vec<String>,
    pub expected: Option<BTreeMap<String, Value>>,
    /// EDGE-024: the disks of the machines storing a `local` persistent volume that this
    /// deploy grows, as they reported them just before the proposal. Apply refuses a growth
    /// beyond them; a machine missing here is held to its accounted disk only.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub measured: Vec<MeasuredVolume>,
    /// The exact provider inputs checked against EC2 before proposing a zone policy.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub zone_check: Option<ZoneCheck>,
    /// (1.2.12) By app: the token of the rollout that its new version starts, for an app that
    /// declares `rollout`.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub tokens: BTreeMap<String, PreviewToken>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ZoneCheck {
    pub zones: Vec<String>,
    pub subnets: Vec<String>,
}

/// EDGE-024: what one machine reported (`GET /peer/v1/volumes/usage`) of a `local` persistent
/// volume that a deploy grows.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct MeasuredVolume {
    pub app: String,
    pub volume: String,
    pub machine: MachineId,
    /// Copies of the volume on the machine: one per slot stored there.
    pub copies: u64,
    /// Bytes all those copies hold together.
    pub held_bytes: u64,
    /// Free bytes of the file system holding them.
    pub free_bytes: u64,
}

// extend here: P2
/// One app in a [`DeploymentBatch`]: the normalized declaration and its image pins.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AppDecl {
    pub id: String,
    pub declared: Value,
    #[serde(with = "hex_bytes")]
    pub normalized_hash: Vec<u8>,
    /// Image string as declared -> pin.
    pub images: BTreeMap<String, ImagePin>,
    /// The request's index of each sorted `handlers` and `routes` entry: errors found in
    /// apply name the request's index.
    #[serde(default)]
    pub order: crate::contract::normalize::RequestOrder,
}

/// Change-map 2.5: a freshly resolved digest reference, or "keep the stored pin".
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum ImagePin {
    Resolved {
        reference: String,
        /// `None` when the registry supplied no architecture list.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        architectures: Option<Vec<String>>,
    },
    Reuse,
}

/// One pinned image as stored in the `resolved_images` columns of `app_decl` and
/// `declaration_revision` (change-map 2.5): `{"<image string>": {"ref": "<repo@sha256:..>",
/// "platforms": ["amd64", "arm64"]}}`. The scheduler reads the platforms from here; the API's
/// `Revision.resolved_images` shows only `ref`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct StoredPin {
    #[serde(rename = "ref")]
    pub reference: String,
    /// `None` (no `platforms` key): the registry did not say. Such an image is placed by the
    /// platform a machine read from it once one pulled it (`state::read::image_platforms_of`),
    /// and before that anywhere, where a machine of another platform refuses to start it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub platforms: Option<Vec<String>>,
}

/// The `resolved_images` map of one declaration: image string as declared -> pin.
pub type StoredPins = BTreeMap<String, StoredPin>;

/// What an image registry says about one image reference (`ContainerRuntime::inspect_image`).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ResolvedImage {
    pub digest: ImageDigest,
    /// Architectures of the image's Linux platforms (`amd64`, `arm64`, ...), sorted; empty
    /// when the registry named none: not known, never "any".
    pub platforms: Vec<String>,
}

/// A row of `app_decl`: the stored normalized declaration of one app (form).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AppDeclRow {
    pub app: String,
    pub incarnation: u64,
    pub declared: Value,
    pub normalized_hash: Vec<u8>,
    pub resolved_images: StoredPins,
    /// Cluster revision of the commit that wrote this declaration.
    pub revision: u64,
}

/// A row of `declaration_revision`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct DeclRevisionRow {
    pub kind: String,
    pub resource_id: String,
    pub revision: u64,
    pub spec: Value,
    pub resolved_images: StoredPins,
    pub created_at: Millis,
}

/// One target of a `deployment` row: the app generation a deployment committed.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct DeploymentTarget {
    pub app: String,
    pub incarnation: u64,
    /// Missing for imported pre-activation deployment history.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub activation: Option<LogIndex>,
    /// The app's pod generation after the commit (0 for a handler-only app).
    pub generation: u64,
    /// (1.3.1) A restart that made no generation: every pod that was placed before this entry
    /// starts again with the version it has.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub renewed: Option<LogIndex>,
}

/// `decl.kind` (and `RemoveDecl` of an app).
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeclKind {
    Sandboxes,
    App,
    Cron,
    Webhook,
    /// The cluster's bounds on the number of workers (one per cluster).
    MachineScale,
    /// (1.2.3) Where usage records are posted (one per cluster).
    UsageWebhook,
    /// (1.2.4) Whether the cluster updates itself, and from where (one per cluster).
    Updates,
}

impl DeclKind {
    pub fn as_str(self) -> &'static str {
        match self {
            DeclKind::App => "app",
            DeclKind::Cron => "cron",
            DeclKind::Webhook => "webhook",
            DeclKind::MachineScale => "machine_scale",
            DeclKind::UsageWebhook => "usage_webhook",
            DeclKind::Updates => "updates",
            DeclKind::Sandboxes => "sandboxes",
        }
    }
}

/// (1.2.4) What `Command::Update` does (`state/update.rs`).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "do", rename_all = "snake_case")]
pub enum UpdateOp {
    /// Starts the check schedule of a new cluster.
    Schedule,
    /// A check of the source; it starts the update when it found one.
    Checked { by_hand: bool, found: UpdateFound },
    /// `machine` moves now, if a controller moves alone and at most `limit` workers move.
    Go {
        machine: MachineId,
        version: String,
        limit: u64,
    },
    /// `machine` is an active member on `version`.
    Runs { machine: MachineId, version: String },
    /// The try `attempt` of `machine` failed.
    Failed {
        machine: MachineId,
        attempt: u64,
        reason: String,
    },
    /// Ends the update when every joined machine runs the target.
    Settle,
}

/// (1.2.4) What a check of the release source found.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "result", rename_all = "snake_case")]
pub enum UpdateFound {
    Offer {
        version: String,
        updates_from: Vec<String>,
        release: crate::update::SignedRelease,
        /// The leader at the time: it moves last.
        leader: Option<MachineId>,
    },
    UpToDate {
        version: String,
    },
    Refused {
        version: Option<String>,
        message: String,
    },
    Unreachable {
        message: String,
    },
}

// extend here: P6
/// Measured machine facts (change-map 2.7). Each is absent when it could not be measured.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct MachineFacts {
    pub cpu_milli: Option<u64>,
    pub memory_bytes: Option<u64>,
    pub disk_bytes: Option<u64>,
    pub arch: Option<String>,
    pub cloud: Option<String>,
    pub zone: Option<String>,
    pub instance_id: Option<String>,
    pub instance_type: Option<String>,
    /// "ready" only after installation. Absent on daemons before 1.3.0.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sandboxes: Option<String>,
}

/// Capacity a machine holds back from pods (`nca join --reserve-*`, `NodeConfig.reserve`).
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct Reserve {
    pub cpu_milli: Option<u64>,
    pub memory_bytes: Option<u64>,
    pub disk_bytes: Option<u64>,
}

impl Reserve {
    /// Each field of `self`, else of `fallback`.
    pub fn or(&self, fallback: &Reserve) -> Reserve {
        Reserve {
            cpu_milli: self.cpu_milli.or(fallback.cpu_milli),
            memory_bytes: self.memory_bytes.or(fallback.memory_bytes),
            disk_bytes: self.disk_bytes.or(fallback.disk_bytes),
        }
    }
}

/// The `reserve` overrides of `POST /v3/local/init` and `/v3/local/join`:
/// CPU in cores, memory and disk in bytes, `null` for the default.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct ReserveRequest {
    pub cpu: Option<f64>,
    pub memory: Option<u64>,
    pub disk: Option<u64>,
}

impl ReserveRequest {
    pub fn to_reserve(&self) -> Result<Reserve> {
        let cpu_milli = match self.cpu {
            None => None,
            Some(c) if c.is_finite() && c >= 0.0 && c <= 1_000_000.0 => {
                Some((c * 1000.0).round() as u64)
            }
            Some(_) => {
                return Err(Error::invalid(
                    "reserve.cpu must be a non-negative number of cores",
                ));
            }
        };
        Ok(Reserve {
            cpu_milli,
            memory_bytes: self.memory,
            disk_bytes: self.disk,
        })
    }
}

/// What a machine measured about itself at its last start (`machine::facts`), sent with its
/// status reports until its committed record carries it (`UpdateMachineFacts`).
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct FactsReport {
    pub facts: MachineFacts,
    pub reserve: Reserve,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DrainOutcome {
    Completed,
    /// Cancelled: the machine left `draining` some other way (reason `cancelled`).
    Reverted,
    /// Evacuation turned unsafe (reason `unsafe`).
    Failed,
    /// The deadline passed with something still on the machine (reason `timeout`).
    TimedOut,
}

/// One step of a shortage episode (`state::shortage`, plan `machines/autoscaling.md`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ShortageOp {
    /// Pods went pending for lack of room: the episode starts (its `pending_since`); no event.
    Open,
    /// `capacity_grace` passed: the first `capacity.needed` of the episode.
    Emit,
    /// Re-emission: the shortage grew (more pods, larger `requested`, a new architecture).
    Grow,
    /// Re-emission: a machine joined and the pods still do not fit.
    Join,
    /// Re-emission: `capacity_repeat` passed since the last one.
    Repeat,
    /// No pod of the episode is left pending for room.
    Close,
}

/// One step of machine idle episodes (`state::shortage`, `machine_idle_episode`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EpisodeOp {
    /// The machines became removable together: `idle_since` is set; no event.
    Open,
    /// `idle_after` passed: the one `machine.idle` of each machine's episode.
    Emit,
    /// The machines are no longer removable: `idle_since` goes back to `None`.
    Close,
}

// extend here: P7
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VolumeOp {
    Create,
    Attach,
    Detach,
    Resize,
    Delete,
}

/// Public callbacks address a single operation. Only a digest of a provider's
/// arbitrary error text enters the replicated log.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum VolumeReply {
    Done {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        initialize_ebs: Option<String>,
        external_id: Option<String>,
        nfs: Option<String>,
        device: Option<String>,
    },
    Failed {
        digest: String,
    },
}

/// A volume handler's answer to the pending request (volume answers).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum VolumeAnswer {
    Ready {
        external_id: Option<String>,
        nfs: Option<String>,
        device: Option<String>,
    },
    Detached,
    Resized,
    Deleted,
    Failed {
        message: String,
    },
}

/// (view section `provisioned_volumes`) One provisioned volume (a persistent slot's disk or a shared
/// export) that a pod on this machine mounts, or that is attached to this machine. The
/// machine mounts it only when [`ViewVolume::mountable_on`] holds; otherwise a pod that needs
/// it waits and shows [`ViewVolume::waiting_reason`].
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ViewVolume {
    pub volume_id: String,
    pub app: String,
    pub name: String,
    pub slot: Option<u32>,
    #[serde(rename = "type")]
    pub kind: String,
    pub backing: String,
    /// Provisioned size; a larger value than the mounted filesystem's means "grow it".
    pub size_bytes: Option<u64>,
    pub external_id: Option<String>,
    pub nfs: Option<String>,
    pub device: Option<String>,
    /// `provisioned_volume.state` (`pending`, `creating`, `attaching`, `available`, `detaching`,
    /// `detached`, `resizing`, `deleting`, `failed`).
    #[serde(default)]
    pub state: String,
    /// The machine a persistent disk is attached (or being attached) to.
    #[serde(default)]
    pub machine: Option<MachineId>,
    /// The handler's failure text.
    #[serde(default)]
    pub message: Option<String>,
    /// Original create request for an attested EBS disk. Empty means permanently mount-only.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ebs_create: Option<String>,
    /// (1.1.0, usage) A shared volume declared without a size is charged the bytes it holds
    /// (plan `cluster/usage.md`, Disk): this machine is the one that measures them at every
    /// usage settle (one machine per volume, so a volume mounted on several machines is
    /// counted once).
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub measure: bool,
}

impl ViewVolume {
    /// `pgdata-0` for a persistent slot, `pgdata` for a shared volume.
    pub fn display_name(&self) -> String {
        match self.slot {
            Some(s) => format!("{}-{s}", self.name),
            None => self.name.clone(),
        }
    }

    /// Whether `machine` may mount it now: a persistent disk attached there and answered
    /// `ready`, or a shared export answered `ready` (any machine).
    pub fn mountable_on(&self, machine: MachineId) -> bool {
        let usable = matches!(self.state.as_str(), "available" | "resizing");
        match self.slot {
            Some(_) => usable && self.machine == Some(machine) && self.external_id.is_some(),
            None => usable && self.nfs.is_some(),
        }
    }

    /// Why a pod on `machine` cannot mount it yet (`None`: it can).
    pub fn waiting_reason(&self, machine: MachineId) -> Option<String> {
        if self.mountable_on(machine) {
            return None;
        }
        let name = self.display_name();
        let elsewhere = self.machine.filter(|m| *m != machine);
        Some(match (self.state.as_str(), elsewhere) {
            ("failed", _) => format!(
                "volume {name} failed: {}",
                self.message
                    .as_deref()
                    .unwrap_or("the volume handler reported a failure")
            ),
            ("creating", _) => {
                format!("waiting for volume {name}: volume.create sent, no answer yet")
            }
            ("attaching", _) => {
                format!("waiting for volume {name}: volume.attach sent, no answer yet")
            }
            ("resizing", _) | ("available", Some(_)) | ("detaching", _) => match elsewhere {
                Some(m) => format!("waiting for volume {name} to be detached from machine {m}"),
                None => format!("waiting for volume {name} to be detached"),
            },
            ("deleting", _) => format!("volume {name} is being deleted"),
            ("detached", _) => format!("waiting for volume {name} to be attached"),
            _ => format!("waiting for volume {name} to be created"),
        })
    }
}

// extend here: P8
/// The per-run handler key: only the hash is stored in the token row; the secret travels
/// sealed with the data key so only controllers can open it.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HandlerRunKey {
    pub token: TokenId,
    #[serde(with = "hex_bytes")]
    pub hash: Vec<u8>,
    #[serde(with = "hex_bytes")]
    pub sealed: Vec<u8>,
}

/// Never prints the key material.
impl fmt::Debug for HandlerRunKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("HandlerRunKey")
            .field("token", &self.token)
            .finish_non_exhaustive()
    }
}

/// How a handler run ended (`AckHandler`, `state/handlers.rs`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HandlerOutcome {
    /// An attempt exited 0: the event is delivered and the cursor passes it.
    Succeeded,
    /// No more attempts (the event no longer applies, 10 attempts, or the handler is gone):
    /// the delivery is `failed` and the cursor passes it.
    GaveUp,
    /// The app was stopped: the run is stopped and the event is delivered again in a new
    /// run once the app is started.
    Stopped,
}

// extend here: P10
/// One worker's cumulative usage rows (change-map 2.7); apply keeps the max `seq` per machine.
///
/// `rows` are cumulative day totals (each column only grows for one key), so a duplicate,
/// retried or out-of-order report changes nothing: apply skips a `seq` it has seen and keeps
/// the larger value of every column. `meters` lists every allocation the machine meters
/// (open ones, and closed ones until a report naming their close was committed): how far
/// each is metered, for the leader's fill when the machine is removed, and its lifetime
/// totals, for `CronRun.usage`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UsageReport {
    pub machine: MachineId,
    pub seq: u64,
    pub rows: Vec<UsageRow>,
    #[serde(default)]
    pub meters: Vec<UsageMeter>,
    /// (1.2.3) The metering the rows belong to: the `since` of the `UsageWebhook` the machine
    /// metered for (cluster clock). Apply takes the rows only while that webhook is deployed.
    #[serde(default)]
    pub since: Option<Millis>,
    /// (1.2.3) The machine's usage clock at this settle (wall clock plus
    /// `usage_clock_offset_ms`): the rows and meter totals count every open meter up to it, so
    /// a record its usage goes in ends there (`state::usage::seal`); once committed, rows of
    /// days that ended before it no longer change.
    #[serde(default)]
    pub settled_ms: Millis,
}

/// One metered allocation (or the machine's own capacity, `kind: "machine"`) as of a report.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct UsageMeter {
    /// `"<instance>@<generation>@<allocated_at>"` ([`usage_meter_id`]), or `"machine"`.
    pub id: String,
    pub kind: String,
    pub resource_id: String,
    pub labels: Labels,
    pub machine_labels: Labels,
    /// Reservation (or, for the machine, allocatable capacity).
    pub cpu_milli: u64,
    pub memory_bytes: u64,
    /// The cron run an attempt belongs to.
    pub run: Option<String>,
    /// Wall-clock UTC ms up to which this meter is settled.
    pub settled_ms: Millis,
    pub closed: bool,
    /// Lifetime totals of this meter (`day`, `kind`, ids and labels unused).
    pub totals: UsageRow,
    /// `kind: "volume"` (no allocation; `resource_id` is the `volume_id` of a shared volume
    /// declared without a size): the bytes the volume holds, measured by the reporting machine
    /// at `settled_ms`. Apply charges the volume this size from then on.
    pub measured_bytes: Option<u64>,
    /// (1.1.0) The committed stop (leader wall clock, ms) this machine reconciled the meter to:
    /// the cluster released the allocation without the machine confirming it (the machine
    /// was unreachable, or never acknowledged the placement), so its reserved time ends there
    /// whatever the machine measured later (`ReportAck::stops`).
    pub stop: Option<Millis>,
}

/// The `kind` of a [`UsageMeter`] that carries a volume measurement instead of a meter.
pub const USAGE_VOLUME_MEASUREMENT: &str = "volume";

/// The meter id of one allocation; the same on the worker and in apply.
pub fn usage_meter_id(instance: &InstanceId, generation: u64, allocated_at: LogIndex) -> String {
    format!("{instance}@{generation}@{allocated_at}")
}

/// The quantity columns of usage, in one place: [`UsageRow`]'s fields, [`USAGE_COLUMNS`]
/// (the columns of `usage_days`, the keys of a delivered record's `usage`) and the
/// conversions between them are all generated from this one list. A new quantity is one more
/// name here and its `INTEGER NOT NULL DEFAULT 0` column in `usage_days` (`state/schema.rs`;
/// `usage` checks at compile time that the schema has every column).
macro_rules! usage_row {
    ($($q:ident),* $(,)?) => {
        /// One `usage_days` row (plan `cluster/usage.md`), as a worker reports it: cumulative
        /// day totals of one key.
        #[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
        #[serde(default)]
        pub struct UsageRow {
            pub day: String,
            pub kind: String,
            pub resource_id: String,
            pub labels: Labels,
            pub machine_labels: Labels,
            $(pub $q: u64,)*
            /// (1.2.3) The settle that last changed this row on its machine. Apply skips a row
            /// whose settle the cluster already committed: it holds nothing new.
            pub seq: u64,
        }

        /// The quantity columns, in the order of [`UsageQuantities`].
        pub const USAGE_COLUMNS: &[&str] = &[$(stringify!($q)),*];

        impl UsageRow {
            /// The quantities in [`USAGE_COLUMNS`] order.
            pub fn quantities(&self) -> UsageQuantities {
                [$(self.$q),*]
            }
            /// Sets every quantity from [`USAGE_COLUMNS`] order.
            pub fn set_quantities(&mut self, q: UsageQuantities) {
                let [$($q),*] = q;
                $(self.$q = $q;)*
            }
        }
    };
}

usage_row!(
    pod_ms,
    cpu_reserved_core_ms,
    cpu_used_core_ms,
    cpu_burst_core_ms,
    memory_reserved_mib_ms,
    memory_used_mib_ms,
    memory_burst_mib_ms,
    disk_mib_ms,
    ingress_bytes,
    egress_bytes,
    private_bytes,
);

/// How many quantity columns there are.
pub const USAGE_COLUMN_COUNT: usize = USAGE_COLUMNS.len();
/// One value per quantity column, in [`USAGE_COLUMNS`] order.
pub type UsageQuantities = [u64; USAGE_COLUMN_COUNT];

/// (1.2.3) `usage.delivery_failing`: the batch that has gone longest without an
/// acknowledgement, since when, and the last reason.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UsageFailing {
    pub batch: String,
    pub since: Millis,
    pub error: String,
}

/// Most commands one [`Command::Batch`] carries: an entry stays small enough to replicate
/// and apply well inside a heartbeat-sized budget.
pub const MAX_BATCH: usize = 64;

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum WebhookCommand {
    Fence {
        term: u64,
    },
    Claim {
        position: WebhookPosition,
        event: u64,
    },
    Skip {
        position: WebhookPosition,
        through: u64,
    },
    Complete {
        position: WebhookPosition,
        token: LogIndex,
        event: u64,
        dead_letter: Option<DeadLetter>,
    },
    Trim {
        cutoff: Millis,
    },
    /// (1.1.0, P5) A granted attempt failed and will be retried: its reason goes into the
    /// replicated delivery log (`webhooks.deliveries`); the cursor does not move. `error`
    /// never holds the signing secret.
    Attempt {
        position: WebhookPosition,
        token: LogIndex,
        event: u64,
        error: String,
    },
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct WebhookPosition {
    pub webhook: String,
    pub revision: u64,
    pub cursor: u64,
    pub term: u64,
}

/// Private leader-task outcome. The signing secret stays encrypted until the HTTP attempt.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct WebhookGrant {
    pub token: LogIndex,
    pub webhook: Webhook,
    pub event: Event,
    pub encrypted_secret: Vec<u8>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DeadLetter {
    pub seq: u64,
    pub attempts: u32,
    pub error: String,
}

/// (M0) Which cron occurrence a job run belongs to.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CronOccurrenceRef {
    pub cron: String,
    pub scheduled_at: Millis,
}

/// What a committed entry returns to its proposer. `apply` never fails the log: a rejected
/// command commits as `Err` and changes nothing.
pub type Response = std::result::Result<Outcome, Error>;

/// (M0) Successful results of `apply`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Outcome {
    Sandbox {
        sandbox: Box<SandboxRecord>,
    },
    Done,
    Placements {
        placements: Vec<LaunchPlacement>,
    },
    /// `RegisterMachine`: the identity (same on retry, rule "Join").
    Machine {
        id: MachineId,
        block: Ipv4Net,
    },
    /// `AppendEvent`.
    Event {
        seq: u64,
    },
    WebhookGranted {
        grant: Box<WebhookGrant>,
    },
    /// `RecordStatus` or `Release` whose generation/machine is stale: ignored, nothing changed.
    Ignored,
    /// (1.2.2) `WakeApp`.
    Wake {
        result: WakeResult,
    },
    /// Replay of an idempotent write (any PUT, POST or DELETE with `Idempotency-Key`): the
    /// stored response for this key, checked inside `apply`, so a duplicated proposal
    /// changes nothing and returns what the first one returned.
    Replayed {
        response: Value,
    },
    // extend here: 1.1.0 outcomes (change-map 2.3)
    /// Deployment or rollback result.
    Deployment {
        deployment: Value,
    },
    /// (1.2.12) `SetShare` by a promote: the rollout as it is after this entry
    /// (`wire::RolloutStatus`).
    Rollout {
        rollout: Value,
    },
    /// `RemoveDecl`.
    Removed {
        revision: u64,
        removed: bool,
    },
    /// `VolumeAnswer` and other answers matched against a pending request: `false` = stale.
    Applied {
        applied: bool,
    },
    /// `Shortage { op: Open }`: the episode id.
    ShortageId {
        id: u64,
    },
    /// `StartHandlerRun`: the run id.
    HandlerRun {
        run: String,
    },
    /// (P5) A `PutSecret`: the version after this entry, when it was last changed, and
    /// whether this entry changed it (`false`: identical value, nothing written).
    Secret {
        version: u64,
        updated_at: Millis,
        changed: bool,
        /// (1.2.12) The apps whose version before goes on with an older value.
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        old_value_in: Vec<String>,
    },
    // end of 1.1.0 outcomes
    /// (1.2.1) `PutCertificate`: the stored ID, whether this entry stored it (`false`: the
    /// identical certificate was already stored), and the IDs it replaced.
    Certificate {
        id: String,
        created: bool,
        replaced: Vec<String>,
    },
    /// `Batch`: the response of each command, in order.
    Batch {
        results: Vec<Response>,
    },
}

/// (1.2.2) What `WakeApp` did: `Started` raised the count from zero to one, `Running` found
/// pods already wanted; the others start nothing.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WakeResult {
    Started,
    Running,
    /// The app is stopped.
    Stopped,
    /// The app's activation ended at its `max_runtime`.
    Expired,
    /// No such app, or its scale is not `Autoscale` with `min == 0`.
    NotWakeable,
    /// (1.2.3) One more pod would take a label group of the app over its quota.
    OverQuota,
    /// (1.3.1) It doesn't sleep. An update is replacing its pod, so another one comes in a moment
    /// ([`crate::state`], `disk_slots`).
    Switching,
    /// (1.3.1) As `Running`, and the pod that comes belongs to an update of an app with a disk.
    Updating,
}

/// Operator state of a machine (rule "Machine state"). Removal deletes the row.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OperationalState {
    Active,
    Cordoned,
    Draining,
    Leaving,
}

/// The eleven instance states of the SDK reference. Observed on the machine; `apply`
/// commits only `scheduled`, `ready` (from `Ready`/`Running`) and `failed` to the
/// `allocation.status` column.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum InstanceStatus {
    Pending,
    Scheduled,
    PullingImage,
    Starting,
    Ready,
    Running,
    Draining,
    Stopping,
    Stopped,
    Failed,
    Unknown,
}

/// `allocation.state`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AllocationState {
    Active,
    Stopping,
}

/// `allocation.status`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CommittedStatus {
    Scheduled,
    Ready,
    Failed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum JobRunState {
    Pending,
    Running,
    Succeeded,
    Failed,
    Cancelled,
    Unknown,
}

/// `resource.kind`. Each declaration materializes as separate rows. Child rows carry
/// their app in `resource.app`, top-level ones `''`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    Cell,
    App,
    Pod,
    Connection,
    Route,
    Volume,
    Job,
    Cron,
    Webhook,
    /// (M0) One row, name `cluster`: [`ClusterSettings`], written by `nca setup`.
    Cluster,
}

impl Kind {
    pub fn as_str(self) -> &'static str {
        match self {
            Kind::Cell => "cell",
            Kind::App => "app",
            Kind::Pod => "pod",
            Kind::Connection => "connection",
            Kind::Route => "route",
            Kind::Volume => "volume",
            Kind::Job => "job",
            Kind::Cron => "cron",
            Kind::Webhook => "webhook",
            Kind::Cluster => "cluster",
        }
    }
}

/// (M0) Replicated cluster settings.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ClusterSettings {
    pub id: Uuid,
    pub name: String,
    pub pod_cidr: Ipv4Net,
    /// Prefix length of each machine's block (24 by default).
    pub machine_prefix: u8,
}

fn is_false(b: &bool) -> bool {
    !*b
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Cell {
    pub name: String,
    pub labels: Labels,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct App {
    pub name: String,
    pub env: Env,
    /// Environment variable name -> secret name.
    pub secrets: BTreeMap<String, String>,
    pub placement: Placement,
    /// Server-side (`:stop`), not written by users.
    #[serde(skip_serializing_if = "is_false")]
    pub stopped: bool,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Pod {
    pub files: BTreeMap<String, crate::contract::wire::EnvValue>,
    pub name: String,
    pub image: String,
    /// (1.2.2) Pull credentials of `image`: references only, never sent to a worker. A
    /// change starts no new generation (`state::workloads::container_view`).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub image_credentials: Option<crate::contract::wire::ImageCredentials>,
    pub replicas: u32,
    pub resources: Option<Resources>,
    /// Overrides the app's placement when set.
    pub placement: Option<Placement>,
    pub command: Vec<String>,
    pub args: Vec<String>,
    pub env: Env,
    pub ports: Vec<u16>,
    pub mounts: Vec<Mount>,
    pub startup: Option<HealthCheck>,
    pub readiness: Option<HealthCheck>,
    pub liveness: Option<HealthCheck>,
    pub lifecycle: Option<Lifecycle>,
    pub autoscaling: Option<Autoscaling>,
}

impl Pod {
    pub fn mounts_volume(&self, name: &str) -> bool {
        self.mounts.iter().any(|m| m.volume == name)
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Isolation {
    #[default]
    Shared,
    App,
    Pod,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Strategy {
    #[default]
    Pack,
    Spread,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Placement {
    pub isolation: Isolation,
    pub strategy: Strategy,
    pub distinct_machines: bool,
    pub cells: Option<Vec<String>>,
    pub selector: Option<MachineSelector>,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct MachineSelector {
    pub labels: Labels,
    pub architecture: Option<String>,
}

/// SDK `Resources`: the simple form (`cpu`, `memory`, ...) sets both requests and limits.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Resources {
    pub cpu: Option<f64>,
    pub memory: Option<String>,
    pub gpu: u32,
    pub disk: Option<String>,
    pub requests: Option<Capacity>,
    pub limits: Option<Capacity>,
}

/// SDK `Capacity`.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Capacity {
    pub cpu: Option<f64>,
    pub memory: Option<String>,
    pub gpu: u32,
    pub disk: Option<String>,
}

/// Resolved, numeric capacity used by the scheduler, `apply` and machine records.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Quantity {
    pub cpu_milli: u64,
    pub memory_bytes: u64,
    pub disk_bytes: u64,
    pub gpu: u32,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Probe {
    Http { path: String, port: Option<u16> },
    Tcp { port: u16 },
    Exec { command: Vec<String> },
}

/// `HealthCheck.http(path, port, interval="10s", timeout="2s", retries=3)` and friends.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct HealthCheck {
    #[serde(flatten)]
    pub probe: Probe,
    #[serde(default = "default_interval")]
    pub interval: String,
    #[serde(default = "default_timeout")]
    pub timeout: String,
    #[serde(default = "default_retries")]
    pub retries: u32,
}
fn default_interval() -> String {
    "10s".into()
}
fn default_timeout() -> String {
    "2s".into()
}
fn default_retries() -> u32 {
    3
}

/// (M0) Hooks are exec commands run inside the container.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Lifecycle {
    pub on_start: Option<Vec<String>>,
    pub on_drain: Option<Vec<String>>,
    pub on_stop: Option<Vec<String>>,
    pub grace_period: String,
    pub drain_timeout: String,
}
impl Default for Lifecycle {
    fn default() -> Self {
        Lifecycle {
            on_start: None,
            on_drain: None,
            on_stop: None,
            // The stop grace: SIGTERM, 30 s, SIGKILL (decision 44, `NodeConfig.stop_grace`).
            grace_period: "30s".into(),
            drain_timeout: "10m".into(),
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VolumeType {
    #[default]
    Ephemeral,
    Memory,
    Persistent,
    Shared,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VolumeScope {
    #[default]
    Pod,
    Machine,
    App,
    Cluster,
}

/// `StorageDriver("local")` or `StorageDriver("hostpath", path=...)`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct StorageDriver {
    pub name: String,
    #[serde(flatten)]
    pub config: BTreeMap<String, String>,
}
impl Default for StorageDriver {
    fn default() -> Self {
        StorageDriver {
            name: "local".into(),
            config: BTreeMap::new(),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Volume {
    pub name: String,
    /// The app that owns the volume, when specified.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub app: Option<String>,
    #[serde(rename = "type")]
    pub kind: VolumeType,
    pub scope: VolumeScope,
    pub size: Option<String>,
    pub driver: StorageDriver,
    pub retain: bool,
}
impl Default for Volume {
    fn default() -> Self {
        Volume {
            name: String::new(),
            app: None,
            kind: VolumeType::Ephemeral,
            scope: VolumeScope::Pod,
            size: None,
            driver: StorageDriver::default(),
            retain: true,
        }
    }
}
impl Volume {
    /// A persistent volume pins its instances: they are never reallocated automatically.
    /// (1.1.0, P7) A `shared` volume on an NFS export from a volume handler never pins its
    /// pods and never forces stop-then-start rollouts (plan `cluster/app/volumes.md`).
    pub fn is_persistent(&self) -> bool {
        match self.kind {
            VolumeType::Persistent => true,
            VolumeType::Shared => self.driver.name != "nfs",
            VolumeType::Ephemeral | VolumeType::Memory => false,
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Mount {
    pub volume: String,
    pub path: String,
    pub read_only: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Protocol {
    #[default]
    Tcp,
    Udp,
}

/// `source` and `target` are `"app"` or `"app/pod"`. Its id (`name`) is
/// `"<source>-><target>"` unless given.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Connection {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    pub source: String,
    pub target: String,
    pub ports: Vec<u16>,
    pub protocol: Protocol,
    pub bidirectional: bool,
}

/// `Route.https`: `true` (ACME), `false`, or `"internal"`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(untagged)]
pub enum Https {
    Bool(bool),
    Named(HttpsNamed),
}
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum HttpsNamed {
    #[serde(rename = "internal")]
    Internal,
}
impl Default for Https {
    fn default() -> Self {
        Https::Bool(true)
    }
}

/// `target` is `"pod:port"` within the route's app.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(default)]
pub struct Route {
    pub name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub app: Option<String>,
    pub domain: String,
    pub target: String,
    pub https: Https,
    pub path: String,
}
impl Default for Route {
    fn default() -> Self {
        Route {
            name: String::new(),
            app: None,
            domain: String::new(),
            target: String::new(),
            https: Https::default(),
            path: "/".into(),
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Job {
    pub requires: Labels,
    pub stop_timeout: u64,
    pub files: BTreeMap<String, crate::contract::wire::EnvValue>,
    pub name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub app: Option<String>,
    pub image: String,
    /// (1.2.2) Pull credentials of `image`: references only, never sent to a worker.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub image_credentials: Option<crate::contract::wire::ImageCredentials>,
    pub command: Vec<String>,
    pub args: Vec<String>,
    pub env: Env,
    pub resources: Option<Resources>,
    pub mounts: Vec<Mount>,
    pub retries: u32,
    pub timeout: Option<String>,
    /// (1.2.6) The controller adds its AWS role to the environment (`machine::aws_role`).
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub aws_role: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Concurrency {
    #[default]
    Allow,
    Forbid,
}

/// A scheduled job's calendar, stored under the job's own name and scope.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Cron {
    pub name: String,
    pub schedule: String,
    pub timezone: String,
    pub concurrency: Concurrency,
}

/// A reference to a secret by name; the value never appears in a declaration.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SecretRef {
    pub secret: String,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WebhookScope {
    Daemon,
    #[default]
    Cluster,
}

/// Declared webhooks are cluster scope; daemon scope lives only in `local.db`.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Webhook {
    pub name: String,
    pub url: String,
    pub events: Vec<String>,
    /// HMAC signing secret.
    pub secret: Option<SecretRef>,
    pub scope: WebhookScope,
}

/// One autoscaling rule (P9: materialized from the `Metric`, `state::deploy`).
/// `Cpu`/`Memory` targets are a fraction of the pod maximum (`0.7`); a value above 1 is read
/// as a percent.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Metric {
    Cpu {
        target: f64,
    },
    Memory {
        target: f64,
    },
    Requests {
        /// Simultaneous HTTP requests served per pod.
        target: u64,
    },
    Custom {
        name: String,
        /// Desired value per pod.
        target: f64,
        #[serde(default)]
        aggregation: ScaleAggregation,
        #[serde(default)]
        source: ScaleSource,
        /// Samples older than this (ms) are stale; `None`: [`crate::scaling::STALE_MS`].
        #[serde(default, skip_serializing_if = "Option::is_none")]
        max_age: Option<Millis>,
    },
}

/// How a custom rule combines its samples (plan `scaling.md`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ScaleAggregation {
    /// `desired = ceil(observed_total / target)`.
    Total,
    /// `desired = ceil(current_pods * observed_mean / target)` (a rule without the field).
    #[default]
    Mean,
}

/// Where a custom rule's samples come from.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ScaleSource {
    /// Scraped from the pod's `metrics_port` (`machine::scrape`).
    App,
    /// Pushed through the API (`apps.metrics_push`; a rule without the field).
    #[default]
    External,
}

/// Pod autoscaling policy (`Pod.autoscaling`).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Autoscaling {
    pub min_replicas: u32,
    pub max_replicas: u32,
    pub metrics: Vec<Metric>,
    /// The scale-down cooldown, and the scale-up one too unless `scale_up_cooldown` is set.
    pub cooldown: String,
    /// The scale-up cooldown (`Autoscale.scale_up_cooldown`).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub scale_up_cooldown: Option<String>,
    pub idle_timeout: Option<String>,
    /// Server-side (`cluster.autoscaling.pause`).
    #[serde(skip_serializing_if = "is_false")]
    pub paused: bool,
}
impl Default for Autoscaling {
    fn default() -> Self {
        Autoscaling {
            min_replicas: 1,
            max_replicas: 1,
            metrics: vec![],
            cooldown: "60s".into(),
            scale_up_cooldown: None,
            idle_timeout: None,
            paused: false,
        }
    }
}

impl Autoscaling {
    pub(crate) fn clamp_replicas(&self, replicas: u32) -> u32 {
        replicas.clamp(self.min_replicas, self.max_replicas.max(self.min_replicas))
    }
}

pub(crate) fn check_replica_names(name: &str, replicas: u32) -> Result<()> {
    if let Some(ordinal) = replicas.checked_sub(1) {
        let label_bytes = name.len() + 1 + ordinal.to_string().len();
        if label_bytes > 63 {
            return Err(Error::invalid(format!(
                "pod {name:?} with {replicas} replicas exceeds the 63-character DNS label limit"
            )));
        }
    }
    Ok(())
}

// ───────────────────────────── machines ─────────────────────────────

/// What a machine says about itself at join (and refreshes through `SetMachineState.labels`).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct MachineInfo {
    pub hostname: String,
    pub addresses: Vec<IpAddr>,
    /// Peer and admin endpoint (7400/tcp TLS; SWIM on the same port over UDP).
    pub advertise: SocketAddr,
    pub architecture: String,
    pub operating_system: String,
    pub daemon_version: String,
    pub capacity: Quantity,
    /// Capacity minus the daemon's reservation.
    pub allocatable: Quantity,
    pub labels: Labels,
    pub cell: Option<String>,
    /// Sets label `ingress=true`.
    pub ingress: bool,
    // extend here: P6 (1.1.0) Measured facts and the system reservation overrides; with
    // facts, `capacity` is the measured totals and `allocatable` capacity minus the system
    // reservation (`state::machines::system_allocatable`).
    #[serde(default)]
    pub facts: MachineFacts,
    #[serde(default)]
    pub reserve: Reserve,
}

/// A row of `machine`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct MachineRecord {
    pub id: MachineId,
    pub install_id: Uuid,
    pub info: MachineInfo,
    pub state: OperationalState,
    pub reachable: bool,
    pub joined: bool,
    pub token: Option<TokenId>,
    pub block: Ipv4Net,
    pub changed_at: LogIndex,
}

impl MachineRecord {
    /// Rule "Machine state": only a joined, `Active`, reachable machine is eligible.
    pub fn eligible(&self) -> bool {
        self.joined && self.reachable && self.state == OperationalState::Active
    }
}

/// A row of `allocation`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AllocationRecord {
    pub instance: InstanceId,
    pub machine: MachineId,
    pub generation: u64,
    pub state: AllocationState,
    pub status: CommittedStatus,
    pub cpu_milli: u64,
    pub memory_bytes: u64,
    pub digest: ImageDigest,
    /// (M0) Pod address, assigned by `apply(Allocate)` as the lowest free host address in the
    /// machine's block. Stored in the `allocation.ip` column (contract extension).
    pub ip: Ipv4Addr,
    pub changed_at: LogIndex,
    /// Log index of the `Allocate` entry that created this row; names the allocation (A16).
    pub allocated_at: LogIndex,
}

// ───────────────────────────── events ─────────────────────────────

/// A committed event (`event` table). The API adds the cluster and event subject.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Event {
    /// Cursor and id.
    pub seq: u64,
    #[serde(rename = "type")]
    pub event_type: String,
    pub ts: Millis,
    pub data: Value,
}

/// Event type names, `"<scope>.<event>"`, from the SDK reference.
pub mod event_type {
    macro_rules! names {
        (
            public { $($c:ident = $s:literal),* $(,)? }
            internal { $($lc:ident = $ls:literal),* $(,)? }
        ) => {
            $(pub const $c: &str = $s;)*
            $(pub const $lc: &str = $ls;)*
            /// Event types available to subscriptions, including daemon-local events.
            pub const PUBLIC: &[&str] = &[$($s),*];
            pub fn is_public(name: &str) -> bool {
                matches!(name, $($s)|*)
            }
        };
    }
    names! {
        public {
            DAEMON_STARTED = "daemon.started", DAEMON_READY = "daemon.ready",
            DAEMON_FAILED = "daemon.failed", DAEMON_STOPPING = "daemon.stopping",
            MACHINE_JOINED = "machine.joined", MACHINE_READY = "machine.ready",
            MACHINE_SUSPECTED = "machine.suspected", MACHINE_LOST = "machine.lost",
            MACHINE_DRAINED = "machine.drained",
            MACHINE_IDLE = "machine.idle", MACHINE_LEFT = "machine.left",
            APP_CREATED = "app.created", APP_UPDATED = "app.updated", APP_READY = "app.ready",
            APP_DEGRADED = "app.degraded", APP_ROLLOUT = "app.rollout",
            APP_STOPPED = "app.stopped", APP_DELETED = "app.deleted",
            POD_SCHEDULED = "pod.scheduled", POD_STARTED = "pod.started", POD_READY = "pod.ready",
            POD_FAILED = "pod.failed", POD_DRAINING = "pod.draining", POD_STOPPED = "pod.stopped",
            CAPACITY_NEEDED = "capacity.needed", CAPACITY_FAILED = "capacity.failed",
            VOLUME_CREATE = "volume.create", VOLUME_ATTACH = "volume.attach",
            VOLUME_DETACH = "volume.detach", VOLUME_RESIZE = "volume.resize",
            VOLUME_DELETE = "volume.delete",
            ROUTE_READY = "route.ready", ROUTE_FAILED = "route.failed",
            RUN_STARTED = "run.started", RUN_SUCCEEDED = "run.succeeded",
            RUN_FAILED = "run.failed", RUN_CANCELLED = "run.cancelled",
            WEBHOOK_TEST = "webhook.test",
            CERTIFICATE_ADDED = "certificate.added", CERTIFICATE_REMOVED = "certificate.removed",
            CERTIFICATE_EXPIRING = "certificate.expiring", CERTIFICATE_EXPIRED = "certificate.expired",
            CERTIFICATE_ISSUED = "certificate.issued", CERTIFICATE_FAILED = "certificate.failed",
            USAGE_DELIVERY_FAILING = "usage.delivery_failing",
            USAGE_DELIVERY_RECOVERED = "usage.delivery_recovered",
            UPDATE_AVAILABLE = "update.available", UPDATE_STARTED = "update.started",
            UPDATE_MACHINE_UPDATED = "update.machine_updated",
            UPDATE_MACHINE_FAILED = "update.machine_failed",
            UPDATE_FINISHED = "update.finished", UPDATE_STOPPED = "update.stopped",
            SANDBOX_CREATED = "sandbox.created", SANDBOX_WAITING = "sandbox.waiting",
            SANDBOX_STARTING = "sandbox.starting", SANDBOX_RUNNING = "sandbox.running",
            SANDBOX_SLEEPING = "sandbox.sleeping", SANDBOX_ASLEEP = "sandbox.asleep",
            SANDBOX_WAKING = "sandbox.waking", SANDBOX_RESIZING = "sandbox.resizing",
            SANDBOX_RESIZED = "sandbox.resized", SANDBOX_URL_CHANGED = "sandbox.url_changed",
            SANDBOX_SAVING = "sandbox.saving", SANDBOX_SAVED = "sandbox.saved",
            SANDBOX_COPIED = "sandbox.copied", SANDBOX_COPY_FAILED = "sandbox.copy_failed",
            SANDBOX_EVICTING = "sandbox.evicting", SANDBOX_DETACHED = "sandbox.detached",
            SANDBOX_FAILED = "sandbox.failed", SANDBOX_OPERATION_FAILED = "sandbox.operation_failed",
            SANDBOX_REMOVING = "sandbox.removing", SANDBOX_REMOVED = "sandbox.removed",
            SANDBOX_SNAPSHOT_LOST = "sandbox.snapshot_lost",
            SANDBOX_SNAPSHOT_REMOVED = "sandbox.snapshot_removed",
        }
        internal {
            NAT_RECONCILE = "nat.reconcile",
            MACHINE_CORDONED = "machine.cordoned",
            CELL_DEGRADED = "cell.degraded",
            CELL_RECOVERED = "cell.recovered", CELL_DRAINED = "cell.drained",
            VOLUME_ATTACHED = "volume.attached",
            VOLUME_DETACHED = "volume.detached", VOLUME_FAILED = "volume.failed",
        }
    }
}

// ───────────────────────────── runtime (trait ContainerRuntime) ─────────────────────────────

/// Container labels the daemon owns (rule "Machine reconciler order", adoption).
pub mod labels {
    pub const ALLOC: &str = "nca.alloc";
    pub const GENERATION: &str = "nca.generation";
    pub const ALLOCATED_AT: &str = "nca.allocated_at";
    /// `instance`, `job` or `hook`.
    pub const OP: &str = "nca.op";
    /// The pod's `lifecycle` (JSON) the container was created with: hooks and grace stay
    /// known after the pod spec is deleted.
    pub const LIFECYCLE: &str = "nca.lifecycle";
    /// The CPU limit (millicores) of a container created without it, set once its pod is
    /// ready: it starts on free CPU.
    pub const CPU_LIMIT: &str = "nca.cpu_limit";
    /// The address of a pod that is on no network of Docker's (`docker::pod_runtime`).
    pub const IP: &str = "nca.ip";
}

/// A pull login after its secret is opened (or an ECR password fetched).
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RegistryAuth {
    pub server: String,
    pub username: String,
    pub password: String,
}
impl fmt::Debug for RegistryAuth {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "RegistryAuth {{ server: {:?}, username: {:?}, .. }}",
            self.server, self.username
        )
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct BindMount {
    /// Host path (a volume directory under `/var/lib/nca/volumes/`, or the hostpath share).
    pub source: String,
    pub target: String,
    pub read_only: bool,
}

/// Opened for a single create call. Never include bytes in diagnostics or metadata.
#[derive(Clone, PartialEq, Eq)]
pub struct WorkloadFile(pub String);

impl std::fmt::Debug for WorkloadFile {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("<redacted>")
    }
}

/// Everything `ContainerRuntime::create` needs. Restart policy is always `no` (rule "Boot fencing").
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ContainerSpec {
    pub name: String,
    /// Pinned by digest: `repo@sha256:...`.
    pub image: ImageRef,
    pub command: Vec<String>,
    pub args: Vec<String>,
    /// Includes opened secret values; never logged.
    pub env: Env,
    pub labels: Labels,
    pub hostname: String,
    /// Docker network to attach (`nca`) and the fixed address.
    pub network: String,
    pub ip: Option<Ipv4Addr>,
    /// The machine's block of pod addresses, which `ip` is from. Without it the container is on
    /// Docker's own network.
    pub block: Option<Ipv4Net>,
    /// Resolvers (the bridge gateway).
    pub dns: Vec<IpAddr>,
    /// Hard CPU cap (`max_cpu`, else `cpu`); 0 = none. With the label
    /// [`labels::CPU_LIMIT`] the container is created without it.
    pub cpu_milli: u64,
    /// Hard memory limit (`max_memory`, else `memory`); 0 = none.
    pub memory_bytes: u64,
    /// Reserved CPU (`cpu`): the container's CPU weight under contention; 0 = default.
    pub cpu_reserved_milli: u64,
    /// Reserved memory (`memory`): reclaimed and OOM-killed after containers above theirs;
    /// 0 = none.
    pub memory_reserved_bytes: u64,
    pub binds: Vec<BindMount>,
    #[serde(skip)]
    pub files: BTreeMap<String, WorkloadFile>,
    /// `memory` volumes: container path -> size bytes.
    pub tmpfs: BTreeMap<String, u64>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ContainerState {
    Created,
    Running,
    Paused,
    Restarting,
    Removing,
    Exited,
    Dead,
}

/// One `nca`-labelled container as Docker reports it.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ContainerStatus {
    pub id: ContainerId,
    pub name: String,
    pub labels: Labels,
    pub state: ContainerState,
    pub exit_code: Option<i64>,
    /// An exited container whose memory limit or the machine's memory ran out (the kernel
    /// OOM killer ended it).
    #[serde(default)]
    pub oom_killed: bool,
    pub started_at: Option<Millis>,
    pub ip: Option<Ipv4Addr>,
    pub image_digest: Option<ImageDigest>,
    /// The CPU limit (millicores) it declares ([`labels::CPU_LIMIT`]) and does not have yet.
    #[serde(default)]
    pub missing_cpu_limit: Option<u64>,
}
impl ContainerStatus {
    /// The allocation on its labels (`nca.alloc`).
    pub fn alloc(&self) -> Option<InstanceId> {
        self.labels.get(labels::ALLOC).and_then(|s| s.parse().ok())
    }
    /// The generation on its labels (`nca.generation`).
    pub fn generation(&self) -> Option<u64> {
        self.labels
            .get(labels::GENERATION)
            .and_then(|s| s.parse().ok())
    }
    /// Which placement of its slot it is, on its labels (`nca.allocated_at`).
    pub fn allocated_at(&self) -> Option<LogIndex> {
        self.labels
            .get(labels::ALLOCATED_AT)
            .and_then(|s| s.parse().ok())
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ExecOutput {
    pub exit_code: i64,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
}

/// A stream of raw byte chunks (HTTP bodies relayed by the API client).
pub type LogStream = Pin<Box<dyn futures_util::Stream<Item = Result<bytes::Bytes>> + Send>>;

/// Which output stream of a container a log line was written to.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LogSource {
    Stdout,
    Stderr,
}

/// One line of a container's log, as the container runtime recorded it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct LogLine {
    /// When the runtime received the line (Unix ms).
    pub timestamp: Millis,
    pub stream: LogSource,
    /// The line without its line break (invalid UTF-8 replaced).
    pub message: String,
}

/// What [`crate::ContainerRuntime::logs`] reads.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct LogQuery {
    /// Keep the stream open for new lines.
    pub follow: bool,
    /// Only the last `n` retained lines (of the selected streams) before following.
    pub tail: Option<usize>,
    pub stdout: bool,
    pub stderr: bool,
}

impl Default for LogQuery {
    fn default() -> Self {
        LogQuery {
            follow: false,
            tail: None,
            stdout: true,
            stderr: true,
        }
    }
}

impl LogQuery {
    pub fn wants(&self, stream: LogSource) -> bool {
        match stream {
            LogSource::Stdout => self.stdout,
            LogSource::Stderr => self.stderr,
        }
    }
}

/// Log lines in the order the runtime recorded them.
pub type LogLines = Pin<Box<dyn futures_util::Stream<Item = Result<LogLine>> + Send>>;

/// Resource usage sample.
#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct Usage {
    pub at: Millis,
    pub cpu_milli: u64,
    pub memory_bytes: u64,
    pub rx_bytes: u64,
    pub tx_bytes: u64,
    /// (1.2.12) The `allocated_at` of the pod that was measured: a slot has two of them while two
    /// versions run. 0: an older daemon measured it.
    #[serde(default)]
    pub pod: LogIndex,
}

// ───────────────────────────── host network (trait HostNet) and proxy ─────────────────────────────

/// Public WireGuard identity published through the authenticated peer API.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct OverlayIdentity {
    pub public_key: String,
    pub port: u16,
}

impl OverlayIdentity {
    pub(crate) fn validate(&self) -> Result<()> {
        let valid_key = crate::auth::key32_from_b64(&self.public_key)
            .is_ok_and(|key| key != [0; 32] && crate::auth::b64(&key) == self.public_key);
        if !valid_key || self.port == 0 {
            return Err(Error::invalid(
                "overlay identity requires a WireGuard public key and UDP port",
            ));
        }
        Ok(())
    }
}

/// Overlay entry for one peer machine's assigned pod block.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct PeerRoute {
    pub machine: MachineId,
    pub block: Ipv4Net,
    /// The peer's advertised host address for encrypted packets.
    pub underlay: IpAddr,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub overlay: Option<OverlayIdentity>,
    /// Populated by the controller for each peer in a machine view.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pair: Option<PairKey>,
}

/// The preshared key of WireGuard between a view's machine and one of its peers.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct PairKey {
    #[serde(with = "crate::net::wireguard::secret_base64")]
    pub(crate) key: crate::net::wireguard::Secret,
}

/// One allow rule; everything else across apps is denied.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct PolicyRule {
    pub from: Vec<Ipv4Addr>,
    pub to: Vec<Ipv4Addr>,
    /// Empty: all ports.
    pub ports: Vec<u16>,
    pub protocol: Protocol,
    /// The grant the rule comes from (an app, a direction of a connection, a route), as the
    /// conntrack mark of the flows it admits. Stable while the grant exists.
    #[serde(default)]
    pub id: u32,
}

/// The whole forward ruleset for one machine, applied atomically with `nft -f`.
/// Same-app traffic is expressed as rules too, so the set is explicit.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct PolicySet {
    pub pod_cidr: Ipv4Net,
    pub block: Ipv4Net,
    /// New connections this machine's pods may open (`from` is local).
    pub allow: Vec<PolicyRule>,
    /// (P8) Local handler-run addresses: the only pods that may reach the instance metadata
    /// service (169.254.169.254).
    #[serde(default)]
    pub imds: Vec<Ipv4Addr>,
    /// New connections from other machines this machine's pods may accept (`to` is local).
    #[serde(default)]
    pub inbound: Vec<PolicyRule>,
    /// Every grant that touches this machine's pods, its withdrawn pods that still run
    /// included, with all the pods on each side and no ports: what an established flow
    /// between pods needs to keep passing.
    #[serde(default)]
    pub established: Vec<PolicyRule>,
    /// Every pod address the view names (and the peers' bridge gateways).
    #[serde(default)]
    pub known: Vec<Ipv4Addr>,
}

/// A route with its ready upstreams, as `trait Proxy` loads it.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ResolvedRoute {
    pub app: String,
    pub name: String,
    pub domain: String,
    pub path: String,
    pub https: Https,
    pub upstreams: Vec<SocketAddr>,
    /// (1.2.6) The pods of a new version that is on trial beside `upstreams`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trial: Option<(OnTrial, Vec<SocketAddr>)>,
    /// (1.2.1) ID of the stored certificate selected for `domain`, set by
    /// `net::routes_from_view`; `None` means ACME, `internal` or plain HTTP as `https` says.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub certificate: Option<String>,
    /// (1.2.6) When the app's `max_runtime` is over: from then on the ingress sends it nothing,
    /// with or without the daemon.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub until: Option<Millis>,
}

/// (1.2.1) A stored certificate in an ingress machine's view: public parts only. The key is
/// fetched from a voter over `/peer/v1/ingress-certificate-keys`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ViewCertificate {
    pub id: String,
    pub domains: Vec<String>,
    pub not_after: Millis,
    /// PEM, leaf first, then intermediates.
    pub chain: String,
}

// ───────────────────────────── view and status (peer API) ─────────────────────────────

/// A secret value sealed with the data key, at a version.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct SealedSecret {
    pub name: String,
    pub version: u64,
    pub ciphertext: Vec<u8>,
}

/// One allocation in a machine's view, with everything needed to run it.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ViewAllocation {
    pub record: AllocationRecord,
    pub app_env: Env,
    pub app_secrets: BTreeMap<String, String>,
    /// The pod spec at this generation.
    pub pod: Pod,
    /// Volumes the pod mounts.
    pub volumes: Vec<Volume>,
    /// Secret versions fixed by this generation (rule "Secrets"): name -> version.
    pub secret_versions: BTreeMap<String, u64>,
    /// Set when the allocation belongs to a job run instead of a pod.
    pub job: Option<ViewJob>,
    /// (1.2.2) How the worker authorizes the pull of the image; `None`: anonymous.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub image_auth: Option<ImageAuth>,
}

/// (1.2.2) The kind of a private image's pull credentials, as a worker's view names it.
/// Never a secret name, key or value.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ImageAuth {
    /// A user name and password, delivered with the allocation's secrets.
    Login,
    /// An ECR password a controller made with the declared keys, delivered with the
    /// allocation's secrets (user name `AWS`).
    AwsKeys,
    /// The worker signs ECR `GetAuthorizationToken` with its own instance role.
    AwsRole { region: Option<String> },
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ViewJob {
    pub job: Job,
    pub run: JobRunId,
    pub attempt: u32,
}

/// One instance other pods may reach (drives DNS, policy and proxy upstreams).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Endpoint {
    pub instance: InstanceId,
    pub machine: MachineId,
    pub ip: Ipv4Addr,
    pub ready: bool,
    pub ports: Vec<u16>,
    /// (1.2.6) A pod of a new version beside the version before: an ingress that knows trials
    /// gives it a part of the requests, `ready` or not. The pods of the version before have none.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trial: Option<OnTrial>,
}

/// A readiness change gets a new log index. A batch can make several copies ready at once.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct TrialWave {
    pub latest: LogIndex,
    pub ready: u64,
    /// (1.2.12) [`Steps::at`], 0 without steps: a new share gets an observation of its own.
    #[serde(default)]
    pub step: LogIndex,
}

impl TrialWave {
    pub fn include(&mut self, a: &AllocationRecord) {
        self.latest = self.latest.max(a.changed_at);
        self.ready += 1;
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum TrialVerdict {
    Failed(String),
    Passed {
        wave: TrialWave,
        ingress: Vec<MachineId>,
        /// (1.2.12) Of a rollout with steps: the ingress machines forget them.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        requests: Option<RolloutRequests>,
    },
}

/// (1.2.12) What the two versions of a rollout with steps were asked since it began.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct RolloutRequests {
    pub new: u64,
    pub new_broken: u64,
    pub old: u64,
    pub old_broken: u64,
}

/// (1.2.6) What an ingress machine needs to know of the trial of a new version.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct OnTrial {
    /// The trial's name. Another version, and another app of the same name, has another one.
    pub id: String,
    #[serde(default)]
    pub wave: TrialWave,
    /// How many pods the version is to have.
    pub of: u32,
    /// It gets no requests any more: a pod of it exited.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub failed: bool,
    /// (1.2.12) The rollout has steps. `None`: the trial of ten seconds.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub steps: Option<Steps>,
    /// (1.3.1) It has the disk of the version before, which starts again if this one fails: it is
    /// judged also while no pod of that one is there.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub in_place: bool,
}

/// (1.2.12) Which visitors get the new version during a rollout with steps.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Steps {
    /// In percent. 100: everybody, and the trial of ten seconds judges it once more.
    pub share: u32,
    /// The entry that set the share.
    pub at: LogIndex,
    /// The request header that says who the user is, in small letters.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub user_header: Option<String>,
    /// Opens the new version to whoever has it (`nca-preview`).
    pub token: String,
}

/// The token lets its holder in: never printed.
impl fmt::Debug for Steps {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Steps")
            .field("share", &self.share)
            .field("at", &self.at)
            .field("user_header", &self.user_header)
            .finish_non_exhaustive()
    }
}

/// (1.2.6) What one ingress machine counted in a trial.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct TrialCount {
    pub id: String,
    /// All requests admitted during the observation window have finished.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub complete: Option<TrialWave>,
    /// (1.3.1) The new version got requests and has answered none of them well.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub unanswered: bool,
    /// Requests the new version got, and how many of them broke.
    pub asked: u64,
    pub broken: u64,
    /// (1.2.12) Requests the version before got, and how many of them broke.
    #[serde(default)]
    pub old_asked: u64,
    #[serde(default)]
    pub old_broken: u64,
    /// This machine sends the new version nothing more: too many broke.
    #[serde(default)]
    pub failed: bool,
    /// How the requests broke, the most frequent way first.
    #[serde(default)]
    pub why: String,
}

impl TrialCount {
    pub(crate) fn requests(&self) -> RolloutRequests {
        RolloutRequests {
            new: self.asked,
            new_broken: self.broken,
            old: self.old_asked,
            old_broken: self.old_broken,
        }
    }
}

/// (D) Names one endpoint in a view: one allocation's address on one machine. A view lists
/// its endpoints sorted by this key, and a view delta removes endpoints by it.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct EndpointKey {
    pub instance: InstanceId,
    pub machine: MachineId,
    pub ip: Ipv4Addr,
}

impl Endpoint {
    pub fn key(&self) -> EndpointKey {
        EndpointKey {
            instance: self.instance.clone(),
            machine: self.machine,
            ip: self.ip,
        }
    }

    /// Stable 64-bit hash of the endpoint (FNV-1a over a fixed encoding). A view's endpoint
    /// digest is the wrapping sum over its endpoints, so a delta updates it in O(changes)
    /// and voters and machines of any build agree on it.
    pub fn digest(&self) -> u64 {
        let mut h: u64 = 0xcbf2_9ce4_8422_2325;
        let mut eat = |bytes: &[u8]| {
            for b in bytes {
                h ^= u64::from(*b);
                h = h.wrapping_mul(0x0100_0000_01b3);
            }
        };
        eat(self.instance.app.as_bytes());
        eat(&[0]);
        eat(self.instance.pod.as_bytes());
        eat(&[0]);
        eat(&self.instance.ordinal.to_le_bytes());
        eat(&self.machine.0.to_le_bytes());
        eat(&self.ip.octets());
        eat(&[u8::from(self.ready)]);
        for p in &self.ports {
            eat(&p.to_le_bytes());
        }
        if let Some(trial) = &self.trial {
            eat(trial.id.as_bytes());
            eat(&trial.of.to_le_bytes());
            eat(&trial.wave.latest.to_le_bytes());
            eat(&trial.wave.ready.to_le_bytes());
            eat(&[u8::from(trial.failed)]);
            // Only when there are steps: without them a machine of 1.2.11 has the same digest.
            if trial.wave.step != 0 {
                eat(&trial.wave.step.to_le_bytes());
            }
            if let Some(steps) = &trial.steps {
                eat(&steps.share.to_le_bytes());
                eat(&steps.at.to_le_bytes());
                eat(steps.user_header.as_deref().unwrap_or_default().as_bytes());
                eat(&[0]);
                eat(steps.token.as_bytes());
            }
        }
        // Spread the sum: two endpoints differing in one bit must not cancel out.
        h ^= h >> 33;
        h = h.wrapping_mul(0xff51_afd7_ed55_8ccd);
        h ^= h >> 33;
        h
    }
}

/// The slice of state a machine needs (plan: Architecture, "Every other machine").
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct View {
    pub machine: MachineId,
    /// Log index this view is current to.
    pub cursor: LogIndex,
    pub settings: ClusterSettings,
    pub record: MachineRecord,
    pub allocations: Vec<ViewAllocation>,
    pub secrets: Vec<SealedSecret>,
    /// Endpoints of this machine's apps and of every app at the other end of one of their
    /// connections: the pods its pods may reach, and the pods that may reach them.
    pub endpoints: Vec<Endpoint>,
    pub connections: Vec<Connection>,
    /// Every route on ingress machines; on other machines the routes of their own apps.
    pub routes: Vec<Route>,
    pub peers: Vec<PeerRoute>,
    /// Daemon-scope webhooks are not here; cluster webhooks are delivered by the leader.
    // D: extend here
    // extend here: P8 (1.1.0) Handler images a controller pulls ahead of any run.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub prepull: Vec<ImageRef>,
    // extend here: P7 (1.1.0) Provisioned volume slots this machine mounts.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub provisioned_volumes: Vec<ViewVolume>,
    // extend here: 1.2.1 Ingress machines only: certificates selected by a route in this
    // view. Part of `sections_hash`.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub certificates: Vec<ViewCertificate>,
    #[serde(default)]
    pub extra: BTreeMap<String, Value>,
    /// (D) Log index the endpoint section is exact at; endpoint deltas are cut from it.
    #[serde(default)]
    pub endpoints_at: LogIndex,
    /// (D) Wrapping sum of [`Endpoint::digest`] over `endpoints`: a machine checks every
    /// endpoint delta it applies against the voter's digest and asks for a full view when
    /// they differ.
    #[serde(default)]
    pub endpoints_digest: u64,
    /// (D) Content hash of every section but `endpoints` (echoed in polls: a voter resends
    /// the sections only when they changed).
    #[serde(default)]
    pub sections_hash: u64,
    /// (D) Hash of the set of apps whose endpoints the view lists (echoed in polls: when
    /// it changes, the endpoint section is resent whole).
    #[serde(default)]
    pub reach_hash: u64,
}

/// Answer to `GET /peer/v1/view?machine=&cursor=`. `full` replaces the cached view (first
/// poll or cursor too old); otherwise the listed sections replace or patch the cache.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ViewDelta {
    pub from: LogIndex,
    pub to: LogIndex,
    pub full: Option<Box<View>>,
    pub upsert_allocations: Vec<ViewAllocation>,
    pub removed_allocations: Vec<InstanceId>,
    pub upsert_secrets: Vec<SealedSecret>,
    pub record: Option<MachineRecord>,
    /// `Some` replaces the whole section.
    pub endpoints: Option<Vec<Endpoint>>,
    pub connections: Option<Vec<Connection>>,
    pub routes: Option<Vec<Route>>,
    pub peers: Option<Vec<PeerRoute>>,
    /// (D) Every section but `endpoints`, replacing the cached ones (with the hashes and
    /// `extra`); its own `endpoints` is empty. Sent only when they changed.
    #[serde(default)]
    pub sections: Option<Box<View>>,
    /// (D) The endpoint section after this delta is exact at this index.
    #[serde(default)]
    pub endpoints_at: LogIndex,
    /// (D) Endpoints added or changed since the poll's `base`, sorted by key.
    #[serde(default)]
    pub upsert_endpoints: Vec<Endpoint>,
    /// (D) Endpoints released since the poll's `base`: the machine stops serving them.
    #[serde(default)]
    pub removed_endpoints: Vec<EndpointKey>,
    /// (D) The voter's [`View::endpoints_digest`] after this delta.
    #[serde(default)]
    pub endpoints_digest: Option<u64>,
}

/// A finite app limit in the cached worker view. Before the first receipt returns
/// from the voters a worker can enforce the same budget from local start evidence.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct ViewRuntime {
    pub activation: LogIndex,
    pub max_runtime: Millis,
    pub expires_at: Option<Millis>,
}

/// One changed instance in a status report.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct InstanceReport {
    pub instance: InstanceId,
    pub generation: u64,
    /// The `allocated_at` of the view row this report is about (A16).
    pub allocated_at: LogIndex,
    pub status: InstanceStatus,
    pub message: Option<String>,
    /// The machine removed the container of a stopping allocation (`Release { confirmed }`).
    pub removed: bool,
    pub usage: Option<Usage>,
}

/// One confirmed first start of the actual allocation, independent of status replacement.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct PodStartReceipt {
    pub instance: InstanceId,
    pub generation: u64,
    pub allocated_at: LogIndex,
}

/// Another physical start of an existing container within the exact pod allocation.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct PodRestartReceipt {
    pub allocation: PodStartReceipt,
    pub container: ContainerId,
    pub started_at_nanos: i64,
}

/// An ingress worker applied this exact route version with a Ready upstream.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct RouteReadyReceipt {
    pub app: String,
    pub route: String,
    pub version: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct VolumeBindingReceipt {
    pub resource_app: String,
    pub volume: String,
    pub version: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VolumeEffect {
    Attached,
    Failed,
    Detached,
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct VolumeReceipt {
    pub allocation: PodStartReceipt,
    pub binding: VolumeBindingReceipt,
    pub container: Option<String>,
    pub effect: VolumeEffect,
}

/// Public HTTP requests still in progress at one ingress machine. A missing app
/// is unknown. A routed app with no open requests has an explicit zero.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct RequestCounts {
    pub at: Millis,
    pub open: BTreeMap<String, u64>,
}

/// `POST /peer/v1/status`. Names the machine (rule "Status reports"). `resync` marks the
/// jittered 60 s full report.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct StatusReport {
    pub machine: MachineId,
    pub resync: bool,
    pub instances: Vec<InstanceReport>,
    pub machine_usage: Option<Usage>,
    /// (D) Usage of instances of autoscaled pods, sent every `autoscale_interval` without a
    /// status change (the autoscaler's input; nothing is proposed for it).
    #[serde(default)]
    pub usage: Vec<(InstanceId, Usage)>,
    /// (1.1.0, P6) This machine's facts as measured at its last start, sent while its
    /// committed record differs (`UpdateMachineFacts`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub facts: Option<FactsReport>,
    /// (1.1.0, P9) Custom metrics scraped from this machine's pods (`machine::scrape`),
    /// sent to every voter; nothing is proposed for them.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub scraped: Vec<ScrapedSample>,
    /// (1.2.2) Ingress machines only: (app, last_request) for every app with a route, the
    /// time this machine last saw a request for the app (`0`: none
    /// since the daemon started). Sent to every voter; nothing is proposed for it.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub route_activity: Vec<(String, Millis)>,
    /// (1.2.11) Full snapshot across serving and finishing public ingress processes.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub requests: Option<RequestCounts>,
    /// (1.2.10) Private TCP callers by target app. Last close time, now while a call is
    /// open, or zero when this machine has callers but has seen no call.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub private_activity: Vec<(String, Millis)>,
    /// Targets with calls in progress, even when the cooldown is shorter than one report.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub private_open: Vec<String>,
    /// (1.2.6) Ingress machines only: what they counted in the trials of new versions. Sent to
    /// every voter; the leader makes a verdict final (`Command::SetRolloutState`).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub trials: Vec<TrialCount>,
}

impl StatusReport {
    /// One that says nothing yet.
    pub fn of(machine: MachineId) -> StatusReport {
        StatusReport {
            machine,
            resync: false,
            instances: Vec::new(),
            machine_usage: None,
            usage: Vec::new(),
            facts: None,
            scraped: Vec::new(),
            route_activity: Vec::new(),
            requests: None,
            private_activity: Vec::new(),
            private_open: Vec::new(),
            trials: Vec::new(),
        }
    }
}

/// (P9) One value of a named metric read from a pod's `/metrics` (all series of the name
/// summed), at the machine's clock.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ScrapedSample {
    pub instance: InstanceId,
    pub allocated_at: LogIndex,
    pub name: String,
    pub value: f64,
    pub at: Millis,
}

/// A voter's acknowledgement: these (instance, generation) pairs are committed or ignored
/// as stale; the machine stops resending them.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct StatusAck {
    pub committed: Vec<(InstanceId, u64)>,
}

// ───────────────────────────── pagination ─────────────────────────────

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct PageRequest {
    pub limit: Option<u32>,
    pub page_token: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Page<T> {
    pub items: Vec<T>,
    pub next_page_token: Option<String>,
}

// ───────────────────────────── shared helpers ─────────────────────────────

/// `"10s"`, `"5m"`, `"1h"`, `"250ms"`, `"2d"`.
pub fn parse_duration(s: &str) -> Result<Duration> {
    let s = s.trim();
    let split = s.find(|c: char| !c.is_ascii_digit()).unwrap_or(s.len());
    let (num, unit) = s.split_at(split);
    let n: u64 = num
        .parse()
        .map_err(|_| Error::invalid(format!("bad duration {s:?}")))?;
    let scale = match unit {
        "ms" => 1,
        "s" | "" => 1_000,
        "m" => 60_000,
        "h" => 3_600_000,
        "d" => 86_400_000,
        _ => return Err(Error::invalid(format!("bad duration {s:?}"))),
    };
    let ms = n
        .checked_mul(scale)
        .ok_or_else(|| Error::invalid(format!("bad duration {s:?}")))?;
    Ok(Duration::from_millis(ms))
}

/// `"512Mi"`, `"8Gi"`, `"1G"`, `"1024"`.
pub fn parse_bytes(s: &str) -> Result<u64> {
    let s = s.trim();
    let split = s
        .find(|c: char| !(c.is_ascii_digit() || c == '.'))
        .unwrap_or(s.len());
    let (num, unit) = s.split_at(split);
    let n: f64 = num
        .parse()
        .map_err(|_| Error::invalid(format!("bad size {s:?}")))?;
    let mult: f64 = match unit {
        "" => 1.0,
        "K" | "k" => 1e3,
        "M" => 1e6,
        "G" => 1e9,
        "T" => 1e12,
        "Ki" => 1024.0,
        "Mi" => 1024.0 * 1024.0,
        "Gi" => 1024.0 * 1024.0 * 1024.0,
        "Ti" => 1024.0 * 1024.0 * 1024.0 * 1024.0,
        _ => return Err(Error::invalid(format!("bad size {s:?}"))),
    };
    if !(n >= 0.0) {
        return Err(Error::invalid(format!("bad size {s:?}")));
    }
    Ok((n * mult) as u64)
}

/// Cores to millicores.
pub fn cpu_milli(cores: f64) -> u64 {
    (cores * 1000.0).round().max(0.0) as u64
}

/// Round up a request for conservative placement. Unversioned log apply uses `cpu_milli`.
pub fn cpu_request_milli(cores: f64) -> u64 {
    let milli = cores * 1000.0;
    let whole = milli.floor();
    // Multiplication can land just above an integer for a whole-millicore input.
    if cores == whole / 1000.0 {
        whole.max(0.0) as u64
    } else {
        milli.ceil().max(0.0) as u64
    }
}

/// Wall clock in Unix milliseconds. Only leaders (to stamp entries) and machines (for their
/// own timers) call this; `apply` never does.
pub fn now_ms() -> Millis {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

pub(crate) mod hex_bytes {
    use serde::{Deserialize, Deserializer, Serializer};
    pub fn serialize<S: Serializer>(v: &[u8], s: S) -> Result<S::Ok, S::Error> {
        s.serialize_str(&hex::encode(v))
    }
    pub fn deserialize<'de, D: Deserializer<'de>>(d: D) -> Result<Vec<u8>, D::Error> {
        let s = String::deserialize(d)?;
        hex::decode(s).map_err(serde::de::Error::custom)
    }
}

mod opt_hex_bytes {
    use serde::{Deserialize, Deserializer, Serializer};
    pub fn serialize<S: Serializer>(v: &Option<Vec<u8>>, s: S) -> Result<S::Ok, S::Error> {
        match v {
            Some(v) => s.serialize_some(&hex::encode(v)),
            None => s.serialize_none(),
        }
    }
    pub fn deserialize<'de, D: Deserializer<'de>>(d: D) -> Result<Option<Vec<u8>>, D::Error> {
        Option::<String>::deserialize(d)?
            .map(|s| hex::decode(s).map_err(serde::de::Error::custom))
            .transpose()
    }
}
