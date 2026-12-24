# Readings

How a row is read where it contradicts itself or the product, or leaves something open. Both texts, then the choice. Written before the first counted run.

| Record | The row | What stands against it | Reading |
|---|---|---|---|
| VAWS-001 | The controller's role "has only the two policy files we ship, narrowed or widened by nothing but the test account's own limits" | The account's role is one policy with the test limits written into each statement, not the two files | The role holds every action that the two files hold and no other, except reading and writing the check's own files in its bucket. The check compares the lists of actions |
| VAWS-002 (1) | "a controller role without `ec2:RunInstances`" | The account has one controller role, and it may start five types | A type that the role may not start, such as `m7i.2xlarge`. AWS gives the same answer, `UnauthorizedOperation`, for a missing action and for a condition that isn't met |
| VAWS-002, VAWS-003 | "the handler of 1.2.5" as negative control | The account only lets a controller make what carries the tags `nca-test` and `nca-run`. The old handler sets no tags of the owner, and finds no region and no keys one hop away, so it would fail before the defect | The old handler gets those tags, a region and two hops through a patch that changes nothing else. The control has to fail for the reason that the row is about |
| VAWS-001 (7), VAWS-002, VAWS-003 | "tags" | The account asks for `nca-test` and `nca-run` on everything | They are given through `tags=`, like any owner's tags |
