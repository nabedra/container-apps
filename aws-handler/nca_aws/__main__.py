"""One run of nca-aws handles one event of the cluster.

``nca`` gives the event in ``NCA_EVENT`` and a key for this run in ``NCA_API_KEY``. A run that ends
with 0 has handled the event, also when there was nothing to do or when it told the cluster why it
can't work. Any other end asks the cluster to start it again.
"""

from __future__ import annotations

import os
import sys

from botocore.exceptions import BotoCoreError, ClientError

from nabedra_container_apps import Cluster, Event
from nabedra_container_apps import errors as nca

from . import machines, nat, volumes
from .aws import log
from .refusals import Later, Refused, code_of, text_of

COMMANDS = {"machines": machines, "volumes": volumes, "nat": nat}


def main(arguments: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if arguments is None else arguments
    if len(arguments) != 1 or arguments[0] not in COMMANDS:
        print("usage: nca-aws machines | volumes | nat\n\nHandles the event in NCA_EVENT. See aws-handler/README.md.", file=sys.stderr)
        return 2
    command = COMMANDS[arguments[0]]
    try:
        event = Event.from_env()
        if event.type not in command.EVENTS:
            log(f"event {event.id}: nothing to do for {event.type}")
            return 0
        if command is nat:
            nat.run(event, dict(os.environ))
        else:
            with Cluster.from_env() as cluster:
                command.run(event, cluster, dict(os.environ))
    except (Refused, Later, nca.ContainerAppsError) as error:
        log(f"{type(error).__name__}: {error}")
        return 1
    except ClientError as error:
        # Not str(error): an answer about missing rights holds an encoded text and account numbers.
        log(f"{error.operation_name}: {code_of(error)}: {text_of(error)}")
        return 1
    except BotoCoreError as error:
        log(f"AWS did not answer: {type(error).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
