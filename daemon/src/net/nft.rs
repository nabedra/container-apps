//! The `nft` language without the `nft` program.
//!
//! `nft` is a thin shell around `libnftables`, which every machine with `nft` therefore has.
//! One thread of the daemon keeps that library and its kernel socket open. A text goes
//! through the same parser into the same single transaction, so it applies whole or not at
//! all, as with `nft -f`; a small one takes a fraction of a millisecond instead of 10 to
//! 25, most of which the kernel spends closing the socket of a program that changed rules.
//!
//! Where the library cannot be loaded (an `nft` built without it), the program runs instead.

use super::{COMMAND_TIMEOUT, STDERR_LIMIT, argv, netlink, run};
use crate::{Error, Result};
use std::ffi::{CStr, CString, c_char, c_int, c_uint, c_void};
use std::sync::{OnceLock, mpsc};
use tokio::sync::oneshot;

/// The name since nftables 0.9; Ubuntu 22.04 to 26.04 and Debian 12 and 13 have it.
const LIBRARY: &CStr = c"libnftables.so.1";
/// `NFT_CTX_OUTPUT_JSON`.
const JSON: c_uint = 1 << 4;

/// How a text is run.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Mode {
    Plain,
    /// `nft -j`: listings are JSON.
    Json,
    /// `nft --check`: the kernel validates it and commits nothing.
    Check,
}

struct Request {
    text: CString,
    mode: Mode,
    answer: oneshot::Sender<Result<String>>,
}

/// Runs `text`, one transaction, and returns what it lists.
pub(super) async fn nft(text: &str) -> Result<String> {
    submit(text, Mode::Plain).await
}

pub(super) async fn json(text: &str) -> Result<String> {
    submit(text, Mode::Json).await
}

pub(super) async fn check(text: &str) -> Result<()> {
    submit(text, Mode::Check).await.map(drop)
}

async fn submit(text: &str, mode: Mode) -> Result<String> {
    static THREAD: OnceLock<Option<mpsc::Sender<Request>>> = OnceLock::new();
    let Some(thread) = THREAD.get_or_init(start) else {
        let args = match mode {
            Mode::Plain => argv(&["-f", "-"]),
            Mode::Json => argv(&["-j", "-f", "-"]),
            Mode::Check => argv(&["--check", "-f", "-"]),
        };
        return run("nft", &args, Some(text.as_bytes())).await;
    };
    let (answer, answered) = oneshot::channel();
    let request = Request {
        text: CString::new(text).map_err(|_| Error::invalid("nft: a NUL byte in the text"))?,
        mode,
        answer,
    };
    let ended = || Error::internal("the nft thread ended");
    thread.send(request).map_err(|_| ended())?;
    tokio::time::timeout(COMMAND_TIMEOUT, answered)
        .await
        .map_err(|_| Error::unavailable("nft: timed out"))?
        .map_err(|_| ended())?
}

/// Starts the thread; `None` when the library cannot be used.
fn start() -> Option<mpsc::Sender<Request>> {
    let (requests, queue) = mpsc::channel::<Request>();
    let (ready, loaded) = mpsc::channel();
    let serve = move || {
        let library = Library::load();
        let _ = ready.send(library.as_ref().map(drop).map_err(Clone::clone));
        let Ok(library) = library else { return };
        for request in queue {
            // Whoever gave up on it no longer wants it: a kernel timeout in the text counts
            // from now, not from when it was asked for.
            if !request.answer.is_closed() {
                let _ = request
                    .answer
                    .send(library.run(&request.text, request.mode));
            }
        }
    };
    let spawned = std::thread::Builder::new()
        .name("nca-nft".into())
        .spawn(serve)
        .map_err(|e| e.to_string());
    match spawned.and_then(|_| loaded.recv().map_err(|e| e.to_string())?) {
        Ok(()) => Some(requests),
        Err(reason) => {
            tracing::warn!("firewall changes run the program nft, which is slower: {reason}");
            None
        }
    }
}

// The functions of `nftables/libnftables.h`, unchanged since 0.9.
type New = unsafe extern "C" fn(u32) -> *mut c_void;
type Buffer = unsafe extern "C" fn(*mut c_void) -> c_int;
type SetOutput = unsafe extern "C" fn(*mut c_void, c_uint);
type SetDryRun = unsafe extern "C" fn(*mut c_void, bool);
type Run = unsafe extern "C" fn(*mut c_void, *const c_char) -> c_int;
type Read = unsafe extern "C" fn(*mut c_void) -> *const c_char;

/// The library and its one context. Stays on the thread that loaded it.
struct Library {
    context: *mut c_void,
    set_output: SetOutput,
    set_dry_run: SetDryRun,
    run: Run,
    output: Read,
    error: Read,
}

impl Library {
    fn load() -> std::result::Result<Self, String> {
        // The library ends the process when it cannot open its socket: try that first.
        netlink::Socket::open(libc::NETLINK_NETFILTER).map_err(|e| e.message)?;
        // SAFETY: loads the system's library, whose initialisers have no requirements. It is
        // never unloaded, so its functions stay valid.
        let handle = unsafe { libc::dlopen(LIBRARY.as_ptr(), libc::RTLD_NOW | libc::RTLD_LOCAL) };
        if handle.is_null() {
            return Err(format!("cannot load {}", LIBRARY.to_string_lossy()));
        }
        let symbol = |name: &CStr| {
            // SAFETY: `handle` is an open library.
            let found = unsafe { libc::dlsym(handle, name.as_ptr()) };
            if found.is_null() {
                return Err(format!("no {} in libnftables", name.to_string_lossy()));
            }
            Ok(found)
        };
        // SAFETY: every function is given its own type.
        unsafe {
            use std::mem::transmute;
            type Symbol = *mut c_void;
            let new = transmute::<Symbol, New>(symbol(c"nft_ctx_new")?);
            let buffer_output = transmute::<Symbol, Buffer>(symbol(c"nft_ctx_buffer_output")?);
            let buffer_error = transmute::<Symbol, Buffer>(symbol(c"nft_ctx_buffer_error")?);
            let library = Self {
                set_output: transmute::<Symbol, SetOutput>(symbol(c"nft_ctx_output_set_flags")?),
                set_dry_run: transmute::<Symbol, SetDryRun>(symbol(c"nft_ctx_set_dry_run")?),
                run: transmute::<Symbol, Run>(symbol(c"nft_run_cmd_from_buffer")?),
                output: transmute::<Symbol, Read>(symbol(c"nft_ctx_get_output_buffer")?),
                error: transmute::<Symbol, Read>(symbol(c"nft_ctx_get_error_buffer")?),
                context: new(0),
            };
            if library.context.is_null()
                || buffer_output(library.context) != 0
                || buffer_error(library.context) != 0
            {
                return Err("libnftables gave no context".into());
            }
            Ok(library)
        }
    }

    fn run(&self, text: &CStr, mode: Mode) -> Result<String> {
        // SAFETY: the context is the library's own and only this thread uses it; both buffers
        // are NUL-terminated and copied before the next call changes them.
        let (code, output, error) = unsafe {
            (self.set_output)(self.context, if mode == Mode::Json { JSON } else { 0 });
            (self.set_dry_run)(self.context, mode == Mode::Check);
            let code = (self.run)(self.context, text.as_ptr());
            // Reading a buffer empties it, so both are read every time.
            let copy = |buffer: *const c_char| {
                if buffer.is_null() {
                    String::new()
                } else {
                    CStr::from_ptr(buffer).to_string_lossy().into_owned()
                }
            };
            (
                code,
                copy((self.output)(self.context)),
                copy((self.error)(self.context)),
            )
        };
        if code == 0 {
            return Ok(output);
        }
        let end = error.floor_char_boundary(STDERR_LIMIT);
        Err(Error::unavailable(format!("nft: {}", error[..end].trim())))
    }
}
