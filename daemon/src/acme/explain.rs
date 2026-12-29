//! Why a domain has no certificate, in one sentence that names what to change.

use super::client::{Fault, Problem};
use super::look::{Addresses, Visit, is_public};
use crate::state::automatic::Cause;
use crate::types::{MachineId, Millis};
use std::net::IpAddr;

/// A port of an ingress machine that another program holds.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Taken {
    pub machine: MachineId,
    pub port: u16,
}

/// Everything that is known after a failed try.
pub struct Findings {
    pub domain: String,
    /// The authority as a person knows it.
    pub authority: String,
    /// The name a CAA record has to allow.
    pub caa_name: Option<String>,
    pub addresses: Addresses,
    /// Who answered at each of them.
    pub visits: Vec<(IpAddr, Visit)>,
    /// The checks that failed.
    pub checks: Vec<(u16, Problem)>,
    /// What else went wrong.
    pub fault: Option<Fault>,
    pub taken: Vec<Taken>,
    /// The ingress machines and their addresses.
    pub machines: Vec<(MachineId, Vec<IpAddr>)>,
}

/// A limit of the authority.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Limit {
    /// The registered domain it is for. `None`: for the whole account.
    pub name: Option<String>,
    /// How often one more is allowed.
    pub every: Option<Millis>,
}

pub struct Explained {
    pub cause: Cause,
    pub reason: String,
    /// The authority said when to ask again.
    pub not_before: Option<Millis>,
    pub limit: Option<Limit>,
}

/// "Let's Encrypt", or the host of another authority.
pub fn authority_name(directory: &str) -> String {
    let host = directory
        .parse::<hyper::Uri>()
        .ok()
        .and_then(|uri| uri.host().map(str::to_string))
        .unwrap_or_else(|| directory.to_string());
    if host == "letsencrypt.org" || host.ends_with(".letsencrypt.org") {
        "Let's Encrypt".into()
    } else {
        host
    }
}

/// The reason is shown to whoever may read the app's status, so it never names an address that is
/// neither public nor the cluster's: where a domain leads inside a network is not theirs to know.
pub fn explain(f: &Findings, now: Millis) -> Explained {
    let asked = match &f.fault {
        Some(Fault::Problem(problem)) => problem.retry_at,
        _ => None,
    };
    let plain = |cause, reason| Explained {
        cause,
        reason,
        not_before: asked,
        limit: None,
    };
    let (domain, authority) = (&f.domain, &f.authority);
    if let Some(Fault::Unreachable(_) | Fault::Malformed(_)) = f.fault {
        return plain(
            Cause::Unreachable,
            format!("this cluster can't reach {authority}"),
        );
    }
    let refusal = match &f.fault {
        Some(Fault::Problem(problem)) => Some(problem),
        _ => None,
    };
    let problems = || refusal.into_iter().chain(f.checks.iter().map(|(_, p)| p));
    if let Some(problem) = problems().find(|p| p.is("rateLimited")) {
        return limited(f, problem, now);
    }
    if refusal.is_some_and(|p| p.status >= 500) {
        return plain(
            Cause::Unreachable,
            format!("this cluster can't reach {authority}"),
        );
    }
    if problems().any(|p| p.is("caa")) {
        let name = f.caa_name.as_deref().unwrap_or(authority);
        return plain(
            Cause::Caa,
            format!("the CAA record of {domain} doesn't allow {name}"),
        );
    }
    if let Some(name) = domain.strip_prefix("*.")
        && !f.checks.is_empty()
    {
        return plain(
            Cause::NoDns,
            format!(
                "{authority} couldn't verify {domain}. Delegate _acme-challenge.{name} to ingress and open TCP and UDP port 53, or supply a wildcard with nca cert add"
            ),
        );
    }
    let addresses = match &f.addresses {
        // The authority's look is the one that counts, and it may have found one.
        Addresses::None if f.checks.is_empty() || problems().any(|p| p.is("dns")) => {
            return plain(
                Cause::NoDns,
                format!("{domain} has no DNS record. {}", point_it(f)),
            );
        }
        Addresses::Found(addresses) => addresses.as_slice(),
        Addresses::None | Addresses::Unknown => &[],
    };
    // A refusal of the order itself, or of what the DNS holds: no port has to do with it.
    let port = |p: &Problem| matches!(p.kind.as_str(), "connection" | "tls" | "unauthorized");
    if let Some(problem) = problems().find(|p| !port(p)).or(refusal) {
        return plain(
            Cause::Refused,
            format!("{authority} refused {domain}: {}", detail(f, problem)),
        );
    }
    let holds = |machine: MachineId, port: u16| {
        f.taken
            .iter()
            .any(|t| t.machine == machine && t.port == port)
    };
    let taken: Vec<&(MachineId, Vec<IpAddr>)> = f
        .machines
        .iter()
        .filter(|(machine, _)| holds(*machine, 80) && holds(*machine, 443))
        .collect();
    let visited = |address: &IpAddr| {
        f.visits
            .iter()
            .find(|(a, _)| a == address)
            .map(|(_, visit)| *visit)
    };
    let is_ours = |address: &IpAddr| {
        visited(address) == Some(Visit::Ours) || f.machines.iter().any(|(_, a)| a.contains(address))
    };
    // Before the ports: whatever holds one on a machine, the domain has to lead there first.
    if let Some(elsewhere) = addresses.iter().find(|a| !is_ours(a)) {
        // A machine in a cloud may not know its own public address.
        let hint = match (visited(elsewhere), taken.first()) {
            (Some(Visit::Silent), _) => {
                ". If that is your cluster, open ports 80 and 443 in its firewall".into()
            }
            (_, Some((machine, _))) => {
                format!(
                    ". If that is your cluster, another program on machine {machine} uses port 80"
                )
            }
            _ => String::new(),
        };
        let at = match is_public(*elsewhere) {
            true => elsewhere.to_string(),
            false => "an address inside a private network".into(),
        };
        return plain(
            Cause::PointsElsewhere,
            format!("{domain} points at {at}, which is not answering as this cluster{hint}"),
        );
    }
    // Of a machine that the domain leads to; which one that is may not be known.
    let known = |a: &IpAddr| f.machines.iter().any(|(_, own)| own.contains(a));
    let leads = |own: &[IpAddr]| addresses.iter().any(|a| own.contains(a));
    let unclear = addresses.is_empty() || !addresses.iter().all(known);
    if let Some((machine, _)) = taken.iter().find(|(_, own)| unclear || leads(own)) {
        return plain(
            Cause::PortTaken,
            format!("another program on machine {machine} uses port 80"),
        );
    }
    match addresses.first() {
        Some(address) => plain(
            Cause::PortsClosed,
            format!(
                "{authority} can't reach {address} on port 80 or 443. Open them in your firewall"
            ),
        ),
        None => {
            let detail = problems()
                .next()
                .map_or_else(|| "it didn't say why".into(), |p| detail(f, p));
            plain(
                Cause::Refused,
                format!("{authority} refused {domain}: {detail}"),
            )
        }
    }
}

/// What the authority said, without the addresses that are nobody's business.
fn detail(f: &Findings, problem: &Problem) -> String {
    let nobodys = |a: IpAddr| !is_public(a) && !f.machines.iter().any(|(_, own)| own.contains(&a));
    // An address may stand before a port, a colon or the end of a sentence.
    let hidden = |text: &str| {
        let text = text.trim_end_matches([':', '.']);
        let host = text.rsplit_once(':').map_or("", |(host, _)| host);
        let inner = text.trim_start_matches([':', '.']);
        [text, host, inner]
            .iter()
            .any(|t| t.parse().is_ok_and(nobodys))
    };
    let mut out = String::with_capacity(problem.detail.len());
    let mut rest = problem.detail.as_str();
    let of_address = |c: char| c.is_ascii_hexdigit() || c == ':' || c == '.';
    while let Some(start) = rest.find(of_address) {
        let end = rest[start..]
            .find(|c| !of_address(c))
            .map_or(rest.len(), |length| start + length);
        out.push_str(&rest[..start]);
        match &rest[start..end] {
            word if hidden(word) => out.push_str("a private address"),
            word => out.push_str(word),
        }
        rest = &rest[end..];
    }
    out + rest
}

/// Where the domain should point.
fn point_it(f: &Findings) -> String {
    let public = f
        .machines
        .iter()
        .flat_map(|(_, addresses)| addresses)
        .find(|a| is_public(**a));
    match (public, f.machines.first()) {
        (Some(address), _) => format!("Point it at {address}"),
        (None, Some((machine, _))) => {
            format!("Point it at the public address of machine {machine}")
        }
        (None, None) => "This cluster has no ingress machine it could point at".into(),
    }
}

/// The authority names its limits only in the text of the refusal.
fn limited(f: &Findings, problem: &Problem, now: Millis) -> Explained {
    let (domain, authority) = (&f.domain, &f.authority);
    let explained = |reason: String, limit: Option<Limit>| Explained {
        cause: Cause::Limit,
        reason,
        not_before: problem.retry_at,
        limit,
    };
    if problem.retry_at.is_none()
        && let Some(link) = &problem.link
        && problem.detail.contains("prevented")
    {
        return explained(
            format!("{authority} has paused {domain} after too many failures. Open {link}"),
            None,
        );
    }
    let next = problem
        .retry_at
        .map_or_else(|| "later".into(), |at| time(at.max(now)));
    let detail = problem.detail.as_str();
    let count = between(detail, "(", ")").and_then(|n| n.parse::<u32>().ok());
    let name = between(detail, "\"", "\"");
    let hours = between(detail, "in the last ", "h").and_then(|n| n.parse::<i64>().ok());
    let every = count
        .zip(hours)
        .filter(|(count, _)| *count > 0)
        .map(|(count, hours)| hours * 3_600_000 / Millis::from(count));
    let span = match hours {
        Some(168) => "a week".to_string(),
        Some(1) => "an hour".into(),
        Some(hours) => format!("in {hours} hours"),
        None => String::new(),
    };
    match (count, name) {
        (Some(count), _) if detail.contains("exact set") && hours.is_some() => explained(
            format!(
                "{authority} allows {count} certificates {span} for exactly {domain}. Next try: {next}"
            ),
            None,
        ),
        (Some(count), Some(name)) if detail.contains("certificates") && hours.is_some() => {
            explained(
                format!(
                    "{authority} allows {count} new certificates {span} for {name}. Next try: {next}. A wildcard certificate of your own avoids this"
                ),
                Some(Limit {
                    name: Some(name.to_ascii_lowercase()),
                    every,
                }),
            )
        }
        (Some(count), _) if detail.contains("new orders") && hours.is_some() => explained(
            format!(
                "{authority} allows {count} new orders {span} for this cluster. Next try: {next}"
            ),
            Some(Limit { name: None, every }),
        ),
        (Some(count), _) if detail.contains("failed authorizations") && hours.is_some() => {
            explained(
                format!(
                    "{authority} allows {count} failed checks {span} for {domain}. Next try: {next}"
                ),
                None,
            )
        }
        _ => explained(
            format!(
                "{authority} has a limit that {domain} is over: {}. Next try: {next}",
                self::detail(f, problem)
            ),
            None,
        ),
    }
}

fn between<'a>(text: &'a str, start: &str, end: &str) -> Option<&'a str> {
    let (_, rest) = text.split_once(start)?;
    rest.split_once(end).map(|(inner, _)| inner)
}

/// `2026-12-24 14:05 UTC`.
pub fn time(at: Millis) -> String {
    chrono::DateTime::from_timestamp_millis(at).map_or_else(
        || at.to_string(),
        |t| t.format("%Y-%m-%d %H:%M UTC").to_string(),
    )
}
