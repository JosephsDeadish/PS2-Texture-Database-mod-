# Copilot instructions

## Permanent offline operation

This repository builds a standalone, completely offline PS2 texture database
and community cataloging tool. Do not add cloud services, remote database
servers, networking, accounts, authentication, API keys, subscriptions,
telemetry, or analytics. Do not require internet access, runtime downloads,
external applications, or separately installed dependencies; bundle runtime
dependencies with packaged releases.

Community contributions are shared only through portable local files that users
import, export, compare, and merge. Users retain ownership and control of their
databases. Metadata-only sharing is the default; source texture files, private
local paths, and cached images must not be included unless explicitly selected.
Preserve legacy catalog compatibility and never delete legacy databases
automatically. Never modify or delete original texture files without explicit
authorization.

Keep the core independent of the GUI, preserve distinct PCSX2 replacement
identifiers even when visual hashes match, and do not silently overwrite
conflicting catalog metadata.

The SQLite catalog is authoritative for encyclopedia entities, categories,
texture roles, typed relationships, and texture associations. Keep entity
search and texture collections paginated in SQLite rather than materializing
the full catalog. Visual previews must be local, lazy, and size-bounded, and
must never change source images. Portable community sharing may include this
classification metadata, but local paths remain excluded by default.
