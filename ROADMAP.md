# PS2 Texture Database roadmap

This roadmap distinguishes existing implementation from verified behavior. A
feature is not marked release-ready merely because code or a test exists; the
platform, fixture, and workflow validation needed for release are recorded
separately.

## Development and release policy

- Windows 11 is the primary development and testing platform, and Windows is
  the default packaging target. Desktop builds are manually dispatched, avoiding
  duplicate push and pull-request builds; Linux and macOS remain optional
  manual targets until final release preparation.
- Produce a downloadable Windows executable after substantial user-facing
  improvements or on request. Run focused regressions for changed functionality
  and full regressions at meaningful milestones. Repeat benchmarks only for
  relevant performance-sensitive changes.
- Preserve the SQLite architecture, compatibility, offline operation,
  existing features, and user data. Do not rewrite completed architecture,
  migrate GUI frameworks, or unnecessarily reimplement functionality.
- Defer macOS compatibility investigation, including the recorded native
  test exit code 139, until final release preparation.

## Current checkpoint follow-up

- Encyclopedia browsing now places the existing inspector alongside the
  hierarchy/search and entity collection, with a draggable inspector divider
  and controls to hide panels. The entity header surfaces its description;
  details include verification, categories and game associations, while related
  entries remain reachable through existing navigation. Native Windows/DPI and
  real-catalog acceptance remain outstanding; further compact-layout and visual
  refinement is still needed. Focused agent-run GUI regressions passed for
  entity navigation, gallery scrolling, evidence sizing, panel preferences and
  workspace transitions.
- Saving an entity without changing its game selection now retains its exact
  release associations; explicitly changing the game uses the existing
  game-identity selection. The underlying association query now uses the
  expected SQLite alias. Eight focused agent-run tests passed.
- Entity texture-gallery cards now use the existing page-bounded local-version
  workflow summaries, identifying recorded dump and replacement states without
  loading the full collection. A focused rendered backup-version card regression
  passed under Linux/Xvfb.
- Inspector version choices now foreground original/replacement and
  classification status; pagination, comparison controls and documentation
  actions reflow more compactly. Thirty inspector and comparison tests passed
  under Linux/Xvfb. Captures at 680×480, 900×650 and 1400×900 were inspected
  in both themes; native Windows/DPI and real-catalog acceptance remain open.
- Encyclopedia hierarchy browsing now offers horizontal scrolling and an
  optional compact local example, with clearer category actions and no stale
  entity detail after selecting a game, release or category. Canceled related
  and parent navigation resets its picker. Six focused rendered tests passed
  under Linux/Xvfb; populated game, category, entity and location captures
  were inspected at 900×650 and 1280×900 in both themes. Native Windows/DPI
  and real-catalog acceptance remain open.
- Encyclopedia texture cards now scroll when the pointer is over the card,
  reflow cleanly after narrowing, and support arrow/Home/End selection and
  Enter to inspect within the current bounded page. Four focused review and
  gallery navigation tests passed under Linux/Xvfb. Native Windows/DPI and
  real-catalog acceptance remain open.
- Review Center selections and visual matches now open the existing
  texture workspace with navigation history, and selected local images can
  open directly in the inspector. Texture navigation retains exact release
  scope and reveals the selected gallery card. An earlier 78-test focused run
  passed; a later run had one gallery reveal failure, prompting a fix. After
  that fix, 15 focused tests and a separate rendered reveal check passed under
  Linux/Xvfb. The formerly failing navigation test passed with an in-memory
  fixture, but its original file-backed form and the full suite were not rerun
  after that fix.
- Encyclopedia collection focus temporarily hides search filters and the path;
  reopening the workspace restores them. Switching table/gallery views
  retains selection and page position, while collection paging disables unavailable
  directions and recovers when results shrink. Eight focused rendered tests
  passed under Linux/Xvfb. At 900×650, inspected light and dark captures showed
  the focused gallery viewport grow from 100 to 276 pixels. Native Windows/DPI
  and real-catalog acceptance remain open.
- Linked-texture collections now expose a direct, selection-aware Document
  action rather than hiding quick documentation in a generic actions menu.
  Version and LOD review remain in the dedicated Evidence & linking tab.
  Five populated encyclopedia/gallery regressions passed after keeping the
  responsive toolbar at its prior row count; the original file-backed gallery
  navigation regression also passed all three tests. Native Windows/DPI and
  real-catalog acceptance remain open.
- Before these changes, populated synthetic character, building, location and
  LOD-family journeys passed at 900×650 and 1600×1000 under Linux/Xvfb.
  Inspection showed that the unfocused compact gallery remained cramped; the
  focus control improves its viewport but does not establish full workflow
  acceptance on Windows or with real catalogs.
- External cover changes now refresh a mapped game overview even when the
  library-browsing flag is stale, without reopening a hidden overview or adding
  navigation history. The exact release and manual cover assignment were covered
  by 21 rendered Linux/Xvfb tests; real PCSX2 covers and Windows remain unverified.
- Local-version review now shows selection counts and context-sensitive action
  states, disables individual documentation fields for bulk selections, and
  scrolls evidence and notes. Comparison clarifies pinning and clearing a
  cross-page version, includes texture documentation, and retains visible
  review actions at the default size. Sixty inspector, review and comparison
  tests passed under Linux/Xvfb; populated captures were inspected in both
  themes. Native Windows/DPI and real-catalog acceptance remain open.
- Game-library cards now show selection, support Ctrl/Shift multi-selection and
  keyboard opening, and share selection with the table, Open selected and cover
  actions. Eighteen rendered game-library tests passed under Linux/Xvfb;
  populated light and dark screenshots were inspected. Native Windows and
  real-catalog acceptance remain open.
- Home now scrolls and reflows its cards and actions, keeps focused controls
  visible, and offers catalog-aware next steps and empty-catalog onboarding.
  Guidance explains documentation states, release/target identity and
  metadata-only sharing; the Encyclopedia sidebar highlight is corrected.
  Thirty-four workspace, setup and preferences tests passed under Linux/Xvfb;
  populated 900×650 captures were inspected in both themes.
- Guided setup now describes the effective first-scan scope and caching as
  options change, including the precedence of Dumps only over replacement
  inclusion. The existing choices and scan callback are unchanged. Eight
  rendered wizard tests passed under Linux/Xvfb, including option interactions
  at 610×470 and 900×690. Native Windows/DPI remains unverified.
- The corrected overview-queue regression passed under Linux/Xvfb with the
  isolated Tk/Pillow environment: it exercised four queues at 900×650 and
  1280×900 in both themes. All 19 release-review tests also passed, including
  release-scoped navigation and queue collapse. Native Windows/DPI remains open.
- A populated synthetic game-to-gallery/inspector journey passed at 900×650
  and 1600×1000 under Xvfb. Initial captures exposed cramped narrow-window
  layouts, including overview clipping and an oversized standalone inspector;
  broader native and real-catalog acceptance remains open.
- Reverse-image search now keeps long evidence readable in a scrollable panel,
  adds horizontal result-table scrolling and improves the compact layout.
  Seven rendered Tk tests passed; native Windows and high-DPI remain unverified.
- Encyclopedia navigation, game actions and collection filters can collapse;
  texture evidence and entity details have separate scrollable tabs to leave
  more room for the gallery. Six focused rendered Tk tests passed, including a
  populated 900×650 gallery; review-route tests now assert the complete
  five-callback local-version-review wiring and invoke each injected callback.
  Populated game-overview controls and encyclopedia navigation/actions are
  checked at 900×650 and larger sizes in both themes, with results and the
  shared inspector expanded/collapsed through their existing controls. The
  corrected rendered callback and layout regressions passed in the 144-test
  game-library/SQLite GUI run; the capture-transfer database group passed five
  tests.
- Local-version review supports filtered Select All beyond 10,000 using
  disk-backed frozen evidence and asynchronous transactional decisions with
  cancellation and undo/redo. Eighty-seven version-review, classification and
  inspector tests passed, including stale evidence and rollback. Large filtered
  selections require a file-backed catalog and writable catalog directory.
  Catalog open now removes old, app-owned review databases only when a valid
  lease is unlocked, the database identity is verified, and no SQLite sidecars
  are present. Older unleased files and databases with sidecars remain for
  manual cleanup. Large catalog captures (500 or more changed rows) now use a
  worker-owned SQLite connection; undo deltas and inverse redo captures move in
  bounded batches, replay validates every saved row image inside one
  transaction, and the UI moves history stacks only after the writer commits.
  The modeless progress dialog supports cancellation until commit, and catalog
  switching/shutdown cancels polling, rolls back pending work and joins worker
  cleanup without a blocking UI wait. Small captures and in-memory catalogs
  retain synchronous replay. A rendered test exercises more than 500 changed
  rows, cancellation, task shutdown, undo/redo and stale-history rejection.
  The combined 63-test file-version/inspector/reverse-search/database run also
  passed under Linux/Xvfb.
- Review Center missing-image and alternate-version details now count local
  availability in bounded SQLite batches on a cancellable background reader.
  Seventy-two focused GUI regressions passed. Exact counts still check each
  stored-available path, and a stalled filesystem can delay cancellation.
  Coverage, LOD and reverse-image workflows now read at most 128 version rows
  per SQLite page while locating usable local files. Large-version regressions
  cover these paths; broader real-catalog responsiveness remains unverified.
- Game encyclopedia headers wrap long release details and reflow actions.
  Entity page controls disable at the ends and recover after results shrink;
  overview shortcuts preserve navigation and canceled drafts. Ten focused
  rendered checks passed at two sizes in both themes. Wider workspace, native
  Windows/DPI and real-catalog acceptance remain open. The 15 overview-queue
  subtest failures were fixture state carryover: selecting a queue intentionally
  collapses the overview. The regression now reopens it for each action and
  verifies both visibility transitions; the rendered follow-up is noted above.
- Automatic and pre-merge backup failures now retain the latest bounded chained
  traceback in a local `backup-failure.log` beside backup settings. It may
  contain private paths and should be reviewed before sharing. The original
  error and strict backup validation remain intact even if logging fails;
  schema-version errors now include actual and expected versions. Twenty
  backup/integrity tests and three focused rendered failure tests passed.
  The earlier intermittent schema-validation failure remains unexplained.
- Automatic backup settings now use a resizable, vertically scrollable layout
  with wrapping history/status text and a responsive, always-accessible action
  row. Rendered Linux/Xvfb checks cover both themes, long paths, scrolling,
  saving, and narrow through large windows; native Windows/DPI remains open.
- Encyclopedia navigation now labels parent and related-entity pickers, disables
  unavailable paging controls, provides horizontally scrollable breadcrumbs,
  and exposes an inspector toggle. Five focused rendered tests passed in both
  themes. At 860×700 the linked-texture table can remain visually dense even
  with side panels hidden, but its horizontal scrollbar keeps every column
  reachable. A broader run encountered a schema-validation error during
  concurrent database changes; the affected integration test passed on a
  stable snapshot, but the broader run is not claimed as passing.
- The linked-texture table now has horizontal scrolling so every column remains
  reachable, and its local preview collapses below the detail-pane width
  threshold and restores after widening when it was automatically hidden.
  Explicitly hidden previews stay hidden. A populated rendered regression
  exercises the behavior in both themes. Focused runs passed 16 encyclopedia
  and community tests. The full 860×700 and 1600×1000 acceptance matrix still
  needs native layout review.
- Review Center cards separate documentation/classification from evidence/file
  health; counts, search controls, and queue details reflow at narrower widths.
  At 860×700 the overview can collapse, leaving populated rows and evidence
  visible. Thirty-eight focused review tests passed, including light/dark checks;
  broader native Windows and real-catalog acceptance remain open.
- The inspector, local-version review and preview picker now browse bounded
  SQLite pages. Cross-page review selections are retained, and the inspector
  can pin a version for comparison across pages. At that checkpoint Select all
  was limited to 10,000 versions; the follow-up above removes that limit. A final
  269-test focused GUI/backend regression passed. Some specialized
  paths still materialized versions at that checkpoint; the Review Center
  follow-up above addresses its missing-image details.
- The reported concurrent backup/schema-validation error has no preserved
  traceback, so its original cause remains unknown. Two backups racing to
  upgrade a v24 catalog now have a deterministic regression: both complete,
  both pass full backup validation, and the source reaches schema v25. The
  existing integration failure was not reproduced; validation remains strict.
  Six automatic-backup tests and 24 rendered local-version review tests passed.
- The home overview now loads four-state documentation totals and recent game
  identity checks through the existing cancellable SQLite reader rather than on
  the Tk thread. Leaving the overview cancels its reader; changed-catalog
  results are discarded. Three rendered Linux/Xvfb regressions cover counts,
  recent-game identity, responsive navigation and stale-result handling.
  Windows and populated real-catalog acceptance remain open.
- Reverse-image search now opens the selected catalog texture directly and
  keeps the dialog open when navigation is cancelled or the catalog has
  changed. Two focused rendered Linux/Xvfb tests passed; native Windows and
  real-catalog usability remain open.
- Encyclopedia hierarchy root counts now use the shared documentation model
  for directly associated textures in the selected release; descendant textures
  remain separate. Thirteen focused status tests passed, including rendered
  hierarchy tests. Live Monitoring's populated directory and activity tables
  have horizontal scrolling, a compact action panel, and a responsive main
  toolbar. Four focused Linux/Xvfb layout and navigation tests passed in light
  and dark themes. Native Windows/DPI and real-catalog acceptance remain open.
- Release overview description counts and the linked description-review
  filter now include folder/filename-generated suggestions as requiring review,
  rather than treating generated text as an authored description. The count
  explicitly says it includes suggestions. Synthetic SQLite and rendered
  Linux/Xvfb regressions cover release isolation and navigation.
- Reusable local folder workflow-state rules suggest organized/unorganized
  dumps and active/inactive, backup, or WIP replacements on linked versions
  without rescanning. Confirmed reviews and stored source-kind evidence are
  preserved, and application is undoable. Indexed keyset pages of 500 remove
  the former 1,000-version ceiling. The existing background review worker
  provides progress and cancellation; one transaction makes cancellation
  rollback-safe and captures undo/redo. Matching includes the selected root
  itself, with deeper rules taking precedence. A local-version review can now
  confirm or correct role/workflow fields for large selections: file
  fingerprints are checked in a cancellable background worker, catalog
  snapshots are revalidated, and application proceeds in 500-version batches
  inside one atomic catalog capture for undo/redo. Per-version notes,
  confidence, and provenance remain independent. The Review Center now supports
  rejecting and reconsidering every filtered folder-category suggestion across
  pages, with persistent per-texture/version rejection evidence, release/root
  scope guards, cancellation rollback, and undo/redo. Local-version review now
  supports persistent role/workflow suggestion rejection and reconsideration,
  bulk decisions, stale snapshot checks, and undo/redo. Rejection and
  reconsideration no longer have a 500-version ceiling: verification and
  bounded transactional updates run in cancellable background work, rolling
  back together. One rejection per version is retained until reconsidered.
  Seventy focused catalog and rendered GUI tests passed, including shutdown and
  catalog-switch cancellation. In-memory catalogs still update synchronously.
  Native Windows and
  real-catalog acceptance remain open.
- Completed SQLite scans now store paginated summary history and historical
  outcomes, with identity-checked record navigation and path-free metadata
  export. Cancellation and failed integration roll back history. Canceled
  scans, monitoring imports, and older scans have no summaries. History exports
  now run in a cancellable background worker and publish atomically. Twenty-eight
  focused scan/history tests passed, including rendered Linux/Xvfb coverage;
  switching catalogs closes the old history dialog and cancels its export.
  newest completion timestamps sort first, with insertion ID breaking ties.
  Worker options match the current scan-worker signature. Native Windows and
  real-catalog acceptance remain open.
- Schema v25 adds local-version rejection and scan-summary storage; older
  application versions may not open upgraded catalogs. Back up before opening
  an existing catalog with this version.
- A shared Python/SQLite documentation-status model now distinguishes
  Confirmed, Suggested, Partially documented, and Undocumented. The game
  library exposes matching per-release counts and status filters; the overview
  shows the same counts; gallery, inspector, Review Center, encyclopedia
  texture collections, and staged scan-discovery details display the shared
  per-texture status. Generated descriptions and unconfirmed categories or
  associations remain suggestions, not confirmed documentation. Replacement-
  target coverage now uses the same four-state model for aggregates, table
  rows, filters, and metadata exports. The committed scan-review dialog
  summarizes recognition outcomes, rule-driven local-version classifications,
  folder suggestions, and skip reasons, with direct links to the existing
  recognition and folder-suggestion queues. Additional workspace aggregates
  remain open; native
  Windows and real-catalog acceptance are unverified.
- Focused current-snapshot checks passed for rendered game-library/overview,
  gallery, Review Center, inspector, and local-version review behavior, plus
  SQLite status, encyclopedia-query, bulk rollback, and undo/redo coverage.
  The detailed test counts and temporary Linux/Xvfb command context are in
  `docs/REAL-WORLD-TESTING.md`; the full Linux/Xvfb suite ran 1,160 tests but
  previously had one failure in portable-manifest fixture regeneration. The
  fixture builder now isolates persistent deterministic IDs from transaction
  savepoints; six fixture and four compatibility tests pass. The
  responsive community-hub and background-job cancellation regressions pass
  in focused reruns. The latest
  focused update passed 76 local-
  version/semantic-folder GUI regressions and 34 coverage/status/scan-result
  regressions under Linux/Xvfb, including a 1,005-version atomic review.
- The game overview links to the existing Review Center with the exact release
  selected. Its queues and optional counts cover documentation, classification
  and image suggestions, missing preferred images, duplicates and file-version
  conflicts using existing review queries. Folder suggestions can be scoped to
  the release and selected root. Archived scan-recognition history is scoped
  only when successful integration links it to a current texture in the
  release; unresolved history remains accessible in the catalog-wide view.
  Review navigation preserves the scope, queue, search, page and selection.
- Schema v23 adds an index for release-scoped recognition history. Opening a
  v22 catalog upgrades it; older application versions may not open the upgraded
  catalog. Back up the catalog before upgrading.
- Earlier focused synthetic checks passed: 124 release-review and rendered GUI
  tests, 156 migration and backup tests, 53 staging/integration tests, and two
  rendered folder-rule creation/apply/undo/redo tests. The two previously
  reproduced folder-role and confirmed-rescan failures have since been
  addressed. Current synthetic checks include 86 scan/file-version regressions,
  38 coverage/file-version regressions, two rendered folder-rule tests, three
  targeted gallery/identity tests, and 243 passing Tk-enabled `test_app` tests.
  These are focused modules rather than the full suite; native Windows and
  populated real-catalog acceptance remain unverified. Details are recorded in
  `docs/REAL-WORLD-TESTING.md`.
- Gallery actions connect selected textures directly to the existing inspector,
  quick documentation, local-version review and LOD workflows. The inspector
  exposes version classification and review actions while retaining exact
  PCSX2 filenames in advanced details. The community-sharing hub reuses its
  existing window and supports Escape to close it. Linux/Xvfb regressions passed
  for the connected workflows; native Windows/DPI, real-catalog journeys,
  broader workspace polish and Tk worker/finalizer validation remain open.
  Game-overview aggregates now run through the existing cancellable background
  SQLite reader and discard results after release or active-catalog changes.
  Release-scoped conflict candidates filter inside the grouping query; duplicate
  target pages already applied release filters before grouping. A synthetic
  catalog test adds 10,000 records across two releases, holds and cancels a
  pending overview query during release switching, confirms Tk event processing,
  then checks the selected release's overview, count results and conflict page.
  Real-user-catalog and native Windows responsiveness remain unverified.
- The focused release/conflict/community/game-library run passed **73 tests**
  under Linux/Xvfb. The new large-catalog case reports 5,004 textures for the
  selected release and one exact-release file-version conflict; its previous
  release's blocked result cannot replace the new overview. An additional
  **11 targeted tests** passed for active-catalog/stale-count guards,
  release-scoped review and file-version teardown. Four reproduced conflict
  toolbar minimum-width failures are fixed by shortening the bulk-cancel
  control. Community merge fixtures now include the current LOD conflict
  resolver and assert its passed choices; merge assertions remain intact.
- Live Monitoring now offers direct navigation to the existing game overview
  for a uniquely matched catalog record. Navigation rechecks the active catalog,
  catalog revision, and event release before opening it; unresolved or ambiguous
  paths remain unavailable. The Community databases action row now uses the
  shared responsive toolbar reflow. Rendered regressions were added for exact
  release navigation and compact-width action layout, but could not run in this
  environment because Python Tk and Pillow are unavailable and system package
  installation is not permitted. Rerun these focused tests under Linux/Xvfb;
  native Windows, real-catalog, and general workspace validation remain open.
- The existing LOD candidate review now compares path-free normalized samples at
  16×16, 8×8 and 4×4, including edge structure. It distinguishes review-only
  possible LODs, near-identical resized versions and structurally similar
  recolor/related variants, with dimensions, aspect ratio and confirmed
  category/entity-role documentation as corroborating evidence. These are
  advisory hints only: visual similarity never creates an LOD family or
  establishes an exact identity. Synthetic reduced-detail, resize, recolor and
  documented-context cases pass in `test_image_fingerprints` (41 tests).
- The release-scoped game overview now reports encyclopedia-entry, LOD-family
  and local-file-version counts and opens the existing encyclopedia filtered
  to that release's LOD families. The new Back/Forward regression verifies
  scope restoration; its visibility assertion waits for Tk's idle geometry
  pass after repacking. `test_game_library_ux` passed 12 rendered tests and
  the Tk-enabled `test_app` suite passed 242 tests under Linux/Xvfb.
- Review-only visual category matches now check the eight square rotations and
  mirror symmetries when direct normalized samples fail, and report the
  orientation and comparison distances. Exact-release confirmed-example
  filtering remains mandatory; visual similarity does not assign identity.
  Synthetic regression cases cover all seven non-identity symmetries and a
  same-histogram, spatially rearranged negative. Bounded repeated-quadrant
  comparisons now add review-only possible shared atlas/tiling evidence when
  informative regions repeat; thresholds were tightened after review to reduce
  broad color-background matches. They reuse normalized local samples and
  existing durable evidence, and never establish identity. Resolution-normalized
  fingerprints compare differing sizes; multiscale LOD and recolor/related
  variant hints are now implemented in the existing review path as described
  above. Their accuracy on real user catalogs remains unverified.
- Scan undo now retains its reversible row deltas; redo replays the captured
  inverse transaction only if target state still matches, maintaining exact
  texture identity, versions, relationships and search. Repeated undo/redo,
  edits after undo, conflicting recreated identities and a rendered scan
  relink journey are covered. `test_database test_scan_recognition
  test_scan_evidence` passed 196 tests, and the rendered relink/undo/redo
  integration test passed.
- The two Review Center failures were stale test doubles missing
  `scan_recognition_review_page`; both now supply the empty paged result. The
  Tk-enabled `test_app` suite passed all 235 tests under Linux/Xvfb. This is
  synthetic Linux acceptance, not native Windows/DPI testing.
- Shutdown handling now ties scheduled Tk callbacks to their owning widget,
  waits for active integrity/restore workers before delivering results, and
  defers working-directory, scan-staging, and scan-review database cleanup
  until active readers exit. Blocked-worker/root-destroy, child-dialog timer,
  and cleanup regressions passed; four lifecycle cases passed five repeated
  runs. The full Tk-enabled `test_app` module passed 241 tests, and a separate
  teardown-focused run passed 91 tests across six GUI modules. The historical
  intermittent Tk `Variable`/`Image` finalizer issue is not claimed resolved:
  other worker paths and native Windows teardown still need broader validation.
- The existing game overview reports its release's missing-description count
  and opens the existing description-review queue with exact release scope.
  It now also surfaces encyclopedia, LOD-family and local-version counts and
  routes into the release-filtered LOD-family view. Its compact Entities menu
  now opens the existing encyclopedia directly to Character, Creature,
  Object, Building or Location entries for that exact release, including
  nested locations. Back/Forward restores applicable search, filters and
  selection, while stale filter values absent from current choices fall back
  safely. Populated light/dark workspace renderings at 900×650 and 1280×900
  and 13 `test_game_library_ux` regressions pass under Linux/Xvfb; the
  Tk-enabled `test_app` suite passed 242 tests. These are synthetic checks,
  not native Windows/DPI or real-catalog acceptance. Broader
  gallery/inspector presentation and other contextual handoffs remain open;
  no duplicate review workspace was added.
- Existing same-release visual category suggestions now compare color
  distributions alongside perceptual, alpha and local RGB evidence, with
  measured distances in review evidence. Imported confirmed examples can use
  the existing portable histogram and perceptual hash without sharing a pixel
  grid on either side; old descriptors without histograms cannot use that comparison.
  Manifest v1 is unchanged. Sixty-four focused synthetic image, scan-evidence
  and recognition-queue tests passed, including portable import and reopen.
  Grid-free matching needs histogram, perceptual hash, dimensions and alpha
  counts; similarity is review evidence, not proof of identity. Repeated-region
  evidence now covers possible shared atlas/tiling content; multiscale LOD,
  recolor/related variants, and broader material/entity/role/LOD suggestions
  remain future work.
- Review Center count cards now open the existing corresponding queues, clear
  their prior search, and use the same documentation-gap criteria for the count
  and queue. A populated Linux/Xvfb check exercised both themes. A focused
  39-test workspace run passed at 900×650 and 1280×900 in both themes.
  Native Windows and real-catalog acceptance remain outstanding.
- Scoped recognition now displays separate counts for already-decided,
  changed-record, changed-evidence and missing-record save outcomes instead of
  treating every skipped result alike, with retry guidance for stale results.
  Eleven focused queue and Tk checks passed. A regression verifies that a newer
  suggestion is preserved when a concurrent recognition result becomes stale.
- Scoped scan recognition now processes a snapshot of the selected release and
  observed folder in bounded keyset batches, with progress, cancellation and
  staged evidence retained across page changes. Exact documented targets can
  be opened after their identity is rechecked. New semantic and confirmed
  documentation context remains evidence, not an automatic identity decision.
- The staged browser now connects compare-and-set decisions to confirmation,
  correction and rejection controls. Bounded recognition carries the staged
  folder-hierarchy category/entity/role/context hints into saved evidence and
  renders their confidence and explanations as review-only suggestions. The
  scan integration worker consumes reviewed source decisions through the
  existing transactional classification callback and applies supported
  documentation only to exact mapped targets, with signature/staleness checks
  and authored-documentation safeguards. Scan completion archives all reviewed
  and unresolved suggestions into schema v22 before disposable staging cleanup;
  the Review Center can reopen the durable queue. A rendered acceptance used the
  actual folder scanner, confirmed/corrected/rejected selected items, integrated
  the scan, removed staging, reopened the catalog, and verified all four
  outcomes persisted. A separate worker regression confirmed exact-target
  source classification. Scan import supports stale-safe undo and redo.
- Synthetic queue coverage includes 5,000 staged records in bounded batches.
  Focused scoped-navigation checks ran under Linux/Xvfb, including a populated
  light/dark theme check. An investigation traced scan-browser Tk `StringVar`
  finalizers to dialog cycles collected during integration-worker allocations;
  close now severs scan-window state/widget references and collects those
  cycles on the UI thread. Eighteen rendered scan-gallery tests passed without
  finalizer warnings. Native Windows/DPI and large real-catalog behavior remain
  unverified; broader application lifecycle validation is still required.
- Guided setup now reflows profile/options/footer actions and puts path labels
  above expanding entries. Seven rendered setup tests pass, including control
  bounds at 610×470, 900×690 and 1200×900; native Windows/DPI acceptance remains.
- Encyclopedia hierarchy examples now have larger previews, exact-target
  summaries and direct texture navigation (button, Enter and double-click).
  Review Center evidence stacks at narrow widths, wraps explanations and resets
  stale contextual actions. Populated rendered tests exercise both themes at
  900×650, 1280×720 and 1920×1080. Sixty-five focused workspace tests pass.
- Inspector and comparison teardown now handles parent/widget destruction,
  cancels decode polls and releases queued images; 23 inspector tests pass.
  Broader worker/finalizer acceptance remains open. The 271-test application
  checkpoint historically had one original-version comparison-label failure,
  also reproduced with the unchanged baseline application. The rendered
  synthetic encyclopedia journey now passes both Original and Replacement
  comparison-label assertions under Linux/Xvfb; the full application suite was
  not rerun for this checkpoint and is not claimed green.
- Still open: broader shell/gallery/recognition expansion, real-user-catalog
  acceptance and production Windows checks. The staged decision/archive
  workflow is implemented, but ambiguous/incomplete releases correctly retain
  review evidence rather than integrating documentation. Mod Manager consumer
  implementation belongs in its own repository using the existing Manifest v1
  fixture; no packaging workflow was dispatched here.
- Encyclopedia cards now show bounded descriptions, and Back/Forward restores
  entity search and filter context while respecting unsaved texture drafts.
  Ten focused tests passed under Linux/Xvfb; rendered card checks covered
  900×650 and 1280×900 in light and dark themes. The application minimum size
  prevented a 610×470 check.
- Local version comparison now offers fit, zoom, keyboard panning and overlay
  blending, with responsive controls and cleanup for slow image workers.
  Twenty-two inspector tests passed under Linux/Xvfb; rendered checks covered
  680×480 and 1400×900 in simulated light and dark themes. Native Windows,
  real-catalog workflows and broader lifecycle validation remain outstanding.
- Guided setup's path validation now includes a selected first-scan folder and
  brings its diagnostics into view without starting a scan. Six focused tests
  passed under Linux/Xvfb. Rendered checks at 610×470 and 1200×900 used light
  and simulated dark themes; pre-existing text clipping remains at large
  sizes in that earlier checkpoint; the responsive follow-up above addresses
  those layouts, and native Windows acceptance is outstanding.
- The separate Mod Manager's current default-branch commit remains
  `64be86df70728f4212b516ffe82d61cdeab74957`. Its catalogue loader reads
  per-type JSON arrays of mod entries, not the `.ps2tdb.json` manifest-v1
  object. Repository code searches for `ps2tdb`, `manifest_version`, and
  `texture_file_versions` returned no matches. This is a read-only inspection,
  not proof that no alternate integration exists or a consumer acceptance
  test; production fixture import and reviewed update behavior remain open.
- Same-release visual category suggestions now retain the bounded confirmed
  example that produced the visual score: catalog texture ID, exact
  replacement-target identifier, target filename, source image role, heuristic
  match score, and explanation. The reference is path-free and remains a suggestion,
  never an entity/target identity decision. Stored reviews revalidate the
  example's release, confirmed category association, available image
  fingerprint, and target identity before applying a category. The Review
  Center explains the match and can open its exact example record. Focused
  image/fingerprint and staged-evidence tests passed 49 cases; 25 Review
  Center tests passed with rendered Tk under Linux/Xvfb. Real-catalog and
  native Windows acceptance remain open.
- The Tk-enabled `test_app` module passed 234 tests after the recognition and
  Review Center additions. No finalizer/worker-shutdown crash was observed in
  this run; the historical intermittent lifecycle failure is not considered
  resolved without broader repeated and native-Windows validation.
- The manifest-v1 consumer mapping and acceptance checklist now document
  release/target ambiguity, association confidence, LOD membership and order,
  metadata-only limitations, offline updates, and manager-owned state. A
  read-only inspection of the separate Mod Manager at commit `64be86df`
  found filename/content-hash indexing in `texture_hash_db.py` and
  serial-scoped priorities in `load_order_manager.py`; neither establishes
  release-aware manifest matching. No Mod Manager code was changed or consumer
  acceptance run. The current portable exporter does not export a list of
  images or paths. Schema v21 adds independent local-version notes, provenance,
  and confidence. The existing version-review window can edit and inspect those
  fields alongside organized/unorganized dump and active/inactive/backup/WIP
  classifications. Stale version snapshots and available-file signatures are
  rechecked before the transactional save; existing records migrate with empty
  notes/provenance and unknown confidence. Manifest v1 now optionally shares
  these fields plus version review status and folder organization/location
  classifications, while imported versions remain unavailable placeholders.
  Local paths, availability, installation state and image data remain private.
  The updated five-test fixture and 19 version-classification regressions pass;
  the SQLite catalog class also passes 127 tests. Native Tk/Windows acceptance
  and actual Mod Manager consumer acceptance remain unverified.
- A representative v1 manifest is generated by the production exporter from
  the checked-in seed and synthetic catalog metadata. It adds cross-release
  and cross-target shared hashes, nested entities and usage classifications,
  large LOD families, and an intentionally unresolved family order. The
  accompanying producer/importer tests are not Mod Manager acceptance. Local
  source PNG/DDS version metadata and per-field entity name, description and
  tag provenance/confidence are now representable without inferring
  confirmation from the entity-level status. The actual Mod Manager consumer
  and reviewed update flow remain unimplemented and unverified.
- Community merges now offer complete LOD-family conflict review: compare
  existing/incoming membership, order, shared documentation and member
  annotations; choose either side or manually compose and order mapped members.
  Local previews are loaded on demand and bounded. The merge transaction
  validates both family signatures, exact release/mapped target identities,
  and the reviewed membership before applying all choices atomically; stale or
  invalid evidence rolls back the merge. Linux/Xvfb rendered-dialog coverage,
  all 129 SQLite catalog tests, and the scan/recognition suites passed. Native
  Windows and separate Mod Manager acceptance remain open.
- LOD family review now supports editable per-member role and usage-context
  annotations, distinct from shared family notes and individual texture
  documentation. Existing member associations and their metadata are retained,
  and annotations travel in portable association metadata. Exact release
  constraints, manual ordering, and undo/redo remain in place. Membership in
  another family is not silently removed when adding a member. The comparison
  layout gives local previews more room and separates overlapping actions.
  Family-only notes do not change the association's classification fields.
  Interactive resolution of conflicting family orders during community
  merges now uses the reviewed mapped texture identities and the transactional
  safeguards described above; conflicting metadata is never silently
  overwritten. A populated 1120×992 light-theme LOD view was inspected under
  Linux/Xvfb with both local previews. The subsequent responsive layout work
  is described below.
- The LOD candidate table and comparison previews remain visible at 720px
  height, while shared documentation is independently scrollable and follows
  keyboard focus during resizing and toolbar reflow. Shared notes are now
  multiline; member notes and individual texture documentation remain separate.
  Long candidate evidence has horizontal scrolling, family/member lists have
  vertical scrollbars, and spinboxes follow the active light/dark theme.
  Populated 1120×720 LOD views were inspected in both themes under Linux/Xvfb;
  the 850×640 minimum layout and focus visibility were also exercised.
  Divergent LOD orders during community merges are now resolved through the
  complete-family review using the merge transaction's reviewed texture/entity
  identity mappings; matching filenames or visual hashes alone never establish
  membership.
- Hierarchical folder suggestions recognize additional exact aliases and
  explain their descendant role evidence. Conflicting descendant roles no
  longer produce an arbitrary single-role suggestion. These remain unconfirmed
  hints, not visual identification of a character or location.
- Staged scan review now offers an explicit visual-category suggestion action
  for a selected newly discovered replacement target. It fingerprints only
  after the exact game/release is uniquely resolved, compares against a
  bounded set of confirmed examples from that same release, and returns
  transient review-only category hints without paths or image data. Ambiguous
  releases and unavailable local images yield no suggestions.
- Review Center visual-category evidence now identifies the exact confirmed
  same-release example and replacement target that supported the score, with
  a one-click route to that catalog texture. Example evidence is bounded,
  path-free, and revalidated before category confirmation; the similar
  appearance does not establish entity identity.
- Synthetic manifest-v1 tests now exercise distinct release/target identities
  with matching hashes, category and role associations, unknown optional
  fields, path/byte exclusion, and rollback on invalid metadata. This is not
  acceptance by the separate Mod Manager.
- The incomplete Review Center `test_app` fixtures now model an in-memory
  catalog and supply the review controls' state; their original assertions
  remain intact. The complete `test_app` module passed 234 tests under
  Linux/Xvfb before the final LOD layout adjustment, without Tk finalizer
  warnings in that run. Other lifecycle warnings and broader suite/native-platform
  acceptance remain open.
- The 14 reported catalog-identity recognition fixture errors were reproduced
  and corrected by initializing local-directory and scan controls in partial
  application fixtures and using the current immutable scan-worker options and
  result shape. The original identity and worker-snapshot assertions remain.
  A combined Tk-enabled recognition run passed 148 tests. Native Windows and
  real folder-tree acceptance remain open.
- Selected Review Center catalog corrections for folder source, generated
  description provenance, and evidence rejection now run on a background
  SQLite writer for file-backed catalogs. The reviewed rows and folder rules
  are rechecked before commit; cancellation during processing or undo-capture
  transfer rolls back the entire batch. Row-delta undo is streamed in bounded
  batches to the main connection before commit, and Undo/Redo still rejects
  divergent data. The shared activity strip shows progress and cancellation;
  the result reports updated or already-matching textures, or rejected
  evidence counts. Correction buttons now explain their effects, and Return
  opens the selected texture from the queue. In-memory catalogs retain the
  existing synchronous path.
- Semantic-folder and image-content confirmation, correction, and rejection
  now use the same cancellable writer/streamed-undo boundary for file-backed
  catalogs. Folder suggestions are re-fetched for the reviewed root, page,
  rules, and evidence; corrected categories persist rejection of the original
  folder evidence. Image evidence fields are rechecked before the category-only
  decision. In-memory catalogs retain the existing synchronous path.
- Filtered conflict decisions now move the bounded write transaction off the
  Tk thread. The writer rechecks each target's current identity/hash signature,
  version bound, and undecided state; cancellation or stale evidence rolls back
  the entire batch. Undo deltas are streamed in bounded batches, and the
  workspace exposes progress and cancellation before stale-safe undo/redo.
  Selected single-target decisions remain synchronous.
- The reported manual-cover test fixture omission is fixed by initializing
  `_cover_thumbnail_deferred`; cover assignment behavior and assertions are
  unchanged. Tk-thread shutdown waits for save/query/background SQLite workers
  are now bounded, and temporary working directories are cleaned only after
  surviving readers/savers exit. A stalled-query shutdown regression passed.
  Intermittent Tk finalizer warnings remain open. These changes complete the
  identified background Review Center operations, not the broader workspace
  overhaul. External Mod Manager interoperability, native Windows, and
  real-catalog acceptance remain open. Local favorites and recent paths were
  not changed.
- LOD-family members can now be manually reordered in the editor using buttons
  or Alt+Up/Alt+Down. The order is stored on each exact texture association,
  survives undo/redo, portable manifest round-trips, and same-order catalog
  merges, and remains release-scoped. Legacy families retain their size-based
  order; partial order metadata preserves ranked members and appends unranked
  members by size, while duplicate/malformed positions fall back safely. The
  editor describes the default highest-detail-to-lowest-detail direction.
  Image-suggestion generation is now registered with SQLite background-task
  shutdown, interrupted on close, and reports cancellation rather than failure
  when SQLite stops cooperatively. Focused fingerprint/manifest and rendered
  LOD/worker regressions pass under Linux/Xvfb. Conflicting manual orders from
  separate catalogs remain explicit merge conflicts; field-level resolution,
  native Windows, and populated-catalog acceptance remain open. A broader
  `test_app` exploration found a misplaced correction-button update inside
  legacy export; it was moved back to Review Center selection handling, and
  the focused legacy catalog tests now pass. The earlier broad run is not a
  full-suite pass.
- Community merge confirmation and completion now summarize explicit
  encyclopedia field choices by field, including keep-existing, use-incoming,
  and combine counts; fields without a choice are called out as retained.
  Texture workspace status now distinguishes an empty catalog from a populated
  catalog with no current matches and points users to Clear filters without
  changing their search. Focused Xvfb tests passed; platform and real-catalog
  UI acceptance remain open.
- Scan recognition review now navigates a successfully committed texture to
  its saved entity and location associations (including atlas-region links),
  direct texture categories, its texture documentation, and LOD review.
  Links are paginated, labeled with confirmation status, rechecked before
  opening, and disabled for ambiguous or stale scan decisions. Category links
  open the texture collection for the exact release; folder guesses are never
  treated as associations. The review dialog has a resizable evidence/table
  split, horizontal and vertical scrolling, reflowing navigation, and themed
  evidence text. Closing or destroying the dialog closes its temporary review
  database. Populated 760×650 light/dark Linux/Xvfb layouts were inspected.
  Fifty focused scan/evidence/GUI tests and 54 recognition/identity tests
  passed; intermittent Tk finalizer warnings still occurred. Atlas-only
  category links, native Windows/DPI, large per-texture association lists,
  and the wider workspace overhaul remain open.
- The conflict-review workspace now separates filters and decision controls
  into readable rows, provides horizontal scrolling for both result tables,
  and supports copying selected rows. The texture inspector improves
  narrow-window controls, documentation actions, theming, and keyboard access.
  Guided PCSX2 setup now has a scrollable layout, adaptive text wrapping,
  keyboard shortcuts, selectable diagnostics, and clearer scan/path help.
  Focused Linux/Xvfb coverage exists; native Windows, real-catalog use, and
  the remaining application-wide workspace overhaul still need validation.
- The contribution comparison and import preview show contributor remappings
  and collisions. A new review dialog lets users assign collision-free IDs to
  incoming contributors; its read-only SQLite plan validates collisions across
  both catalogs before any backup, and the merge transaction rechecks the map
  before preserving revision/entity attribution. Incoming path-shaped IDs are
  redacted in the dialog. Cancellation or invalid mappings leave both catalogs
  unchanged. Changed-catalog and active-scan guards still invalidate stale
  previews. Portable v1 imports continue to disregard incoming local paths and
  timestamps; actual Mod Manager interoperability and native Windows workflow
  validation remain open.
- SQLite folder scans now batch metadata-only discoveries into a disposable
  temporary SQLite staging file, separate from the authoritative catalog and
  existing integration spool. The non-modal Live scan discoveries browser
  searches and filters SQLite pages, refreshes in batches, and presents a
  viewport-lazy thumbnail grid or table, adjustable thumbnail size, and
  paginated release cards with local PCSX2 covers and staged counts. It distinguishes
  uncommitted rows, identity conflicts, possible duplicate targets, and
  unconfirmed folder evidence; counters include processed/skipped files,
  staged rows, release identities, dump/organization/replacement/backup/WIP
  counts, conflicts, duplicates, review counts, and transactional matching
  progress. Folder-derived category/entity/role and
  usage-context suggestions use the existing suggestion engine and remain
  explicitly unconfirmed. Exact folder evidence also distinguishes organized
  dumps and backup/WIP replacement locations. Staging does not change manifest
  v1 or catalog commit/rollback behavior. Focused staging, scan, recognition,
  identity, and GUI tests passed under Linux/Xvfb; see
  `docs/REAL-WORLD-TESTING.md` for the exact run and remaining lifecycle limits.
  Safe exact-release resolution enables applicable release-scoped semantic
  hints, and bounded read-only catalog evidence can identify exact targets,
  known versions, possible competing replacements, and review-only LOD
  candidates when sufficient evidence exists. Ambiguous or incomplete
  identities remain unconfirmed. After integration, the scan review can open
  the committed texture, game overview, or game encyclopedia, as well as saved
  texture and atlas entity links and direct texture categories.
  Native Windows validation, real-catalog acceptance, and the remaining
  cross-workspace overhaul remain open.
- Monitoring adds release-scoped LOD review for a uniquely resolved event,
  clearer event labeling and filter help. Catalog switches update the selected
  details and selection survives changing outcomes. Twenty-four monitoring
  tests passed under Linux/Xvfb; real-catalog and Windows testing remain open.
- Conflict review now offers an explicitly confirmed filtered snapshot of up
  to 25 undecided groups, skipping unknown hashes and groups with more than
  32 versions. Snapshot reads and the bounded decision transaction run on
  separate SQLite workers. The write rechecks current signatures, version
  bounds and existing decisions, streams undo deltas, and supports cancellation;
  selected-target checks remain synchronous. Focused headless worker tests now
  cover commit, hash-stale rollback, cancellation after capture, and undo.
  Native Windows, large real catalogs, and populated GUI responsiveness remain
  unverified.
- Local-version classification workers no longer retain their Tk review
  window during file verification; destruction cancels the polling callback
  and removes the variable trace. Real-Tk focused checks passed. A combined
  GUI run still aborted with cross-thread Tcl finalization, so the broader
  lifecycle defect remains unresolved.
- On committed checkpoint `67d9174`, Linux/Xvfb with Pillow 13 passed 24
  focused monitoring, encyclopedia-card and Tk-cycle cleanup tests, including
  rendered monitoring workspace interactions. This is not a full-suite or
  native Windows lifecycle result.
- Folder recognition now treats additional explicit organized/organised
  texture-dump labels consistently with existing dump labels. Conflicting
  organization evidence remains unresolved for review. Four focused folder
  and serial tests passed; broader real-folder acceptance remains open.
- Mixed scan batches now compare each staged record's own target filename
  during exact-match and conflict lookup, rather than reusing the final
  staged filename. A focused regression covers recognized, conflicting and
  new targets in the same batch.
- Catalog comparison now previews contributor-ID remapping and collisions;
  comparison and merge use the same attribution mapping plan, and unsafe
  collisions were previously rejected. The follow-up adds interactive mapping
  for those collisions and passes explicit choices into the same atomic merge.
  The focused community GUI tests and 23 merge-focused database tests pass
  under Linux/Xvfb. External manager interoperability remains open. Portable
  manifest v1 was not changed.
- Monitoring now retains each file's own recognition outcome, evidence and
  review destination instead of replacing all results with the last event's
  batch status. Workspace initialization, cancellation reporting and
  shutdown-time capture cleanup were also corrected. Eight focused headless
  monitoring/scan tests passed at that checkpoint. LOD navigation and
  subsequent monitoring GUI tests are described above; broader event
  explanations and real-catalog acceptance remain open.
- The earlier proposed synchronous full-queue operation was not retained;
  the bounded filtered snapshot described above is a partial alternative.
- A targeted Linux/Xvfb checkpoint investigation found that thumbnail workers
  decode image data without creating Tk images; Tk image creation occurs in
  the UI polling callback. Shutdown uses bounded joins, and the reported
  cross-thread abort's cause is still unproven. The Tk-cycle cleanup and
  encyclopedia-card tests passed in a targeted run with the pinned Pillow
  version; this does not establish full-suite or Windows lifecycle stability.
  The same checkpoint run exposed monitoring workspace initialization and
  per-file status regressions; see the implementation notes below for fixes.

## Application-wide UI, GUI, UX and responsive layout overhaul

This milestone improves the existing Tk workspaces incrementally without
replacing SQLite or changing catalog semantics. Encyclopedia milestone 1 now
has entity/category cards and contextual recognition review; native Windows,
real-catalog and application-wide acceptance remain open.

### Finite workspace acceptance checkpoint (2026-12-27)

- [x] Organization workspace: populated previews fit 900×650, 1280×720, and
  1920×1080 in both themes. Controls and action rows reflow; file and folder
  tables retain horizontal scrolling and the dry-run action remains usable.
- [x] Game overview implementation: condensed review counts and scope guidance
  into a two-line summary and reduced outer padding so the review summary and
  its action remain visible in compact windows.
- [x] Game overview visual verification: the populated synthetic journey passed
  at 900×650, 1280×720, and 1920×1080 in light and dark themes. Captures were
  inspected; the 900×650 summary and review action fit above the status bar.
  `test_game_library_ux` passed all 17 rendered tests, including the overview
  visibility assertions at all six size/theme combinations.
- [x] LOD comparison implementation: at the 680-pixel minimum width, version
  names and SHA-256 evidence reflow onto separate rows instead of overflowing
  the comparison window; wider layouts retain the compact side-by-side rows.
- [x] LOD comparison visual verification: inspected 680×480 light/dark captures.
  Seven rendered inspector-UX tests passed at 680×480 and 1400×900 in both
  themes, alongside 21 inspector GUI regressions.
- [x] Main SQLite GUI workflows: 128 Linux/Xvfb tests passed, including game
  overview, encyclopedia, gallery/inspector, Review Center, scan staging, and
  deferred staging/review cleanup.
- [x] Specialized GUI workflows: 99 tests passed across monitoring, inspector,
  version/LOD review, reverse-image search, community sharing, and folder
  rules; 7 guided-setup tests and 25 backup/integrity tests also passed.
- [x] Game-library table and controls were rechecked at 900×650, 1280×720, and
  1920×1080 in both themes. Its toolbar uses three columns in the compact
  layout, and its table exposes a horizontal scrollbar only while columns
  overflow. The populated entity-card journey was also rendered and inspected
  at all six size/theme combinations.
- [x] Review Center queue layout now prioritizes texture and game identity and
  narrows column widths with the available table space. Populated light/dark
  captures were inspected at all three target sizes; the full set of columns
  remains reachable by horizontal scrolling. The focused acceptance test also
  checks queue details, preview, count and action visibility.
- [x] Current focused regressions passed: 17 game-library/encyclopedia tests,
  53 Review Center tests, 4 gallery/inspector integration tests, and 2
  inspector/atlas tests, plus the populated Review Center six-layout matrix.
- [ ] Run native Windows/DPI and real-catalog acceptance; inspect all
  secondary workspaces at each target geometry and rerun the complete suite.
  The historical Tk cross-thread/finalizer root cause remains unproven.
- [ ] Continue the remaining workspace checkpoints individually; the synthetic
  cross-workspace journey does not establish complete acceptance for every
  workspace or dialog.

### Workspace accessibility follow-up (2026-12-28)

- [x] Community databases: make long privacy, format, and merge guidance
  vertically scrollable while pinning the compare/import/export toolbar and
  Close action. Keyboard and wheel scrolling work; the dialog now supports a
  520×320 minimum. Rendered assertions cover 520×320 and 900×650, 1280×720,
  and 1920×1080 in light and dark themes.
- [x] Atlas annotation: size the initial dialog to available screen bounds,
  wrap actions into two rows, and put metadata in a keyboard- and
  wheel-scrollable panel. Region, category, and entity lists have independent
  scrollbars. Tests verify drawing/region behavior and that bottom save
  controls are reachable at 900×650; populated captures were inspected at all
  three requested geometries in both themes.
- [x] Live Monitoring: shorten the clipped directory table heading to
  “Content type” and verify a selected activity's release/path details and
  contextual controls at 900×650 in both themes. Populated captures were
  inspected at all three requested geometries in both themes; directory/event
  tables retain horizontal scrolling for long paths.
- [x] The focused community, inspector/atlas, and monitoring GUI suites passed
  62 tests under Linux/Xvfb after the changes; `compileall` and
  `git diff --check` passed.
- [ ] Native Windows/DPI, real-catalog, and remaining workspace acceptance
  remain open; these synthetic Linux captures do not establish full
  application-wide acceptance.

### Inspector evidence and Review Center actions (2026-12-28)

- [x] Reorganize the texture inspector around persistent local-version and
  image/source evidence, a larger responsive preview, always-visible
  documentation/LOD/version actions, collapsible documentation and usage, and
  collapsible advanced identifiers. Preserve folder hints and recorded
  workflow state.
- [x] Keep Review Center confirm/reject actions disabled for image suggestions
  whose current status is not `suggested`; the decision handler repeats the
  eligibility check before opening the confirmation flow.
- [x] Inspect populated synthetic inspector screens at 680×480 and 1000×760 in
  simulated light and dark themes. A compact 680×480 preview remains visible
  with the documentation and advanced sections collapsed.
- [x] Pass 110 focused inspector, Review Center, version-review, and
  release-review tests under Linux/Xvfb, including rendered resize/theme and
  rejected-suggestion cases.
- [ ] Continue the broader encyclopedia/gallery visual redesign and remaining
  workspace consistency work; native Windows/DPI and real-catalog acceptance
  are still outstanding.

- [ ] Establish consistent, accessible visual styles and light/dark themes
  across workspaces, dialogs and classic widgets.
- [ ] Make navigation, game/release/category/entity browsing, gallery cards,
  comparisons and inspector details cohesive and responsive.
- [ ] Continue improving Review Center contextual actions, keyboard access,
  onboarding, settings and empty/error guidance.
- [x] Put game-library release titles and serial/region/revision/CRC ahead of
  cover art; wrap coverage metrics and size cards for the selected portrait
  cover size.
- [x] Group game-library size, missing-cover and documentation filters and
  reflow them at narrow widths; label the documentation filter and explain
  that its counts are catalog metadata, not total game coverage.
- [x] Keep texture filenames visible on main-gallery cards and add one batched,
  page-bounded local-version summary that distinguishes organized/original
  dumps from active, inactive, backup, and work-in-progress replacements;
  clearly qualify suggested and unverified workflow evidence.
- [x] Identify original/replacement sides and recorded workflow in version
  comparisons, and keep overlay previews fitted to narrow canvases without
  changing zoom when switching layouts.
- [x] Render populated local-version gallery cards in light/dark themes at
  128px/320px thumbnail sizes; pass the focused comparison and application
  GUI regression suites on Linux/Xvfb.
- [x] Surface SQLite scan discoveries through a separate disposable staging
  store and non-modal paginated browser with local lazy previews, live
  statistics, exact folder-state evidence, and unconfirmed semantic hints.
- [x] Index root-relative observed scan folders in staging and browse them as
  SQLite-paginated facets. Folder filtering composes with release, source, and
  text filters, includes nested descendants without prefix collisions, and is
  kept distinct from catalog folder labels and semantic suggestions.
- [x] Generate image-category suggestions for the current filtered staged page
  (maximum 50), limited to provisional exact-release new targets. Keep confidence
  and evidence per item, report per-record progress, allow cancellation, and
  invalidate in-flight/results when the browse scope changes; suggestions stay
  transient and do not modify staged or confirmed catalog data.
- [x] Extend exact folder aliases for dungeon/area locations, interior and
  exterior contexts, additional materials, texture-map roles, and body-part
  roles. These remain medium-confidence review hints and do not overwrite
  authored classifications or infer exact entity/target identity.
- [x] Run 141 focused backend recognition/staging tests (9 skipped) and all
  9 populated Linux/Xvfb live-scan GUI tests. The folder browser was exercised
  with 65 staged files, nested paths, release composition, and light/dark
  themes; native Windows, real-catalog, and broad workspace acceptance remain
  open.
- [x] Verify the later batch-recognition increment with 11 rendered live-scan
  tests, 59 scan staging/evidence/recognition tests, 94 fingerprint/recognition/
  staging tests, and 112 application SQLite GUI integration tests under
  Linux/Xvfb. Broader suggestion types and durable decisions for staged
  suggestions remain open.
- [ ] Continue the remaining encyclopedia, gallery/inspector, Review Center,
  monitoring, reverse-image search, community-sharing and Settings UI work;
  validate populated workflows in both themes and at narrow window sizes.
- [x] Explain same-release visual-category match examples in Review Center and
  navigate directly to the still-confirmed exact target record.
- [x] Resolve unsafe contributor attribution collisions interactively before
  backup, revalidate the complete mapping, and preserve revision/entity
  attribution through the atomic merge.
- [x] Summarize user-selected encyclopedia field-level merge choices in both
  the final confirmation and completion report.
- [x] Distinguish an empty texture catalog from an active search/filter with
  no matches and point to Clear filters without resetting the current scope.
- [ ] Verify portable database interoperability with the separate PS2 Texture
  and Mod Manager using representative real contributions.
- [x] Complete the identified eligible bulk Review Center operations without
  blocking Tk; review-dialog destruction and cancellable asynchronous history
  replay have focused worker-cleanup coverage. Intermittent cross-thread Tk
  finalizer warnings remain unconfirmed on native Windows.
- [x] Add a guided setup workflow with PCSX2 profiles, custom configuration
  discovery, editable effective-directory overrides, path diagnostics, and a
  recommended first-scan flow.
- [x] Keep up to 12 validated recent local directories in workspace-only
  preferences; provide configured/recent quick access in guided first-scan
  setup, and open scan, monitored-directory, and texture-file pickers at a
  useful configured or recent location.
- [x] Add up to 50 persistent labeled local-directory favorites with pin,
  rename, copy-path, unpin, and unavailable-drive indicators. Keep them local
  to workspace preferences, offer configured and favorite directories as
  guided-setup shortcuts, and use existing native file dialogs with sensible
  favorite/recent initial-directory fallbacks.
- [x] Run metadata-only gallery bulk edits in a background SQLite transaction
  with bounded identifier/progress queues, responsive cancellation and
  rollback, streamed undo capture, and stale-safe undo/redo. Prevent database
  switching or application shutdown until the operation finishes.
- [x] Reorganize image inspection around readable version/image details,
  expandable documentation and advanced identifiers, and connect documentation
  editing and LOD review to the selected texture.
- [x] Group Settings actions into appearance/layout, PCSX2, scanning,
  recognition, fingerprinting, gallery, performance, storage, backups and
  community-sharing categories; persist PCSX2 paths and page size.
- [x] Explain reverse-search scopes with no indexed candidates and offer
  cancellable scoped fingerprint generation followed by an automatic search
  refresh.
- [x] Keep scan/fingerprint work visible across workspaces and include
  cancellable monitoring recognition and texture-organization progress in the
  shared activity strip.
- [x] Preserve per-job progress in the shared activity strip and let users
  select the exact concurrent operation targeted by cancellation.
- [x] Include automatic local SQLite backups in the shared activity strip,
  clearly mark that they run to completion, and remove their activity on success
  or worker-start failure.
- [x] Filter monitoring history by event, status, and path/details; retain event
  selection across refreshes and review the selected queued file.
- [x] Apply organization search within selected-texture and local-directory
  scopes in SQLite before pagination, with accurate filtered counts.
- [x] Resolve ambiguous organization previews by selecting a generated
  destination candidate; keep execution disabled while included files still
  need review.
- [ ] Unify remaining background jobs and complete native validation of
  multiple PCSX2 installations, manual overrides, and guided first scans.
- [ ] Investigate Tk thread lifecycle warnings and the full-suite monitoring
  teardown stall; retain all existing test assertions.
- [x] Bound GUI-thread joins during shutdown and defer SQLite working-directory
  cleanup until any surviving readers or savers finish; retain investigation
  of intermittent Tk finalizer warnings.
- [ ] Inspect populated layouts and capture screenshots in both themes at
  1280×720 and 1920×1080, plus narrow windows; verify native Windows DPI and
  real-catalog workflows before release.

Initial connected improvements: the Review Center has a more compact visual
hierarchy, separately arranged search controls, horizontal table scrolling,
a scrollable selection inspector, and collapsible secondary review tools.
Its status and paging controls remain visible in the reviewed layouts. Accent
buttons use higher-contrast backgrounds and readable disabled styling in both
themes. A persistent activity strip exposes scan/recognition progress and
cooperative cancellation while navigating between workspaces. The strip now
also covers monitored-file recognition and texture organization; remaining
background operations still need unified progress.

The game library now presents title and exact release identity before portrait
art, including executable CRC, with wrapped coverage statistics and cards tall
enough for the selected cover size. Cover-size, missing-cover and documentation
filters stay grouped and reflow instead of clipping the documentation picker.
Eight focused Linux/Xvfb library and release-view GUI tests passed, including a
900×650 layout and a maximum-size rendered cover. This improves the library
only; native Windows/DPI, real PCSX2 covers and application-wide narrow-window
acceptance remain open.

Synthetic Linux/Xvfb Review Center screenshots:
[1280×720 light](https://github.com/user-attachments/assets/b9d96a87-5227-49e5-9e8e-26ca5b51c100),
[dark](https://github.com/user-attachments/assets/d392eb31-764d-4a47-a01e-37521cb6ac08);
[1920×1080 light](https://github.com/user-attachments/assets/0dc15b54-8ec2-4582-bc3e-93919b606fc4),
[dark](https://github.com/user-attachments/assets/e661f275-d8c9-4eb3-bb93-899d9a9aacd5);
[900×650 light](https://github.com/user-attachments/assets/dfe04c61-1af7-43ef-9891-6bc4f51ed1f1),
[dark](https://github.com/user-attachments/assets/e88d5afc-7ce8-4762-90e3-254c31f32db5).
These screenshots do not establish native Windows or real-catalog acceptance.

Toolbar reflow idle callbacks are now owned and canceled on widget destruction;
a rendered regression covers that lifecycle. Monitoring GUI tests now perform
normal application shutdown and collect Tk objects on the main thread. A
previously failing 84-test combined GUI sequence subsequently passed without
the destructor warnings or atlas image-worker timeout; the full Xvfb suite
passed 773 tests with one `invalid command name ... update` warning. The
previous monitoring hang did not recur, but its cause and the remaining Tk
warning are not established. Broader workspace redesign, fingerprinting/
other-job progress, Windows DPI and real-catalog testing remain open.

The next slice improves gallery card hierarchy, source and variant labels,
keyboard selection and copying; unconfirmed associations are not counted as
documented. The game library table gains an explicit open action and keyboard
opening, and overview navigation identifies the selected release. The image
inspector supports choosing any two local versions to compare and refits images
when resized. The activity strip also shows fingerprint generation and
monitor-triggered fingerprinting with cooperative cancellation. Organization
and monitoring recognition now share the activity strip. Other background
jobs, complete hierarchy/navigation redesign and real-world
acceptance remain open. The Linux/Xvfb full suite passed 797 tests; a
separate focused run stalled during Tk teardown, so lifecycle stability
still requires investigation.

The guided setup workflow now combines effective installation profiles and
custom `PCSX2.ini` discovery with editable cover/texture directory overrides,
including redirected and external paths. It reports missing, unreadable,
empty, and non-writable paths distinctly, preserves multiple configuration
profiles in local workspace preferences, and starts the existing cancellable
scan only after explicit user confirmation. The texture inspector now keeps
version/source, dimensions and transparency prominent, places documentation
and classification in a collapsible readable panel with edit/refresh and LOD
actions, and keeps release/target/version IDs and copyable hashes behind a
collapsed advanced-details section. The shared activity strip also reports
monitor-file recognition and organization progress with operation-specific
cancellation. Focused source regressions were added; native Windows/DPI and
rendered GUI acceptance remain pending.

The monitoring activity table now supports event, status, and text filters,
keeps its selected event through refreshes, and directs review to that event's
queued file instead of an unrelated next item. Concurrent background jobs keep
their individual progress visible and expose a selected cancellation target.
Organization search for selected textures and local directories now filters
and counts the complete scoped result in SQLite before paging. Focused
organization regressions pass; the new GUI regressions are present but could
not run in this environment because Tkinter is unavailable.

Ambiguous physical-organization previews now retain subsequent hierarchy
rules and show combinations of the conflicting metadata associations, rather
than suggesting incomplete paths. Explanations identify the ambiguous rules;
duplicate associations are collapsed and previews are limited to 64 candidate
destinations per file. A user must still explicitly resolve an ambiguous
destination before execution. The 25 focused organization backend tests pass;
rendered and native Windows acceptance of this slice remain open.

The standalone local-version conflict review now explains its evidence and
decision choices, clears stale version selections when the selected group or
filter changes, and disables decisions and paging while a new page loads.
Failed page loads also clear stale groups and prompt for a refresh.
Its focused Linux/Xvfb suite passed 26 tests. This does not yet consolidate
every review type or provide universal bulk undo/redo; native Windows
acceptance remains open.

The encyclopedia supports editing entity documentation status, documenting a
selected linked texture, and paging explicit texture and atlas-region entity
associations. Its current search-card view supplies release-scoped local
examples for character, creature, object, building and location entity types,
with hierarchical texture counts, documentation status, source/version and
LOD indicators. A paginated category-card view shows representative local
examples, direct texture/entity/nested-category counts, and opens the existing
release-scoped texture collection. Entity and category cards reuse the
viewport-bounded thumbnail queue/cache and the thumbnail-size control; list,
hierarchy, and card views remain available.

The selected linked-texture evidence panel presents the catalog folder label,
source kind, image-category evidence, and semantic-folder suggestions with
editable category/entity/type/role/usage fields. Confirm/correct/reject works
on multi-selection, persists rejection and correction exceptions in SQLite,
and participates in catalog undo/redo. Folder-derived entity and usage hints
remain review evidence until explicitly confirmed. The hierarchy continues to
provide direct release/category/entity browsing and explicit parent/related
entity navigation; examples are evidence, not identity claims. The 35-test
semantic-folder suite, 117-test database suite and 25 portable-scope helper
tests pass (142 combined). New GUI regressions are present but skipped
here because Tkinter is unavailable. Native Windows, populated real-catalog,
theme/DPI, and full GUI acceptance remain outstanding.

The local-version inspector and review table now distinguish recorded workflow
state and its confirmation status from folder-name hints. The inspector's
collapsible sections now use a valid ttk style instead of an unsupported
button option, retain the selected version's hashes, and preserve the initial
documentation until refresh is requested. Nineteen focused inspector and
version-review GUI tests passed on Linux/Xvfb; Windows acceptance remains open.

Selecting a release-scoped encyclopedia hierarchy category or nested entity
now shows a lazy local example where a bounded best-effort lookup finds an
available associated texture. Missing examples retain a placeholder.
Fifteen focused hierarchy/query tests passed. These are examples rather than
proof of identity; full coverage, image/folder recognition evidence, and real
catalog and Windows acceptance remain open.

The community hub continues to explain manifest metadata, attribution,
conflict review, and the difference between a shareable manifest, private
backup, and comparison report. Portable export now asks the user to choose
selected textures, current release/game/folder, or the full catalog, and
previews the included record count and a path-redacted sample before writing.
`portable_manifest_scope_preview` uses the same release/folder scope semantics
as export and does not include images or local paths. The combined 142-test
database and UI-feature suites pass. No manifest schema changed; external PS2
Texture and Mod Manager round-trip acceptance is still required.

The Review Center can apply eligible generated-description and folder-source
corrections to multiple selected records as one stale-checked, undoable
transaction. It preserves confirmed version classifications and disables
mixed or ineligible selections. Selected queue records now open their local
version review directly, and the tools menu exposes the existing missing-file
documentation review. It also supports bulk rejection of the exact current
description/source evidence. Schema v20 stores these local exceptions by
evidence signature, so changed descriptions, folder/filename evidence, or
source suggestions can be reviewed again. Rejection revalidates the evidence
inside a transaction and participates in catalog undo/redo. All 117 SQLite
catalog tests and 30 Review Center queue/count tests passed locally with
Linux/Xvfb and temporary Tk/Pillow dependencies. Other review types and
universal bulk decision coverage remain incomplete.

Following `a884ac3`, the Review Center has separate, searchable SQLite-paged
queues for missing game serials, unavailable preferred images, textures with
no available local versions, alternate available versions, fingerprinted
textures ready for LOD review, and duplicate replacement targets. Selected
rows route serial assignment and file relinking to the exact release/texture;
searchable file-version conflict groups and other contextual actions open
local-version, LOD, duplicate-target, and filename-filtered conflict review.
Missing preferred images now explain whether
there are no available saved versions or an available alternative. These queues
preserve the specialized decisions and identity safeguards of their existing
workspaces.

Image-content suggestions record a signature over the release, file version,
image role, source-file hash, and recognition fingerprints. Confirmation
revalidates that signature against a currently available local file and refuses
stale or unavailable evidence. Reconsideration explicitly regenerates current
fingerprints and suggestions; prior rejection exceptions remain tied to the
rejected signature, rather than suppressing changed evidence. The recompute
operation participates in catalog undo/redo. Review selection/detail handling
also preserves unsaved-detail cancellation, safely switches Encyclopedia
panes, and reports current hierarchy preview evidence.

Focused Linux/Xvfb validation passed 85 Review Center, local-version, conflict,
semantic, image-classification, hierarchy, gallery, and serial-assignment
regressions. These include stale-fingerprint rollback, changed-image
reconsideration, searchable conflict paging, duplicate-target search, distinct
missing-version queues, selected-record serial/relink routing, and the reported
GUI setup/assertion failures. A full Linux/Xvfb suite attempt aborted after
67 tests with a Tcl cross-thread async-handler error, so these are focused
synthetic results, not a full-suite result. Full Review Center consolidation is
**not complete**: conflict candidates now have a searchable, paginated
Review Center source, while their hash-guarded decisions remain in the
specialized workspace. Generated-description and source correction exceptions
are now implemented; universal bulk decisions and queue-level decisions for
every specialized review type remain open. Live Monitoring, community
import/merge interoperability, and broader application-wide UX remain open.
Native Windows/DPI and real-catalog acceptance have not been performed for
these changes.

Earlier Linux/Xvfb runs reported PNG fixture parent-directory errors, empty
Encyclopedia paned-window insertions, an outdated hierarchy-preview assertion,
and a missing-serial selection failure. The test-image helper, pane insertion,
preview assertion, and release-specific serial routing have since been fixed;
the focused regressions above pass. The earlier run is not a full-suite or
Windows acceptance result.

Live Monitoring shows a local preview and per-event source, release, catalog
target, saved-version and entity-link evidence. It directly opens the matched
texture, its saved-version review, or the selected entity in the Encyclopedia;
pending recognition opens its specialized scan review. Navigation requires an
unambiguous path and release match, and changed catalog/file state refreshes
details without repeatedly decoding unchanged images. Aggregate batch outcomes
are not treated as per-file identity. Cancellation before integration discards
the queued capture, and previews lost on catalog changes are retried. Twenty-two
focused monitoring tests passed; richer candidate explanations, broader event
distinctions, Windows and real-catalog acceptance remain open.

The encyclopedia entity workspace now exposes a paginated, searchable-context
parent picker using only explicitly hierarchical relationships. This enables
direct navigation from a selected room/location to its building or other
parent without treating nearby/unrelated links as ancestry; duplicate parent
names retain distinct IDs in the choices. Parent lookup and child expansion
remain bounded SQLite pages. The 109-test Linux/Xvfb encyclopedia and
populated-catalog GUI regression run passed with Tk 8.6 and the repository's
Pillow 13.0.0. This adds contextual parent navigation, not a complete
game/release/category root hierarchy or real-catalog acceptance.

The encyclopedia hierarchy now starts from paginated game identities and
releases when no entity search is active, then expands release-scoped category
branches and top-level entities before following only explicit hierarchical
entity relationships. Category, entity, game, and release pages remain bounded
in SQLite; category-linked textures can open the existing paginated virtual
collection, while selecting an entity opens its linked texture gallery. The
entity view now shows a lazy local representative texture preview, confirmation
status and release-scoped counts, plus game/category/ancestor breadcrumbs.
Existing nested-entity contexts, interior/exterior usage filters, local-version
review and LOD comparison remain connected from that entity workflow. Synthetic
database and Tk regressions cover the new browse path. Representative card
thumbnails, broader responsive workspace improvements, native Windows/DPI
review and real-catalog acceptance remain open.

## Real-world Windows retest follow-up

- Latest user-reported Sly 3 (`SCUS-97464`) testing imported 2,449 textures,
  skipped 2,413 files, created 23 virtual folders, and left all textures
  undocumented. The organized tree includes `characters/Sly` (57 textures),
  `characters/lady cop fox`, `characters/turtle`, `characters/monster`,
  `metal`, `wood`, `stone`, `effects`, `electronics`, `signs`,
  `vehicles/helicopter`, `UI`, and `TBD`. Raw folder paths and hashes replaced
  meaningful encyclopedia organization; fingerprints and cover artwork were
  missing, previews were too small, selecting 250 per page still showed 24,
  and inspector text/layout problems persisted. These observations are
  user-reported, not independently reproduced; see the Sly 3 retest checklist
  in [`docs/REAL-WORLD-TESTING.md`](docs/REAL-WORLD-TESTING.md).
- Synthetic Sly-style folder fixtures now exercise reviewable material,
  object, vehicle, placeholder and character evidence, including persistent
  rejection and release/target distinctions. Windows cover discovery also
  considers redirected Documents, OneDrive and user-profile locations, and
  additional serial/CRC spellings. Neither change establishes real-catalog or
  native-Windows acceptance.
- The main gallery now queries the chosen 250/500 page size and virtualizes
  card widgets through a bounded sliding canvas window; selection and scroll
  navigation are preserved, and previews remain viewport-lazy. Synthetic
  250/500-row GUI regressions pass. An earlier unmapped-canvas Xvfb stress
  attempt failed before virtualization; that setup failure is not evidence
  against the new implementation. Native Windows/DPI acceptance remains open.
- Scan completion separates replacement-excluded, Dumps-only, unreadable,
  invalid, duplicate, and SQLite integration skips. Cancellation errors are
  reported as rolled back only when integration returned the known
  pre-commit `InterruptedError`; a late cancel accompanying another failure
  reports the failure instead of claiming rollback.
- Game overview now supports manually assigning a validated local cover to
  the selected release's normalized serial/CRC filename in the chosen PCSX2
  covers directory. It refuses replacement and keeps artwork outside SQLite.
  Synthetic UI/core checks pass; actual Windows PCSX2 installation discovery
  and artwork refresh remain to be tested on the reported installation.
- Cover lookup now checks exact serial-plus-CRC names across supported image
  extensions before serial-only and title fallbacks, using case-insensitive
  filenames and normalized serial variants. A bounded directory-index cache
  refreshes when directory metadata changes or the user requests refresh.
  The game library, overview, game encyclopedia, and recent-game entries use
  the same local, asynchronous release-specific artwork lookup. Game overview
  diagnostics explain the selected configuration/directory, release serial and
  CRC, chosen fallback, missing directory, and example unmatched filenames.
  Manual assignment and user-initiated downloads remain unchanged. Synthetic
  Linux/Xvfb coverage includes a mixed-case CRC-specific PNG competing with a
  serial-only JPG; actual PCSX2 profiles, external drives, OneDrive, Windows
  filename behavior and real-catalog acceptance are still unverified.
- Cover-thumbnail workers now wait for bounded result-queue capacity rather
  than dropping a completed result and leaving a cover perpetually pending;
  requests deferred by a full queue are retried while their view is active.
  A 47-test focused Linux/Xvfb cover and GUI run passed, followed by 24
  focused cover and worker tests after adding request-queue retry coverage.
  The historical full-suite Tcl cross-thread abort was reproduced on Linux;
  its root cause is not yet established. This worker fix does not establish
  that the Tk lifecycle crash is resolved. A subsequent app-only diagnostic
  run reported an encyclopedia card test failure and stalled before completion.
- An earlier Linux/Xvfb `xvfb-run -a python -m unittest` passed **708 tests**
  after the preceding connected changes. The current Tk-enabled snapshot's
  full-suite attempt is recorded below; the earlier result is not claimed for
  this snapshot.
- [ ] Recheck the Sly 3 scan's skipped-file reasons, folder and documentation
  counts, and recognition suggestions against a copy of the real catalog.
- [ ] Recheck the reported real catalogs and verify native Windows cover,
  review-center, and layout workflows.
- Existing-target reconciliation now has read-only, SQLite-paginated candidate
  and member queries scoped to a single release and matching replacement
  identifier and normalized filename. They surface differing descriptions and
  inferred identifiers without relying on image hashes. Consolidation now
  requires explicit choices for conflicting metadata and preserves local file
  versions, fingerprints, atlas data, associations, categories, LOD
  relationships, search terms, hashes, and contribution revisions. The
  Review Center exposes the transactional merge with undo/redo. Its identity
  remains strict: exact release, replacement identifier, and normalized target
  filename; visual similarity alone never merges records. Candidate discovery
  groups in SQLite but has not been performance-validated on a large catalog.
- Folder suggestions can be searched across bounded keyset pages and counted
  in a cancellable background walk. Accepting a selected hint confirms its
  category and, when present, creates or reuses only an exact-release entity,
  links it to the category, and confirms separate role/usage associations.
  Existing association metadata is preserved; multiple contexts such as
  head and hair remain distinct. Semantic decisions, including rejection, use
  catalog undo/redo. These are confirmed only after explicit review; real-tree
  naming accuracy remains unvalidated.
- Workflow 51847730273 reported three Windows failures: POSIX paths were
  interpreted with Windows separators, the toolbar test checked before native
  resize events were processed, and a dialog exceeded screen bounds by 8 px.
  The path helper now selects pure path flavors, the toolbar regression pumps
  the event loop without weakening its assertions, and dialog placement
  reserves additional space for Windows frame borders. Focused Linux/Xvfb and
  path regressions pass; a native Windows rerun is required to verify them.
- Similarity review filters near-uniform alpha patterns and fingerprint reads
  reject files changed during the read. Legacy fingerprints without pixel
  counts and new fingerprints now classify uniform alpha evidence consistently;
  sparse variable alpha remains usable evidence. LOD scoring uses alpha only
  when informative and retains the separate resize/mipmap warnings.
  `python -m unittest -v test_image_fingerprints` passed 25 tests.
- Encyclopedia collection browsing now exposes **Review versions…** and
  **Compare LODs…** for the selected linked texture. These actions reuse the
  existing per-version classification review and review-only LOD comparison,
  so users can inspect local originals/replacements and likely variants
  without first locating the same texture in another workspace. The toolbar
  reflows at narrower widths. A rendered Linux/Xvfb regression verifies both
  actions target the selected collection record; native Windows and real-catalog
  review remain pending.
- Integrated recognition work now records per-local-version role and workflow
  state, with explicit confirmation in version review and conservative folder
  suggestions. Reverse search ignores uniform-alpha evidence and uses the
  linked local version's current role. Semantic folder review recognizes
  additional structural roles and exact material context. The Review Center
  now has a paginated SQLite-backed queue for documentation gaps, unconfirmed
  classifications, and catalog corrections, plus searchable folder-suggestion
  pages, local previews, background counts, explicit bulk folder decisions,
  rejection persistence, and undo/redo. LOD comparison opens for the selected
  review item. Not every source yet has generalized bulk reject/confirm
  controls; real-catalog accuracy, large-catalog latency, and native Windows
  acceptance remain open. The focused
  Linux command `python -m unittest -v test_texture_coverage
  test_image_fingerprints` passed 37 tests. The Review Center agent separately
  reports 20 passed and 1 Tk-dependent skip from
  `python -m unittest -v test_app.ReviewCenterQueueTests
  test_app.ReviewCenterCountTests test_app.DuplicateTargetMergeActionTests
  test_app.SQLiteWorkingGuiIntegrationTests.test_review_center_table_has_one_standard_copy_binding_per_event`
  using Linux, Python 3.12.3, and headless controllers; no rendered Tk window
  or native Windows validation was performed. Older scan-undo actions
  conservatively refuse undo when confirmed version reviews exist.
- The user-reported Spyro scan exposed that folder/filename suggestions were
  stored in the description field and counted as completed documentation.
  Newly scanned suggestions now carry `description_origin` provenance; the
  overview, game library, target coverage, and gallery status exclude them
  from authored documentation. Editing the description clears the suggestion
  marker. Existing rows from older catalogs are deliberately not rewritten or
  backfilled automatically because their description provenance is unknown;
  explicit review is still required.
- Exact normalized dump-folder recognition now includes “dumps not organized,”
  its British spelling, “unorganized dumps,” and “sorted dumps.” PCSX2 cover
  lookup now tests CRC suffixes against every supported serial spelling.
- A new paginated **Review catalog corrections** tool searches SQLite for
  legacy descriptions that exactly match the existing folder/filename
  suggestion format and for built-in or saved-rule source-kind mismatches.
  Users explicitly mark generated text as a suggestion or apply/reject source
  recommendations; authored descriptions are never replaced. Source changes
  are stale-checked and transactional, update only the current local file
  version, and use catalog undo. Encyclopedia navigation is now directly
  available in the sidebar and settings are grouped by purpose.
- Fingerprint generation can now be opted into after successful scans from
  both the Review & identification settings menu and the generation dialog.
  It reuses the existing background bounded-batch worker, progress reporting,
  and cooperative cancellation.
- Offline image-content suggestions now use existing per-version fingerprints,
  dimensions, alpha/color/pattern evidence, exact folder labels, and a bounded
  set of confirmed examples from the same release. The classifier emits
  explainable heuristic category rankings only; folder-derived entity, role,
  and usage hints remain evidence and are not auto-confirmed. SQLite schema 19
  persists review state without image bytes or local paths. The Review Center
  can generate suggestions over fingerprinted records in cancellable pages,
  search and preview them, then explicitly confirm or reject with persistent
  decisions and undo/redo. A separate opt-in can suggest categories for local
  versions under a successful scan's resolved root after auto-fingerprinting;
  rerunning is safe because completed fingerprints and decisions are preserved.
  `Diffuse` and
  `Albedo` folder labels now suggest a texture role rather than incorrectly
  becoming a usage context. Linux core validation passed 241 tests with 4
  Tk-dependent skips, including database, semantic-folder, fingerprint,
  scan-recognition, PCSX2 discovery, and headless Review Center regressions.
  Rendered GUI, real-catalog confidence, large-catalog latency, and native
  Windows acceptance remain open.
- PCSX2 setup can inspect supported local configuration roots or a selected
  `PCSX2.ini`, show effective texture and cover directories, and retain
  explicit manual overrides. Folder browsing can start at an existing
  configured texture directory. Discovery is read-only; synthetic tests do
  not establish behavior on the user's Windows installation.
- Settings now separate appearance/layout, PCSX2 configuration, scanning,
  recognition, fingerprinting, gallery behavior, performance, storage,
  backups, and community sharing. Page size and bounded, NUL-free PCSX2
  cover/texture paths are restored from workspace preferences; the Settings
  page-size radio choice stays synchronized with the toolbar. PCSX2
  re-detection preserves a selected configuration by config path, matches
  initial selections on both effective directories, distinguishes installations
  sharing cover paths, and leaves manual overrides untouched during re-detection.
- Reverse image search now explains when its selected scope has no indexed
  fingerprints and opens the existing cancellable generation workflow. It
  reruns the local search after generation, and the integration regression
  verifies that a previously empty search finds the newly indexed candidate.
  `xvfb-run -a python -m unittest -v test_workspace_preferences
  test_reverse_image_search_gui` passed all 14 focused tests. This does not
  complete the broader inspector, setup wizard, or secondary-workspace
  overhaul. The full `xvfb-run -a python -m unittest` run passed all 803 tests;
  two Tk `Variable.__del__` main-thread warnings were emitted during the run
  and remain for the existing lifecycle investigation.
- Responsive-layout follow-up addressed wrapped gallery metadata, inspector
  action labels, game-library/overview controls, encyclopedia filters, and the
  nested linked-collection toolbar. The latter stacks its toggle and narrows
  usage/role pickers below 540 pixels, then restores full labels and widths at
  wider sizes; a GUI regression covers both states. `test_app` passed all 160
  tests at default, 900×650, and 1280×720 Xvfb geometries. The complete
  `xvfb-run -a python -m unittest` suite passed **653 tests**. Populated
  screens were also reviewed at 1280×720 and 1920×1080 and synthetic Tk
  scaling 1.0, 1.25, and 1.5. These Linux checks do not replace native Windows
  DPI validation.
- Semantic folder suggestions now recognize an explicit set of role-folder
  labels (for example, `Head`, `Wall`, or `Lightmap`) and show them alongside
  category/entity evidence. Creating a suggested entity or associating an
  existing exact-release entity carries a selected role and usage context as
  suggested documentation, and only rows with compatible entity evidence are
  associated; category-only selections are excluded. This does not promote the
  association to confirmed or replace an existing association.
  Catalog-correction, semantic-folder, and fingerprint-settings action
  toolbars share a narrow-window reflow helper.
  `xvfb-run -a python -m unittest -v test_semantic_folder_review` ran 25 tests:
  21 passed and 4 Tk-dependent GUI tests were skipped because Tkinter is
  unavailable in this runtime. The non-GUI role inference regression passed,
  but the newly added toolbar and updated dialog-interaction regressions still
  need a Tk-enabled run.
- The preceding source/location review derived display-only state from exact folder
  components: organized versus unorganized dumps, plus backup, WIP, active,
  and inactive replacement locations. Conflicting signals are reported as
  conflicting; no matching component remains unspecified. Scan-recognition
  review labels PCSX2 identifiers as explicit or filename-derived and shows
  source/location hints. Local-version review shows the same hints beside
  original/replacement role, availability, and preferred-preview status.
  Those path-derived states remain evidence rather than automatic confirmation;
  the later local-version workflow above adds explicit persisted review. They
  do not change target identity, release, or authored documentation. Dump
  organization hints are shown only for dump-classified files, and replacement
  location hints only for replacement-classified files. Windows-style paths
  are parsed consistently even in POSIX tests. The focused
  `python -m unittest -v test_game_identity test_scan_recognition
  test_scan_streaming` run passed 62 tests with 4 Tk-dependent skips. The new
  scan and local-version GUI assertions require a Tk-enabled run, and exact
  production folder trees remain unvalidated.
- A broader focused run,
  `xvfb-run -a python -m unittest -v test_game_identity
  test_semantic_folder_review test_database test_ui_features`, ran 184 tests:
  180 passed and 4 Tk-dependent tests were skipped. `python -m unittest`
  attempted 641 tests, with 149 skips and 7 Tkinter-related GUI or
  packaged-smoke errors; it reported no assertion failures. Tk bindings could
  not be installed in this sandbox, so full GUI regressions remain pending.
- The two earlier `test_app` failures were stale fixture/expectation issues:
  the documentation fixture inherited an `original` tag, and the navigation
  assertion omitted Encyclopedia. Correcting those assumptions preserved
  production behavior. The historical Tk teardown crash did not recur in the
  full suite; its original cause remains unknown.
- Earlier focused Linux validation passed **388 tests with 92 Tk-dependent
  skips** when this Python runtime lacked `tkinter`; current Xvfb results are
  reported above. See
  [`docs/REAL-WORLD-TESTING.md`](docs/REAL-WORLD-TESTING.md) for all 15
  requirements, evidence boundaries, and unresolved acceptance work.
- The user's reported catalog has not been independently retested. Native
  Windows layouts/DPI, real cover-directory discovery, 217,000-file scanning,
  UI-wide usability, and an updated Windows executable remain unverified.
- Tk-enabled Linux/Xvfb validation is now available in this environment. The
  26 focused encyclopedia/version-review tests and the three regressions
  previously reported by Windows workflow 51847730273 pass locally. A verbose
  full-suite run remained at `test_monitoring_and_coverage_workspaces_open`
  with Tk variable/image destructor warnings and was stopped after more than
  four minutes; that test passes in isolation, so no full-suite result is
  claimed for this snapshot. A native Windows rerun is still required.

## Completed and verified

- Folder scanning supports persistent, exact-name user rules; nested rules
  follow deepest-folder precedence. Scans offer unconfirmed source-type
  suggestions from unrecognized folder components containing unambiguous dump
  or replacement terms. Explicit PCSX2 targets with the same filename stem and
  supported image extensions now share one texture record while retaining
  distinct local file versions.
- Scan and local-version review now expose source-kind and local-path status
  evidence without persisting inferred backup/WIP/activity labels or changing
  release-scoped texture identity. Exact folder labels can distinguish
  organized/unorganized dumps and backup, WIP, active, or inactive replacement
  locations; conflicting and absent evidence remain explicit. Tests use
  representative nested folder fixtures; real Windows folder-tree acceptance
  is still pending.
- On commit `26fb746`, [run 51714245423, attempt 2](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51714245423)
  passed its Windows and Linux jobs, including the Windows packaged smoke test.
  The overall run failed on macOS, which is deferred until release preparation.
- The full 553-test unittest suite passed on Linux under Xvfb using system
  Tkinter and the repository's pinned Pillow dependency in an isolated
  environment.
- The full 553-test suite was rerun on the current checkout under Xvfb after
  restoring the local Tk/Pillow environment; all tests passed, including the
  GUI tests, with no resource warnings or Tk callback errors.
- Windows workflow run
  [51751732812](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51751732812)
  built the executable, passed packaged startup/shutdown smoke testing, and
  uploaded both artifacts. Its native test job reported 616 tests with 7
  failures and 3 errors, all in semantic-folder review: scanned roots were
  canonicalized while suggestion queries used only absolute paths, excluding
  files reached through a symlinked root. Suggestion queries now resolve roots
  consistently. The two table-paging tests that had failed under Linux/Xvfb
  passed on Windows; their Linux failures were test setup issues (the catalog
  setter reset the view to gallery and selection events were not dispatched),
  now corrected in the GUI tests. The earlier Windows executable artifact
  ([17835711624](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51751732812/artifacts/17835711624))
  predates these fixes. The first follow-up run (51758483947) built and smoke
  tested an executable but found two Windows-only semantic test setup issues:
  the large-page fixture did not use the canonical Windows temp root, and the
  advanced rule-editor test assumed Tk widget child enumeration order. The
  fixtures now use the canonical root and grid coordinates. Latest Windows
  run [51759736025](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51759736025)
  passed all 627 native tests, standalone packaging, and packaged startup /
  shutdown smoke acceptance. Its downloadable
  [Windows executable](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51759736025/artifacts/17837923873)
  and [smoke logs](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51759736025/artifacts/17838252761)
  include the changes through that run. The semantic game/release scoping,
  contextual entity hints, scan metadata cache, and LOD-to-encyclopedia
  navigation described below were validated by Windows workflow
  [51763998625](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51763998625).
  Its native step ran 633 tests and reported two errors; the standalone
  Windows build, startup/shutdown smoke test, and both artifact uploads passed.
  The scan-cache test correctly skipped reuse on the runner's coarse timestamp
  filesystem, but deferred SQLite cleanup until after its temporary directory
  closed, causing a Windows file-lock error. The GUI review test expected the
  entity hint to equal `Ada`, while the updated UI correctly displays
  `Ada · Character`; neither error indicates a production defect. Test resource
  lifetimes and the assertion were corrected without changing production code.
  Follow-up Windows workflow
  [51765450160](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51765450160)
  passed all 633 native tests with one expected skip because the runner
  filesystem does not support safe scan-cache reuse. Standalone packaging,
  startup/shutdown smoke acceptance, and artifact uploads also passed. The
  current [Windows executable](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51765450160/artifacts/17841405252)
  and [smoke logs](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51765450160/artifacts/17840243370)
  include the new semantic, LOD, and scan-cache functionality. The preceding
  build from run 51763998625 is available as
  [artifact 17840357962](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51763998625/artifacts/17840357962),
  with [smoke logs 17840201889](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51763998625/artifacts/17840201889).
  After that successful run, the inspector gained paged navigation across
  explicit, transitive `variant_of` families and schema v15 adds the reverse
  relationship index. Its database, migration, and GUI acceptance regressions
  were added. Windows workflow
  [51768915407](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51768915407)
  ran the new inspector navigation test successfully. Its full native test step
  later marked
  `test_scan_streaming.ScanGuiIntegrationTests.test_integration_runs_in_worker_and_review_is_searchable_and_paginated`
  as `ERROR`; repeated Tk destructor errors ended with
  `Tcl_AsyncDelete: async handler deleted by the wrong thread`. The log contains
  no unittest traceback for the original exception, so its exact trigger is not
  established. This points to a test synchronization/teardown failure, not a
  confirmed product defect. The standalone Windows build, packaged
  startup/shutdown smoke test, and both artifact uploads passed. The
  [executable](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51768915407/artifacts/17843040162)
  and [smoke logs](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51768915407/artifacts/17842267726)
  are available. The scan GUI test now bounds its waits, releases and joins its
  integration worker on cleanup, suppresses modal error paths, and closes its
  review dialog through the application handler; repeat native verification is
  pending.
  Follow-up Windows workflow
  [51773404339](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51773404339)
  passed all 638 native tests with two skips, built the standalone executable,
  and passed packaged startup, offline serial-data, local scan/review, gallery,
  metadata edit, save/reopen, and clean-shutdown smoke checks. Its downloadable
  [Windows executable](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51773404339/artifacts/17843609704)
  and [smoke logs](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51773404339/artifacts/17842989390)
  are available. The run tested commit `f9fc77b`; the later `820794a` change
  only keeps rescan assertions active when coarse timestamps disable cache
  reuse, and its focused scan regressions pass locally.
- Scan recognition now skips the bundled serial-title lookup when the scanned
  title already matches the catalog title. This avoids unnecessary bundled
  database loading in the background worker while preserving title-conflict
  checks; a focused regression covers the short-circuit.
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
- The integrated populated-catalog GUI acceptance now exercises game library
  to overview and entity browsing; Spyro variants and LOD-family navigation;
  Tor's House interior/exterior and Tor's Farm nested collections; local
  original/replacement comparison; a replacement rescan preserving confirmed
  documentation; missing-image review; batch documentation with undo/redo;
  save/reopen; and Portable Manifest v1 export, import, and merge with an
  explicit keep-existing entity-conflict choice. It verifies merged
  relationships, contributor attribution, and revision history. Regional /
  revision browsing and bulk-cover cancellation have focused GUI regressions;
  existing-cover preservation and image validation have helper tests. The
  bulk-cover acceptance mocks the download request and makes no network call.
  Entity navigation now resets a stale role filter that otherwise hid valid
  linked textures during the LOD-family journey.
  The populated journey passed at both 1280×720 and 1920×1080 under Linux/Xvfb.
  The full Tk-enabled Linux/Xvfb suite passed all 639 tests. These are
  simulated local layouts, not native Windows display-scaling validation.
- Representative screenshots from the synthetic persisted catalog are
  available at both viewport sizes. They show light and dark themes, entity
  collections, missing-image review, batch documentation, and the inspector;
  the catalog content is synthetic, not production game documentation:
  [Spyro, dark, 1280×720](https://github.com/user-attachments/assets/727d06ce-f076-440b-bc8c-637030b5d91e),
  [Tor's House interior, 1280×720](https://github.com/user-attachments/assets/505834fb-a45c-4d1a-add9-ef143e4a95cd),
  [batch documentation, 1280×720](https://github.com/user-attachments/assets/05291a6f-2fce-4c08-9857-eb5f6d539510),
  [Tor's Farm nested collections, 1920×1080](https://github.com/user-attachments/assets/42e8e872-269f-4243-99f0-5da759103538),
  [Spyro LOD family, 1280×720](https://github.com/user-attachments/assets/6a34c866-e3cd-47ca-9d20-71acd5452eba),
  [Spyro LOD family, 1920×1080](https://github.com/user-attachments/assets/38120abe-0a92-4155-9473-bd5d80431e9a),
  [texture inspector, 1920×1080](https://github.com/user-attachments/assets/5b4f9eb7-1b95-4739-9aac-1f93794bb010),
  [missing-image review, 1920×1080](https://github.com/user-attachments/assets/62986d61-5d22-41ec-95c4-d059d2d3d0df).
- GitHub Actions run 51659723237 passed all 553 Linux tests under Xvfb and
  produced Windows, macOS, and Linux application artifacts. The Linux
  executable was launched under Xvfb and used to create and open a SQLite
  catalog, scan a local fixture, browse and edit its texture documentation,
  save, and reopen the catalog with the edited name preserved. The Windows and
  macOS artifacts were built but have not been smoke-tested:
  [Windows artifact](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51659723237/artifacts/17798458168),
  [macOS artifact](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51659723237/artifacts/17798486037),
  [Linux artifact](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51659723237/artifacts/17797991926).
- Native Windows run [51681939533](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51681939533)
  ran 554 tests with one failure in the gallery splitter timing test.
- A screenshot of the reopened, populated Linux packaged catalog is available:
  [Linux packaged catalog](https://github.com/user-attachments/assets/f76a90a1-d27d-4260-9f58-4225bfc5352f).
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
  [quick documentation](https://github.com/user-attachments/assets/f090e215-4f3d-49d3-a8c7-147da32b1d60),
  [batch documentation](https://github.com/user-attachments/assets/f90fc646-1fc0-4fc3-9e0d-2de4ec144e83),
  [community merge review](https://github.com/user-attachments/assets/a08fb4a6-5852-4d74-8efb-0e6ebe8b98ac).

## Implemented but not fully verified

- A reviewable LOD-family workflow now proposes same-release candidates using
  indexed perceptual and transparency fingerprints, normalized RGB samples,
  color histograms, dimensions/aspect ratios, source folders, and available
  mipmap/filename metadata. The UI shows confidence, reasons and warnings,
  bounded side-by-side previews, adjustable zoom/background, persistent
  rejection, manual family membership editing, and shared family names,
  descriptions, categories, and tags. A saved-family action opens its
  encyclopedia entity for related-entity editing/navigation. Confirmed family
  membership uses existing encyclopedia
  entities and associations; rejection uses typed texture relationships.
  Existing manifest import/export/merge and catalog undo/redo capture those
  records without embedding local paths. Synthetic database and GUI regressions
  exercise detection, resized/mipmap cautions, release scoping, rejection,
  persistence, merge, metadata sharing, and undo/redo. Focused validation:
  `xvfb-run -a python -m unittest -v test_image_fingerprints test_reverse_image_search_gui`
  passed 20 tests. After release-isolation hardening, the full repository suite
  passed all 571 tests under Xvfb. Windows native tests, standalone packaging,
  and packaged startup/shutdown smoke tests passed in
  [manual run 51740521231](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51740521231);
  its downloadable
  [Windows executable](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51740521231/artifacts/17830683071)
  was built from `4cc24fc`; it predates later release-isolation hardening.
  Windows run 51765450160 subsequently passed the then-current 633-test suite
  and packaged acceptance, but predates the new variant-family navigator. The
  navigator's dedicated GUI traversal passed on Windows in run 51768915407;
  the full test job's separate scan-review teardown error is recorded above.
  The LOD workflow is functionally tested, but heuristic
  separation of true LODs from resizes, mipmaps, and similar textures still
  requires human review.
- The game library has cover cards and table view, configurable cover size,
  favorites, recent games, sorting, local PCSX2 cover discovery, and
  user-initiated cover downloads. GUI regressions verify exact regional /
  revision browsing; Windows packaged startup/shutdown and offline smoke
  verification passed in run 51803216931.
- Dedicated game overviews and entity browsing, related texture galleries,
  local image inspection, navigation history, and shared workspace inspector
  are implemented. Existing GUI coverage exercises location/building/entity
  navigation, nested texture associations, interior/exterior filters,
  off-page texture editing, and history; populated screenshots also cover
  Spyro, Tor's House, and Tor's Farm. The newly added variant-family GUI
  traversal passed its native Windows test in run 51768915407. The consolidated
  populated-catalog GUI acceptance described above now connects those
  cross-workspace paths with persistence, missing-image review, batch edits,
  replacement rescan preservation, and portable export/import/merge. The
  populated journey passed on native Windows in run 51803216931; validation
  against real user catalogs remains outstanding.
- Portable manifest v1 is now documented as the offline exchange contract
  for PS2 Texture Database integrations. It documents release/target identity,
  path redaction, optional metadata arrays, unsupported-version rejection,
  streaming parser expectations, and the separate Database/Mod Manager
  authority boundaries. A checked-in v1 fixture exercises metadata-only import
  and idempotence. `export_manifest(..., game_ids=...)` now supports exact
  catalog release scope as well as serial/name identities, entity, texture,
  and folder scopes; combined release and folder filters intersect. The GUI
  contribution export prioritizes selected texture IDs, then exact release and
  folder scope, then folder alone, before a broader game identity; the
  legacy-catalog fallback now forwards the same selected scope.
  Focused tests verify same-hash replacement targets remain separate across
  revisions/regions, and LOD family associations, contexts, contributor
  attribution, revision history, and no-path export survive an import round
  trip. `python -m unittest -v test_database test_semantic_folder_review
  test_ui_features` passed 154 tests with 3 Tk-dependent GUI tests skipped in
  at that earlier checkpoint. The full suite then attempted 611 tests but had
  seven errors because Tk was unavailable, including GUI-only modules and
  packaged smoke tests; it reported no assertion failures. The later full
  Tk-enabled Xvfb run is recorded above. No Mod Manager files or Mod Manager
  acceptance tests were changed; cross-application acceptance and consumer
  implementation remain outstanding.
- Batch documentation, undo/redo, classification suggestions, and review
  queues have implementation and test coverage. The populated acceptance now
  applies a shared category to multiple textures, verifies undo/redo, and
  saves/reopens the catalog with the documentation and entity associations
  preserved.

## Partially implemented

- Reverse image search now displays reference and matching-version dimensions
  and transparency when fingerprint metadata is available, including imported
  metadata without local images. It warns that different sizes may be LODs,
  mipmaps, or resized replacements; this is review evidence, not LOD detection
  or a confirmed relationship. Existing background search and side-by-side
  previews are reused. Focused fingerprint and GUI search tests passed:
  `xvfb-run -a python -m unittest -v test_image_fingerprints test_reverse_image_search_gui`
  (18 tests). Subsequent Windows run 51765450160 passed the native suite and
  packaged smoke acceptance for these earlier changes; the later variant
  navigator's GUI acceptance passed on Windows in run 51768915407.
- User-defined exact-folder scan rules persist and apply to future scans.
  Semantic folder review suggests multiple categories using nested labels and
  reusable exact-name rules, with local previews and bulk review. Rejections
  persist for individual file versions and folder evidence; accepted
  categories do not overwrite existing classifications. Users can create or
  associate suggested entities within an exact release. A separate semantic
  rules manager supports persistent add/remove, category selection, and
  duplicate checks; these rules remain local workspace preferences, while
  accepted classifications are shareable without local paths. Focused GUI
  coverage includes local previews, entity creation and encyclopedia
  association, rule reuse and management, rejection/undo, bulk review, and
  preservation of confirmed categories. The 18 semantic-review tests pass under
  Xvfb. Rules now additionally support aliases, a required immediate parent,
  multiple required ancestors, and a reusable segment-based hierarchy pattern
  (`*` and `**`); all configured conditions must match. Legacy exact-name rules
  still work, while per-version rejections remain explicit local exceptions and
  accepted suggestions remain review-gated/additive. Rules now optionally
  constrain normalized game serial and exact release ID, passed through the
  paginated queue's game context. Nested location, building, room, character,
  creature, equipment and object folder patterns yield typed entity and
  usage-context hints; creation still requires an explicit review action and
  remains suggested. Exact recognized role-folder labels are displayed as
  role suggestions and flow into suggested entity associations without
  changing existing links; entity actions exclude selected category-only rows.
  The current semantic suite ran 25 tests (21 passed,
  4 Tk-dependent skips); its role-inference regression passed. The role-
  association GUI path and toolbar-reflow test were skipped because Tkinter is
  unavailable in this runtime, and native Windows acceptance remains pending.
- At an earlier checkpoint, the local regression pass ran 73 focused scan,
  semantic, identity, fingerprint/LOD, and GUI tests; all runnable tests
  passed and 10 Tk-dependent tests were skipped. The 620-test suite then had
  no assertion failures but could not complete because Tkinter was absent:
  seven GUI test import/runtime errors and 141 skips. Tk-enabled Linux/Xvfb
  testing has since passed all 639 tests; native Windows CI remains required
  for Windows GUI acceptance.
- Local version review compares selected linked files, including two competing
  replacements, using existing bounded side-by-side/overlay inspection.
  It shows target and release identity, source paths, dimensions, formats,
  transparency and stored hashes. A dedicated paginated conflict workspace
  groups same-release, exact-target versions and records bulk non-destructive
  decisions keyed to cataloged version hashes. The local comparison supports
  synchronized zoom and transparency backgrounds. Conflict summaries and
  signatures are cached incrementally in SQLite; indexed filters and keyset
  paging avoid rescanning unchanged groups. A regression adds 4,000 unrelated
  textures and verifies that warm-page SQLite VM work remains bounded. Worker
  requests coalesce and cancel stale work, and closing the workspace does not
  join workers on the Tk thread. Reusable local review preferences can match
  version source kind, classification, format, folder component, dimensions,
  and alpha; they provide paginated previews and apply decisions only to
  undecided groups, preserving individual exceptions with undo/redo support.
  Preferences are review metadata only: they never deploy replacements or
  change files. Conflict-review requests coalesce per window; canceled work
  from a closed window is allowed to finish before a reopened workspace starts
  another query for the same catalog. Catalog shutdown interrupts conflict
  workers without joining them on the Tk thread and defers working-directory
  cleanup to a helper thread. The focused conflict suite passed all 25 tests
  under Xvfb. After fixing the table-paging test setup and the semantic-root
  path mismatch, the complete Xvfb suite passed all 619 tests. Windows run
  51765450160 later passed 633 native tests with one expected skip, plus
  standalone packaging and startup/shutdown smoke acceptance for the semantic,
  scan-cache, and LOD-navigation changes. The subsequent variant-family GUI test
  and packaged smoke acceptance passed in run 51768915407, although its full
  native test step encountered the separate scan-review teardown error above.
  No source files are automatically
  renamed, deleted, or overwritten.
- Cover downloads have cancellable background work and image validation. A
  populated GUI regression verifies that existing art is skipped and an
  in-flight bulk request can be canceled; helper tests verify no-overwrite,
  invalid-image rejection, and pre-canceled requests. GUI cancellation uses a
  mocked transport, so no external request is made. Native Windows packaged
  validation remains pending.
- Game-specific overview statistics and texture/entity pages exist. The
  populated acceptance exercises documented entities, local original /
  replacement comparison, batch classifications, and missing-image handling;
  regional/revision browsing is covered by an exact-release GUI regression.
- The visual encyclopedia supports searchable collections, associations,
  nested relationships, gallery/table browsing, context filters, and related
  entity navigation. The inspector now pages explicit base/sibling/transitive
  variants and opens each exact record; database and schema migration tests
  pass locally. The integrated populated Linux/Xvfb journey now exercises
  variant navigation, missing-image review, collection merging,
  batch-edit persistence, and screenshots at 1280×720 and 1920×1080 in light
  and dark themes. The populated journey also passes on native Windows;
  Windows screenshot review and 100%, 125%, and 150% display scaling remain
  unvalidated. Encyclopedia search can switch to a lazy, expandable entity
  hierarchy: SQLite child counts and bounded pages follow only relationships
  marked hierarchical, while preserving search and game/release/category scope.
  Selecting a linked texture now opens its local-version classification review
  or LOD comparison directly from the collection toolbar. The hierarchy still
  now also supports game/release/category roots as described above; inline
  folder/image evidence panels, real-catalog review, and native Windows layout
  acceptance remain open.
- UI layout, light/dark themes, and saved preferences are implemented.
  Populated screens were reviewed at 1280×720 and 1920×1080 using Linux/Xvfb.
  Navigation, selection, bulk-edit, and inspector-gesture guidance was added.
  The texture workspace now adapts its splitter to preserve up to 720 pixels
  for the texture list while keeping at least 280 pixels for the inspector when
  space permits; resizing the window reapplies the saved inspector width within
  those bounds. A 1280×720 GUI regression checks the list-width target. Native
  Windows scaling at 100%, 125%, and 150% remains unverified, and narrower
  windows may still require hiding the inspector. Treeview tables throughout
  the app now share cell/row/multi-row copy menus and Ctrl+C/Cmd+C behavior;
  the main texture table and catalog-correction table retain their specialized
  context menus. `test_ui_features` passes all 25 tests, including the new
  copy regressions. The focused five-suite run passed without failures
  (222 tests run, 95 Tk-dependent skips); this runtime lacks Tk, so native
  GUI interactions still require Windows/Xvfb acceptance.
- Newly mapped secondary windows are centered on their owner and clamped to
  screen bounds; tooltips keep their anchored placement. Theme changes now
  update open secondary windows and classic Tk Canvas, Text, Listbox, Entry,
  and Label controls as well as the ttk style. With Tk, Pillow, and Xvfb
  available, `xvfb-run -a python -m unittest -v test_workspace_preferences
  test_appearance_persistence test_ui_features test_detail_scrolling` passed
  all 62 tests, including oversized-dialog bounds, owner positioning, and
  light/dark synchronization across open windows. This Linux/Xvfb evidence
  does not establish native Windows DPI behavior or complete populated-layout
  acceptance.
- The latest populated UI pass made the game-library cards more compact,
  separated filters from cover actions, clarified unavailable-cover and
  documentation states, and expanded both cover-download toolbar labels so
  **Download missing covers** and **Download selected covers** remain fully
  readable at 1280×720. Game-overview actions keep **Download cover**
  accessible. Direct entry into the game library now also synchronizes its
  breadcrumb and active Games navigation state. The duplicate **Explore game**
  action was removed; **Open selected** retains game-result navigation while
  each card's **Open game** still opens the distinct overview. Encyclopedia
  collection context, role, pagination and actions use a more compact toolbar.
  Catalog-correction, semantic-folder, and fingerprint-settings dialogs now
  share responsive action-toolbar reflow, complementing existing gallery /
  inspector, game-library, and collection resize handling. The focused
  semantic test command ran 25 tests (21 passed, 4 Tk-dependent skips); native
  Windows layouts and Tk-enabled GUI regressions remain pending.
  Entity conflict review compares field values
  side by side, filters review states, reports resolved/unresolved totals,
  supports guarded bulk Keep Existing/Skip, and hides internal IDs behind an
  advanced-details disclosure. A final prompt summarizes merge choices before
  applying them; ambiguous entities still require explicit per-record
  handling.
- Packaged smoke mode now blocks socket and DNS calls before constructing Tk
  or the application, then keeps that guard through the local scan/save smoke.
  A GUI regression injects a socket attempt from the application constructor
  and confirms startup fails closed. Native Windows build, packaged
  startup/shutdown smoke, and offline smoke checks passed in run 51803216931.
- New populated screenshots were captured with explicit virtual-display sizes;
  each PNG's pixel dimensions were checked and the screens were visually
  reviewed. They use a synthetic catalog and Linux/Xvfb, not native Windows
  scaling or a production catalog:
  - Game library: [1280×720 light](https://github.com/user-attachments/assets/84d99ed5-5625-4962-bd22-e8f99c59cf31),
    [1280×720 dark](https://github.com/user-attachments/assets/ef9ac9fb-12bd-4cc9-975f-f2846669c37d),
    [1920×1080 light](https://github.com/user-attachments/assets/fdc99e41-8884-40fb-954c-6aa9aa125066),
    [1920×1080 dark](https://github.com/user-attachments/assets/9cb72d61-47ab-40ff-be18-47a445ad4c6a).
  - Game overview: [1280×720 light](https://github.com/user-attachments/assets/44d089e3-9bca-4716-a740-866da9413353),
    [1280×720 dark](https://github.com/user-attachments/assets/028c57ea-afdf-4899-83a6-b0d893fb62bc),
    [1920×1080 light](https://github.com/user-attachments/assets/19a63b18-ba8b-4175-83b8-b7449adef7cd),
    [1920×1080 dark](https://github.com/user-attachments/assets/18dc7a82-cfee-4763-9f98-54e5ffa79820).
  - Encyclopedia gallery and inspector: [1280×720 light](https://github.com/user-attachments/assets/096ae24d-7bc1-4177-bc46-c15a1ae8de15),
    [1280×720 dark](https://github.com/user-attachments/assets/ade4fece-354d-4f5b-83e4-2e19a2884213),
    [1920×1080 light](https://github.com/user-attachments/assets/2a51f293-06df-43dd-8844-7d7482771551),
    [1920×1080 dark](https://github.com/user-attachments/assets/3ca3ac50-04d0-43c7-a08e-6d1937c10e27).
  - Community merge review: [1280×720 light](https://github.com/user-attachments/assets/5d60d744-4d5c-49e3-ad5d-7f78067c4a21),
    [1280×720 dark](https://github.com/user-attachments/assets/cf707344-a344-46f4-9d88-2aafec6bfe2e),
    [1920×1080 light](https://github.com/user-attachments/assets/6e1fd298-387f-4fe3-abf0-7510d737a045),
    [1920×1080 dark](https://github.com/user-attachments/assets/4b9225b2-652e-4667-aa7b-e4dc28c6ca8f).
  At 1280×720, the pagination and save actions remain visible; the encyclopedia
  inspector uses its own scrollbar for lower documentation fields.
- Windows run [51782846529](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51782846529)
  failed the move/delete/restore test with `StopIteration` because its fixture
  constructed expected paths from an unresolved temporary root while scanning
  canonicalizes paths. The fixture now resolves the root and retains strict
  assertions for the unavailable original and available moved file versions.
  Native Windows runs [51799541853](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51799541853)
  and [51800713810](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51800713810)
  both passed that regression, confirming this was a fixture spelling issue,
  not a file-version tracking defect; confirmed documentation remains covered
  across move, delete, and restore. The latest native Windows run
  [51803216931](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51803216931)
  passed it again.
- The latest local Linux/Xvfb full run passed **641 tests in 71.313 seconds**.
  The latest native Windows run
  [51803216931](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51803216931)
  also passed **641 tests** (one filesystem-timestamp skip), including the
  populated GUI and move/delete/restore regressions. Three earlier Windows
  runs encountered an atlas GUI preview-worker timeout; that timeout did not
  recur in the latest run. The Windows executable build, packaged
  startup/shutdown, and offline smoke all succeeded; download the
  [latest executable artifact](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51803216931/artifacts/17855751986).
  Linux packaged launch and catalog persistence passed; macOS native packaged
  validation remains deferred until release preparation.

## Not started

- Native Windows display-scaling verification at 100%, 125%, and 150%, review
  against real user catalogs, and macOS native packaged validation.

## Known bugs and limitations

- The game-library coverage filters now apply across the full matching
  catalog through SQL counts and bounded page retrieval; the source suite and
  Linux workflow verify this behavior.
- SQLite rescans now reuse stored image hashes and metadata when path, size,
  fractional nanosecond modification/change times, and file identity all match.
  Missing/coarse signatures and ambiguous cache rows fall back to reading the
  source; **Force rescan** bypasses caching. Focused tests verify reuse,
  persistence, same-size content changes, and forced rescans. This is a
  stat-signature optimization, not a content-proof guarantee if a filesystem
  permits content changes without changing the complete cached signature.
  Focused regressions cover path relocation/repeated integration, missing-path
  repair and undo, same-size modifications, cancellation rollback, and
  conservative coarse-timestamp cache misses. Windows run 51765450160 passed
  those native tests; the cache-reuse test was skipped because that runner's
  filesystem did not provide safe subsecond signatures. The current local
  `test_scan_streaming` and `test_scan_recognition` run passes 40 tests (4
  Tk-dependent skips); an added real-file rescan regression exercises multiple
  replacement versions, cache reuse, move/delete/restore, and preservation of
  confirmed documentation, while a cancellation regression stops enumeration
  after its first yielded record. A full
  replacement-file rescan/integration is included in the consolidated
  synthetic GUI acceptance, which preserves documentation and a confirmed
  entity association. The complete move/delete/restore and individual
  scan-conflict decisions remain covered by focused regressions rather than
  this GUI journey; users can always choose **Force rescan**.
- Legacy JSON import now incrementally spools top-level array members to
  temporary SQLite storage; top-level lists, schema-v1 objects, id-less legacy
  records, and unique-ID validation through import are preserved. CSV/TXT folder
  rows and SQLite-backed legacy/manifest export records are also streamed.
  Temporary disk space and memory for the largest JSON value are still needed.
  Some in-memory compatibility, comparison, and merge paths remain
  materializing; see README for current boundaries.
- Linux packaged builds require compatible system display libraries; packaged
  builds are unsigned and may trigger operating-system first-run warnings.
- A passing source test suite does not establish successful cross-platform
  packaging or packaged application behavior.
- GitHub Actions run 51659723237 uploaded all three platform artifacts but
  failed overall because native Windows and macOS test jobs failed. Windows
  reports 13 failures and 5 errors among 553 tests, including Windows path
  alias differences, temporary SQLite working-file cleanup/locking,
  monitoring and filesystem timing, and a perceptual-hash mismatch. macOS
  exits with SIGBUS during
  `test_database_switch_cancels_worker_and_discards_old_catalog_results`;
  no native stack trace identifies its cause.
- The Ubuntu 22.04 test step in run 51651059831 found two collection queries
  rejected by its older SQLite because they used `HAVING` without `GROUP BY`.
  Both queries now include grouping, and the full 553-test suite passes both
  locally and in run 51659723237.
- An earlier package built on `ubuntu-latest` failed to launch on the local
  Linux host because bundled Tcl required GLIBC_2.42. Linux packaging is now
  pinned to Ubuntu 22.04 and the README records the glibc 2.35 baseline; the
  Ubuntu 22.04 artifact now passes the Linux packaged catalog smoke test.
- [Windows workflow 51705038155](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51705038155)
  at commit `913e950` ran 554 tests with one failure and one error: the
  gallery splitter position timed out, and a close test encountered a missing
  `_sqlite_query_poll_after` attribute on its partially initialized app.
  The logs also report Tk variable cleanup errors on a background thread.
- [Windows diagnostic run 51706040725](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51706040725)
  also ran 554 tests with one failure and one error. The packaged smoke test
  reported startup and bundled resources, then timed out before confirming
  scanning. Its exact blocking point was not captured.
- [Windows run 51712416829, attempt 2](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51712416829)
  ran 562 tests with one failure and no errors. The previous unsaved-changes
  error and Tk variable cleanup exceptions did not recur. The gallery test
  timed out waiting for a sash position of 240 pixels: on the runner the
  root measured 1028×729 and the available results pane measured 414 pixels,
  yielding a 180-pixel sash under the existing minimum-detail-width clamp.
- The packaged Windows acceptance test in that run passed startup, bundled
  icon and serial data, local scan, gallery preview, metadata editing, save,
  reopen, and clean shutdown. Socket checks start after application
  construction and do not prove offline startup. Its
  [stage and diagnostic logs](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51712416829/artifacts/17819383520)
  and [Windows application](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51712416829/artifacts/17819563075)
  are available.
- The macOS native test step in the same run exited with code 139. Its cause
  remains uninvestigated in this Windows-focused session.
- The same run built and uploaded a
  [Windows executable](https://github.com/JosephsDeadish/PS2-Texture-Database-mod-/actions/runs/51705038155/artifacts/17817386460),
  but its packaged acceptance test timed out after three minutes without
  reporting which checks completed. It is not verified release-ready.
  The test's network-blocking check covers scanning, not application startup.
- Linux Tk/Xvfb and the repository's pinned Pillow dependency are available for
  source validation. The full Xvfb run does not replace native Windows GUI,
  DPI-scaling, or packaged acceptance.

## Future enhancements

- Folder source-type rules remain separate from semantic category review.
  Semantic suggestions, contextual entity hints, and reusable semantic rules
  are implemented, but do not comprehensively infer arbitrary locations,
  entities, or roles from folder names.
- Cross-extension target recognition requires an explicit replacement
  identifier plus matching filename stem, game serial, and compatible release
  evidence. It intentionally does not merge records by hash or filename alone.
- LOD proposals remain heuristic and require indexed fingerprints. They
  deliberately show likely resizes, mipmaps, and animation-like names as
  cautions rather than conclusively distinguishing them; manual visual review
  is still required. The LOD dialog edits shared name/description and membership;
  richer family-level category, entity-association, and tag editing remains
  available only through the existing encyclopedia workflows, not the dialog.
- Continue the visual encyclopedia and documentation workflow without replacing
  the SQLite-backed, offline architecture; retain native Windows journey and
  populated-screen review as release requirements.
- Verify complete replacement-directory rescan journeys and improve remaining
  large legacy import/export paths while preserving bounded browsing and
  local-data ownership.
- Before final release, validate the full Windows experience, revisit optional
  Linux and deferred macOS compatibility, and verify packaged artifacts.
- Preserve a clean interoperability boundary for the separate PS2 Texture and
  Mod Manager; mod installation and management remain out of scope.
