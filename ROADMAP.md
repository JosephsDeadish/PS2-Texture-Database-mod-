# PS2 Texture Database roadmap

This roadmap distinguishes existing implementation from verified behavior. A
feature is not marked release-ready merely because code or a test exists; the
platform, fixture, and workflow validation needed for release are recorded
separately.

## Completed and verified

- The full 553-test unittest suite passed on Linux under Xvfb using system
  Tkinter and the repository's pinned Pillow dependency in an isolated
  environment.
- The full 553-test suite was rerun on the current checkout under Xvfb after
  restoring the local Tk/Pillow environment; all tests passed, including the
  GUI tests, with no resource warnings or Tk callback errors.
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
- Populated Linux screenshots have been captured and uploaded for the game
  library, game overview, Spyro entity browsing, texture inspection,
  Tor's House interior/exterior, Tor's Farm nested collections, batch
  documentation, and community merge review. These show synthetic fixtures,
  not production game documentation:
  [game library](https://github.com/user-attachments/assets/3c470247-3518-4215-9cdb-c93d68bb0007),
  [game overview](https://github.com/user-attachments/assets/14f55d60-7c4e-4ff8-8cf1-842d68d61292),
  [Spyro entity page](https://github.com/user-attachments/assets/9baa8c72-a304-4064-a36b-7c263ae877f0),
  [texture inspector](https://github.com/user-attachments/assets/dbb5b1ac-3113-449c-980c-fee02079c159),
  [Tor's House interior](https://github.com/user-attachments/assets/1b63ffce-4997-4b6b-97d9-7a9d4c8c1bda),
  [Tor's House exterior](https://github.com/user-attachments/assets/361ab9c7-dbd4-431f-8e34-b93421179d31),
  [Tor's Farm nested collections](https://github.com/user-attachments/assets/41689b40-9011-40dc-a9a4-3035c7bf36c6),
  [texture browser](https://github.com/user-attachments/assets/76de1885-bd62-459d-b632-f4b638a481f9),
  [batch documentation](https://github.com/user-attachments/assets/f90fc646-1fc0-4fc3-9e0d-2de4ec144e83),
  [community merge review](https://github.com/user-attachments/assets/a08fb4a6-5852-4d74-8efb-0e6ebe8b98ac).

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
- GitHub Actions run 51649848852 passes Linux tests and creates a Linux
  artifact, but the Windows test job still fails (13 failures and 5 errors),
  including path spelling, GUI lifecycle, monitoring, image-fingerprint,
  recovery, and filesystem timing cases. The macOS test process terminates
  with SIGBUS during `test_database_switch_cancels_worker_and_discards_old_catalog_results`;
  an earlier run crashed in a different SQLite save test. Neither native
  crash has a stack trace that identifies a repository-level cause.
- The Windows and macOS build steps were skipped in run 51649848852 because
  the workflow stopped those jobs after test failures. Packaging and artifact
  upload are now independent of the test result while preserving a failing
  overall status; a run for the updated workflow is still required.
- The Linux artifact from run 51649848852 failed to launch on the local Linux
  host because bundled Tcl requires GLIBC_2.42, which the host does not provide.
  The Linux runner is now pinned to Ubuntu 22.04 and the README records the
  glibc 2.35 baseline; rebuilding and smoke-testing this artifact remains
  required.
- Windows packaged create/open/browse/edit/save/reopen validation remains
  required; no release-readiness claim is supported.

## Future enhancements

- Continue the visual encyclopedia and documentation workflow without replacing
  the SQLite-backed, offline architecture.
- Improve incremental scan reuse and remaining large legacy import/export
  paths while preserving bounded browsing and local-data ownership.
- Preserve a clean interoperability boundary for the separate PS2 Texture and
  Mod Manager; mod installation and management remain out of scope.
