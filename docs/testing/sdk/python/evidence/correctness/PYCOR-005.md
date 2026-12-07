# PYCOR-005

## Code and performance review

- Verdict: PASS
- Source: `specs.py#Lifecycle.to_dict/from_dict and Blueprint.to_dict/from_dict/load/save`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Lifecycle command strings and argv now compare by equivalent wire command. Blueprint equality also recognizes equivalent serialized Image and Secret references while preserving caller-supplied forms. The earlier lifecycle checks and isolated live blueprint transfer passed. The added every-field/seeded corpus is still incomplete. With the installed wheel, all 12 reference-corpus blueprints round-tripped through file and dictionary conversion and preserved their exact JSON through scripted HTTPS PUT and GET. The rebuilt Lifecycle encoder omitting drain_timeout failed the same field assertion. [Corpus digests and metrics](../laptop-2026-12-07/spec-observations.jsonl), [matched encoding control](../laptop-2026-12-07/control-drop-drain-timeout.txt).
- Verification (2026-12-07): The fixed installed wheel applied and read back the every-field fixture against the integrated daemon. All returned app and nested fields and the expected named records across ten blueprint sections matched the input. Operator-created fixture cells were excluded by record identity. [Live and wire comparisons](../laptop-2026-12-07/codec-entire-observations.jsonl), [monitoring time](../laptop-2026-12-07/chunk-fixed-codec-entire.txt).
- Outstanding: none
- Performance: No separate performance obligation.
