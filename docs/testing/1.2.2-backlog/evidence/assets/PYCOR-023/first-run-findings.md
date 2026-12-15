# Differences between the documents and the package root

Each row: what differs, the document line, the code line. Which side looks stale is a reading, not a decision.

## D1. `InvalidError` is documented as an SDK name and is not in `__all__` (and does not import)

- document: plans/1.2.1/README.md:71 plans/1.2.2/implementation.md:175
- code: sdk/python/src/nabedra_container_apps/__init__.py:43; sdk/python/src/nabedra_container_apps/errors.py:19; sdk/python/src/nabedra_container_apps/errors.py:77
- looks stale: the plans (plans/1.2.1, plans/1.2.2): sdk/python/README.md:96 and docs/release-1.2.2.md use `ValidationError` for the same case

## D2. `JobCollection` is in `__all__` and no document of the sources names it

- document: no signature, result-type block or inline code span names it; no line of the sources contains the word
- code: sdk/python/src/nabedra_container_apps/__init__.py:172; sdk/python/src/nabedra_container_apps/_jobs.py:125
- looks stale: the documents look incomplete: the class was added in 1.2 with its collection and no document names it

## D3. `JobRun` is in `__all__` and no document of the sources names it

- document: no signature, result-type block or inline code span names it; the word stands in prose or tables only at docs/testing/1.2.2-backlog/README.md:26
- code: sdk/python/src/nabedra_container_apps/__init__.py:128; sdk/python/src/nabedra_container_apps/status.py:45; sdk/python/src/nabedra_container_apps/status.py:667
- looks stale: the documents look incomplete: the class was added in 1.2 with its collection and no document names it

## D4. `JobRunCollection` is in `__all__` and no document of the sources names it

- document: no signature, result-type block or inline code span names it; no line of the sources contains the word
- code: sdk/python/src/nabedra_container_apps/__init__.py:173; sdk/python/src/nabedra_container_apps/_jobs.py:43
- looks stale: the documents look incomplete: the class was added in 1.2 with its collection and no document names it

## D5. `MachineScaleCollection` is in `__all__` and no document of the sources names it

- document: no signature, result-type block or inline code span names it; no line of the sources contains the word
- code: sdk/python/src/nabedra_container_apps/__init__.py:168; sdk/python/src/nabedra_container_apps/_machine_scale.py:12
- looks stale: the documents look incomplete: the class was added in 1.2 with its collection and no document names it

## D6. `Source` is in `__all__` and no document of the sources names it

- document: no signature, result-type block or inline code span names it; the word stands in prose or tables only at plans/1.2.0/README.md:48, plans/1.1.0/cluster/usage.md:16, docs/testing/1.2.2-backlog/README.md:43
- code: sdk/python/src/nabedra_container_apps/__init__.py:131; sdk/python/src/nabedra_container_apps/status.py:46; sdk/python/src/nabedra_container_apps/status.py:443
- looks stale: the documents look incomplete: the class was added in 1.2 with its collection and no document names it

## D7. `aws` is in `__all__`; the record lists only `webhook` and `__version__` apart from the classes

- document: plans/1.2.0/jobs.md:63 `from nabedra_container_apps import aws`; plans/1.2.0/README.md:49, plans/1.2.0/jobs.md:63, plans/1.2.0/jobs.md:65, plans/1.2.0/jobs.md:70
- code: sdk/python/src/nabedra_container_apps/__init__.py:34
- looks stale: the record (written before `aws.infra` and `IAM` were in the package)

## D8. `LogStream` is returned by AppCollection.logs, JobRunCollection.logs and is not in `__all__`

- document: named nowhere: no document mentions it
- code: sdk/python/src/nabedra_container_apps/_common.py:26; sdk/python/src/nabedra_container_apps/_common.py:263
- looks stale: the documents and the export list are both silent; the type is public in effect

## D9. `ContainerAppsError` has 11 direct subclasses in `__all__`, the record says 13

- document: record sentence only (13 = ValidationError, AuthenticationError, ForbiddenError, NotFoundError, ConflictError, UnavailableError, TransportError, UnknownOutcomeError, TimeoutError, DeploymentFailedError, SupersededError, DeploymentStoppedError, CursorExpiredError); plans/1.2.0/cluster.md:123 and the reading table fold four of them into `WaitTimeoutError` and `DeploymentError`
- code: sdk/python/src/nabedra_container_apps/errors.py (AuthenticationError, ConflictError, CursorExpiredError, DeploymentError, ForbiddenError, NotFoundError, TransportError, UnavailableError, UnknownOutcomeError, ValidationError, WaitTimeoutError)
- looks stale: the record's number (the reading table changes names, not this count)

## D10. public attributes of the root that are not in `__all__`: `cluster`, `errors`, `events`, `specs`, `status`

- document: none of the sources talks about them
- code: sdk/python/src/nabedra_container_apps/__init__.py (submodules imported by `from .x import`)
- looks stale: neither; the record asks about `__all__` and the names themselves
