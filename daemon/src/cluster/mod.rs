//! Owner: A. Plan: Contracts ("Workflow"), Trust model, Protocol rules ("Join", "Voters"),
//! Scope ("control-plane backup and restore").
//!
//! Enrolment and the control-plane lifecycle: `nca init`, `nca join`, the join handler on
//! the serving side, voter management (add standby, promote when caught up, replace a
//! leaving voter), backup and restore. The CLI calls these through the daemon's Unix socket.
//!
//! `init` and `join` persist the identity in `local.db` (the key `machine_id` is written
//! last and marks the machine enrolled). The running [`crate::Node`] does not change state in
//! place: the caller restarts it (`Node::shutdown` then `Node::start`, or the daemon exits
//! and systemd restarts it) to come up enrolled.

use crate::auth::{self, Ca, ClusterKeys, DataKey, Identity, MachineCert};
use crate::types::*;
use crate::{Error, ErrorCode, Result};
use async_trait::async_trait;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

mod backup_file;
mod recovery;
pub use recovery::{RestoreAuthorityInput, export_restore_authority};

/// `local.db` identity keys.
pub mod keys {
    pub const INSTALL_ID: &str = "install_id";
    pub const MACHINE_ID: &str = "machine_id";
    pub const CLUSTER_ID: &str = "cluster_id";
    pub const CA_CERT: &str = "ca.pem";
    pub const CA_KEY: &str = "ca.key";
    pub const WORKER_CA_CERT: &str = "worker_ca.pem";
    pub const WORKER_CA_KEY: &str = "worker_ca.key";
    pub const CERT: &str = "cert.pem";
    pub const KEY: &str = "key.pem";
    pub const DATA_KEY: &str = "data_key";
    pub const BLOCK: &str = "block";
    pub const ADVERTISE: &str = "advertise";
    /// JSON array of `"ip:port"` (D's `machine::VOTERS_KEY`).
    pub const VOTERS: &str = "voters";
    /// (1.1.0, P1) JSON array of this controller's extra admin certificate SANs (v2.md §3.4).
    pub const ADMIN_SANS: &str = "admin_sans";
    /// (1.1.0, P6) JSON [`crate::types::Reserve`]: the `--reserve-*` overrides given at
    /// `nca init` / `nca join`, kept for every later start.
    pub const RESERVE: &str = "reserve";
    /// (1.1.0, P6) JSON [`crate::types::FactsReport`]: what this machine measured at its
    /// last start (`machine::status` sends it until the record carries it).
    pub const FACTS: &str = "facts";
    /// (1.1.0) The data directory format ([`crate::state::STATE_FORMAT`] as text), written at
    /// enrolment before `machine_id`. An enrolled `local.db` without it was written by nca
    /// 1.0.0 and is refused at start (no migration).
    pub const DATA_FORMAT: &str = "data_format";
    /// (1.1.0, DECISIONS 36) JSON [`super::LeftRecord`]: this machine left (or was removed
    /// from) the cluster it names. Written when a voter answers `gone`, kept after the old
    /// identity is forgotten so `nca status` can say so, removed by the next enrolment.
    pub const LEFT: &str = "left";
}

// ───────────────────────────── a machine that left ─────────────────────────────

/// What `local.db` keeps about the cluster this machine left (DECISIONS 36).
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct LeftRecord {
    pub cluster_id: uuid::Uuid,
    pub machine: MachineId,
    /// When the daemon learnt it was no longer a member (Unix ms).
    pub at: Millis,
    /// The old identity, `raft.db`, `state.db` and the other cluster files are gone.
    #[serde(default)]
    pub forgotten: bool,
    /// The host's cluster network (Docker network, nftables tables, overlay device) is gone.
    #[serde(default)]
    pub host_released: bool,
}

/// The cluster this machine left, if it left one and has not enrolled since.
pub fn left_record(local: &crate::local::LocalHandle) -> Result<Option<LeftRecord>> {
    match local.get(keys::LEFT)? {
        None => Ok(None),
        Some(raw) => Ok(serde_json::from_slice(&raw).ok()),
    }
}

fn put_left(local: &crate::local::LocalHandle, record: &LeftRecord) -> Result<()> {
    local.put(keys::LEFT, &serde_json::to_vec(record)?)
}

/// Rule "Boot fencing" plus DECISIONS 36: a voter answered `gone`, so this machine is no
/// longer a member. Recorded before anything is torn down, so a daemon that stops half way
/// still never acts for the cluster again: the next start forgets the old identity
/// ([`forget_left_cluster`]) before it reads it. Idempotent; a no-op when not enrolled.
pub fn mark_left(local: &crate::local::LocalHandle) -> Result<()> {
    let (Some(machine), Some(cluster)) = (
        get_str(local, keys::MACHINE_ID)?,
        get_str(local, keys::CLUSTER_ID)?,
    ) else {
        return Ok(());
    };
    let machine: MachineId = machine.parse()?;
    let cluster_id: uuid::Uuid = cluster
        .parse()
        .map_err(|_| Error::internal("local.db holds a bad cluster id"))?;
    if left_record(local)?.is_some_and(|r| r.machine == machine && r.cluster_id == cluster_id) {
        return Ok(());
    }
    put_left(
        local,
        &LeftRecord {
            cluster_id,
            machine,
            at: now_ms(),
            forgotten: false,
            host_released: false,
        },
    )
}

/// The cluster-bound rows of `local.db` (the view, unacknowledged reports, cached secrets).
/// Daemon-scope events and webhooks are the operator's and stay.
const CLUSTER_LOCAL_TABLES: &[&str] = &[
    "view",
    "view_endpoint",
    "worker_secret_cache",
    "ingress_certificate_key",
    "pending_report",
    "pending_pod_start",
    "armed_pod_restart",
    "pending_pod_restart",
    "pending_route_ready",
    "pending_volume_receipt",
    "closing_volume_container",
];

/// Run at every start before the identity is read (no Raft or state handle is open yet): when
/// this machine left the cluster its `local.db` still names, the old identity is forgotten.
/// Every `identity` row but [`keys::LEFT`] goes (machine and CA keys and certificates, the
/// cluster's data key, the voter list, the install id: the next enrolment starts afresh), then
/// the cluster-bound `local.db` rows, and the files of the cluster: `raft.db`, `state.db`,
/// `snapshot.db` (with their sidecars), `usage.db`, `overlay.key`, `tls/ca.pem` and the job
/// logs. Retained volume data under `volumes/` is kept (`nca uninstall --purge` removes it).
/// The daemon then starts uninitialised, serves its Unix socket only, and `nca join` works.
/// Answers whether it forgot anything.
pub fn forget_left_cluster(
    cfg: &crate::NodeConfig,
    local: &crate::local::LocalHandle,
) -> Result<bool> {
    let Some(mut record) = left_record(local)? else {
        return Ok(false);
    };
    // Only the identity that left: a machine enrolled since holds another one.
    let machine = get_str(local, keys::MACHINE_ID)?;
    let same = machine.as_deref() == Some(record.machine.to_string().as_str())
        && get_str(local, keys::CLUSTER_ID)?.as_deref()
            == Some(record.cluster_id.to_string().as_str());
    if record.forgotten || (machine.is_some() && !same) {
        return Ok(false);
    }
    {
        let mut conn = local
            .conn
            .lock()
            .map_err(|_| Error::internal("local.db lock poisoned"))?;
        let tx = conn.transaction()?;
        tx.execute("DELETE FROM identity WHERE key <> ?1", [keys::LEFT])?;
        for table in CLUSTER_LOCAL_TABLES {
            tx.execute_batch(&format!("DELETE FROM {table};"))?;
        }
        tx.commit()?;
    }
    for db in [
        cfg.raft_db(),
        cfg.state_db(),
        cfg.data_dir.join("snapshot.db"),
        cfg.data_dir.join("usage.db"),
    ] {
        remove_db(&db);
    }
    for file in [
        cfg.data_dir.join("overlay.key"),
        cfg.tls_dir().join("ca.pem"),
    ] {
        if let Err(e) = std::fs::remove_file(&file)
            && e.kind() != std::io::ErrorKind::NotFound
        {
            tracing::warn!(path = %file.display(), error = %e, "could not remove a file of the cluster left");
        }
    }
    // `machine::joblogs`' directory.
    let logs = cfg.data_dir.join("job-logs");
    if let Err(e) = std::fs::remove_dir_all(&logs)
        && e.kind() != std::io::ErrorKind::NotFound
    {
        tracing::warn!(path = %logs.display(), error = %e, "could not remove the job logs of the cluster left");
    }
    record.forgotten = true;
    put_left(local, &record)?;
    tracing::info!(
        machine = %record.machine,
        cluster = %record.cluster_id,
        "this machine left the cluster: its identity and cluster files are forgotten"
    );
    Ok(true)
}

/// Records that the host's cluster network was removed (`machine::leave::release_host`).
pub fn mark_host_released(local: &crate::local::LocalHandle) -> Result<()> {
    match left_record(local)? {
        Some(mut r) if !r.host_released => {
            r.host_released = true;
            put_left(local, &r)
        }
        _ => Ok(()),
    }
}

/// `nca init --name NAME --advertise ADDR [--pod-cidr CIDR] [--machine-prefix N] [--restore FILE]`.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct InitOptions {
    pub name: String,
    pub advertise: SocketAddr,
    pub pod_cidr: Ipv4Net,
    pub machine_prefix: u8,
    pub restore: Option<PathBuf>,
    #[serde(default)]
    pub restore_authority: Option<RestoreAuthorityInput>,
    /// (1.1.0) `nca init --admin-san`: the cluster-wide admin certificate SANs (v2.md §3.4),
    /// committed as `cluster_config.admin_sans`. Empty on a restore keeps the backup's list.
    #[serde(default)]
    pub admin_sans: Vec<String>,
    /// (1.1.0, P6) `nca init --reserve-cpu/--reserve-memory/--reserve-disk`.
    #[serde(default)]
    pub reserve: ReserveRequest,
}

/// What `nca init` prints once. `api_key` is the complete admin key (v2.md §11.13); `Debug`
/// never shows it.
#[derive(Clone, serde::Serialize, serde::Deserialize)]
pub struct InitResult {
    pub cluster_id: uuid::Uuid,
    pub machine: MachineId,
    pub api_key: String,
    pub ca_fingerprint: String,
}

impl std::fmt::Debug for InitResult {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("InitResult")
            .field("cluster_id", &self.cluster_id)
            .field("machine", &self.machine)
            .field("api_key", &auth::keys::redact(&self.api_key))
            .field("ca_fingerprint", &self.ca_fingerprint)
            .finish()
    }
}

/// The names this machine's admin certificate adds to its advertise IP and addresses
/// (v2.md §3.4): the cluster-wide list, the machine's own `--admin-san`, the configured
/// `NodeConfig::admin_sans` and the IP the listener is bound to unless unspecified.
fn machine_admin_sans(
    cfg: &crate::NodeConfig,
    cluster: &[String],
    own: &[String],
) -> Result<Vec<String>> {
    let mut all: Vec<String> = cluster.to_vec();
    all.extend(own.iter().cloned());
    all.extend(cfg.admin_sans.iter().cloned());
    if !cfg.listen.ip().is_unspecified() {
        all.push(cfg.listen.ip().to_string());
    }
    auth::admin_cert::normalize_sans(&all)
}

// ───────────────────────────── identity in local.db ─────────────────────────────

fn get_str(local: &crate::local::LocalHandle, key: &str) -> Result<Option<String>> {
    match local.get(key)? {
        None => Ok(None),
        Some(v) => String::from_utf8(v)
            .map(Some)
            .map_err(|_| Error::internal(format!("local.db {key} is not text"))),
    }
}

fn need_str(local: &crate::local::LocalHandle, key: &str) -> Result<String> {
    get_str(local, key)?.ok_or_else(|| Error::internal(format!("local.db lacks {key}")))
}

/// The `install_id`, created and persisted on first use (rule "Join": persisted first).
pub fn install_id(local: &crate::local::LocalHandle) -> Result<uuid::Uuid> {
    if let Some(s) = get_str(local, keys::INSTALL_ID)? {
        return s
            .parse()
            .map_err(|_| Error::internal("local.db install_id is not a uuid"));
    }
    let id = uuid::Uuid::new_v4();
    local.put(keys::INSTALL_ID, id.to_string().as_bytes())?;
    Ok(id)
}

/// The enrolled identity, or `None` on an uninitialised machine.
pub fn load_identity(local: &crate::local::LocalHandle) -> Result<Option<Identity>> {
    let Some(machine) = get_str(local, keys::MACHINE_ID)? else {
        return Ok(None);
    };
    let machine: MachineId = machine.parse()?;
    let parse_uuid = |s: String| {
        s.parse::<uuid::Uuid>()
            .map_err(|_| Error::internal("local.db holds a bad uuid"))
    };
    let worker_ca = get_str(local, keys::WORKER_CA_CERT)?.ok_or_else(|| {
        Error::forbidden(
            "legacy cluster credentials require a fresh trust cutover before enrollment",
        )
    })?;
    let data_key = get_str(local, keys::DATA_KEY)?
        .map(|key| auth::key32_from_b64(&key).map(DataKey))
        .transpose()?;
    Ok(Some(Identity {
        machine,
        install_id: parse_uuid(need_str(local, keys::INSTALL_ID)?)?,
        cluster: parse_uuid(need_str(local, keys::CLUSTER_ID)?)?,
        cert: MachineCert {
            cert_pem: need_str(local, keys::CERT)?,
            key_pem: need_str(local, keys::KEY)?,
        },
        keys: ClusterKeys {
            ca: Ca {
                cert_pem: need_str(local, keys::CA_CERT)?,
                key_pem: get_str(local, keys::CA_KEY)?.unwrap_or_default(),
            },
            worker_ca: Ca {
                cert_pem: worker_ca,
                key_pem: get_str(local, keys::WORKER_CA_KEY)?.unwrap_or_default(),
            },
            data_key,
        },
        admin_sans: get_str(local, keys::ADMIN_SANS)?
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default(),
    }))
}

/// This machine's address block and advertise address, as stored at enrolment.
pub fn load_block(local: &crate::local::LocalHandle) -> Result<Option<Ipv4Net>> {
    match get_str(local, keys::BLOCK)? {
        None => Ok(None),
        Some(s) => s
            .parse()
            .map(Some)
            .map_err(|_| Error::internal("local.db block is not a CIDR")),
    }
}

pub fn load_advertise(local: &crate::local::LocalHandle) -> Result<Option<SocketAddr>> {
    match get_str(local, keys::ADVERTISE)? {
        None => Ok(None),
        Some(s) => s
            .parse()
            .map(Some)
            .map_err(|_| Error::internal("local.db advertise is not an address")),
    }
}

/// Writes the voter list D's view sync and status sender read.
pub fn store_voters(local: &crate::local::LocalHandle, voters: &[SocketAddr]) -> Result<()> {
    let list: Vec<String> = voters.iter().map(|a| a.to_string()).collect();
    let v = serde_json::to_vec(&list)?;
    if local.get(keys::VOTERS)?.as_deref() != Some(v.as_slice()) {
        local.put(keys::VOTERS, &v)?;
    }
    Ok(())
}

/// Writes the CA certificate to `<data_dir>/tls/ca.pem` (read by the live check and the SDK).
pub fn write_ca_pem(cfg: &crate::NodeConfig, ca_pem: &str) -> Result<()> {
    let dir = cfg.tls_dir();
    std::fs::create_dir_all(&dir)?;
    let tmp = dir.join("ca.pem.tmp");
    std::fs::write(&tmp, ca_pem.as_bytes())?;
    std::fs::rename(&tmp, dir.join("ca.pem"))?;
    Ok(())
}

/// Persists everything but `machine_id`, then `machine_id` last (the enrolled marker).
fn store_identity(
    local: &crate::local::LocalHandle,
    id: &Identity,
    block: Ipv4Net,
    advertise: SocketAddr,
    voters: &[SocketAddr],
) -> Result<()> {
    local.put(keys::CLUSTER_ID, id.cluster.to_string().as_bytes())?;
    local.put(keys::CA_CERT, id.keys.ca.cert_pem.as_bytes())?;
    local.put(keys::WORKER_CA_CERT, id.keys.worker_ca.cert_pem.as_bytes())?;
    local.put(keys::CERT, id.cert.cert_pem.as_bytes())?;
    local.put(keys::KEY, id.cert.key_pem.as_bytes())?;
    if let Some(key) = &id.keys.data_key {
        local.put(keys::CA_KEY, id.keys.ca.key_pem.as_bytes())?;
        local.put(keys::WORKER_CA_KEY, id.keys.worker_ca.key_pem.as_bytes())?;
        local.put(keys::DATA_KEY, auth::b64(&key.0).as_bytes())?;
    }
    local.put(keys::BLOCK, block.to_string().as_bytes())?;
    local.put(keys::ADVERTISE, advertise.to_string().as_bytes())?;
    local.put(keys::ADMIN_SANS, &serde_json::to_vec(&id.admin_sans)?)?;
    store_voters(local, voters)?;
    local.put(
        keys::DATA_FORMAT,
        crate::state::STATE_FORMAT.to_string().as_bytes(),
    )?;
    // A cluster this machine left before is history once it is enrolled again.
    local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?
        .execute("DELETE FROM identity WHERE key = ?1", [keys::LEFT])?;
    local.put(keys::MACHINE_ID, id.machine.to_string().as_bytes())?;
    Ok(())
}

// ───────────────────────────── machine facts ─────────────────────────────

fn read_meminfo_total() -> u64 {
    std::fs::read_to_string("/proc/meminfo")
        .ok()
        .and_then(|s| {
            s.lines()
                .find(|l| l.starts_with("MemTotal:"))
                .and_then(|l| l.split_whitespace().nth(1))
                .and_then(|kb| kb.parse::<u64>().ok())
        })
        .map(|kb| kb.saturating_mul(1024))
        .unwrap_or(0)
}

fn hostname() -> String {
    std::fs::read_to_string("/etc/hostname")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty() && s.len() <= 253)
        .unwrap_or_else(|| "unknown".to_string())
}

fn filesystem_size(path: &Path) -> std::io::Result<u64> {
    use std::os::unix::ffi::OsStrExt;
    let c_path = std::ffi::CString::new(path.as_os_str().as_bytes())?;
    let mut buffer = std::mem::MaybeUninit::<libc::statvfs>::uninit();
    // SAFETY: the path is NUL-terminated and the buffer has space for one statvfs.
    if unsafe { libc::statvfs(c_path.as_ptr(), buffer.as_mut_ptr()) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    // SAFETY: statvfs succeeded and initialized the buffer.
    let stat = unsafe { buffer.assume_init() };
    let size = u128::from(stat.f_blocks) * u128::from(stat.f_frsize);
    Ok(u64::try_from(size).unwrap_or(u64::MAX))
}

/// Bytes an unprivileged writer can still use on the filesystem holding `path` (EDGE-024).
pub(crate) fn filesystem_free(path: &Path) -> std::io::Result<u64> {
    use std::os::unix::ffi::OsStrExt;
    let c_path = std::ffi::CString::new(path.as_os_str().as_bytes())?;
    let mut buffer = std::mem::MaybeUninit::<libc::statvfs>::uninit();
    // SAFETY: the path is NUL-terminated and the buffer has space for one statvfs.
    if unsafe { libc::statvfs(c_path.as_ptr(), buffer.as_mut_ptr()) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    // SAFETY: statvfs succeeded and initialized the buffer.
    let stat = unsafe { buffer.assume_init() };
    let free = u128::from(stat.f_bavail) * u128::from(stat.f_frsize);
    Ok(u64::try_from(free).unwrap_or(u64::MAX))
}

/// What this machine says about itself at enrolment: its local measurements (no cloud
/// metadata) and the configured reservation. Enrolment itself uses [`measured_info`].
pub fn machine_info(cfg: &crate::NodeConfig, advertise: SocketAddr) -> MachineInfo {
    let facts = crate::machine::facts::measure_local(&cfg.data_dir);
    machine_info_with(cfg, advertise, facts, cfg.reserve.clone())
}

/// The reservation overrides in force on this machine: those given at enrolment (kept in
/// `local.db`), else the daemon configuration's.
pub fn effective_reserve(cfg: &crate::NodeConfig, local: &crate::local::LocalHandle) -> Reserve {
    local
        .get(keys::RESERVE)
        .ok()
        .flatten()
        .and_then(|raw| serde_json::from_slice::<Reserve>(&raw).ok())
        .unwrap_or_default()
        .or(&cfg.reserve)
}

/// (1.1.0, P6) What this machine says about itself at `nca init` / `nca join`: measured
/// facts (cloud metadata included) and the reservation overrides `reserve`, which are kept
/// in `local.db` for every later start.
pub async fn measured_info(
    cfg: &crate::NodeConfig,
    local: &crate::local::LocalHandle,
    advertise: SocketAddr,
    reserve: &ReserveRequest,
) -> Result<MachineInfo> {
    let reserve = reserve.to_reserve()?;
    local.put(keys::RESERVE, &serde_json::to_vec(&reserve)?)?;
    let reserve = reserve.or(&cfg.reserve);
    let facts = crate::machine::facts::measure(&cfg.data_dir, cfg.metadata_url.as_deref()).await;
    Ok(machine_info_with(cfg, advertise, facts, reserve))
}

/// [`MachineInfo`] from measured `facts` and the reservation overrides `reserve`.
pub fn machine_info_with(
    cfg: &crate::NodeConfig,
    advertise: SocketAddr,
    facts: MachineFacts,
    reserve: Reserve,
) -> MachineInfo {
    let capacity = crate::state::machines::measured_capacity(&facts, &Quantity::default());
    let allocatable = crate::state::machines::system_allocatable(&capacity, &reserve);
    let mut labels = cfg.labels.clone();
    if cfg.ingress {
        labels.insert("ingress".to_string(), "true".to_string());
    }
    MachineInfo {
        hostname: hostname(),
        addresses: vec![advertise.ip()],
        advertise,
        architecture: std::env::consts::ARCH.to_string(),
        operating_system: std::env::consts::OS.to_string(),
        daemon_version: crate::VERSION.to_string(),
        capacity,
        allocatable,
        labels,
        cell: cfg.cell.clone(),
        ingress: cfg.ingress,
        facts,
        reserve,
    }
}

/// The address other machines should dial: the source address used to reach `peer`.
fn local_address_towards(peer: SocketAddr, port: u16) -> Result<SocketAddr> {
    let sock = std::net::UdpSocket::bind(if peer.is_ipv4() {
        "0.0.0.0:0"
    } else {
        "[::]:0"
    })?;
    sock.connect(peer)?;
    Ok(SocketAddr::new(sock.local_addr()?.ip(), port))
}

async fn commit(raft: &crate::raft::RaftHandle, command: Command) -> Result<Outcome> {
    raft.propose(command, None).await?
}

// ───────────────────────────── init ─────────────────────────────

/// Creates new control and worker signing roots, a one-voter Raft group and an admin token.
/// A restore keeps the cluster ID and vault data, with fresh admission and overlay trust.
pub async fn init(node: &crate::Node, opts: InitOptions) -> Result<InitResult> {
    let local = &node.local;
    if get_str(local, keys::MACHINE_ID)?.is_some() {
        let cluster = get_str(local, keys::CLUSTER_ID)?.unwrap_or_else(|| "unknown".into());
        return Err(Error::conflict(format!(
            "this machine is already enrolled in cluster {cluster}"
        )));
    }
    if opts.name.trim().is_empty() || opts.name.len() > 128 {
        return Err(Error::invalid("cluster name must be 1 to 128 characters"));
    }
    if opts.machine_prefix < opts.pod_cidr.prefix_len() || opts.machine_prefix > 30 {
        return Err(Error::invalid(
            "machine prefix must lie inside the pod CIDR and be at most /30",
        ));
    }
    if opts.advertise.ip().is_unspecified() {
        return Err(Error::invalid("advertise must be a reachable address"));
    }
    let admin_sans = auth::admin_cert::normalize_sans(&opts.admin_sans)?;
    let authority = match (&opts.restore, &opts.restore_authority) {
        (Some(_), Some(input)) => Some(recovery::verify(input)?),
        (Some(_), None) => {
            return Err(Error::forbidden(
                "restore requires an independently pinned current authority",
            ));
        }
        (None, Some(_)) => {
            return Err(Error::invalid(
                "restore authority requires a backup to restore",
            ));
        }
        (None, None) => None,
    };
    let cfg = {
        let mut c = (*node.cfg).clone();
        c.advertise = Some(opts.advertise);
        // Plan, Networking: `nca init` labels the first machine `ingress=true`.
        c.ingress = true;
        Arc::new(c)
    };
    std::fs::create_dir_all(&cfg.data_dir)?;
    let (keys, cluster_id, settings, predicted, staged_restore) = match (&opts.restore, authority) {
        (None, _) => {
            let keys = ClusterKeys {
                ca: Ca::generate(&opts.name)?,
                worker_ca: Ca::generate(&format!("{} workers", opts.name))?,
                data_key: Some(DataKey::generate()),
            };
            let id = uuid::Uuid::new_v4();
            let settings = ClusterSettings {
                id,
                name: opts.name.clone(),
                pod_cidr: opts.pod_cidr,
                machine_prefix: opts.machine_prefix,
            };
            (keys, id, Some(settings), MachineId(1), None)
        }
        (Some(file), Some(authority)) => {
            let (stage, restored) = prepare_restore(file, &cfg.data_dir, &authority)?;
            let machine = restored
                .max_machine
                .checked_add(1)
                .ok_or_else(|| Error::invalid("backup exhausted machine IDs"))?;
            (
                ClusterKeys {
                    ca: Ca::generate(&opts.name)?,
                    worker_ca: Ca::generate(&format!("{} workers", opts.name))?,
                    data_key: Some(restored.data_key),
                },
                restored.cluster_id,
                None,
                MachineId(machine),
                Some(stage),
            )
        }
        (Some(_), None) => return Err(Error::forbidden("no verified restore authority")),
    };
    let install = if staged_restore.is_some() {
        let id = uuid::Uuid::new_v4();
        local.put(keys::INSTALL_ID, id.to_string().as_bytes())?;
        id
    } else {
        install_id(local)?
    };
    let cert = keys.ca.issue(predicted, &[opts.advertise.ip()])?;
    let mut identity = Identity {
        machine: predicted,
        install_id: install,
        cluster: cluster_id,
        cert,
        keys,
        admin_sans: Vec::new(),
    };
    let tls = auth::PeerTls::new(&identity)?;
    // An unenrolled machine can have files from an earlier interrupted init.
    let raft_db = cfg.raft_db();
    let state_db = cfg.state_db();
    let restoring = staged_restore.is_some();
    if let Some(stage) = staged_restore {
        reset_local_restore_trust(local, &cfg.data_dir)?;
        // The backup and identity are ready. Replace the main state file in one
        // rename before clearing the previous database's sidecars. No state
        // handle is opened on an unenrolled machine until this cleanup succeeds.
        std::fs::rename(&stage.0, &state_db)?;
        for path in db_sidecars(&state_db)
            .chain(db_sidecars(&raft_db))
            .chain(std::iter::once(raft_db.clone()))
            .chain(std::iter::once(cfg.data_dir.join("snapshot.db")))
        {
            if let Err(error) = std::fs::remove_file(&path)
                && error.kind() != std::io::ErrorKind::NotFound
            {
                return Err(Error::internal(format!("{}: {error}", path.display())));
            }
        }
        std::fs::File::open(&cfg.data_dir)?.sync_all()?;
    } else {
        remove_db(&raft_db);
        remove_db(&state_db);
        let _ = std::fs::remove_file(cfg.data_dir.join("snapshot.db"));
    }
    let store = crate::state::StateStore::open(&state_db)?;
    let reader = store.reader();
    let raft =
        crate::raft::RaftHandle::start(cfg.clone(), predicted, tls, store.clone(), true).await?;
    let result = async {
        raft.wait_leader(cfg.election_timeout_max * 5)
            .await
            .filter(|l| l.is_self)
            .ok_or_else(|| Error::unavailable("the new group elected no leader"))?;
        if let Some(settings) = &settings {
            commit(
                &raft,
                Command::PutResource {
                    kind: Kind::Cluster,
                    app: None,
                    name: "cluster".to_string(),
                    spec: serde_json::to_value(settings)?,
                    expected_version: None,
                    observed_at: None,
                },
            )
            .await?;
        }
        if let Some(membership_idx) = raft.membership_index() {
            if settings.is_some() {
                commit(&raft, Command::ActivateCronReplay { membership_idx }).await?;
                commit(
                    &raft,
                    Command::WebhookProtocol {
                        action: WebhookCommand::Activate { membership_idx },
                    },
                )
                .await?;
            }
            commit(&raft, Command::ActivateCellTransitions { membership_idx }).await?;
        } else if settings.is_some() {
            return Err(Error::unavailable("new Raft group has no membership index"));
        }
        // (1.1.0) The cluster-wide admin SANs (v2.md §3.4); a restore without
        // `--admin-san` keeps the backup's list.
        if !admin_sans.is_empty() {
            commit(
                &raft,
                Command::SetClusterConfig {
                    key: crate::state::cluster_config::ADMIN_SANS.to_string(),
                    value: serde_json::json!(admin_sans),
                },
            )
            .await?;
        }
        let cluster_sans = reader.admin_sans()?;
        if restoring {
            restart_handler_runs(&raft, &reader, predicted).await?;
        }
        // This machine enrols with a single-use join token like any other.
        let join = auth::generate_token();
        let at = now_ms();
        commit(
            &raft,
            Command::PutToken {
                id: join.id.clone(),
                hash: join.hash.clone(),
                role: "join-control-plane".to_string(),
                expires_at: Some(at + 10 * 60_000),
                uses_left: Some(1),
                scoped_role: None,
                v2: None,
            },
        )
        .await?;
        let info = measured_info(&cfg, local, opts.advertise, &opts.reserve).await?;
        let block = match commit(
            &raft,
            Command::RegisterMachine {
                install_id: install,
                token: join.id.clone(),
                info,
                recipient_key: Some(identity.cert.key_id()?),
            },
        )
        .await?
        {
            Outcome::Machine { id, block } if id == predicted => block,
            Outcome::Machine { id, .. } => {
                return Err(Error::internal(format!(
                    "registered as {id}, expected {predicted}"
                )));
            }
            other => {
                return Err(Error::internal(format!(
                    "unexpected register outcome {other:?}"
                )));
            }
        };
        commit(
            &raft,
            Command::SetMachineState {
                id: predicted,
                state: None,
                reachable: None,
                joined: Some(true),
                labels: None,
            },
        )
        .await?;
        // (1.1.0) The admin API key, active at once: it goes back over the local socket only
        // (v2.md §3.1: shown once, by `nca init`).
        let admin = auth::keys::issue_key(cluster_id, &identity.keys.ca.cert_pem);
        commit(
            &raft,
            Command::PutToken {
                id: admin.id.clone(),
                hash: admin.hash.clone(),
                role: "admin".to_string(),
                expires_at: None,
                uses_left: None,
                scoped_role: None,
                v2: Some(TokenV2 {
                    scope: "admin".to_string(),
                    state: TokenState::Active,
                    labels: Labels::new(),
                    created_by: None,
                    pending_until: None,
                    sealed_response: None,
                    run: None,
                }),
            },
        )
        .await?;
        Ok::<_, Error>((block, admin, cluster_sans))
    }
    .await;
    let shut = raft.shutdown().await;
    let (block, admin, cluster_sans) = result?;
    shut?;
    if restoring {
        seal_restored_log(&cfg, store).await?;
    }
    identity.admin_sans = machine_admin_sans(&cfg, &cluster_sans, &[])?;
    write_ca_pem(&cfg, &identity.keys.ca.cert_pem)?;
    store_identity(local, &identity, block, opts.advertise, &[opts.advertise])?;
    tracing::info!(machine = %predicted, cluster = %cluster_id, "cluster initialised");
    Ok(InitResult {
        cluster_id,
        machine: predicted,
        api_key: admin.into_value(),
        ca_fingerprint: identity.keys.ca.fingerprint(),
    })
}

fn reset_local_restore_trust(local: &crate::local::LocalHandle, data_dir: &Path) -> Result<()> {
    let mut conn = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let tx = conn.transaction()?;
    tx.execute_batch(
        "DELETE FROM view;
         DELETE FROM view_endpoint;
         DELETE FROM worker_secret_cache;
         DELETE FROM ingress_certificate_key;
         DELETE FROM identity WHERE key IN ('worker_authorization_lease', 'worker_authorization_roster',
             'worker_secret_cache_key', 'last_leader', 'gossip_key');",
    )?;
    tx.commit()?;
    let key = data_dir.join("overlay.key");
    if let Err(e) = std::fs::remove_file(key)
        && e.kind() != std::io::ErrorKind::NotFound
    {
        return Err(e.into());
    }
    Ok(())
}

fn db_sidecars(path: &Path) -> impl Iterator<Item = PathBuf> + '_ {
    ["-wal", "-shm", "-journal"].into_iter().map(move |suffix| {
        let mut sidecar = path.as_os_str().to_owned();
        sidecar.push(suffix);
        PathBuf::from(sidecar)
    })
}

fn remove_db(path: &Path) {
    let _ = std::fs::remove_file(path);
    for sidecar in db_sidecars(path) {
        let _ = std::fs::remove_file(sidecar);
    }
}

/// A restore starts a new Raft group over a `state.db` that already holds the cluster: none
/// of that state is in the new group's log, which begins at index 0. A machine that joins
/// catches up from the leader, and with nothing purged the leader sends it that log from
/// index 0, so the joiner applied the new entries over an empty database: its state diverged
/// from the leader's, and the first entry whose apply needs a protocol the restored state
/// had activated (a worker's `RecordPodStart`, "worker receipts are inactive") was a storage
/// fault, which crash-looped the joiner (the 1.0.0 restore-then-join defect). Every
/// activation flag (`state_meta` worker, route and volume receipts, lifecycle events,
/// suspicion, idle episodes, pod restarts, cell transitions, scoped roles, the cron and
/// webhook protocols) had the same fault: they are activated by an entry of the group that
/// first ran them, and a restored group never commits that entry again.
///
/// So the restored state becomes the group's starting point: once init's entries are
/// applied (the Raft instance is stopped), the applied state is cut as the group's snapshot
/// and the log is purged up to it. The leader then sends that snapshot to every joiner
/// before any entry, exactly as to a machine that joins after a log compaction.
async fn seal_restored_log(cfg: &crate::NodeConfig, store: crate::state::StateStore) -> Result<()> {
    use openraft::storage::{RaftLogStorage, RaftSnapshotBuilder, RaftStateMachine};
    let mut log = crate::raft::LogStore::open(&cfg.raft_db())?;
    let mut machine =
        crate::raft::StateMachine::open(store, log.clone(), cfg.data_dir.clone()).await?;
    let (applied, _) = machine.applied_state().await?;
    let applied =
        applied.ok_or_else(|| Error::internal("the restored Raft group applied no entry"))?;
    let snapshot = machine
        .get_snapshot_builder()
        .await
        .build_snapshot()
        .await?;
    if snapshot.snapshot.0.is_empty() || snapshot.meta.last_log_id.as_ref() != Some(&applied) {
        return Err(Error::internal(
            "the restored state could not be written as the group's first snapshot",
        ));
    }
    log.purge(applied).await?;
    Ok(())
}

// ───────────────────────────── join ─────────────────────────────

/// `nca join --peer ADDR --token-stdin [--cell CELL] [--ingress]`.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct JoinOptions {
    pub peer: SocketAddr,
    pub token: String,
    pub cell: Option<String>,
    pub ingress: bool,
    /// `nca join --advertise`; derived from the route to `peer` when absent.
    #[serde(default)]
    pub advertise: Option<SocketAddr>,
    /// (1.1.0) `nca join --admin-san`: this controller's own admin certificate SANs, on top of
    /// the cluster-wide list it receives (v2.md §3.4). Unused on a worker.
    #[serde(default)]
    pub admin_sans: Vec<String>,
    /// (1.1.0, P6) `nca join --reserve-cpu/--reserve-memory/--reserve-disk`.
    #[serde(default)]
    pub reserve: ReserveRequest,
}

/// `POST /v1/join` request (join token only).
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct JoinRequest {
    pub install_id: uuid::Uuid,
    pub info: MachineInfo,
    #[serde(default)]
    pub csr_pem: String,
}

/// `POST /v1/join` response: identity plus the cluster keys, over the CA-pinned channel.
#[derive(Clone, serde::Serialize, serde::Deserialize)]
pub struct JoinResponse {
    pub machine: MachineId,
    pub cluster_id: uuid::Uuid,
    pub block: Ipv4Net,
    pub ca_pem: String,
    pub worker_ca_pem: String,
    pub cert_pem: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    control_plane: Option<ControlPlaneJoinKeys>,
    /// Voters to long-poll and SWIM seeds.
    pub voters: Vec<SocketAddr>,
    pub seeds: Vec<SocketAddr>,
}

#[derive(Clone, serde::Serialize, serde::Deserialize)]
struct ControlPlaneJoinKeys {
    ca_key_pem: String,
    worker_ca_key_pem: String,
    data_key: String,
    /// (1.1.0) The cluster-wide admin SANs (`cluster_config.admin_sans`), copied to every
    /// controller that joins.
    #[serde(default)]
    admin_sans: Vec<String>,
}

impl std::fmt::Debug for JoinResponse {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // Keys and the CA key never reach a log line.
        f.debug_struct("JoinResponse")
            .field("machine", &self.machine)
            .field("cluster_id", &self.cluster_id)
            .field("block", &self.block)
            .finish()
    }
}

/// Joiner side: persists `install_id` first, dials `peer` pinning the CA fingerprint from
/// the token, retries until it has an identity, then stores it in `local.db`. The first
/// peer call with the machine certificate marks it joined (`SetMachineState { joined }`).
pub async fn join(node: &crate::Node, opts: JoinOptions) -> Result<MachineId> {
    let local = &node.local;
    if let Some(id) = get_str(local, keys::MACHINE_ID)? {
        return id.parse();
    }
    let own_admin_sans = auth::admin_cert::normalize_sans(&opts.admin_sans)?;
    let install = install_id(local)?;
    let private_key = match get_str(local, keys::KEY)? {
        Some(key) => key,
        None => {
            let key = auth::machine_key()?;
            local.put(keys::KEY, key.as_bytes())?;
            key
        }
    };
    let token = auth::JoinToken::decode(&opts.token)?;
    let tls = auth::pinned_client_config(&token.ca_fingerprint)?;
    let mut targets = vec![opts.peer];
    for p in &token.peers {
        if !targets.contains(p) {
            targets.push(*p);
        }
    }
    let port = node
        .cfg
        .advertise
        .map(|a| a.port())
        .unwrap_or(node.cfg.listen.port());
    let advertise = match opts.advertise.or(node.cfg.advertise) {
        Some(a) => a,
        None => local_address_towards(opts.peer, port)?,
    };
    let mut cfg = (*node.cfg).clone();
    cfg.cell = opts.cell.clone().or(cfg.cell);
    cfg.ingress = opts.ingress || cfg.ingress;
    let req = JoinRequest {
        install_id: install,
        info: measured_info(&cfg, local, advertise, &opts.reserve).await?,
        csr_pem: auth::machine_csr(&private_key)?,
    };
    let body = serde_json::to_value(&req)?;

    // Retry-safe (rule "Join"): the same install_id always maps to the same identity.
    const ATTEMPTS: u32 = 20;
    let mut backoff = Duration::from_millis(500);
    let mut last = Error::unavailable("no peer reachable");
    let mut resp = None;
    'outer: for attempt in 0..ATTEMPTS {
        for addr in &targets {
            let client = crate::api::client::Client {
                endpoint: crate::api::client::Endpoint::Tls {
                    addr: *addr,
                    server_name: addr.ip().to_string(),
                },
                token: Some(token.bearer.clone()),
                tls: Some(tls.clone()),
                bind: crate::api::client::listen_bind(node.cfg.listen),
            };
            let call = client.request::<JoinResponse>("POST", "/v3/join", Some(&body), &[]);
            match tokio::time::timeout(Duration::from_secs(30), call).await {
                Ok(Ok(r)) => {
                    resp = Some(r);
                    break 'outer;
                }
                Ok(Err(e))
                    if matches!(
                        e.code,
                        ErrorCode::Unauthenticated
                            | ErrorCode::Forbidden
                            | ErrorCode::Invalid
                            | ErrorCode::Conflict
                            | ErrorCode::Gone
                            | ErrorCode::IncompatibleApi
                    ) =>
                {
                    return Err(e);
                }
                Ok(Err(e)) => {
                    // A peer whose certificate the token's pinned CA did not sign answers the
                    // same way every time: the token is not this cluster's. Fail now.
                    if foreign_ca(&tls, client.bind, *addr).await {
                        return Err(Error::forbidden(format!(
                            "the join token does not belong to this cluster or is no longer \
                             valid: the peer {addr} presented a certificate from another \
                             cluster CA (a token issued before a restore, or by another \
                             cluster); create a new token with nca machine invite"
                        )));
                    }
                    last = e
                }
                Err(_) => last = Error::unavailable("join request timed out"),
            }
        }
        tracing::warn!(attempt, error = %last, "join attempt failed; retrying");
        tokio::time::sleep(backoff).await;
        backoff = (backoff * 2).min(Duration::from_secs(10));
    }
    let r = resp.ok_or(last)?;
    let ca = Ca {
        cert_pem: r.ca_pem,
        key_pem: String::new(),
    };
    if !auth::ct_eq(ca.fingerprint().as_bytes(), token.ca_fingerprint.as_bytes()) {
        return Err(Error::forbidden(
            "the cluster CA does not match the join token",
        ));
    }
    let identity = Identity {
        machine: r.machine,
        install_id: install,
        cluster: r.cluster_id,
        cert: MachineCert {
            cert_pem: r.cert_pem,
            key_pem: private_key,
        },
        keys: ClusterKeys {
            ca: Ca {
                key_pem: r
                    .control_plane
                    .as_ref()
                    .map(|keys| keys.ca_key_pem.clone())
                    .unwrap_or_default(),
                ..ca
            },
            worker_ca: Ca {
                cert_pem: r.worker_ca_pem,
                key_pem: r
                    .control_plane
                    .as_ref()
                    .map(|keys| keys.worker_ca_key_pem.clone())
                    .unwrap_or_default(),
            },
            data_key: r
                .control_plane
                .as_ref()
                .map(|keys| auth::key32_from_b64(&keys.data_key).map(DataKey))
                .transpose()?,
        },
        admin_sans: match &r.control_plane {
            Some(keys) => machine_admin_sans(&node.cfg, &keys.admin_sans, &own_admin_sans)?,
            None => Vec::new(),
        },
    };
    auth::PeerTls::new(&identity)?;
    write_ca_pem(&node.cfg, &identity.keys.ca.cert_pem)?;
    store_identity(local, &identity, r.block, advertise, &r.voters)?;
    tracing::info!(machine = %r.machine, "joined the cluster");
    Ok(r.machine)
}

/// Whether the peer at `addr` completes a TCP connection but presents a certificate that the
/// join token's pinned CA (`tls`) did not issue: the token belongs to another cluster, or to
/// this cluster before a restore gave it a new CA. A peer that is down or slow is `false`.
async fn foreign_ca(
    tls: &std::sync::Arc<rustls::ClientConfig>,
    bind: Option<std::net::IpAddr>,
    addr: std::net::SocketAddr,
) -> bool {
    use rustls::CertificateError;
    let Ok(name) = rustls::pki_types::ServerName::try_from(addr.ip().to_string()) else {
        return false;
    };
    let probe = async {
        let tcp = crate::api::client::connect_tcp(bind, addr).await?;
        tokio_rustls::TlsConnector::from(tls.clone())
            .connect(name, tcp)
            .await
    };
    match tokio::time::timeout(Duration::from_secs(10), probe).await {
        Ok(Err(e)) => e
            .get_ref()
            .and_then(|inner| inner.downcast_ref::<rustls::Error>())
            .is_some_and(|e| {
                matches!(
                    e,
                    rustls::Error::InvalidCertificate(
                        CertificateError::UnknownIssuer | CertificateError::BadSignature
                    )
                )
            }),
        _ => false,
    }
}

/// Enrol a machine using the role carried by its join token.
pub async fn handle_join(
    cluster: &crate::NodeCluster,
    token_bearer: &str,
    req: JoinRequest,
) -> Result<JoinResponse> {
    Ok(handle_join_for_role(cluster, token_bearer, req, None)
        .await?
        .0)
}

/// Serving side of enrolment (rule "Join"): one identity per `install_id`. Also returns the
/// join token's id when this request registered the machine (`None` for a retry).
pub(crate) async fn handle_join_for_role(
    cluster: &crate::NodeCluster,
    token_bearer: &str,
    mut req: JoinRequest,
    expected_role: Option<crate::v2::wire::MachineRole>,
) -> Result<(JoinResponse, Option<TokenId>)> {
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine holds no Raft state; try a voter"))?;
    let state = cluster
        .group_state()
        .ok_or_else(|| Error::unavailable("this machine holds no Raft state; try a voter"))?;
    validate_info(&req.info)?;
    raft.read_barrier().await?;
    // The lookup refuses inactive tokens. A token's role is fixed at issuance, and registration
    // rechecks the token and charges the use in the state transaction.
    let (token_id, row) = auth::lookup_bearer(state, token_bearer)?;
    use crate::v2::wire::MachineRole;
    let token_role = match auth::Role::parse(&row.role) {
        auth::Role::Join => MachineRole::Worker,
        auth::Role::JoinControlPlane => MachineRole::Controller,
        _ => {
            // Any other credential is judged as on every other route first: one that is not
            // valid there (expired, too) is `401`; only a valid one of the wrong kind is `403`.
            crate::api::v2::scope::authenticate_bearer(cluster, state, token_bearer)?;
            return Err(Error::forbidden("only a join token may enrol a machine"));
        }
    };
    if expected_role.is_some_and(|role| role != token_role) {
        return Err(Error::forbidden(
            "join token does not allow the requested machine role",
        ));
    }
    // Labels of a worker invite apply to every machine that joins with it (v2.md §11.4).
    if let Some(record) = state.token_record(&token_id)? {
        for (k, v) in record.labels {
            req.info.labels.insert(k, v);
        }
    }
    let recipient_key = auth::csr_key_id(&req.csr_pem)?;
    let existing = state.machine_by_install_id(req.install_id)?;
    let mut registered = None;
    let (id, block) = match existing {
        Some(rec) => {
            // A retry: same token, same identity, until the machine is joined.
            if rec.token.as_ref() != Some(&token_id) {
                return Err(Error::conflict(
                    "this install is registered with another token",
                ));
            }
            if rec.joined {
                return Err(Error::conflict("this install has already joined"));
            }
            (rec.id, rec.block)
        }
        None => {
            // apply(RegisterMachine) is where expiry and uses are charged; these checks only
            // answer early.
            let now = now_ms();
            if row.expires_at.is_some_and(|at| at <= now) {
                return Err(Error::unauthenticated("join token expired"));
            }
            if row.uses_left == Some(0) {
                return Err(Error::unauthenticated("join token has no uses left"));
            }
            match commit(
                raft,
                Command::RegisterMachine {
                    install_id: req.install_id,
                    token: token_id.clone(),
                    info: req.info.clone(),
                    recipient_key: Some(recipient_key.clone()),
                },
            )
            .await?
            {
                Outcome::Machine { id, block } => {
                    registered = Some(token_id.clone());
                    (id, block)
                }
                other => {
                    // A replayed or unexpected outcome: read the committed record.
                    tracing::warn!(?other, "register returned no identity; reading it back");
                    let rec = state
                        .machine_by_install_id(req.install_id)?
                        .ok_or_else(|| Error::unavailable("registration not visible yet"))?;
                    (rec.id, rec.block)
                }
            }
        }
    };
    let (committed_key, control) = state
        .machine_identity(id)?
        .ok_or_else(|| Error::unavailable("the committed machine has no recipient identity"))?;
    if committed_key != recipient_key {
        return Err(Error::conflict(
            "this installation is bound to another recipient key",
        ));
    }
    let mut sans = req.info.addresses.clone();
    if !sans.contains(&req.info.advertise.ip()) {
        sans.push(req.info.advertise.ip());
    }
    let keys = &cluster.identity.keys;
    let issuer = if control { &keys.ca } else { &keys.worker_ca };
    let cert_pem = issuer.issue_csr(id, &sans, control, &req.csr_pem)?;
    let voters = voter_addrs(raft, state)?;
    let response = JoinResponse {
        machine: id,
        cluster_id: cluster.identity.cluster,
        block,
        ca_pem: keys.ca.cert_pem.clone(),
        worker_ca_pem: keys.worker_ca.cert_pem.clone(),
        cert_pem,
        control_plane: if control {
            Some(ControlPlaneJoinKeys {
                ca_key_pem: keys.ca.key_pem.clone(),
                worker_ca_key_pem: keys.worker_ca.key_pem.clone(),
                data_key: auth::b64(&keys.vault_key()?.0),
                admin_sans: state.admin_sans()?,
            })
        } else {
            None
        },
        seeds: voters.clone(),
        voters,
    };
    Ok((response, registered))
}

fn validate_info(info: &MachineInfo) -> Result<()> {
    if info.hostname.is_empty() || info.hostname.len() > 253 {
        return Err(Error::invalid("bad hostname"));
    }
    if info.advertise.ip().is_unspecified() || info.advertise.port() == 0 {
        return Err(Error::invalid("bad advertise address"));
    }
    if info.addresses.len() > 64 || info.labels.len() > 64 {
        return Err(Error::invalid("too many addresses or labels"));
    }
    for (k, v) in &info.labels {
        if k.is_empty() || k.len() > 63 || v.len() > 63 {
            return Err(Error::invalid("bad label"));
        }
    }
    Ok(())
}

/// Advertise addresses of the current voters.
pub fn voter_addrs(
    raft: &crate::raft::RaftHandle,
    state: &crate::state::StateReader,
) -> Result<Vec<SocketAddr>> {
    let mut out = Vec::new();
    for v in raft.membership().voters {
        if let Some(a) = raft.node_addr(v) {
            out.push(a);
        } else if let Some(rec) = state.machine(v)? {
            out.push(rec.info.advertise);
        }
    }
    Ok(out)
}

/// For the peer router, on every call authenticated by a machine certificate (rules "Join"
/// and "Boot fencing"): `gone` if the machine has no record (removed), and the first call of
/// an enrolled but not yet joined machine commits `joined = true`. Voters only; elsewhere a
/// no-op.
pub async fn on_peer_call(cluster: &crate::NodeCluster, from: MachineId) -> Result<()> {
    let (Some(raft), Some(state)) = (cluster.raft.as_ref(), cluster.group_state()) else {
        return Ok(());
    };
    match state.machine(from)? {
        None => {
            // Stale local state could miss a fresh registration: confirm before `gone`.
            raft.read_barrier().await?;
            if state.machine(from)?.is_none() {
                return Err(Error::gone("this machine was removed from the cluster"));
            }
            Ok(())
        }
        Some(rec) if !rec.joined => {
            commit(
                raft,
                Command::SetMachineState {
                    id: from,
                    state: None,
                    reachable: None,
                    joined: Some(true),
                    labels: None,
                },
            )
            .await?;
            Ok(())
        }
        Some(_) => Ok(()),
    }
}

// ───────────────────────────── voters ─────────────────────────────

/// Standbys kept beside the voters.
const MAX_LEARNERS: usize = 2;

/// Leader task: keeps one voter until three machines are enrolled, then three, plus up to
/// two standbys; promotes only caught-up learners; replaces a leaving voter first.
/// One membership change per tick; `RaftHandle` re-checks each against the effective
/// configuration when it runs. Never acts on a SWIM hint: an unreachable voter is never
/// removed here (`nca machine leave --force` does that).
#[derive(Default)]
pub struct VoterTask {
    last_learner_candidate: Option<MachineId>,
}

/// One decision of the voter loop, from committed state and the Raft view. Pure.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum VoterAction {
    RemoveLearner(MachineId),
    Promote(MachineId),
    RemoveVoter(MachineId),
    AddLearner(MachineId, SocketAddr),
    Nothing,
}

pub fn decide(
    membership: &crate::raft::Membership,
    machines: &[MachineRecord],
    caught_up: &dyn Fn(MachineId) -> bool,
) -> VoterAction {
    decide_after(membership, machines, caught_up, None)
}

fn decide_after(
    membership: &crate::raft::Membership,
    machines: &[MachineRecord],
    caught_up: &dyn Fn(MachineId) -> bool,
    last_learner_candidate: Option<MachineId>,
) -> VoterAction {
    let rec = |id: MachineId| machines.iter().find(|m| m.id == id);
    let staying = |id: MachineId| {
        rec(id).is_some_and(|m| {
            m.joined
                && matches!(
                    m.state,
                    OperationalState::Active | OperationalState::Cordoned
                )
        })
    };
    let enrolled = machines.iter().filter(|m| m.joined).count();
    let target = if enrolled >= 3 { 3 } else { 1 };
    // 1. Standbys that left or vanished go first.
    if let Some(l) = membership.learners.iter().find(|l| !staying(**l)) {
        return VoterAction::RemoveLearner(*l);
    }
    let leaving: Vec<MachineId> = membership
        .voters
        .iter()
        .copied()
        .filter(|v| !staying(*v))
        .collect();
    let staying_voters = membership.voters.len() - leaving.len();
    let ready = membership.learners.iter().copied().find(|l| caught_up(*l));
    // 2. Replace a leaving voter: promote a caught-up standby first, then remove it. Without
    // a standby that can take the seat the leaving voter still goes, as long as a voter
    // stays: a leave never waits for a machine that may never come (`RaftHandle::remove`
    // re-checks that the voters left keep a healthy quorum, and the leave itself was
    // refused if it would not).
    if !leaving.is_empty() {
        if staying_voters < target.max(1)
            && let Some(l) = ready
        {
            return VoterAction::Promote(l);
        }
        // A draining voter keeps its seat unless a standby replaces it (above).
        let gone = |v: &MachineId| rec(*v).is_none_or(|m| m.state == OperationalState::Leaving);
        let next = if staying_voters >= target.max(1) {
            leaving.first()
        } else if staying_voters >= 1 {
            leaving.iter().find(|v| gone(v))
        } else {
            None
        };
        if let Some(v) = next {
            return VoterAction::RemoveVoter(*v);
        }
    } else if membership.voters.len() < target {
        // 3. Grow to the target.
        if let Some(l) = ready {
            return VoterAction::Promote(l);
        }
    }
    // 4. Keep up to two warm standbys.
    if membership.learners.len() < MAX_LEARNERS {
        let start = last_learner_candidate
            .and_then(|id| machines.iter().position(|m| m.id == id))
            .map_or(0, |index| index + 1);
        if let Some(c) = machines
            .iter()
            .cycle()
            .skip(start)
            .take(machines.len())
            .find(|m| {
                m.eligible()
                    && !membership.voters.contains(&m.id)
                    && !membership.learners.contains(&m.id)
            })
        {
            return VoterAction::AddLearner(c.id, c.info.advertise);
        }
    }
    VoterAction::Nothing
}

#[async_trait]
impl crate::leader::LeaderTask for VoterTask {
    fn name(&self) -> &'static str {
        "voters"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        (cfg.raft_heartbeat * 4).max(Duration::from_millis(200))
    }
    async fn tick(&mut self, ctx: &crate::leader::LeaderContext) -> Result<()> {
        let machines = ctx.state.trusted_machines()?;
        let membership = ctx.raft.membership();
        let raft = ctx.raft.clone();
        let action = decide_after(
            &membership,
            &machines,
            &|id| raft.is_caught_up(id),
            self.last_learner_candidate,
        );
        let r = match &action {
            VoterAction::Nothing => Ok(()),
            // A leader that leaves hands leadership to a staying voter first; the new leader's
            // voter task then removes it.
            VoterAction::RemoveVoter(id) if *id == ctx.me => {
                let staying = |v: &MachineId| {
                    machines.iter().any(|m| {
                        m.id == *v
                            && m.joined
                            && m.reachable
                            && matches!(
                                m.state,
                                OperationalState::Active | OperationalState::Cordoned
                            )
                    })
                };
                match membership
                    .voters
                    .iter()
                    .find(|v| **v != ctx.me && staying(v) && raft.is_caught_up(**v))
                {
                    Some(to) => {
                        tracing::info!(to = %to, "leaving leader hands leadership over");
                        ctx.raft.transfer_leader(*to).await
                    }
                    None => Err(Error::unavailable(
                        "the leaving leader waits for a caught-up voter to hand leadership to",
                    )),
                }
            }
            VoterAction::RemoveLearner(id) | VoterAction::RemoveVoter(id) => {
                ctx.raft.remove(*id).await
            }
            VoterAction::Promote(id) => ctx.raft.promote(*id).await,
            VoterAction::AddLearner(id, addr) => {
                // A failed TCP capability probe must not pin the next pass to
                // this candidate. Continue around the list, including retries.
                self.last_learner_candidate = Some(*id);
                ctx.raft.add_learner(*id, *addr).await
            }
        };
        if action != VoterAction::Nothing {
            tracing::info!(?action, ok = r.is_ok(), "voter management");
        }
        // Keep the leader's own voter list current; followers do so from their Raft view.
        if let Ok(v) = voter_addrs(&ctx.raft, &ctx.state) {
            let _ = store_voters(&ctx.local, &v);
        }
        r
    }
}

// ───────────────────────────── backup and restore ─────────────────────────────

/// Backup-only cluster ID and vault key. Signing keys remain on the control plane.
const BACKUP_KEYS_TABLE: &str = "nca_backup_keys";

/// `nca cluster backup FILE`: snapshot the data with mode 0600 from the first byte, take every
/// recoverable credential out of the copy ([`strip_credentials`]), add the cluster ID and the
/// vault key, rebuild the copy from its live rows (`VACUUM`), then seal it with the trailer that
/// names its format and carries the SHA-256 of its content ([`backup_file`], DECISIONS 37). The
/// file appears at `path` only once it is complete. Raft snapshots are not made here and keep
/// the whole state.
pub async fn backup(cluster: &crate::NodeCluster, path: &std::path::Path) -> Result<()> {
    let state = cluster
        .group_state()
        .ok_or_else(|| Error::unavailable("backup runs on a voter"))?;
    if let Some(raft) = &cluster.raft {
        raft.read_barrier().await?;
    }
    if path.exists() {
        return Err(Error::conflict("backup file already exists"));
    }
    let conn = state.conn.clone();
    let id = cluster.identity.clone();
    let path = path.to_path_buf();
    tokio::task::spawn_blocking(move || -> Result<()> {
        let stage_path = path.with_file_name(format!(".backup-{}.db", uuid::Uuid::new_v4()));
        drop(create_private_db(&stage_path)?);
        let stage = StagedRestore(stage_path);
        {
            let c = conn
                .lock()
                .map_err(|_| Error::internal("state.db lock poisoned"))?;
            c.execute("VACUUM INTO ?1", [stage.0.to_string_lossy().as_ref()])?;
        }
        let b = rusqlite::Connection::open(&stage.0)?;
        strip_credentials(&b)?;
        b.execute_batch(&format!(
            "CREATE TABLE {BACKUP_KEYS_TABLE} (key TEXT PRIMARY KEY, value BLOB NOT NULL);"
        ))?;
        let rows: [(&str, Vec<u8>); 2] = [
            (keys::CLUSTER_ID, id.cluster.to_string().into_bytes()),
            (keys::DATA_KEY, id.keys.vault_key()?.0.to_vec()),
        ];
        for (k, v) in rows {
            b.execute(
                &format!("INSERT INTO {BACKUP_KEYS_TABLE} (key, value) VALUES (?1, ?2)"),
                rusqlite::params![k, v],
            )?;
        }
        // Rebuilt from its live rows: no free page or unused space keeps a cleared cell.
        b.execute_batch("VACUUM")?;
        drop(b);
        backup_file::seal(&stage.0)?;
        match std::fs::hard_link(&stage.0, path) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                Err(Error::conflict("backup file already exists"))
            }
            Err(e) => Err(e.into()),
        }
    })
    .await
    .map_err(|e| Error::internal(format!("backup task: {e}")))?
}

/// Clear, in a backup's staged copy, every credential that its vault key would open. The state
/// database keeps each key and token only as a hash, except in `token.sealed_response`: the
/// complete answer of `POST /v3/tokens` and `POST /v3/machines:invite` (the key, or the join
/// token with its bootstrap script), kept for an idempotent retry for 24 hours, and the key of
/// each run in flight (`token.run`). The live database keeps them; a restore deletes every
/// token row anyway ([`reset_restored_state`]).
///
/// No rollback journal is written (it would hold the pages being cleared; a failed backup
/// discards the stage anyway), `secure_delete` overwrites the cleared cells where they were,
/// and the final `VACUUM` of [`backup`] leaves no free page or unused space behind.
fn strip_credentials(b: &rusqlite::Connection) -> Result<()> {
    let mode: String = b.query_row("PRAGMA journal_mode = OFF", [], |r| r.get(0))?;
    if !mode.eq_ignore_ascii_case("off") {
        return Err(Error::internal(format!(
            "backup stage journal mode stayed {mode}"
        )));
    }
    b.execute_batch(
        "PRAGMA secure_delete = ON;
         UPDATE token SET sealed_response = NULL WHERE sealed_response IS NOT NULL;",
    )?;
    Ok(())
}

struct Restored {
    data_key: DataKey,
    cluster_id: uuid::Uuid,
    max_machine: u64,
}

struct StagedRestore(PathBuf);

impl Drop for StagedRestore {
    fn drop(&mut self) {
        remove_db(&self.0);
    }
}

/// Validate and prepare a private copy on the destination filesystem. The live
/// database is published only after the copy and restored identity are ready.
///
/// The file's trailer, length and checksum are verified before anything is written under
/// `data_dir` ([`backup_file::verify`], DECISIONS 37); the copy hashes the content again, so a
/// file that changes in between is refused as well, and its staged copy goes with the refusal.
fn prepare_restore(
    file: &Path,
    data_dir: &Path,
    authority: &recovery::Claim,
) -> Result<(StagedRestore, Restored)> {
    if !file.is_file() {
        return Err(Error::not_found("backup file not found"));
    }
    let mut source = std::fs::File::open(file)?;
    let verified = backup_file::verify(&mut source)?;
    let path = data_dir.join(format!(".restore-{}.db", uuid::Uuid::new_v4()));
    let mut copy = create_private_db(&path)?;
    let stage = StagedRestore(path);
    backup_file::copy_content(&mut source, &verified, &mut copy)?;
    drop(copy);

    let restored = reset_restored_state(&stage.0, authority)?;
    std::fs::File::open(&stage.0)?.sync_all()?;
    Ok((stage, restored))
}

fn create_private_db(path: &Path) -> Result<std::fs::File> {
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    Ok(options.open(path)?)
}

/// Remove backup-only keys and reset log positions for a new Raft group.
fn reset_restored_state(path: &Path, authority: &recovery::Claim) -> Result<Restored> {
    let mut c = rusqlite::Connection::open(path)?;
    let check = c.query_row("PRAGMA quick_check", [], |row| row.get::<_, String>(0));
    if !matches!(check.as_deref(), Ok("ok")) {
        return Err(Error::invalid("backup is not a complete SQLite database"));
    }
    // Keep all staged changes in the main file before it is moved into place.
    let journal_mode: String = c.query_row("PRAGMA journal_mode = DELETE", [], |row| row.get(0))?;
    if !journal_mode.eq_ignore_ascii_case("delete") {
        return Err(Error::invalid("backup journal mode could not be reset"));
    }
    // No migration (DECISIONS 22): a backup of nca 1.0.0 (or of a later format) is refused
    // before anything is read from it, and nothing is written under the data directory.
    if let Some(found) = crate::state::foreign_state_format(&c, "main")? {
        return Err(Error::invalid(crate::state::state_format_refusal(
            "this backup",
            found,
            "restore it with the nca version that wrote it, or create a new cluster with this \
             version and deploy your apps again",
        )));
    }
    let get = |k: &str| -> Result<Vec<u8>> {
        c.query_row(
            &format!("SELECT value FROM {BACKUP_KEYS_TABLE} WHERE key = ?1"),
            [k],
            |r| r.get::<_, Vec<u8>>(0),
        )
        .map_err(|_| Error::invalid(format!("backup lacks {k}")))
    };
    let text = |v: Vec<u8>| String::from_utf8(v).map_err(|_| Error::invalid("bad backup key"));
    let key32 = |v: Vec<u8>| {
        <[u8; 32]>::try_from(v.as_slice()).map_err(|_| Error::invalid("bad backup key length"))
    };
    let cluster_id: uuid::Uuid = text(get(keys::CLUSTER_ID)?)?
        .parse()
        .map_err(|_| Error::invalid("bad cluster id in backup"))?;
    if cluster_id != authority.cluster {
        return Err(Error::forbidden(
            "current restore authority belongs to a different cluster",
        ));
    }
    let data_key = DataKey(key32(get(keys::DATA_KEY)?)?);
    let settings = c.query_row(
        "SELECT spec FROM resource WHERE kind = 'cluster' AND app = '' AND name = 'cluster'",
        [],
        |row| row.get::<_, String>(0),
    )?;
    if serde_json::from_str::<ClusterSettings>(&settings)?.id != cluster_id {
        return Err(Error::invalid("backup settings name a different cluster"));
    }
    let meta = |key| -> Result<u64> {
        let value: i64 = c.query_row(
            "SELECT COALESCE((SELECT value FROM state_meta WHERE key = ?1), 0)",
            [key],
            |r| r.get(0),
        )?;
        u64::try_from(value).map_err(Error::internal)
    };
    if meta("authorization_epoch")? > authority.authorization_epoch {
        return Err(Error::forbidden(
            "the restore authority is older than the backup's authorization state",
        ));
    }
    let mut max_machine = meta("machine_seq")?.max(authority.machine_high_water);
    {
        let mut stmt =
            c.prepare("SELECT id FROM machine UNION ALL SELECT id FROM removed_machine")?;
        let ids = stmt.query_map([], |r| r.get::<_, String>(0))?;
        for id in ids {
            let m = id?.parse::<MachineId>()?;
            max_machine = max_machine.max(m.0);
        }
    }
    if max_machine >= i64::MAX as u64 {
        return Err(Error::invalid("the restored machine ID space is exhausted"));
    }
    c.execute_batch("PRAGMA secure_delete=ON; PRAGMA foreign_keys=ON;")?;
    c.execute_batch(crate::state::schema::STATE_DB)?;
    let tx = c.transaction()?;
    tx.execute_batch(&format!(
        "DROP TABLE {BACKUP_KEYS_TABLE};
         INSERT OR IGNORE INTO retired_overlay_key SELECT public_key FROM machine_overlay;
         INSERT OR IGNORE INTO retired_recipient_key SELECT recipient_key FROM machine_identity;
         DELETE FROM machine_overlay;
         DELETE FROM machine_identity;
         DELETE FROM token;
         DELETE FROM raft_meta;
         INSERT OR IGNORE INTO removed_machine (id, install_id) SELECT id, install_id FROM machine;
         UPDATE applied SET log_idx = 0;
         UPDATE machine SET state = 'leaving', joined = 0, reachable = 0, changed_at = 0;
         UPDATE allocation SET changed_at = 0;"
    ))?;
    for key in &authority.overlay_keys {
        tx.prepare_cached("INSERT OR IGNORE INTO retired_overlay_key (public_key) VALUES (?1)")?
            .execute([key])?;
    }
    for key in &authority.recipient_keys {
        tx.prepare_cached(
            "INSERT OR IGNORE INTO retired_recipient_key (recipient_key) VALUES (?1)",
        )?
        .execute([key])?;
    }
    // Every machine record is an old machine, fenced by its tombstone: nothing it held can be
    // confirmed released any more. Its allocations go now, as in a forced removal, so the
    // restored leader removes each old machine, empty and leaving, with `machine.left`, and
    // places its pods again.
    //
    // A run whose attempt was in flight there ends exactly once, in this order:
    // 1. a cron run ends `failed` ("lost in the restore"), done and not retried (DECISIONS 28,
    //    [`end_lost_cron_runs`]);
    // 2. every other attempt there becomes `unknown`, as in a forced removal. Those are handler
    //    attempts: `init` records each one `failed` ([`restart_handler_runs`]), so the handler
    //    task delivers its event again with a new attempt (at least once, v2.md §15). An
    //    attempt of any other run is retried by the job pass once its machine is removed, which
    //    the restored leader does at its first pass. Nothing stays `unknown`.
    let now = now_ms();
    end_lost_cron_runs(&tx, now)?;
    tx.execute(
        "UPDATE job_run SET state = 'unknown' WHERE state IN ('pending', 'running')
         AND (id, attempt) IN (SELECT id, attempt FROM job_attempt
                               WHERE machine IN (SELECT id FROM machine))",
        [],
    )?;
    let pods: std::collections::BTreeSet<(String, String)> = tx
        .prepare("SELECT DISTINCT instance FROM allocation")?
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?
        .into_iter()
        .map(|i| i.parse::<InstanceId>().map(|i| (i.app, i.pod)))
        .collect::<Result<_>>()?;
    // Child rows (secret pins, receipts) cascade.
    tx.execute_batch("DELETE FROM allocation_extra; DELETE FROM allocation;")?;
    // The rows of a generation that is no longer held nor current go with its last
    // allocation (`state::db::delete_alloc`); a job attempt's pod name holds a `.`.
    for (app, pod) in pods.iter().filter(|(_, pod)| !pod.contains('.')) {
        for table in ["generation_digest", "pinned_secret"] {
            tx.execute(
                &format!(
                    "DELETE FROM {table} WHERE app = ?1 AND pod = ?2 AND NOT EXISTS (
                         SELECT 1 FROM resource WHERE kind = 'pod' AND app = ?1 AND name = ?2
                         AND generation <= {table}.generation)"
                ),
                rusqlite::params![app, pod],
            )?;
        }
    }
    crate::state::webhook::reset_for_new_group(&tx)?;
    reset_machine_bound_state(&tx, now)?;
    let pagination_epoch = (uuid::Uuid::new_v4().as_u128() % i64::MAX as u128) as i64 + 1;
    let authorization_epoch = i64::try_from(authority.authorization_epoch)
        .map_err(Error::internal)?
        .checked_add(1)
        .ok_or_else(|| Error::invalid("authorization epoch is exhausted"))?;
    for (key, value) in [
        ("admin_pagination_epoch", pagination_epoch),
        (
            "machine_seq",
            i64::try_from(max_machine).map_err(Error::internal)?,
        ),
        ("authorization_epoch", authorization_epoch),
    ] {
        tx.execute("INSERT INTO state_meta (key, value) VALUES (?1, ?2) ON CONFLICT(key) DO UPDATE SET value = excluded.value", rusqlite::params![key, value])?;
    }
    tx.commit()?;
    Ok(Restored {
        data_key,
        cluster_id,
        max_machine,
    })
}

/// What a restore keeps and what it resets, table by table (1.1.0 state).
///
/// Kept, because it is what the cluster is: the declarations and their history (`resource`,
/// `revision`, `app_decl`, `decl`, `revision_v2`, `deployment`, `rollout_state`,
/// `generation_digest`, `pinned_secret`, `pod_scale_clock`, `handler`), secrets and their
/// versions (`secret`, `secret_version`, `secret_version_floor`,
/// `secret_meta`; the data key comes with the backup), `cluster_config` (the cluster-wide
/// admin SANs among it), usage (`usage_run`, `usage_report`, `usage_volume`), the event log and every counter in `state_meta` (event, machine,
/// shortage and revision sequences never go back), cron runs and occurrences (`run`,
/// `job_run`, `cron_run`, `cron_occurrence`), handler cursors and deliveries, webhook cursors,
/// delivery log and dead letters (webhooks and handlers deliver at least once, so events after
/// the backup's cursors are delivered again), volumes (`volume_v2` with its provisioned disks
/// and pending request, `volume_gone`, `volume_home`: a retained volume stays `retained` and a
/// provisioned one is neither deleted nor created again), and the machine records with their
/// blocks until the restored leader removes them.
///
/// Reset in [`reset_restored_state`]: credentials and trust (every token, including join
/// tokens and per-run handler keys, machine identities and overlay keys; the restored cluster
/// has new signing roots, see [`init`]), Raft positions, and the old machines' membership:
/// every machine record is `leaving`, not joined and committed unreachable, and is fenced by
/// a tombstone. No old machine is listed (`GET /v3/machines` skips tombstoned records,
/// DECISIONS 27 and 40). A fenced machine never reports again, so its allocations are released
/// at once, as in a forced removal, and the restored leader removes each old machine as an
/// empty leaving machine (`machine.left`), exactly as a forced removal does
/// (`state::machines::remove`):
///
/// - its stateless pods are placed again on machines as they join;
/// - a slot of a declared local persistent volume whose data was on it keeps its `volume_home`
///   naming the machine that is gone, so the slot stays pending and its volume status says the
///   data was on a machine that is gone (way out: remove the volume or the app and declare it
///   again; G14, FT-304);
/// - an external disk attached to it is detached through the volume protocol's request (forced,
///   since the machine is gone) and attached to the slot's new machine only once it is
///   detached, so no two machines ever hold one disk.
///
/// Runs in flight on the old machines end once each (see [`reset_restored_state`]): cron runs
/// `failed` with [`RUN_LOST_IN_RESTORE`] ([`end_lost_cron_runs`]), handler attempts `failed` in
/// [`init`] so their event is delivered again.
///
/// Reset here, because it describes machines that are no longer members or a moment that has
/// passed: idempotency records (bound to tokens that no longer exist), SWIM suspicion and idle
/// episodes of the old machines, open shortage episodes (the restored leader opens new ones,
/// with new ids, for what is pending in the restored cluster), running drain episodes
/// (failed: the machine is leaving), the open usage meters of the old machines (closed at
/// their last settled report: nothing is invented for the time between the backup and the
/// restore), the resume cursor of every cron of the API (moved to now, so missed
/// occurrences are skipped, never replayed), and (1.2.3) the usage accumulator and outbox of a
/// `UsageWebhook` (discarded; the batch id series grows by one and metering starts at now).
fn reset_machine_bound_state(tx: &rusqlite::Transaction<'_>, now: Millis) -> Result<()> {
    tx.execute_batch(
        "DELETE FROM idempotency;
         DELETE FROM machine_suspicion;
         DELETE FROM machine_idle_episode;
         UPDATE usage_meter SET released_ms = settled_ms WHERE released_ms IS NULL;",
    )?;
    tx.execute(
        "UPDATE shortage SET closed_at = ?1 WHERE closed_at IS NULL",
        [now],
    )?;
    tx.execute(
        "UPDATE drain_episode SET state = ?1, message = ?2, finished_at = ?3 WHERE state = ?4",
        rusqlite::params![
            crate::state::drain::FAILED,
            "the cluster was restored from a backup",
            now,
            crate::state::drain::RUNNING
        ],
    )?;
    // The engine key of a cron of the API is `<app_id>/<cron_id>`, or `_crons/<cron_id>`
    // without an app (`state::decl_cron::CronDecl::key`). A paused cron stays paused; its
    // resume moves the cursor again.
    tx.execute(
        "INSERT INTO cron_state (cron, paused, cursor)
         SELECT COALESCE(json_extract(declared, '$.app_id'), '_crons') || '/' || id, 0, ?1
         FROM decl WHERE kind = 'cron'
         ON CONFLICT(cron) DO UPDATE SET cursor = MAX(cursor, excluded.cursor)",
        [now],
    )?;
    // (1.2.3) The backup's usage rows and outbox go; the batch id series grows by one.
    crate::state::usage::reset_for_restore(tx, now)?;
    Ok(())
}

/// The message of a cron run whose attempt was lost in a restore (DECISIONS 28).
const RUN_LOST_IN_RESTORE: &str = "the run was lost in the restore: its attempt was running on a \
     machine of the cluster before the restore and is not retried";

/// DECISIONS 28: a cron run of the API whose latest attempt was placed on a machine of the old
/// cluster (every machine record is one) never hears from it again. That attempt and its run
/// end `failed` with [`RUN_LOST_IN_RESTORE`]: no retry (the run is done) and no replay of
/// missed occurrences (the cursor moves in [`reset_machine_bound_state`]). The run ends once:
/// `run.failed` is recorded here as `apply` records it when a run ends (`state::decl_cron`
/// `sync_run`), and a finished run never changes again. The attempt's allocation goes with
/// it, as when an attempt ends in apply; its usage meter is closed with the old machines'. An
/// attempt already `unknown` in the backup (its machine was committed unreachable) is lost
/// the same way. A run whose next attempt was not placed yet is left to the job pass of the
/// restored cluster.
fn end_lost_cron_runs(tx: &rusqlite::Transaction<'_>, now: Millis) -> Result<()> {
    let lost: Vec<(String, String, String, String, i64, Option<String>)> = {
        let mut st = tx.prepare(
            "SELECT r.id, r.app, r.job, c.cron_id, j.attempt, a.machine FROM run r
             JOIN cron_run c ON c.id = r.id
             JOIN job_run j ON j.id = r.id
               AND j.attempt = (SELECT MAX(attempt) FROM job_run WHERE id = r.id)
             JOIN job_attempt a ON a.id = r.id AND a.attempt = j.attempt
             WHERE r.done = 0 AND a.machine IS NOT NULL
               AND j.state IN ('pending', 'running', 'unknown')
               AND c.state NOT IN ('succeeded', 'failed', 'cancelled')",
        )?;
        let rows = st.query_map([], |r| {
            Ok((
                r.get(0)?,
                r.get(1)?,
                r.get(2)?,
                r.get(3)?,
                r.get(4)?,
                r.get(5)?,
            ))
        })?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    for (run, app, job, cron_id, attempt, machine) in lost {
        let ordinal = u32::try_from(attempt).map_err(Error::internal)?;
        // v2.md §12.1: the envelope names the cron's app (none for the engine scope `_crons`
        // of a cron without one, `state::decl_cron::NO_APP_SCOPE`) and the attempt's machine.
        let subject_app = (app != "_crons").then(|| app.clone());
        let data = crate::events::with_subject(
            serde_json::json!({
                "run_id": run, "cron_id": cron_id, "attempt": attempt,
                "exit_code": null, "message": RUN_LOST_IN_RESTORE,
            }),
            subject_app.as_deref(),
            machine.as_deref(),
        );
        let instance = InstanceId::new(app, format!("{job}.{run}"), ordinal).to_string();
        for sql in [
            "DELETE FROM allocation WHERE instance = ?1 AND generation = ?2",
            "DELETE FROM allocation_extra WHERE instance = ?1 AND generation = ?2",
        ] {
            tx.execute(sql, rusqlite::params![instance, attempt])?;
        }
        tx.execute(
            "UPDATE job_run SET state = 'failed' WHERE id = ?1 AND attempt = ?2",
            rusqlite::params![run, attempt],
        )?;
        tx.execute("UPDATE run SET done = 1 WHERE id = ?1", [&run])?;
        tx.execute(
            "UPDATE cron_run SET state = 'failed', attempt = ?2, finished_at = ?3,
               exit_code = NULL, message = ?4 WHERE id = ?1",
            rusqlite::params![run, attempt, now, RUN_LOST_IN_RESTORE],
        )?;
        append_restore_event(tx, now, event_type::RUN_FAILED, &data)?;
    }
    Ok(())
}

/// Appends one event to the restored log as `apply` does (`state::db::append_event`): the next
/// `event_seq`, which never goes back.
fn append_restore_event(
    tx: &rusqlite::Transaction<'_>,
    at: Millis,
    event_type: &str,
    data: &serde_json::Value,
) -> Result<()> {
    let seq: i64 = tx.query_row(
        "SELECT COALESCE((SELECT value FROM state_meta WHERE key = 'event_seq'), 0) + 1",
        [],
        |r| r.get(0),
    )?;
    tx.execute(
        "INSERT INTO event (seq, type, ts, data) VALUES (?1, ?2, ?3, ?4)",
        rusqlite::params![seq, event_type, at, data.to_string()],
    )?;
    tx.execute(
        "INSERT INTO state_meta (key, value) VALUES ('event_seq', ?1)
         ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        [seq],
    )?;
    Ok(())
}

/// Handler runs in flight when the backup was taken ran on machines of the old cluster,
/// which never report to the restored one. Their latest attempt is recorded failed, so the
/// handler task starts the next attempt of the same delivery on a controller of the restored
/// cluster with a new per-run key (v2.md §15: the same event, again, for as long as it
/// applies). Nothing older is delivered again. Runs on the restored machine itself, or not
/// placed yet, are left to the job pass.
async fn restart_handler_runs(
    raft: &crate::raft::RaftHandle,
    reader: &crate::state::StateReader,
    me: MachineId,
) -> Result<()> {
    let runs = reader.snapshot()?.active_runs;
    for r in runs {
        if !crate::state::handlers::is_handler_run_id(&r.run.0) {
            continue;
        }
        let Some(machine) = r.machine.filter(|m| *m != me) else {
            continue;
        };
        if !matches!(
            r.state,
            JobRunState::Pending | JobRunState::Running | JobRunState::Unknown
        ) {
            continue;
        }
        commit(
            raft,
            Command::RecordJobAttempt {
                app: r.app,
                job: r.job,
                run: r.run,
                attempt: r.attempt,
                state: JobRunState::Failed,
                machine: Some(machine),
                cron: r.cron,
            },
        )
        .await?;
    }
    Ok(())
}
