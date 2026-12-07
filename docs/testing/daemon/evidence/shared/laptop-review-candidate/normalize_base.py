"""Normalize the source text in an extracted candidate base archive."""
from pathlib import Path
import sys

suffixes = {".rs", ".py", ".toml", ".lock", ".json", ".sql", ".sh", ".yml", ".yaml", ".md", ".txt", ""}
root = Path(sys.argv[1])
for path in root.rglob("*"):
    if path.is_file() and path.suffix in suffixes:
        original = path.read_bytes()
        normalized = original.replace(b"\r\n", b"\n")
        if normalized != original:
            path.write_bytes(normalized)
