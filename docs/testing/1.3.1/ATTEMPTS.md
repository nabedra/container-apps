# Attempts

At most two judged attempts. Tries that judge nothing do not count, and are listed too.

| Record | Used | What happened |
| --- | --- | --- |
| VUPD-006 | 1 of 2 | Every sentence and the control observed, on AWS, for $0.27. The program that watches the run was lost halfway with the tester's computer. The run did not need it and went on |
| VUPD-007 | 1 of 2 | Every sentence and the control observed. [52958623108](https://github.com/nabedra/container-apps/actions/runs/52958623108) |

## Tries that judged nothing

All on GitHub runners, on 2026-12-31. The tries of `rare.py` and `lost.py` look for faults, and what they found is in the
evidence of VUPD-007. Behind every other try that failed was a fault of the helper.

| What | Runs | What happened |
| --- | --- | --- |
| VUPD-006, quick | [52949816398](https://github.com/nabedra/container-apps/actions/runs/52949816398), [52950682874](https://github.com/nabedra/container-apps/actions/runs/52950682874) | Two faults of the helper before the update began |
| VUPD-006, quick | [52951289281](https://github.com/nabedra/container-apps/actions/runs/52951289281) | The move was seen whole. Faults of the helper in what it compared afterwards |
| VUPD-006, quick | [52954532294](https://github.com/nabedra/container-apps/actions/runs/52954532294) | All seen but the daily check, which `quick` leaves out, and one comparison of files that was too strict |
| VUPD-006, rehearse | [52956399337](https://github.com/nabedra/container-apps/actions/runs/52956399337) | The full check, 52 of 53 sentences seen. The helper took the invitations of the machines, which end by themselves after 15 minutes, for lost tokens |
| VUPD-006, control-quick | [52949821643](https://github.com/nabedra/container-apps/actions/runs/52949821643) | A fault of the helper |
| VUPD-006, control-quick | [52952070302](https://github.com/nabedra/container-apps/actions/runs/52952070302) | The control holds |
| VUPD-006, control | [52956420860](https://github.com/nabedra/container-apps/actions/runs/52956420860) | The control holds. Only 2 requests to the pod failed, so the changed build now waits 3 s after it has removed the containers |
| VUPD-006, control-quick | [52959790372](https://github.com/nabedra/container-apps/actions/runs/52959790372) | The control holds with that, and 76 requests to the pod failed |
| VUPD-007, trial | [52950287590](https://github.com/nabedra/container-apps/actions/runs/52950287590), [52950822868](https://github.com/nabedra/container-apps/actions/runs/52950822868), [52953322698](https://github.com/nabedra/container-apps/actions/runs/52953322698) | Faults of the helper: the version that never answers failed its own health check, and a stopped leader was off for so long that its pods rightly moved |
| VUPD-007, trial | [52955967315](https://github.com/nabedra/container-apps/actions/runs/52955967315) | All 32 sentences seen |
| `rare.py` | [52950436250](https://github.com/nabedra/container-apps/actions/runs/52950436250), [52951046091](https://github.com/nabedra/container-apps/actions/runs/52951046091) | Faults of the helper |
| `rare.py` | [52952964851](https://github.com/nabedra/container-apps/actions/runs/52952964851), [52955071751](https://github.com/nabedra/container-apps/actions/runs/52955071751) | The rare case happens. With the update open, remove and join does not end |
| `rare.py` | [52955094878](https://github.com/nabedra/container-apps/actions/runs/52955094878), [52958235228](https://github.com/nabedra/container-apps/actions/runs/52958235228), [52958258471](https://github.com/nabedra/container-apps/actions/runs/52958258471), [52958280357](https://github.com/nabedra/container-apps/actions/runs/52958280357) | The repairs, with the update stopped and open |
| `rare.py` | [52956955840](https://github.com/nabedra/container-apps/actions/runs/52956955840) | How fast the log grows |
| `lost.py` | [52958645967](https://github.com/nabedra/container-apps/actions/runs/52958645967), [52958666842](https://github.com/nabedra/container-apps/actions/runs/52958666842), [52958690390](https://github.com/nabedra/container-apps/actions/runs/52958690390), [52958715983](https://github.com/nabedra/container-apps/actions/runs/52958715983), [52958740387](https://github.com/nabedra/container-apps/actions/runs/52958740387), [52958787338](https://github.com/nabedra/container-apps/actions/runs/52958787338) | Cancelled by the tester, who thought that a lost machine had come back. It had not: a new leader first shows every machine as active. [52958764810](https://github.com/nabedra/container-apps/actions/runs/52958764810) ended with a wrong command of the helper |
| `lost.py` | [52959326717](https://github.com/nabedra/container-apps/actions/runs/52959326717), [52959349989](https://github.com/nabedra/container-apps/actions/runs/52959349989), [52959374783](https://github.com/nabedra/container-apps/actions/runs/52959374783), [52959398616](https://github.com/nabedra/container-apps/actions/runs/52959398616), [52959421905](https://github.com/nabedra/container-apps/actions/runs/52959421905), [52959444513](https://github.com/nabedra/container-apps/actions/runs/52959444513), [52959466797](https://github.com/nabedra/container-apps/actions/runs/52959466797) | The first round. Its last line said that three controllers were ready before they were, so four cases were repeated. In [52959374783](https://github.com/nabedra/container-apps/actions/runs/52959374783) the helper had put the source of the updates back to the default |
| `lost.py` | [52960601627](https://github.com/nabedra/container-apps/actions/runs/52960601627), [52960735444](https://github.com/nabedra/container-apps/actions/runs/52960735444), [52960762391](https://github.com/nabedra/container-apps/actions/runs/52960762391), [52960788259](https://github.com/nabedra/container-apps/actions/runs/52960788259), [52960814366](https://github.com/nabedra/container-apps/actions/runs/52960814366), [52962235932](https://github.com/nabedra/container-apps/actions/runs/52962235932) | The second round, the one in the evidence. [52961858996](https://github.com/nabedra/container-apps/actions/runs/52961858996) before it failed at the start with a fault of the helper |
