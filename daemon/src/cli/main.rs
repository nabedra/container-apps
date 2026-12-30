//! Owner: F (1.1.0: P11). Plan: CLI reference. The `nca` program: daemon and CLI in one.
//!
//! It is part of the library, and `src/main.rs` only calls it: a program that awaits async
//! functions of a library compiles them a second time, with all that they use.
//!
//! Exit code 0 on success, 1 on any error (journalctl's code for `logs`). Errors go to stderr
//! as `error: <code>: <message> (request <id>)`, or as the API's error body with `--json`.
//! A command line the parser rejects exits 2 with clap's message and the usage of the
//! subcommand concerned on stderr; `--help` and `--version` print to stdout and exit 0.

use super::{Global, args::*};
use crate::cli;
use clap::builder::StyledStr;
use clap::error::{ContextKind, ContextValue, ErrorKind};
use clap::{ArgMatches, CommandFactory, Parser};

#[tokio::main]
pub async fn main() {
    // Clap quotes bad arguments. Reject a pasted invitation before parsing, including
    // when it would otherwise be accepted as the value of an unrelated option.
    if is_join()
        && std::env::args_os().skip(1).any(|arg| {
            let arg = arg.to_string_lossy();
            arg.contains("ncaj_") || arg.contains("nca_tok_")
        })
    {
        invalid_join_args();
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
        #[cfg(feature = "daemon")]
        Command::Setup { token, new } => cli::setup(&g, token, new).await,
        #[cfg(feature = "daemon")]
        Command::Join(a) => cli::join(&g, a).await,
        #[cfg(feature = "daemon")]
        Command::Uninstall { purge } => cli::uninstall(&g, purge).await,
        #[cfg(feature = "daemon")]
        Command::Status => cli::status(&g).await,
        #[cfg(feature = "daemon")]
        Command::Start => cli::start(&g).await,
        #[cfg(feature = "daemon")]
        Command::Stop => cli::stop(&g).await,
        #[cfg(feature = "daemon")]
        Command::Restart => cli::restart(&g).await,
        #[cfg(feature = "daemon")]
        Command::Logs { follow } => cli::logs(&g, follow).await,
        Command::Version => cli::version(&g).await,
        #[cfg(feature = "daemon")]
        Command::Daemon { config } => cli::daemon(&g, config).await,
        Command::Box(c) => cli::sandbox::run(&g, c).await,
        Command::Mcp { sandbox } => cli::mcp::run(&g, sandbox).await,
        Command::Context(c) => cli::context(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Cluster(c) => cli::cluster(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Events(a) => cli::events(&g, a).await,
        #[cfg(feature = "daemon")]
        Command::LocalWebhook(c) => cli::webhook(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Webhook(c) => cli::cluster_webhook(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Machines(a) => cli::machines(&g, a).await,
        #[cfg(feature = "daemon")]
        Command::Machine(c) => cli::machine(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Apps(a) => cli::apps(&g, a).await,
        #[cfg(feature = "daemon")]
        Command::App(c) => cli::app(&g, c).await,
        Command::Quota(c) => cli::quota(&g, c).await,
        Command::Quotas => cli::quotas(&g).await,
        #[cfg(feature = "daemon")]
        Command::Jobs => cli::jobs(&g).await,
        #[cfg(feature = "daemon")]
        Command::Job(c) => cli::job(&g, c).await,
        Command::Token(c) => cli::token(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Link(c) => cli::link(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Secret(c) => cli::secret(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Cert(c) => cli::cert(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Deploy(a) => cli::deploy(&g, a).await,
        #[cfg(feature = "daemon")]
        Command::Volumes(a) => cli::volumes(&g, a).await,
        #[cfg(feature = "daemon")]
        Command::Volume(c) => cli::volume(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::MachineScale(c) => cli::machine_scale(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Usage(c) => cli::usage(&g, c).await,
        #[cfg(feature = "daemon")]
        Command::Update(a) => cli::update(&g, a.command).await,
        #[cfg(feature = "daemon")]
        Command::UpdateGuard { data_dir } => cli::update_guard(&data_dir),
        #[cfg(feature = "daemon")]
        Command::Ingress { number, .. } => cli::ingress(number).await,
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
    // A malformed invitation might lack its prefix. Never quote a rejected join argument.
    if e.use_stderr() && is_join() {
        invalid_join_args();
    }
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

fn is_join() -> bool {
    let mut args = std::env::args_os().skip(1);
    while let Some(arg) = args.next() {
        if arg == "--context" {
            args.next();
        } else if arg != "--json" && !arg.as_encoded_bytes().starts_with(b"--context=") {
            return arg == "join";
        }
    }
    false
}

fn invalid_join_args() -> ! {
    eprintln!(
        "error: use the hidden prompt, stdin or --invite-file PATH alone for the invitation. \
         Never put it on the command line.\n\nUsage: nca join [OPTIONS]\n\nSee 'nca join --help'."
    );
    std::process::exit(2)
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
