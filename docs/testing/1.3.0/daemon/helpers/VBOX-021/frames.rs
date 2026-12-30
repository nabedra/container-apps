//! A disposable peer for the real host reader. Run in a private mount namespace.
use nabedra_container_apps::sandbox;
use std::alloc::{GlobalAlloc, Layout, System};
use std::io::{ErrorKind, Read, Write};
use std::os::unix::net::UnixListener;
use std::path::Path;
use std::process::Command;
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};

struct Counter;
static MAX: AtomicUsize = AtomicUsize::new(0);

#[global_allocator]
static ALLOC: Counter = Counter;

// SAFETY: forward unchanged layouts and pointers to System. The observation
// uses only a preallocated atomic, including during allocation itself.
unsafe impl GlobalAlloc for Counter {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        MAX.fetch_max(layout.size(), Relaxed);
        unsafe { System.alloc(layout) }
    }
    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        unsafe { System.dealloc(ptr, layout) }
    }
}

#[tokio::main(flavor = "current_thread")]
async fn main() {
    // Refuse to bind in the controller's mount namespace.
    let mut args = std::env::args().skip(1);
    let parent = args.next().unwrap();
    assert_ne!(
        std::fs::read_link("/proc/self/ns/mnt").unwrap(),
        Path::new(&parent)
    );
    let id = args.next().unwrap();
    let vm = sandbox::inspect(Path::new("ready/data"), &id, 1)
        .await
        .unwrap()
        .unwrap();
    let mut listener = UnixListener::bind("disposable.sock").unwrap();
    let target = format!("/run/nca-{id}-1/guest.sock");
    assert!(
        Command::new("mount")
            .args(["--bind", "disposable.sock", &target])
            .status()
            .unwrap()
            .success()
    );
    let unknown = br#"{"v":1,"op":"unknown"}"#;
    let mut passed = true;
    for (case, len, data, kind, expected) in [
        ("truncated", 8u32, &b"{}"[..], ErrorKind::UnexpectedEof, ""),
        (
            "oversized",
            65537,
            &b""[..],
            ErrorKind::InvalidData,
            "invalid guest frame length",
        ),
        (
            "unknown",
            unknown.len() as u32,
            &unknown[..],
            ErrorKind::InvalidData,
            "invalid guest reply",
        ),
    ] {
        let peer = std::thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            let mut hello = [0; 13];
            socket.read_exact(&mut hello).unwrap();
            assert_eq!(&hello, b"CONNECT 7401\n");
            socket.write_all(b"OK 42\n").unwrap();
            let mut header = [0; 4];
            socket.read_exact(&mut header).unwrap();
            let n = u32::from_be_bytes(header) as usize;
            let mut request = [0; 128];
            socket.read_exact(&mut request[..n]).unwrap();
            let body: serde_json::Value = serde_json::from_slice(&request[..n]).unwrap();
            assert_eq!(body["op"], "activity");
            MAX.store(0, Relaxed);
            socket.write_all(&len.to_be_bytes()).unwrap();
            socket.write_all(data).unwrap();
            listener
        });
        let result = vm.activity().await;
        let largest = MAX.load(Relaxed);
        let rejected = result
            .as_ref()
            .is_err_and(|e| e.kind() == kind && (expected.is_empty() || e.to_string() == expected));
        println!(
            "{case} declared={len} sent={} rejected={rejected} max_alloc={largest}",
            data.len()
        );
        passed &= rejected && largest <= 65536;
        listener = peer.join().unwrap();
    }
    assert!(passed);
}
