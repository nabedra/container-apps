//! Laptop and Linux sandbox commands. Lifecycle requests use the controller's
//! idempotency keys. Guest writes are never replayed.
mod command;
mod copy;
mod screen;
mod ssh;

use super::{
    Client, Global, admin_client, done, fmt_bytes, get, kv, label_query, list, parse_duration_ms,
    parse_labels, parse_size, show, show_list, with_query, write,
};
use crate::{Error, Result};
use clap::{Args, Subcommand};
pub(crate) use command::execute;
use serde_json::{Value, json};
use std::num::NonZeroU16;
use tokio::net::TcpListener;

pub(super) const BOXES: &str = "/v3/sandboxes";
const SNAPSHOTS: &str = "/v3/sandbox-snapshots";

#[derive(Args, Debug)]
pub struct Resources {
    /// Number of virtual CPUs.
    #[arg(long)]
    cpu: Option<u32>,
    /// Memory, for example 4Gi.
    #[arg(long)]
    memory: Option<String>,
    /// Disk size, for example 20Gi. Existing disks can only grow.
    #[arg(long)]
    disk: Option<String>,
}

impl Resources {
    fn apply(self, body: &mut Value) -> Result<()> {
        if let Some(cpu) = self.cpu {
            body["cpu"] = json!(cpu);
        }
        for (field, size) in [("memory", self.memory), ("disk", self.disk)] {
            if let Some(size) = size {
                body[field] = json!(parse_size(&size)?);
            }
        }
        Ok(())
    }
}

#[derive(Subcommand, Debug)]
pub enum BoxCmd {
    /// Start a new sandbox. Without a name, remove it after a day of inactivity.
    New {
        name: Option<String>,
        #[command(flatten)]
        resources: Resources,
        /// Container image. Defaults to the NCA Ubuntu image.
        #[arg(long, conflicts_with = "from")]
        image: Option<String>,
        /// Start from a saved disk.
        #[arg(long)]
        from: Option<String>,
        /// Script to run when preparing the image.
        #[arg(long)]
        setup: Option<String>,
        /// Idle time before sleep, e.g. 10m or never.
        #[arg(long)]
        sleep_after: Option<String>,
        /// Idle time before removal, e.g. 30d or never.
        #[arg(long)]
        remove_after: Option<String>,
        /// Label KEY=VALUE (repeatable).
        #[arg(long = "label")]
        labels: Vec<String>,
        /// Allow access to this app (repeatable).
        #[arg(long)]
        connects_to: Vec<String>,
        /// Disable public internet access.
        #[arg(long)]
        no_internet: bool,
    },
    /// List sandboxes without waking them.
    List {
        #[arg(long = "label")]
        labels: Vec<String>,
    },
    /// Show a sandbox without waking it.
    Get { name: String },
    /// Run one command and return its exit code. Use -- before the command.
    Run {
        name: String,
        #[arg(long)]
        cwd: Option<String>,
        /// Maximum runtime, e.g. 10m.
        #[arg(long)]
        timeout: Option<String>,
        #[arg(last=true, required=true, num_args=1..)]
        command: Vec<String>,
    },
    /// Copy a file or directory between this machine and NAME:/path.
    /// Directory uploads use Git to respect .gitignore.
    Cp { source: String, destination: String },
    /// Open a terminal or run a command using OpenSSH.
    Ssh {
        name: String,
        #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
        command: Vec<String>,
    },
    /// Add private *.box hosts to your OpenSSH config.
    SshConfig,
    /// ProxyCommand for OpenSSH. Standard input and output carry SSH bytes.
    Connect { host: String },
    /// Forward a private TCP port to this machine's loopback interface.
    Forward {
        name: String,
        port: NonZeroU16,
        /// Local port. Defaults to the guest port. Use 0 to choose a free port.
        #[arg(long)]
        local: Option<u16>,
    },
    /// Open the desktop in a browser. Keep this process running while using it.
    Screen { name: String },
    /// Print a shareable HTTPS link to one service.
    Url {
        name: String,
        port: NonZeroU16,
        /// Anyone can use the service without a link key.
        #[arg(long)]
        public: bool,
    },
    /// Change the resources of a running sandbox.
    Resize {
        name: String,
        #[command(flatten)]
        resources: Resources,
    },
    /// Put a sandbox to sleep until its next use.
    Sleep { name: String },
    /// Copy the running machine, including its memory.
    Fork {
        name: String,
        target: Option<String>,
    },
    /// Save its disk as a snapshot.
    Save { name: String, target: String },
    /// List saved disks.
    Snapshots,
    /// Delete one saved disk.
    RemoveSnapshot { name: String },
    /// Delete a sandbox and its disk.
    Remove { name: String },
}

pub(crate) fn path(name: &str) -> Result<String> {
    if name.is_empty()
        || name.len() > 40
        || name.starts_with('-')
        || name.ends_with('-')
        || !name
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    {
        return Err(Error::invalid(
            "use a sandbox name of up to 40 lower-case letters, digits and interior hyphens",
        ));
    }
    Ok(format!("{BOXES}/{name}"))
}

/// The MCP server binds a validated name to the ID returned by the voter.
pub(super) fn target(selector: &str) -> Result<String> {
    let Some((name, id)) = selector.split_once('@') else {
        return path(selector);
    };
    if !id
        .strip_prefix("sb_")
        .is_some_and(|s| s.len() == 12 && s.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return Err(Error::invalid("invalid sandbox ID"));
    }
    Ok(format!("{}@{id}", path(name)?))
}

fn row(value: &Value) -> Value {
    let mut row = value.clone();
    for field in ["memory", "disk", "size"] {
        row[field] = json!(fmt_bytes(value.get(field)));
    }
    row["labels"] = json!(super::labels_text(value.get("labels")));
    row
}

pub(super) async fn run(g: &Global, cmd: BoxCmd) -> Result<()> {
    use BoxCmd::*;
    let c = match &cmd {
        Ssh { name, command } => return ssh::launch(g, name, command),
        SshConfig => return ssh::install(g),
        _ => admin_client(g).await?,
    };
    let (endpoint, body) = match cmd {
        Ssh { .. } | SshConfig => unreachable!(),
        Connect { host } => {
            ssh::connect(c, &host).await?;
            // A blocking stdin read can outlive a revoked connection. Close
            // the proxy pipes now instead of waiting for runtime shutdown.
            std::process::exit(0);
        }
        New {
            name,
            resources,
            image,
            from,
            setup,
            sleep_after,
            remove_after,
            labels,
            connects_to,
            no_internet,
        } => {
            let mut body = json!({"name":name,"image":image,"snapshot":from,"setup":setup,
                "labels":parse_labels(&labels)?,"connects_to":connects_to,"internet":!no_internet});
            resources.apply(&mut body)?;
            for (field, value) in [("sleep_after", sleep_after), ("remove_after", remove_after)] {
                if let Some(value) = value {
                    body[field] = if value == "never" {
                        Value::Null
                    } else {
                        json!(parse_duration_ms(&value)?)
                    };
                }
            }
            (BOXES.into(), body)
        }
        Resize { name, resources } => {
            let mut body = json!({});
            resources.apply(&mut body)?;
            (format!("{}:resize", path(&name)?), body)
        }
        Sleep { name } => (format!("{}:sleep", path(&name)?), json!({})),
        Fork { name, target } => (format!("{}:fork", path(&name)?), json!({"name":target})),
        Save { name, target } => (format!("{}:save", path(&name)?), json!({"name":target})),
        Remove { ref name } | RemoveSnapshot { ref name } => {
            let (kind, endpoint) = if matches!(cmd, Remove { .. }) {
                ("sandbox", path(name)?)
            } else {
                (
                    "snapshot",
                    format!("{SNAPSHOTS}/{}", crate::api::client::encode(name)),
                )
            };
            let v = write(&c, "DELETE", &endpoint, None, &[]).await?;
            done(g, format!("{kind} {name} removed"), &v);
            return Ok(());
        }
        Get { name } => {
            show(g, &get(&c, &path(&name)?).await?, kv);
            return Ok(());
        }
        List { labels } => {
            let rows = list(&c, &with_query(BOXES, &label_query(&labels)?)).await?;
            show_list(
                g,
                rows,
                &[
                    ("NAME", "/name"),
                    ("STATE", "/state"),
                    ("MACHINE", "/machine"),
                    ("CPU", "/cpu"),
                    ("MEMORY", "/memory"),
                    ("DISK", "/disk"),
                    ("LABELS", "/labels"),
                    ("REASON", "/reason"),
                ],
                Some(row),
            );
            return Ok(());
        }
        Snapshots => {
            show_list(
                g,
                list(&c, SNAPSHOTS).await?,
                &[
                    ("NAME", "/name"),
                    ("SIZE", "/size"),
                    ("CREATED", "/created_at"),
                    ("LABELS", "/labels"),
                ],
                Some(row),
            );
            return Ok(());
        }
        Run {
            name,
            cwd,
            timeout,
            command,
        } => {
            let body = json!({"command":command::script(command),"cwd":cwd,"timeout":timeout.as_deref().map(parse_duration_ms).transpose()?});
            let end = execute(&c, &name, &body, |frame, data| {
                command::print_chunk(g, frame, data)
            })
            .await?;
            if g.json {
                println!("{end}");
            }
            let code = end["exit_code"]
                .as_i64()
                .ok_or_else(|| Error::unavailable("missing command exit code"))?;
            if code != 0 {
                std::process::exit(code as i32);
            }
            return Ok(());
        }
        Cp {
            source,
            destination,
        } => {
            copy::transfer(&c, &source, &destination).await?;
            if g.json {
                println!("{}", json!({"ok":true}));
            }
            return Ok(());
        }
        Url { name, port, public } => {
            let body = json!({"port":port,"public":public});
            let v: Value = c
                .request("POST", &format!("{}/urls", path(&name)?), Some(&body), &[])
                .await?;
            let url = v["url"]
                .as_str()
                .filter(|s| s.starts_with("https://") && !s.contains(char::is_control))
                .ok_or_else(|| Error::unavailable("no HTTPS address in the response"))?;
            show(g, &v, |_| println!("{url}"));
            return Ok(());
        }
        Forward { name, port, local } => {
            return forward(g, c, &name, port, local.unwrap_or(port.get())).await;
        }
        Screen { name } => return screen::open(g, c, &name).await,
    };
    let v = write(&c, "POST", &endpoint, Some(&body), &[]).await?;
    show(g, &v, |v| {
        let name = v["name"].as_str().unwrap_or("-");
        if let Some(reason) = v["reason"].as_str() {
            println!("{name} waits: {reason}");
        } else {
            println!("{name}");
        }
    });
    Ok(())
}

async fn forward(g: &Global, c: Client, name: &str, port: NonZeroU16, local: u16) -> Result<()> {
    let endpoint = path(name)?;
    get(&c, &endpoint).await?;
    let listener = TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, local)).await?;
    let address = listener.local_addr()?;
    done(
        g,
        format!("{address} -> {name}:{port}"),
        &json!({"address":address,"name":name,"port":port}),
    );
    let target = format!("{endpoint}/connect?port={port}");
    loop {
        let (mut socket, _) = listener.accept().await?;
        let (c, target) = (c.clone(), target.clone());
        tokio::spawn(async move {
            match c.tunnel(&target, &[]).await {
                Ok((_, mut tunnel)) => {
                    let _ = tokio::io::copy_bidirectional(&mut socket, &mut tunnel).await;
                }
                Err(e) => eprintln!("forward: {e}"),
            }
        });
    }
}
