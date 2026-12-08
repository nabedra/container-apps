# Attempt 2 limitation

The source cluster had three voters, the worker was retired, the authority
epoch advanced from 11 to 12, and the checkpoint backup's key table contained
only `cluster_id` and `data_key`. The intermediate restore created a fresh
root and an authority at epoch 19. Missing, incorrect, and stale authority pins
were refused while the final target remained uninitialized.

The final restore, a restored vault-backed workload, and current overlay
delivery were reached before the first old-root TLS helper failed. The helper
did not retain a sanitized error type, so the old-credential phase is
inconclusive. No rejection is inferred from that helper failure.
