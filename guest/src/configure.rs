use crate::init;
use crate::protocol::Request;
use std::collections::BTreeMap;
use std::fs;
use std::io;
use std::net::Ipv4Addr;
use std::path::Path;
use std::sync::RwLock;

pub type Environment = BTreeMap<String, String>;
static ENVIRONMENT: RwLock<Environment> = RwLock::new(BTreeMap::new());

pub fn environment() -> io::Result<Environment> {
    ENVIRONMENT
        .read()
        .map(|env| env.clone())
        .map_err(|_| io::Error::other("environment unavailable"))
}

fn replace(path: &str, data: &str) -> io::Result<()> {
    // A container's resolv.conf or machine-id may be a dangling symlink.
    let tmp = format!("{path}.nca-new");
    if fs::symlink_metadata(&tmp).is_ok() {
        fs::remove_file(&tmp)?;
    }
    fs::write(&tmp, data)?;
    fs::rename(tmp, path)
}

/// Keep the system bundle usable even in small images without a shell or
/// update-ca-certificates. A fork or a cached setup may include the old
/// public root. Replace it in place, keeping all the image's other roots.
pub fn trust(pem: &str) -> io::Result<()> {
    let (anchor, bundle) = if Path::new("/etc/pki/ca-trust").is_dir() {
        (
            "/etc/pki/ca-trust/source/anchors/nca-sandbox.crt",
            "/etc/pki/tls/certs/ca-bundle.crt",
        )
    } else {
        (
            "/usr/local/share/ca-certificates/nca-sandbox.crt",
            "/etc/ssl/certs/ca-certificates.crt",
        )
    };
    let read = |path: &Path| match fs::read_to_string(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(String::new()),
        result => result,
    };
    let old = read(Path::new(anchor))?;
    if pem.is_empty() && old.is_empty() {
        return Ok(());
    }
    let path = Path::new(bundle);
    let path = if path.exists() {
        path.canonicalize()?
    } else {
        fs::create_dir_all(path.parent().unwrap())?;
        path.to_owned()
    };
    let current = read(&path)?;
    let mut next = current.clone();
    for root in [&old[..], pem] {
        if !root.is_empty() {
            next = next.replace(root, "");
        }
    }
    if !pem.is_empty() {
        if !next.is_empty() && !next.ends_with('\n') {
            next.push('\n');
        }
        next.push_str(pem);
        fs::create_dir_all(Path::new(anchor).parent().unwrap())?;
    }
    if next != current {
        replace(
            path.to_str()
                .ok_or_else(|| io::Error::other("invalid CA bundle path"))?,
            &next,
        )?;
    }
    if old != pem {
        if pem.is_empty() {
            fs::remove_file(anchor)?;
        } else {
            replace(anchor, pem)?;
        }
    }
    Ok(())
}

pub fn apply(request: Request) -> io::Result<()> {
    let Request::Configure {
        v: 1,
        id,
        hostname,
        ip,
        prefix,
        gateway,
        dns,
        mtu,
        env,
        entropy,
        mac,
        renew,
    } = request
    else {
        return Err(io::Error::other("configure v1 required"));
    };
    if id.is_empty()
        || hostname.is_empty()
        || hostname.len() > 63
        || !hostname
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'-')
    {
        return Err(io::Error::other("invalid guest identity"));
    }
    if env
        .iter()
        .any(|(key, value)| key.is_empty() || key.contains(['=', '\0']) || value.contains('\0'))
    {
        return Err(io::Error::other("invalid guest environment"));
    }
    let new_identity = renew || fs::read_to_string("/etc/.nca-id").ok().as_deref() != Some(&id);
    if let Some(entropy) = entropy {
        crate::lifecycle::reseed(&entropy)?;
    }
    if new_identity || !Path::new("/run/nca/ssh_host_ed25519_key").exists() {
        crate::lifecycle::renew_keys()?;
    }
    if let Some(ip) = ip {
        let prefix = prefix
            .filter(|v| *v <= 32)
            .ok_or_else(|| io::Error::other("invalid prefix"))?;
        let mtu = mtu.unwrap_or(1500);
        if let Some(mac) = mac {
            init::ip(&["link", "set", "eth0", "down"])?;
            init::ip(&["link", "set", "eth0", "address", &mac])?;
        }
        init::ip(&["link", "set", "eth0", "mtu", &mtu.to_string(), "up"])?;
        init::ip(&["-4", "addr", "flush", "dev", "eth0"])?;
        init::ip(&["addr", "add", &format!("{ip}/{prefix}"), "dev", "eth0"])?;
        if let Some(gw) = gateway {
            if prefix == 32 {
                // Every destination, even the neighbouring app, must go
                // through the host's forwarding and grant checks.
                init::ip(&["route", "replace", &format!("{gw}/32"), "dev", "eth0"])?;
            }
            init::ip(&[
                "route",
                "replace",
                "default",
                "via",
                &gw.to_string(),
                "dev",
                "eth0",
            ])?;
        }
        let resolvers: String = dns
            .iter()
            .map(|addr| format!("nameserver {addr}\n"))
            .collect();
        replace("/etc/resolv.conf", &resolvers)?;
    } else if prefix.is_some() || gateway.is_some() || mtu.is_some() || !dns.is_empty() {
        return Err(io::Error::other("network settings require an address"));
    }
    init::set_hostname(&hostname)?;
    replace("/etc/hostname", &format!("{hostname}\n"))?;
    let addr = ip.unwrap_or(Ipv4Addr::new(127, 0, 1, 1));
    let mut hosts = fs::read_to_string("/etc/hosts")
        .unwrap_or_default()
        .lines()
        .filter(|line| !line.ends_with("# nca"))
        .map(|line| format!("{line}\n"))
        .collect::<String>();
    if !hosts.split_whitespace().any(|entry| entry == "localhost") {
        hosts.push_str("127.0.0.1 localhost\n::1 localhost\n");
    }
    hosts.push_str(&format!("{addr} {hostname} # nca\n"));
    replace("/etc/hosts", &hosts)?;
    if new_identity || !Path::new("/etc/machine-id").exists() {
        let uuid = fs::read_to_string("/proc/sys/kernel/random/uuid")?.replace('-', "");
        replace("/etc/machine-id", &uuid)?;
        replace("/etc/.nca-id", &id)?;
    }
    *ENVIRONMENT
        .write()
        .map_err(|_| io::Error::other("environment unavailable"))? = env;
    Ok(())
}
