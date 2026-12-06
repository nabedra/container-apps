# Nabedra Container Apps Python SDK

Declare blueprints, inspect resources, and administer a Nabedra Container Apps cluster from Python 3.11 or later. The SDK uses the Python standard library.

```python
from nabedra_container_apps import Cluster, Credentials

credentials = Credentials.from_token(token, ca="/path/to/cluster-ca.pem")
with Cluster.connect(["machine.example:7400"], credentials) as cluster:
    print(cluster.status().name)
```

See the [SDK reference](https://github.com/nabedra/container-apps/blob/main/plans/1.0.0.md#sdk-reference) for the public API.
