//! Owner: F. Plan: CLI reference. The `nca` binary: daemon and CLI in one.
//!
//! Exit code 0 on success, 1 on any error (or the remote command's code for `pod exec`, and
//! journalctl's for `logs`). Errors go to stderr as `error: <code>: <message>`, or as the
//! API's error body with `--json`.

use clap::Parser;
use nabedra_container_apps::cli::{self, Global, ResourceKind, args::*};

#[tokio::main]
async fn main() {
    let parsed = Cli::parse();
    let g = Global {
        json: parsed.json,
        context: parsed.context,
    };
    let result = match parsed.command {
        Command::Install => cli::install(&g).await,
        Command::Uninstall { purge } => cli::uninstall(&g, purge).await,
        Command::Status => cli::status(&g).await,
        Command::Start => cli::start(&g).await,
        Command::Stop => cli::stop(&g).await,
        Command::Restart => cli::restart(&g).await,
        Command::Logs { follow } => cli::logs(&g, follow).await,
        Command::Version => cli::version(&g).await,
        Command::Daemon { config } => cli::daemon(&g, config).await,
        Command::Init(a) => cli::init(&g, a).await,
        Command::Join(a) => cli::join(&g, a).await,
        Command::Context(c) => cli::context(&g, c).await,
        Command::Cluster(c) => cli::cluster(&g, c).await,
        Command::Machines(c) => cli::machines(&g, c).await,
        Command::Machine(c) => cli::machine(&g, c).await,
        Command::Apps(c) => cli::apps(&g, c).await,
        Command::App(c) => cli::app(&g, c).await,
        Command::Pods(c) => cli::pods(&g, c).await,
        Command::Pod(c) => cli::pod(&g, c).await,
        Command::Blueprint(c) => cli::blueprint(&g, c).await,
        Command::Cells(c) => cli::cells(&g, c).await,
        Command::Cell(c) => cli::cell(&g, c).await,
        Command::Token(c) => cli::token(&g, c).await,
        Command::Secret(c) => cli::secret(&g, c).await,
        Command::Role(c) => cli::role(&g, c).await,
        Command::Events(c) => cli::events(&g, c).await,
        Command::Webhook(c) => cli::webhook(&g, c).await,
        Command::Volumes(c) => cli::resource(&g, ResourceKind::Volumes, c).await,
        Command::Registries(c) => cli::resource(&g, ResourceKind::Registries, c).await,
        Command::Connections(c) => cli::resource(&g, ResourceKind::Connections, c).await,
        Command::Routes(c) => cli::resource(&g, ResourceKind::Routes, c).await,
        Command::Jobs(c) => cli::resource(&g, ResourceKind::Jobs, c).await,
        Command::Crons(c) => cli::resource(&g, ResourceKind::Crons, c).await,
        Command::Autoscaling(c) => cli::resource(&g, ResourceKind::Autoscaling, c).await,
    };
    if let Err(e) = result {
        if g.json {
            let body = serde_json::json!({ "error": { "code": e.code, "message": e.message } });
            eprintln!("{body}");
        } else {
            eprintln!("error: {e}");
        }
        std::process::exit(1);
    }
}
