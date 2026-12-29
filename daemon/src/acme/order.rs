//! One order, from any point to its end. Whatever a leader has done of it is stored before the
//! next step, so another leader goes on from there: it reads the order at the authority and
//! looks at its state, never at what was done last.

use super::client::{Authority, Check, Fault, OrderState, Problem};
use super::explain::{Findings, Taken, explain};
use super::look::{Addresses, Visit};
use super::{Shared, certificate, machines, schedule};
use crate::leader::LeaderContext;
use crate::state::automatic::{Cause, CertificateChange, DomainRow, Renewal, Sealed};
use crate::types::*;
use std::net::IpAddr;
use std::sync::Arc;
use std::time::Duration;
use tokio::time::Instant;

/// How long an order may take from its check on. After that it stays open for the next try.
const PATIENCE: Duration = Duration::from_secs(90);
/// The ingress machines have this long to say that they know the answer to the check.
const MACHINES_READY: Duration = Duration::from_secs(15);
/// A check asked for by the last leader this long ago counts as this one's.
const SAME_CHECK: Millis = 120_000;
/// How long all of it may take. Whatever hangs, its place among the orders is free again then, and
/// the next try goes on with what is stored.
const LONGEST: Duration = Duration::from_secs(300);
/// A domain that this cluster finds no address of is asked for all the same after this long: the
/// machine's resolver may have a private zone that hides the public one.
const NO_ADDRESS: Millis = 86_400_000;
/// Most addresses of one domain that are visited.
const MAX_VISITS: usize = 8;

pub struct Job {
    pub row: DomainRow,
    /// The port to try first.
    pub port: u16,
    /// The other one too, when that fails.
    pub both: bool,
}

/// What a finished try leaves for the next one.
pub struct Done {
    pub domain: String,
    pub failed: bool,
    /// What was seen when it failed.
    pub seen: Option<Seen>,
    pub limit: Option<(super::explain::Limit, Millis)>,
    /// How long the authority wants not to be asked.
    pub hold: Option<Duration>,
    /// How many orders were made at the authority.
    pub orders: u32,
    /// When the authority wants to be asked about renewal again.
    pub suggest: Option<Duration>,
}

/// What decides whether a failing domain is tried again before its time.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Seen {
    pub addresses: Vec<IpAddr>,
    /// Those that answered as this cluster.
    pub ours: Vec<IpAddr>,
    pub taken: Vec<Taken>,
}

impl Seen {
    /// `None` when the domain's addresses are not known: that says nothing of a change.
    pub fn of(addresses: Addresses, visits: &[(IpAddr, Visit)], taken: Vec<Taken>) -> Option<Seen> {
        Some(Seen {
            addresses: match addresses {
                Addresses::Found(addresses) => addresses,
                Addresses::None => Vec::new(),
                Addresses::Unknown => return None,
            },
            ours: visits
                .iter()
                .filter(|(_, visit)| *visit == Visit::Ours)
                .map(|(address, _)| *address)
                .collect(),
            taken,
        })
    }

    pub fn all_ours(&self) -> bool {
        !self.addresses.is_empty() && self.addresses.iter().all(|a| self.ours.contains(a))
    }
}

/// How far a job got.
#[derive(Default)]
struct Progress {
    orders: u32,
    /// The authority's checks are done: the order gives a certificate once it is finished, so it is
    /// worth more than a new one.
    passed: bool,
}

/// How a job ended.
enum Ended {
    /// With a certificate. When the authority wants to be asked about its renewal.
    Issued(Option<Duration>),
    /// Nothing is to be recorded.
    Nothing,
    Failed {
        fault: Option<Fault>,
        /// The order can't be gone on with.
        over: bool,
        /// Without asking the authority: the domain has no address.
        nowhere: bool,
        checks: Vec<(u16, Problem)>,
    },
}

/// Why a try ended.
enum Stop {
    /// The domain has no address.
    NoAddress,
    /// The authority made the check, and it failed.
    Check(Problem),
    Fault {
        fault: Fault,
        /// The order can't be gone on with.
        over: bool,
    },
    /// The ledger is full.
    Full,
    /// This node leads no more, or could not store a step.
    Lost(crate::Error),
}

impl From<crate::Error> for Stop {
    fn from(e: crate::Error) -> Stop {
        Stop::Lost(e)
    }
}

/// A fault that leaves the order as it is: the next try goes on with it.
fn open(fault: Fault) -> Stop {
    Stop::Fault { fault, over: false }
}

pub async fn run(ctx: LeaderContext, shared: Arc<Shared>, job: Job) -> Done {
    let domain = job.row.domain.clone();
    let mut done = Done {
        domain: domain.clone(),
        failed: false,
        seen: None,
        limit: None,
        hold: None,
        orders: 0,
        suggest: None,
    };
    let mut progress = Progress::default();
    let tried = tokio::time::timeout(LONGEST, tries(&ctx, &shared, &job, &mut progress)).await;
    done.orders = progress.orders;
    let (fault, over, nowhere, checks) = match tried {
        Ok(Ended::Issued(suggest)) => {
            done.suggest = suggest;
            return done;
        }
        Ok(Ended::Nothing) => return done,
        Ok(Ended::Failed {
            fault,
            over,
            nowhere,
            checks,
        }) => (fault, over, nowhere, checks),
        // It may have stored the certificate just before.
        Err(_) if has_another(&ctx, &job.row) => return done,
        Err(_) => {
            let fault = Fault::Unreachable("an order took longer than 5 minutes".into());
            (Some(fault), false, false, Vec::new())
        }
    };
    match &fault {
        Some(Fault::Unreachable(why) | Fault::Malformed(why)) => {
            tracing::warn!(%domain, authority = %shared.name, %why, "the certificate authority can't be asked");
        }
        Some(Fault::Problem(problem)) => {
            tracing::info!(%domain, kind = %problem.kind, detail = %problem.detail, "the certificate authority refused an order");
        }
        None => {}
    }
    let findings = find(&ctx, &shared, &domain, nowhere, checks, fault).await;
    let now = now_ms();
    let explained = explain(&findings, now);
    let tries = job.row.tries.saturating_add(1);
    let next_try = schedule::next_try(
        tries,
        now,
        job.row.not_after.filter(|_| job.row.id.is_some()),
        explained.not_before,
        explained.cause == Cause::Limit,
    );
    done.hold = explained
        .not_before
        .and_then(|at| u64::try_from(at - now).ok())
        .map(Duration::from_millis);
    done.limit = explained.limit.map(|limit| (limit, next_try));
    done.failed = true;
    done.seen = Seen::of(findings.addresses, &findings.visits, findings.taken);
    let failed = CertificateChange::Failed {
        cause: explained.cause,
        reason: explained.reason,
        next_try,
        over: over || (tries >= 3 && !progress.passed),
    };
    if let Err(e) = propose(&ctx, &domain, failed).await {
        tracing::debug!(%domain, error = %e, "the failure of an order was not stored");
    }
    done
}

/// The tries of one job: on its port, and then on the other one.
async fn tries(ctx: &LeaderContext, shared: &Shared, job: &Job, progress: &mut Progress) -> Ended {
    let domain = &job.row.domain;
    let mut port = job.port;
    let mut checks: Vec<(u16, Problem)> = Vec::new();
    let mut resumed = true;
    loop {
        let stop = match attempt(ctx, shared, &job.row, port, resumed, progress).await {
            Ok(suggest) => return Ended::Issued(suggest),
            Err(stop) => stop,
        };
        let (fault, over, nowhere) = match stop {
            Stop::Check(problem) => {
                // The same answer would come from the other port.
                let same = problem.is("caa") || problem.is("dns") || problem.is("rateLimited");
                checks.push((port, problem));
                let more = job.both && checks.len() == 1 && !same;
                if more && ledger_has_room(ctx, domain) {
                    port = other(port);
                    resumed = false;
                    continue;
                }
                (None, true, false)
            }
            Stop::NoAddress => (None, false, true),
            Stop::Fault { fault, over } => (Some(fault), over, false),
            Stop::Full if checks.is_empty() => return Ended::Nothing,
            Stop::Full => (None, true, false),
            Stop::Lost(e) => {
                tracing::debug!(%domain, error = %e, "an order for a certificate was interrupted");
                return Ended::Nothing;
            }
        };
        return Ended::Failed {
            fault,
            over,
            nowhere,
            checks,
        };
    }
}

fn has_another(ctx: &LeaderContext, before: &DomainRow) -> bool {
    matches!(ctx.state.automatic_certificate(&before.domain),
        Ok(Some(row)) if row.id != before.id)
}

pub fn other(port: u16) -> u16 {
    if port == 443 { 80 } else { 443 }
}

fn ledger_has_room(ctx: &LeaderContext, domain: &str) -> bool {
    let now = now_ms();
    matches!(ctx.state.automatic_certificate(domain),
        Ok(Some(row)) if row.ledger_free(now) <= now)
}

/// Stores a step. `false`: it no longer fits the domain's row.
async fn propose(
    ctx: &LeaderContext,
    domain: &str,
    change: CertificateChange,
) -> crate::Result<bool> {
    let command = Command::AutomaticCertificate {
        domain: domain.to_string(),
        change,
    };
    match ctx.propose(command).await?? {
        Outcome::Applied { applied } => Ok(applied),
        other => Err(crate::Error::internal(format!(
            "unexpected answer to a certificate's change: {other:?}"
        ))),
    }
}

/// One try on `port`. `resume`: an open order is gone on with. Answers when the authority wants to
/// be asked about the renewal again.
async fn attempt(
    ctx: &LeaderContext,
    shared: &Shared,
    row: &DomainRow,
    port: u16,
    resume: bool,
    progress: &mut Progress,
) -> Result<Option<Duration>, Stop> {
    let domain = row.domain.as_str();
    let authority: &Authority = &shared.authority;
    let mut port = port;
    let mut stored = false;
    // The check that the last leader asked for goes on.
    let mut counted = false;
    let kept = if resume {
        ctx.state.certificate_order(domain)?
    } else {
        None
    };
    let mut current = None;
    if let Some(kept) = kept {
        let key = crate::state::automatic::Sealed::open(&kept.key, &shared.data_key)?;
        match authority.read(&kept.url).await {
            Ok(order) if order.state != OrderState::Invalid => {
                stored = true;
                port = row.port.unwrap_or(port);
                counted = row
                    .checks
                    .last()
                    .is_some_and(|at| now_ms() - at < SAME_CHECK);
                current = Some((order, key));
            }
            // It is over, gone, or another account's: a new one.
            Ok(_)
            | Err(Fault::Problem(Problem {
                status: 400..500, ..
            })) => {}
            Err(fault) => return Err(open(fault)),
        }
    }
    let (mut order, key) = match current {
        Some(current) => current,
        None => {
            // Asked first: without an address the check can only fail, and that would count. But the
            // authority's look is the one that decides, so a domain that had a certificate or that
            // has waited for long is asked for in any case.
            if port != 53
                && row.id.is_none()
                && (0..NO_ADDRESS).contains(&(now_ms() - row.since))
                && shared.looker.addresses(domain).await == Addresses::None
            {
                return Err(Stop::NoAddress);
            }
            let replaces = match (&row.id, &row.directory) {
                (Some(id), Some(directory)) if *directory == authority.address => ctx
                    .state
                    .automatic_chain(id)?
                    .and_then(|chain| certificate::id_of(&chain)),
                _ => None,
            };
            let ordered = match authority
                .order(domain, replaces.as_ref().map(|id| id.0.as_str()))
                .await
            {
                // An open order of ours may name the same certificate, or the authority may not
                // know it: the order is as good without.
                Err(Fault::Problem(problem))
                    if replaces.is_some()
                        && !problem.is("rateLimited")
                        && !problem.is("rejectedIdentifier") =>
                {
                    authority.order(domain, None).await
                }
                ordered => ordered,
            };
            let order = ordered.map_err(|fault| Stop::Fault { fault, over: true })?;
            progress.orders += 1;
            progress.passed = false;
            let key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256)
                .map_err(|e| crate::Error::internal(format!("cannot make a key: {e}")))?;
            (order, key.serialize_pem())
        }
    };
    let sealed = Sealed(shared.data_key.seal(key.as_bytes())?);
    let ordered =
        |url: &str, port: Option<u16>, token: Option<String>| CertificateChange::Ordered {
            order_url: url.to_string(),
            order_key: sealed.clone(),
            port,
            token,
        };
    let mut asked = false;
    let mut finalized = false;
    let end = Instant::now() + PATIENCE;
    let mut pause = Duration::from_secs(1);
    loop {
        progress.passed = matches!(
            order.state,
            OrderState::Ready | OrderState::Processing | OrderState::Valid
        );
        match order.state {
            OrderState::Pending if !asked => {
                match authority
                    .check_for(&order, port, domain)
                    .await
                    .map_err(open)?
                {
                    Check::Passed => {}
                    Check::Failed(problem) => return Err(Stop::Check(problem)),
                    Check::Open { url, token } => {
                        let token = (port != 80).then_some(token);
                        if !counted
                            && !propose(ctx, domain, ordered(&order.url, Some(port), token.clone()))
                                .await?
                        {
                            return Err(Stop::Full);
                        }
                        stored = true;
                        machines::ready(ctx, domain, token.as_deref(), MACHINES_READY).await;
                        authority.ask(&url).await.map_err(open)?;
                    }
                }
                asked = true;
            }
            OrderState::Pending | OrderState::Processing => {}
            OrderState::Ready => {
                if !stored {
                    propose(ctx, domain, ordered(&order.url, None, None)).await?;
                    stored = true;
                }
                if !finalized {
                    let csr = request(domain, &key)?;
                    // The authority may look at the CAA record once more here.
                    authority
                        .finalize(&order, &csr)
                        .await
                        .map_err(|fault| Stop::Fault {
                            over: refused(&fault),
                            fault,
                        })?;
                    finalized = true;
                }
            }
            OrderState::Valid => return finish(ctx, shared, row, &order, &key).await,
            OrderState::Invalid => {
                let problem = match authority.check_for(&order, port, domain).await {
                    Ok(Check::Failed(problem)) => Some(problem),
                    Ok(_) => None,
                    Err(Fault::Unreachable(why)) => {
                        return Err(open(Fault::Unreachable(why)));
                    }
                    Err(_) => None,
                };
                return Err(match problem {
                    Some(problem) => Stop::Check(problem),
                    None => Stop::Fault {
                        fault: Fault::Problem(order.problem.unwrap_or_else(|| Problem {
                            detail: "it didn't say why".into(),
                            ..Problem::default()
                        })),
                        over: true,
                    },
                });
            }
        }
        if Instant::now() >= end {
            return Err(open(Fault::Problem(Problem {
                detail: "it has not finished the order yet".into(),
                ..Problem::default()
            })));
        }
        let wait = order.wait.map_or(pause, |wait| {
            wait.clamp(Duration::from_secs(1), PATIENCE / 3)
        });
        tokio::time::sleep(wait).await;
        pause = (pause * 3 / 2).min(Duration::from_secs(5));
        order = authority.read(&order.url).await.map_err(open)?;
    }
}

/// Whether the authority will say the same the next time, so that the order is of no use any more.
fn refused(fault: &Fault) -> bool {
    matches!(fault, Fault::Problem(p) if (400..500).contains(&p.status) && p.status != 429)
}

/// The request for the certificate (PKCS#10), signed with its key.
fn request(domain: &str, key_pem: &str) -> crate::Result<Vec<u8>> {
    let failed = |e: rcgen::Error| crate::Error::internal(format!("cannot make a request: {e}"));
    let key = rcgen::KeyPair::from_pem(key_pem).map_err(failed)?;
    let mut params = rcgen::CertificateParams::new(vec![domain.to_string()]).map_err(failed)?;
    params.distinguished_name = rcgen::DistinguishedName::new();
    let request = params.serialize_request(&key).map_err(failed)?;
    Ok(request.der().to_vec())
}

async fn finish(
    ctx: &LeaderContext,
    shared: &Shared,
    row: &DomainRow,
    order: &super::client::Order,
    key: &str,
) -> Result<Option<Duration>, Stop> {
    let domain = row.domain.as_str();
    let chain = shared
        .authority
        .download(order)
        .await
        .map_err(|fault| Stop::Fault {
            over: refused(&fault),
            fault,
        })?;
    let checked = certificate::check(&chain, domain, key, now_ms()).map_err(|why| Stop::Fault {
        fault: Fault::Problem(Problem {
            detail: format!("the certificate it gave can't be used: {why}"),
            ..Problem::default()
        }),
        // The same one comes each time, but this machine's clock may be what is wrong.
        over: row.tries >= 2,
    })?;
    let (not_before, not_after) = (checked.not_before, checked.not_after);
    let suggested = suggestion(&shared.authority, &chain).await;
    let renewal = suggested.map_or_else(
        || certificate::by_lifetime(not_before, not_after),
        |s| certificate::in_window(s.window, not_before, not_after, None),
    );
    store(
        ctx,
        shared,
        domain,
        order,
        checked.seal(key, &shared.data_key)?,
        renewal,
    )
    .await?;
    tracing::info!(%domain, "a certificate was issued");
    Ok(suggested.map(|s| s.again))
}

/// The authority's word on `chain`, if it gives one now.
pub async fn suggestion(authority: &Authority, chain: &str) -> Option<super::client::Suggested> {
    let id = certificate::id_of(chain)?;
    match authority.renewal(&id).await {
        Ok(suggested) => suggested,
        Err(fault) => {
            tracing::debug!(
                ?fault,
                "the authority doesn't say when to renew a certificate"
            );
            None
        }
    }
}

async fn store(
    ctx: &LeaderContext,
    shared: &Shared,
    domain: &str,
    order: &super::client::Order,
    certificate: crate::state::automatic::NewCertificate,
    renewal: Renewal,
) -> crate::Result<()> {
    let change = CertificateChange::Issued {
        order_url: Some(order.url.clone()),
        directory: Some(shared.authority.address.clone()),
        certificate: Box::new(certificate),
        renewal,
    };
    let mut tries = 0;
    loop {
        match propose(ctx, domain, change.clone()).await {
            Ok(_) => return Ok(()),
            // The order still has the certificate: if this fails for good, the next try or the
            // next leader fetches it.
            Err(e) if tries >= 3 => return Err(e),
            Err(_) => tries += 1,
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}

/// Looks at everything that can explain the failure.
async fn find(
    ctx: &LeaderContext,
    shared: &Shared,
    domain: &str,
    nowhere: bool,
    checks: Vec<(u16, Problem)>,
    fault: Option<Fault>,
) -> Findings {
    let addresses = match nowhere {
        true => Addresses::None,
        false if fault.is_some() || domain.starts_with("*.") => Addresses::Unknown,
        false => shared.looker.addresses(domain).await,
    };
    let machines = machines::addresses(ctx);
    let own: Vec<IpAddr> = machines.iter().flat_map(|(_, a)| a).copied().collect();
    let (visits, taken) = tokio::join!(
        visits(shared, domain, &addresses, &own),
        machines::taken(ctx)
    );
    Findings {
        domain: domain.to_string(),
        authority: shared.name.clone(),
        caa_name: shared.authority.caa_name().map(str::to_string),
        addresses,
        visits,
        checks,
        fault,
        taken,
        machines,
    }
}

/// `own`: the addresses of the ingress machines.
pub async fn visits(
    shared: &Shared,
    domain: &str,
    addresses: &Addresses,
    own: &[IpAddr],
) -> Vec<(IpAddr, Visit)> {
    let Addresses::Found(addresses) = addresses else {
        return Vec::new();
    };
    futures_util::future::join_all(addresses.iter().take(MAX_VISITS).map(|address| async {
        (
            *address,
            super::look::visit(*address, domain, shared.authority.fingerprint(), own).await,
        )
    }))
    .await
}
