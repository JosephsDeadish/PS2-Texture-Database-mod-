# Project requirements

## Permanent offline operation

- This application is a standalone, fully offline PS2 texture database and community cataloging tool.
- Do not add cloud services, remote database servers, or network features other than the explicitly user-requested cover downloads described below; do not add accounts, authentication, API keys, subscriptions, telemetry, or analytics.
- Do not require an internet connection, runtime downloads, external applications, or separately installed dependencies.
- Bundle all runtime dependencies with packaged releases.
- Community collaboration uses portable files that users import, export, compare, and merge locally.
- Users retain complete ownership and control of their local databases.
- Sharing defaults to metadata only; never include source texture files, private local paths, or cached images unless the user explicitly selects them.
- Preserve existing user data and legacy catalog compatibility. Never delete a legacy database automatically.
- Never modify or delete original texture files without explicit user authorization.

## Development

- Windows 11 is the primary development and testing platform. Package Windows
  by default; Linux and macOS builds are optional manual targets until final
  release preparation. Defer macOS compatibility work until that preparation.
- Avoid duplicate push and pull-request builds. Produce a downloadable Windows
  executable after substantial user-facing improvements or on request.
- Run focused regressions for changed functionality and the full suite at
  meaningful milestones. Repeat benchmarks only when relevant
  performance-sensitive code changes.
- Do not rewrite completed architecture, migrate GUI frameworks, or reimplement
  existing functionality unnecessarily.
- This application is for texture documentation, identification, browsing, and organization. Mod installation and management belong to the separate PS2 Mod Manager; do not add those workflows here.
- Keep core catalog behavior independent from the GUI.
- Preserve distinct PCSX2 replacement identifiers even when image hashes match.
- Do not silently overwrite conflicting metadata or game identity.
- Validate changes with the repository's existing tests and document known migration limits.
- Keep the SQLite catalog authoritative for entity, category, role, relationship, and texture-association data.
- Keep entity search and texture collections paginated in SQLite; never materialize the full catalog for browsing.
- Keep visual previews local, lazy, and size-bounded; never alter source images.
- Include portable encyclopedia metadata in community sharing while continuing to omit local paths by default.

## Metadata-only sharing and large catalogs

- Never embed texture/replacement images or thumbnail binaries in SQLite catalogs or portable contributions. Store metadata, identifiers, hashes, descriptions, relationships, and local file references only.
- Generate previews only from locally available files. Any future thumbnail cache must be separate, disposable, size-limited, and excluded from exports.
- Imported documentation must remain usable without local images. Never expose private absolute paths in community contributions.
- Design for millions of texture records with indexed queries, pagination, and bounded memory.

## Identity and classification

- Use the bundled offline PS2 game serial database. Normalize equivalent serial formats without combining different releases.
- Preserve game, release, revision, and PCSX2 replacement-target distinctions. Never identify a texture globally using only a hash, filename, or display name; identical hashes can occur across games, releases, and replacement targets.
- Distinguish file identity, image identity, replacement-target identity, and semantic usage. Human-readable names and aliases are searchable metadata, not unique identifiers.
- Changing a display name must never rename the physical texture file. Preserve confirmed manual classifications during scanning and merging.
- Ambiguous game or texture identification requires review. Visual similarity is evidence, not proof of identity. Keep original and replacement image versions distinguishable.

## Offline operation

- All core functionality must remain completely offline and standalone. Do not add external service requirements, telemetry, accounts, API keys, or mandatory runtime downloads.
- Explicitly user-requested cover artwork downloads are the only optional network exception. They must be started by a user action, remain cancellable, and save validated artwork directly to the selected PCSX2 cover directory; never make network requests at startup or synchronize a repository automatically.
