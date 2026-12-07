# Correctness repair rounds

| Defect | Round | Change | Outcome |
|---|---:|---|---|
| COR-106 Event walks stopped after a sparse scan or advertised a false final continuation | 1 | Read one matching event ahead, preserve the scanned frontier when unread rows remain, and detect exhaustion in the same SQLite snapshot as the page. | Commit `60b4347` adds routed three-voter dense and sparse acceptance and an early-end control. Public cursor provenance remains a separate defect shared with EDGE-008 and COR-021. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47725034778) |
| COR-021 and EDGE-008 List tokens accepted a foreign scope, and instance lists ignored page limits | 1 | Authenticate patched endpoint cursors with HMAC. Keep stable internal keys, separate local and cluster scopes, and rotate the epoch on restore. Page instances by ordinal and generation and filter machines before pagination. | Commit `6831e4b` adds signed ingress, restore and wrong-scope acceptance, with an unbound-scope negative control. Older direct endpoints keep legacy behavior. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47729432029) |
