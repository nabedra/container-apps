# Edge case repair rounds

| Defect | Round | Change | Outcome |
|---|---:|---|---|
| EDGE-008 Zero page limits were silently accepted | 1 | Reject malformed or zero limits and cap large positive integers in the shared parser. | Fixed and original-handler steps both behaved as expected. Cross-list and cross-cluster continuation provenance remains open. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47718284815) |
| EDGE-025 Zero-use and zero-duration tokens could be issued | 1 | Validate the count and TTL before generating a credential. Use checked duration arithmetic. | Three-voter API checks and the original-handler control behaved as expected. The one-machine CLI observation remains open. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47718284815) |

Both changes are in commit `913d742`.
