//! Owner: F. Plan: CLI reference (the whole command tree). Every command accepts `--json`.

use clap::{Args, Parser, Subcommand, ValueEnum};
use std::net::SocketAddr;
use std::path::PathBuf;

#[derive(Parser, Debug)]
#[command(
    name = "nca",
    version,
    about = "Nabedra Container Apps: daemon and CLI"
)]
pub struct Cli {
    /// Machine-readable output.
    #[arg(long, global = true)]
    pub json: bool,
    /// Remote context from ~/.config/nca/contexts.json (default: current, else local socket).
    #[arg(long, global = true)]
    pub context: Option<String>,
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Subcommand, Debug)]
pub enum Command {
    // ── Daemon ──
    /// Write the systemd unit and start the daemon uninitialised.
    Install,
    Uninstall {
        /// Also delete /var/lib/nca.
        #[arg(long)]
        purge: bool,
    },
    Status,
    Start,
    Stop,
    Restart,
    /// journalctl -u nca
    Logs {
        #[arg(long, short)]
        follow: bool,
    },
    Version,
    /// Run the daemon in the foreground (systemd ExecStart).
    #[command(hide = true)]
    Daemon {
        #[arg(long)]
        config: Option<PathBuf>,
    },
    Init(InitArgs),
    Join(JoinArgs),
    // ── Contexts ──
    #[command(subcommand)]
    Context(ContextCmd),
    // ── Cluster ──
    #[command(subcommand)]
    Cluster(ClusterCmd),
    // ── Machines ──
    #[command(subcommand)]
    Machines(MachinesCmd),
    #[command(subcommand)]
    Machine(MachineCmd),
    // ── Apps and pods ──
    #[command(subcommand)]
    Apps(ListCmd),
    #[command(subcommand)]
    App(AppCmd),
    #[command(subcommand)]
    Pods(ListCmd),
    #[command(subcommand)]
    Pod(PodCmd),
    // ── Blueprint ──
    #[command(subcommand)]
    Blueprint(BlueprintCmd),
    // ── Cells ──
    #[command(subcommand)]
    Cells(ListCmd),
    #[command(subcommand)]
    Cell(CellCmd),
    // ── Auth ──
    #[command(subcommand)]
    Token(TokenCmd),
    #[command(subcommand)]
    Secret(SecretCmd),
    #[command(subcommand)]
    Role(RoleCmd),
    // ── Events and webhooks ──
    #[command(subcommand)]
    Events(EventsCmd),
    #[command(subcommand)]
    Webhook(WebhookCmd),
    // ── Resources ──
    #[command(subcommand)]
    Volumes(ResourceCmd),
    #[command(subcommand)]
    Registries(ResourceCmd),
    #[command(subcommand)]
    Connections(ResourceCmd),
    #[command(subcommand)]
    Routes(ResourceCmd),
    #[command(subcommand)]
    Jobs(ResourceCmd),
    #[command(subcommand)]
    Crons(CronCmd),
    #[command(subcommand)]
    Autoscaling(ResourceCmd),
}

#[derive(Args, Debug)]
pub struct InitArgs {
    #[arg(long)]
    pub name: String,
    #[arg(long)]
    pub advertise: SocketAddr,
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
}

#[derive(Args, Debug)]
pub struct JoinArgs {
    #[arg(long)]
    pub peer: SocketAddr,
    /// Read the join token from stdin (required: tokens never go on the command line).
    #[arg(long)]
    pub token_stdin: bool,
    #[arg(long)]
    pub cell: Option<String>,
    #[arg(long)]
    pub ingress: bool,
    /// Address other machines dial (default: the source address toward --peer, port 7400).
    #[arg(long)]
    pub advertise: Option<SocketAddr>,
}

#[derive(Subcommand, Debug)]
pub enum ContextCmd {
    Add {
        name: String,
        /// host:port of any member's admin API (TLS, port 7400 by default).
        #[arg(long)]
        endpoint: String,
        /// Read the bearer token from stdin (tokens never go on the command line).
        #[arg(long)]
        token_stdin: bool,
        /// PEM file of the cluster CA to pin (default: the operating system's roots).
        #[arg(long)]
        ca: Option<PathBuf>,
    },
    Use {
        name: String,
    },
    List,
}

#[derive(Subcommand, Debug)]
pub enum ClusterCmd {
    Status,
    Resources,
    Backup {
        file: PathBuf,
    },
    /// Export the current control-plane authority for protected disaster recovery.
    RestoreAuthority {
        file: PathBuf,
    },
}

#[derive(Subcommand, Debug)]
pub enum MachinesCmd {
    List,
    Get { id: String },
}

#[derive(Subcommand, Debug)]
pub enum MachineCmd {
    /// k=v pairs; `k-` removes a label.
    Label {
        id: String,
        #[arg(required = true)]
        labels: Vec<String>,
    },
    Cordon {
        id: String,
    },
    Uncordon {
        id: String,
    },
    Drain {
        id: String,
    },
    Leave {
        id: String,
        #[arg(long)]
        force: bool,
    },
}

#[derive(Subcommand, Debug)]
pub enum ListCmd {
    List,
}

#[derive(Subcommand, Debug)]
pub enum AppCmd {
    Get { app: String },
    Delete { app: String },
    Start { app: String },
    Stop { app: String },
    Restart { app: String },
}

#[derive(Subcommand, Debug)]
pub enum PodCmd {
    /// APP/POD
    Get {
        pod: String,
    },
    Restart {
        pod: String,
    },
    Scale {
        pod: String,
        #[arg(long)]
        replicas: u32,
    },
    /// APP/POD/N
    Logs {
        instance: String,
        #[arg(long, short)]
        follow: bool,
    },
    /// APP/POD/N -- CMD...
    Exec {
        instance: String,
        #[arg(last = true, required = true)]
        command: Vec<String>,
    },
}

#[derive(Subcommand, Debug)]
pub enum BlueprintCmd {
    Get,
    Plan {
        file: PathBuf,
    },
    Apply {
        file: PathBuf,
        #[arg(long)]
        expected_revision: Option<u64>,
        #[arg(long)]
        prune: bool,
    },
    History,
    Rollback {
        revision: u64,
        #[arg(long)]
        expected_revision: Option<u64>,
    },
}

#[derive(Subcommand, Debug)]
pub enum CellCmd {
    Create {
        name: String,
        /// k=v
        #[arg(long)]
        label: Vec<String>,
    },
    Status {
        name: String,
    },
    Drain {
        name: String,
    },
    Delete {
        name: String,
    },
}

#[derive(Clone, Copy, Debug, ValueEnum)]
pub enum TokenScope {
    Admin,
    Read,
    Join,
    JoinControlPlane,
}

#[derive(Subcommand, Debug)]
pub enum TokenCmd {
    Create {
        #[arg(long, value_enum)]
        scope: TokenScope,
        /// e.g. 15m
        #[arg(long)]
        ttl: Option<String>,
        #[arg(long)]
        max_uses: Option<u32>,
    },
    List,
    Revoke {
        id: String,
    },
}

#[derive(Subcommand, Debug)]
pub enum SecretCmd {
    /// Reads the value from stdin.
    Set {
        name: String,
    },
    List,
    Delete {
        name: String,
    },
}

#[derive(Subcommand, Debug)]
pub enum RoleCmd {
    Create {
        name: String,
        #[arg(long, value_delimiter = ',')]
        permissions: Vec<String>,
    },
    List,
    Update {
        name: String,
        #[arg(long, value_delimiter = ',')]
        permissions: Vec<String>,
    },
    Delete {
        name: String,
    },
}

#[derive(Subcommand, Debug)]
pub enum EventsCmd {
    List {
        #[arg(long)]
        cursor: Option<u64>,
        #[arg(long, value_delimiter = ',')]
        types: Vec<String>,
    },
    Watch {
        #[arg(long)]
        cursor: Option<u64>,
        #[arg(long, value_delimiter = ',')]
        types: Vec<String>,
    },
}

#[derive(Clone, Copy, Debug, ValueEnum)]
pub enum WebhookScopeArg {
    Daemon,
    Cluster,
}

#[derive(Subcommand, Debug)]
pub enum WebhookCmd {
    Create {
        #[arg(long, value_enum)]
        scope: WebhookScopeArg,
        #[arg(long)]
        name: String,
        #[arg(long)]
        url: String,
        #[arg(long, value_delimiter = ',')]
        events: Vec<String>,
    },
    List {
        #[arg(long, value_enum)]
        scope: Option<WebhookScopeArg>,
    },
    Update {
        name: String,
        #[arg(long, value_enum)]
        scope: Option<WebhookScopeArg>,
        #[arg(long)]
        url: Option<String>,
        #[arg(long, value_delimiter = ',')]
        events: Option<Vec<String>>,
    },
    Delete {
        name: String,
        #[arg(long, value_enum)]
        scope: Option<WebhookScopeArg>,
    },
    Test {
        name: String,
        #[arg(long, value_enum)]
        scope: Option<WebhookScopeArg>,
    },
    Deliveries {
        name: String,
        #[arg(long, value_enum)]
        scope: Option<WebhookScopeArg>,
    },
}

#[derive(Subcommand, Debug)]
pub enum CronCmd {
    #[command(flatten)]
    Resource(ResourceCmd),
    /// Read the current fence or a prior recovery receipt for APP/NAME.
    Recovery {
        name: String,
        #[arg(long, requires = "cutoff")]
        version: Option<u64>,
        #[arg(long, requires = "version")]
        cutoff: Option<i64>,
    },
    /// Coalesce the unresolved window through an explicit Unix-millisecond cutoff.
    Recover {
        /// APP/NAME
        name: String,
        #[arg(long)]
        cutoff: i64,
        #[arg(long)]
        version: u64,
        #[arg(long)]
        resume_cursor: i64,
        #[arg(long)]
        floor: i64,
    },
    /// Read the committed mode and current Raft membership before activation.
    ReplayStatus,
    /// Activate after upgrading every admitted applier and fencing old processes.
    ActivateReplay {
        #[arg(long)]
        membership_idx: u64,
    },
}

/// `nca volumes | registries | connections | routes | jobs | crons | autoscaling  list | get | create | delete`
#[derive(Subcommand, Debug)]
pub enum ResourceCmd {
    List {
        /// Scope to one app (app-scoped kinds).
        #[arg(long)]
        app: Option<String>,
    },
    /// NAME or APP/NAME
    Get {
        name: String,
    },
    /// From a JSON file in the blueprint format.
    Create {
        file: PathBuf,
        /// App of an app-scoped kind, when the file does not name it.
        #[arg(long)]
        app: Option<String>,
    },
    Delete {
        name: String,
    },
}
