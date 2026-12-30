//! Owner: F (1.1.0: P11). Plan: CLI reference; wire: `docs/api/v3.md`, "Command line" (one
//! command per endpoint). Every command accepts `--json` and `--context`.
//!
//! Operator commands talk to the local daemon over its Unix socket; the admin commands map
//! one to one onto the `/v3` collections. Secrets, passwords, tokens and API keys are only
//! read from stdin or a file, never from the command line. The exception is the token of `nca setup`:
//! a website shows the whole command to copy, and the token is worthless once it was used.

use clap::{Args, Parser, Subcommand, ValueEnum};
use std::net::SocketAddr;
use std::path::PathBuf;

#[derive(Parser, Debug)]
#[command(name = "nca", version)]
#[cfg_attr(
    feature = "daemon",
    command(
        about = "Nabedra Container Apps: daemon and CLI",
        after_help = "Admin commands use --context NAME, else the current context, else the local \
                  daemon's socket (/run/nca/nca.sock, as root)."
    )
)]
#[cfg_attr(
    not(feature = "daemon"),
    command(
        about = "Nabedra Container Apps",
        after_help = "Set a remote cluster with nca context add or choose one with --context NAME."
    )
)]
pub struct Cli {
    /// Machine-readable output: the API's response body, unchanged.
    #[arg(long, global = true)]
    pub json: bool,
    #[cfg_attr(
        feature = "daemon",
        arg(
            help = "Remote context from ~/.config/nca/contexts.json (default: the current one, else the local socket; 'local' names the socket)."
        )
    )]
    #[cfg_attr(
        not(feature = "daemon"),
        arg(help = "Remote context (default: the current one).")
    )]
    #[arg(long, global = true)]
    pub context: Option<String>,
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Subcommand, Debug)]
pub enum Command {
    // ── Daemon (this machine) ──
    /// Start a cluster on this machine; prints its admin API key once.
    ///
    /// Installs and starts the daemon if it isn't there. On a machine that is in a cluster,
    /// `nca setup` without options makes sure that its daemon runs and says which cluster it is.
    ///
    /// With a token from a platform's website it also links the cluster to that website, which can
    /// then control it as far as the token says. On a controller of a cluster that already runs,
    /// `nca setup TOKEN` only adds the link.
    #[cfg(feature = "daemon")]
    Setup {
        /// Link the cluster to the website that gave out this token (ncal_...).
        token: Option<String>,
        #[command(flatten)]
        new: SetupArgs,
    },
    /// Join this machine with the invitation from nca machine invite.
    ///
    /// Paste the invitation at the hidden prompt, pipe it in or use --invite-file PATH.
    /// The invitation contains a controller address. Installs and starts the daemon if needed.
    #[cfg(feature = "daemon")]
    Join(JoinArgs),
    /// Stop and remove the daemon (--purge: also its data, containers and network setup).
    #[cfg(feature = "daemon")]
    Uninstall {
        /// Also delete the data, the node config, every container `nca` created, the Docker network, the
        /// nftables tables and network devices the daemon created.
        #[arg(long)]
        purge: bool,
    },
    /// This daemon's state and, when reachable, the cluster's.
    #[cfg(feature = "daemon")]
    Status,
    /// systemctl start nca
    #[cfg(feature = "daemon")]
    Start,
    /// systemctl stop nca (containers keep running)
    #[cfg(feature = "daemon")]
    Stop,
    /// systemctl restart nca
    #[cfg(feature = "daemon")]
    Restart,
    /// The daemon's journal (journalctl -u nca).
    #[cfg(feature = "daemon")]
    Logs {
        #[arg(long, short)]
        follow: bool,
    },
    /// Print the nca version.
    Version,
    /// Run the daemon in the foreground (systemd ExecStart).
    #[command(hide = true)]
    #[cfg(feature = "daemon")]
    Daemon {
        #[arg(long)]
        config: Option<PathBuf>,
    },
    // ── Contexts ──
    /// Remote clusters: one endpoint and one API key each.
    #[command(subcommand)]
    Context(ContextCmd),
    /// Create, use and manage private Linux sandboxes.
    #[command(subcommand, visible_alias = "sandbox")]
    Box(super::sandbox::BoxCmd),
    /// Serve sandbox tools over Model Context Protocol (MCP) on stdin and stdout.
    ///
    /// Uses the selected context. Without --box the agent can create, fork
    /// and manage sandboxes within that context's permissions.
    Mcp {
        /// Allow only this existing sandbox, including removal. Disable create and fork.
        #[arg(long = "box", value_name = "NAME")]
        sandbox: Option<String>,
    },
    // ── Cluster ──
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    Cluster(ClusterCmd),
    /// Cluster events (one page, or --follow).
    #[cfg(feature = "daemon")]
    Events(EventsArgs),
    /// Daemon-local webhooks of this machine (http allowed).
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    LocalWebhook(WebhookCmd),
    /// Cluster webhooks. Register through deploy.
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    Webhook(ClusterWebhookCmd),
    // ── Machines ──
    /// List machines.
    #[cfg(feature = "daemon")]
    Machines(MachinesArgs),
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    Machine(MachineCmd),
    // ── Apps ──
    /// List apps.
    #[cfg(feature = "daemon")]
    Apps(LabelArgs),
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    App(AppCmd),
    // ── Quotas ──
    /// The label quota of one label pair: what its apps and jobs may hold.
    #[command(subcommand)]
    Quota(QuotaCmd),
    /// List label quotas.
    Quotas,
    /// Apply a v3 JSON batch with a resources array.
    #[cfg(feature = "daemon")]
    Deploy(DeployArgs),
    /// List jobs.
    #[cfg(feature = "daemon")]
    Jobs,
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    Job(JobCmd),
    // ── Credentials ──
    #[command(subcommand)]
    Token(TokenCmd),
    /// Websites that control this cluster (added with `nca setup TOKEN`).
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    Link(LinkCmd),
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    Secret(SecretCmd),
    /// Certificates you already hold, served on the routes whose domains they cover.
    #[command(subcommand, name = "cert", visible_alias = "certificate")]
    #[cfg(feature = "daemon")]
    Cert(CertCmd),
    // ── Volumes ──
    /// List physical volumes, including retained disks.
    #[cfg(feature = "daemon")]
    Volumes(VolumesArgs),
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    Volume(VolumeCmd),
    /// The cluster's bounds on its workers (declared with `nca deploy`, kind machine_scale).
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    MachineScale(MachineScaleCmd),
    /// The cluster's usage webhook (declared with `nca deploy`, kind usage_webhook).
    #[command(subcommand)]
    #[cfg(feature = "daemon")]
    Usage(UsageCmd),
    /// Update nca on every machine to the release its source offers, if it is a newer one.
    #[cfg(feature = "daemon")]
    Update(UpdateArgs),
    /// Puts the previous binary back when an update does not come up. Run by the unit
    /// nca-update-guard, which an update starts; it does nothing without an update.
    #[command(hide = true)]
    #[cfg(feature = "daemon")]
    UpdateGuard {
        #[arg(long)]
        data_dir: std::path::PathBuf,
    },
    /// The process that answers ports 80 and 443. Run by the unit nca-ingress@, which the daemon
    /// writes.
    #[command(hide = true)]
    #[cfg(feature = "daemon")]
    Ingress {
        #[arg(long, required_unless_present = "switch")]
        number: Option<u64>,
        /// Starts the next process and tells the running one to finish (nca-ingress.service).
        #[arg(long, conflicts_with = "number")]
        switch: bool,
    },
}

/// `--reserve-*`: resources kept for the system on this machine (both setup and join).
#[derive(Args, Debug, Default, PartialEq)]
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

/// What `nca setup` may say about a new cluster. All of it is optional, and any of it is
/// refused on a machine that is in a cluster.
#[derive(Args, Debug, Default, PartialEq)]
pub struct SetupArgs {
    /// Name of the cluster (default: this machine's host name).
    #[arg(long)]
    pub name: Option<String>,
    /// host:port other machines and clients dial (the admin certificate covers its IP; default:
    /// the address of this machine's default route, port 7400).
    #[arg(long)]
    pub advertise: Option<SocketAddr>,
    /// Include this name or IP on every controller's NCA API certificate (repeatable).
    #[arg(long, alias = "admin-san", value_name = "NAME_OR_IP")]
    pub api_name: Vec<String>,
    /// Addresses of the pods (default: 100.64.0.0/10).
    #[arg(long)]
    pub pod_cidr: Option<String>,
    /// Prefix length of each machine's block of pod addresses (default: 24).
    #[arg(long)]
    pub machine_prefix: Option<u8>,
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
    /// Try this controller's host:port first (required for invitations without an address).
    #[arg(long)]
    pub peer: Option<SocketAddr>,
    /// Read only this private file instead of stdin.
    #[arg(long, value_name = "PATH", conflicts_with = "token_stdin")]
    pub invite_file: Option<PathBuf>,
    /// Limit an automatic invitation to worker, or require a controller invitation.
    #[arg(long, value_parser = ["worker", "controller"])]
    pub role: Option<String>,
    #[arg(long, hide = true)]
    pub token_stdin: bool,
    /// Serve ingress routes on this machine.
    #[arg(long)]
    pub ingress: bool,
    /// Serve HTTP GET /ready for the local ingress proxy on a private address.
    #[arg(long, requires = "ingress", value_name = "PRIVATE_IP:PORT")]
    pub ingress_ready: Option<SocketAddr>,
    /// Address other machines dial (default: the source address toward the controller, port 7400).
    #[arg(long)]
    pub advertise: Option<SocketAddr>,
    /// Include this name or IP on this controller's NCA API certificate (repeatable).
    #[arg(long, alias = "admin-san", value_name = "NAME_OR_IP")]
    pub api_name: Vec<String>,
    #[command(flatten)]
    pub reserve: ReserveArgs,
}

#[derive(Subcommand, Debug)]
pub enum LinkCmd {
    /// Each link's website, scope, state and last answer.
    List,
    /// End a website's access to this cluster.
    Remove { id: String },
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
    /// GET /v3/cluster/status
    Status,
    /// GET /v3/cluster/resources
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
    #[arg(long, value_parser = clap::value_parser!(u32).range(1..))]
    pub limit: Option<u32>,
    /// This daemon's own events, over the local socket.
    #[arg(long)]
    pub daemon: bool,
}

#[derive(Subcommand, Debug)]
pub enum ClusterWebhookCmd {
    List,
    Get {
        id: String,
    },
    Remove {
        id: String,
        #[arg(long)]
        if_version: Option<u64>,
    },
    Test {
        id: String,
    },
    Deliveries {
        id: String,
    },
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

/// `nca quota`: one label pair `KEY=VALUE`; the value `*` is every value of the key without a
/// quota of its own.
#[derive(Subcommand, Debug)]
pub enum QuotaCmd {
    /// Replace the quota of a label pair; a limit left out is unlimited.
    Set {
        #[arg(value_name = "KEY=VALUE")]
        selector: String,
        /// CPU cores, counted at each pod's max_cpu, e.g. 8 or 0.5. A pod without one doesn't start.
        #[arg(long)]
        cpu: Option<f64>,
        /// Memory, counted at each pod's max_memory, e.g. 32Gi. A pod without one doesn't start.
        #[arg(long)]
        memory: Option<String>,
        /// Number of pods.
        #[arg(long)]
        pods: Option<u64>,
        /// CPU cores, counted at what each pod reserves and at least 0.05, e.g. 4.
        #[arg(long)]
        reserved_cpu: Option<f64>,
        /// Memory, counted at what each pod reserves and at least 64Mi, e.g. 8Gi.
        #[arg(long)]
        reserved_memory: Option<String>,
    },
    /// The limits in force for a label pair and what its apps and jobs hold now.
    Get {
        #[arg(value_name = "KEY=VALUE")]
        selector: String,
    },
    /// Remove the quota of a label pair.
    Remove {
        #[arg(value_name = "KEY=VALUE")]
        selector: String,
    },
}

#[derive(Args, Debug)]
pub struct MachinesArgs {
    #[command(flatten)]
    pub labels: LabelArgs,
    /// joining, active, suspect, unreachable, draining or left.
    #[arg(long)]
    pub state: Option<String>,
}

#[derive(Clone, Copy, Debug, ValueEnum)]
pub enum MachineRole {
    Auto,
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
    /// Reserve missing launches before choosing instance permissions or network rules.
    Plan {
        #[arg(long, value_parser = ["small", "resilient", "external"])]
        layout: String,
        /// Approved zones, comma-separated.
        #[arg(long, value_delimiter = ',', required = true)]
        zones: Vec<String>,
        /// Maximum outstanding launches, including ingress workers.
        #[arg(long)]
        budget: u64,
        /// Replace this machine in its current zone.
        #[arg(long)]
        predecessor: Option<String>,
        #[arg(long, default_value = "1h")]
        expires_in: String,
    },
    /// Bind one launch to its instance. Deliver the invitation privately to that host.
    Claim {
        #[arg(long)]
        reservation: String,
        #[arg(long)]
        instance_id: String,
    },
    /// Issue a private invitation for a new machine (printed once).
    Invite {
        /// Auto allows later controller access. The default follows cluster policy for this
        /// caller. Labels and multiple uses default to worker.
        #[arg(long, value_enum)]
        role: Option<MachineRole>,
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
    /// The app's declaration (v3 JSON).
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
        /// One app replica.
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
        if_version: Option<u64>,
        #[arg(long)]
        disconnect: bool,
    },
    History {
        id: String,
    },
    /// Give the new version to more visitors now: the next step of its rollout, or --to a share.
    Promote {
        id: String,
        /// Exactly this percentage of the visitors, until the next promote. 100: everybody.
        #[arg(long, value_name = "PERCENT", value_parser = clap::value_parser!(u32).range(0..=100))]
        to: Option<u32>,
    },
    /// Go back to the version before, or deploy the declaration of an earlier revision again.
    Rollback {
        id: String,
        /// From `nca app history` (default: the version before, at once while its pods are there).
        revision: Option<u64>,
        #[arg(long)]
        if_version: Option<u64>,
    },
    /// Deploy the app as it is declared, with the newest image behind its tag.
    Redeploy {
        id: String,
        /// This image instead, such as ghcr.io/me/web:a1b2c3.
        #[arg(long, value_name = "REF")]
        image: Option<String>,
        #[arg(long)]
        if_version: Option<u64>,
    },
    /// Inspect inbound grants.
    Sources {
        id: String,
    },
    /// Set the total runtime for this activation, or use "none" to clear it.
    SetMaxRuntime {
        id: String,
        duration: String,
    },
}

#[derive(Subcommand, Debug)]
pub enum JobCmd {
    /// The job's declaration (v3 JSON).
    Get {
        id: String,
    },
    Remove {
        id: String,
        #[arg(long)]
        if_version: Option<u64>,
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
    /// Runs, newest first (of one job when ID is given).
    Runs {
        id: Option<String>,
        /// pending, running, unknown, succeeded, failed, cancelled or skipped.
        #[arg(long)]
        state: Option<String>,
        #[arg(long, value_parser = clap::value_parser!(u32).range(1..))]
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
        #[arg(long)]
        attempt: Option<u32>,
        #[arg(long, short)]
        follow: bool,
        #[arg(long)]
        tail: Option<u64>,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, ValueEnum)]
pub enum TokenScope {
    Admin,
    /// Create and use sandboxes matching the supplied labels.
    Sandbox,
    Read,
    Infrastructure,
    Deploy,
    /// Quotas, usage webhook status, app list, stop and start: for a billing receiver.
    Billing,
}

impl TokenScope {
    pub fn as_str(self) -> &'static str {
        match self {
            TokenScope::Admin => "admin",
            TokenScope::Sandbox => "sandbox",
            TokenScope::Read => "read",
            TokenScope::Infrastructure => "infrastructure",
            TokenScope::Deploy => "deploy",
            TokenScope::Billing => "billing",
        }
    }
}

#[derive(Subcommand, Debug)]
pub enum TokenCmd {
    /// Issue an API key (printed once, alone on stdout).
    Create {
        #[arg(long, value_enum)]
        scope: TokenScope,
        #[arg(long)]
        expires_in: Option<String>,
        /// Allow an existing app/ID or job/ID (repeatable, deploy scope only).
        #[arg(long = "workload")]
        workloads: Vec<String>,
        /// Required label KEY=VALUE on every sandbox (repeatable).
        #[arg(long = "label")]
        labels: Vec<String>,
        /// Allow the sandbox to use a named secret (repeatable).
        #[arg(long = "secret")]
        secrets: Vec<String>,
        /// Allow the sandbox to connect to a named app (repeatable).
        #[arg(long)]
        connects_to: Vec<String>,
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
    List,
    Get {
        name: String,
    },
    Remove {
        name: String,
    },
}

#[derive(Subcommand, Debug)]
pub enum CertCmd {
    /// Check, store and start serving a certificate. Pass every file you were given
    /// (certificate, chain, key, or one PEM or PFX bundle) in any order. A password for an
    /// encrypted file is asked on the terminal, or read from stdin when stdin is not one.
    Add {
        #[arg(required = true, value_name = "FILE")]
        files: Vec<PathBuf>,
    },
    /// Every stored certificate.
    List,
    /// One certificate.
    Get { id: String },
    /// Delete a certificate. Refused while a route depends on it, unless --force.
    Remove {
        id: String,
        #[arg(long)]
        force: bool,
    },
}

#[derive(Args, Debug)]
pub struct DeployArgs {
    #[arg(long, short = 'f')]
    pub file: PathBuf,
    #[arg(long, conflicts_with_all=["wait","review_token"])]
    pub dry_run: bool,
    #[arg(long)]
    pub refresh_images: bool,
    /// The token a preview printed. It is base64url, so it can begin with `-`.
    #[arg(long, allow_hyphen_values = true)]
    pub review_token: Option<String>,
    #[arg(long)]
    pub adopt: Vec<String>,
    #[arg(long)]
    pub wait: Option<String>,
}

#[derive(Args, Debug)]
pub struct VolumesArgs {
    #[arg(long)]
    pub app: Option<String>,
    #[arg(long)]
    pub state: Option<String>,
}

#[derive(Subcommand, Debug)]
pub enum VolumeCmd {
    Get {
        id: String,
    },
    /// Irreversibly dispose of a retained disk.
    Remove {
        id: String,
    },
}

#[derive(Subcommand, Debug)]
pub enum UsageCmd {
    /// The usage webhook and its delivery: undelivered batches, the oldest, the last error.
    Status,
    /// Post one signed batch with no records to the usage webhook's URL.
    Test,
}

#[derive(Args, Debug)]
pub struct UpdateArgs {
    #[command(subcommand)]
    pub command: Option<UpdateCmd>,
}

#[derive(Subcommand, Debug)]
pub enum UpdateCmd {
    /// The version, a running or stopped update, the last and the next check, every machine.
    Status,
}

#[derive(Subcommand, Debug)]
pub enum MachineScaleCmd {
    /// min, max, workers and joining.
    Get,
    /// Remove the bounds; refused while a job or webhook handles capacity.needed.
    Remove {
        #[arg(long)]
        if_version: Option<u64>,
    },
}
