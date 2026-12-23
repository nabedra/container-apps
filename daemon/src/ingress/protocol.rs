//! (1.2.6) What the daemon and the ingress say to each other.
//!
//! The ingress (`nca ingress`) is the process that holds ports 80 and 443. It outlives the daemon,
//! and during a handover there are several: one that serves and older ones that finish what they
//! began. Each listens on a socket of its own in [`RUN_DIR`], `<pid>.sock`; [`CONTROL_SOCKET`] is
//! a link to the one that serves. The daemon connects to all of them and sends each the same
//! tables: a request held in an older process still waits for its pod.
//!
//! **Frames.** A big-endian `u32` with the length, then that many bytes of JSON: a [`ToIngress`]
//! from the daemon, a [`FromIngress`] from the ingress. The ingress speaks first, with
//! [`FromIngress::Hello`]. Both sides may ask at any time, and answers carry the `id` of what
//! they answer, in any order. An ingress talks to one daemon at a time, and the newest connection
//! wins: during an update the old daemon's may not be closed yet.
//!
//! **Order.** The certificates first, then the table that names them: a table is in use when
//! [`Answer::Loaded`] comes, whatever is missing.
//!
//! **Versions.** Either side can be the newer one, and so can the table on disk. A field is only
//! ever added, with `#[serde(default)]`; a reader ignores those it does not know. A message it
//! does not know reads as `Unknown` and is answered with [`Answer::Unknown`].
//!
//! Nothing here may be logged with `{:?}` but what has a `Debug` written for it: tables hold no
//! secret, certificates do.

use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::net::SocketAddr;
use std::path::PathBuf;

/// Owned by the ingress's user, `0700`: root and the ingress get in, nobody else.
pub const RUN_DIR: &str = "/run/nca-ingress";
/// The process that serves now.
pub const CONTROL_SOCKET: &str = "/run/nca-ingress/control.sock";
/// The last table and its certificates, so that the ingress starts without the daemon. Owned by
/// the ingress's user, `0700`.
pub const STATE_DIR: &str = "/var/lib/nca-ingress";

/// The longest frame either side reads. A table with 100,000 domains has about 30 MB.
pub const MAX_FRAME: usize = 256 << 20;
/// The certificates one [`Request::Certificates`] carries at most, so that 10,000 of them
/// (35 MB) do not hold up a wake call behind them.
pub const CERTIFICATES_A_FRAME: usize = 200;

/// A message from a newer version. What it held is not kept: it may be a key.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Other;

impl<'de> Deserialize<'de> for Other {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        serde::de::IgnoredAny::deserialize(d).map(|_| Other)
    }
}

impl Serialize for Other {
    fn serialize<S: serde::Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
        s.serialize_unit()
    }
}

// ───────────────────────────── the table ─────────────────────────────

/// Everything the ingress needs to serve, but the certificates. Always sent whole.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct Table {
    /// Chosen by the daemon: one more than the last it sent or found in [`Hello::table`].
    pub number: u64,
    /// In the order of preference between equally long paths of one domain.
    pub routes: Vec<Route>,
    /// What the HTTPS side needs to know of each domain that has an HTTPS route. A domain that is
    /// not in it gets no handshake.
    pub domains: BTreeMap<String, Domain>,
    /// The fingerprint of the cluster's account at the certificate authority (RFC 8555, section
    /// 8.1). With it the ingress answers `/.well-known/acme-challenge/<token>` on port 80, for any
    /// token, for each domain with [`Domain::automatic`]. `None`: such a request is an ordinary
    /// one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_fingerprint: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Route {
    /// What [`Call::Wake`] names.
    pub app: String,
    /// In small letters, without a port and a final dot.
    pub domain: String,
    /// As declared. `/` is everything; `/api` is `/api` and what is below it.
    pub path: String,
    /// Served on port 443, else on port 80. A domain that has only routes with `https` gets a
    /// redirect on port 80.
    pub https: bool,
    /// The ready pods to choose from. The daemon has already left out those it cannot reach
    /// (`machine::reach`), as long as another one stays.
    pub pods: Vec<SocketAddr>,
    /// What a request finds while `pods` is empty.
    #[serde(default)]
    pub when_empty: WhenEmpty,
    /// Unix milliseconds. From then on no request goes to a pod, with or without the daemon: the
    /// route is as with no pods and [`WhenEmpty::Stopped`]. Requests in progress go on. An app
    /// with `max_runtime` has it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub until: Option<u64>,
}

/// A daemon that is not sure says [`WhenEmpty::Ask`].
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WhenEmpty {
    /// Known not to wake: the request waits half a second for a pod, then `no ready upstream`.
    /// Works without the daemon.
    Wait,
    /// `app is stopped`, at once.
    Stopped,
    /// The ingress asks with [`Call::Wake`] and holds the request.
    #[default]
    #[serde(other)]
    Ask,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Domain {
    /// The certificate to serve: the daemon has chosen between an uploaded, an automatic and an
    /// internal one. While the ingress does not hold it, it goes on with the one it served for
    /// this domain before. `None`: there is none yet, and a handshake is refused.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub certificate: Option<CertificateId>,
    /// The cluster asks an authority for this domain's certificate, so the ingress answers its
    /// checks. True also while the domain has no certificate, and while it is served with an old
    /// one.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub automatic: bool,
    /// The token of a running check on port 443 (TLS-ALPN-01, RFC 8737). The ingress makes the
    /// certificate that proves it from this and [`Table::account_fingerprint`], and gives it only
    /// to a client that offers `acme-tls/1`. [`Answer::Loaded`] says it is ready.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tls_alpn_token: Option<String>,
}

/// Names the content: another chain or key has another ID, so a certificate is sent once.
pub type CertificateId = String;

/// A certificate with its opened key.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Certificate {
    pub id: CertificateId,
    /// PEM, leaf first, then intermediates.
    pub chain: String,
    /// Unencrypted PKCS#8 PEM.
    pub key: String,
}

impl std::fmt::Debug for Certificate {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Certificate")
            .field("id", &self.id)
            .finish_non_exhaustive()
    }
}

// ───────────────────────────── from the daemon ─────────────────────────────

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToIngress {
    /// Answered by [`FromIngress::Answer`] with the same `id`.
    Ask { id: u64, request: Request },
    /// Answers a [`FromIngress::Call`].
    Answer { id: u64, answer: CallAnswer },
    #[serde(untagged)]
    Unknown(Other),
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Request {
    /// Certificates the ingress does not hold ([`Hello::certificates`]). It keeps each until a
    /// table does not name it. [`Answer::Done`], or [`Answer::Loaded`] once one of them is what
    /// the table in use was missing.
    Certificates(Vec<Certificate>),
    /// Use this table from now on. [`Answer::Loaded`] when every new request does.
    Load(Table),
    /// Also the ports to serve: as many listening TCP sockets as there are entries come with this
    /// frame (`SCM_RIGHTS`), in this order. They replace those the ingress has, which it closes
    /// after it accepts from these. For the move from Caddy, where only root can open the ports.
    /// [`Answer::Done`] when it accepts.
    Listen(Vec<Port>),
    /// When each domain last had a request. [`Answer::Activity`].
    Activity,
    /// Hand the ports to the `nca` at this path, which may be older. [`Answer::Replaced`] when that
    /// one serves and this one only finishes; [`Answer::Failed`] when it did not come up, and then
    /// nothing has changed.
    Replace { binary: PathBuf },
    #[serde(untagged)]
    Unknown(Other),
}

/// How the connections of a listening socket begin.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Port {
    Http,
    Https,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Answer {
    Done,
    Loaded(Loaded),
    /// Every domain of the table, by name.
    Activity(BTreeMap<String, Activity>),
    Replaced {
        pid: u32,
        version: String,
    },
    /// What went wrong, for the log. Never holds a key.
    Failed(String),
    /// This ingress does not know the request.
    #[serde(untagged)]
    Unknown(Other),
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Loaded {
    pub number: u64,
    /// Certificates the table names and the ingress does not hold.
    #[serde(default)]
    pub missing: BTreeSet<CertificateId>,
    /// Certificates it holds and cannot use, with the reason (a key that is not the leaf's, a
    /// chain it cannot read). The check before the move from Caddy wants both empty.
    #[serde(default)]
    pub unusable: BTreeMap<CertificateId, String>,
}

/// One process's count: the daemon adds up `open` over all of them and takes the smallest
/// `idle_ms`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Activity {
    /// Requests in progress, held ones and WebSockets included. Above zero is active now.
    pub open: u64,
    /// Since the last request ended, or began if none has. A duration and not a time: the clock
    /// may have been set in between. `None`: none since this process, or the one it took over
    /// from, started.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub idle_ms: Option<u64>,
}

// ───────────────────────────── from the ingress ─────────────────────────────

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FromIngress {
    /// The first frame of every connection.
    Hello(Hello),
    Answer {
        id: u64,
        answer: Answer,
    },
    /// Answered by [`ToIngress::Answer`] with the same `id`.
    Call {
        id: u64,
        call: Call,
    },
    #[serde(untagged)]
    Unknown(Other),
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Hello {
    /// `nca`'s version.
    pub version: String,
    pub pid: u32,
    pub state: State,
    /// The table in use: from an earlier daemon, from the process before this one, or from disk.
    #[serde(default)]
    pub table: Option<u64>,
    /// The certificates it holds.
    #[serde(default)]
    pub certificates: BTreeSet<CertificateId>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum State {
    /// Runs, and has no port yet: it waits for [`Request::Listen`].
    Waiting,
    Serving,
    /// Has handed its ports over and finishes its requests. It takes tables, calls to wake and
    /// counts as before, and ends by itself.
    Finishing,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Call {
    /// A request waits for a pod of this app. One call for an app at a time, however many requests
    /// wait. The daemon answers when a controller has decided, not when the pod is ready: the
    /// ingress sees the pod in the next table.
    Wake { app: String },
    #[serde(untagged)]
    Unknown(Other),
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CallAnswer {
    /// `None`: no controller answered. The request goes on waiting, as after `Started`.
    Wake(Option<crate::types::WakeResult>),
    /// This daemon does not know the call.
    #[serde(untagged)]
    Unknown(Other),
}
