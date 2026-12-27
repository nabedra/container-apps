# 1.2.11 scaling

My app adds pods when requests pile up, even if it uses little CPU.

This replaces the reservation denominator and exact equality in COR-301. The old example says
“70.0 % no change”. The owner wants “1.40 vCPU → Start a second pod” for a 2 vCPU maximum.
Use the maximum and cross the threshold at equality for CPU and memory. Zero usage contributes zero.
Request targets describe how many simultaneous requests one pod handles, so an exact fit suffices.
COR-302 and COR-303 still govern custom totals and missing data. Retain VZERO-001–003 sleep and wake.
Private TCP connections are not HTTP request counts. The new requests rule covers HTTP routes.
Earlier verdicts describe their original versions. All checks use the local laptop, without AWS.
