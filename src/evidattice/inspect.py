"""Read-only evidence inspection shared by Python and the installed JSON CLI."""
from ._inspect_checks import check
from ._inspect_diagnostics import diagnose
from ._inspect_gate import gate
from ._inspect_navigation import explain, find_turns, payload, runs, schema
from ._inspect_query import query
from ._inspect_slice import slice
from ._snapshot import snapshot

__all__ = ["check", "diagnose", "gate", "find_turns", "explain", "payload", "slice", "query", "runs", "schema", "snapshot"]

# Document the reader aliases without wrapping them or changing their signatures.
check.__doc__ = """Check integrity and evidence availability for a run in a recording.

Supply the file and an optional run ID (defaulting to the latest recorded run),
with optional expected model, host or MCP boundaries. The result reports the
status, check items, and observed counts.
"""

find_turns.__doc__ = """Read a page of turns, counts, and flags for a run in a recording.

Omit run_id to inspect the latest recorded run. Use a cursor to continue
paging, or set last=True for the newest matching turn. Filters select
conditions, turn state, or observed issue flags.
"""

explain.__doc__ = """Explain a recorded turn using its file and optional run ID and turn ID.

Omitting run_id selects the latest recorded run; omitting turn_id selects the
latest recorded turn in that run. The result summarizes model calls and
unassigned operations. Pass a model call ID to include its observed events
and related evidence.
"""

payload.__doc__ = """Read a bounded UTF-8 window from a retained artifact's body.

Supply the file and artifact ID, with an optional run ID (defaulting to the
latest recorded run). The result includes a next byte offset when more text
is available.
"""

query.__doc__ = """Run one read-only SELECT or WITH statement on a recording file.

Supply SQL and optional scalar bindings. The bounded result contains column
names, rows, and whether more rows were available.
"""

slice.__doc__ = """Follow recorded links from a model request event in one run.

Supply the file and request event ID, with an optional run ID (defaulting to
the latest recorded run). The result includes the linked records and a
frontier where a read bound or unavailable evidence stopped it.
"""

runs.__doc__ = """Read a page of runs from a recording, ordered by start time and ID.

The result contains the run metadata and a cursor when more can be read.
"""

schema.__doc__ = """Return the installed reader contract, schema version, operations, and limits."""

snapshot.__doc__ = """Copy a recording to a portable file, refusing existing targets unless overwrite=True.

Supply the source and destination paths. With overwrite=True, an existing
closed Evidattice schema 6 file without sidecars is replaced atomically while
symlinks, active WAL databases and non-Evidattice files are refused untouched.
The result reports the destination and the recorded run states after reopening
and verifying the portable copy.
"""
