//! Owner: F (1.1.0: P11). Plan: CLI reference. The `nca` binary: daemon and CLI in one.
//!
//! Exit code 0 on success, 1 on any error (journalctl's code for `logs`). Errors go to stderr
//! as `error: <code>: <message> (request <id>)`, or as the API's error body with `--json`.

use clap::Parser;
use nabedra_container_apps::cli::{self, Global, args::*};

#[tokio::main]
async fn main() {
    let parsed = Cli::parse();
    let g = Global {
        json: parsed.json,
        context: parsed.context,
    };
    let result = match parsed.command {
        Command::ConvertState {
            copy,
            at_ms,
            resolutions,
        } => cli::convert_state(&copy, at_ms, resolutions.as_deref()),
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
        Command::Events(a) => cli::events(&g, a).await,
        Command::LocalWebhook(c) => cli::webhook(&g, c).await,
        Command::Webhook(c) => cli::cluster_webhook(&g, c).await,
        Command::Machines(a) => cli::machines(&g, a).await,
        Command::Machine(c) => cli::machine(&g, c).await,
        Command::Apps(a) => cli::apps(&g, a).await,
        Command::App(c) => cli::app(&g, c).await,
        Command::Jobs => cli::jobs(&g).await,
        Command::Job(c) => cli::job(&g, c).await,
        Command::Token(c) => cli::token(&g, c).await,
        Command::Secret(c) => cli::secret(&g, c).await,
        Command::Registry(c) => cli::registry(&g, c).await,
        Command::Cert(c) => cli::cert(&g, c).await,
        Command::Deploy(a) => cli::deploy(&g, a).await,
        Command::Volumes(a) => cli::volumes(&g, a).await,
        Command::Volume(c) => cli::volume(&g, c).await,
        Command::Usage(a) => cli::usage(&g, a).await,
        Command::Costs(a) => cli::costs(&g, a).await,
        Command::Prices(c) => cli::prices(&g, c).await,
        Command::MachineScale(c) => cli::machine_scale(&g, c).await,
    };
    if let Err(e) = result {
        if g.json {
            let body = serde_json::json!({ "error": {
                "code": e.code, "message": e.message, "path": e.path,
            } });
            eprintln!("{body}");
        } else {
            eprintln!("error: {e}");
        }
        std::process::exit(1);
    }
}
