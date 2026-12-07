# PYCMP-005

## Code and performance review

- Verdict: PASS
- Source: `sdk/python/pyproject.toml and transport.py#Transport.__init__`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Python 3.10 pip rejected the artifact. Ubuntu Python 3.11–3.14 live fleet passed; the 3.13 and 3.14 live driver checks strict flags. f69d662 positive chain verification, no-AKI certificate issuance and exact negative verification passed on hosted macOS and Windows 3.14. [Four live jobs](https://github.com/nabedra/container-apps/actions/runs/47720770054), [hosted cross-platform trust](https://github.com/nabedra/container-apps/actions/runs/47722653977). The WSL wheel passed all 16 selected T8 cases on CPython 3.11–3.14. The ordinary live connections showed VERIFY_X509_STRICT on 3.13 and 3.14 and pip 3.10.22 rejected the wheel. [Environment matrix](../laptop-2026-12-07/README.md), [3.13 strict flag](../laptop-2026-12-07/strict-live-3.13.jsonl), [3.14 strict flag](../laptop-2026-12-07/strict-live-3.14.jsonl), [pip rejection](../laptop-2026-12-07/python3.10-install.txt). On December 7, all 17 installed-wheel T8 tests passed on WSL CPython 3.11.18, 3.12.16, 3.13.18 and 3.14.4. The live 3.13 and 3.14 TLS contexts enabled VERIFY_X509_STRICT, 3.10 pip rejected the artifact, and a 3.13 local CA-signed leaf with no AKI was rejected. [Environment matrix](../laptop-2026-12-07/README.md), [strict-mode witness](../laptop-2026-12-07/python3.13-strict-leaf.txt).
- Outstanding: none
- Performance: No separate performance obligation.
