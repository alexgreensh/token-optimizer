"""Apply a queued SessionStart routing change outside the hook budget."""
import os
import sys
from pathlib import Path


def run(facade, target, directory):
    from _measure import routing_default as routing
    if (facade.detect_runtime() in routing._ROUTING_RUNTIMES
            and not routing._env_disabled(os.environ)
            and routing.global_instruction_file(facade) == Path(target)
            and routing._data_dir(facade) == Path(directory)):
        routing._inject_once(facade, [])


if __name__ == "__main__":
    import measure
    run(measure, *sys.argv[1:])
