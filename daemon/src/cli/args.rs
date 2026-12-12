//! Owner: F (1.1.0: P11). Plan: CLI reference; wire: `docs/api/v2.md` §17 (one command per
//! endpoint). Every command accepts `--json` and `--context`.
//!
//! Operator commands talk to the local daemon over its Unix socket; the admin commands map
//! one to one onto the `/v2` collections. Secrets, passwords, tokens and API keys are only
//! read from stdin, never from the command line.

use clap::{Args, Parser, Subcommand, ValueEnum};
use std::net::SocketAddr;
use std::path::PathBuf;

#[derive(Parser, Debug)]
#[command(
    name = "nca",
    version,
    about = "Nabedra Container Apps: daemon and CLI",
    after_help = "Admin commands use --context NAME, else the current context, else the local \
                  daemon's socket (/run/nca/nca.sock, as root)."
)]
pub struct Cli {
    /// Machine-readable output: the API's response body, unchanged.
    #[arg(long, global = true)]
    pub json: bool,
    /// Remote context from ~/.config/nca/contexts.json (default: the current one, else the
    /// local socket; `local` names the socket).
    #[arg(long, global = true)]
    pub context: Option<String>,
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Subcommand, Debug)]
pub enum Command {
    // ── Daemon (this machine) ──
    /// Write the systemd unit and start the daemon, uninitialised.
    Install,
    /// Stop and remove the daemon (--purge: also its data, containers and network setup).
    Uninstall {
        /// Also delete the data, the node config, every container, the Docker network, the
        /// nftables tables and network devices the daemon created.
        #[arg(long)]
        purge: bool,
    },
    /// This daemon's state and, when reachable, the cluster's.
    Status,
    /// systemctl start nca
    Start,
    /// systemctl stop nca (containers keep running)
    Stop,
    /// systemctl restart nca
    Restart,
    /// The daemon's journal (journalctl -u nca).
    Logs {
        #[arg(long, short)]
        follow: bool,
    },
    /// Print the nca version.
    Version,
    /// Run the daemon in the foreground (systemd ExecStart).
    #[command(hide = true)]
    Daemon {
        #[arg(long)]
        config: Option<PathBuf>,
    },
    /// Create a new cluster on this machine; prints its admin API key once.
    Init(InitArgs),
    /// Join this machine to a cluster with a join token read from stdin.
    Join(JoinArgs),
    // ── Contexts ──
    /// Remote clusters: one endpoint and one API key each.
    #[command(subcommand)]
    Context(ContextCmd),
    // ── Cluster ──
    #[command(subcommand)]
    Cluster(ClusterCmd),
    /// Cluster events (one page, or --follow).
    Events(EventsArgs),
    /// Daemon-local webhooks of this machine (http allowed).
    #[command(subcommand)]
    Webhook(WebhookCmd),
    // ── Machines ──
    /// List machines.
    Machines(MachinesArgs),
    #[command(subcommand)]
    Machine(MachineCmd),
    // ── Apps ──
    /// List apps.
    Apps(LabelArgs),
    #[command(subcommand)]
    App(AppCmd),
    // ── Crons and runs ──
    /// List crons.
    Crons,
    #[command(subcommand)]
    Cron(CronCmd),
    // ── Credentials ──
    #[command(subcommand)]
    Token(TokenCmd),
    #[command(subcommand)]
    Secret(SecretCmd),
    #[command(subcommand)]
    Registry(RegistryCmd),
    // ── Networking ──
    #[command(subcommand)]
    Connection(ConnectionCmd),
    // ── Volumes ──
    /// List declared volumes.
    Volumes(VolumesArgs),
    #[command(subcommand)]
    Volume(VolumeCmd),
    // ── Usage and costs ──
    /// Measured usage rows.
    Usage(UsageArgs),
    /// Costs of the usage under the deployed (or a given) price sheet.
    Costs(CostsArgs),
    #[command(subcommand)]
    Prices(PricesCmd),
}

/// `--reserve-*`: resources kept for the system on this machine (both init and join).
#[derive(Args, Debug, Default)]
pub struct ReserveArgs {
    /// CPU cores kept for the system, e.g. 0.5.
    #[arg(long)]
    pub reserve_cpu: Option<f64>,
    /// Memory kept for the system, e.g. 1Gi.
    #[arg(long)]
    pub reserve_memory: Option<String>,
    /// Disk kept for the system, e.g. 10Gi.
    #[arg(long)]
    pub reserve_disk: Option<String>,
}

#[derive(Args, Debug)]
pub struct InitArgs {
    #[arg(long)]
    pub name: String,
    /// host:port other machines and clients dial (the admin certificate covers its IP).
    #[arg(long)]
    pub advertise: SocketAddr,
    /// Extra DNS name or IP for the admin certificate of every controller (repeatable).
    #[arg(long = "admin-san", value_name = "NAME_OR_IP")]
    pub admin_san: Vec<String>,
    #[arg(long, default_value = "100.64.0.0/10")]
    pub pod_cidr: String,
    #[arg(long, default_value_t = 24)]
    pub machine_prefix: u8,
    /// Start a fresh cluster from a backup file.
    #[arg(long)]
    pub restore: Option<PathBuf>,
    /// Current signed restore authority, provisioned independently of the backup.
    #[arg(long, requires = "restore")]
    pub restore_authority: Option<PathBuf>,
    /// SHA-256 of the current authority from the independent trust source.
    #[arg(long, requires = "restore")]
    pub restore_authority_sha256: Option<String>,
    /// Name of the context the API key is saved under (default: the cluster name).
    #[arg(long, value_name = "NAME")]
    pub save_context: Option<String>,
    #[command(flatten)]
    pub reserve: ReserveArgs,
}

#[derive(Args, Debug)]
pub struct JoinArgs {
    /// A controller's host:port.
    #[arg(long)]
    pub peer: SocketAddr,
    /// Read the join token from stdin (required: tokens never go on the command line).
    #[arg(long)]
    pub token_stdin: bool,
    /// Serve ingress routes on this machine.
    #[arg(long)]
    pub ingress: bool,
    /// Address other machines dial (default: the source address toward --peer, port 7400).
    #[arg(long)]
    pub advertise: Option<SocketAddr>,
    /// Extra DNS name or IP for this controller's admin certificate (repeatable).
    #[arg(long = "admin-san", value_name = "NAME_OR_IP")]
    pub admin_san: Vec<String>,
    #[command(flatten)]
    pub reserve: ReserveArgs,
}

#[derive(Subcommand, Debug)]
pub enum ContextCmd {
    /// Save a context; the API key is read from stdin.
    Add {
        name: String,
        /// https://host[:port], host:port or host (port 7400).
        #[arg(long)]
        endpoint: String,
        /// Read the nca_v1 API key from stdin (keys never go on the command line).
        #[arg(long)]
        api_key_stdin: bool,
    },
    /// Make a context the current one (`local`: the local socket).
    Use {
        name: String,
    },
    List,
}

#[derive(Subcommand, Debug)]
pub enum ClusterCmd {
    /// GET /v2/cluster/status
    Status,
    /// GET /v2/cluster/resources
    Resources,
    /// Write a backup of the control-plane state.
    Backup {
        /// File to write (default: nca-backup-<UTC time>.db in the current directory).
        #[arg(long, short)]
        out: Option<PathBuf>,
    },
    /// Export the current restore authority for protected disaster recovery.
    RestoreAuthority {
        /// File to write (created 0600; must not exist).
        #[arg(long, short)]
        out: PathBuf,
    },
}

#[derive(Args, Debug)]
pub struct EventsArgs {
    /// Comma-separated types or `prefix.*` patterns.
    #[arg(long, value_delimiter = ',')]
    pub types: Vec<String>,
    /// Events after this cursor (event id).
    #[arg(long)]
    pub cursor: Option<u64>,
    /// Stream new events until interrupted.
    #[arg(long, short)]
    pub follow: bool,
    /// At most this many events (page mode).
    #[arg(long)]
    pub limit: Option<u32>,
    /// This daemon's own events, over the local socket.
    #[arg(long)]
    pub daemon: bool,
}

#[derive(Subcommand, Debug)]
pub enum WebhookCmd {
    Create {
        #[arg(long)]
        name: String,
        #[arg(long)]
        url: String,
        #[arg(long, value_delimiter = ',')]
        events: Vec<String>,
    },
    List,
    Update {
        name: String,
        #[arg(long)]
        url: Option<String>,
        #[arg(long, value_delimiter = ',')]
        events: Option<Vec<String>>,
    },
    Delete {
        name: String,
    },
    Test {
        name: String,
    },
    Deliveries {
        name: String,
    },
}

#[derive(Args, Debug)]
pub struct LabelArgs {
    /// k=v (repeatable; all must match).
    #[arg(long = "label", value_name = "K=V")]
    pub labels: Vec<String>,
}

#[derive(Args, Debug)]
pub struct MachinesArgs {
    #[command(flatten)]
    pub labels: LabelArgs,
    /// joining, active, suspect, unreachable, draining or left.
    #[arg(long)]
    pub status: Option<String>,
}

#[derive(Clone, Copy, Debug, ValueEnum)]
pub enum MachineRole {
    Worker,
    Controller,
}

#[derive(Subcommand, Debug)]
pub enum MachineCmd {
    Get {
        id: String,
    },
    /// k=v sets a label, k- removes it.
    Label {
        id: String,
        #[arg(required = true)]
        labels: Vec<String>,
    },
    /// Move every pod off the machine and wait until it is drained.
    Drain {
        id: String,
        /// Give up (and revert) after this long, e.g. 10m (default: no deadline).
        #[arg(long)]
        timeout: Option<String>,
    },
    /// Remove a drained, empty or unreachable machine.
    Remove {
        id: String,
        /// Fence an unreachable machine that still holds allocations.
        #[arg(long)]
        force: bool,
    },
    /// Issue a join token for a new machine (printed once).
    Invite {
        #[arg(long, value_enum, default_value = "worker")]
        role: MachineRole,
        /// Label of the new worker, k=v (repeatable).
        #[arg(long = "label", value_name = "K=V")]
        labels: Vec<String>,
        /// Token lifetime, e.g. 15m.
        #[arg(long, default_value = "15m")]
        expires_in: String,
        #[arg(long, default_value_t = 1)]
        max_uses: u32,
        /// Also write the bootstrap script (it contains the token) to this file, mode 0700.
        #[arg(long, value_name = "FILE")]
        bootstrap_out: Option<PathBuf>,
    },
    /// This machine leaves the cluster (local socket).
    Leave,
}

#[derive(Clone, Copy, Debug, ValueEnum)]
pub enum LogStreamArg {
    Stdout,
    Stderr,
    All,
}

#[derive(Subcommand, Debug)]
pub enum AppCmd {
    /// The app's declaration (the JSON `app deploy -f` reads).
    Get {
        id: String,
    },
    Status {
        id: String,
    },
    Pods {
        id: String,
    },
    Logs {
        id: String,
        #[arg(long, short)]
        follow: bool,
        /// One pod (also a handler-run pod of this app).
        #[arg(long)]
        pod: Option<String>,
        /// Last N lines per pod.
        #[arg(long)]
        tail: Option<u64>,
        #[arg(long, value_enum)]
        stream: Option<LogStreamArg>,
    },
    Start {
        id: String,
    },
    Stop {
        id: String,
    },
    /// Replace every pod (new generation, same declaration).
    Restart {
        id: String,
    },
    Remove {
        id: String,
        #[arg(long)]
        expected_revision: Option<u64>,
    },
    History {
        id: String,
    },
    /// Deploy the declaration of an earlier revision again.
    Rollback {
        id: String,
        revision: u64,
        #[arg(long)]
        expected_revision: Option<u64>,
    },
    /// Create or update an app from a JSON file (an App's to_dict(); `-` reads stdin).
    Deploy {
        #[arg(long, short = 'f', value_name = "APP_JSON")]
        file: PathBuf,
        /// Resolve image tags again even when the image string did not change.
        #[arg(long)]
        refresh_images: bool,
        #[arg(long)]
        expected_revision: Option<u64>,
        /// Wait until the deployment is ready, at most this long (e.g. 5m).
        #[arg(long, value_name = "DURATION")]
        wait: Option<String>,
    },
}

#[derive(Subcommand, Debug)]
pub enum CronCmd {
    /// The cron's declaration (the JSON `cron deploy -f` reads).
    Get {
        id: String,
    },
    /// Create or update a cron from a JSON file (a Cron's to_dict(); `-` reads stdin).
    Deploy {
        #[arg(long, short = 'f', value_name = "CRON_JSON")]
        file: PathBuf,
        #[arg(long)]
        expected_revision: Option<u64>,
    },
    Remove {
        id: String,
        #[arg(long)]
        expected_revision: Option<u64>,
    },
    Pause {
        id: String,
    },
    Resume {
        id: String,
    },
    /// Start a run now.
    Trigger {
        id: String,
    },
    /// Runs, newest first (of one cron when ID is given).
    Runs {
        id: Option<String>,
        /// pending, running, succeeded, failed or cancelled.
        #[arg(long)]
        state: Option<String>,
        #[arg(long)]
        limit: Option<u32>,
    },
    #[command(subcommand)]
    Run(RunCmd),
}

#[derive(Subcommand, Debug)]
pub enum RunCmd {
    Get {
        run: String,
    },
    Cancel {
        run: String,
    },
    Logs {
        run: String,
        #[arg(long, short)]
        follow: bool,
        #[arg(long)]
        tail: Option<u64>,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, ValueEnum)]
pub enum TokenScope {
    Admin,
    Read,
    Infrastructure,
    JoinAsWorker,
    JoinAsController,
}

impl TokenScope {
    pub fn as_str(self) -> &'static str {
        match self {
            TokenScope::Admin => "admin",
            TokenScope::Read => "read",
            TokenScope::Infrastructure => "infrastructure",
            TokenScope::JoinAsWorker => "join-as-worker",
            TokenScope::JoinAsController => "join-as-controller",
        }
    }
    pub fn is_join(self) -> bool {
        matches!(
            self,
            TokenScope::JoinAsWorker | TokenScope::JoinAsController
        )
    }
}

#[derive(Subcommand, Debug)]
pub enum TokenCmd {
    /// Issue an API key or a join token (printed once, alone on stdout).
    Create {
        #[arg(long, value_enum)]
        scope: TokenScope,
        /// Lifetime, e.g. 15m (join tokens default to 15m).
        #[arg(long)]
        expires_in: Option<String>,
        /// Join tokens only (default 1).
        #[arg(long)]
        max_uses: Option<u32>,
        /// join-as-worker only: label of the new worker, k=v (repeatable).
        #[arg(long = "label", value_name = "K=V")]
        labels: Vec<String>,
        /// Join scopes: also write the bootstrap script to this file, mode 0700.
        #[arg(long, value_name = "FILE")]
        bootstrap_out: Option<PathBuf>,
    },
    List,
    Revoke {
        id: String,
    },
}

#[derive(Subcommand, Debug)]
pub enum SecretCmd {
    /// Set a value read from stdin (an identical value changes nothing).
    Set {
        name: String,
        #[arg(long)]
        value_stdin: bool,
    },
    /// Set a new version from stdin, always.
    Rotate {
        name: String,
        #[arg(long)]
        value_stdin: bool,
    },
    List,
    Get {
        name: String,
    },
    Remove {
        name: String,
    },
}

#[derive(Subcommand, Debug)]
pub enum RegistryCmd {
    /// Store a login; the password is read from stdin.
    Set {
        host: String,
        #[arg(long)]
        username: String,
        #[arg(long)]
        password_stdin: bool,
    },
    List,
    Get {
        host: String,
    },
    Remove {
        host: String,
    },
    /// Check the stored login against the registry.
    Test {
        host: String,
    },
}

#[derive(Clone, Copy, Debug, ValueEnum)]
pub enum ProtocolArg {
    Tcp,
    Udp,
}

#[derive(Subcommand, Debug)]
pub enum ConnectionCmd {
    List {
        /// Connections from or to this app.
        #[arg(long)]
        app: Option<String>,
    },
    Get {
        id: String,
    },
    /// From a JSON file (a Connection's to_dict()) or from SOURCE TARGET.
    Deploy {
        #[arg(long, short = 'f', value_name = "CONNECTION_JSON", conflicts_with_all = ["source", "target", "protocol", "bidirectional", "name"])]
        file: Option<PathBuf>,
        #[arg(required_unless_present = "file")]
        source: Option<String>,
        #[arg(required_unless_present = "file")]
        target: Option<String>,
        #[arg(long, value_enum)]
        protocol: Option<ProtocolArg>,
        #[arg(long)]
        bidirectional: bool,
        #[arg(long)]
        name: Option<String>,
        #[arg(long)]
        expected_revision: Option<u64>,
    },
    Remove {
        id: String,
        #[arg(long)]
        expected_revision: Option<u64>,
    },
}

#[derive(Args, Debug)]
pub struct VolumesArgs {
    #[arg(long)]
    pub app: Option<String>,
}

#[derive(Subcommand, Debug)]
pub enum VolumeCmd {
    /// Per-slot state of one app volume.
    Status { app: String, name: String },
}

#[derive(Args, Debug)]
pub struct UsageArgs {
    /// First day, YYYY-MM-DD (inclusive).
    #[arg(long)]
    pub start: String,
    /// Last day, YYYY-MM-DD (inclusive).
    #[arg(long)]
    pub end: String,
    /// kind, app_id, cron, volume, machine_id, instance_type, label:<key>,
    /// machine_label:<key> (repeatable or comma-separated; default app_id).
    #[arg(long, value_delimiter = ',')]
    pub group_by: Vec<String>,
    #[command(flatten)]
    pub labels: LabelArgs,
    /// One row per day.
    #[arg(long)]
    pub daily: bool,
}

#[derive(Args, Debug)]
pub struct CostsArgs {
    #[command(flatten)]
    pub usage: UsageArgs,
    /// Price with this sheet (a PriceSheet's to_dict()) instead of the deployed one; it is
    /// not stored.
    #[arg(long = "prices", short = 'f', value_name = "SHEET_JSON")]
    pub prices: Option<PathBuf>,
}

#[derive(Subcommand, Debug)]
pub enum PricesCmd {
    Get,
    Deploy {
        #[arg(long, short = 'f', value_name = "SHEET_JSON")]
        file: PathBuf,
        #[arg(long)]
        expected_revision: Option<u64>,
    },
    Remove {
        #[arg(long)]
        expected_revision: Option<u64>,
    },
}
