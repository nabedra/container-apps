# Nabedra Container Apps

Nabedra Container Apps is a lightweight container orchestrator, built as a simpler alternative to Kubernetes. Every machine runs the same daemon, there are no master or worker roles, and the cluster keeps its own state, so the client you deploy from can disconnect at any time.

It comes as two products:

- **`nca`**, a Rust daemon with a built-in CLI. It is installed on every machine and handles membership, consensus, scheduling, containers, networking, routing, jobs and events.
- **`nabedra_container_apps`**, a Python SDK. It describes the infrastructure you want and administers a running cluster. It does no orchestration itself.

## Status

Nothing is implemented yet. The [1.0.0 plan](plans/1.0.0.md) records the design decisions, the scope of the first release, the fixed test suite and how the work is carried out.

## Repository layout

```text
daemon/        Rust daemon and CLI (crate nabedra-container-apps, binary nca)
sdk/python/    Python SDK (nabedra-container-apps on PyPI)
scripts/live/  Three-machine live check
plans/         Design plans
```

## License

[MIT](LICENSE)
