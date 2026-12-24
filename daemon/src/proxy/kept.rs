//! What Caddy keeps for a machine: the certificates it got for it and the root behind
//! `https="internal"`. Read, never written.
//!
//! Below `<caddy_dir>/data/caddy` (Caddy 2.11.3):
//! `certificates/<authority>/<domain>/<domain>.{key,crt,json}`, where `<authority>` is `local` for
//! internal ones, and `pki/authorities/local/root.{crt,key}`.

use crate::acme::handover::{Found, FoundRoot, Issuer};
use std::path::Path;
use std::time::Duration;

/// Caddy writes the key first and the certificate some milliseconds later: this often it is read
/// again when the two don't fit.
const TRIES: u32 = 10;
const AGAIN: Duration = Duration::from_millis(200);

#[derive(Default)]
pub(super) struct Kept {
    pub(super) found: Vec<Found>,
    pub(super) root: Option<FoundRoot>,
    /// Files that are no usable pair: the domain (or the file's name) and why.
    pub(super) unusable: Vec<(String, String)>,
}

/// Blocks: it reads one directory for each certificate.
pub(super) fn read(caddy_dir: &Path) -> Kept {
    let data = caddy_dir.join("data/caddy");
    let mut kept = Kept::default();
    for authority in directories(&data.join("certificates")) {
        let internal = authority.file_name().is_some_and(|n| n == "local");
        for dir in directories(&authority) {
            let Some(name) = dir.file_name().and_then(|n| n.to_str()).map(str::to_string) else {
                continue;
            };
            let (crt, key) = (
                dir.join(format!("{name}.crt")),
                dir.join(format!("{name}.key")),
            );
            if !crt.exists() {
                // It never got one: only the key of a try.
                continue;
            }
            match pair(&crt, &key) {
                Ok((chain_pem, key_pem, domains)) => {
                    // The certificate says what it is for; a file name can't hold every name.
                    for domain in domains {
                        kept.found.push(Found {
                            domain,
                            issuer: if internal {
                                Issuer::Internal
                            } else {
                                Issuer::Acme
                            },
                            chain_pem: chain_pem.clone(),
                            key_pem: key_pem.clone(),
                        });
                    }
                }
                Err(why) => kept.unusable.push((name, why)),
            }
        }
    }
    let root = data.join("pki/authorities/local");
    if let (Ok(certificate_pem), Ok(key_pem)) = (
        std::fs::read_to_string(root.join("root.crt")),
        std::fs::read_to_string(root.join("root.key")),
    ) {
        kept.root = Some(FoundRoot {
            certificate_pem,
            key_pem,
        });
    }
    kept
}

fn directories(path: &Path) -> Vec<std::path::PathBuf> {
    let Ok(entries) = std::fs::read_dir(path) else {
        return Vec::new();
    };
    let mut out: Vec<_> = entries
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.is_dir())
        .collect();
    out.sort();
    out
}

/// The chain, the key and the names of a certificate whose key fits. The reason never quotes a
/// file.
fn pair(crt: &Path, key: &Path) -> Result<(String, String, Vec<String>), String> {
    let mut why = String::new();
    for attempt in 0..TRIES {
        if attempt > 0 {
            std::thread::sleep(AGAIN);
        }
        let text = |path: &Path| std::fs::read_to_string(path);
        let (before, chain, after) = match (text(key), text(crt), text(key)) {
            (Ok(before), Ok(chain), Ok(after)) => (before, chain, after),
            _ => {
                why = "Caddy's files for it can't be read".into();
                continue;
            }
        };
        if before != after {
            why = "Caddy is replacing it".into();
            continue;
        }
        match domains(&chain, &after) {
            Ok(domains) => return Ok((chain, after, domains)),
            Err(e) => why = e,
        }
    }
    Err(why)
}

/// The names in the certificate, once the key is the leaf's.
fn domains(chain: &str, key: &str) -> Result<Vec<String>, String> {
    let (_, pem) = x509_parser::pem::parse_x509_pem(chain.as_bytes())
        .map_err(|_| "Caddy's certificate for it can't be read".to_string())?;
    let leaf = pem
        .parse_x509()
        .map_err(|_| "Caddy's certificate for it can't be read".to_string())?;
    let key = rcgen::KeyPair::from_pem(key)
        .map_err(|_| "Caddy's key for it can't be read".to_string())?;
    use rcgen::PublicKeyData;
    if key.subject_public_key_info() != leaf.public_key().raw {
        return Err("Caddy's key for it is not the certificate's".into());
    }
    let names = leaf
        .subject_alternative_name()
        .ok()
        .flatten()
        .map(|names| {
            names
                .value
                .general_names
                .iter()
                .filter_map(|name| match name {
                    x509_parser::extensions::GeneralName::DNSName(name) => {
                        Some(name.to_ascii_lowercase())
                    }
                    _ => None,
                })
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    if names.is_empty() {
        return Err("Caddy's certificate for it names no domain".into());
    }
    Ok(names)
}
