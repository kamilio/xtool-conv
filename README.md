# xtool-conv

Tools for current xTool Studio `.xs` projects: previews, editable text, canvas
assembly, validation and cloud file operations. No command controls the laser.

| Command | Purpose |
| --- | --- |
| `xtool-conv` | Render monochrome PNG previews |
| `xtool-project` | Inspect, validate, repair, combine canvases and build flip jigs |
| `xtool-cloud` | Find, inspect, download, edit, upload and verify cloud projects |
| `xtool-materials` | Manage cloud material entries and inspect their presets |

```text
download + revision sidecar → local edit → geometry + native checks
                                        → conditional upload → byte verification
```

## Install

Requires Python 3.11–3.13 and [uv](https://docs.astral.sh/uv/).
On Apple Silicon macOS, install LevelDB before syncing dependencies:

```sh
brew install leveldb
CPLUS_INCLUDE_PATH=/opt/homebrew/include LIBRARY_PATH=/opt/homebrew/lib uv sync
```

Native validation requires Node.js 22+ and xTool Studio **1.9.11** installed at
`/Applications/xTool Studio.app`. The checker reads version- and hash-pinned
installed modules. It does not launch Studio. Unsupported versions fail
explicitly. Vendor modules, binaries and fonts are not distributed here.

## SVG to cloud

Import a laser SVG directly into a new cloud project using your signed-in Studio
account. The default machine is **xTool S1 (MD2)**. Select an existing cloud
project whose active canvas has the S1 material and processing settings you want
to reuse. Other machines require an explicit `--device` code and matching saved
settings in the template:

```sh
uv run xtool-cloud import-svg design.svg --from "Existing laser project" \
  --name "New board" --sheet 457.2 304.8 --folder Christmas -o work/board.xs
```

Black filled paths become engraving objects. Unfilled stroked paths become cuts.
SVG physical dimensions, nested transforms and path holes are retained. `--sheet`
centers the SVG canvas at its original scale without adding a frame or guide.
Engraving runs before cuts. Import rejects a sheet
that is too small, ambiguous template settings, and unsupported artwork such as
text, images, clipping, white overlays or dashed strokes. Convert those to plain
paths first. Supported SVG containers are `svg` and `g`, with `path` artwork.

The command validates the native project, uploads it, and reads back the saved
cloud bytes. It retains the prepared `.xs` and any reservation receipt if the
save fails. Use `xtool-cloud recover FILE` before considering another upload.
Authentication reuses Studio's session and never writes tokens into the project.

For a local template and local output, use `xtool-project import-svg` with the
same arguments except `--folder`. `--from` then names a local `.xs` file.
The Python entry points are `xtool_svg.import_svg(entries, source, name=..., sheet=...)`
and `Cloud().import_svg(source, template=..., name=..., output=..., sheet=..., folder=...)`.

## Inspect saved cloud placement

```sh
uv run xtool-cloud inspect "CLOUD_ID"
uv run xtool-cloud inspect "CLOUD_ID" --canvas "Back"
```

`inspect` accepts an exact project name or cloud ID and prints JSON with the
downloaded revision, sync timestamp, saved active canvas ID and every canvas's
objects and effective processing settings. `--canvas` selects an exact canvas
title or ID without changing the saved active canvas. Duplicate titles require
an ID. The Python API is `Cloud().inspect(name_or_id, canvas=None)`.

Object `x`, `y`, `width`, `height` and `transform` retain the stored values.
`transformed_bounds` gives computed canvas-coordinate bounds in millimeters from
the saved vector paths, including referenced paths and text glyph transforms.
These bounds use Skia floating-point precision. Bitmap bounds come from traced
ink contours and are labeled as approximations by `bounds_source: "traced bitmap"`.
Unsupported or missing geometry has null bounds with a `bounds_error`, while its
saved dimensions remain available. Hidden and excluded objects are included with
`enabled: false`. Processing values include profile values and ordered patch
overrides for each canvas's active mode.

```text
cloud revision → disposable download → saved geometry + settings → JSON
```

This command only reads the cloud and removes its temporary download. It reports
saved project geometry, not live machine-job placement or unsaved editor changes.
It does not establish physical flip alignment or perform native validation.

## Local files

```sh
uv run xtool-project inspect design.xs
uv run xtool-project validate design.xs
uv run xtool-project repair design.xs -o work/repaired.xs
uv run xtool-conv design.xs -o work/previews
uv run xtool-cloud edit-file design.xs --text "Example" --max-width 26 -o work/edited.xs
```

`inspect` checks structure and lists canvas/object IDs, text, saved dimensions,
transforms, computed bounds and effective
processing parameters. `validate` also checks enabled artwork and native
load/save preservation. `repair` fixes known metadata and shared profile/patch
references while preserving processing values. It refuses to guess missing
geometry or lost parameter values.

Name editing targets objects labeled `Name — double-click to edit`. Use
`--match "Existing text"` or an exact text-object ID from `inspect` to select a
different object. Text matching and the default marked-name edits apply across
all canvases. For an existing project, use `--canvas CANVAS_ID --match OBJECT_ID`
to constrain `edit` or `edit-file` to one saved canvas. Canvas titles also work
when unique. Selection preserves the saved active canvas and every other canvas.
The Python API accepts `edit_names(entries, text, canvas_id=..., match=...)`.
Names stay centered and shrink to fit their stored dimensions.
Arial Rounded MT Bold is the default font. `--font-file` selects another installed
outline font. Single-line left-to-right text and mixed scripts are supported.
Unsupported glyphs, bidi controls, rotated, skewed or mirrored text are rejected.
Install the chosen font on other machines used to edit the resulting project.

Previews use saved vector paths, glyph outlines and traced bitmap contours.
Hidden objects, layers, groups and excluded processing objects are skipped.
The output is monochrome at 300 DPI. Cut and score strokes are illustrative;
previews do not simulate power, kerf, material removal or scorch.

By default, each visible canvas is cropped to its artwork with a 2 mm margin.
Use `--canvas` with an exact canvas ID from `inspect` to render one canvas.
For front/reverse comparisons, use the same `--viewport X Y WIDTH HEIGHT` on
both renders. Values are millimeters in the saved canvas coordinate frame:

```sh
uv run xtool-conv design.xs --canvas FRONT_ID --viewport 0 0 457.2 304.8 -o work/front
uv run xtool-conv design.xs --canvas REVERSE_ID --viewport 0 0 457.2 304.8 -o work/reverse
```

The fixed viewport clips artwork without recentering, adding margins or adding
sheet outlines. It keeps the same origin and 300 DPI scale, including when the
viewport contains no marks. Width and height must be positive. Hidden canvases
remain excluded. Output names retain their original project panel numbers.
The Python API is `convert(source, output_dir, canvas_id=..., viewport=(x, y, width, height))`.

## Material library

`xtool-materials` uses Studio's signed-in account and prints JSON. `list`, `show`
and `presets` read cloud data. Use the numeric material ID returned by `list`,
not the separate `recordId` in a detail response.

```sh
uv run xtool-materials list
uv run xtool-materials list "Wood"
uv run xtool-materials show MATERIAL_ID
uv run xtool-materials presets MATERIAL_ID --device MD2
uv run xtool-materials presets 0 --device MD2
```

Material `0` lists unattached saved presets, including named defaults. `MD2` is
the native S1 device code and the default for these commands.

The following commands **write to the cloud material library**:

```sh
uv run xtool-materials create "Example plywood" --thickness 3 --remark "Supplier notes"
uv run xtool-materials add-preset MATERIAL_ID Cut --from-preset PRESET_ID --power 70 --speed 15
uv run xtool-materials update MATERIAL_ID --thickness 3.2
uv run xtool-materials update MATERIAL_ID --name "Renamed plywood"
uv run xtool-materials delete MATERIAL_ID
```

Create adds a material without processing presets. `add-preset` copies an
unattached preset ID from `presets 0`, changing only power (percent) and speed
(mm/s). It retains the operation, device, passes and other native parameters,
without changing the original preset. It verifies the new record and preserves
every existing preset. The SDK method is
`Materials().add_preset(material_id, name, source_id=..., power=..., speed=...)`.

xTool stores material thickness to two decimal places. For example, 3.175 mm
reads back as 3.18 mm. You can also add processing presets
in Studio. Update changes only the supplied name, thickness or remark and retains
existing presets across devices. Renaming updates the English name and xTool
regenerates its other translations. Delete removes the selected material and its
associated presets. Updates and deletion require a user-created material in your
library. These commands do not apply a material to artwork or change saved Wood
default values.

Writes are not automatically retried. The CLI verifies the result by reading it
back and reports uncertain outcomes with the known material ID when available.
Inspect `list` and `show` after a failure before retrying. Pre-write checks detect
observed changes but cannot prevent a concurrent Studio edit between the check
and save. API routes were traced in Studio 1.9.11, reads verified against the live
service, and mutations tested with synthetic records and mocked responses.

## Saved presets and canvas assembly

`presets`, `defaults` and `jig` read the signed-in account's saved
presets. They require an S1 40W project using flat-plane processing and these
exact preset names:

- `Wood 1/4 Cut Default`
- `Wood Score Default`
- `Wood Engrave Default`

Preset values and IDs are fetched at runtime. No account presets are bundled.
Material and thickness choices are retained. `defaults` explicitly changes
processing parameters, while repair, name editing and generic uploads preserve
the existing values.

```sh
uv run xtool-project presets
uv run xtool-project defaults design.xs -o work/defaults.xs
uv run xtool-project jig design.xs --canvas "Canvas title" --outline "Outline name" -o work/jig.xs
```

The jig command retains the original canvas and creates a separate flip-jig
canvas. Its outline runs before the extension arcs without retracing shared
edges. Generated layer ranks run from highest to lowest: engraving, inner cuts,
outline, then jig extensions. This requires custom planning with processing by
layer enabled. Automatic planning ignores that switch.

Jig records are stored in the outline's native `customData`. Repeated generation
is detected. Some stretched curves are refused when containment, opening or
non-overlap cannot be verified. Symmetric outlines can have zero extension arcs.

Combine canvases using a JSON layout such as:

```json
{
  "name": "Combined example",
  "canvases": {
    "Layout": [
      {"file": "first.xs", "canvas": "Canvas title", "dx": 0, "dy": 0},
      {"file": "second.xs", "canvas": "Canvas title", "dx": 100, "dy": 0}
    ]
  }
}
```

```sh
uv run xtool-project combine --layout work/layout.json -o work/combined.xs
```

`combine` builds a new project and remaps canvas/object IDs. Use it for new
assemblies, not to rebuild existing canvases during an edit. To add new canvases
to an existing project, use `append`, then upload the whole file with `--replace`:

```sh
uv run xtool-project append work/downloaded.xs --from work/additions.xs \
  --canvas NEW_CANVAS_ID -o work/edited.xs
```

Append preserves the base project's identity, canvas bytes, processing settings,
active canvas and revision sidecar. Only the appended artwork gets new IDs.
For geometry edits to existing objects, `xtool_canvas.load_canvas` and
`write_canvas` let Python callers retain the canvas and object IDs and untouched
archive entries. Retain the revision sidecar and validate the result before save.

To consolidate artwork into existing sheets, use the Python API
`replace_canvases(base, {target_id: (source_entries, source_canvas_id)}, remove=[obsolete_ids])`.
It retains destination project/canvas identity, titles, order, visibility and
active canvas. Source artwork and processing settings replace only the selected
canvases, with fresh imported object/profile IDs. Untouched canvases keep their
exact bytes and processing. Removal is explicit and rejects the active canvas,
unknown IDs and IDs also being replaced. It does not fetch or apply presets.

```python
import json
from pathlib import Path
from xtool_canvas import replace_canvases
from xtool_cloud import validate_publication, write_cloud_project
from xtool_project import read_project, refresh_cover

result = replace_canvases(read_project("downloaded.xs"), {
    FRONT_ID: (read_project("front.xs"), FRONT_SOURCE_ID),
    REVERSE_ID: (read_project("reverse.xs"), REVERSE_SOURCE_ID),
}, remove=[OBSOLETE_ID])
refresh_cover(result)
validate_publication(result)
write_cloud_project(result, Path("prepared.xs"),
                    json.loads(Path("downloaded.xs.cloud.json").read_text()))
```

The archive retains existing resources and profiles, which may be shared with
untouched canvases. Refresh the project cover after replacement, then save the
whole prepared package with `xtool-cloud upload prepared.xs --replace CLOUD_ID`.

Source paths are relative to the layout file. Offsets are millimeters. Combine
preserves saved per-object profiles, patches, material and thickness without
loading or applying cloud presets. Device and canvas-wide settings must be
compatible. Use the separate `defaults` command when preset replacement is
wanted. Local writing commands validate
before publishing their output and refuse existing destination files.

## Cloud operations

Cloud commands use the account signed in to Studio on this Mac. They read a
private temporary copy of its session database. Credentials are not printed or
stored in project files. The commands use internal xTool APIs, which may change.
Current v2 projects and Cloudflare storage are supported.

```sh
uv run xtool-cloud find "Example"
uv run xtool-cloud download "Example project" -o work/downloaded.xs
uv run xtool-cloud edit-file work/downloaded.xs --text "Example" -o work/edited.xs
uv run xtool-cloud upload work/edited.xs --replace "Example project"
uv run xtool-cloud upload design.xs --name "New example"
```

Selectors accept an exact name or the exact cloud ID printed by `find`. IDs
disambiguate duplicate names. Replacement preserves the current name unless
`--name` is explicit. Keep the downloaded `.xs.cloud.json` sidecar beside edited
files; it records the revision used for concurrency checks. Upload without
`--replace` refuses a file with cloud provenance before cloning or authentication.
The Python upload API also rejects a sidecar naming another cloud project or
revision. Keep the sidecar throughout editing, including when changing filenames.

For each iteration, inspect the entire saved project before selecting a canvas.
The saved active canvas is one canvas, not an inventory of the project or proof
of which revision an open app is showing. `create` and cloud `import-svg` create
new cloud projects. Their `--from` argument supplies a template, never a
replacement target. Use local preparation plus `upload --replace CLOUD_ID` to
update an existing full package. Local files are working data, not another
version to open in Studio.

`edit`, `create`, `upload`, `repair` and `defaults` under **`xtool-cloud` write to
the cloud**. `edit-file` only writes locally. Uploads run production and native
validation first, reuse verified unchanged objects, then fetch every committed
object to check its bytes. Identical content and name produce a verified no-op.
Limits are 10,000 files, 256 MiB per file and 512 MiB total.

Failed new uploads retain their prepared local file and a reservation receipt
when the server supplied an ID. A failed save may have completed remotely:

```sh
uv run xtool-cloud recover work/prepared.xs
```

Recovery performs cloud reads only. It verifies exact content and stable remote
metadata, then refreshes the local sidecar. It refuses missing, empty or different
remote data. It does not resume an empty reservation or guess an unknown ID.
Cloud create/revision/commit requests are not automatically retried. Immutable
object uploads may retry at the same unique key without overwriting an object.

## Validation limits

Revision and sync checks catch observed cloud changes, but the server's atomic
condition uses its sync timestamp. A change between the final check and commit
cannot be ruled out. Local cleanup and sidecar updates have the corresponding
check-to-write race. Keep input, output and sidecar files unchanged while a
command is running.

Separate profile IDs protect tested parameter-edit sequences across canvases.
Studio can merge them again during mode, device or power changes and some imports.
Revalidate after those operations. Repair cannot recover parameter values
already lost by Studio.

Native checks cover loading, serialization, geometry hydration and parameter
edits. They do not prove editor rendering or arbitrary machine G-code. Zero
power means enabled motion without laser output, not a skipped object. Intentional
integer multipass processing is supported.

## Tests

```sh
uv run python -m unittest -v
```

The public tests use synthetic shapes, images and mocked HTTP transports.
No personal projects, account records or fixture archives are included. The
native planner regression uses four generated rectangles and runs only when its
supported Apple Silicon/macOS runtime is installed. It checks confinement before
loading the compiler and does not connect to an app, device or network.
