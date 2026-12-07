# Resource management repair rounds

## RES-003 fresh capacity registration

Round 1 replaced the hardcoded zero capacity with a measurement of the daemon data filesystem. Registration keeps safe zero if the filesystem measurement fails and subtracts a 10% reservation rounded up to whole bytes. The hosted positive test passed and the no-reservation mutant failed at the exact assertion. The outer job failed in its matcher because ripgrep was not installed. Use the runner's GNU grep for the same regular expression. Existing committed records with a zero disk capacity still need reenrollment to register a value. [Repair and observed control at ea97add](https://github.com/nabedra/container-apps/actions/runs/47726407293/job/146325598106)
