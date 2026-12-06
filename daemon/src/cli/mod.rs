//! Owner: F. Plan: CLI reference, Contracts ("The CLI and the SDK are two clients of this one
//! API").
//!
//! One function per command (or per command group, taking its subcommand). `main.rs` parses
//! [`args::Cli`] and calls these. Output: human tables by default, JSON with `--json`.
//! Exit code 0 on success, 1 on any error, printed as `error: <code>: <message>`.

pub mod args;

use crate::Result;
use args::*;

/// Global flags every command receives.
#[derive(Clone, Debug)]
pub struct Global {
    pub json: bool,
    pub context: Option<String>,
}

// ── Daemon (local socket) ──
pub async fn install(g: &Global) -> Result<()> {
    todo!("F")
}
pub async fn uninstall(g: &Global, purge: bool) -> Result<()> {
    todo!("F")
}
pub async fn status(g: &Global) -> Result<()> {
    todo!("F")
}
pub async fn start(g: &Global) -> Result<()> {
    todo!("F")
}
pub async fn stop(g: &Global) -> Result<()> {
    todo!("F")
}
pub async fn restart(g: &Global) -> Result<()> {
    todo!("F")
}
pub async fn logs(g: &Global, follow: bool) -> Result<()> {
    todo!("F")
}
pub async fn version(g: &Global) -> Result<()> {
    todo!("F")
}
/// The daemon itself: loads the config, builds `Docker`, `LinuxNet`, `Caddy`, runs
/// `Node::start` until SIGTERM, then `Node::shutdown`.
pub async fn daemon(g: &Global, config: Option<std::path::PathBuf>) -> Result<()> {
    todo!("F")
}
pub async fn init(g: &Global, a: InitArgs) -> Result<()> {
    todo!("F")
}
pub async fn join(g: &Global, a: JoinArgs) -> Result<()> {
    todo!("F")
}

// ── Admin API ──
pub async fn context(g: &Global, c: ContextCmd) -> Result<()> {
    todo!("F")
}
pub async fn cluster(g: &Global, c: ClusterCmd) -> Result<()> {
    todo!("F")
}
pub async fn machines(g: &Global, c: MachinesCmd) -> Result<()> {
    todo!("F")
}
pub async fn machine(g: &Global, c: MachineCmd) -> Result<()> {
    todo!("F")
}
pub async fn apps(g: &Global, c: ListCmd) -> Result<()> {
    todo!("F")
}
pub async fn app(g: &Global, c: AppCmd) -> Result<()> {
    todo!("F")
}
pub async fn pods(g: &Global, c: ListCmd) -> Result<()> {
    todo!("F")
}
pub async fn pod(g: &Global, c: PodCmd) -> Result<()> {
    todo!("F")
}
pub async fn blueprint(g: &Global, c: BlueprintCmd) -> Result<()> {
    todo!("F")
}
pub async fn cells(g: &Global, c: ListCmd) -> Result<()> {
    todo!("F")
}
pub async fn cell(g: &Global, c: CellCmd) -> Result<()> {
    todo!("F")
}
pub async fn token(g: &Global, c: TokenCmd) -> Result<()> {
    todo!("F")
}
pub async fn secret(g: &Global, c: SecretCmd) -> Result<()> {
    todo!("F")
}
pub async fn role(g: &Global, c: RoleCmd) -> Result<()> {
    todo!("F")
}
pub async fn events(g: &Global, c: EventsCmd) -> Result<()> {
    todo!("F")
}
/// Daemon scope goes to the local socket, cluster scope to the admin API.
pub async fn webhook(g: &Global, c: WebhookCmd) -> Result<()> {
    todo!("F")
}

/// Kinds served by `nca <kind> list|get|create|delete`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ResourceKind {
    Volumes,
    Registries,
    Connections,
    Routes,
    Jobs,
    Crons,
    Autoscaling,
}

pub async fn resource(g: &Global, kind: ResourceKind, c: ResourceCmd) -> Result<()> {
    todo!("F")
}
