# Real-world testing requirements and evidence

This document tracks the user's Windows catalog findings separately from
synthetic acceptance tests. A backend API or isolated test is not evidence that
a complete real-catalog workflow is usable. Statuses below describe verified
scope, not release readiness.

## Current checkpoint follow-up

The encyclopedia now presents its existing contextual inspector beside the
hierarchy/search and entity collection, with an adjustable divider and
collapsible panels. Entity headers surface a short description; entity details
show verification, categories and game associations. Existing relationship and
texture-review tools remain available. Native Windows/DPI and populated
real-catalog acceptance are still required. An intermediate 900×650 light-theme
capture of a synthetic building showed the gallery remains cramped with the
results panel open; it does not establish acceptance of the final layout.
Subsequent captures at 860×700 in both themes showed a location in table view
with side panels hidden; 1600×1000 captures were clipped by the 1280×1024
virtual display. They do not verify a populated three-panel gallery, character,
or arbitrary-size LOD-family workflow. Agents reported nine focused GUI tests
passing for the entity page and six for panel behavior and navigation, including
the connected layout and manually reopened narrow-screen results.

An entity-save regression exposed an invalid game-query alias and a risk of
expanding an unchanged release association to every matching game identity.
The save path now retains unchanged associations and fixes the alias; native
Windows and real-catalog verification remain outstanding. Eight focused
agent-run tests passed.

Entity texture-gallery cards now display the existing page-bounded local-version
workflow evidence. A rendered Linux/Xvfb regression passed for a linked building
texture with a backup replacement; this is synthetic evidence, not native
Windows or real-catalog acceptance. The separate long-metadata card fixture
errored because it renders an entity card without creating the encyclopedia
canvas; the canvas access was already present before this checkpoint.

The inspector now places source/workflow hints and image dimensions/transparency
before the preview, keeps documentation, LOD, and local-version actions
available when details are collapsed, and opens documentation/usage collapsed
by default. Populated synthetic layouts were inspected at 680×480 and 1000×760
in simulated light and dark themes; the compact preview remains visible. Review
Center confirm/reject controls now require every selected image suggestion to
remain pending, with the same check repeated before the decision prompt. The
focused inspector, Review Center, version-review, and release-review suites
passed 110 tests under Linux/Xvfb. These synthetic captures do not validate
native Windows DPI behavior or copied real-user catalogs.

Inspector version labels now foreground original/replacement and
classification status, while pagination, comparison and documentation actions
use a more compact layout. Thirty inspector and comparison tests passed under
Linux/Xvfb. Light and dark captures were inspected at 680×480, 900×650 and
1400×900; the pinned compact preview measured 148 pixels high. Native
Windows/DPI and real-catalog behavior remain unverified.

Encyclopedia hierarchy browsing now has horizontal scrolling, an optional
compact local example and clearer category actions. Selecting a game, release
or category clears stale entity detail while retaining draft protection and
back navigation; canceled related and parent navigation resets its picker.
Six focused rendered tests passed under Linux/Xvfb. Populated game, category,
entity and location captures were inspected at 900×650 and 1280×900 in both
themes. Native Windows/DPI and real-catalog acceptance remain open.

Encyclopedia cards now scroll under the pointer and discard obsolete column
weights when narrowed. Linked texture galleries support arrow/Home/End
selection and Enter to inspect on the current bounded page. Four focused
review and gallery navigation tests passed under Linux/Xvfb, including actual
wheel and keyboard events. Native Windows/DPI and real-catalog behavior
remain unverified.

Review Center selections and visual matches now open the texture workspace
with navigation history, while selected local images can open directly in the
inspector. Texture navigation retains exact release scope and reveals the
selected gallery card. An earlier 78-test focused run passed; a later run had
one gallery reveal failure, prompting a fix. After that fix, 15 focused tests
and a separate rendered reveal check passed under Linux/Xvfb. The whole suite
was not rerun after that fix. The formerly failing navigation test passed with
an in-memory fixture, but its original file-backed form was not rerun.

Encyclopedia collection focus hides search filters and the path temporarily,
and reopening the workspace restores them. Table/gallery switching retains selection
and page position; bounded paging handles unavailable pages and shrinking
results. Eight focused rendered tests passed under Linux/Xvfb. Inspected
900×650 captures in both themes showed the focused gallery viewport grow from
100 to 276 pixels. Native Windows/DPI and real-catalog use remain unverified.

The linked-texture collection now puts quick documentation on a direct,
selection-aware Document button; version and LOD review stay in the dedicated
Evidence & linking tab. A populated rendered regression verifies that the
button starts disabled, enables for the selected texture, and opens
documentation for that exact texture. Five focused encyclopedia/gallery tests
passed under Linux/Xvfb after preserving the toolbar's compact row count. The
original file-backed gallery navigation regression passed all three tests.
No new native Windows/DPI or real-catalog inspection was performed for this
change.

Before these changes, populated synthetic character, building, location and
LOD-family journeys passed at 900×650 and 1600×1000 under Linux/Xvfb. The
unfocused compact gallery was visibly cramped; focus improves the viewport but
does not establish complete acceptance on Windows or with real catalogs.

External cover refresh now prioritizes the mapped game overview over a stale
library flag. Exact-release refresh, unchanged navigation, hidden-overview
behavior and manual cover assignment passed 21 rendered Linux/Xvfb tests.
Actual PCSX2 covers and native Windows remain unverified.

Local-version review now explains selection and action availability, disables
individual documentation fields for bulk selections, and provides scrollbars
for evidence and notes. Comparison clarifies cross-page pinning and displays
texture documentation. Sixty inspector, review and comparison tests passed
under Linux/Xvfb; populated captures were inspected in simulated light and
dark themes. The review was tested at 1100×700, the inspector at 680×480 and
1000×760, and comparison at 680×480 and 1400×900. Native Windows/DPI and
real-catalog acceptance remain open.

Game-library gallery cards now show selection, support Ctrl/Shift selection
and keyboard opening, and retain selection when switching to the table.
Open selected and cover actions use the same selection. Eighteen rendered
game-library tests passed under Linux/Xvfb; populated light and dark captures
were inspected. Native Windows and real-catalog behavior remain unverified.

Home now offers catalog-aware next steps and empty-catalog onboarding, explains
documentation states and release/target identity, and points users to
metadata-only sharing. Its cards and actions reflow in a keyboard-scrollable
workspace; the Encyclopedia sidebar highlight now follows navigation. Thirty-four
workspace, setup and preferences tests passed under Linux/Xvfb, and populated
900×650 captures were inspected in both themes. Native Windows/high-DPI and
real-catalog acceptance remain open.

Guided setup now updates its first-scan plan as users select options, explaining
that Dumps only overrides replacement inclusion and whether cached scan results
may be used. The existing callback retains the user's actual choices. Eight
wizard tests passed under Linux/Xvfb, including interactions at 610×470 and
900×690. This does not establish native Windows/DPI or real-catalog acceptance.

The game overview's lower review guidance was condensed to two lines, with
description-review, missing-image, pending-evidence, and catalog-wide scan
scope still visible. Outer padding was reduced to keep the summary and its
action above the status bar in compact windows. Implementation and rendered
checks are separate: `test_game_library_ux` passed all 17 tests, including
visibility checks for the summary and action at 900×650, 1280×720, and
1920×1080 in both themes. The populated synthetic cross-workspace journey also
passed at each geometry; its screenshots were inspected, including both
overview themes. This is Linux/Xvfb synthetic verification, not native
Windows/DPI or real-catalog acceptance.

The local-version comparison's evidence panel now stacks each version name
and SHA-256 field below its identity label when the dialog is narrower than
900 pixels, avoiding the measured 7-pixel overflow at its 680-pixel minimum.
Implementation verification: all seven `test_inspector_ux` tests passed with
the comparison rendered at 680×480 and 1400×900 in both themes; all 21
`test_texture_inspector_gui` tests also passed. Light and dark 680×480 captures
were inspected. This synthetic Linux/Xvfb check does not establish native
Windows/DPI acceptance.

The previously unverified overview-queue regression now passes with rendered
Tk under Linux/Xvfb in light and dark themes at 900×650 and 1280×900.
The separate release-review suite passed all 19 tests, including scoped queue
navigation and the overview-collapse behavior. Native Windows/DPI remains
unverified.

The populated synthetic game-to-entity/gallery/inspector journey also passed
at 900×650 and 1600×1000 under Xvfb; screenshots included both themes.
Earlier 900×650 captures showed little linked-collection space and a clipped
game-overview explanation; the overview clipping is addressed and rechecked in
the current checkpoint above. The standalone inspector window exceeded the
900-pixel-wide test window in that earlier run. These captures are not a
substitute for native Windows and DPI testing.

Reverse-image search now has scrollable long evidence and a horizontally
scrollable results table, with a more compact populated layout. Seven rendered
Tk tests passed, including repeated resizing; native Windows/high-DPI remains
unverified.

Encyclopedia game actions, relationship navigation and collection filters now
collapse, with separate scrollable texture-evidence and entity-details tabs.
Six focused rendered Tk tests passed, including a populated 900×650 gallery.
The encyclopedia review-route regression now asserts the five injected
local-version callbacks and invokes each one against the selected texture.
Populated game-overview controls and encyclopedia navigation/actions are also
checked at 900×650 and larger sizes in both themes, using the existing controls
to show results and free space by collapsing the shared inspector.
The corrected callback and populated responsive-UI regressions passed in a
144-test SQLite/game-library GUI run; the catalog capture database tests passed
five tests.

Filtered local-version Select All now exceeds 10,000 using disk-backed frozen
evidence and asynchronous transactional decisions with cancellation and
undo/redo. Eighty-seven version-review, classification and inspector tests
passed, including stale evidence and rollback. Large filtered selection requires
a file-backed catalog and writable catalog directory. Catalog open now
conservatively removes old app-owned review databases only when a valid lease
is unlocked, the SQLite application identity is verified, and no sidecars are
present. Older unleased files and files with sidecars remain for manual cleanup.
Cancellation waits for the current hash. Catalog undo captures of 500 or more
changed rows now replay on a worker-owned SQLite connection. Original capture
rows and the inverse redo capture are transferred in bounded batches; row-image
validation and replay remain in one transaction, and GUI history moves only
after the writer commits. A progress window allows cancellation until the
commit handshake; app-task stop/catalog switch cancels pending work, removes
its polling callback and asynchronously joins cleanup. Small captures and
in-memory catalogs remain synchronous. A rendered regression exercises a
520-record capture through cancellation, shutdown, undo/redo and stale-history
rejection; this is synthetic Linux evidence, not native Windows performance or
large real-catalog acceptance.

Review Center missing-image and alternate-version details now count local
availability in bounded SQLite batches on a cancellable background reader.
Seventy-two focused GUI regressions passed. Exact counts still check every
stored-available path; a stalled filesystem can delay cancellation. Coverage,
LOD and reverse-image workflows now locate local files through SQLite pages of
at most 128 version rows. Large-version regressions cover those paths; broader
populated-catalog responsiveness remains unverified.

Game encyclopedia headers wrap release details and reflow their actions;
entity paging handles result boundaries and shrinking result sets. Overview
shortcuts preserve navigation and canceled drafts. Ten focused rendered checks
passed at two sizes in both themes; native Windows/DPI and populated real
catalogs still need acceptance testing. The 15 overview-queue subtest failures
were fixture state carryover: selecting a queue intentionally collapses its
overview. The test now reopens the overview before each case and asserts that
selection collapses it, preserving the queue and visibility checks. It compiled,
and the rendered follow-up passed as described above.

Automatic and pre-merge backup failures retain the latest bounded chained
traceback locally in `backup-failure.log` beside backup settings. This file may
contain private paths; review it before sharing. Logging failure does not mask
the original exception, and strict validation remains unchanged. Schema-version
errors now report actual and expected versions. Twenty backup/integrity tests
and three focused rendered Linux/Xvfb failure tests passed. The previous
intermittent schema-validation error was not reproduced or explained.

Automatic backup settings now wrap long history/status text in a resizable,
scrollable area while keeping actions accessible. Seven focused backup and
settings tests passed, including rendered light/dark checks at 520×320, 900×600,
and 1100×700. Native Windows/DPI and real backup histories remain unverified.

Encyclopedia parent and related-entity navigation now has labeled pickers and
correct paging-button states, horizontally scrollable breadcrumbs, and an
inspector toggle. Five focused GUI tests passed. Populated screenshots were
inspected in both themes at 860×700, 1280×800 and 1600×1000; at the narrowest
size the texture table can still look dense after hiding side panels, but its
horizontal scrollbar keeps every column reachable. A broader run had 18 passes
and one `Backup failed catalog schema validation` error during concurrent
database changes. The affected merge/save/reopen test passed on the stable
snapshot; the broader run is not claimed as passing.

The linked-texture table now exposes a horizontal scrollbar, and its local
preview automatically collapses at narrow detail-pane widths and restores on
widening if it was automatically hidden. Explicit preview hiding is retained.
A populated rendered GUI regression passed in light and dark themes. The
populated entity-card journey has since been rendered and inspected at
900×650, 1280×720 and 1920×1080 in both themes. This does not establish that
every linked-texture-table or dialog layout is readable at every size.

The game-library table now keeps its configured columns from shrinking into
unreadable headings: a horizontal scrollbar appears when the viewport is too
narrow and hides again when the columns fit. Its action toolbar reflows to
three columns at 900×650. The Review Center queue similarly puts texture and
game identity first and uses narrower column widths in its compact table. The
populated library, entity-card, and Review Center layouts were captured and
inspected at 900×650, 1280×720 and 1920×1080 in both themes. Seventeen
game-library/encyclopedia tests and 53 Review Center tests passed; four
gallery/inspector integration tests and two inspector/atlas tests also passed.
The focused Review Center geometry/theme test passed and asserted that its
selection, preview, queue actions and compact identity columns remain usable.
These are Linux/Xvfb synthetic-catalog checks; real catalogs, native
Windows/DPI, and all secondary workspace/dialog layouts remain unverified.

The schema-validation failure had no saved traceback, so its original cause
cannot be identified from the report. A new barrier-synchronized regression
starts two automatic backups while both connections upgrade a schema-v24
catalog. Both backups pass strict full validation and the source reaches v25.
This concurrency case passed, but does not prove it reproduces the previously
reported failure; validation was not weakened. The focused runs passed six
automatic-backup and 24 rendered local-version review tests, plus 16
encyclopedia/community tests.

Review Center cards now distinguish documentation/classification from
evidence/file health, and counts, search controls, and details reflow. The
overview collapses and evidence moves beside the queue at 860×700; three
populated test rows remain visible. Thirty-eight focused tests passed, including
light/dark rendering at widths 520, 860, 1120, and 1600 px. Missing-image
details were subsequently bounded as described above; Windows and real catalogs
remain unverified.

Local-version review, inspector, and preview selection now use bounded SQLite
pages. Review selections persist across pages; the former 10,000 Select All
limit was subsequently removed as described above. The inspector retains
preferred selection, shows missing files and permits one pinned cross-page
comparison. A final 269-test focused GUI/backend regression passed, including
stale pages and 1,005 selected versions. An earlier broader run had two
failures: a narrow inspector layout regression was fixed, and a pre-existing
review-window callback expectation was corrected and strengthened.

The home overview now calculates four-state documentation totals and validates
recent game identities on a cancellable background SQLite reader. Three
rendered Linux/Xvfb tests passed for status counts, identity filtering,
responsive navigation and stale catalog results. Native Windows and real
catalog validation remain open.

Reverse-image search now links a selected result to its texture and retains the
dialog if navigation is cancelled or its catalog snapshot is stale. Two focused
rendered Linux/Xvfb tests passed; native Windows and real-catalog use remain open.

Encyclopedia hierarchy root counts now use the shared documentation status for
direct associations in the selected release; descendant textures remain
separate. Thirteen focused status tests passed, including rendered hierarchy
tests. Live Monitoring's populated directory and activity tables now offer
horizontal scrolling, compact contextual actions, and a reflowing main toolbar.
Four focused Linux/Xvfb layout and navigation tests passed, including light and
dark themes at 900×650. Native Windows/DPI and real-catalog acceptance remain
open.

Completed SQLite scans now save paginated historical summaries and outcomes,
offer identity-checked navigation, and export path-free metadata. Failed or
canceled integrations roll back the summary. Canceled scans, monitoring imports
and scans predating this change do not have summary records. Exports now use a
cancellable background worker and atomic publication. Twenty-eight focused
scan/history tests passed, including Linux/Xvfb GUI coverage and catalog-switch
cleanup. An earlier run failed after Tk finalizer warnings; the test cleanup was
adjusted for the passing rerun. Schema v25
adds history and version-rejection storage; back up before upgrade because
older application versions may not open upgraded catalogs.
History sorts by completion time descending and insertion ID for ties; tests
cover pagination and both cases. The final scan-worker options match its
signature, including semantic folder rules. Cancellation before publication
leaves no partial report; a request after the final check may finish the report.

The release overview's missing-description count and its linked review filter
now include generated folder/filename suggestions, alongside empty descriptions.
One synthetic SQLite regression and one rendered Linux/Xvfb navigation regression
passed, including a different release; native Windows and real-catalog
verification remain open.

The game overview now opens the existing Review Center for an exact release.
Its optional counts and queues reuse the catalog's existing review models for
documentation, classifications, image suggestions, missing preferred images,
duplicate targets and file-version conflicts. Folder suggestions use the
selected root and release. Archived scan-recognition history is release-scoped
only for successful integrations linked to a current texture in that release;
unresolved history remains available in the catalog-wide view. Gallery actions
now link the selected texture to the
existing inspector, documentation, local-version and LOD workflows; the
community-sharing window is reused instead of repeatedly opened. These changes
do not establish native Windows/DPI or real-catalog acceptance; broader
workspace usability and Tk worker/finalizer validation remain open.

Schema v23 adds the indexed recognition-history lookup and upgrades v22
catalogs on open. Older application versions may not open upgraded catalogs;
back up first. Synthetic checks passed 124 release-review/rendered GUI tests,
156 migration/backup tests, 53 staging/integration tests, and two rendered
folder-rule creation/apply/undo/redo tests. Follow-up regressions now explicitly
resolve conflicting semantic role evidence before confirming a folder
suggestion. Rescans preserve an existing confirmed source kind when new
non-empty evidence conflicts, allow missing source-kind evidence to clear the
stale source-kind value, and retain confirmed classification/workflow fields.
The earlier 1,000-version/no-cancellation limitation has been superseded:
folder-rule application now pages through indexed version paths in batches of
500, runs in the existing background review worker, reports progress, supports
cancellation with transaction rollback, and participates in undo/redo. The
shared four-state documentation model also drives replacement-target coverage
aggregates, rows, status filters, and selected-record exports. The committed
scan-review dialog summarizes recognition outcomes, saved folder-rule
classifications, source-folder suggestions, and skip reasons, and links to the
existing recognition and folder-suggestion review queues. Filtered folder
suggestions can be rejected or reconsidered across all pages; stale-scope
guards, persistent rejection evidence, cancellation rollback, and undo/redo
protect those operations. Local-version confirmation supports selections
larger than 500 by applying bounded batches atomically after cancellable
background fingerprint checks. Local-version role/workflow suggestions can now
be rejected or reconsidered with stale-evidence checks and transactional
undo/redo. Rejection and reconsideration no longer have a 500-version ceiling;
verification and bounded transactional background updates are cancellable and
roll back together. One rejection per version remains until reconsidered.
A focused 70-test version-review run passed, including rendered GUI and
migration tests. In-memory catalogs update synchronously. Cancellation after commit reports success
and retains undo rather than claiming rollback.
Latest focused verification on the updated snapshot, using temporary
Tk/Pillow libraries and Linux/Xvfb: `test_file_version_classification`,
`test_semantic_folder_review`, and `test_review_center_filtered_semantic`
passed **76 tests**, including 1,005-version atomic classification/undo,
filtered all-page folder rejection/reconsideration, cancellation and stale
scope guards. `test_texture_coverage`, `test_documentation_status`, and
`test_scan_streaming` passed **34 tests**, including rendered scan-result
summary/navigation and four-state coverage filtering. Four additional targeted
tests passed for the Review Center fixture guard, game-library status card, and
packaged scan success/error smoke paths. Follow-up focused runs passed **36
background-scan/activity tests** and **130 review, community-hub, package-smoke,
coverage, documentation, and scan tests**. The previously failing compact
community toolbar and concurrent cancellation checks pass in these reruns.
Python compile and `git diff --check` passed. The full Linux/Xvfb suite ran
**1,160 tests** with one failure in deterministic portable-manifest fixture
regeneration. The fixture builder now isolates persistent deterministic IDs
from savepoint UUIDs; six fixture tests, four compatibility tests, and two
different-hash-seed determinism checks passed. The full suite has not been
rerun. Native Windows/DPI and populated real-catalog acceptance remain
unverified.

Earlier focused verification: `test_file_version_classification` and
`test_texture_coverage` passed **38 tests**; `test_scan_recognition`,
`test_scan_evidence`, and `test_file_version_classification` passed **86
tests** with the temporary Pillow environment; `test_folder_workflow_gui`
passed **2 rendered tests**; three targeted gallery/identity GUI regressions
passed; and the Tk-enabled `test_app` module passed **243 tests** under
Linux/Xvfb. The `test_app` run first found a game-overview fixture whose Tk root
remained at its 1×1 default; assigning a realistic test geometry restored
rendering without changing its assertions. These are synthetic checks only,
not full-suite, native Windows/DPI, or populated real-catalog acceptance.
An additional 33 focused tests, including rendered GUI tests, passed after
including the selected root in folder-rule matching.
Live Monitoring now exposes the existing game overview for a uniquely matched
record, after checking active-catalog, revision, and exact event-release
identity. The Community databases action row uses the shared responsive
toolbar. Rendered regressions were added for both behaviors. They could not be
executed in this environment: Python lacks `tkinter` and Pillow, and installing
the system GUI packages is not permitted here. The initial test invocation
failed at module import, so no rendered tests are claimed as passing; rerun
these focused checks under Linux/Xvfb.
Two focused community-hub tests passed under Linux/Xvfb, covering the privacy
explanation, repeated open, child destruction, close/reopen and Escape. A
broader `test_community_workflow_gui` attempt encountered unrelated pre-existing
merge-test fixtures lacking `_resolve_sqlite_lod_family_conflicts`; that module
is not claimed to pass.
Linux/Xvfb gallery, inspector, file-version, paging, preferences and detail
regressions passed 112 tests. After the version-review teardown guard, 15 tests
passed across `test_file_version_review`, `test_inspector_ux` and the
multi-game gallery-to-inspector journey. These synthetic tests do not replace
native Windows or populated real-catalog acceptance.
The release review, correction, application, conflict and conflict-entrypoint
regressions previously passed 316 tests under Linux/Xvfb. The four reproduced
minimum-width failures in `test_conflict_review_ux` are now fixed by shortening
the bulk-cancel label. The release overview aggregates now use the existing
cancellable SQLite reader; stale results are rejected on release, catalog or
generation changes. Conflict candidates apply exact release scope inside the
grouping CTE, while duplicate-target queries already applied release scope
before grouping.

A focused final Linux/Xvfb run passed **73 tests** across
`test_release_review_hub`, `test_conflict_review`, `test_conflict_review_ux`,
`test_community_workflow_gui` and `test_game_library_ux`. The added synthetic
catalog workflow inserted **10,000 textures across two releases**, blocked the
first overview reader, verified the Tk loop remained responsive, switched
releases and confirmed cancellation/stale-result rejection. It then checked
the selected release's **5,004** overview textures, one conflict count and one
filtered conflict row. A separate **11-test** targeted run passed the
active-catalog selection guard, stale Review Center count handling,
release-scoped duplicate/conflict counts and file-version dialog teardown.
Outdated community merge doubles were updated to provide the existing LOD
resolver, and assertions still verify the merge arguments. These are focused
synthetic Linux/Xvfb checks; native Windows/DPI, real-catalog performance,
and full-suite acceptance remain outstanding.

The existing LOD review now compares path-free normalized samples at 16×16,
8×8 and 4×4, including edge structure. It offers review-only possible-LOD,
resized-version and recolor/related-variant hints, and includes dimensions,
aspect ratio and confirmed category/entity-role documentation as corroborating
evidence. None of these hints creates an LOD family or proves identity.
`test_image_fingerprints` passed **41 tests**, including synthetic reduced-detail,
resize, recolor and documented-context cases.

The release overview now reports encyclopedia-entry, LOD-family and local-file
version counts and opens the existing encyclopedia filtered to that release's
LOD families. Back navigation restores the overview and forward navigation
restores the filtered encyclopedia context. A Tk idle geometry update is needed
before checking that the repacked overview is mapped. `test_game_library_ux`
passed **12 rendered tests** and the Tk-enabled `test_app` suite passed
**242 tests**, all under Linux/Xvfb. Existing populated workspace checks cover
light and dark themes; this is synthetic acceptance, not native Windows/DPI or
real-catalog validation.

Rotation and mirror-aware review matches now compare normalized samples under
the eight square symmetries when direct comparisons do not match. Evidence
reports the candidate orientation and numeric distance; the synthetic negative
rearranges same-histogram colored regions and is not suggested. This remains
same-release category evidence, not texture identity. Resolution-normalized
fingerprints already support differing source sizes. Bounded repeated-quadrant
matching now suggests possible shared atlas/tiling content when informative
regions repeat; after code review the RGB and perceptual-distance thresholds
were tightened to reduce matches from broad similar backgrounds. This is
review-only evidence, still scoped to confirmed examples in one exact release.
`test_image_fingerprints` passed **41 tests** with Pillow 13.0.0 on Linux.
Multiscale and recolor/related-variant hints are implemented in the existing
LOD review, but their accuracy on real user catalogs has not been evaluated.

Scan redo now replays the inverse of scan undo's captured row changes, with
target-state checks before mutation. Tests cover repeated undo/redo, later edits,
recreated identity conflicts and search/version/relationship restoration. The
196-test database, scan-recognition and scan-evidence run passed, as did one
rendered scan relink/undo/redo workflow.

The two prior Review Center fixture errors were test doubles missing the new
paginated scan-recognition method. Adding empty paged results to those doubles
restored the Tk-enabled `test_app` run: **235 tests passed** under Linux/Xvfb.
Separately, two folder-related failures reproduced on the unchanged baseline:
the role test contained contradictory semantic role evidence, and a confirmed
rescan incorrectly expected source-kind evidence to be cleared. The role test
now records the explicit reviewer correction before confirmation; scan updates
refresh source-kind evidence independently while retaining confirmed
classification and workflow decisions. Focused verification of these changes
is listed in the latest checkpoint below. Native Windows/DPI and real-catalog
testing remain open.

Shutdown handling now binds scheduled Tk callbacks to their owning widget,
waits for integrity/restore workers before delivering results, and defers
working-directory, scan-staging, and scan-review database removal until active
readers exit. Blocked worker/root destruction, child-dialog timer release, and
deferred scan cleanup are covered; four lifecycle cases passed five repeated
runs. The complete Tk-enabled `test_app` module passed **241 tests**.
Teardown-focused suites passed **91 tests** across six GUI modules. The
historical intermittent Tk `Variable`/`Image` finalizer warning is not claimed
resolved: this is synthetic Linux/Xvfb coverage, not exhaustive worker-path or
native-Windows teardown validation.

The existing game overview reports missing descriptions for its exact release
and links to the existing filtered review queue. It also summarizes
encyclopedia entries, LOD families and local file versions, and routes to the
existing encyclopedia with exact release scope and the LOD-family filter.
Back/Forward restores the applicable query, release scope and selected row, and
rejects filter values no longer present in current choices. A compact Entities
menu now opens the existing encyclopedia directly to Character, Creature,
Object, Building or Location entries within the exact release; nested locations
remain in the location view. The rendered workflow checks two releases and
Back/Forward restoration. `test_game_library_ux` passed **13 rendered tests**,
including populated light/dark checks at 900×650 and 1280×900; the Tk-enabled
`test_app` suite passed **242 tests**. These synthetic Linux/Xvfb results do
not establish native Windows/DPI or real-catalog acceptance. Broader
gallery/inspector presentation and other contextual handoffs remain.

Same-release visual category evidence now compares color histograms along with
existing image evidence and reports measured distances. Imported confirmed
examples and candidates can use the existing portable histogram and perceptual
hash without a pixel grid; older descriptors lacking histograms cannot use that comparison.
No manifest format change was needed. A 64-test focused synthetic run covered
image fingerprints, scan evidence and the recognition queue, including
portable import and catalog reopen. These comparisons remain uncertain and
require review; global histograms lose spatial detail and real-catalog
recognition accuracy has not been established. Grid-free comparisons require
histogram, perceptual hash, dimensions and alpha counts. Repeated-region
evidence now covers possible shared atlas/tiling content; explicit multiscale
LOD, recolor/related variants and broader material/entity/role/LOD recognition
remain open.

Review Center count cards link directly to the existing global queues, clearing
the current search. The documentation count and queue now use the same fields.
A focused Linux/Xvfb workspace run passed 39 tests; a populated summary-routing
test exercised light and dark themes at 900×650 and 1280×900. A broader `test_app` run had 235 tests
and passed after fixing the two test doubles. This is not a full-suite or
native-Windows acceptance result.

Scoped recognition now shows why save attempts were skipped, including
previously reviewed decisions and evidence changed concurrently, and suggests
retrying stale results. Eleven focused queue and rendered Tk checks passed. The focused
`test_scan_recognition_queue` run passed six tests using Pillow 13.0.0 on Linux,
including preservation of a concurrently updated suggestion. This synthetic
test does not establish real-catalog recognition accuracy.

Scoped recognition can now process a snapshot of the selected release and
observed folder in bounded batches without navigating every page. Progress,
cancellation and saved evidence are available in the staged browser; changing
scope cancels the worker, while changing pages retains completed evidence.
Folder-hierarchy suggestions now travel with this saved evidence and render
their confidence, category, entity/role/context hints and explanation. Exact
documented targets have a guarded navigation action. Source/version and
semantic context remain review evidence, not proof of an entity or a catalog
classification.

The staged browser now connects signature-checked decisions to explicit
confirmation, correction and rejection controls. The application scan worker
uses the existing transaction-aware source-classification callback, and
reviewed documentation is applied only to exact mapped targets under
stale-evidence checks and authored-metadata safeguards. Before the disposable
staging file is removed, reviewed and unresolved suggestions are archived into
schema v22 and remain available from the Review Center after catalog reopen.
Semantic/entity/category/LOD metadata is not integrated for ambiguous or
incomplete identities; those decisions remain durable review evidence.

Focused synthetic queue tests processed 5,000 staged records in batches of at
most 100 and checked cancellation and page-independent scope. Populated
Linux/Xvfb checks exercised saved-evidence navigation in both themes and guarded
exact-target navigation. Separately, implementation agents reported 58 staging,
20 evidence and 37 scan-recognition tests passing. These do not establish native
Windows, real-catalog accuracy, full-suite behavior or resolution of Tk
finalizer warnings.

Observed-folder browsing is now available in the live scan discoveries
workspace. The disposable staging SQLite store indexes root-relative folder
facets and supports paginated selection of a folder with nested descendants;
release/source/text filters compose with it. The UI labels these observed
paths separately from catalog folder context and semantic guesses. Exact
recognition aliases now include dungeon/area locations, interior/exterior
contexts, additional materials, texture-map roles, and body-part roles. These
are medium-confidence review suggestions only; they do not replace confirmed
documentation or establish exact entity/replacement identity.

The scan browser offers **Suggest categories for page** for the current
filtered, paginated staged results. The batch is capped at 50 and includes only
records with provisional exact-release/new-target evidence; each record's
confidence and evidence remains available when selected. Progress is reported
per item, and the batch can be canceled or is canceled when search, release,
folder, or page scope changes. Review decisions are now saved with
compare-and-set signatures, integrated only when exact identities and evidence
permit, and otherwise retained for later review. These hints never make visual
entity or replacement-target identity claims.

Validation with temporary Tk 8.6/Pillow 13.0.0 and Linux/Xvfb:

- `xvfb-run -a env PYTHONPATH="/tmp/ps2tdb-tk-runtime/usr/lib/python3.12:/tmp/ps2tdb-tk-runtime/usr/lib/python3.12/lib-dynload:$PWD" LD_LIBRARY_PATH="/tmp/ps2tdb-tk-runtime-blt/usr/lib:${LD_LIBRARY_PATH}" python -m unittest -v test_live_scan_gallery`
  — **9 tests passed**. The populated synthetic scan contains 65 files and
  checks nested folder selection, release-filter composition, paging, selection
  retention, active-scan refresh and cleanup. The folder workflow was rendered
  in both light and dark themes.
- `python -m unittest -v test_scan_staging test_game_identity test_semantic_folder_review test_scan_recognition test_scan_streaming test_scan_evidence`
  — **141 tests run, 9 skipped**, no failures. Skips are reported by the
  suites; this is focused regression coverage, not a full-suite result.
- Current batch-recognition verification: `test_live_scan_gallery` — **11
  rendered tests passed**; `test_scan_staging test_scan_evidence
  test_scan_recognition` — **59 tests passed**; combined fingerprint,
  recognition and staging backend run — **94 tests passed**; and
  `test_app.SQLiteWorkingGuiIntegrationTests` — **112 tests passed**. Rendered
  coverage checks page eligibility, confidence/evidence display, per-item
  progress, scope-change cancellation, stale-result rejection and unchanged
  staging statistics. These use synthetic records (with mocked page-evidence
  generation for interactive cancellation); they do not establish real-catalog
  suggestion quality or Windows/DPI acceptance.
- Current connected workflow verification: `python -m unittest -q
  test_scan_recognition_queue test_scan_staging test_scan_recognition` — **70
  tests passed**. With temporary Tk/Pillow and Linux/Xvfb,
  `python -m unittest -q test_live_scan_gallery` — **18 rendered tests passed**.
  A populated actual-folder scan was paused at the integration boundary, its
  staged suggestions were confirmed/corrected/rejected in the GUI, the real
  integration worker completed, staging was deleted, and the catalog was
  reopened with all three decisions plus one unresolved suggestion intact. A
  separate worker regression applied a confirmed replacement classification
  only to its exact mapped target. The archive regression found and fixed
  tuple-style access to SQLite review rows. Closing the scan browser now clears
  its state/widget references and collects Tcl-variable cycles on the UI
  thread; the 18-test rendered suite passed without Tk finalizer warnings.
  These are synthetic local-file acceptance results, not the user's catalog,
  Windows/DPI testing, or proof of application-wide lifecycle stability.

The observed-folder facet is a navigation/filter aid, not automatic
classification of directory purpose. Broader multi-source recognition for
materials, locations, texture roles and LOD relationships, additional
application workflows, real-catalog acceptance, native Windows/DPI testing,
and application-wide Tk lifecycle validation remain open.

### Responsive visual workspace follow-up

- Guided setup uses responsive profile, scan-option and footer action rows,
  expanding path entries and bounded help wrapping. Seven rendered tests pass,
  including action bounds at 610×470, 900×690 and 1200×900.
- Encyclopedia hierarchy examples have larger local previews, documentation/
  dimensions/source/exact-target summaries and guarded direct navigation.
  Review Center switches between stacked and side-by-side evidence, wraps
  explanations, and clears stale matched-example actions and detail scrolling.
  Populated tests exercise both themes at 900×650, 1280×720 and 1920×1080.
  The focused workspace regression run passed 65 tests under Linux/Xvfb.
- Destroying an inspector/comparison parent now cancels decode polling and
  releases queued/visible images. All 23 inspector tests pass, including
  parent-destruction cleanup. This does not close application-wide finalizer
  and worker-shutdown acceptance.
- The historical 271-test application checkpoint had one original-version
  comparison-label assertion failure, reproduced with unchanged baseline
  application code. The rendered synthetic encyclopedia journey now passes
  both Original and Replacement comparison-label assertions under Linux/Xvfb.
  The full application suite was not rerun for this checkpoint; native
  Windows/DPI tests and full real-catalog acceptance remain necessary.
- Larger application-shell, gallery, scan/recognition and workflow improvements
  remain open. No packaging workflow was dispatched. Actual Manifest v1 consumer
  work belongs in the separate Mod Manager repository, not repeated inspection here.

Encyclopedia cards show bounded descriptions, and Back/Forward preserves entity
search and filter context while respecting canceled unsaved texture drafts.
Ten focused tests passed under Linux/Xvfb. Rendered card checks used 900×650
and 1280×900 in light and dark themes; the application minimum size prevented
testing at 610×470.

Local version comparison now provides fit, zoom, keyboard panning, overlay
blending and responsive controls, with cleanup for slow image workers. The
inspector suites passed 22 tests under Linux/Xvfb; rendered checks covered
680×480 and 1400×900 in simulated light and dark themes. Native Windows,
real-catalog acceptance and broader Tk lifecycle validation remain open.

Guided setup can validate a selected first-scan folder and reveal the resulting
diagnostics without starting a scan. Six focused tests passed under Linux/Xvfb.
Rendered checks covered 610×470 and 1200×900 in light and simulated dark
themes; existing text clipping remained in the large views at that checkpoint,
before the responsive follow-up above. Native Windows and
real-catalog acceptance are still required.

The separate Mod Manager was rechecked read-only at default-branch commit
`64be86df70728f4212b516ffe82d61cdeab74957`. Its catalogue loader expects
JSON arrays of mod entries; it is not a consumer of this application's
manifest-v1 object. GitHub code searches for `ps2tdb`, `manifest_version`,
and `texture_file_versions` returned no matches. Search results do not prove
the absence of every possible integration; no actual manifest import or update
acceptance was run. Cross-application acceptance remains open.

Same-release visual category suggestions now retain bounded, path-free
references to the confirmed catalog example that contributed the strongest
visual match: its exact texture/target identifiers, target filename, original
or replacement image role, heuristic match score, and explanation. The Review
Center displays this evidence and offers direct navigation to the example
texture. Before a category is confirmed, the example's release, confirmed
category association, target identity, and current available-image fingerprint
are revalidated; visual similarity still does not identify an entity or
replacement target. Focused `test_image_fingerprints test_scan_evidence`
passed **49 tests**. The rendered Review Center suite passed **25 tests** with
temporary Tk 8.6/Pillow and Linux/Xvfb. This is synthetic validation, not
acceptance on the reported real catalog or native Windows.
The full Tk-enabled `test_app` module also passed **234 tests** in 42 seconds
with no finalizer/worker-shutdown crash observed. This single run does not
establish that the previously reported intermittent lifecycle issue is fixed.

The separate Mod Manager was inspected read-only at commit
`64be86df70728f4212b516ffe82d61cdeab74957`. Its `TextureHashDB` indexes
registered pack entries by filename and content hash, and its
`LoadOrderManager` stores priorities by serial; these do not by themselves
establish release-aware manifest matching. `README.md` now describes the
exported v1 fields, LOD association metadata, consumer safety requirements,
and acceptance cases. Schema v21 and the existing file-version review window
now support independently editable version notes, provenance, confidence,
organized/unorganized dump classification, active/inactive/backup/WIP
replacement classification, and review status. Manifest v1 optionally shares
those documentation fields with exact release/target identity, file/image
characteristics, and version fingerprints. Import retains them as unavailable
metadata placeholders; local paths, availability, installation state, and
image bytes remain private. The updated **5-test manifest fixture suite**, 19
version-classification/migration tests, and the 127-test SQLite catalog class
passed: `python -m unittest -q test_database.SQLiteCatalogTests
test_portable_manifest_v1_fixture test_file_version_classification`. The
existing file-version GUI suite could not run in this environment because its
Python lacks `tkinter`; this is not UI acceptance. No manager consumer was run,
and cross-application compatibility remains unverified.

`examples/portable-manifest-v1-synthetic.json` is generated from the existing
seed via the production exporter and exercises synthetic release and target
identities, shared hashes, documentation/classification associations, and
ordered and unordered LOD families. The synthetic manifest now also carries
multiple local PNG/DDS version descriptions for one exact target without
including local paths or image data, and now exercises version notes,
provenance, confidence, and reviewed source classifications. The producer's model supports optional
field-level provenance and confidence for entity names, descriptions and tags;
legacy fields are not automatically upgraded to confirmed. Imported metadata
update behavior and preservation of manager-owned settings must still be
verified against the actual separate manager. The five fixture tests now pass
after regeneration. The separate manager was not tested.

Interactive LOD-family merge review now compares the full existing/incoming
membership, order, shared documentation, and member annotations. Reviewers can
keep either family or manually compose and order mapped members; local image
previews load on demand and are size-bounded. Shared documentation remains in
the existing entity-field review. The merge validates current and incoming
family signatures and mapped release/target identity inside the transaction;
stale evidence or invalid membership rolls back without partial writes. With
temporary Tk 8.6/Pillow 13.0.0 and Linux/Xvfb, the rendered dialog test verified
both local previews and manual ordering. `python -m unittest -v
test_community_encyclopedia` passed **14 tests**,
`python -m unittest -v test_database.SQLiteCatalogTests` passed **129 tests**,
and the scan evidence/recognition suites passed **43 tests**. These synthetic
and focused tests do not establish native Windows acceptance or interoperability
with the separate Mod Manager; both remain open.

LOD-family editing now allows annotations for each selected member's role and
usage context in that family. These are stored on its family association,
separately from shared family documentation and individual texture fields.
The notes do not change the association's classification fields; existing
nonstandard roles and contexts remain distinct. The LOD comparison layout now
reserves room for image previews and separates its actions. A populated light
theme Linux/Xvfb screenshot with two local images was inspected at 1120×992;
subsequent 720px layout and dark-theme checks are described below. This is not
native Windows acceptance. After the preceding layout change, the focused
`test_image_fingerprints`, `test_reverse_image_search_gui`, and
`test_community_encyclopedia` run passed 50 tests under Xvfb; the rendered
preview regression also passed independently.
Folder recognition adds exact aliases and explains descendant roles;
conflicting role evidence stays unresolved rather than selecting the first
match. Staged scan review now also offers an explicit visual-category
suggestion action for a selected newly discovered replacement target. It
fingerprints only after exact game/release identity is uniquely resolved,
compares to a bounded set of confirmed examples from that same release, and
returns transient review-only hints; ambiguous releases, missing local images,
paths, and image bytes do not enter the suggestion result. The scan evidence
and recognition tests exercise exact-release scope, ambiguity, and unavailable
files. No real-catalog or native Windows acceptance has been completed.

The final combined CodeQL review could not start because its tool budget was
exhausted. An earlier recognition review reported no alerts, but that is not
evidence of a completed scan of the final combined changes.

Two additional synthetic manifest-v1 tests passed for matching-hash records
across different releases/targets, classification associations, unknown
optional fields, path/byte exclusion, and transactional rollback on malformed
metadata. They exercise this application's importer and exporter, not the
separate Mod Manager. Actual cross-application acceptance remains open.

The previously reported 14 recognition errors were reproduced in
`test_catalog_identity`. Fixtures now initialize local-directory and scan UI
state and use the worker's current snapshot/options and result shape, without
removing identity or snapshot assertions. With Tk enabled under Xvfb,
`python -m unittest test_catalog_identity test_game_identity
test_semantic_folder_review test_scan_staging test_scan_recognition` passed
**148 tests**. Native Windows and real folder-tree acceptance remain open.

The LOD review now reserves space for the candidate table and comparison
previews at 720px height. Its family editor scrolls independently, follows
keyboard focus on resize and toolbar reflow, and supports multiline shared
notes; member and texture annotations stay separate. Candidate evidence can
scroll horizontally, member and category lists scroll vertically, and
spinboxes follow light/dark theme colors. A populated 1120×720 view with two
local previews was visually inspected in both themes under Linux/Xvfb; the
850×640 minimum and keyboard focus visibility were also exercised.
`test_reverse_image_search_gui`, `test_image_fingerprints`, and
`test_community_encyclopedia` passed **50 tests**; `test_appearance_persistence`
and `test_monitor_gui` passed **29 tests**. These are focused results, not
native Windows or real-catalog acceptance; intermittent Tk finalizer issues
remain under investigation.

Interactive resolution of conflicting LOD orders during community merges now
reviews full-family membership, order, shared documentation, and member
annotations; the reviewer can keep either side or manually compose the ordered
family. The resolver uses the transaction's exact texture and entity mappings,
including saved mappings and skips, and validates stale signatures before
atomic application. Ambiguous or invalid membership rolls back; filename/hash
similarity alone never establishes identity. Synthetic SQLite and rendered Tk
regressions passed. Real-catalog and native Windows acceptance remain open.
Representative exchange with the separate Mod Manager remains unverified
because only this application's portable-manifest producer and consumer were
available.

File-backed SQLite Review Center corrections now run on a background writer
for source classification, generated-description provenance, and rejection
of exact correction evidence. The activity strip exposes progress and
cancel; row-delta undo is transferred in bounded batches before the writer
commits. A changed folder, filename, source, applicable folder rule, or
rejection signature aborts the transaction. Confirmed local-version
classifications remain untouched. Review correction buttons explain their
effects, and Return opens the selected texture from the queue. In-memory
catalogs retain the existing synchronous path.

Semantic-folder and image-content confirmation, correction, and rejection
also use a cancellable background writer for file-backed catalogs. Semantic
evidence is re-fetched for the reviewed page/root/rules before the transaction;
category correction records the original evidence as rejected. Image suggestion
fields are revalidated before the category-only change. The streamed undo
capture is imported before commit; cancellation or stale evidence rolls back
the whole operation. In-memory catalogs retain synchronous behavior.

The texture workspace now distinguishes an empty catalog from a populated
catalog with no results and directs users to Clear filters without resetting
their selections. Community merge confirmation and completion report the
selected encyclopedia field decisions by field, distinguishing keep-existing,
use-incoming, and combine counts; fields without a choice retain their existing
values. Python Tkinter was restored from temporary Ubuntu packages outside the
checkout and the pinned Pillow requirement was installed. Under Xvfb,
`test_table_paging` passed **11 tests**, `test_community_workflow_gui` passed
**12 tests**, the semantic-dialog destruction regression passed, and the
portable manifest v1 fixture test passed. A stalled SQLite query shutdown test
also passed: the GUI-thread wait returned promptly and the temporary working
directory remained until both held reader and saver workers exited, then was
cleaned. The manual-cover fixture regression passed under Xvfb with unchanged
cover assertions. This is
Linux/Xvfb evidence only, not native Windows or real Mod Manager acceptance.

Filtered conflict decisions now apply in a cancellable writer transaction
after a background snapshot of at most 25 undecided groups. The write
revalidates each exact target signature/hash, the 32-version bound, and
undecided state. Undo rows transfer in bounded batches before commit.
`test_conflict_review.ConflictReviewTests.test_background_filtered_decision_streams_undo_and_rechecks_hashes`,
`test_conflict_review.ConflictReviewTests.test_background_filtered_decision_cancellation_rolls_back_after_capture`,
and `test_conflict_review.ConflictReviewLifecycleTests.test_requests_coalesce_and_close_never_joins`
passed. `test_review_center_corrections.ReviewCorrectionWorkerTests.test_classification_worker_streams_corrected_semantic_decision_for_undo`,
`test_review_center_corrections.ReviewCorrectionWorkerTests.test_classification_worker_rejects_image_evidence_and_streams_undo`,
and `test_semantic_folder_review.SemanticFolderReviewTests.test_cancellation_after_semantic_progress_rolls_back_confirmation_and_rejection`
also passed.

The manual-cover regression fixture initializes `_cover_thumbnail_deferred`;
no cover implementation or assertion was changed. Its focused test passed
under the restored Xvfb runtime. The earlier checkpoint ran without Tkinter;
the current session restored Tk/Pillow from temporary packages outside the
checkout and reran focused GUI workflows. Shutdown now bounds GUI-thread waits
for save/query/background SQLite workers and defers temporary-directory
removal until surviving readers exit. This does not establish resolution of
intermittent Tk finalizer warnings. No native Windows, large real-catalog, or
full-suite result is claimed. The broader workspace overhaul and external Mod
Manager acceptance remain open.
Directory favorites and recent paths were preserved.

LOD-family editing now supports explicit member order with keyboard and button
controls. Per-association order survives undo/redo, portable manifest v1
round-trips, and same-order catalog merges. Partial order metadata preserves
ranked members and appends unranked members by size; duplicate/malformed
positions use the established size-based fallback. Conflicting orders from
separate catalogs remain rejected as metadata conflicts rather than silently
replacing one another. Image-suggestion generation is tracked as a cancellable
SQLite worker; shutdown interrupts and waits boundedly, and user cancellation
reports as cancellation instead of a database error.

Focused Linux/Xvfb results: `python -m unittest test_image_fingerprints` —
**32 passed**. The combined rendered run
`xvfb-run -a python -m unittest test_reverse_image_search_gui
test_app.SQLiteWorkingGuiIntegrationTests.test_shutdown_cancels_and_tracks_image_suggestion_generation
test_app.TextureCatalogTests
test_app.BackgroundScanTests.test_manual_cover_assignment_uses_selected_release_and_refreshes_artwork
test_review_center_corrections test_semantic_folder_review`
passed **104 tests**, including the manual-cover behavior, correction and
semantic workflows, LOD editor, and worker shutdown. Syntax and whitespace
checks passed. An exploratory
`test_app` run executed 238 tests but reported eight errors; five involved an
incorrectly placed Review Center button update in legacy export, which is now
fixed and covered by the 39 passing catalog tests. The remaining three errors came from Review Center test doubles. Their fixtures
now specify an in-memory catalog and the required semantic-root/search state,
without changing assertions. A subsequent Linux/Xvfb `test_app` run passed
234 tests without Tk finalizer warnings, before the final LOD layout change.
No full-suite pass is claimed. Native Windows, real-catalog ordering
acceptance, divergent-order merge resolution, and remaining Tk finalizer
warnings remain open.

Scan recognition review now offers paginated navigation to committed textures,
saved entity/location associations (including atlas-region links), directly
assigned texture categories, and LOD review. Links show their confirmation
status and are rechecked against the current catalog before opening; ambiguous
scan decisions and uncommitted folder suggestions cannot navigate as records.
The review uses a resizable results/evidence split, both table scrollbars,
reflowing navigation, and theme-aware evidence text; destroying the dialog
also closes and removes its temporary review database.

On Linux/Xvfb with temporary Tk/Pillow support,
`python -m unittest -v test_live_scan_gallery test_scan_streaming
test_scan_evidence test_scan_staging` passed **50 tests**, including real
encyclopedia navigation, atlas links, stale-link and wrong-catalog protection,
page boundaries, dialog destruction, and 760×650 theme checks. A separate
`python -m unittest -v test_scan_recognition test_game_identity` run passed
**54 tests**. Populated 760×650 review layouts were visually inspected in
both themes. The combined GUI run emitted ignored Tkinter `Variable`
finalizer warnings; the cross-thread lifecycle issue is not resolved.
Windows/DPI, real catalogs, and very large numbers of associations per
texture remain untested. Atlas-only category links are not yet listed, and
the remaining cross-workspace UI overhaul remains open.

Conflict review now separates filters and decisions into readable rows,
adds horizontal scrolling for both tables, and supports copying selected
rows. The texture inspector improves narrow-window controls, documentation
actions, theming, and keyboard navigation. Guided setup provides scrolling,
adaptive text, keyboard shortcuts, selectable diagnostics, and clearer
scan/path explanations. Focused Linux/Xvfb regressions passed: eight
conflict-review tests, four inspector tests, and seven guided-setup tests.
These results do not establish native Windows/DPI or real-catalog acceptance.

The import/compare interface displays contributor remappings and collisions
and refuses previews made stale by catalog changes or a newly started scan.
For unsafe contributor mappings, users can now assign a unique incoming ID in
a dedicated review dialog. Incoming IDs that look like local paths are
redacted from the dialog; choices are checked against every contributor in
both catalogs before any backup, then checked again in the atomic merge
transaction. Canceling or leaving a collision unresolved starts no merge or
backup. Incoming revision and entity attribution follows the reviewed IDs.
Portable imports still discard incoming local-file paths and filesystem
timestamps, preserving recipient-local paths. The manifest v1 contract is
unchanged.

Focused Linux/Xvfb evidence: `python -m unittest -v
test_community_workflow_gui` — **10 tests passed**, including inline collision
resolution, rejecting occupied IDs, cancellation, stale-preview protection,
and passing the reviewed map to merge. `python -m unittest -v
test_database.SQLiteCatalogTests -k merge` — **23 merge-focused tests passed**.
Three targeted database tests additionally passed for explicit contributor
remapping, invalid/duplicate mapping rejection, and revision attribution.
This is synthetic Linux evidence, not native Windows/DPI or populated-catalog
acceptance. Interoperability with the separate Mod Manager remains unverified.

Monitoring now links uniquely resolved events to LOD review, explains filters,
and retains selection across outcome changes and navigation across catalog
switches. Twenty-four focused monitoring tests passed under Linux/Xvfb; native
Windows and populated catalogs remain untested.

Conflict review can apply one confirmed decision to a background-snapshotted
filtered batch of at most 25 undecided groups, excluding groups with unknown
hashes or more than 32 versions. The write now runs in a cancellable background
transaction and rechecks current signatures, version bounds, and existing
decisions before changing the catalog. Undo deltas are streamed in bounded
batches before commit. Earlier Linux/Xvfb runs covered 28 conflict-review and
GUI tests; current headless worker regressions cover successful streamed undo,
hash-stale rollback, cancellation after capture, and nonblocking close. This
runner lacks Tkinter, so rendered GUI responsiveness, native Windows behavior,
large-catalog latency, and comprehensive queue coverage remain open.

Local browser navigation now remembers up to 12 validated recent directories
in workspace-only preferences, alongside configured PCSX2 texture and cover
paths. Guided setup offers those paths as quick first-scan shortcuts; scan,
monitored-directory, and local texture-file pickers start from a usable
configured or recent location. The texture picker exposes all formats already
supported by the application. The recent list is not part of portable
contributions. `xvfb-run -a python -m unittest -v
test_workspace_preferences` passed **16 tests**, including rendered shortcut
selection, custom PCSX2 paths, validation/deduplication, preference persistence,
and existing responsive-window behavior. This is synthetic Linux evidence;
native Windows file-dialog behavior, redirected Documents/OneDrive locations,
external drives, and actual PCSX2 installations still require acceptance.

Local directory favorites now add up to 50 custom-labeled bookmarks to the
workspace-only preferences. The manager supports pinning, renaming, copying
paths, unpinning, and retaining unavailable-drive bookmarks with an explicit
availability state. Favorites appear as Guided Setup shortcuts and can serve
as starting locations for the existing native dialogs; the dialogs themselves
remain native and unmodified. Two focused Tk/Xvfb manager tests cover rename
and save plus cancellation without persistence. Native Windows dialog behavior,
drive reconnection, and larger bookmark lists remain unverified.

Selected-texture bulk metadata edits now stream captured IDs through bounded
queues to a separate SQLite writer connection. Cancellation rolls back the
single transaction, and database switching and app shutdown are blocked until
the operation resolves. The existing SQLite undo capture is finalized after
success, and divergence prevents stale undo from overwriting later edits.
Focused worker regressions cover commit, cancellation/rollback, undo/redo, and
stale-edit rejection under Linux. This does not yet make specialized Review
Center decisions asynchronous or expand their bulk scope.

The local-version verification worker no longer retains its Tk review window;
dialog destruction cancels its polling callback and variable trace. The
close-during-verification regression and a combined 63-test
file-version/inspector/reverse-search/database run passed under Linux/Xvfb.
The previously reported cross-thread Tcl finalization abort did not reproduce
in that run; its intermittent cause and native Windows behavior remain
unresolved.

On committed checkpoint `67d9174`, 24 monitoring, encyclopedia-card and
Tk-cycle cleanup tests passed under Linux/Xvfb with Pillow 13. This includes
rendered monitoring interactions but is not a full-suite, native Windows,
or real-catalog acceptance result.

Additional explicit organized/organised texture-dump folder labels now produce
organized-dump evidence; conflicting folder and serial evidence is not
silently resolved. Four focused folder and serial tests passed. Real folder
trees and Windows acceptance remain outstanding.

Mixed scan batches use each staged filename for exact matching and conflict
evidence. Catalog comparison also reports contributor remapping and collisions
using the same attribution plan as merge. Fourteen community and scan tests
passed under Linux/Xvfb, including read-only comparison and atomic rejection.
The import dialog now displays contributor details; interactive conflict
resolution and real Mod Manager interoperability remain unvalidated.
Manifest v1 is unchanged.

The earlier proposed synchronous full-queue operation was not retained;
the bounded filtered snapshot described above is a partial alternative.
Existing selected-record, hash-guarded decisions remain available.

Monitoring now reports outcomes and available recognition evidence for each
file rather than copying the last batch result to every event. It also fixes
workspace initialization and canceled-capture cleanup. Eight focused
headless monitoring/scan tests passed at that checkpoint. Subsequent
monitoring GUI verification and LOD navigation are described above; broader
event explanations and populated Windows validation remain open.

In a targeted Linux/Xvfb run on the committed checkpoint, the Tk-cycle cleanup
and encyclopedia-card tests passed with Pillow 13. Thumbnail workers decode
bytes and the UI poller creates Tk images, but their bounded shutdown joins do
not establish the cause of the historical cross-thread abort. The same run
exposed monitoring workspace initialization and status regressions. It is not
a full-suite or native Windows result.

SQLite folder scans now publish metadata-only discoveries through a disposable
temporary SQLite database, not the authoritative catalog. The Live scan
discoveries window is non-modal, refreshes and pages staged rows from SQLite,
supports text/source/folder-state filters, and offers a paginated, viewport-lazy
thumbnail grid or table with adjustable thumbnail size. Paginated release
cards show staged counts and local PCSX2 covers. It displays title, serial, release
identity, dimensions, image format, transparency, source/folder state,
potential duplicate targets, identity conflicts, and available category,
entity, role and usage-context suggestions as explicitly unconfirmed evidence.
Counters distinguish processed, skipped, staged and review-required items,
including dump/organization/replacement/backup/WIP totals; catalog matching
counts appear during the existing rollback-safe integration.
The staging file is removed at scan completion/cancellation and is never
included in portable contributions. Existing scan spool, catalog transaction,
and manifest v1 behavior are unchanged.

`xvfb-run -a python -m unittest -v test_scan_staging test_scan_streaming
test_scan_recognition test_game_identity` — **78 tests passed** with temporary
Tk/Pillow support. This focused run includes the staged-batch worker regression
and a rendered browser regression covering live refresh, search, organization
filters, and non-modal operation. Repeated runs all passed; some combined
sequences emitted ignored Tkinter `Variable`/`PhotoImage` finalizer warnings,
while another completed without them. The new browser test also passed
independently. The warning cause remains undetermined, and these focused runs
do not establish that the known Tk lifecycle issue is resolved. No full suite,
native Windows/DPI, large real-catalog, or user-data scan was run.

For the current extension, `xvfb-run -a python -B -m unittest
test_scan_evidence test_scan_staging -v` passed 25 tests on Linux with the
temporary Tk/Pillow environment. A subsequent evidence-only run passed 11
tests; staging alone passed 14. These are focused results, not native
Windows or real-catalog acceptance.

The gallery agent also reported 11 focused Linux/Xvfb tests passing across
the live gallery, asynchronous scan/review integration, and LOD evidence.
After integration, scan review can open the committed texture, game overview,
game encyclopedia, and saved associated entity and texture-category links.

Release-scoped folder rules can be suggested when the catalog release resolves
unambiguously. Background catalog evidence identifies exact targets and known
versions only with sufficient release and version identity, and presents
potential replacement conflicts and fingerprint-based LOD candidates as
review-only evidence. No LOD relationship is confirmed from folder names or
visual similarity. Folders without existing semantic evidence yield no
category/entity/role suggestions; incomplete or ambiguous identities remain
unconfirmed. Deferred staging-file cleanup is best-effort if operating-system
I/O remains blocked while the application exits. Wider
encyclopedia, gallery/inspector, Review Center, monitoring, reverse-search,
organization, sharing, and Settings layout acceptance remains outstanding.

## Application-wide UI, GUI, UX and responsive layout milestone

- [ ] Inspect cohesive navigation, game, encyclopedia, gallery, inspector and
  Review Center workflows on populated catalogs in light and dark themes.
- [ ] Verify keyboard access, readable controls, scrolling, dialogs, adjustable
  panels, background progress and cancellation at 1280×720, 1920×1080 and
  narrow window sizes; capture representative screenshots.
- [x] Bound GUI-thread waits for background SQLite work and defer temporary
  working-directory cleanup until surviving workers finish; focused stalled
  query shutdown regression passed.
- [ ] Investigate the monitoring teardown stall and remaining Tk finalizer
  warnings; rerun the full suite without removing or weakening tests.
- [ ] Repeat acceptance on native Windows at representative DPI settings and
  against copies of the reported real catalogs. Linux/Xvfb evidence is not
  Windows acceptance.
- [x] Categorize Settings by appearance/layout, PCSX2 configuration, scanning,
  recognition, fingerprinting, gallery behavior, performance, storage,
  backups and community sharing; persist page size and PCSX2 texture/cover
  paths.
- [x] Explain zero-candidate reverse searches, launch scoped cancellable
  fingerprint generation, and rerun search after fingerprints are saved.
- [x] Implement guided setup diagnostics, persistent PCSX2 installation
  profiles, manual directory overrides, and a recommended first-scan flow.
- [ ] Validate the guided setup against actual Windows PCSX2 configurations,
  redirected/custom roots, and multiple installations.
- [x] Filter monitoring history by event, status, and local-path/details text,
  preserve selection while refreshing, and route review to the selected queued
  file.
- [x] Keep concurrent background-job progress visible and select which job the
  shared cancellation control targets.
- [x] Keep newly discovered SQLite scan records browsable in a non-modal,
  paginated staging view with lazy local previews and unconfirmed folder
  suggestions while preserving transactional catalog integration.
- [x] Let users resolve unsafe contributor-ID mappings before backup; validate
  IDs against the full incoming/current catalogs and preserve attribution in
  the atomic merge.
- [x] Include field-by-field encyclopedia resolution counts and retained-field
  guidance in the reviewed merge confirmation and completion summary.
- [ ] Verify portable interchange against the separate PS2 Texture and Mod
  Manager using real contributions and consumer-side acceptance tests.
- [x] Complete background confirmation/correction/rejection for the identified
  file-backed source, semantic-folder, and image-classification reviews, plus
  bounded filtered conflict decisions with cancellation and streamed undo.
- [ ] Continue diagnosing intermittent Tk finalizer/lifecycle failures and
  other specialized review types not covered by those operations.
- [x] Apply selected-texture and local-directory organization searches in
  SQLite before paging, with filtered counts and page results.
- [x] Present game-library cards title-first with serial, region, revision and
  CRC; wrap documentation statistics and size cards to their chosen cover art.
- [x] Keep cover-size, missing-cover and documentation filters together and
  reflow the groups at narrow widths; clarify what documentation counts mean.
- [x] Show texture filenames by default and surface page-batched local-version
  evidence for original/organized dumps and active, backup, and WIP replacements;
  keep inferred workflow states visibly marked as suggested or unverified.
- [x] Identify original and replacement comparison sides, include their recorded
  workflow, and fit overlay images to small canvases without changing the zoom
  when switching comparison layouts.

Linux/Xvfb, Python 3.12.3, Tk 8.6, Pillow 13.0.0:
```sh
export PYTHONPATH="/tmp/ps2tdb-test-libs/root/usr/lib/python3.12:/tmp/ps2tdb-test-libs/root/usr/lib/python3.12/lib-dynload:/tmp/ps2tdb-test-deps:$PWD"
export LD_LIBRARY_PATH="/tmp/ps2tdb-test-libs/root/usr/lib/x86_64-linux-gnu:/tmp/ps2tdb-test-libs/root/usr/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
xvfb-run -a python -m unittest -v \
  test_game_library_ux \
  test_app.SQLiteWorkingGuiIntegrationTests.test_game_library_renders_release_cards_from_the_current_sqlite_page \
  test_app.SQLiteWorkingGuiIntegrationTests.test_game_library_filters_apply_before_pagination \
  test_app.SQLiteWorkingGuiIntegrationTests.test_game_overview_is_distinct_and_opens_release_scoped_views
```
— **8 tests passed**. The populated library was also visually inspected at
900×650 in both themes with synthetic cover previews and maximum-size images.
Long titles and release identifiers wrap; card metrics/actions remain inside
the card, while large-cover cards naturally require vertical scrolling at this
window height. This does not establish native Windows/DPI behavior, actual
PCSX2 cover discovery, real-catalog usability, or responsive acceptance for
the other workspaces.

The gallery/comparison follow-up was rendered under Linux/Xvfb with the
temporary Tk 8.6/Pillow 13.0.0 test environment. The populated main gallery
displayed the filename plus suggested original-organized, replacement-active,
replacement-backup, and replacement-WIP evidence in both themes at 128px and
320px thumbnails. `test_app.SQLiteWorkingGuiIntegrationTests` passed all 112
tests; `test_file_version_review`, `test_texture_inspector_gui`, and
`test_live_scan_gallery` passed 31 focused tests. This includes the unchanged
Original/Replacement comparison-label assertions and narrow-overlay fit/zoom
regressions. One earlier combined run emitted an ignored Tk `Variable`
finalizer warning; a later repeat of the focused suites passed without it, so
the broader Tk lifecycle warning remains under investigation. Native Windows,
DPI, and real-catalog acceptance remain outstanding.

Organization dry runs show complete candidate paths through all selected rules,
including combinations of ambiguous associations. The preview names ambiguous
rules, collapses duplicate paths, and reports when the 64-destination limit is
reached. The rendered dialog now lets users select one generated relative path;
execution stays disabled while included files need review. The selected override
still passes planner path and exact-filename validation. `test_texture_organization
test_integrity_gui` passed **40 tests** under Linux/Xvfb, including candidate
selection and execution gating at 900×520, plus automatic-backup activity
visibility, completion, and worker-start-failure cleanup. Real catalog, native
Windows, and general responsive acceptance remain open.

Local-version conflict review now explains the selected evidence and decision,
and prevents actions on stale selections while a filtered page is loading or
after a page-load failure.
The focused Linux/Xvfb review suite passed 26 tests; review-type consolidation,
universal undo/redo, and native Windows validation remain open.

Review Center catalog corrections now support bulk rejection of the exact
generated-description and folder-source evidence shown in the queue. SQLite
schema v20 stores rejection signatures locally; changes to the description,
folder, filename, or proposed source evidence make a new suggestion eligible
again. Rejection is stale-checked and transactional, with catalog undo/redo.
The focused regression run passed all 117 SQLite catalog tests and all 30
Review Center queue/count tests under Linux/Xvfb with temporary Tk/Pillow
dependencies. This does not establish review usability on the reported real
catalogs or native Windows; broad queue-level bulk decisions and specialized
review workflows remain outstanding.

The encyclopedia implementation now includes release-scoped entity cards for
character, creature, object, building, and location types, plus paginated
category/nested-collection cards. Cards show local representative previews
when available, readable names, texture/entity/child counts, documentation
status, and original/replacement/version/LOD indicators. Category cards open
their existing release-scoped texture collection. Entity and category cards
reuse the bounded local thumbnail worker/cache and size controls.

The selected linked-texture panel contains inline image and semantic-folder
recognition evidence, with editable category/entity/type/role/usage suggestions.
Users can confirm, correct, or reject multiple selected suggestions; corrections
persist rejection of the original category, decisions are stored in SQLite,
and catalog undo/redo reverses them. This does not make a folder label proof of
identity. Database/API tests passed (35 semantic-folder tests, 117 database
tests, and 25 UI-feature helper tests; the combined database/UI run passed
142 tests). The new rendered GUI regressions
were skipped because Tkinter is unavailable in this runtime. Thus the source
implementation is in place, but native Windows, populated real-catalog,
responsive/theme, DPI, and actual GUI interaction acceptance are not claimed.

The local-version inspector and review table separately display recorded
workflow state/confirmation and folder-name hints. Fixes also restore ttk
inspector construction, selected-version hashes, and initial documentation
display. Nineteen focused GUI tests passed on Linux/Xvfb; native Windows
verification remains outstanding.

Selecting a category or nested entity in the release-scoped encyclopedia
hierarchy displays a lazy local example where bounded lookup finds an
available linked texture; 15 focused hierarchy/query tests passed. These
examples do not prove classification or guarantee that every collection has
a thumbnail.

Portable export now presents an interactive scope choice for selected textures,
current release/game/folder, or the whole catalog. It previews count and sample
metadata before export, while excluding image bytes and local paths. The
142-test database/UI suite (including scope preview/export agreement) passed.
Real contribution review on Windows and
round-trip interoperability with the separate Mod Manager remain unvalidated.

Cover lookup now prioritizes a serial-plus-CRC filename over a serial-only
image even when extensions differ, matches mixed-case filenames and supported
PNG/JPG/JPEG/WebP files, and refreshes a bounded local directory index. The
same asynchronous lookup supplies game-library, game-overview, game-encyclopedia
and recent-game artwork. The overview's cover diagnostics report the selected
configuration, effective folder, requested serial/CRC, matched fallback or
missing directory, and sample unmatched filenames. Cover workers wait when
their bounded output queue is full, and requests deferred by a full input
queue are retried. A 47-test Linux/Xvfb focused run passed; a later 24-test
cover and worker run also passed. The full-suite Tcl cross-thread abort remains
unresolved; an app-only diagnostic run subsequently reported an encyclopedia
card test failure and stalled before completion. Existing profile discovery,
manual assignment, and optional user-triggered downloads remain in use; no
artwork is stored in SQLite. Synthetic Linux/Xvfb coverage passes, but actual
Windows PCSX2 configurations, external drives, OneDrive, and real catalogs
still require acceptance testing.

The Review Center supports a single undoable transaction for eligible selected
generated-description or folder-source corrections, rejecting changed
evidence and mixed ineligible selections. Ten focused correction tests passed;
selected rows can now open local-version review, with a direct missing-file
review shortcut. This is not yet unified bulk review for all suggestion types,
and real-catalog and native Windows verification remain open.

After `a884ac3`, Review Center filters provide separate SQLite-paged queues for
missing game serials, missing preferred images, no available local versions,
available alternatives, LOD-review-ready textures, duplicate replacement
targets, and image suggestions. The all-sources queue excludes the broad image
filter and documentation gaps no longer include missing files, preventing the
overlapping missing-image sources from listing the same file more than once.
Selected records route serial assignment and file relinking to the exact
release/texture and open version, LOD, duplicate-target, or filename-filtered
conflict review in their specialized workspaces. File-version conflicts are
also available as a searchable, SQLite-paged queue; hash-guarded conflict
decisions remain in the specialized workspace.

Image suggestions now persist release/file-version/role/source-hash/fingerprint
evidence signatures. Confirmation verifies the signature against current
available local image bytes. Reconsideration explicitly regenerates evidence
and keeps rejection exceptions scoped to the old fingerprint; the operation
is undoable. Current legacy texture-path fingerprints without a file-version
association remain confirmable when their source bytes still match. Queue
reload disables selected-record actions until a current row is selected.

Focused Linux/Xvfb Review Center, local-version, semantic, image-classification,
hierarchy, gallery, and serial-routing regressions pass after fixes for the
reported queue overlap, legacy fingerprint, and stale-action findings.
Implementation remains partial: universal bulk
confirmation/correction/rejection, persistent exceptions beyond the supported
evidence-specific corrections, and transactional decisions across every
specialized review type remain open.
Monitoring, community interoperability, and broader application-wide UX
milestones remain open. Native Windows/DPI and real-catalog acceptance were not
performed.

Earlier Linux/Xvfb runs reported test-image parent-directory errors, empty
Encyclopedia pane insertion errors, an outdated hierarchy-preview assertion,
and a missing-serial selection failure. The fixture setup, pane insertion,
assertion, and release-specific serial routing have since been corrected, and
their focused regressions pass. The earlier runs are not full-suite or Windows
acceptance.

Live Monitoring presents per-event local preview, source/release context,
unambiguous catalog record, saved file-version classification and entity links,
with direct navigation to the catalog inspector, saved-version review, and
Encyclopedia. Pending recognition rows route to scan review; unknown or
ambiguous paths are not guessed.
Queued captures are discarded if canceled before integration, and previews lost
on catalog switches are retried. Twenty-two focused monitoring tests passed.
Recognition outcomes now follow individual scan decisions; they are evidence,
not proof of identity. Richer candidate explanations, Windows validation, and
populated real-catalog acceptance remain open.

The first implementation slice compacts the Review Center, separates search
and filtering controls, adds horizontal table scrolling and a scrollable
selection inspector, and places secondary tools behind an explicit disclosure.
Scan and scan-integration status/cancellation remain available when switching
between Overview, Review Center, Games, Encyclopedia and Textures. The shared
activity strip now also reports cancellable monitoring-file recognition and
texture-organization progress. Other background jobs do not yet use a single
shared progress surface.

The guided setup now exposes discovered and user-added PCSX2 configurations as
separate local profiles, reads effective cover/replacement directories, and
allows manual paths for portable, redirected, or external-drive installs.
Path validation distinguishes errors from unavailable-but-saveable locations;
the first scan is explicit, cancellable, and retains the established default
filters. The image inspector now presents source/version, dimensions and
transparency above collapsible documentation/classification and advanced
identity/hash sections. Documentation can be edited through the existing
single/batch documentation workflow and refreshed in place; LOD review opens
for the selected catalog record. These changes have source regressions, but no
rendered GUI, native Windows/DPI, or actual PCSX2 configuration acceptance has
been performed in this run.

Focused organization regressions passed (22 tests), along with Python
compilation and diff-whitespace checks. GUI regressions were added for selected
monitor-event review and concurrent job cancellation, but could not run here:
the environment's Python lacks Tkinter. Linux/Xvfb, populated-catalog,
light/dark-theme, and native Windows acceptance remain pending.

Rendered synthetic Review Center captures (light / dark):
[1280×720](https://github.com/user-attachments/assets/b9d96a87-5227-49e5-9e8e-26ca5b51c100) /
[dark](https://github.com/user-attachments/assets/d392eb31-764d-4a47-a01e-37521cb6ac08),
[1920×1080](https://github.com/user-attachments/assets/0dc15b54-8ec2-4582-bc3e-93919b606fc4) /
[dark](https://github.com/user-attachments/assets/e661f275-d8c9-4eb3-bb93-899d9a9aacd5),
[900×650](https://github.com/user-attachments/assets/dfe04c61-1af7-43ef-9891-6bc4f51ed1f1) /
[dark](https://github.com/user-attachments/assets/e88d5afc-7ce8-4762-90e3-254c31f32db5).
The client geometries were 1280×690, 1920×1050 and 900×620 respectively to
allow for the Xvfb window frame. Synthetic populated game, overview and
encyclopedia journeys also passed at 1280×720 and 1920×1080. The narrow
inspector requires scrolling; broader narrow-window layouts remain open.

Linux, Python 3.12.3, Tk 8.6, Pillow 13.0.0:
`timeout 360s env PYTHONPATH="/tmp/ps2tdb-test-deps:$PWD" xvfb-run -a
python -m unittest -v` — **773 tests passed**, with one
`invalid command name ... update` Tk warning and no main-thread destructor
warnings in that run. An earlier combined 84-test GUI sequence emitted
main-thread destructor warnings and timed out waiting for an atlas image.
After the monitoring fixture was changed to perform the normal application
shutdown and collect Tk objects on the main thread, that same sequence passed
without those warnings or the timeout. An earlier monitoring stall did not
recur, so its root cause remains unknown.
`test_app.SQLiteWorkingGuiIntegrationTests.test_review_center_populated_layout_and_global_scan_activity`,
`test_workspace_preferences.ResponsiveWindowGuiTests.test_destroyed_toolbar_cancels_pending_idle_reflow`
and `test_app.BackgroundScanTests` subsequently passed **17 focused tests**.
The lifecycle regression verifies cancellation of an owner-bound pending idle
reflow; it does not explain the remaining unrelated Tk `update` warning.

The Settings menus now group actions by workflow, restore validated PCSX2
texture/cover paths and page size, and synchronize the Settings page-size
choice with the gallery toolbar. Re-detection retains a selected config by
path, distinguishes installations sharing cover paths, and preserves edited
manual overrides. Reverse image search
now distinguishes an empty fingerprint index from a threshold miss, offers
the existing scoped generation workflow, and reruns after generation. The
focused `test_workspace_preferences` and `test_reverse_image_search_gui`
suite passed **14 tests** under Linux/Xvfb, including generate-then-find
coverage. No native Windows PCSX2 installation or real catalog was tested.
The full `xvfb-run -a python -m unittest` suite passed **803 tests**; two
Tk `Variable.__del__` main-thread warnings occurred and remain under
investigation.

The next slice improves gallery card names, source/variant and documentation
indicators, keyboard selection and copy; table-mode game library navigation;
and local-version selection, comparison and resize behavior in the image
inspector. The shared activity strip also includes fingerprint generation,
monitor-triggered fingerprinting, texture organization, and automatic local
backups. Backups are shown as non-cancellable because their SQLite writer
runs to completion; remaining background jobs still need integration.

Synthetic Linux/Xvfb captures at 1280×720 (light / dark):
[game library](https://github.com/user-attachments/assets/9751c7f0-7fe3-4b85-84e4-e49e914d2c80) /
[dark](https://github.com/user-attachments/assets/4c639fe9-c121-4e09-b295-d6d6bbf3c747),
[game overview](https://github.com/user-attachments/assets/272553e9-9a27-4c56-8b54-0b6e484b109c) /
[dark](https://github.com/user-attachments/assets/92b8e5b7-9a50-4eca-9ad3-3464eea7b34e),
[encyclopedia and shared inspector](https://github.com/user-attachments/assets/fc365751-75b8-4a34-a44c-d8e5d4be1b74) /
[dark](https://github.com/user-attachments/assets/295390af-79e3-4c8c-8955-9ea493504d15),
[image inspector](https://github.com/user-attachments/assets/21514039-5a1e-45b8-acc0-e797492bccd6) /
[dark](https://github.com/user-attachments/assets/dafd2a7b-c523-490c-a732-076dcef871c9).
1920×1080 captures (light / dark):
[game library](https://github.com/user-attachments/assets/557259a1-8374-44df-a037-c9e0fa2e40d3) /
[dark](https://github.com/user-attachments/assets/73b69ac4-839e-4494-adf6-4937bb4dd40b),
[game overview](https://github.com/user-attachments/assets/38b8a961-3a6e-4c32-8a5c-deae422e77e6) /
[dark](https://github.com/user-attachments/assets/82933dd4-937c-4585-966e-73e451b410c5),
[encyclopedia and shared inspector](https://github.com/user-attachments/assets/f2ba7c8e-21b5-4644-89d7-e55f51e28cc7) /
[dark](https://github.com/user-attachments/assets/4b6d4b01-0352-4a45-8abe-a0db94c1dbc5),
[image inspector](https://github.com/user-attachments/assets/e3b019fd-4a12-4914-97a6-cb9448b3b60e) /
[dark](https://github.com/user-attachments/assets/d2a372c0-6e0d-496d-a3cb-282536dea807).
These synthetic images do not establish native Windows, real-catalog, or
complete application-wide acceptance. The populated journey passed at
1280×720 and 1920×1080. A 900×650 run initially failed on a clipped library
button. The journey passed after reflowing the library toolbar and release
filter; broader narrow layouts remain open.

900×650 captures (light / dark):
[game library](https://github.com/user-attachments/assets/5af82611-f1ab-4c3c-9381-4c4f1038c490) /
[dark](https://github.com/user-attachments/assets/132a0d60-3bdd-4767-b8c7-6b6bd1af89de),
[game overview](https://github.com/user-attachments/assets/73d30eed-3458-48d3-8478-84f20c853060) /
[dark](https://github.com/user-attachments/assets/0c6cce1c-3576-462c-84c3-a9d902394609),
[encyclopedia](https://github.com/user-attachments/assets/dceec52d-9dae-4d92-9c50-2ec5c759d985) /
[dark](https://github.com/user-attachments/assets/2c3e23de-7b22-4fc8-a08c-78692fc4ef16),
[image inspector](https://github.com/user-attachments/assets/99a5bf3d-b5a0-4ab8-a2df-c55900e26204) /
[dark](https://github.com/user-attachments/assets/f3040a1d-12b5-4447-a87f-92a76110358e).

On Linux with Tk 8.6 and Pillow 13.0.0, the final full Xvfb unittest suite
passed 797 tests without warnings. An earlier run exposed a theme-update
error for a partially constructed test window; the corrected run passed. A
separate fingerprint regression run was stopped after Tk
teardown stalled, so lifecycle stability still needs investigation. The
monitor and manual fingerprint workers can run independently; the strip's
single cancel control prioritizes the scan and then the first cancellable
fingerprint job. Concurrent SQLite contention has not been validated.

## Reported catalog baseline

The user reports that scanning Spyro: A Hero's Tail (`SLUS-20884`) found 2,134
files, created 2,130 texture records and 97 folders, and left 1,111 files with
unknown source classification. The user also reports zero category
assignments, entity associations, tags, perceptual hashes, or decoded-pixel
hashes, although the application displayed all 2,130 textures as documented.
These values are user-provided and have not been independently reproduced
against that Windows catalog.

The latest reported Windows test used Sly 3 (`SCUS-97464`): 2,449 textures
imported, 2,413 files skipped, 23 virtual folders created, and all textures
left undocumented. The organized tree included `characters/Sly` (57
textures), `characters/lady cop fox`, `characters/turtle`,
`characters/monster`, `metal`, `wood`, `stone`, `effects`, `electronics`,
`signs`, `vehicles/helicopter`, `UI`, and `TBD`. The application showed raw
folder paths and hashes instead of meaningful encyclopedia organization;
visual fingerprints and cover artwork were missing. Gallery previews were too
small, selecting 250 per page still showed 24, and inspector text/layout
problems remained. These are user reports, not independently reproduced
results.

### Sly 3 retest checklist

- [ ] Explain the 2,413 skipped files by reason and verify scan progress and
      cancellation remain accessible across workspaces.
- [ ] Check the 23 virtual folders and the undocumented coverage of all 2,449
      imported textures against a copy of the reported catalog.
- [ ] Review persisted category, entity, role, and usage suggestions against
      the reported tree without counting suggestions as documentation.
- [ ] Generate bounded fingerprints with visible progress and cancellation;
      verify practical image and LOD suggestions remain reviewable.
- [ ] Enable opt-in category suggestions after scan fingerprinting and verify
      only local file versions under the selected scan root are analyzed,
      suggestions remain unconfirmed, and
      cancellation/retry preserves completed fingerprints and review decisions.
- [ ] Generate image-content suggestions from the Review Center and verify
      paginated evidence, local previews, search, explicit category
      confirmation/rejection, and undo/redo on the real catalog.
- [ ] Browse meaningful nested encyclopedia collections, thumbnails, and
      original/replacement/backup versions without merging unrelated targets.
      The linked-texture collection now opens local-version classification
      review and LOD comparison directly; verify both against the real catalog.
- [ ] Verify unified review, bulk decisions, rejection, and transactional
      undo/redo on a copy of the real catalog.
- [ ] Verify discovery against the actual PCSX2 covers path and redirected
      Documents/OneDrive. Synthetic tests cover serial/CRC matching and manual
      assignment, but real installation and artwork refresh remain pending.
- [ ] Verify virtualized 250/500 gallery pages, readable previews and inspector
      layout on native Windows at representative window sizes and DPI settings.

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
| 1. UI overhaul | Responsive, readable layouts and synchronized light/dark styling in every workspace and dialog; verify populated Windows layouts at 1280×720 and 1920×1080. | **Open.** Linux/Xvfb populated layouts have been reviewed at 900×650, 1280×720, and 1920×1080, and synthetic Tk scaling checks covered 1.0, 1.25, and 1.5. Recent responsive fixes address long gallery cards, inspector actions, game-library and overview controls, encyclopedia search filters, and the nested-collection toolbar; the shared toolbar helper is covered by a rendered Tk regression. Tkinter and Pillow were restored in an isolated local test environment; focused hierarchy, Review Center, path, toolbar, and dialog-bound tests pass. Workflow 51847730273 exposed three Windows-specific failures; path handling and dialog frame margins were corrected, and the toolbar test now processes resize events before checking placement. Native Windows rerun, DPI review, and systematic all-dialog acceptance remain pending. |
| 2. Navigation and usability | Correct active-workspace state; directly accessible Encyclopedia; categorized settings, onboarding/contextual help, and consistent copy/context menus. | **Partial.** Encyclopedia is a primary sidebar destination; Settings now group appearance/layout, PCSX2, scanning, recognition, fingerprinting, gallery behavior, performance, storage, backups, and community sharing. Page size and PCSX2 paths persist, with toolbar synchronization covered by Tk tests. The guided setup provides explicit first-scan onboarding and keeps saved manual paths when reopening the selected installation profile. The image inspector separates prominent image/source details from collapsible documentation and advanced identifiers. Contextual tooltips explain compact controls and navigation actions. Standard application tables, including the Review Center queue, support cell/row copying by context menu and selected-row copying with Ctrl+C/Cmd+C; specialized texture and correction tables retain their existing menus. Native Windows layout and systematic all-workspace usability remain open. |
| 3. Folder recognition | Recognize common dump/replacement spellings and nesting; distinguish backup/WIP and active/inactive locations; reclassify without full rescans. | **Partial.** Reusable rules suggest workflow states without rescanning; indexed batches run in a cancellable background worker with transactional undo/redo. Local-version review supports confirmation, correction, persistent rejection and reconsideration with stale checks; large rejection/reconsideration updates are cancellable background transactions. Real folder-tree and catalog acceptance remain open. |
| 4. Intelligent classification | Turn nested folders and image evidence into reviewable semantic category/entity/role/usage suggestions with reusable rules and persistent rejection. | **Partial.** Folder evidence suggests categories, exact-release entities, roles, and distinct usage contexts; visual classification now ranks review-only category suggestions using local fingerprint structure, color/alpha/pattern evidence, dimensions, exact folder labels, and bounded confirmed examples from the same release. Human/entity hints remain folder-derived evidence, not visual identity claims. Explicit folder-suggestion acceptance creates/reuses only exact-release entities and associations; image-content categories require separate explicit confirmation. Both decision types preserve rejection and support catalog undo/redo. Ambiguous/typo-heavy real paths, reusable rule coverage, classifier confidence on a real catalog, and the reported real hierarchy remain unvalidated. |
| 5. Texture identity | Group local file versions by release-scoped PCSX2 target; retain original/replacement/backup versions and surface conflicts without hash-only merging. | **Partial.** The paginated candidate review now supports transactional consolidation only when release, replacement identifier, and normalized target filename match. Conflicting record/metadata values require explicit choices; versions, fingerprints, atlas data, associations, categories, LOD relationships, search terms, hashes, and contribution revisions are preserved, with catalog undo/redo. Hash or visual similarity is never sufficient identity evidence. Large-catalog performance and real-catalog identity validation remain open. |
| 6. Visual recognition | Generate decoded-pixel/RGB/alpha/perceptual fingerprints; provide offline, evidence-based suggestions with confidence, confirmation, and rejection. | **Partial.** Fingerprint generation remains opt-in, bounded, and cancellable. Review-only category suggestions can use release-scoped confirmed examples and exact folder evidence. The Review Center preserves the best matching confirmed example's exact texture/target, image role, heuristic match score and explanation, and can navigate to that source without inferring entity identity. Confirmation revalidates both candidate and matched-example fingerprints and confirmed category status. Paginated review, local previews, confidence/evidence, persistent decisions, and undo/redo remain in place. Real-catalog confidence/performance, native Windows UI, and default high-distance perceptual-search latency remain open. |
| 7. LOD and variants | Show visual/dimension/detail comparisons in ordinary browsing; distinguish LODs, mipmaps, alternatives, and unrelated matches; permit correction. | **Partial.** LOD/variant relationships, comparisons, and persistent rejection exist. Review Center can open LOD suggestions for its selected texture, including folder-suggestion rows. Complete-family community-merge conflict resolution now supports existing/incoming/manual membership and ordering, visual previews, shared-documentation comparison, member annotations, reviewed identity mappings, stale-evidence validation, and transactional rollback. Synthetic database and rendered Tk tests pass; real-target validation and reliable distinction from mipmaps/resizes remain open. |
| 8. Encyclopedia and gallery | Browse game → release → category → entity/location → texture with nested locations, meaningful thumbnails/names, version badges, and original/replacement comparison. | **Partial.** Main gallery still uses 250/500-row SQLite pages and virtualized local previews. The encyclopedia now has an empty-search game-identity → release → release-used category → top-level entity tree, with bounded pages at each level and explicit hierarchical relationship expansion. Category-linked textures open the paginated virtual collection; selecting an entity opens its linked texture gallery, shows a lazy representative local preview, status/counts and game/category/ancestor breadcrumbs. Existing nested collections, interior/exterior contexts, local-version review and LOD comparison remain available there. Synthetic browse-path and query regressions pass. Native Windows comparison, representative card imagery, and the reported real-catalog hierarchy remain unverified. |
| 9. Documentation accuracy | Separate undocumented, suggested, partial, and confirmed states; do not count generated names/folder descriptions as documentation; distinguish targets, versions, backups, missing files, and conflicts. | **In progress.** A shared Python classifier and SQLite CASE expression define Confirmed, Suggested, Partially documented, and Undocumented with the same precedence. Game-library status filters/counts and release-overview counts use the SQL model; gallery, inspector, Review Center, encyclopedia texture pages, and staged scan-discovery details display the shared per-texture status. Generated descriptions and unconfirmed associations/categories remain Suggested; names/tags alone are Partially documented. Query and rendered regressions cover library counts/filters, overview counts, gallery cards, Review Center rows, inspector details, and paginated encyclopedia results. Per-workspace filters/aggregates are not universal, and committed scan-result summaries, target/version/backup/conflict semantics, native Windows and real-catalog acceptance remain open. |
| 10. Cover artwork | Match serial+CRC and serial-only covers; discover redirected/custom PCSX2 roots; provide assignment, refresh/counts/errors, and explicit optional GameTDB/xlenore downloads. | **Partial.** Exact serial/CRC artwork now takes precedence across extensions over serial-only fallbacks, using case-insensitive filenames and normalized serial variants. A shared asynchronous lookup supplies library, overview, game encyclopedia and recent-game artwork; overview diagnostics show requested serial/CRC, chosen match, missing paths, and example unmatched files. Multiple profiles and effective configured paths remain supported, with validated manual assignment and user-initiated downloads. Synthetic tests include mixed-case PCSX2 CRC filenames and simulated redirected Documents/OneDrive. Actual Windows installations, external drives, real artwork, automatic refresh in every workspace, and real-catalog acceptance remain unverified. |
| 11. Scanning and performance | Keep progress/cancel accessible in every workspace; expose meaningful stages and counts; preserve staged/committed safety and responsiveness on 217,000+ files. | **Partial.** Skip summaries distinguish filter exclusions, unreadable/invalid files, duplicates, and database integration skips. A late cancel no longer makes a subsequent integration error claim rollback; regression coverage exercises this path. Scan and fingerprint jobs remain visible globally; monitoring-file recognition and file organization now report progress and expose cancellation through the shared activity strip. Automatic local backups also appear there while running; they are explicitly non-cancellable. Remaining background jobs, a real 217,000-file Windows run, and measured responsiveness remain open. |
| 12. Review workflows | Consolidate serial/source/documentation/semantic/LOD/conflict/missing-file work into a paginated, previewable queue with bulk decisions and undo/redo. | **Partial.** SQLite-paged queues and specialized reviews provide previews, direct navigation, stale-evidence validation and transactional undo for supported decisions. Local-version suggestions support persistent rejection and reconsideration with cancellable verification and background transactional updates. Universal bulk decisions, other specialized reviews, real-catalog use, native Windows acceptance and large-catalog latency remain open. |
| 13. Existing tools | Make reverse search, monitoring, inspector, atlas, and file organization understandable, copyable, previewable, and safe. | **Partial.** Reverse search explains missing indexed candidates and connects cancellable, scoped fingerprint generation to an automatic refreshed search; this path passes an end-to-end synthetic GUI regression. The texture inspector now separates local source/version and image evidence from collapsible documentation and copyable advanced identifiers, with in-context documentation edit/refresh and LOD review actions. Monitoring recognition and organization progress join the shared activity strip. Ambiguous organization rows can select a generated candidate path, and execution remains disabled until included rows are valid. The populated organization workspace now reflows controls and tables and fits at 900×650, 1280×720, and 1920×1080 in both themes; focused rendered and safety regressions pass under Linux/Xvfb. Remaining secondary-workspace context/empty-state acceptance, native Windows/DPI, and real-catalog testing remain open. |
| 14. Database and sharing | Keep SQLite authoritative; explain backup/report/legacy export/portable contributions; preserve versions and metadata without switching active DB or leaking private paths/images. | **Partial.** SQLite catalog and metadata-only portable manifest v1 contract are documented and tested. Optional version metadata now carries independent notes, provenance, confidence, review status, organization/location classification, and version-scoped evidence; imported local versions remain unavailable placeholders. The separate Mod Manager consumer has not been run or changed. Real large-catalog legacy export/import memory, format fidelity, active-database behavior, and complete interoperability acceptance remain open. |
| 15. Integrated validation | Exercise realistic populated multi-game/release catalogs, nested/duplicate/backup files, LODs, missing images, long names, and serial+CRC covers; capture native Windows layouts/themes/DPI. | **Open.** Existing synthetic GUI/database tests and screenshots cover subsets. They do not replace the reported real-catalog workflows. Native Windows DPI at 100%, 125%, and 150% remains unverified. |

## New focused acceptance evidence

Linux, Python 3.12.3, Pillow installed, Tkinter unavailable:
`python -m unittest -v test_workspace_preferences.WorkspacePreferenceTests
test_app.BackgroundScanTests.test_guided_first_scan_uses_validated_folder_without_prompts
test_app.BackgroundScanTests.test_guided_first_scan_rejects_a_folder_that_disappeared
test_app.BackgroundScanTests.test_scan_starts_a_daemon_worker_and_schedules_ui_polling
test_app.BackgroundScanTests.test_scan_folder_uses_existing_configured_pcsx2_textures_directory
test_pcsx2_covers test_texture_organization` — **46 tests passed**.
`python -m py_compile app.py guided_setup.py texture_inspector.py test_app.py
test_workspace_preferences.py test_texture_inspector_gui.py
test_global_fingerprint_activity.py` and `git diff --check` passed. The
Tk-rendered wizard, inspector, and global-activity regressions could not run in
this environment; no Windows, DPI, or real-catalog acceptance is claimed.

The encyclopedia parent picker provides paginated direct-parent navigation
without treating nearby/unrelated relationships as ancestry. The catalog tree
now starts without a search and expands game identities, releases, relevant
category branches, top-level categorized/uncategorized entities and explicit
hierarchical entity children. Tests cover a release with two revisions, nested
categories and locations, direct category texture browsing, and opening an
entity's linked texture collection. These synthetic checks do not constitute
native Windows or real-catalog validation.

Workflow 51847730273 reported three Windows failures involving POSIX path
separators, responsive toolbar reflow, and oversized dialog bounds. The
cross-flavor path helper predates this validation, and this update adds a
Windows frame-border margin and makes the toolbar regression process native
resize events before retaining the original placement assertions. The isolated
Linux/Xvfb GUI environment now has Tkinter and Pillow; the focused regressions
pass, but the upcoming native Windows run is still required to verify the
workflow failures are resolved.

Record results here only after actually running the tests; retain the exact
command, outcome, and platform. The regressions added for this report cover
folder-generated descriptions not counting as documented, editing such a
description, common dump-folder spellings, CRC-suffixed cover candidates, and
copying table cells, rows, and multi-row selections. They do not establish
complete acceptance for the broader requirements above.

- Linux/Xvfb, Python 3.12.3, Tk 8.6, Pillow 13.0.0:
  `PYTHONPATH="/tmp/ps2tdb-test-deps:$PWD" xvfb-run -a python -m unittest -v
  test_app.ReviewCenterQueueTests
  test_app.SQLiteWorkingGuiIntegrationTests.test_encyclopedia_collection_review_buttons_route_selected_texture
  test_app.SQLiteWorkingGuiIntegrationTests.test_encyclopedia_gui_creates_searches_and_browses_sqlite_entities
  test_app.SQLiteWorkingGuiIntegrationTests.test_encyclopedia_hierarchy_expands_without_losing_search_context
  test_file_version_review` — **26 tests passed**. Tk bindings were installed
  in the test environment and the repository-pinned Pillow package was placed
  in temporary test storage. The rendered encyclopedia regression invokes
  both new collection-toolbar actions against its selected linked texture.
  This is synthetic Linux/Xvfb evidence, not native Windows or real-catalog
  acceptance.
  - Linux/Xvfb, Python 3.12.3, Tk 8.6, Pillow 13.0.0:
    `PYTHONPATH="/tmp/ps2tdb-ui-test-libs/pillow13:/tmp/ps2tdb-ui-test-libs/usr/lib/python3/dist-packages:/tmp/ps2tdb-ui-test-libs/usr/lib/python3.12:/tmp/ps2tdb-ui-test-libs/usr/lib/python3.12/lib-dynload" LD_LIBRARY_PATH="/tmp/ps2tdb-ui-test-libs/usr/lib:/tmp/ps2tdb-ui-test-libs/usr/lib/x86_64-linux-gnu" xvfb-run -a python -m unittest -q test_community_encyclopedia test_app.SQLiteWorkingGuiIntegrationTests`
    — **109 tests passed**. Covers bounded parent/child queries, relation filtering,
    rendered parent navigation from a room to its building, and loading a
    51-child hierarchy in SQLite-backed pages. Tk and Debian's Pillow 10.2.0
    package were unpacked under `/tmp` for this environment; repository-pinned
    Pillow 13.0.0 was loaded first. This is synthetic Linux evidence, not native
    Windows or real-catalog acceptance.
- Linux/Xvfb, Python 3.12.3:
  `PYTHONPATH="/tmp/ps2tdb-test-deps:$PWD" xvfb-run -a python -m unittest -v
  test_game_identity.FolderTests.test_local_file_paths_split_windows_and_posix_separators
  test_semantic_folder_review.SemanticFolderReviewTests.test_responsive_toolbar_reflows_and_restores_controls
  test_workspace_preferences.ResponsiveWindowGuiTests.test_oversized_dialog_is_clamped_and_centered_on_its_owner`
  — **3 tests passed**. These are the three regressions reported in Windows
  workflow 51847730273; this Linux result does not replace the still-pending
  native Windows rerun.
- Linux/Xvfb, Python 3.12.3, Tk 8.6, Pillow 13.0.0:
  `timeout 360s env PYTHONPATH="/tmp/ps2tdb-test-deps:$PWD" xvfb-run -a
  python -m unittest -v` — **not completed**. The run remained in
  `test_monitor_gui.MonitoringGuiTests.test_monitoring_and_coverage_workspaces_open`
  with Tk variable/image destructor warnings; it was stopped after more than
  four minutes without a suite summary. The same test passed by itself:
  `timeout 90s env PYTHONPATH="/tmp/ps2tdb-test-deps:$PWD" xvfb-run -a
  python -m unittest -v
  test_monitor_gui.MonitoringGuiTests.test_monitoring_and_coverage_workspaces_open`
  — **1 test passed**. The populated encyclopedia tests ran earlier in the
  full-suite attempt, but this run is not a complete-suite acceptance result.

- Linux, Python 3.12, with Pillow from an isolated test environment:
  `PYTHONPATH="/tmp/ps2tdb-image-content-deps:$PWD" python -m unittest -q
  test_database test_semantic_folder_review test_image_classification_catalog
  test_image_fingerprints test_scan_recognition test_pcsx2_covers
  test_app.AutomaticFingerprintPreferenceTests
  test_app.  ReviewCenterCountTests` — **241 tests passed, 4 Tk-dependent tests
  skipped**. Covers fingerprint-only bounded suggestion generation,
  scan-root-scoped fingerprint and suggestion generation, including
  preferred out-of-root versus in-root version selection, release-scoped
  evidence, persisted review/undo, scan opt-in routing,
  Review Center query forwarding, and synthetic PCSX2 configuration discovery.
  Python compilation also passed for the changed application, catalog,
  classifier, configuration, and test modules. This did not render or exercise
  the new dialogs.
- A broader Linux attempt,
  `TMPDIR=/tmp/ps2tdb-test-work
  PYTHONPATH="/tmp/ps2tdb-image-content-deps:$PWD" python -m unittest -q
  test_app test_database test_semantic_folder_review
  test_image_classification_catalog test_image_fingerprints
  test_scan_recognition test_pcsx2_covers`, ran **430 tests** but could not
  validate GUI behavior because this Python runtime has no Tkinter (96 GUI
  setup errors). It also exposed a folder-label issue where `Diffuse` was
  counted as a usage context; it is now treated as a texture-role hint and the
  focused core run above passes. A Tk-enabled rerun remains necessary.
- Linux: `python -m unittest -v test_texture_coverage test_image_fingerprints`
  — **37 tests passed**. Covers strict duplicate-target identity and
  consolidation/undo, release-scoped folder entities and separate usage
  associations, metadata preservation, semantic search/counts, alpha
  evidence, and LOD warnings.
- Linux, Python 3.12.3, headless controllers: `python -m unittest -v
  test_app.ReviewCenterQueueTests test_app.ReviewCenterCountTests
  test_app.DuplicateTargetMergeActionTests
  test_app.SQLiteWorkingGuiIntegrationTests.test_review_center_table_has_one_standard_copy_binding_per_event`
  — **21 tests run, 20 passed, 1 skipped** because Tkinter was unavailable.
  The agent reports this includes semantic search forwarding, background count
  cancellation, empty-batch navigation, selected-row LOD navigation, gallery
  fallback, and the standard copy binding; rendered Tk windows were not
  exercised.
- Linux: `python -m py_compile app.py test_app.py` and
  `git diff --check -- app.py test_app.py` passed, as reported by the agent.

- Linux/Xvfb: `TMPDIR="$PWD/.test-work" xvfb-run -a python -m unittest -v test_semantic_folder_review test_scan_recognition test_game_identity` — **81 tests passed**. Synthetic Sly-style folder evidence, release/target separation, review decisions, and persistent rejection were exercised; no real catalog was used.
- Linux/Xvfb: `xvfb-run -a python -m unittest test_pcsx2_covers -v` — **11 tests passed**, including simulated redirected Documents/OneDrive paths and serial/CRC variants. Native Windows discovery remains unverified.
- Historical Linux/Xvfb run, before gallery virtualization: the following focused command ran **17 tests successfully**:
  ```sh
  TMPDIR="$PWD/.test-tmp" xvfb-run -a python -m unittest -v \
    test_app.SQLiteWorkingGuiIntegrationTests.test_gallery_switch_is_sqlite_paged_and_selection_survives_view_changes \
    test_app.SQLiteWorkingGuiIntegrationTests.test_gallery_previews_load_only_near_viewport_and_release_scrolled_photos \
    test_app.SQLiteWorkingGuiIntegrationTests.test_coverage_gallery_keeps_eager_previews_for_its_bounded_page \
    test_app.SQLiteWorkingGuiIntegrationTests.test_large_catalog_gallery_queries_selected_250_and_500_row_pages \
    test_texture_inspector_gui.TextureInspectorGuiTests.test_unexpected_decode_failure_finishes_loading_with_a_visible_error \
    test_texture_inspector_gui.TextureInspectorGuiTests.test_unsupported_reload_releases_previous_image_and_reports_error \
    test_scan_streaming.StreamingScanTests
  ```
- The initial 250-card stress attempt under Linux/Xvfb aborted with
  `BadValue (X_CreatePixmap, 0x0)` while the canvas was unmapped. The cause
  was not established. The gallery has since been virtualized and synthetic
  250/500-row tests now pass; native Windows behavior is pending.
- Historical Linux/Xvfb: the following bounded-gallery regression command ran **19 tests successfully** before virtualization:
  ```sh
  TMPDIR="$PWD/.test-tmp" xvfb-run -a python -m unittest -v \
    test_app.TextureCatalogTests.test_page_size_change_resets_to_first_page_and_refreshes \
    test_app.TextureCatalogTests.test_invalid_page_size_does_not_change_pagination \
    test_app.SQLiteWorkingGuiIntegrationTests.test_gallery_switch_is_sqlite_paged_and_selection_survives_view_changes \
    test_app.SQLiteWorkingGuiIntegrationTests.test_gallery_previews_load_only_near_viewport_and_release_scrolled_photos \
    test_app.SQLiteWorkingGuiIntegrationTests.test_coverage_gallery_keeps_eager_previews_for_its_bounded_page \
    test_app.SQLiteWorkingGuiIntegrationTests.test_large_catalog_gallery_renders_one_bounded_sqlite_page \
    test_texture_inspector_gui.TextureInspectorGuiTests.test_unexpected_decode_failure_finishes_loading_with_a_visible_error \
    test_texture_inspector_gui.TextureInspectorGuiTests.test_unsupported_reload_releases_previous_image_and_reports_error \
    test_scan_streaming.StreamingScanTests
  ```
- Linux/Xvfb: the combined focused run covering cover discovery/assignment,
  scanning, paging, gallery virtualization, cancellation reporting, and
  inspector regressions passed **64 tests**. A follow-up cover-specific run
  passed **19 tests**, including late network cancellation, stale preview
  generations, and assignment refresh.
- Linux/Xvfb: `xvfb-run -a python -m unittest` — **708 tests passed**. The
  run printed a Tk teardown `invalid command name ... update` message but
  reported no test failures; native Windows/DPI validation remains outstanding.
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
- With temporary Tk/Pillow and Linux/Xvfb, `python -m unittest -v test_semantic_folder_review test_game_identity` — **49 tests passed**, including nested material/role suggestions and ambiguous-material handling.
- `python -m unittest -v test_image_fingerprints` — **21 tests passed**, including uniform-alpha exclusion and current local-version role handling.
- A Linux/Xvfb `python -m unittest -q` run reported **679 tests passed** during the integrated work; concurrent edits mean that result is not proof of the exact final snapshot. Available local versions lacking a recorded file hash must be rescanned before classification confirmation.
- Linux/Xvfb, Python 3.12.3, Tk 8.6, Pillow 13.0.0:
  `LD_LIBRARY_PATH="/tmp/ps2tdb-tk/usr/lib" PYTHONPATH="/tmp/ps2tdb-tk/usr/lib/python3.12:/tmp/ps2tdb-tk/usr/lib/python3.12/lib-dynload:/tmp/ps2tdb-test-deps:$PWD" xvfb-run -a python3 -m unittest test_conflict_review test_image_classification_catalog.ImageClassificationCatalogTests test_review_center_corrections.ReviewCenterCorrectionTests test_texture_coverage.TextureCoverageTests.test_duplicate_target_candidates_are_release_scoped_and_paged test_database.SQLiteCatalogTests.test_missing_preferred_image_queues_distinguish_version_availability test_app.ReviewCenterQueueTests test_app.SQLiteWorkingGuiIntegrationTests.test_encyclopedia_hierarchy_local_example_tracks_selection test_app.SQLiteWorkingGuiIntegrationTests.test_encyclopedia_hierarchy_expands_without_losing_search_context test_app.SQLiteWorkingGuiIntegrationTests.test_gallery_switch_is_sqlite_paged_and_selection_survives_view_changes test_app.SQLiteWorkingGuiIntegrationTests.test_gallery_handles_missing_corrupt_and_unsupported_local_images test_app.SQLiteWorkingGuiIntegrationTests.test_game_rename_and_serial_assignment_use_sqlite_transactions test_catalog_identity.CatalogIdentityTests.test_bulk_serial_assignment_prompt_and_confirmation -v`
  — **85 tests passed**. Covers current and legacy fingerprint validation,
  stale-evidence reconsideration, disjoint missing-image queues, stale-action
  disabling, searchable conflict and duplicate-target paging, conflict decision
  filtering, selected-record actions, queue corrections/undo, and the reported
  GUI setup/assertion failures.
- A full Linux/Xvfb `python3 -m unittest -v` attempt on this snapshot aborted
  after 67 tests with exit code 134 (`Tcl_AsyncDelete: async handler deleted
  by the wrong thread`). It is not a full-suite result; the focused runs above
  passed independently.
- After further scan-undo and migration safeguards, **204 focused database tests and 17 GUI tests passed**; the full suite was not rerun afterward. Pre-upgrade scan undo actions conservatively reject undo when confirmed local-version reviews exist.
- `xvfb-run -a python -m unittest` — **653 tests passed** on the current checkout under Linux/Xvfb; no Tk teardown crash recurred. Two earlier `test_app` failures were stale test assumptions: one fixture's inherited `original` tag made its record documented, and one expected-navigation set omitted the existing Encyclopedia destination. The fixture and expectation were corrected without weakening production behavior. The historical Tk teardown crash was not reproduced, so its original cause is not established.
- With temporary Tk/Pillow and Linux/Xvfb, **15 focused path, toolbar, dialog-bound, and Review Center fixture tests passed**, followed by **17 hierarchy query/rendering and Review Center queue tests**. The full-suite attempt exposed an outdated fake catalog missing the image-content suggestion query; its fixture was corrected. The run did not complete: it stalled during monitoring-workspace teardown while repeatedly reporting Tk `main thread is not in main loop` destructor exceptions, so no full-suite result is claimed.
- Synthetic populated-screen scaling checks at Tk scaling values 1.0, 1.25, and 1.5 passed; these are synthetic Linux/Xvfb checks, not native Windows DPI validation.
- Latest focused validation, using the temporary Tk/Pillow environment at
  `/tmp/ps2tdb-gui` with Linux/Xvfb: `test_game_library_ux` — **14 passed**;
  `test_file_version_review` — **9 passed**; rendered Review Center, gallery,
  and inspector status regressions — **3 passed**. These include shared
  documentation-state counts/filters and overview counts, plus multi-version
  confirmation, cancellation, stale-snapshot rollback, and catalog undo/redo.
  Backend status/encyclopedia and bulk-classification regressions passed
  (**7 tests**); `compileall` passed for all modified Python modules. No
  packaging workflow was dispatched. This focused result does not establish a
  full-suite or native Windows pass.
- Native Windows build / populated real-catalog acceptance: pending.
- New screenshots / native Windows scaling: pending.

## Finite workspace acceptance checkpoint (2026-12-27)

- [x] **Organization:** rendered a populated dry-run at 900×650, 1280×720,
  and 1920×1080 in light and dark themes. Dialog bounds, primary controls,
  refresh results, file/folder tables, and horizontal scrollbars were checked;
  screenshots were inspected. The organization safety suite passed 25 tests.
- [x] **Core workspaces:** `test_app.SQLiteWorkingGuiIntegrationTests`
  passed 128 tests under Linux/Xvfb, covering populated game overview,
  encyclopedia, gallery/inspector, Review Center, scans, and deferred staging
  and review-database cleanup.
- [x] **Specialized workspaces:** 99 GUI tests passed across monitoring,
  inspector/atlas/comparison, local-version review, reverse-image search,
  community sharing, and folder workflows. Guided setup passed 7 tests;
  backup/integrity/Settings passed 25 tests.
- [x] **Community, atlas, and monitoring follow-up:** 62 focused GUI tests
  passed under Linux/Xvfb after making Community databases guidance scrollable
  with pinned actions, fitting atlas controls to available screen height, and
  verifying selected Live Monitoring details at 900×650. Populated captures
  for all three workspaces were inspected at 900×650, 1280×720, and 1920×1080
  in both application themes. The atlas panel and its region/category/entity
  lists scroll independently; the directory table heading now reads “Content
  type” to avoid clipping.
- [ ] Native Windows/DPI and copied real-catalog acceptance are still required.
  The broader three-geometry matrix now covers Organization, Community
  databases, atlas annotation, and Live Monitoring; other workspace results
  remain focused functional/rendered regressions, not a full six-way
  geometry/theme matrix. The full repository suite and historical Tk finalizer
  root cause remain outstanding.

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
- On a copy of a populated catalog, reject generated-description and
  folder-source evidence, verify that unchanged evidence stays suppressed and
  changed evidence returns for review, then exercise undo/redo. Keep the
  original catalog untouched.
- The prior Tk teardown crash did not recur in the current complete suite.
  Continue to treat its historical root cause as unknown until reproduced and
  isolated on a representative platform.
