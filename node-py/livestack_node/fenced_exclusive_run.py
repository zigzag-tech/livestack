"""Official exclusive-run lifecycle with a fence against provider CPU model loading."""
from . import exclusive_run as base
from .warm_gate import gate, WarmBusyError

original_run = base.run


def run(command, *, device_id, **kwargs):
    try:
        with gate(device_id, exclusive=True, wait_seconds=kwargs.get('wait_seconds', 7200)):
            return original_run(command, device_id=device_id, **kwargs)
    except WarmBusyError as exc:
        raise base.LeaseLost(str(exc)) from exc


def main():
    base.run = run
    base.main()


if __name__ == '__main__':
    main()
