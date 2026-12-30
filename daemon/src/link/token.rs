//! The token a platform's website gives out: `ncal_` and base64url (no padding, as in
//! `auth::JoinToken`) of `{"url", "code", "scope", "workloads"?}`. The code is good for one
//! link; the token names where the website answers and what the link may do.

use crate::Result;
use crate::contract::wire::Scope;
use crate::error::{Error, ErrorCode};
use crate::state::StateReader;
use crate::types::{Labels, SandboxGrant};
use base64::Engine;

const PREFIX: &str = "ncal_";
/// The longest cluster name, as `nca setup` takes it.
const NAME_MAX: usize = 128;

/// A decoded token. Its `Debug` leaves the code out.
#[derive(Clone, PartialEq, Eq)]
pub struct LinkToken {
    /// The website's one route, `https://` and normalized.
    pub url: String,
    /// The secret of the token.
    pub code: String,
    /// What the link may do: a scope of API keys, never a join scope.
    pub scope: Scope,
    /// The workloads of a `deploy` link (`app/web`, `job/report`); empty for other scopes.
    pub workloads: Vec<String>,
    pub sandbox: Option<SandboxGrant>,
}

impl std::fmt::Debug for LinkToken {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LinkToken")
            .field("url", &self.url)
            .field("scope", &self.scope)
            .field("workloads", &self.workloads)
            .finish_non_exhaustive()
    }
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Wire {
    url: String,
    code: String,
    scope: String,
    #[serde(default)]
    workloads: Vec<String>,
    #[serde(default)]
    labels: Labels,
    #[serde(default)]
    secrets: Vec<String>,
    #[serde(default)]
    connects_to: Vec<String>,
}

fn bad(reason: impl std::fmt::Display) -> Error {
    Error::invalid_at("token", reason)
}

impl LinkToken {
    /// Reads a token; `invalid` at `token` otherwise. No error repeats a part of the code.
    pub fn decode(token: &str) -> Result<LinkToken> {
        let body = token
            .trim()
            .strip_prefix(PREFIX)
            .ok_or_else(|| bad("is not a link token (expected ncal_...)"))?;
        let malformed = || bad("is not a complete link token; copy it again from the website");
        let json = base64::engine::general_purpose::URL_SAFE_NO_PAD
            .decode(body)
            .map_err(|_| malformed())?;
        let t: Wire = serde_json::from_slice(&json).map_err(|_| malformed())?;
        if t.code.is_empty() || t.code.chars().any(char::is_control) {
            return Err(malformed());
        }
        let https = t
            .url
            .get(..8)
            .is_some_and(|s| s.eq_ignore_ascii_case("https://"));
        if !https || t.url.contains('@') {
            return Err(bad(
                "names a website that is not an https:// address without user info",
            ));
        }
        let url = crate::contract::validate::webhook::https_url("token", &t.url)?;
        let scope = crate::state::tokens::parse_scope(&t.scope)
            .filter(|s| !s.is_join())
            .ok_or_else(|| {
                bad("use admin, deploy, read, infrastructure, billing or sandbox scope")
            })?;
        let sandbox = if scope == Scope::Sandbox {
            let grant = SandboxGrant {
                labels: t.labels,
                secrets: t.secrets,
                connects_to: t.connects_to,
            };
            crate::state::tokens::validate_sandbox_grant(&grant)
                .map_err(|_| bad("a sandbox link needs valid labels, secret and app names"))?;
            Some(grant)
        } else {
            if !t.labels.is_empty() || !t.secrets.is_empty() || !t.connects_to.is_empty() {
                return Err(bad("labels, secrets and connects_to require sandbox scope"));
            }
            None
        };
        match (scope, t.workloads.is_empty()) {
            (Scope::Deploy, true) => return Err(bad("has the scope deploy and no workloads")),
            (Scope::Deploy, false) | (_, true) => {}
            (_, false) => return Err(bad("has workloads, which only the scope deploy takes")),
        }
        Ok(LinkToken {
            url,
            code: t.code,
            scope,
            workloads: t.workloads,
            sandbox,
        })
    }

    /// The host (and port) of the website, for messages.
    pub fn host(&self) -> &str {
        host_of(&self.url)
    }

    /// What the cluster remembers the token by: SHA-256 of its website and its code.
    pub fn code_hash(&self) -> Vec<u8> {
        let mut hash = aws_lc_rs::digest::Context::new(&aws_lc_rs::digest::SHA256);
        hash.update(self.url.as_bytes());
        hash.update(b"\n");
        hash.update(self.code.as_bytes());
        hash.finish().as_ref().to_vec()
    }
}

/// The host (and port) of a link's `https://` address.
pub(super) fn host_of(url: &str) -> &str {
    let rest = url.strip_prefix("https://").unwrap_or(url);
    rest.split(['/', '?']).next().unwrap_or(rest)
}

/// What the website answers a `check` call; the fields a link's other calls use are ignored.
#[derive(serde::Deserialize)]
struct Answer {
    #[serde(default)]
    name: Option<String>,
}

/// The one `check` call: asks the website whether it takes `token`, and answers its name for
/// this cluster. It carries no key and uses up nothing, so it can be made again. `state` is the
/// cluster's, `None` on a machine that is in no cluster yet.
///
/// `invalid` at `token` when the website refuses the token (`401`) or its address is one the
/// webhook target policy refuses; `unavailable` when it does not answer as it should.
pub async fn check(
    cfg: &crate::NodeConfig,
    state: Option<&StateReader>,
    token: &LinkToken,
) -> Result<Option<String>> {
    use crate::webhooks::{post_json, target};
    let targets = match state {
        Some(state) => target::policy(cfg, state)?,
        None => target::policy_before_cluster(cfg)?,
    };
    let body = serde_json::to_vec(&serde_json::json!({ "check": true, "code": token.code }))
        .map_err(Error::internal)?;
    let host = token.host();
    let answer = post_json(cfg, &targets, &token.url, None, body, cfg.webhook_timeout)
        .await
        .map_err(|e| match e.code {
            ErrorCode::Invalid => bad(e.message),
            _ => Error::unavailable(format!("the website {host} did not answer: {}", e.message)),
        })?;
    match answer.status {
        200 => {}
        401 => {
            return Err(bad(format!(
                "was refused by {host}: it is expired, already used or revoked; get a new one there"
            )));
        }
        other => {
            return Err(Error::unavailable(format!(
                "the website {host} answered {other}; try again later"
            )));
        }
    }
    let answer: Answer = serde_json::from_slice(&answer.body).map_err(|_| {
        Error::unavailable(format!(
            "the website {host} did not answer as a link's website does"
        ))
    })?;
    match answer.name {
        Some(n) if n.trim().is_empty() || n.len() > NAME_MAX || n.chars().any(char::is_control) => {
            Err(Error::unavailable(format!(
                "the website {host} answered a cluster name that is not 1 to {NAME_MAX} characters"
            )))
        }
        name => Ok(name),
    }
}
