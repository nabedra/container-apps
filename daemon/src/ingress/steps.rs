//! (1.2.12) Which version a visitor gets during a rollout with steps
//! (plans/1.2.12/gradual-rollouts.md, "Visitors, not requests").
//!
//! There are 10,000 places. A visitor has the same one for the whole rollout, and the places below
//! the share get the new version, so a larger share keeps everybody who had it.
//!
//! **Every ingress machine has to find the same place, whatever its version**, so this is fixed:
//!
//! - A user, by the header that the app declares: SHA-256 of the trial's name
//!   ([`protocol::Trial::id`](super::protocol::Trial::id)), a zero byte and the header's value as
//!   it came. The first eight bytes, as a big-endian number, modulo 10,000.
//! - The number `n` of the cookie: `(n × stretch + shift) mod 10,000`, both from the SHA-256 of
//!   the trial's name. `shift` is its first eight bytes as a big-endian number, modulo 10,000.
//!   With `k`, the next eight bytes modulo 4,000, `stretch` is `k / 4 × 10` plus the `k mod 4`th
//!   of 1, 3, 7 and 9: a number without a common factor with 10,000, so that each place still has
//!   one number. By a shift alone those who are first would be neighbours each time, and one in
//!   fourteen rollouts would begin with most of the people of the one before.
//!
//! The cookie says nothing about its visitor: a hundred in a million have the same.

use super::protocol::Steps;
use crate::types::LogIndex;
use aws_lc_rs::{constant_time, digest};
use hyper::Uri;
use hyper::header::{self, HeaderMap, HeaderName, HeaderValue};
use rand::RngExt;
use serde::{Deserialize, Serialize};

const PLACES: u32 = 10_000;
/// The visitor's number, `0000` to `9999`.
const NUMBER: &str = "nca-rollout";
/// The token of a rollout, in a link and in a cookie.
const PREVIEW: &str = "nca-preview";
/// 30 days, the longest a step can last.
const NUMBER_LASTS: u32 = 30 * 24 * 3600;

/// How the visitors are split. While it stays the same, the two versions can be compared.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Split {
    /// [`Steps::at`].
    pub at: LogIndex,
    /// The places below it get the new version.
    pub below: u32,
    /// The steps are over: nobody is left to compare with, and the trial of ten seconds judges.
    pub over: bool,
}

/// The share of a route's new version.
#[derive(PartialEq, Eq)]
pub struct Share {
    split: Split,
    percent: u32,
    user: Option<HeaderName>,
    /// Never printed.
    token: Box<str>,
    /// The trial's name, and what it makes of a number.
    id: Box<str>,
    stretch: u32,
    shift: u32,
}

/// Who asks.
pub enum Who {
    /// Has opened the link with this token.
    Preview(Box<str>),
    /// What the declared header says.
    User(HeaderValue),
    Number {
        number: u32,
        /// The answer has to tell the visitor.
        new: bool,
    },
}

fn part(hash: &digest::Digest, at: usize) -> u64 {
    let mut bytes = [0; 8];
    bytes.copy_from_slice(&hash.as_ref()[at..at + 8]);
    u64::from_be_bytes(bytes)
}

impl Share {
    /// `ready` pods of `of` are there: the new version never gets a larger share than that.
    pub fn new(steps: &Steps, id: &str, ready: usize, of: u32) -> Self {
        let ready = ready as u64 * u64::from(PLACES) / u64::from(of.max(1));
        let percent = steps.share.min(100);
        let hash = digest::digest(&digest::SHA256, id.as_bytes());
        let k = (part(&hash, 8) % 4000) as u32;
        Share {
            split: Split {
                at: steps.at,
                below: u64::from(percent * PLACES / 100).min(ready) as u32,
                over: percent == 100,
            },
            percent,
            user: (steps.user_header.as_deref()).and_then(|name| name.parse().ok()),
            token: steps.token.as_str().into(),
            id: id.into(),
            stretch: k / 4 * 10 + [1, 3, 7, 9][k as usize % 4],
            shift: (part(&hash, 0) % u64::from(PLACES)) as u32,
        }
    }

    pub fn split(&self) -> Split {
        self.split
    }

    /// Whether that is this rollout's token. An empty one opens nothing.
    fn is_token(&self, said: &[u8]) -> bool {
        !said.is_empty()
            && constant_time::verify_slices_are_equal(said, self.token.as_bytes()).is_ok()
    }

    /// Whether the request opens the link.
    pub fn opens(&self, query: Option<&str>) -> bool {
        query.is_some_and(|query| {
            query
                .split('&')
                .filter_map(|part| part.strip_prefix(PREVIEW)?.strip_prefix('='))
                .any(|said| self.is_token(said.as_bytes()))
        })
    }

    /// The cookie that who opens the link gets. It ends with the browser's session.
    pub fn pass(&self, route: &str, https: bool) -> Option<HeaderValue> {
        // A browser compares the path as it is written in the address. One that could be written
        // in several ways, or that would end the attribute, is left to the token alone.
        let plain = |b: u8| b.is_ascii_alphanumeric() || b"/-._~!$&'()*+=:@".contains(&b);
        let path = Some(route).filter(|r| !r.is_empty() && r.bytes().all(plain));
        cookie(
            format!("{PREVIEW}={}; Path={}", self.token, path.unwrap_or("/")),
            https,
        )
    }

    pub fn who(&self, headers: &HeaderMap) -> Who {
        if cookies(headers, PREVIEW).any(|said| self.is_token(said)) {
            return Who::Preview(self.token.clone());
        }
        // An empty one names nobody: all who send it would share a place.
        let user = self.user.as_ref().and_then(|name| headers.get(name));
        if let Some(user) = user.filter(|v| !v.is_empty()) {
            return Who::User(user.clone());
        }
        let known = cookies(headers, NUMBER).find_map(|said| {
            let good = said.len() == 4 && said.iter().all(u8::is_ascii_digit);
            good.then(|| said.iter().fold(0, |n, d| n * 10 + u32::from(d - b'0')))
        });
        Who::Number {
            number: known.unwrap_or_else(|| rand::rng().random_range(0..PLACES)),
            // At 0 % and at 100 % all have the same version.
            new: known.is_none() && (1..100).contains(&self.percent),
        }
    }

    /// Whether the token that opened the link is still this rollout's.
    pub fn is_open_to(&self, who: Option<&Who>) -> bool {
        matches!(who, Some(Who::Preview(token)) if self.is_token(token.as_bytes()))
    }

    /// Whether the visitor's place gets the new version.
    pub fn covers(&self, who: Option<&Who>) -> bool {
        if self.split.below >= PLACES {
            return true;
        }
        let place = match who {
            Some(Who::User(user)) => {
                let mut hash = digest::Context::new(&digest::SHA256);
                hash.update(self.id.as_bytes());
                hash.update(&[0]);
                hash.update(user.as_bytes());
                (part(&hash.finish(), 0) % u64::from(PLACES)) as u32
            }
            Some(Who::Number { number, .. }) => (number * self.stretch + self.shift) % PLACES,
            // The share, or the rollout with this link, came after the request.
            Some(Who::Preview(_)) | None => PLACES,
        };
        place < self.split.below
    }
}

impl Who {
    /// The cookie that keeps the visitor at this place.
    pub fn number(&self, https: bool) -> Option<HeaderValue> {
        let Who::Number { number, new: true } = self else {
            return None;
        };
        cookie(
            format!("{NUMBER}={number:04}; Path=/; Max-Age={NUMBER_LASTS}"),
            https,
        )
    }
}

fn cookie(what: String, https: bool) -> Option<HeaderValue> {
    let secure = if https { "; Secure" } else { "" };
    let mut value =
        HeaderValue::from_str(&format!("{what}; HttpOnly; SameSite=Lax{secure}")).ok()?;
    value.set_sensitive(true);
    Some(value)
}

/// The values of a cookie that a visitor sent, over HTTP/2 in several headers.
pub(super) fn cookies<'a>(headers: &'a HeaderMap, name: &'a str) -> impl Iterator<Item = &'a [u8]> {
    let all = headers.get_all(header::COOKIE).iter();
    all.flat_map(|line| line.as_bytes().split(|b| *b == b';'))
        .filter_map(|pair| value_of(pair, name))
}

fn value_of<'a>(pair: &'a [u8], name: &str) -> Option<&'a [u8]> {
    pair.trim_ascii()
        .strip_prefix(name.as_bytes())?
        .strip_prefix(b"=")
}

/// Takes the token out of the cookies: the app doesn't get it. All else stays as it was sent.
pub fn hide_token(headers: &mut HeaderMap) {
    hide_cookie(headers, PREVIEW);
}

pub(super) fn hide_cookie(headers: &mut HeaderMap, name: &str) {
    let lines: Vec<HeaderValue> = headers.get_all(header::COOKIE).iter().cloned().collect();
    headers.remove(header::COOKIE);
    for line in lines {
        let pairs = || line.as_bytes().split(|b| *b == b';');
        if !pairs().any(|pair| value_of(pair, name).is_some()) {
            headers.append(header::COOKIE, line);
            continue;
        }
        let kept: Vec<&[u8]> = pairs()
            .filter(|pair| value_of(pair, name).is_none())
            .collect();
        let kept = kept.join(&b';');
        if !kept.trim_ascii().is_empty()
            && let Ok(line) = HeaderValue::from_bytes(kept.trim_ascii())
        {
            headers.append(header::COOKIE, line);
        }
    }
}

/// The address without the token, for a visitor who is there already.
pub fn without_token(uri: &Uri) -> String {
    without_parameter(uri, PREVIEW)
}

pub(super) fn without_parameter(uri: &Uri, name: &str) -> String {
    let path = uri.path();
    let mut to = String::with_capacity(path.len() + 2);
    // `//name` and `/\name` would be another host.
    if matches!(path.as_bytes(), [b'/', b'/' | b'\\', ..]) {
        to.push_str("/.");
    }
    to.push_str(path);
    let rest = (uri.query().unwrap_or_default().split('&'))
        .filter(|part| part.split('=').next() != Some(name));
    for (at, part) in rest.enumerate() {
        to.push(if at == 0 { '?' } else { '&' });
        to.push_str(part);
    }
    to
}

/// Whether a cache may give the answer to other visitors, who would all get this one's cookie.
pub fn is_shared(headers: &HeaderMap) -> bool {
    headers.get_all(header::CACHE_CONTROL).iter().any(|line| {
        line.as_bytes().split(|b| *b == b',').any(|directive| {
            let name = directive.split(|b| *b == b'=').next().unwrap_or_default();
            let name = name.trim_ascii();
            name.eq_ignore_ascii_case(b"public") || name.eq_ignore_ascii_case(b"s-maxage")
        })
    })
}
