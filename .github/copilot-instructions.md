# Copilot instructions

## Development and packaging

- Windows 11 is the primary development and testing platform. Windows is the
  default packaging target; Linux and macOS are optional manual targets until
  final release preparation, when macOS compatibility should be revisited.
- Avoid duplicate push and pull-request builds. Produce downloadable Windows
  executables after substantial user-facing improvements or on request.
- Run focused regressions for changed functionality and the full suite at
  meaningful milestones. Repeat benchmarks only for relevant
  performance-sensitive changes.
- Do not rewrite completed architecture, migrate GUI frameworks, or
  unnecessarily reimplement existing functionality.

## Permanent offline operation

This repository builds a standalone, completely offline PS2 texture database
and community cataloging tool. Do not add cloud services, remote database
servers, or network features other than the explicitly user-requested cover
downloads described below. Do not add accounts, authentication, API keys, subscriptions,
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

This application focuses on texture documentation, identification, browsing,
and organization. Mod installation and management belong to the separate PS2
Mod Manager and are outside this application's scope.

The SQLite catalog is authoritative for encyclopedia entities, categories,
texture roles, typed relationships, and texture associations. Keep entity
search and texture collections paginated in SQLite rather than materializing
the full catalog. Visual previews must be local, lazy, and size-bounded, and
must never change source images. Portable community sharing may include this
classification metadata, but local paths remain excluded by default.

## Metadata-only storage and scale

- Never embed texture images, replacement images, or thumbnail binaries in SQLite catalogs or portable contributions. Store metadata, identifiers, hashes, descriptions, relationships, and local file references only.
- Generate previews from locally available files. Any future thumbnail cache must be separate, disposable, size-limited, and excluded from exports.
- Imported documentation must remain usable without local images. Never expose private absolute paths in community contributions.
- Design for millions of texture records using indexed queries, pagination, and bounded memory.

## Identity and classification

- Use the bundled offline PS2 game serial database. Normalize equivalent serial formatting without combining different releases.
- Preserve game, release, revision, and PCSX2 replacement-target distinctions. Never identify a texture globally using only a hash, filename, or display name; identical hashes may legitimately occur across games, releases, and replacement targets.
- Distinguish file identity, image identity, replacement-target identity, and semantic usage. Human-readable names and aliases are searchable metadata, not unique identifiers.
- Changing a display name must never rename the physical texture file. Preserve confirmed manual classifications during scanning and merging.
- Ambiguous game or texture identification requires review. Visual similarity is evidence, not proof of identity. Original and replacement image versions must remain distinguishable.

## Offline operation

- All core functionality remains completely offline and standalone. Do not add external service requirements, telemetry, accounts, API keys, or mandatory runtime downloads.
- Explicitly user-requested cover artwork downloads are the only optional network exception. They must be started by a user action, remain cancellable, and save validated artwork directly to the selected PCSX2 cover directory; never make network requests at startup or synchronize a repository automatically.
