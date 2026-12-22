# Project requirements

## Permanent offline operation

- This application is a standalone, fully offline PS2 texture database and community cataloging tool.
- Do not add cloud services, remote database servers, network features, accounts, authentication, API keys, subscriptions, telemetry, or analytics.
- Do not require an internet connection, runtime downloads, external applications, or separately installed dependencies.
- Bundle all runtime dependencies with packaged releases.
- Community collaboration uses portable files that users import, export, compare, and merge locally.
- Users retain complete ownership and control of their local databases.
- Sharing defaults to metadata only; never include source texture files, private local paths, or cached images unless the user explicitly selects them.
- Preserve existing user data and legacy catalog compatibility. Never delete a legacy database automatically.
- Never modify or delete original texture files without explicit user authorization.

## Development

- Keep core catalog behavior independent from the GUI.
- Preserve distinct PCSX2 replacement identifiers even when image hashes match.
- Do not silently overwrite conflicting metadata or game identity.
- Validate changes with the repository's existing tests and document known migration limits.
- Keep the SQLite catalog authoritative for entity, category, role, relationship, and texture-association data.
- Keep entity search and texture collections paginated in SQLite; never materialize the full catalog for browsing.
- Keep visual previews local, lazy, and size-bounded; never alter source images.
- Include portable encyclopedia metadata in community sharing while continuing to omit local paths by default.
