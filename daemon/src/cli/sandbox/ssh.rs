//! OpenSSH is the terminal, SFTP and forwarding client on all three platforms.
//! Its proxy exchanges the keys *inside* the authorized upgrade, before either
//! SSH banner. Never trust a DNS answer or another session's known_hosts.
use super::{Client, Global, done, path};
use crate::{Error, Result};
use aws_lc_rs::signature::{ECDSA_P256_SHA256_FIXED_SIGNING, EcdsaKeyPair, KeyPair};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::json;
use std::fs::{self, File};
use std::io::{self, Write};
#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

const START: &str = "# BEGIN NCA SANDBOXES";
const END: &str = "# END NCA SANDBOXES";
const OPTIONS: &[&str] = &[
    "User root",
    "Port 22",
    "BatchMode yes",
    "ControlPath none",
    "ForwardAgent no",
    "ForwardX11 no",
    "IdentityAgent none",
    "IdentitiesOnly yes",
    "AddKeysToAgent no",
    #[cfg(unix)]
    "IdentityFile ${HOME}/.ssh/nca/box-%h.key",
    #[cfg(unix)]
    "UserKnownHostsFile ${HOME}/.ssh/nca/box-%h.host",
    #[cfg(windows)]
    "IdentityFile ~/.ssh/nca/box-%h.key",
    #[cfg(windows)]
    "UserKnownHostsFile ~/.ssh/nca/box-%h.host",
    "GlobalKnownHostsFile none",
    "StrictHostKeyChecking yes",
    "HostKeyAlgorithms ssh-ed25519",
    "UpdateHostKeys no",
    "CheckHostIP no",
    "VerifyHostKeyDNS no",
    "CanonicalizeHostname no",
];

fn proxy(g: &Global) -> Result<String> {
    let exe = std::env::current_exe()?;
    let exe = exe
        .to_str()
        .filter(|s| !s.contains(char::is_control))
        .ok_or_else(|| Error::invalid("install nca in a path OpenSSH can read"))?;
    let exe = exe.replace('%', "%%");
    #[cfg(unix)]
    let command = format!("'{}'", exe.replace('\'', "'\\''"));
    #[cfg(windows)]
    let command = format!("\"{}\"", exe.replace('\\', "/"));
    let mut line = format!("ProxyCommand {command}");
    if let Some(name) = &g.context {
        // ProxyCommand may be interpreted by a shell.
        if name.is_empty()
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_.@".contains(&b))
        {
            return Err(Error::invalid(
                "select this context with nca context use before using SSH",
            ));
        }
        line.push_str(&format!(" --context={name}"));
    }
    line.push_str(if cfg!(windows) {
        " box connect \"%n\""
    } else {
        " box connect '%n'"
    });
    Ok(line)
}

pub fn launch(g: &Global, name: &str, command: &[String]) -> Result<()> {
    path(name)?;
    let mut ssh = std::process::Command::new("ssh");
    ssh.args(["-F", "none"]);
    for option in OPTIONS {
        ssh.arg("-o").arg(option);
    }
    let status = ssh
        .arg("-o")
        .arg(proxy(g)?)
        .arg("--")
        .arg(format!("{name}.box"))
        .args(command)
        .status()
        .map_err(|_| Error::unavailable("install the OpenSSH client and put ssh on PATH"))?;
    if !status.success() {
        std::process::exit(status.code().unwrap_or(255));
    }
    Ok(())
}

fn directory() -> Result<PathBuf> {
    let dir = std::env::home_dir()
        .ok_or_else(|| Error::invalid("cannot locate your SSH directory"))?
        .join(".ssh")
        .join("nca");
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    builder.mode(0o700);
    builder.recursive(true).create(&dir)?;
    let meta = fs::symlink_metadata(&dir)?;
    if !meta.is_dir() {
        return Err(Error::invalid("~/.ssh/nca must be a private directory"));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if meta.permissions().mode() & 0o077 != 0 {
            return Err(Error::invalid(
                "protect SSH sessions with chmod 700 ~/.ssh/nca",
            ));
        }
    }
    Ok(dir)
}

fn create(file: &Path) -> io::Result<File> {
    let mut options = File::options();
    #[cfg(unix)]
    options.mode(0o600);
    options.create_new(true).write(true).open(file)
}

pub fn install(g: &Global) -> Result<()> {
    let dir = directory()?;
    let file = dir.parent().unwrap().join("config");
    let _lock = lock(&dir.join("config.lock"))?;
    let old = match fs::symlink_metadata(&file) {
        Ok(meta) if meta.is_file() => fs::read_to_string(&file)?,
        Ok(_) => return Err(Error::invalid("~/.ssh/config must be a regular file")),
        Err(e) if e.kind() == io::ErrorKind::NotFound => String::new(),
        Err(e) => return Err(e.into()),
    };
    let rest = if old.starts_with(START) {
        old.split_once(&format!("{END}\n"))
            .ok_or_else(|| Error::invalid("incomplete NCA block in ~/.ssh/config"))?
            .1
    } else {
        &old
    };
    if rest.contains(START) || rest.contains(END) {
        return Err(Error::invalid("unexpected NCA block in ~/.ssh/config"));
    }
    // First match wins. Restore global scope before the user's own options.
    let updated = format!(
        "{START}\nHost *.box\n  {}\n  {}\nHost *\n{END}\n{rest}",
        OPTIONS.join("\n  "),
        proxy(g)?
    );
    if updated != old {
        let tmp = dir.join(format!("config-{}", uuid::Uuid::new_v4()));
        let mut writer = create(&tmp)?;
        let result = (|| -> io::Result<()> {
            writer.write_all(updated.as_bytes())?;
            writer.sync_all()?;
            drop(writer);
            fs::rename(&tmp, &file)
        })();
        if result.is_err() {
            let _ = fs::remove_file(tmp);
        }
        result?;
    }
    done(
        g,
        "configured *.box in ~/.ssh/config".into(),
        &json!({"ok":true}),
    );
    Ok(())
}

fn lock(file: &Path) -> io::Result<File> {
    let file = File::options()
        .create(true)
        .truncate(false)
        .write(true)
        .read(true)
        .open(file)?;
    file.lock()?;
    Ok(file)
}

// OpenSSH expands IdentityFile per host, not per invocation. Serialize only
// login for that host. PEM has no OpenSSH public envelope or companion .pub
// that a simultaneous SSH process could cache before its proxy takes the lock.
struct Login {
    _lock: File,
    key: PathBuf,
    host: PathBuf,
}

impl Drop for Login {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.key);
        let _ = fs::remove_file(&self.host);
    }
}

impl Login {
    fn start(host: &str) -> Result<Self> {
        let dir = directory()?;
        let login = Self {
            _lock: lock(&dir.join(format!("box-{host}.lock")))?,
            key: dir.join(format!("box-{host}.key")),
            host: dir.join(format!("box-{host}.host")),
        };
        // A proxy killed during authentication can leave unusable files.
        for path in [&login.key, &login.host] {
            if let Err(e) = fs::remove_file(path)
                && e.kind() != io::ErrorKind::NotFound
            {
                return Err(e.into());
            }
        }
        Ok(login)
    }

    fn keys(&self, host: &str, public: &[u8; 32]) -> Result<Vec<u8>> {
        let mut blob = b"\0\0\0\x0bssh-ed25519\0\0\0\x20".to_vec();
        blob.extend_from_slice(public);
        writeln!(
            create(&self.host)?,
            "{host} ssh-ed25519 {}",
            STANDARD.encode(blob)
        )?;
        let failed = |_| Error::internal("cannot generate a temporary SSH identity");
        let pair = EcdsaKeyPair::generate(&ECDSA_P256_SHA256_FIXED_SIGNING).map_err(failed)?;
        let der = pair.to_pkcs8v1().map_err(failed)?;
        let mut file = create(&self.key)?;
        writeln!(file, "-----BEGIN PRIVATE KEY-----")?;
        for line in STANDARD.encode(der.as_ref()).as_bytes().chunks(64) {
            file.write_all(line)?;
            file.write_all(b"\n")?;
        }
        writeln!(file, "-----END PRIVATE KEY-----")?;
        Ok(pair.public_key().as_ref().to_vec())
    }
}

pub async fn connect(c: Client, host: &str) -> Result<()> {
    let name = host.strip_suffix(".box").unwrap_or(host);
    let endpoint = format!("{}/connect?port=22&ssh=true", path(name)?);
    let host = format!("{name}.box");
    let login = Login::start(&host)?;
    let (_, mut channel) = c.tunnel(&endpoint, &[]).await?;
    let mut public = [0; 32];
    tokio::time::timeout(Duration::from_secs(10), channel.read_exact(&mut public))
        .await
        .map_err(|_| Error::unavailable("missing guest SSH host key"))??;
    channel.write_all(&login.keys(&host, &public)?).await?;
    let (mut incoming, mut outgoing) = tokio::io::split(&mut channel);
    let mut output = tokio::io::stdout();
    let up = async {
        let mut input = tokio::io::stdin();
        tokio::io::copy(&mut input, &mut outgoing).await?;
        Ok::<(), Error>(())
    };
    let down = async {
        let mut data = [0; 65535];
        loop {
            let n = incoming.read_u16().await? as usize;
            if n == 0 {
                break;
            }
            incoming.read_exact(&mut data[..n]).await?;
            output.write_all(&data[..n]).await?;
            output.flush().await?;
        }
        Ok::<(), Error>(())
    };
    tokio::pin!(up);
    tokio::select! {
        result = &mut up => return result,
        result = tokio::time::timeout(Duration::from_secs(60), down) => {
            result.map_err(|_| Error::unavailable("SSH login timed out"))??;
        }
    }
    drop(login);
    tokio::select! {
        result = up => result,
        result = tokio::io::copy(&mut incoming, &mut output) => {
            result?;
            output.flush().await?;
            Ok(())
        }
    }
}
