# PYSC-001 — PASS

One local pass on commit `248bed6354e48e52fcac2082d99ee2ca18f96274`, on one
Ubuntu WSL2 laptop with Python 3.14.4. The [run log](assets/PYSC-001/run.txt)
includes SHA-256 hashes for the interpreter, SDK declarations and check.

All five routed app declarations survived JSON encoding, decoding and
`App.from_dict` with identical output. The unbounded policy omitted `max`
and retained CPU 70%, memory 80% and 50 concurrent requests per pod.
The legacy policy retained 2–8 pods and CPU 60%. The external queue rule
retained a total target of 12 and a 45-second maximum age. Defaults gave
CPU 70%. The route `api.example.com` retained a minimum of zero with 50
requests per pod. `Metric.cpu` took only the required keyword `target`.

The SDK raised `ValidationError` for 0 and 1.5 requests, a second requests
rule and a maximum of 2 below a minimum of 3. This record covers local
declarations only. No cluster was used.

Run from the repository root with the [helper](../../helpers/PYSC-001/check.py).

```sh
PYTHONPATH=sdk/python/src python3 -B docs/testing/1.2.11/sdk/python/helpers/PYSC-001/check.py
```
