//! Owner: M0 (shared; changes go through the integrator). Plan: Contracts, "Errors".
//!
//! One error type for the whole crate. It crosses the Raft log (an `apply` that rejects a
//! command returns it deterministically), the admin API and the peer API, so it serialises.
//! JSON on the wire: `{"error": {"code", "message", "request_id"}}`.

use serde::{Deserialize, Serialize};
use std::fmt;

/// The plan's error codes. Each maps to one SDK exception; `Gone` exists only on the peer API.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorCode {
    Unauthenticated,
    Forbidden,
    NotFound,
    Conflict,
    Invalid,
    Unavailable,
    UnknownOutcome,
    /// Peer API only: the calling machine was removed (rule "Boot fencing").
    Gone,
    /// (1.1.0) A `/v1` path, an `X-NCA-API-Version` other than 2, or a peer whose daemon
    /// version is not identical (v2.md §2, §16).
    IncompatibleApi,
    /// (1.1.0) An event cursor older than the retained log (v2.md §13.1).
    CursorExpired,
}

impl ErrorCode {
    pub fn as_str(self) -> &'static str {
        match self {
            ErrorCode::Unauthenticated => "unauthenticated",
            ErrorCode::Forbidden => "forbidden",
            ErrorCode::NotFound => "not_found",
            ErrorCode::Conflict => "conflict",
            ErrorCode::Invalid => "invalid",
            ErrorCode::Unavailable => "unavailable",
            ErrorCode::UnknownOutcome => "unknown_outcome",
            ErrorCode::Gone => "gone",
            ErrorCode::IncompatibleApi => "incompatible_api",
            ErrorCode::CursorExpired => "cursor_expired",
        }
    }

    /// HTTP status used by the admin and peer APIs.
    pub fn http_status(self) -> u16 {
        match self {
            ErrorCode::Unauthenticated => 401,
            ErrorCode::Forbidden => 403,
            ErrorCode::NotFound => 404,
            ErrorCode::Conflict => 409,
            ErrorCode::Invalid => 400,
            ErrorCode::Unavailable => 503,
            ErrorCode::UnknownOutcome => 504,
            ErrorCode::Gone => 410,
            ErrorCode::IncompatibleApi => 410,
            ErrorCode::CursorExpired => 410,
        }
    }
}

/// The crate's error. `message` is for humans and never contains secret values.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Error {
    pub code: ErrorCode,
    pub message: String,
    /// (1.1.0) The request-body field an `invalid` declaration error is about, in the path
    /// syntax of v2.md §5 (`apps[1].pod_spec.env["X"]`). Absent from the encoding when unset,
    /// so errors committed in the Raft log by 1.0.0 decode unchanged.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    /// (1.2.1) Structured facts about the error, such as the routes a refused certificate
    /// removal names (`{"routes": [...]}`). Absent from the encoding when unset.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub details: Option<serde_json::Value>,
}

pub type Result<T, E = Error> = std::result::Result<T, E>;

impl Error {
    pub fn new(code: ErrorCode, message: impl Into<String>) -> Self {
        Error {
            code,
            message: message.into(),
            path: None,
            details: None,
        }
    }
    /// `invalid` about one field: the message is `"<path>: <reason>"` (v2.md §5).
    pub fn invalid_at(path: impl Into<String>, reason: impl fmt::Display) -> Self {
        let path = path.into();
        Error {
            code: ErrorCode::Invalid,
            message: format!("{path}: {reason}"),
            path: Some(path),
            details: None,
        }
    }
    /// The same error naming `path` (kept as is when the message already starts with it).
    pub fn with_path(mut self, path: impl Into<String>) -> Self {
        self.path = Some(path.into());
        self
    }
    /// (1.2.1) The same error carrying `details` in its wire body.
    pub fn with_details(mut self, details: serde_json::Value) -> Self {
        self.details = Some(details);
        self
    }
    pub fn incompatible_api(m: impl Into<String>) -> Self {
        Self::new(ErrorCode::IncompatibleApi, m)
    }
    pub fn cursor_expired(m: impl Into<String>) -> Self {
        Self::new(ErrorCode::CursorExpired, m)
    }
    pub fn unauthenticated(m: impl Into<String>) -> Self {
        Self::new(ErrorCode::Unauthenticated, m)
    }
    pub fn forbidden(m: impl Into<String>) -> Self {
        Self::new(ErrorCode::Forbidden, m)
    }
    pub fn not_found(m: impl Into<String>) -> Self {
        Self::new(ErrorCode::NotFound, m)
    }
    pub fn conflict(m: impl Into<String>) -> Self {
        Self::new(ErrorCode::Conflict, m)
    }
    pub fn invalid(m: impl Into<String>) -> Self {
        Self::new(ErrorCode::Invalid, m)
    }
    pub fn unavailable(m: impl Into<String>) -> Self {
        Self::new(ErrorCode::Unavailable, m)
    }
    pub fn unknown_outcome(m: impl Into<String>) -> Self {
        Self::new(ErrorCode::UnknownOutcome, m)
    }
    pub fn gone(m: impl Into<String>) -> Self {
        Self::new(ErrorCode::Gone, m)
    }
    /// Local faults (I/O, SQLite, Docker) surface as `unavailable`: the caller may retry.
    pub fn internal(m: impl fmt::Display) -> Self {
        Self::new(ErrorCode::Unavailable, m.to_string())
    }

    /// The wire body, with the request id the API assigned.
    pub fn body(&self, request_id: &str) -> ErrorBody {
        ErrorBody {
            error: ErrorDetail {
                code: self.code,
                message: self.message.clone(),
                path: self.path.clone(),
                details: self.details.clone(),
                request_id: request_id.to_string(),
            },
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code.as_str(), self.message)
    }
}

impl std::error::Error for Error {}

/// `{"error": {"code", "message", "path"?, "request_id"}}`
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ErrorBody {
    pub error: ErrorDetail,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ErrorDetail {
    pub code: ErrorCode,
    pub message: String,
    /// v2.md §5: set for declaration errors.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    /// (1.2.1) See [`Error::details`].
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub details: Option<serde_json::Value>,
    pub request_id: String,
}

impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        Error::internal(e)
    }
}

impl From<rusqlite::Error> for Error {
    fn from(e: rusqlite::Error) -> Self {
        Error::internal(format!("sqlite: {e}"))
    }
}

impl From<serde_json::Error> for Error {
    fn from(e: serde_json::Error) -> Self {
        Error::invalid(format!("json: {e}"))
    }
}

impl From<hyper::Error> for Error {
    fn from(e: hyper::Error) -> Self {
        Error::internal(format!("http: {e}"))
    }
}
