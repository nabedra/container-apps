# PYCOR-005

## Code and performance review

- Verdict: UNVERIFIED
- Source: `specs.py#Lifecycle.to_dict/from_dict and Blueprint.to_dict/from_dict/load/save`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Lifecycle command strings and argv now compare by equivalent wire command. Blueprint equality also recognizes equivalent serialized Image and Secret references while preserving caller-supplied forms. The earlier lifecycle checks and isolated live blueprint transfer passed. The added every-field/seeded corpus is still incomplete.
- Outstanding: Validate the empty/every-field and 10 seeded corpus on wire and local save/load, live every-field export and dropped drain_timeout negative.
- Performance: No separate performance obligation.
