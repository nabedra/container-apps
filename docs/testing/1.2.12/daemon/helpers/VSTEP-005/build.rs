//! Takes the rule of 1.2.6, which is private in the daemon, out of the daemon's own source, so that
//! the control runs that text and no copy of it. `src/control.rs` has what it needs around it.

use std::{env, fs, path::Path};

const INGRESS: &str = "../../../../../../daemon/src/ingress";

/// The lines of one item, from its first to the brace that closes it.
fn item(source: &str, starts: &str) -> String {
    let lines: Vec<&str> = source.lines().collect();
    let first = lines
        .iter()
        .position(|line| line.trim_start().starts_with(starts))
        .unwrap_or_else(|| panic!("{starts:?} is not in the daemon's source any more"));
    if lines[first].ends_with(';') {
        return lines[first].to_string();
    }
    let indent = lines[first].len() - lines[first].trim_start().len();
    let close = format!("{}}}", " ".repeat(indent));
    let last = first + lines[first..].iter().position(|l| *l == close).unwrap();
    lines[first..=last].join("\n")
}

fn main() {
    let read = |name: &str| {
        let path = format!("{INGRESS}/{name}");
        println!("cargo::rerun-if-changed={path}");
        fs::read_to_string(&path).unwrap()
    };
    let (trial, rule) = (read("trial.rs"), read("rule.rs"));
    // `run.sh` reads these headings: what stands below one is in that file, letter by letter.
    let from = |name: &str, source: &str, items: &[&str]| -> String {
        let piece = |starts: &&str| format!("// from {name}\n{}\n", item(source, starts));
        items.iter().map(piece).collect()
    };
    let outside = [
        "const CAREFUL:",
        "const ENOUGH:",
        "const CHANCE:",
        "const NORMAL:",
        "const SLOT:",
        "fn lock<",
        "fn by_chance(",
    ];
    let methods = ["fn old(", "fn compared(", "fn counted("];
    let text = format!(
        "{}{}// around it\nimpl Trial {{\n{}// around it\n}}\n",
        from("trial.rs", &trial, &outside),
        from("rule.rs", &rule, &["pub(super) fn ln_factorial("]),
        from("trial.rs", &trial, &methods),
    );
    let out = env::var("OUT_DIR").unwrap();
    fs::write(Path::new(&out).join("rule_of_1_2_6.rs"), text).unwrap();
}
