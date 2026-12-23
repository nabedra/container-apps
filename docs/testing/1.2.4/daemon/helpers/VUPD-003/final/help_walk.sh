# Runs on a cluster machine (stdin of `bash -s`): `nca --help` of every command and subcommand,
# the hidden `update-guard` and `daemon` too.
walk() {
    local out sub
    out=$(nca "$@" --help </dev/null 2>&1)
    printf '=== nca %s --help\n%s\n' "$*" "$out"
    for sub in $(printf '%s\n' "$out" | awk '/^Commands:/ {f = 1; next} /^[^ ]/ {f = 0} f && /^  [a-z]/ {print $1}'); do
        [ "$sub" = help ] || walk "$@" "$sub"
    done
}
walk
walk update-guard
walk daemon
