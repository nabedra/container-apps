# Differences (and observations) between the documents and the package root

Each row: what differs, the document line, the code line. Which side looks stale is a reading, not a decision.

## Observation. public attributes of the root that are not in `__all__`: `cluster`, `errors`, `events`, `specs`, `status`

- document: none of the sources talks about them
- code: sdk/python/src/nabedra_container_apps/__init__.py (submodules imported by `from .x import`)
- looks stale: neither; the record asks about `__all__` and the names themselves
