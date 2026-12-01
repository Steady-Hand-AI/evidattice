# Evidattice 0.5.25

Version 0.5.25 renames MCP Flight Recorder to **Evidattice** while preserving its recorder and inspection behavior.

- Install `evidattice==0.5.25`, import `evidattice`, and use the sole `evidattice` command. The repository is `Steady-Hand-AI/evidattice` and the optional MCP inspector advertises `evidattice-inspection`.
- Update existing imports, command invocations and logging configuration using the [migration note](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.25/README.md#migrate-from-mcp-flight-recorder). Old command aliases and the old import namespace are not included.
- Keep existing SQLite schema 6 recordings, capture APIs, inspection results and evidence policy. The core remains standard-library-only, and optional SDK adapters retain their existing boundaries.

The serialized identifiers `mfr.inspect/1`, `mfr.diagnose/1`, `mfr://schema/inspection` and `mfr.proxy`, comparison projections and per-run comparison digest format remain unchanged. This release changes product identity without adding recording or evaluation features.

Earlier changes remain in the [0.5.24 release notes](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.24/docs/release-notes.md) and [changelog](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.25/CHANGELOG.md).
