# VPOD-007 workload files and secret rotation

The 2026-12-12 local run used the three-controller and one-worker Docker fixture. The candidate was built from base commit `9b8f5b27d9ca80310ed6fdea6bd239395b627466` plus the 1.2.0 workspace changes. Its binary SHA-256 was `353aa9b9c14c9e7f221977aedb93f5b598e1e37ad2cafe1464a3a8c4cc418c03`. Workloads used BusyBox manifest `sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f` from the local registry.

The app and overlapping manual job attempts read both files as UID 65534. Each file matched its expected SHA-256 and appeared as a read-only bind backed by tmpfs, with mode 0444 and a root-owned 0700 staging directory. Writes failed. The old and new generations exposed their own literal and secret-version hashes during both held rollouts. A literal-only edit reached generation 2 in 14.874 s. Three equal writes kept generation 2 and its pod identity. One different secret version reached generation 3 in 16.822 s. The unrelated app kept its generation and container. The older job read its original secret after the rotation while the later job read the new version. Both finished successfully.

The original UTF-8 literal appeared in declaration history. Generated canaries had zero matches in previews, API reads and deployment records, Docker metadata, workload logs and the last 1,000 NCA journal entries per fixture machine. The scan detected a synthetic preview leak. Staging inventory found zero orphan paths. The old app and job snapshots were removed, and the cleanup predicate detected a retained live snapshot in its control case. After killing and restarting NCA on the worker with a live bind, the remaining app retained its file hashes. Removing that app cleared its staged paths in 1.843 s.

The direct API admitted two files totaling exactly 1 MiB with multibyte UTF-8 content. It rejected one extra byte, relative and traversal paths, file overlaps, volume overlap and the reserved path. The current generation and container survived all six invalid admin requests. At startup, the runtime surfaced the BusyBox `/lib64` symlink ancestor as an unsafe destination. It started zero invalid containers and left zero orphan staging paths.

```bash
export PYTHONPATH=sdk/python/src PYTHONDONTWRITEBYTECODE=1
helper=docs/testing/1.2.0/daemon/helpers/resource_management/workload_files.py
python3 "$helper" mounted
python3 "$helper" validation
```

- [Mount inspection, generations, attempts, scan counts and cleanup](assets/VPOD-007/rotation.jsonl)
- [Size boundaries, path rejection responses and runtime symlink check](assets/VPOD-007/destinations.jsonl)
