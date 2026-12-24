import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared-older"))
import lines  # noqa: E402

out = Path(sys.argv[1])
try:
    log = (out / "run.log").read_text(errors="replace")
    size = {k: int(v) for k, v in (row.split(",") for row in (out / "bytes.csv").read_text().split()[1:])}
except (OSError, ValueError) as error:
    lines.line("NOT OBSERVED", "PERF-001", f"no run.log or bytes.csv ({error.__class__.__name__})")
    lines.end()


def under(sentence, part, whole, factor):
    ratio = part / whole if whole else 0
    lines.check(None if not part or not whole else ratio <= factor, sentence,
                f"{part} bytes, {ratio:.3f} of {whole}" if factor < 1 else f"{part} bytes, limit {whole}")


under("binary at most 40,000,000 bytes", size["nca_binary"], 40_000_000, 1)
ran = re.search(r"^setup: A exit (\S+), B exit (\S+), status exit (\S+)", log, re.M)
lines.check(None if not ran else ran[1] == "0" and ran[3] == "0",
            "nothing besides nca and Docker: nca setup succeeds on the host without wireguard-tools, apt and snap "
            "stubbed, and nca cluster status answers",
            ran[0] if ran else "the script did not reach nca setup")
under("binary at most 0.5 times the k3s binary", size["nca_binary"], size["k3s_binary"], 0.5)
under("binary at most 0.5 times the Nomad binary", size["nca_binary"], size["nomad_binary"], 0.5)
# Disk counts only for a cluster that came up.
up = bool(ran) and ran[3] == "0"
for name, key in (("once its node is Ready", "k3s_disk_node_ready"), ("with kube-system up", "k3s_disk_kube_system_up")):
    under(f"disk added at most 0.5 times k3s {name}", size["nca_disk_total"] if up else 0, size[key], 0.5)
system = re.search(r"^(Ubuntu [^;\n]*)", log, re.M)
print(f"INFO the row names a GitHub-hosted ubuntu-24.04 runner; measured on {system[1] if system else '?'} on AWS")
lines.end()
