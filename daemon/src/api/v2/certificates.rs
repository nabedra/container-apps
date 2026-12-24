//! (1.2.1, P2) Uploaded certificates: `POST /v3/certificates`, `GET /v3/certificates`,
//! `GET /v3/certificates/{id}`, `DELETE /v3/certificates/{id}?force=true`
//! (plans/1.2.1/implementation.md, "Wire").
//!
//! The private key is write-only: the handler seals it with the data key before it is
//! proposed, and no answer, error, event or log line carries it or the password. Neither
//! the request body nor [`Parsed`] has a `Debug` that could print them.

use super::Req;
use super::secrets::{idempotency_key, propose};
use crate::api::http::{self, ApiResult};
use crate::certificates::parse::{Parsed, parse};
use crate::error::{Error, ErrorCode};
use crate::state::certificates as store;
use crate::types::{CertificateRow, Command, Millis, Outcome, now_ms};
use crate::v2::wire;
use axum::http::StatusCode;
use base64::Engine;
use serde::{Deserialize, Serialize};

const MAX_FILES: usize = 8;
const MAX_FILE: usize = 64 << 10;

/// The body of `POST /v3/certificates`. No `Debug`: it holds the key and the password.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AddBody {
    files: Vec<String>,
    #[serde(default)]
    password: Option<String>,
}

/// One certificate as every route answers it.
#[derive(Serialize)]
struct CertificateInfo {
    id: String,
    domains: Vec<String>,
    issuer: String,
    key_type: String,
    not_before: Millis,
    expires_at: Millis,
    created_at: Millis,
    /// Route IDs (`domain + path`) the certificate serves now.
    routes: Vec<String>,
    /// Add answer only: the stored certificates this one replaced.
    #[serde(skip_serializing_if = "Option::is_none")]
    replaced: Option<Vec<String>>,
}

#[derive(Serialize)]
struct Removed {
    removed: bool,
}

fn info(
    row: &CertificateRow,
    routes: Vec<String>,
    replaced: Option<Vec<String>>,
) -> CertificateInfo {
    CertificateInfo {
        id: row.id.clone(),
        domains: row.domains.clone(),
        issuer: row.issuer.clone(),
        key_type: row.key_type.clone(),
        not_before: row.not_before,
        expires_at: row.not_after,
        created_at: row.created_at,
        routes,
        replaced,
    }
}

fn id(r: &Req) -> crate::Result<String> {
    let id = r.id()?;
    let ok = id.len() == 12
        && id
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
    if !ok {
        return Err(Error::invalid_at(
            "id",
            "must be 12 lowercase hex characters",
        ));
    }
    Ok(id.to_string())
}

/// The stored row and the routes selecting it, or `not_found`.
fn read_one(r: &Req, id: &str) -> crate::Result<(CertificateRow, Vec<String>)> {
    let (_, state) = super::voter(&r.ctx)?;
    state.read(|c| {
        let row =
            store::row(c, id)?.ok_or_else(|| Error::not_found(format!("no certificate {id:?}")))?;
        let routes = store::routes_by_certificate(c)?
            .remove(id)
            .unwrap_or_default();
        Ok((row, routes))
    })
}

/// SHA-256 over the DER of the first certificate of `chain_pem`: the leaf.
fn leaf_fingerprint(chain_pem: &str) -> crate::Result<Vec<u8>> {
    use rustls::pki_types::CertificateDer;
    use rustls::pki_types::pem::PemObject;
    let leaf = CertificateDer::pem_slice_iter(chain_pem.as_bytes())
        .next()
        .ok_or_else(|| Error::invalid("no certificate found in the files"))?
        .map_err(|_| Error::invalid("no certificate found in the files"))?;
    Ok(
        aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, leaf.as_ref())
            .as_ref()
            .to_vec(),
    )
}

fn decode_files(files: &[String]) -> crate::Result<Vec<Vec<u8>>> {
    if files.is_empty() || files.len() > MAX_FILES {
        return Err(Error::invalid_at(
            "files",
            format!("pass 1 to {MAX_FILES} files"),
        ));
    }
    let b64 = base64::engine::general_purpose::STANDARD;
    files
        .iter()
        .enumerate()
        .map(|(i, f)| {
            let bytes = b64
                .decode(f.as_bytes())
                .map_err(|_| Error::invalid_at(format!("files[{i}]"), "is not valid base64"))?;
            if bytes.is_empty() || bytes.len() > MAX_FILE {
                return Err(Error::invalid_at(
                    format!("files[{i}]"),
                    "must be 1 byte to 64 KiB",
                ));
            }
            Ok(bytes)
        })
        .collect()
}

/// The `Outcome::Certificate` of a `PutCertificate`, also out of a replayed receipt.
fn certificate_outcome(o: Outcome) -> crate::Result<(String, bool, Vec<String>)> {
    match o {
        Outcome::Certificate {
            id,
            created,
            replaced,
        } => Ok((id, created, replaced)),
        Outcome::Replayed { response } => match serde_json::from_value(response) {
            Ok(Outcome::Certificate {
                id,
                created,
                replaced,
            }) => Ok((id, created, replaced)),
            _ => Err(Error::internal(
                "the stored answer of this Idempotency-Key is not a certificate write",
            )),
        },
        _ => Err(Error::internal("unexpected outcome of a certificate write")),
    }
}

/// `POST /v3/certificates`: `201`, or `200` when the identical certificate is stored.
pub async fn add(r: Req) -> ApiResult {
    let body: AddBody = r.json()?;
    if body.password.as_deref() == Some("") {
        return Err(Error::invalid_at("password", "must not be empty").into());
    }
    let files = decode_files(&body.files)?;
    let key = idempotency_key(&r)?;
    let Parsed {
        chain_pem,
        key_pkcs8_pem,
        meta,
    } = parse(&files, body.password.as_deref(), now_ms())?;
    drop(body);
    drop(files);
    let fingerprint = leaf_fingerprint(&chain_pem)?;
    let (cluster, _) = super::voter(&r.ctx)?;
    let sealed = cluster
        .identity
        .keys
        .vault_key()?
        .seal(key_pkcs8_pem.as_bytes())?;
    drop(key_pkcs8_pem);
    let row = CertificateRow {
        id: meta.id,
        fingerprint,
        domains: meta.domains,
        issuer: meta.issuer,
        key_type: meta.key_type,
        not_before: meta.not_before,
        not_after: meta.not_after,
        created_at: meta.created_at,
        chain: chain_pem,
        key: sealed,
        warned: None,
    };
    let outcome = propose(&r, Command::PutCertificate { row }, key).await?;
    // A retry, or the identical certificate already stored, adds nothing.
    if let Outcome::Certificate {
        id,
        created: true,
        replaced,
    } = &outcome
    {
        r.audit("certificate.added", &format!("certificate/{id}"));
        for old in replaced {
            r.audit("certificate.removed", &format!("certificate/{old}"));
        }
    }
    let (id, created, replaced) = certificate_outcome(outcome)?;
    super::deploy::read_barrier(&r).await?;
    let (row, routes) = read_one(&r, &id)?;
    let status = if created {
        StatusCode::CREATED
    } else {
        StatusCode::OK
    };
    Ok(http::json_response(
        status,
        &info(&row, routes, Some(replaced)),
    ))
}

/// `GET /v3/certificates`: by ID.
pub async fn list(r: Req) -> ApiResult {
    let (_, state) = super::voter(&r.ctx)?;
    let paging = super::events::cluster_pagination(&r, ("v3/certificates", r.caller.token_id()))?;
    super::deploy::read_barrier(&r).await?;
    let (rows, mut routes) =
        state.read(|c| Ok((store::rows(c)?, store::routes_by_certificate(c)?)))?;
    let after = paging.request.page_token.as_deref();
    let limit = paging.request.limit.unwrap_or(100) as usize;
    let mut items: Vec<CertificateInfo> = rows
        .iter()
        .filter(|row| after.is_none_or(|a| row.id.as_str() > a))
        .take(limit + 1)
        .map(|row| info(row, routes.remove(&row.id).unwrap_or_default(), None))
        .collect();
    let next = if items.len() > limit {
        items.truncate(limit);
        items.last().map(|c| c.id.clone())
    } else {
        None
    };
    http::ok(&wire::Page {
        items,
        next_page_token: paging.next_token(next)?,
    })
}

/// `GET /v3/certificates/{id}`.
pub async fn get(r: Req) -> ApiResult {
    let id = id(&r)?;
    super::deploy::read_barrier(&r).await?;
    let (row, routes) = read_one(&r, &id)?;
    http::ok(&info(&row, routes, None))
}

/// `DELETE /v3/certificates/{id}?force=true`: repeatable; an unknown ID is
/// `{"removed": false}`, a refusal `409 conflict` with `details.routes`.
pub async fn remove(r: Req) -> ApiResult {
    let id = id(&r)?;
    let force = match r.query.get("force").map(String::as_str) {
        None | Some("false") => false,
        Some("true") => true,
        Some(_) => return Err(Error::invalid_at("force", "must be true or false").into()),
    };
    let key = idempotency_key(&r)?;
    let subject = format!("certificate/{id}");
    let removed = match propose(&r, Command::DeleteCertificate { id, force }, key).await {
        Ok(outcome) => {
            if !matches!(outcome, Outcome::Replayed { .. }) {
                r.audit("certificate.removed", &subject);
            }
            true
        }
        Err(e) if e.code == ErrorCode::NotFound => false,
        Err(e) => return Err(e.into()),
    };
    http::ok(&Removed { removed })
}
