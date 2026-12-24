//! Owner: F (1.1.0: P11). Plan: CLI reference. The `nca` binary: daemon and CLI in one.
//!
//! Exit code 0 on success, 1 on any error (journalctl's code for `logs`). Errors go to stderr
//! as `error: <code>: <message> (request <id>)`, or as the API's error body with `--json`.
//! A command line the parser rejects exits 2 with clap's message and the usage of the
//! subcommand concerned on stderr; `--help` and `--version` print to stdout and exit 0.

use clap::builder::StyledStr;
use clap::error::{ContextKind, ContextValue, ErrorKind};
use clap::{ArgMatches, CommandFactory, Parser};
use nabedra_container_apps::cli::{self, Global, args::*};

#[tokio::main]
async fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().is_some_and(|a| a == "spike") {
        let run = move || nabedra_container_apps::ingress::spike::main(args[1..].to_vec());
        let _ = std::thread::spawn(run).join();
        return;
    }
    let parsed = match Cli::try_parse() {
        Ok(parsed) => parsed,
        Err(e) => parse_failed(e),
    };
    let g = Global {
        json: parsed.json,
        context: parsed.context,
    };
    let result = match parsed.command {
        Command::Setup { token, new } => cli::setup(&g, token, new).await,
        Command::Join(a) => cli::join(&g, a).await,
        Command::Uninstall { purge } => cli::uninstall(&g, purge).await,
        Command::Status => cli::status(&g).await,
        Command::Start => cli::start(&g).await,
        Command::Stop => cli::stop(&g).await,
        Command::Restart => cli::restart(&g).await,
        Command::Logs { follow } => cli::logs(&g, follow).await,
        Command::Version => cli::version(&g).await,
        Command::Daemon { config } => cli::daemon(&g, config).await,
        Command::Context(c) => cli::context(&g, c).await,
        Command::Cluster(c) => cli::cluster(&g, c).await,
        Command::Events(a) => cli::events(&g, a).await,
        Command::LocalWebhook(c) => cli::webhook(&g, c).await,
        Command::Webhook(c) => cli::cluster_webhook(&g, c).await,
        Command::Machines(a) => cli::machines(&g, a).await,
        Command::Machine(c) => cli::machine(&g, c).await,
        Command::Apps(a) => cli::apps(&g, a).await,
        Command::App(c) => cli::app(&g, c).await,
        Command::Quota(c) => cli::quota(&g, c).await,
        Command::Quotas => cli::quotas(&g).await,
        Command::Jobs => cli::jobs(&g).await,
        Command::Job(c) => cli::job(&g, c).await,
        Command::Token(c) => cli::token(&g, c).await,
        Command::Link(c) => cli::link(&g, c).await,
        Command::Secret(c) => cli::secret(&g, c).await,
        Command::Cert(c) => cli::cert(&g, c).await,
        Command::Deploy(a) => cli::deploy(&g, a).await,
        Command::Volumes(a) => cli::volumes(&g, a).await,
        Command::Volume(c) => cli::volume(&g, c).await,
        Command::MachineScale(c) => cli::machine_scale(&g, c).await,
        Command::Usage(c) => cli::usage(&g, c).await,
        Command::Update(a) => cli::update(&g, a.command).await,
        Command::UpdateGuard { data_dir } => cli::update_guard(&data_dir),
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

/// Prints clap's error and exits (2, stderr; `--help`, `--version`: 0, stdout). Clap leaves
/// the usage out of some errors (an invalid or unparseable value); those get the usage of the
/// subcommand concerned, in clap's place for it, so every rejected command line shows it once.
fn parse_failed(mut e: clap::Error) -> ! {
    if e.use_stderr()
        && e.kind() != ErrorKind::DisplayHelpOnMissingArgumentOrSubcommand
        && e.get(ContextKind::Usage).is_none()
    {
        e.insert(
            ContextKind::Usage,
            ContextValue::StyledStr(subcommand_usage()),
        );
    }
    e.exit()
}

/// The usage of the deepest subcommand named on the command line, found by a second parse
/// that ignores errors (and `--help`/`--version`, which would end it early).
fn subcommand_usage() -> StyledStr {
    let lenient = Cli::command()
        .ignore_errors(true)
        .disable_help_flag(true)
        .disable_version_flag(true)
        .try_get_matches()
        .ok();
    let mut names = Vec::new();
    let mut m = lenient.as_ref();
    while let Some((name, sub)) = m.and_then(ArgMatches::subcommand) {
        names.push(name.to_string());
        m = Some(sub);
    }
    // Named as clap names it in its own usage lines: the file name the binary was run as.
    let mut cmd = Cli::command();
    let argv0 = std::env::args_os().next().unwrap_or_default();
    if let Some(bin) = std::path::Path::new(&argv0)
        .file_name()
        .and_then(|f| f.to_str())
    {
        cmd = cmd.bin_name(bin);
    }
    cmd.build();
    let mut at = &mut cmd;
    for name in &names {
        if at.find_subcommand(name).is_none() {
            break;
        }
        at = at.find_subcommand_mut(name).expect("found above");
    }
    at.render_usage()
}
