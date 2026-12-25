# Real-world testing requirements and evidence

This document tracks the user's Windows catalog findings separately from
synthetic acceptance tests. A backend API or isolated test is not evidence that
a complete real-catalog workflow is usable. Statuses below describe verified
scope, not release readiness.

## Reported catalog baseline

The user reports that scanning Spyro: A Hero's Tail (`SLUS-20884`) found 2,134
files, created 2,130 texture records and 97 folders, and left 1,111 files with
unknown source classification. The user also reports zero category
assignments, entity associations, tags, perceptual hashes, or decoded-pixel
hashes, although the application displayed all 2,130 textures as documented.
These values are user-provided and have not been independently reproduced
against that Windows catalog.

The confirmed false-positive mechanism is that scans populate `description`
from folder labels and the filename stem, while documentation counts treated
any non-empty description as completed documentation. New scans now tag this
text as `folder_filename_suggestion`; coverage and game-library counts exclude
it, and gallery cards label it as a suggestion. Editing that description
promotes the text to authored documentation. Historical rows created before
this provenance marker are not automatically backfilled: their original
description provenance cannot be inferred with certainty, and rescanning an
already recognized target preserves its existing metadata. They require
explicit review; silently relabeling legacy descriptions could demote
user-authored documentation.

## Requirements and current status

| Area | Requirement / acceptance evidence | Status |
| --- | --- | --- |
| 1. UI overhaul | Responsive, readable layouts and synchronized light/dark styling in every workspace and dialog; verify populated Windows layouts at 1280×720 and 1920×1080. | **Open.** Linux/Xvfb populated layouts have been reviewed at 900×650, 1280×720, and 1920×1080, and synthetic Tk scaling checks covered 1.0, 1.25, and 1.5. Recent responsive fixes address long gallery cards, inspector actions, game-library and overview controls, encyclopedia search filters, and the nested-collection toolbar; a regression verifies that collection filters stack and shrink below 540 pixels and restore at wider widths. This session adds a shared toolbar reflow helper to catalog corrections, semantic folder review, and fingerprint settings dialogs, plus a GUI regression; the new GUI test was skipped here because Tkinter is unavailable. The full Xvfb suite previously passed (653 tests), but this is not native Windows/DPI evidence and does not validate every dialog. |
| 2. Navigation and usability | Correct active-workspace state; directly accessible Encyclopedia; categorized settings, onboarding/contextual help, and consistent copy/context menus. | **Partial.** Encyclopedia is a primary sidebar destination; settings are grouped by review/identification, appearance/layout, and data safety. Contextual tooltips explain compact controls and navigation actions. Application tables support cell/row copying by context menu and selected-row copying with Ctrl+C/Cmd+C; specialized texture and correction tables retain their existing menus. Focused regressions and the full GUI suite pass, but native Windows layout and systematic all-workspace usability remain open. |
| 3. Folder recognition | Recognize common dump/replacement spellings and nesting; distinguish backup/WIP and active/inactive locations; reclassify without full rescans. | **Partial.** Exact component rules remain conservative. A display-only folder-evidence helper distinguishes organized/unorganized dump labels and exact backup, WIP, active, and inactive replacement labels; contradictory states are shown as conflicting and absence as unspecified. Scan review and local-version review display these hints using POSIX or Windows path separators. Signals are limited to the effective source kind and never alter target identity or silently confirm workflow state. The paginated source-correction review still supports reviewed source-kind correction without rescanning. Broader user folder-tree coverage and real-catalog acceptance remain open. |
| 4. Intelligent classification | Turn nested folders into reviewable semantic category/entity/role/usage suggestions with reusable rules and persistent rejection. | **Partial.** Existing semantic category/entity/usage suggestions and rejection mechanisms have synthetic coverage. Exact, recognized role-folder labels now produce role suggestions in the review table; explicit entity creation or association records the selected role as suggested, only associates selected rows with compatible entity evidence, and preserves exact-release scope and existing associations. Ambiguous/typo-heavy real paths and the reported hierarchy have not been validated on the user's catalog. |
| 5. Texture identity | Group local file versions by release-scoped PCSX2 target; retain original/replacement/backup versions and surface conflicts without hash-only merging. | **Partial.** Existing scan integration tracks versions and protects release/target identity in tests. Scan review now distinguishes explicitly supplied identifiers from filename-derived identifiers, and local-version review shows original/replacement roles plus exact-folder state hints. Folder evidence is presentation-only; it does not merge records or promote an inferred identifier. Real database duplicate reconciliation, persistent backup state, explicit-identifier usability, and conflict review remain open. |
| 6. Visual recognition | Generate decoded-pixel/RGB/alpha/perceptual fingerprints; provide offline, evidence-based suggestions with confidence, confirmation, and rejection. | **Partial.** Fingerprint generation and reverse search exist. An opt-in preference now schedules the existing bounded, cancellable fingerprint worker after successful scans and presents progress/cancel controls. Practical semantic suggestions and real-catalog performance/evidence remain unverified. |
| 7. LOD and variants | Show visual/dimension/detail comparisons in ordinary browsing; distinguish LODs, mipmaps, alternatives, and unrelated matches; permit correction. | **Partial.** LOD/variant relationships and navigation exist with synthetic tests. Real-target evidence and reliable distinction from mipmaps/resizes remain open. |
| 8. Encyclopedia and gallery | Browse game → release → category → entity/location → texture with nested locations, meaningful thumbnails/names, version badges, and original/replacement comparison. | **Partial.** Existing entity/gallery workflows and populated synthetic screenshots cover selected paths. The requested Spyro and Tor hierarchy, realistic images, and complete version/source comparisons remain unverified. |
| 9. Documentation accuracy | Separate undocumented, suggested, partial, and confirmed states; do not count generated names/folder descriptions as documentation; distinguish targets, versions, backups, missing files, and conflicts. | **In progress.** New generated text is marked as a suggestion and excluded from documented counts. The new existing-catalog repair center finds legacy generated descriptions only by exact folder/filename match; users explicitly mark them as suggestions without changing their text. Source corrections are reviewed separately, stale-checked, applied transactionally, and undoable; they update only the active local version. Richer partial/confirmed states and consistent status labels in every workspace remain open. |
| 10. Cover artwork | Match serial+CRC and serial-only covers; discover redirected/custom PCSX2 roots; provide assignment, refresh/counts/errors, and explicit optional GameTDB/xlenore downloads. | **Partial.** Existing offline PCSX2 discovery and user-initiated downloads are tested. CRC-suffixed filenames now match all supported serial spellings. The reported Windows directory, OneDrive/custom-root discovery, manual assignment, and full count/error workflow remain unverified. |
| 11. Scanning and performance | Keep progress/cancel accessible in every workspace; expose meaningful stages and counts; preserve staged/committed safety and responsiveness on 217,000+ files. | **Partial.** Background scanning, cancellation, transactional review, and incremental cache mechanisms exist. A real 217,000-file Windows run, cross-workspace progress access, and measured responsiveness remain open. |
| 12. Review workflows | Consolidate serial/source/documentation/semantic/LOD/conflict/missing-file work into a paginated, previewable queue with bulk decisions and undo/redo. | **Partial.** A discoverable SQLite metadata/source correction queue has pagination, search, safe bulk actions, and undo. Semantic folder review also supports paginated previews, additive category acceptance, persistent rejection, and reviewed entity/role associations. Review toolbars now reflow in the catalog-correction, semantic-folder, and fingerprint-settings dialogs; the workflows remain separate, and a unified center has not been implemented or validated. |
| 13. Existing tools | Make reverse search, monitoring, inspector, atlas, and file organization understandable, copyable, previewable, and safe. | **Partial.** Existing tools have focused tests. The scan-recognition review and local-version inspector now present identifier provenance and folder-derived location evidence with an explicit caveat that hints are not confirmed state. End-to-end usability, missing-fingerprint explanations, guided organization previews, and diagnostic copying remain open. |
| 14. Database and sharing | Keep SQLite authoritative; explain backup/report/legacy export/portable contributions; preserve versions and metadata without switching active DB or leaking private paths/images. | **Partial.** SQLite catalog and metadata-only portable manifest contract are documented and tested. Real large-catalog legacy export/import memory, format fidelity, active-database behavior, and complete interoperability acceptance remain open. |
| 15. Integrated validation | Exercise realistic populated multi-game/release catalogs, nested/duplicate/backup files, LODs, missing images, long names, and serial+CRC covers; capture native Windows layouts/themes/DPI. | **Open.** Existing synthetic GUI/database tests and screenshots cover subsets. They do not replace the reported real-catalog workflows. Native Windows DPI at 100%, 125%, and 150% remains unverified. |

## New focused acceptance evidence

Record results here only after actually running the tests; retain the exact
command, outcome, and platform. The regressions added for this report cover
folder-generated descriptions not counting as documented, editing such a
description, common dump-folder spellings, CRC-suffixed cover candidates, and
copying table cells, rows, and multi-row selections. They do not establish
complete acceptance for the broader requirements above.

- `python -m unittest test_app test_texture_coverage test_game_identity test_scan_streaming test_pcsx2_covers test_database test_semantic_folder_review test_image_fingerprints test_workspace_preferences test_ui_features` — **388 tests passed, 92 skipped**. Tk-dependent tests were skipped because this Python runtime has no `tkinter`.
- `python -m unittest -v test_ui_features` — **25 tests passed**.
- `python -m unittest -v test_app test_ui_features test_semantic_folder_review test_workspace_preferences test_table_paging` — **222 tests run, 95 Tk-dependent skips** because this Python runtime has no `tkinter`; no failures.
- `xvfb-run -a python -m unittest` — **not a valid full-suite result in this environment**: GUI imports and packaged-smoke tests error because Python has no `tkinter`; Xvfb alone cannot provide the missing Python Tk bindings.
- `xvfb-run -a python -m unittest -v test_workspace_preferences test_appearance_persistence test_ui_features test_detail_scrolling` — **62 tests passed** with Tk/Pillow available under Linux/Xvfb. Includes newly added oversized-dialog placement and open-window/classic-widget theme synchronization regressions. This focused result does not establish full-suite success.
- `xvfb-run -a python -m unittest -v test_app.*` — **160 tests passed** under Linux/Xvfb. The same test module passed with `PS2TDB_ACCEPTANCE_GEOMETRY=900x650` and `PS2TDB_ACCEPTANCE_GEOMETRY=1280x720`, including the populated encyclopedia journey. The narrow collection-toolbar regression verifies compact controls at 350 pixels and restoration at 800 pixels.
- `xvfb-run -a python -m unittest -v test_semantic_folder_review` — **25 tests run, 21 passed, 4 Tk-dependent tests skipped** because Tkinter is unavailable in this runtime. The role suggestion regression passed; the new dialog toolbar reflow and interaction regressions were among the skipped GUI tests.
- `xvfb-run -a python -m unittest -v test_game_identity test_semantic_folder_review test_database test_ui_features` — **184 tests run, 180 passed, 4 Tk-dependent tests skipped** because Tkinter is unavailable in this runtime.
- `python -m unittest` — **641 tests run, 149 skipped, 7 errors**. The errors are environment-related Tkinter import/runtime failures in GUI and packaged-smoke tests; no test assertion failures were reported. Tk bindings could not be installed in this sandbox, so GUI acceptance remains pending.
- `python -m unittest -v test_game_identity test_scan_recognition test_scan_streaming` — **62 tests passed, 4 Tk-dependent tests skipped** because Tkinter is unavailable. Exact folder-state classifications, conflicting/unspecified-state handling, Windows/POSIX path splitting, and source-kind gating passed; scan-review GUI assertions were added but skipped locally.
- `xvfb-run -a python -m unittest` — **653 tests passed** on the current checkout under Linux/Xvfb; no Tk teardown crash recurred. Two earlier `test_app` failures were stale test assumptions: one fixture's inherited `original` tag made its record documented, and one expected-navigation set omitted the existing Encyclopedia destination. The fixture and expectation were corrected without weakening production behavior. The historical Tk teardown crash was not reproduced, so its original cause is not established.
- Synthetic populated-screen scaling checks at Tk scaling values 1.0, 1.25, and 1.5 passed; these are synthetic Linux/Xvfb checks, not native Windows DPI validation.
- Native Windows build / populated real-catalog acceptance: pending.
- New screenshots / native Windows scaling: pending.

## Remaining limitations and next validation

- Reopen/rescan a copy of the reported Spyro catalog and compare source
  classification, documentation counts, target/version counts, and pending
  fingerprints against the reported baseline. Preserve the original catalog.
- Review pre-marker generated descriptions conservatively; do not silently
  rewrite authored documentation.
- Validate the user's PCSX2 `covers` directory and effective configuration
  path, including redirected Documents and portable/custom installations.
- Perform the remaining UI, review-center, large-scan, export-memory, and
  Windows DPI workflows listed above. Do not report synthetic Linux scaling as
  native Windows verification.
- The prior Tk teardown crash did not recur in the current complete suite.
  Continue to treat its historical root cause as unknown until reproduced and
  isolated on a representative platform.
