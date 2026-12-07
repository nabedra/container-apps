//! Read-only looks at a node's SQLite files, for what the admin API does not expose: the
//! byte-for-byte comparison of voters' `state.db` (T1, `apply` is deterministic), the
//! `cron_occurrence` and `job_run` tables (T6, schema from the plan's Contracts) and the
//! plaintext scan of every database file (T7).

use rusqlite::{Connection, OpenFlags, types::ValueRef};
use std::collections::BTreeMap;
use std::path::Path;

pub fn open(path: &Path) -> rusqlite::Result<Connection> {
    let c = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    c.busy_timeout(std::time::Duration::from_secs(2))?;
    Ok(c)
}

fn render(v: ValueRef<'_>) -> String {
    match v {
        ValueRef::Null => "NULL".into(),
        ValueRef::Integer(i) => i.to_string(),
        ValueRef::Real(f) => f.to_string(),
        ValueRef::Text(t) => format!("'{}'", String::from_utf8_lossy(t)),
        ValueRef::Blob(b) => format!("x'{}'", hex::encode(b)),
    }
}

/// `applied.log_idx`.
pub fn applied(path: &Path) -> Option<i64> {
    let c = open(path).ok()?;
    c.query_row("SELECT log_idx FROM applied WHERE id = 1", [], |r| r.get(0))
        .ok()
}

/// Every row of every table, rendered and sorted, per table.
pub fn dump(path: &Path) -> rusqlite::Result<BTreeMap<String, Vec<String>>> {
    let c = open(path)?;
    let mut tables = Vec::new();
    {
        let mut st = c.prepare(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'",
        )?;
        let rows = st.query_map([], |r| r.get::<_, String>(0))?;
        for t in rows {
            tables.push(t?);
        }
    }
    let mut out = BTreeMap::new();
    for t in tables {
        let mut st = c.prepare(&format!("SELECT * FROM \"{t}\""))?;
        let n = st.column_count();
        let mut rows = st.query([])?;
        let mut lines = Vec::new();
        while let Some(r) = rows.next()? {
            let mut cols = Vec::with_capacity(n);
            for i in 0..n {
                cols.push(render(r.get_ref(i)?));
            }
            lines.push(cols.join("|"));
        }
        lines.sort();
        out.insert(t, lines);
    }
    Ok(out)
}

/// Rows of one query, rendered.
pub fn rows(path: &Path, sql: &str) -> rusqlite::Result<Vec<Vec<String>>> {
    let c = open(path)?;
    rows_on(&c, sql)
}

pub fn rows_on(c: &Connection, sql: &str) -> rusqlite::Result<Vec<Vec<String>>> {
    let mut st = c.prepare(sql)?;
    let n = st.column_count();
    let mut rows = st.query([])?;
    let mut out = Vec::new();
    while let Some(r) = rows.next()? {
        let mut cols = Vec::with_capacity(n);
        for i in 0..n {
            cols.push(render(r.get_ref(i)?));
        }
        out.push(cols);
    }
    Ok(out)
}

/// True if `needle` occurs in any file under `dir` (databases, WAL, logs, backups).
pub fn files_containing(dir: &Path, needle: &[u8]) -> Vec<std::path::PathBuf> {
    let mut hits = Vec::new();
    let mut stack = vec![dir.to_path_buf()];
    while let Some(d) = stack.pop() {
        let Ok(rd) = std::fs::read_dir(&d) else {
            continue;
        };
        for e in rd.flatten() {
            let p = e.path();
            if p.is_dir() {
                stack.push(p);
            } else if let Ok(bytes) = std::fs::read(&p) {
                if bytes.windows(needle.len()).any(|w| w == needle) {
                    hits.push(p);
                }
            }
        }
    }
    hits
}
