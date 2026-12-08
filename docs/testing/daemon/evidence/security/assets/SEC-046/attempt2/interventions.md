# Fixture interventions and limits

The probe was initially copied into the machine container's `/tmp` using Docker
archive copy. Because `/tmp` is a tmpfs, the inner Docker bind mount instead
created a directory and the probe failed before making an RPC. During the same
campaign, the unchanged probe was written to each machine's tmpfs through
`docker exec` stdin. The four initial pod and job grant/denial observations were
then recorded at elapsed 90–96 seconds.

After the app selector was changed, the existing pod remained assigned to m4.
A normal machine drain was issued on m4, followed by scaling `a4/pod` to zero;
the old pod container stopped. Scaling back to one was issued close to the
exercise's reassignment deadline, which expired before a replacement receipt
was observed. This campaign does not establish rotation, reassignment, restart
or the alternate-worker positive control.
