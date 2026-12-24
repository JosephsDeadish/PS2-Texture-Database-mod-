# PS2 Texture Database roadmap

This roadmap distinguishes existing implementation from verified behavior. A
feature is not marked release-ready merely because code or a test exists; the
platform, fixture, and workflow validation needed for release are recorded
separately.

## Completed and verified

- The full 553-test unittest suite passed on Linux under Xvfb using system
  Tkinter and the repository's pinned Pillow dependency in an isolated
  environment.
- Game-library searches, documentation coverage filters, favorites, and page
  selection now use SQLite aggregation and pagination rather than loading the
  full game catalog into Python. Missing-cover filtering walks matching
  releases in bounded SQLite pages and still finds matches beyond page one.
  Database and GUI regressions cover these behaviors.
- Cover-result polling and PCSX2 cover-directory refresh callbacks are owned by
  the Tk root and are canceled when the application closes; the populated GUI
  acceptance tests no longer emit Tcl callback warnings.
- File-recovery validation compares canonical paths while checking symlink
  components under the matching lexical root, including Windows short-path
  spellings.
- SQLite is the authoritative catalog for release-aware texture and
  encyclopedia metadata. The repository documents transactional import/merge,
  paginated searches, revision history, and path-redacted portable manifests.
- Existing project tests cover release identity, metadata merging, local image
  handling, GUI browsing, workspace preferences, and offline cover helpers.
  Compilation and `git diff --check` also passed for the current change.
- GitHub Actions run 51642519806 passed Linux tests and produced a Linux
  package artifact; the packaged executable has not yet been smoke-tested.

## Implemented but not fully verified

- The game library has cover cards and table view, configurable cover size,
  favorites, recent games, sorting, local PCSX2 cover discovery, and
  user-initiated cover downloads. Regional/revision distinctions must still be
  checked in packaged and populated-catalog workflows.
- Dedicated game overviews and entity browsing, related texture galleries,
  local image inspection, navigation history, and shared workspace inspector
  are implemented. The complete requested Spyro, Tor's House, and Tor's Farm
  journeys have not all been exercised with full synthetic catalogs.
- Portable manifests and scoped game/entity export, import, comparison, and
  conflict-aware merge support exist; full cross-catalog acceptance scenarios
  covering relationships, attribution, and revision preservation remain.
- Batch documentation, undo/redo, classification suggestions, and review
  queues have implementation and test coverage, but the full multi-texture
  workflow and persistence round-trip need additional end-to-end verification.

## Partially implemented

- Cover downloads have cancellable background work and image validation. The
  bulk workflow still needs populated-catalog responsiveness, cancellation,
  and no-overwrite checks on supported platforms; downloads remain optional
  and user initiated.
- Game-specific overview statistics and texture/entity pages exist. Coverage
  for all requested classification types and replacement/original comparisons
  needs richer fixtures and acceptance tests.
- The visual encyclopedia supports searchable collections, associations,
  nested relationships, and gallery/table browsing. Validation remains for
  variants, usage contexts, related-entity navigation, missing-image states,
  and all responsive sizes.
- UI layout, light/dark themes, and saved preferences are implemented. A
  populated-interface review at 1280×720 and 1920×1080, including Windows
  scaling at 100%, 125%, and 150%, has not been completed.
- Linux and macOS build definitions exist, but their packaged applications
  still need launch and catalog persistence smoke tests.

## Not started

- Complete user-journey acceptance tests for all six specified scenarios,
  including replacement-directory rescans that preserve confirmed metadata.
- A release-grade Windows packaged-app smoke test that creates, opens, browses,
  edits, saves, and reopens a SQLite catalog.
- Accessible, populated screenshots for all requested pages, including
  integrated quick documentation, batch documentation, and community merge
  review.
- Visual verification of all specified display dimensions, scaling factors,
  and both themes.

## Known bugs and limitations

- The game-library coverage filters now apply across the full matching
  catalog through SQL counts and bounded page retrieval; the source suite and
  Linux workflow verify this behavior.
- README documents remaining scaling limits: legacy JSON import materializes
  its input, some legacy export/comparison paths materialize data, and
  incremental scan caching remains future work.
- Linux packaged builds require compatible system display libraries; packaged
  builds are unsigned and may trigger operating-system first-run warnings.
- A passing source test suite does not establish successful cross-platform
  packaging or packaged application behavior.
- GitHub Actions run 51642519806 still fails Windows tests (13 failures and 5
  errors), including short-path comparisons and platform-sensitive GUI,
  monitoring, image-fingerprint, and recovery cases; Windows packaging is
  skipped. The macOS test process terminates with SIGBUS during
  `test_external_change_during_save_is_not_overwritten`, so macOS packaging is
  also skipped. Linux test/build/package steps pass, but packaged behavior
  remains unverified.

## Future enhancements

- Continue the visual encyclopedia and documentation workflow without replacing
  the SQLite-backed, offline architecture.
- Improve incremental scan reuse and remaining large legacy import/export
  paths while preserving bounded browsing and local-data ownership.
- Preserve a clean interoperability boundary for the separate PS2 Texture and
  Mod Manager; mod installation and management remain out of scope.
