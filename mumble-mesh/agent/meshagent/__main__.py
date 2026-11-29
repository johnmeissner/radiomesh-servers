import sys

from . import compat  # noqa: F401


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "bridge":
        from .bridge import main as run
    elif cmd == "dns-sync":
        from .dns_sync import main as run
    elif cmd == "healthcheck":
        from .healthcheck import main as run
    elif cmd == "setup":
        from .setup_node import main as run
    elif cmd == "status":
        from .cli import status as run
    elif cmd == "rooms":
        from .cli import rooms

        def run():
            rooms(sys.argv[2:])
    elif cmd == "members":
        from .cli import members as run
    elif cmd == "forget" and len(sys.argv) == 3:
        from .cli import forget

        def run():
            forget(sys.argv[2])
    else:
        sys.exit("usage: python -m meshagent {bridge|dns-sync|setup ...|status|members|rooms ...|forget <node>|healthcheck <bridge|dns-sync>}")
    run()


main()
