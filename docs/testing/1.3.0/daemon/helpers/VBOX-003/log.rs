/// The daemon's own log goes to $RECORD_OUT/daemon.log, to explain a sleep or a wake that fails.
pub fn start() {
    if let Ok(dir) = std::env::var("RECORD_OUT") {
        let file = std::fs::File::create(std::path::Path::new(&dir).join("daemon.log")).unwrap();
        tracing_subscriber::fmt()
            .with_ansi(false)
            .with_writer(std::sync::Mutex::new(file))
            .init();
    }
}
