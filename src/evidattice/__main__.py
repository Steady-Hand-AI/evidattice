"""Use the same installed JSON CLI through python -m evidattice."""
import sys

if len(sys.argv) > 1 and sys.argv[1] == "proxy":
    from ._proxy import main as _proxy_main
    raise SystemExit(_proxy_main(sys.argv[2:]))

from .cli import main


raise SystemExit(main())
