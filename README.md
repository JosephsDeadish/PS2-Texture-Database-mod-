# PS2 Texture Database

A local desktop catalog for organizing and finding PlayStation 2 game textures.
Packaged releases work offline without package installation or an external image editor.

## Run

For development, install Python 3.10 or newer with Tk support and the bundled
image decoder, then run:

```sh
python -m pip install -r requirements.txt
python app.py
```

On some Linux distributions Tk is packaged separately from Python. Pillow is
included in packaged releases; no runtime download is needed.

The local gallery previews PNG, GIF, JPEG, BMP, TGA, WebP and DDS files. DDS
previews are tested with DXT1/BC1, DXT3/BC2 and DXT5/BC3 compression; unsupported
or corrupt files show a placeholder. Source images are never modified or added
to catalogs or contributions.

In **Review Center → Catalog corrections**, search and select correction rows
on the current page to inspect their evidence and local preview. Select multiple
eligible rows to mark generated descriptions as suggestions or apply their
individual folder-source suggestions. Mixed or ineligible selections cannot be
applied. The entire batch is rejected if its evidence has changed; successful
decisions can be undone or redone. Confirmed file-version classifications are
preserved. These folder-based suggestions still require human review.

For **Folder category suggestions**, choose a scanned folder. When Review Center
is opened for a release, suggestions and counts include only that exact release;
switch to **Entire catalog** to review suggestions across releases.
Archived scan recognition appears in a release only for a successful automatic
recognition or import whose linked texture currently belongs to that exact
release. Unlinked and unresolved history remains under **Entire catalog**.

## Download a ready-to-run app

Desktop builds are manually dispatched, defaulting to Windows. Linux and macOS
are optional targets; macOS compatibility is deferred until release preparation:

1. Open this repository's **Actions** tab and select **Build desktop app**.
2. Select **Run workflow**, choose the branch and target platform, and run it.
   Open the completed run and verify that the selected platform job passed.
3. Download the matching artifact under **Artifacts**:
   `ps2-texture-database-windows`, `ps2-texture-database-linux`, or
   `ps2-texture-database-macos`.
4. On Windows, run `PS2TextureDatabase.exe`. On Linux, extract the `.tar.gz`
   and run `PS2TextureDatabase`. On macOS, extract the ZIP and open
   `PS2TextureDatabase.app`.

The app and Python/Tk runtime are bundled; Python and third-party packages are
not needed on the test computer. Builds are unsigned, so the operating system
may show its usual first-run security warning. Linux builds require a compatible
system display environment and system libraries. The Linux artifact is built
on Ubuntu 22.04 to support distributions with glibc 2.35 or newer; an older
target distribution may not satisfy its runtime library requirements. The
macOS build targets the architecture of GitHub's macOS runner. These CI
artifacts are temporary (kept for 90 days), so download them while the workflow
run is available.

The upper-right dark-mode button remembers your choice between launches. The
appearance preference is stored separately from catalogs in `appearance.json`
in the application's per-user configuration directory (listed below). If it
cannot be saved, the appearance still changes for the current session.

## SQLite core foundation

The application can open and save standalone SQLite `.ps2tdb` catalogs while
retaining JSON/CSV/TXT import and export compatibility. Opening an existing
JSON/CSV/TXT catalog automatically creates an adjacent SQLite database and a
SHA-256-verified `.bak` copy of the original; it never deletes or overwrites
that legacy source. `SQLiteCatalog` provides schema version 25, transactional
imports, SQLite WAL journaling, indexed lookups, paginated search, FTS5 when
available, and a normalized token-index fallback. `export_legacy(...)` writes
the existing JSON/CSV/TXT formats, and SQLite's online backup API is exposed as
`backup_to(...)`.
Opening older SQLite catalogs upgrades them through v25, adding release-scoped
scan-history indexing, local version-review rejections, and scan summaries.
Older application versions may not open the upgraded catalog;
make a backup before upgrading. Read-only readers require the current schema.
The read-only `SQLiteCatalog.compare(other, detail_limit=1000)` API streams
through the incoming catalog, matches by the original PCSX2 filename and
identifier, reports field differences and additions, and separates
release-ambiguous matches by serial/title, executable CRC, region, and revision.
Equal image hashes with different replacement identifiers remain separate
records. Returned detail arrays are capped while their counts remain complete,
so a large comparison does not need to retain either catalog or every difference
in memory. Schema-v1 catalogs migrate transactionally through schema versions 2
through 7; migrations add a normalized local-path key, indexed replacement
target lookup, explicit-vs-derived replacement identifier provenance, and
source-scoped persistent entity identity mappings, local image-version
fingerprints, file-change signatures, and versioned atlas-region metadata.
Older schemas and legacy formats did not retain identifier provenance. To apply
one consistent compatibility rule, a supplied identifier without an explicit
provenance flag is treated as explicit, and schema-v3 rows are migrated as
explicit; callers with a filename-derived identifier can mark it implicit with
`pcsx2_identifier_explicit: false`.
`SQLiteCatalog.merge_from(...)` applies explicit add/skip/update choices in one
transaction, including per-field selections for conflicts, while preserving
replacement identifiers and relationships. New records and unchanged exact
duplicates can be handled safely by default; unresolved differences and release
ambiguities are reported rather than silently combined.
ID-less legacy records receive deterministic IDs based on their game release,
replacement target, and content hash or local path; exact repeated imports are
idempotent while explicit-ID collisions still fail safely.
Use **File → Export portable contribution** to create a `.ps2tdb.json` manifest
with metadata only and no local texture paths. Such manifests can be selected
for GUI compare or merge. SQLite `.ps2tdb` files are full local catalogs and
may contain local paths; they are not the portable sharing format.

Texture rows retain their own stable IDs and PCSX2 identifiers; equal file or
decoded-pixel hashes do not deduplicate replacement targets. Game serial,
executable CRC, region, and revision contribute to release identity. Per-hash
relationships, linked visual assets, variants, palette/transparency/mipmap
metadata, contributors, moderation status, and revision history are represented
in the schema. `export_manifest(...)` writes a versioned, path-redacted JSON
contribution manifest, including relationships; it can be imported with
`import_manifest(...)`. No network service is used.

#### Portable manifest v1 exchange contract

The `.ps2tdb.json` manifest is also the offline metadata exchange contract for
PS2 Texture Database integrations, including the separate PS2 Texture and Mod
Manager. The manifest schema version (`manifest_version: 1`) is independent of
the SQLite catalog schema version. `examples/portable-manifest-v1.json` is a
small importable compatibility fixture. The top-level JSON object contains a
`textures` array and optional metadata arrays for contributors, texture
revisions, texture file versions, categories, roles, entities and their
relationships/associations, and atlas regions. Missing optional arrays are
empty; consumers must ignore unknown fields so optional metadata can be added
without changing v1.
Consumers must reject missing, malformed, or unsupported manifest versions
rather than guessing a schema. This release writes v1 and does not silently
upgrade unknown future versions.

Each texture keeps a distinct record and exact `pcsx2_identifier`, even if
another texture has identical image hashes. `game_serial` is normalized;
`executable_crc`, `region`, and `revision` remain part of the release identity.
Do not reconcile records by hash, filename, serial alone, or foreign record ID:
use the complete release identity and replacement identifier, then present
ambiguities for explicit review. Entity, category, role, tag, usage-context,
interior/exterior, contributor, and revision data travel through their
corresponding arrays and texture metadata. Confirmed LOD families are entities
of type `LOD family`, scoped to one release and linked to their member textures
through confirmed associations.

Manifests contain documentation metadata, identifiers, hashes, dimensions,
transparency and any available fingerprints, but no image/thumbnail bytes or
local filesystem paths. `folder` is a catalog classification label, not a
local path. The optional `texture_file_versions` array carries metadata for
each known local version: its manifest ID and texture ID, complete release and
replacement-target identity, source kind, original/replacement classification
and review status, organized/unorganized dump classification, active/inactive/
backup/work-in-progress replacement classification, independent version notes,
provenance and confidence, format, hashes, dimensions, alpha/transparency,
palette, mipmap count, file size, and version-scoped fingerprints. The target identity is
repeated on each version for validation; a version ID or matching hash does not
identify a texture independently. Imported versions are unavailable metadata
placeholders and do not point to local files. Availability, private local paths,
image bytes, and thumbnails are not shared. Shared workflow classifications
describe reviewed source/version documentation, not Mod Manager installation
state. Importing a manifest never locates,
installs, moves, deletes, or edits user files. The current version model does
not infer version confidence or provenance when those optional fields are
absent from older manifests.

Entity metadata can also carry optional `field_provenance` for individual
names, descriptions, and tags, with explicit suggested/confirmed/unverified
status, confidence, and source. Existing entity-level status does not imply
that every field is confirmed; old manifests without field provenance remain
valid and do not receive inferred field-level confirmations.

The exporter redacts paths in free-form metadata and revision payloads as well.
Scoped `export_manifest(...)` exports can select exact
`game_identities`, catalog-local `game_ids`, `entity_ids`, `texture_ids`, or
folders; `include_nested_entities` and `include_related_entities` control
additional entity context. When both an exact release ID and folders are
provided, folder selection is constrained to that release. For a read-only
consumer, parse the UTF-8 JSON object and process its arrays by array name;
large consumers should stream or spool each array rather than load all textures
into memory. This contract has no runtime dependency or network requirement.

The Texture Database remains authoritative for texture documentation and
classification. The Mod Manager is authoritative for installed packs, load
order, profiles, conflict winners, and deployment. Manifest exchange does not
install or deploy mods and does not transfer private local paths.

#### Consumer mapping and acceptance requirements

The manifest is a standalone UTF-8 JSON object, not a live database connection.
`textures` contains records with `id`, release fields, `file_name`,
`pcsx2_identifier`, `pcsx2_identifier_explicit`, descriptions, tags, image
properties, hashes, fingerprints and optional `metadata`. `file_name` is the
cataloged filename, not necessarily the replacement identifier. An inferred
identifier (`pcsx2_identifier_explicit: false`) is not confirmed identity.
Consumer-local indexes may use manifest IDs for references within the same
contribution, but IDs, names, filenames and hashes alone do not establish an
identity across catalogs.

The `categories` and `roles` arrays provide vocabulary IDs and names;
`texture_categories` and `texture_entity_associations` link texture IDs to
categories and entities. Association `role_id`, `usage_context`,
`confirmation_status`, `contributor_id` and `metadata` carry distinct usage
evidence. `entities`, `entity_aliases`, `entity_games`, `entity_categories`
and `entity_relationships` provide names, release associations, categories
and location hierarchy. Relationship direction and type must be preserved.
`contributors`, `revisions` and `entity_revisions` carry attribution and
history; no single field globally certifies every name, description or tag.
Display per-field provenance and confirmed/suggested status only when
provided; absence is unknown, not confirmation.

An LOD family is a release-scoped entity of type `LOD family`. Its texture
associations may contain non-negative `metadata.lod_order` values, plus
`lod_member_role` and `lod_usage_context` annotations. Complete, unique
positions express the author's manual sequence; absent, incomplete, invalid,
or conflicting values must not be presented as confirmed order. The database
editor can show a size-based fallback, but dimensions alone do not prove an
LOD ordering or relationship. Shared documentation is the entity description;
member annotations and each texture's description remain separate.

Local file versions, their paths, and image bytes are **not** exported as a
portable version list. Image format, dimensions, hashes and fingerprints in a
texture record are metadata about that record, not proof that any file exists
on the consumer's machine. A manager must compare locally available PNG/DDS
files using its own paths; missing images remain missing, not downloadable.
The manager's pack IDs, priorities, profiles, winner decisions and deployment
state are not supplied by, and must not be changed by, a manifest import.

Consumer-side acceptance should exercise both the small example and the
representative synthetic fixture, including these cases:

1. Import from a local file with the Texture Database closed. Re-import the
   same metadata without duplicates, then import an update without changing
   manager settings, packs, priorities, profiles, or saved conflict winners.
2. Resolve a target only when the available exact release identity and PCSX2
   target evidence establish one candidate. Test equal hashes across distinct
   targets, games and releases; incomplete release identity, inferred targets,
   multiple candidates and no candidates remain ambiguous or unmatched.
3. Show and filter confirmed and suggested categories, entities, roles,
   locations, descriptions and tags without upgrading suggestions to facts.
   Navigate nested locations and distinguish family notes from member notes;
   show more than nine LOD members without truncation and mark unknown order.
4. For two locally installed packs claiming the same documented target, show
   the existing manager conflict controls without choosing a winner from a
   manifest. Do not equate different targets merely because their bytes match.
   Local image comparisons must use local files and tolerate missing files.
5. Ignore unknown optional fields, accept missing optional arrays as empty,
   and reject malformed input, missing or unsupported versions without a
   partial update. Verify no import installs, moves, deletes or modifies any
   texture, and no private paths or image/thumbnail bytes enter shared data.

For a reproducible baseline, the checked-in
`examples/portable-manifest-v1.json` contains two records in release
`SLUS-12345`, CRC `AB12CD34`, region `NTSC-U`, revision `1.00`: targets
`F00D0001` and `F00D0002` share hashes but have different identifiers,
filenames and descriptions. Both must remain independently addressable.
When release details are unavailable or conflicting, the consumer must not
silently assume this release just because a filename, stem, serial, or hash
matches. Synthetic IDs and hashes are test data, not game identification.

`examples/portable-manifest-v1-synthetic.json` extends that seed through the
production exporter. It exercises repeated targets across releases, matching
hashes, nested entities, body parts, interior/exterior contexts, and both
ordered and unordered LOD associations. The accompanying
`test_portable_manifest_v1_fixture.py` regenerates the data in a temporary
catalog and checks producer/importer behavior; it does not exercise the
separate manager. All identities and evidence are synthetic.

These are acceptance requirements, not a claim that the separate manager has
implemented or passed them. At manager commit `64be86df70728f4212b516ffe82d61cdeab74957`,
`src/core/texture_hash_db.py` indexes registered pack entries by filename and
content hash, while `src/core/load_order_manager.py` tracks pack priorities by
serial. Those structures are not a release-aware manifest metadata provider;
integration must retain release context before joining entries to documentation.

### Temporary space for large imports and exports

Large manifest imports use temporary SQLite storage for parsed JSON arrays
while building the destination catalog. Keep free space on the system temporary
filesystem for the input manifest, its import spool, and the new catalog, in
addition to the source catalog and other existing files. As a practical
starting estimate, allow at least 1.2 times the sum of those three measured
sizes; actual spool and catalog sizes depend on metadata and SQLite indexes.

Exports are published atomically, so the new output is staged before replacing
an existing file. A full manifest export needs roughly one output file's worth
of additional space beside its destination. Scoped exports stage a SQLite
catalog containing the selected textures and required metadata, plus the
manifest output; temporary usage therefore scales with the selection rather
than requiring a copy of the complete source catalog. A scoped SQLite database
export briefly holds both its private staged database and the publication copy.
Check free space on both the system temporary filesystem and the destination
filesystem, especially when they are on separate volumes.

To estimate requirements for a representative synthetic collection, run
`python benchmark_sqlite.py --records 1 --manifest-export-records 100000`.
Its `fresh_import_free_space_recommendation_bytes` uses the measured full
manifest size, import-spool peak, and restored catalog size with a 20% reserve.
This is a planning estimate, not a guarantee or a substitute for accounting for
the current database, existing outputs, and other temporary files.

The SQLite catalog is authoritative for texture browsing, release-aware filters,
collections, unclassified textures, and paginated universal search across games,
entities, and textures. The GUI also supports game-library navigation, entity
browsing, local previews, and per-field merge conflict choices. Entity merge
review compares incoming and existing fields side by side; raw internal IDs are
available only through its advanced-details control. The final merge prompt
summarizes the selected actions and any unresolved conflicts.

Legacy JSON import incrementally decodes array members into a temporary SQLite
spool and imports one record at a time; both top-level record lists and
schema-v1 catalog objects remain supported. This avoids holding the complete
JSON catalog in memory, but requires temporary disk space and memory for the
largest individual JSON value. CSV/TXT imports and SQLite-backed legacy and
manifest exports also process records incrementally. The `TextureCatalog`
adapter remains for legacy compatibility, and some in-memory compatibility,
comparison, and merge paths still materialize catalog data.

Incremental scan caching reuses stored hashes and image metadata only when the
same local path has a unique, non-coarse signature matching its size,
nanosecond modification/change times, and file identity. Missing, ambiguous,
or coarse signatures fall back to reading the source; **Force rescan** bypasses
the cache. This is a stat-signature optimization, not proof of unchanged content
on a filesystem that permits modifications without changing the complete
signature. The indexed token fallback
matches complete normalized words, whereas FTS5 also supports token-prefix
search. Three consecutive
synthetic 10,000-record runs on Linux (Python 3.12.3, SQLite 3.45.1) measured a
median 4.881 s (worst 4.898 s) to import and a median 16.082 ms (worst 16.416
ms) for one search returning 50 rows. Peak Python-traced allocation was
1,063,845 bytes on each run; database page size had a median of 27,316,224
bytes. Compared with the previously recorded single-run baseline (3.085 s
import, 12.125 ms search), these runs are slower; the older single-run result
has no repeated measurements, so the cause of the difference is undetermined
and should not be attributed to an application change. These are small-catalog
measurements, not a million-record or production performance claim. Run
`python benchmark_sqlite.py --records 10000` to repeat the benchmark.

For repeatable workflow measurements, prepare a synthetic catalog separately:
`python benchmark_sqlite.py --records 100000 --prepare-workflow-catalog /path/to/benchmark.ps2tdb`.
The command refuses to overwrite an existing file. Reuse it with
`python benchmark_sqlite.py --workflow-catalog /path/to/benchmark.ps2tdb`,
or add `--workflow-gui` to measure Tk workflows with a display. Operations
use a temporary working copy, leaving the prepared catalog unchanged. Results
distinguish process RSS from Python allocations; the Tk callback delay measures
one synchronous refresh, not general responsiveness. The generated data and
its small sample of entity associations are synthetic, not a real PCSX2 catalog.

## Local image fingerprints and reverse search

Use **Browse → Generate missing fingerprints** to index selected textures, a
game serial, a folder/collection path, or all locally available image versions.
Generation runs in cancellable background batches, skips files whose stored
size/mtime/ctime/inode signature is unchanged, and checks file SHA-256 if that
signature changes before decoding again. Changed content creates a distinct
local image version; older version fingerprints remain associated with that
version and are marked unavailable rather than being reassigned.
If a file change or replacement is detected during the read, fingerprinting
skips it rather than indexing an inconsistent snapshot; retry after writes finish.

Use **Browse → Reverse image search** to choose a local reference image or use
the selected texture's available local version. Search filters include game
serial, region, release revision, original/replacement role, and a perceptual
distance threshold. Results are paginated, show exact or perceptual match
evidence, and show side-by-side previews only when local images are available.
Select a match and choose **Open selected texture** (or press Enter) to inspect
its catalog record. If the catalog changes, search again before opening a match.
Canceling a search leaves the dialog open so you can adjust it and retry.
The comparison also shows indexed image dimensions and whether transparency is
present when this information is available. Different resolutions alone do
not distinguish LODs from mipmaps or resized replacements.
Imported fingerprints remain searchable without their source image files.
Similarity is evidence for manual review only: it never changes replacement
identity, transfers classifications, or merges records. Uniform alpha planes
with no alpha range are excluded as evidence. Sparse and partially transparent
alpha masks remain usable, including exact alpha matches; newer fingerprints
and imported legacy alpha characteristics agree on uniform-plane and
variable-plane behavior.

Use **Review LOD families** in the texture workspace tools or a gallery
texture's context menu to compare its indexed candidates from the same exact
game release. Suggestions combine normalized 16×16 RGB samples, perceptual and
transparency fingerprints, color histograms, aspect ratio, resolution, source
folder and available mipmap/filename metadata. Candidates with matching
replacement identifiers, incompatible proportions, unrelated releases, or
persistently rejected pairs are not proposed. Likely resizes, mipmaps, and
animation-like filenames are shown with cautions and reduced confidence;
suggestions are never confirmed automatically.

Select one or more suggestions to compare their bounded local previews
side-by-side, change preview zoom and choose a checkerboard, black, or white
transparency background. Create a family from the reference and selected
candidates, or select an existing family to add/remove members, rename it, and
edit its shared description, categories, and tags. Use **Open family
documentation in Encyclopedia** to continue editing the saved family and
related entities. This does not overwrite each texture's own description or
replacement identifier. LOD families are stored as ordinary
release-scoped encyclopedia entities with confirmed texture associations, so
their shared metadata follows the existing metadata-only manifest import,
export, and merge workflow. Rejected suggestion pairs are persisted as typed
texture relationships and travel with those manifests. Use the existing
Edit→Undo/Redo actions to reverse family edits or rejections.

LOD suggestions require stored image fingerprints. Older fingerprint records
are reprocessed by **Generate missing fingerprints** when they lack the
normalized RGB samples. The heuristic is intended to prioritize review, not
determine identity: it can still confuse LODs with deliberately resized
replacements, mipmaps, or similar animation frames.

## Texture inspection and atlas regions

Select a texture and use **Inspect image** to choose an available local version
and view RGBA, RGB, alpha, or an individual color channel. The inspector
supports checkerboard, black, white, and custom backgrounds; fit/actual-size
views, zooming, panning, pixel RGBA readout, dimensions, format, alpha
statistics, file hashes, and available decoded-image fingerprints. Decoding
reads at most 8 MiB and 4 million pixels per image. Comparison uses any two
available linked versions, keeps zoom and pan synchronized, and
offers an overlay without changing either source file.

Use **◀** and **▶** to browse local-version pages. To compare versions
on different pages, select one and choose **Pin for comparison**, then navigate to
and inspect the other and choose **Compare versions**. **Clear pin** returns
to choosing a version on the current page.

The inspector keeps source/version, dimensions, format, and transparency in
the main view. Expand **Documentation and classification** to review names,
descriptions, tags, categories, and entity associations; its edit action uses
the existing single- or batch-documentation workflow, and LOD review remains
release-scoped. Expand **Advanced identifiers and image fingerprints** only
when needed to view and copy the exact release, replacement target, local
version ID, and available hashes.

Use **Guided setup and first scan…** from the overview or Settings → Scanning
to select among discovered PCSX2 profiles, add a local configuration, or enter
manual cover/replacement paths. The wizard accepts portable, redirected, and
external-drive directories, reports unavailable paths without silently
rewriting them, and requires a readable local scan folder before starting.
Installation profiles and chosen directories are saved only in local
workspace preferences. The first scan is explicit, cancellable, and does not
modify source images.

For any selected texture, open **Local file versions…** and choose **Review
versions…** to select two linked versions, including two replacements. The
review shows the game/release and target, documentation, recorded hashes,
dimensions, formats, transparency, and local paths. Comparisons support
checkerboard, black, and white backgrounds. Hashes describe the recorded scan
and may be stale; review does not modify files or save a conflict decision.
Use **Previous** and **Next** to browse review pages; selected versions remain
selected across pages, and bulk decisions apply to the entire selection.
**Select all** also supports larger or filtered selections by freezing their
evidence in a temporary local review file. Changing the filter or explicit
selection clears that frozen selection. Individual notes, confidence and
evidence source can be edited for one selected version; bulk classification
retains those details for each version.
Select one or more versions to reject their current role and workflow
suggestions together or reconsider a rejection. Rejections are local to the
exact file version and persist across rescans; confirmed metadata is protected.
Reconsideration restores the suggestion only if its recorded state is unchanged.
Reconsider an existing rejection before rejecting another suggestion for that version.
These decisions support catalog undo/redo. For file-backed catalogs, verification
and the atomic database update run in the background. Cancellation before commit
rolls back the entire decision.

Large selections use temporary review databases beside the catalog. On catalog
open, the app conservatively removes recognized, unlocked review files older
than one day. Files from older versions without a lease, or files with SQLite
sidecars, are left for manual removal when no review is running.

Use **Review local file conflicts…** in the File menu or texture workspace
to browse paginated groups of file versions with the same exact release and
replacement target. Filter by evidence and review state, select versions for
comparison, and record a non-destructive decision for selected groups.
Decisions require known file hashes and become stale when the cataloged version
set changes. Rescan changed files before relying on recorded hashes.

Use **Atlas regions** to draw, select, move, resize, hide, describe, tag, and
classify overlapping rectangular regions. Coordinates are top-left-origin
integer pixel boundaries (`x`, `y`, `width`, `height`) for the recorded
reference image, plus normalized fractions for proportional projections. The
annotation retains its image role, layout SHA-256, reference dimensions,
confirmation status, categories, entity associations, role, usage context,
contributor, and revision history. A region is not displayed on a different
local image layout unless its hash matches or the user explicitly confirms
that layout; the database never silently transfers region bounds.

Region names, descriptions, tags, categories, roles, and associated entities
participate in SQLite-backed texture search and entity/category browsing.
Region metadata, classifications, stable IDs, and revision history round-trip
through portable manifests and database merges. Contributions do not include
image bytes, cropped regions, local version IDs, or local paths. Conflicting
region identities, boundaries, or revisions stop an import/merge rather than
overwriting existing documentation. Region edits participate in the GUI's
transactional undo/redo history.

Fingerprinting remains optional. In the atlas workspace, **Fingerprint
selected** stores compact fingerprints for that region and its confirmed
reference layout. **Search image area** lets you choose a local image, drag a
query rectangle, and search for exact or perceptual region matches. Results
include their parent texture, game identity, match evidence, and navigation to
the documented region when a matching local version is available. Similarity
is review evidence only; it never merges records or transfers classifications.
Search examines all compatible candidates in bounded processing steps, and contributions contain
fingerprint metadata only. Imported annotations link to a local image version
only when its file hash and dimensions exactly match the recorded layout.

Fingerprint algorithm version 1 uses the bundled Pillow decoder. It selects
frame zero, applies EXIF orientation, converts to RGBA, and ignores embedded
ICC profiles (no color-profile conversion). Exact RGBA, RGB, and alpha hashes
are SHA-256 over the ASCII domain string
`ps2tdb:<algorithm>:v1` plus a NUL byte, unsigned big-endian width and height,
and the normalized channel bytes. RGB fingerprints include RGB values even
under transparent pixels. Exact file SHA-256 remains a hash of the original
encoded bytes.

Perceptual fingerprints composite RGBA over opaque black for the visual hash,
convert to grayscale, resize to 32×32 using Lanczos, compute the low-frequency
8×8 two-dimensional DCT, and threshold its 64 coefficients against the median
of the 63 non-DC coefficients. The transparency perceptual hash applies the
same DCT procedure to the alpha channel. Both are stored as 64-bit lowercase
hex values and compared by Hamming distance. Fingerprints also retain original
dimensions and alpha min/max plus transparent, partially transparent, and
opaque pixel counts. Versioned values and these characteristics are metadata
only; image data, thumbnail data, and local paths are never included in
portable contributions. Imported legacy hash fields retain version zero
because their historical normalization cannot be established.

## Use

- **Quick document** (or **Ctrl+D**) edits the selected texture, or lets you
  apply shared classifications to a multi-selection and then document each
  texture individually. Display names are stored separately from descriptions
  and physical filenames. Categories, entities, roles, usage contexts, tags,
  virtual folders, and confirmation status are written to SQLite; names,
  descriptions, tags, and folders change only when their operation is chosen.
  Categories and entities can be created inline. Type into the entity selector
  to search its paginated catalog choices. Save and next advances through the
  current selection. The inspector's linked-variant navigator follows only
  explicit connected `variant_of` relationships, pages large families, and
  opens each linked record with its game release and exact PCSX2 target intact.
  Presets are stored with the local catalog.
- **Browse → Collections** includes folders and metadata-based collections for
  categories (including subcategories), entities and their hierarchical
  descendants, texture roles, usage contexts, and tags. These views filter
  existing records and never duplicate textures or alter source files.
- **Browse → Documentation review queue** filters textures missing selected
  names, descriptions, categories, entities, roles, local images, or confirmed
  classifications. The main game and release filters, pagination, and gallery
  or table views remain available while reviewing.
- **Scan folder** runs in the background with an activity indicator and a count
  of supported files processed. Use **Cancel scan** to stop; any partial scan
  results are discarded, and the file operation already underway is allowed to
  finish. It recursively finds common image formats and PS2 `.tm2` / `.tex`
  files, guesses a description from each filename and its parent folders, and
  records the file path, size, hash, and available width, height, and alpha
  metadata. Unknown format metadata is left as `Unknown`.
- **Settings → Scanning → Scan summary history…** browses completed SQLite folder-scan
  summaries and their original per-record outcomes in pages. Open a linked
  catalog record only when it still exists; undo does not rewrite the historical
  outcome. Export a selected scan as a metadata-only JSON report without local
  paths or free-text reasons. Export runs in the background and can be canceled;
  an incomplete export does not replace an existing report. The report is not
  a portable catalog import.
  Canceled or failed scans, monitored imports, and older scans without summary
  records are not reconstructed; existing recognition-review history remains
  available.
- Scans recognize serials such as `SLUS_203.12` and `SLES-12345` in game
  folders and normalize them to `SLUS-20312` and `SLES-12345`. Additional
  recognized prefixes include `SCCS` and `PAPX` (including demo discs). A single
  unambiguous human title already in the catalog is suggested first, including
  for **Add texture file**. Case-only variants agree; different spellings are
  ambiguous, and generic unassigned or serial-only names are ignored. Otherwise,
  a user-supplied mapping is used if available, then the vetted built-in title
  list and the supplied serial database, followed by an unambiguous title next
  to the serial in a folder name. This is only a folder label, not a verified
  game title. Otherwise the serial remains visible as the game name. Suggestions
  use a snapshot taken when a scan starts and do not rename existing records.
  Earlier versions incorrectly suggested Grand Theft Auto III for SLUS-20312
  and God of War for SCUS-97328. Review and correct existing records with
  those serials; their saved titles take precedence over built-in suggestions.
  To correct an entire serial group, select it in **Game**, then choose
  **File → Rename selected serial game**. Review the suggested title and
  confirm the number of records to change. This replaces their existing game
  names regardless of other filters, but does not change serials, other
  metadata, or source files. Save the database to keep the correction.
  Unsaved texture detail edits are discarded when you proceed.
  You can edit the game name and serial. Choose
  **Auto-detect from folders** when scanning a folder containing several games.
  Serial matching is based on folder names, not a verification of the game.
  The supplied serial/title reference is bundled as `assets/ps2-serials.csv`.
  Entries are suggestions, not proof of game identity: unsupported serial formats are skipped, and serials
  with conflicting database titles are ignored unless covered by the vetted
  built-in list. If the file is unavailable, the built-in list still works.
  Existing catalog names and explicit user mappings take precedence.
  Selecting a texture shows conflicting bundled titles, if any, for its saved
  serial in **Bundled title conflicts**. These copyable, unverified candidates
  are for review only; they do not assign a serial or change the game name.
- **File → Load serial/title mapping** loads an optional UTF-8 CSV (a BOM is
  accepted), for example:

  ```csv
  serial,title
  SLUS-12345,Game Name
  ```

  Serials are normalized; blank titles, invalid serials, and conflicting
  duplicate titles reject the entire file. Case-only duplicate titles are
  accepted. Loading replaces the prior mapping for this app session; a
  header-only file clears it. By default nothing is saved between sessions.
  Choose **File → Remember current title mapping** to save a snapshot of the
  validated mapping for future launches. Loading another CSV remains
  session-only until you explicitly remember it again.
  **File → Forget saved title mapping** removes that snapshot without changing
  the current session. An unreadable or invalid saved mapping is ignored.
  The mapping data (not its CSV path) is stored separately from catalogs in
  the user's local config directory: `LOCALAPPDATA` on Windows (falling back
  to `~/AppData/Local`), `~/Library/Application Support` on macOS, or an
  absolute `XDG_CONFIG_HOME` on other systems (falling back to `~/.config`),
  under `PS2-Texture-Database/title-mapping.json`. It is not saved in the
  database, and loading or remembering it does not change existing records.
- Folders named `dump`, `dumps`, `organized`, `organized dumps`, `dumps organized`,
  and similar recognized names are marked as dumps; `replacements` and
  `organized replacements` folders are marked as replacements. Recognition
  uses complete folder names, not arbitrary substrings; unrecognized names
  remain unknown unless a recognized ancestor supplies the source type.
  Replacement folders are skipped during scans unless **Include
  replacements** is checked. Other files are still scanned and marked unknown.
  Choose **Dumps only** to scan only recognized dump/organized folders,
  including when the selected folder itself is a dump folder. This overrides
  **Include replacements**. The deepest recognized folder determines the
  classification, so a replacement folder inside a dump is excluded, while a
  dump inside a replacement folder is included. Skipped-file counts include
  excluded supported files, duplicates, and unreadable files.
- Use **Folder rules…** in the scan options to persist exact custom directory
  names as dump or replacement classifications. The deepest matching folder
  wins, and rules are stored in local workspace preferences rather than
  catalogs or community exports. Scans can suggest source types for nested
  folder names containing unambiguous dump/replacement terms; review and accept
  suggestions explicitly. Accepted suggestions apply to future scans.
- **Folder workflow-state rules…** separately saves local rules for organized
  and unorganized dumps and active, inactive, backup, or WIP replacements.
  Apply them to already-linked versions without rescanning; the deepest matching
  folder wins. Results are suggestions, confirmed reviews and source-kind
  evidence are preserved, and the operation supports undo/redo. Each operation
  is limited to 1,000 versions; select a narrower root when needed.
- After scanning into SQLite, **Review folder categories…** reviews local file
  versions under a selected folder in pages of 100. Exact semantic folder
  labels at multiple depths suggest encyclopedia categories with confidence,
  folder evidence, and local previews. Select rows to accept, edit or reject,
  and save reviewed labels as reusable local category rules. Rules can include
  comma-separated aliases, a required immediate parent, required ancestors,
  and a slash-delimited hierarchy pattern (`*` matches one folder and `**`
  matches zero or more). Optional normalized game serial and exact release ID
  conditions further scope rules; every configured condition must match.
  Nested location, building, room, character, creature, equipment and object
  folders can suggest typed entities and usage contexts such as interior,
  exterior, portrait, or image purpose. These remain review hints. Rules remain
  local workspace preferences. Rejections are stored per file version and
  folder evidence; acceptance adds confirmed category links without replacing
  existing classifications. Entity creation and association require a user
  action and remain suggested documentation. Source-type folder rules above are
  separate. Accepted classifications are portable; local paths and rejection
  evidence are not.
- SQLite scans reuse stored file hashes and image metadata only when the exact
  local path has a matching file size, nanosecond modification/change times,
  and file identity. Missing or whole-second timestamps, absent signatures,
  ambiguous cached versions, and moved or renamed files fall back to reading
  and hashing the image. **Force rescan** bypasses this cache. Stat signatures
  are a conservative optimization, not proof against filesystems that report
  unreliable timestamps; use Force rescan when source files or filesystem
  metadata may have changed without a detectable stat change.
- **Add texture file** adds one file when it is outside the folder you want to
  scan. It records a serial from the entered game name or parent folders (and
  falls back to the file path), and the source kind from its parent folders.
  Select a row to edit its game, description, tags, database subfolder, and
  observed in-game alpha behavior and notes.
- The list marks original source files as available or missing. Use
  **Relink / locate file** to point a catalog entry at a moved texture; its path,
  name, content hash, and readable image metadata are refreshed.
- Use **Remove texture from database** to remove a mistaken record. This only
  removes the catalog entry; it never deletes the original texture file.
- **Edit → Undo supported catalog change** offers bounded, session-local undo
  for supported edits, including SQLite texture detail and bulk documentation
  changes. Coverage is not universal: SQLite texture removal, relinking and
  community merges cannot currently be undone; save a backup first. Undo never
  restores externally changed files. Opening another database clears the SQLite
  session history; SQLite saves retain it. Pending detail edits are checked before undo; if you
  save pending details, choose Undo again to undo that save. Undo is unavailable
  while a scan is running.
- Alpha-channel presence is file metadata, not a prediction of game rendering.
  Record what you observe in-game: transparent pixels disappearing, partial
  transparency working, alpha being ignored/appearing black, or a
  game-specific result. Conflicting reports from merged catalogs are preserved
  in notes for review; older records default to “Unknown / not tested.”
- Search terms match across the game, filename, file SHA-256, path, description, tags, and
  subfolder. Multiple words narrow the results; the game and folder selectors
  filter them. The game selector groups records with the same normalized serial
  under one deterministic label, even when their game names differ; different
  serials and serial-less names remain separate. Search also matches alternative
  names within a serial group. Filtering and exporting preserve each record's
  game name and serial; they do not fill in missing serials. The folder selector
  includes unfiled textures and keeps empty folders visible for later assignment.
- To reconcile a legacy serial-less game, select its specific group in the
  **Game** filter, then choose **File → Assign serial to selected game**. Enter
  a serial and confirm the number of records affected. Matching textures already
  under that serial are merged with their metadata. When one matching source
  file is available and the other is missing, its path, filename, and source
  kind are retained; otherwise the first source is kept. Original texture files
  are never changed. Unsaved texture detail edits are discarded when you proceed,
  so save those edits first. This affects the whole selected game group,
  regardless of other filters. Save the database to keep the changes.
- The dimensions selector filters square, landscape, portrait, or unknown-size
  textures. **Missing serial only** shows records whose stored game serial is
  empty, without guessing or assigning a serial. Both combine with the text,
  game, and folder filters. **Clear filters** clears the search and all filters,
  returning to the first page without changing the catalog, sort order, or page size.
- Click a table heading to sort by game, filename, dimensions, alpha, source
  availability, or folder; click it again to reverse the order. Unknown values
  stay at the end, and sorting only changes the displayed order.
- Large result sets are paged. Choose 25, 50, 100, 250, or 500 rows per page
  and use Previous/Next to browse. With the table focused, Alt-Left and
  Alt-Right also change pages. Changing search terms, filters, or page size
  returns to the first page.
- With the texture table focused, Ctrl+C (Cmd+C on macOS) copies the selected
  row as tab-separated values. Right-click a cell for additional copy options.
- Create nested database folders using names such as `World/Grass`. These are
  catalog labels; original texture files are not moved or changed. Use the
  quick folder assignment selector on a selected texture to place it in an
  existing folder or mark it unfiled.
- Save a catalog as JSON (recommended), CSV, or tab-separated `.txt`. JSON and
  tabular files can be opened in an editor or spreadsheet and re-imported.
  SQLite saves run in the background with progress and safe cancellation before
  publication. They verify a temporary snapshot before replacing the destination;
  unchanged saves check for external changes without making a new copy. Changed
  saves still copy the entire catalog. Close other applications using the
  destination before saving; SQLite sidecar files prevent safe replacement.
  **File → Save backup copy** saves a separate
  snapshot without changing the open database or its unsaved status; first save
  any pending texture detail edits. Backups and selected-game exports reject the
  open database and cataloged texture paths, including identifiable aliases.
  Database saves also reject cataloged texture paths.
  SQLite backup copies are integrity- and foreign-key-checked before replacing
  their destination. **File → Restore backup to new database** validates the
  chosen backup, saves a safety copy of the current catalog, and restores to a
  new file without changing the open catalog. **File → Check database
  integrity** reports SQLite and selected association checks in the background;
  missing local files are reported separately and are not database corruption.
  It does not repair data. Automatic backup scheduling and retention are not yet
  available.
  Entries are saved by game identity, folder, and filename, keeping spelling
  variants of the same serial together without changing the current view.
  Empty folders are preserved in each format. The separate readable
  text report groups all textures by game identity (normalized serial, or exact
  name when serial-less), then database folder or unfiled. It includes each
  record's identifiers, source and available annotations, with multiline notes
  indented. It does not change the catalog or texture files and is not an
  editable or importable database. Export rejects the open database and
  cataloged texture paths as destinations, including resolved aliases and,
  where identifiable, hard links. Choose a separate report file.
- **Import and merge** combines another user's or game's database. Matching
  record and metadata-difference counts are shown in the confirmation. Choose
  **No** to review the full comparison, then close it to return to the same
  confirmation and choose **Yes** to merge or **Cancel** to stop. The file
  does not need to be selected again.
  Matching metadata is combined and conflicts may be reported. Proceeding
  discards unsaved texture detail edits; canceling leaves them untouched.
  Wait for any folder scan to finish before merging. Source files are not
  changed. Matching
  content with the same game serial is kept once even if game names are spelled
  differently; otherwise names must match. Matching uses the file SHA-256 when
  available, or its path when not. Identical textures can belong to different
  game serials. Records with a serial and records without one are not assumed
  to be the same game; assign their serials before merging if appropriate.
- **Compare database** previews which textures are new, which match, and where
  matching records have different metadata. Its resizable, scrollable window
  shows all new textures and differences with counts and current versus selected
  values for each changed field, including descriptions, tags, folder, dimensions,
  alpha annotations, source type, and game name. Values use JSON notation:
  `""`, `[]`, `null`, `false`, and `0` are distinct, and newlines and other
  control characters are escaped so copied values remain unambiguous. When
  matching records have different game spellings, it also shows both actual
  game names and the game serial when available. Select and copy text, right-click for copy options,
  or use **Copy all**. Comparing does not alter either database; use Import and
  merge afterward if you want to combine them. The merge review uses the same
  comparison; the displayed values are inputs, not a prediction of merged values.
- Keep each game in its own database if desired, then merge those files into a
  master database at any time.
- **Export selected game database** creates a separate editable JSON, CSV, or
  tab-separated database for one game without changing the open master catalog.
- Unsaved edits are shown in the window title and status bar. Opening another
  database or closing the app offers Save, Discard, or Cancel first.
- Use the upper-right button to switch between light and dark mode. Hover over
  controls for tips and right-click fields or table cells to copy. Texture
  details provide copy buttons for the filename, filename stem (often the
  PCSX2 texture identifier), file SHA-256, and serial candidates found in the
  texture's parent folders. Candidate diagnostics recognize both Windows and
  POSIX path separators, ignore the filename, and show distinct candidates
  as unverified, informational suggestions; this details display does not
  assign or modify the saved serial, including when it differs from a
  candidate. Scanning may still assign an unambiguous serial as described
  above. Use the mouse wheel over the details panel to scroll through its
  fields.

The database stores catalog records and paths; it does not copy texture assets.
Moving a texture later may make its saved path stale, but the catalog record
and searchable metadata remain available so it can be relinked.

In the encyclopedia hierarchy, a root entity's documented direct-texture count
is scoped to the selected release and counts textures with confirmed or partial
documentation. Suggested-only textures are excluded; child entity textures are
not included.

For a selected entity, use **Related entities** or **Navigate to parent** to
open connected entries; the arrows page through larger sets. The path shows one
parent chain, while the parent picker lists all recorded hierarchical parents.
Scroll the path horizontally for hidden ancestors and recent entries. On a
narrow window, **Hide results** and **Inspector** make more room for the
entity and its linked textures.

## Texture organization

Use **Browse → Organize textures** to create a dry-run folder plan from game
release, category, entity hierarchy, role, interior/exterior usage, virtual
folder, source classification, and optional tags. The plan can cover selected
textures, the current filtered collection, a selected game release, or cataloged
files below a local directory. Preview pages are bounded and searchable. Review
missing and unclassified files, ambiguous classifications, same-path collisions,
and existing identical or differing destination files before running an
operation. Destinations can be edited without renaming the original file, and
individual versions can be excluded. Copy is the default; move is opt-in.

General-purpose exports are organization folders, not PCSX2 load directories.
The optional **PCSX2 v2.0.0 replacements** profile preserves each exact filename
and uses `<serial>/replacements/`; this layout is based on the [PCSX2 v2.0.0
replacement loader source](https://github.com/PCSX2/pcsx2/blob/v2.0.0/pcsx2/GS/Renderers/HW/GSTextureReplacements.cpp#L261-L285)
and its recursive search
[implementation](https://github.com/PCSX2/pcsx2/blob/v2.0.0/pcsx2/GS/Renderers/HW/GSTextureReplacements.cpp#L352-L386).
This is a version-specific claim, not a guarantee for other PCSX2 versions.
For example, the inspected [v2.9.262 loader](https://github.com/PCSX2/pcsx2/blob/v2.9.262/pcsx2/GS/Renderers/HW/GSTextureReplacements.cpp#L410-L479)
also recognizes serial ZIPs; this tool does not create those archives. The
verified profile requires one selected release and does not invent replacement
names or merge game identities.

Before execution, the tool checks path components, reserved names, case-folded
collisions, symlinks, source/destination containment, and file contents. A
differing destination requires a separate explicit approval and retains a
backup in the operation journal. Files are copied and verified before catalog associations
are committed; for moves, the original is removed only after the destination
and associations have succeeded. Incomplete-operation journals and any
overwrite backups are stored below
`.texture-organization-operations` inside the chosen destination and contain
local absolute paths; do not share that internal journal directory. Community
contributions remain metadata-only and omit these paths and image bytes.

## Live PCSX2 texture monitoring and coverage

Use **Browse → Live PCSX2 monitoring** to add local dump or replacement
directories and explicitly associate each with a catalog game release. Start,
pause, resume, stop, and reconcile polling from the workspace. The dependency-
free monitor checks file metadata once per second, waits for two stable polls,
and queues at most 256 pending filesystem events; if a burst exceeds that
queue, reconciliation retries the remaining changed signatures. Only supported
texture-image files are monitored. A newly stable file is scanned once per
changed file signature and sent through existing serial, release, replacement
identity, and documentation-review handling. Uncertain matches are not
accepted based on visual similarity. Optional fingerprint generation is off by
default and capped at 100 target identities per batch, using ten-file database
batches.

Monitoring reads only the user-selected filesystem directories. It does not
inspect a running PCSX2 process, read emulator memory, install plugins, or
modify, rename, or delete monitored files. A recognized serial in a folder is
used as evidence and conflicting serials require review; the selected catalog
release remains an explicit association. Directory selections are stored in
the local application configuration and are not included in community
contributions. Monitoring is polling rather than native OS event watching, so
detection latency depends on the polling interval and large trees require
periodic full directory walks. This is synthetic/local filesystem monitoring;
it does not assert compatibility with a PCSX2 dump workflow or verify that the
emulator loaded a replacement.

Use **Browse → Replacement coverage** to inspect distinct game/release and
replacement-target identities, their locally available original and
replacement versions, missing local versions, documentation state, and
multiple replacement versions. Entity descendants and category descendants,
roles, usage contexts, virtual folders, tags, games, and text search can filter
the paginated results. Coverage reports contain target identifiers and
classification metadata only, not local paths or image data. Counts describe
known catalog targets and locally observed dump files; they are not a claim of
complete game-texture coverage. An available replacement file also does not
prove that PCSX2 loaded or used it.

Texture and atlas-region similarity searches no longer truncate candidate groups.
Exact hashes and safe low-distance band searches use indexed selection; higher
distance thresholds evaluate all compatible perceptual fingerprints. Matches are
staged in disposable SQLite TEMP storage and returned in deterministic pages.
Both search workspaces use cancellable background workers with progress reporting
and discard results after catalog changes. Each page currently repeats evaluation;
large permissive searches can take time and require temporary disk space.
The legacy `candidate_limit` argument is accepted but no longer limits coverage.

## Tests

Run the tests with Python's Tk support and a working display:

```sh
python -m unittest -v
```

On headless Linux, install the development/test packages `python3-tk`, `xvfb`,
and `xauth`, then run `xvfb-run -a python -m unittest -v`. The desktop build
workflow uses this virtual display for its Linux tests; a Tk display probe
fails the job if GUI tests cannot run. These tools are not runtime requirements
for packaged applications. The packaged Windows smoke mode blocks Python
socket and DNS operations before creating Tk or the application, then repeats
the guard while checking a local scan, save/reopen, and clean shutdown.
