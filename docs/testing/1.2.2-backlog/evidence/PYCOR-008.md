# PYCOR-008: to_dict writes the canonical wire form

Python SDK 1.2.2 (admin API v3), `sdk/python/src` at parent commit `7c03131a4ea718e130aa592703e7f709b24ae5eb` of branch `bl/PYCOR-008` (the helpers and this note sit on top of it; no product file changed). Package tree sha256 (relative names and bytes of all `*.py` of `nabedra_container_apps`) `179808de8d7f53f39511820af2a11cc0c253199672596d842a0525f6b264be96`. Python 3.14.4, OpenSSL 3.5.5, WSL Ubuntu, `uptime` load 1.76 at the start. Reading table applied: `PodSpec.cpu`/`memory` are `reserved_cpu`/`reserved_memory` (`max_cpu`, `max_memory` unchanged), `Handler.timeout` and `Cron.timeout` are `Job.timeout`, `PodSpec.image` is the flat `image` of `App` and `Job`, `Price` and `PriceSheet` are unchanged. Wire form: `docs/api/v3.md` "Declarations" (integer milliseconds, bytes, CPU in cores) and v2.md section 7.

## How it was run

`bash docs/testing/1.2.2-backlog/helpers/PYCOR-008/run.sh` runs `helpers/PYCOR-008/check.py` on the SDK of this clone and then on three patched copies. Logs and tables are in `evidence/assets/PYCOR-008/` (`run.log`, `table.tsv`, `body.json`, `control/*.log`). The check was run once on its own while writing it (`/tmp`, same result), and `run.sh` was run twice: the first time the exit code of the three controls was printed from the wrong pipe stage (script defect, 0 instead of 1, fixed); the evidence is from the second `run.sh`. The scripted endpoint is `helpers/shared/endpoint.py`.

## The 70 values

`check.py` holds a table written from the record, not from the SDK code: for each value the spelling given and the wire value demanded. 30 image references, 14 durations, 10 sizes, 6 CPU values, 4 schedules, 6 price decimals (`table.tsv` lists given, demanded, `to_dict()` value, value in the body sent, read-back spelling).

- Image references (30): `nginx`, `nginx:1.27`, `library/nginx`, `acme/api`, `docker.io/library/nginx:latest`, `ghcr.io/acme/web:3`, `registry.example.com:5000/acme/web`, `reg:5000/a/b:v1@sha256:...`, `localhost/app`, `localhost:5000/app:dev`, `10.0.0.5:5000/team/app:v2`, a five segment path, digest only (`nginx@sha256:...`, `acme/api@sha256:...`), tag and digest, an upper-case host (`Registry.Example.COM/...`), `index.docker.io/...`, an ECR host, `a/b`, and others. 24 on `App.image`, 6 on `Job.image`.
- Durations (14): `Job.timeout` `250ms`, `30s`, `300s`, `2d`, numeric seconds `45` and `1.5`; `Autoscale` `scale_up_cooldown` `250ms`, `45s`, `scale_down_cooldown` `5m`, `36h`; `Metric.custom(max_age=)` `1500ms`, `90s`, `2h`, `1d`.
- Sizes (10): `reserved_memory` `512Mi`, `0.5Gi`, `1G`, `8Gi`; `max_memory` `1.5Gi`, `16Gi`, integer 3221225472; `Volume.size` `50Gi`, `100G`, `2Ti`.
- CPU (6): `reserved_cpu` 0.25, 2, 0.001; `max_cpu` 0.5, 4, 1.5.
- Schedules (4): `0 3 * * *`, `5m`, `0   3 * * *` (three spaces), `300s`.
- Decimals (6): `0.012`, `0.0016`, `0`, `0.040`, `0.0050`, `0.10` in two `Price` rules of one `PriceSheet`.

## Observations (SDK of this clone, exit 0)

1. In process, `to_dict()` of 54 resources (24 + 6 apps and jobs for the images, 6 jobs for timeouts, 4 + 1 apps for autoscale, 4 for memory, 1 for volumes, 3 for CPU, 4 jobs for schedules, 1 price sheet): 70 of 70 values exact. Every duration is an `int` of milliseconds (`300s` is 300000, `2d` 172800000, numeric `45` is 45000 and `1.5` is 1500), every size an `int` of bytes (`512Mi` 536870912, `0.5Gi` 536870912, `1G` 1000000000, `1.5Gi` 1610612736, `2Ti` 2199023255552), every CPU the same number of cores (0.25, 2, 0.001, 0.5, 4, 1.5; none equal to the cores times 1000; 2 and 4 are written as `2.0` and `4.0`), every image reference, schedule and decimal a `str` equal to the input (`nginx` stays `nginx`, `0 3 * * *` with three spaces keeps them, `300s` stays `300s`, `0.040` stays `0.040`, `0.10` stays `0.10`).
2. Round trip: `from_dict(x.to_dict()) == x` for 54 of 54 resources, also through a JSON text, and `to_dict()` of the result equals the first. `300s` reads back as `5m` and `0.5Gi` as `512Mi` (both asserted from the record). Other read-backs, recorded only: `1G` as `1000000000`, `100G` as `97656250Ki`, `1.5Gi` as `1536Mi`, numeric `45` as `45s`, `1.5` as `1500ms`.
3. Scripted HTTPS endpoint: one `cluster.deploy` of the 54 resources, one `POST /v3/deploy` of 19668 bytes with keys `resources`, `refresh_images`, `dry_run`, `adopt`. Parsed from the logged bytes, 70 of 70 values exact with the same types, and the spec of each of the 54 resources in the body equals `json.loads(json.dumps(x.to_dict()))` (kinds `app`, `job`, `prices`). No value was in another unit.

## Negative control

Each copy is `cp -rL sdk/python/src` with one line of `specs.py` patched (the diff is at the top of each `control/*.log`); the same `check.py` ran on it and exited 1:

- CPU as millicores (`_Workload.to_dict`: `round(self.reserved_cpu * 1000)` and likewise `max_cpu`): 6 of 70 values wrong in `to_dict()` and in the body, 65 failing lines. `FAIL B C01: reserved_cpu given 0.25: the body has 250 (int), the record demands 0.25`; also `C02` 2000, `C03` 1.
- Memory as text (`"reserved_memory": self.reserved_memory`): 4 values wrong in both, 8 failing lines. `FAIL B S01: reserved_memory given '512Mi': the body has '512Mi' (str), the record demands 536870912`.
- Image re-spelled (`_normalize_image(self.image)`): 16 of 30 image values wrong in both and the round trip broke, 32 failing lines. `FAIL B I01: App.image given 'nginx': the body has 'docker.io/library/nginx:latest' (str), the record demands 'nginx'`.

The real package gave `PASS: 0 failures (A 0, B 0)`. The controls prove the body check by itself: phase B compares against the table, not against `to_dict()`.

## Not observed, and limits

- The daemon was not run: "the daemon's job" (normalising registry host, `docker.io/library/`, `:latest`, cron whitespace, trailing zeros) is a statement about the daemon and was not observed. The check shows only that the SDK does not do it.
- `Handler.timeout` has no 1.2.2 counterpart (handlers are `Job(on=[...])`, whose `timeout` was checked); the other spellings of the record (`1.5Gi` etc.) were checked on the fields named, not on every class that takes a `Duration` or `Size`. `stop_timeout` and `max_runtime` (1.2 fields the record does not list) were not part of the 70.
- `PrivateImage.ref` and `aws.IAM` were not in the table.
- No specification and record disagreement on a spelling was found. v2.md section 8 says the daemon's normalized form has CPU "as integer millicores"; that is the daemon's internal form, not `to_dict()`, and v3.md says CPU is in cores, as the record does.
- v2.md section 7 says `to_dict()` emits every field with `null` for `None`. `Job.to_dict()` omits `timezone` (interval or manual), `on` (no events), `retries` (event jobs) and `overlap` (no schedule) when they do not apply. v3.md defers to `specs.py` and the record does not mention it, so it was not judged.
- One Python version (3.14.4).

No product defect was found.
