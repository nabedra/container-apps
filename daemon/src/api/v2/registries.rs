//! Owner: P5. Registry logins (v2.md §11.8).
//!
//! A login is committed as `PutSecret` of the internal secret `nca.registry/<host>` (the
//! password, sealed with the cluster data key) carrying the login row, which `apply` stores
//! as the `Kind::Registry` resource the 1.0.0 pull path, secret pinning and the leader's
//! digest resolution already read (`StateReader::registry_auth_for_image`). An identical
//! `set` is a no-op; a login never bumps the cluster revision and never restarts or stops a
//! pod. The password is never returned.

use super::Req;
use super::secrets::{idempotency_key, propose, remove_secret, secret_outcome};
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::state::secrets::{
    RegistryLoginRecord, normalize_registry_host, registry_secret_name, value_digest,
};
use crate::types::{Command, RegistryLoginRow, SecretWrite};
use crate::v2::wire::{self, CheckResult, RegistryInfo, RegistryLogin};

/// v2.md §7.6 (decision): username at most 256 chars, password at most 64 KiB.
const USERNAME_MAX: usize = 256;
const PASSWORD_MAX: usize = 64 << 10;

fn host(r: &Req) -> crate::Result<String> {
    normalize_registry_host(r.id()?)
}

fn info(l: RegistryLoginRecord) -> RegistryInfo {
    RegistryInfo {
        host: l.host,
        username: l.username,
        updated_at: l.updated_at,
    }
}

fn find(r: &Req, host: &str) -> crate::Result<RegistryLoginRecord> {
    let (_, state) = super::voter(&r.ctx)?;
    state
        .registry_login(host)?
        .ok_or_else(|| Error::not_found(format!("no registry login for {host:?}")))
}

/// `GET /v2/registries`.
pub async fn list(r: Req) -> ApiResult {
    let (_, state) = super::voter(&r.ctx)?;
    let paging = super::events::cluster_pagination(&r, ("v2/registries", r.caller.token_id()))?;
    super::deploy::read_barrier(&r).await?;
    let all = state.registry_logins()?;
    // Logins are few (one per host); page over the host order.
    let after = paging.request.page_token.as_deref();
    let limit = paging.request.limit.unwrap_or(100) as usize;
    let mut items: Vec<RegistryInfo> = all
        .into_iter()
        .filter(|l| after.map_or(true, |a| l.host.as_str() > a))
        .take(limit + 1)
        .map(info)
        .collect();
    let next = if items.len() > limit {
        items.truncate(limit);
        items.last().map(|l| l.host.clone())
    } else {
        None
    };
    http::ok(&wire::Page {
        items,
        next_page_token: paging.next_token(next)?,
    })
}

/// `GET /v2/registries/{host}`.
pub async fn get(r: Req) -> ApiResult {
    let host = host(&r)?;
    super::deploy::read_barrier(&r).await?;
    http::ok(&info(find(&r, &host)?))
}

/// `PUT /v2/registries/{host}`: identical login -> no-op (`updated_at` unchanged).
pub async fn put(r: Req) -> ApiResult {
    let host = host(&r)?;
    let body: RegistryLogin = r.json()?;
    if body.username.is_empty() || body.username.chars().count() > USERNAME_MAX {
        return Err(Error::invalid_at("username", "must be 1 to 256 characters").into());
    }
    if body.username.chars().any(char::is_control) {
        return Err(Error::invalid_at("username", "must not contain control characters").into());
    }
    if body.password.is_empty() || body.password.len() > PASSWORD_MAX {
        return Err(Error::invalid_at("password", "must be 1 byte to 64 KiB").into());
    }
    let key = idempotency_key(&r)?;
    let name = registry_secret_name(&host);
    let (cluster, _) = super::voter(&r.ctx)?;
    let data_key = cluster.identity.keys.vault_key()?;
    let ciphertext = data_key.seal(body.password.as_bytes())?;
    let digest = value_digest(data_key, &name, body.password.as_bytes());
    let username = body.username.clone();
    drop(body);
    let command = Command::PutSecret {
        name,
        ciphertext,
        v2: Some(SecretWrite {
            digest,
            rotate: false,
            registry: Some(RegistryLoginRow {
                host: host.clone(),
                username: username.clone(),
            }),
        }),
    };
    let (_, updated_at) = secret_outcome(propose(&r, command, key).await?)?;
    http::ok(&RegistryInfo {
        host,
        username,
        updated_at,
    })
}

/// `DELETE /v2/registries/{host}`: idempotent; running pods keep the pull they made.
pub async fn remove(r: Req) -> ApiResult {
    let host = host(&r)?;
    remove_secret(&r, registry_secret_name(&host)).await
}

/// `POST /v2/registries/{host}:test`: authenticates against the registry with the stored
/// login; the answer never carries the password.
pub async fn action(r: Req) -> ApiResult {
    if r.verb() != Some("test") {
        return Err(Error::not_found("no such action on /v2/registries/{host}").into());
    }
    let host = host(&r)?;
    let login = find(&r, &host)?;
    let Some(ciphertext) = &login.ciphertext else {
        return http::ok(&CheckResult {
            ok: false,
            message: Some(format!(
                "the password of the registry login for {host:?} is missing"
            )),
        });
    };
    let (cluster, _) = super::voter(&r.ctx)?;
    let password = cluster.identity.keys.vault_key()?.open(ciphertext)?;
    let url = if login.url == format!("https://{host}") {
        crate::api::registries::login_url(&host)
    } else {
        login.url.clone()
    };
    let result =
        crate::api::registries::verify(&url, Some((login.username.as_str(), password.as_slice())))
            .await;
    drop(password);
    http::ok(&match result {
        Ok(()) => CheckResult {
            ok: true,
            message: None,
        },
        Err(e) => CheckResult {
            ok: false,
            message: Some(e.message),
        },
    })
}
