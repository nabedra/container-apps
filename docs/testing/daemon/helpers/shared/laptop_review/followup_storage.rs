//! Directed storage-fault injection on disposable local stores for COO-009.
use nabedra_container_apps::{state::StateStore, types::{Command, Entry}};
use rusqlite::Connection;
use std::{env, fs, path::{Path, PathBuf}};

fn event(name: String) -> Command {
    Command::AppendEvent { event_type: name, data: Default::default() }
}

fn entry(at: i64, command: Command) -> Entry {
    Entry { at, command, idempotency: None }
}

fn events(path: &Path) -> Vec<(i64, String, i64, String)> {
    let c = Connection::open(path).unwrap();
    c.prepare("SELECT seq,type,ts,data FROM event ORDER BY seq").unwrap()
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)))
        .unwrap().map(Result::unwrap).collect()
}

fn dump(path: &Path) -> Vec<u8> {
    let data = std::process::Command::new("python3").args([
        "-c", "import sqlite3,sys; print('\\n'.join(sorted(sqlite3.connect(sys.argv[1]).iterdump())))",
    ]).arg(path).output().unwrap();
    assert!(data.status.success());
    data.stdout
}

fn inject(path: &Path, index: usize, deferred: bool) {
    let db = Connection::open(path).unwrap();
    let name = format!("fixture.command-{index}");
    let trigger = if deferred {
        db.execute_batch("CREATE TABLE fixture_parent (id INTEGER PRIMARY KEY);
            CREATE TABLE fixture_child (id INTEGER REFERENCES fixture_parent(id) DEFERRABLE INITIALLY DEFERRED);").unwrap();
        format!("CREATE TRIGGER fixture_fail AFTER INSERT ON event WHEN NEW.type='{name}'
            BEGIN INSERT INTO fixture_child VALUES (42); END;")
    } else {
        format!("CREATE TRIGGER fixture_fail BEFORE INSERT ON event WHEN NEW.type='{name}'
            BEGIN SELECT RAISE(ABORT,'fixture write fault'); END;")
    };
    db.execute_batch(&trigger).unwrap();
}

fn main() {
    let root = PathBuf::from(env::args_os().nth(1).expect("isolated new fixture directory"));
    for deferred in [false, true] {
        for fault in [1, 32, 64] {
            for seed in 0..50 {
                let fixture = root.join(format!("{deferred}-{fault}-{seed}"));
                fs::create_dir(&fixture).unwrap();
                let paths: Vec<_> = (0..3).map(|node| fixture.join(format!("node-{node}.db"))).collect();
                let mut stores: Vec<_> = paths.iter().map(|path| StateStore::open(path).unwrap()).collect();
                let at = 1_767_225_600_000 + seed;
                let setup = [(1, entry(at, event("fixture.setup".into())))];
                let batch = Command::Batch { commands: (1..=64).map(|i| event(format!("fixture.command-{i}"))).collect() };
                let entries = [(2, entry(at + 1, batch)), (3, entry(at + 2, event("fixture.tail".into())))];
                for store in &stores { store.apply_entries(&setup).unwrap(); }
                inject(&paths[0], fault, deferred);
                let before = dump(&paths[0]);
                let start = std::time::Instant::now();
                let error = stores[0].apply_entries(&entries).unwrap_err();
                assert_eq!(error.code, nabedra_container_apps::ErrorCode::Unavailable);
                assert_eq!(stores[0].reader().applied(), 1);
                assert_eq!(dump(&paths[0]), before);
                let rollback_ms = start.elapsed().as_secs_f64() * 1000.0;
                drop(stores.remove(0));
                let connection = Connection::open(&paths[0]).unwrap();
                connection.execute_batch("DROP TRIGGER fixture_fail; DROP TABLE IF EXISTS fixture_child; DROP TABLE IF EXISTS fixture_parent;").unwrap();
                drop(connection);
                stores.insert(0, StateStore::open(&paths[0]).unwrap());
                for store in &stores {
                    store.apply_entries(&entries).unwrap();
                    store.apply_entries(&entries).unwrap();
                    assert_eq!(store.reader().applied(), 3);
                }
                let view = events(&paths[0]);
                assert_eq!(view.len(), 66);
                assert!(paths.iter().skip(1).all(|path| dump(path) == dump(&paths[0])));
                println!("seed={seed} k={fault} deferred_commit={deferred} rollback_position=1 replay_position=3 event_rows=66 fault_and_dump_check_ms={rollback_ms:.3}");
                drop(stores);
                fs::remove_dir_all(fixture).unwrap();
            }
        }
    }
}
