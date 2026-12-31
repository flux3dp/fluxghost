# OpenCV

`ws://127.0.0.1:8000/ws/opencv`

General OpenCV image service. The client uploads an image once (keyed by its URL), then can request unsharp-mask sharpening of that cached image; the sharpened result is returned as a PNG binary frame. It also provides one-shot circular-blob detection (`detect_blobs`) and ArUco tag detection (`detect_tags`) used by Beam Studio's Print and Cut alignment, silhouette contours (`image_contour`), the HEXA G galvo field-lens calibration solver (`solve_galvo_coupon`) and the probe-based galvo calibration that replaces it (`galvo_probe_*`).

- **Handler**: `fluxghost/api/opencv.py` (`opencv_mixin`), wrapper `fluxghost/websocket/opencv.py`, route `fluxghost/http_websocket_route.py:29` - **Beam Studio client**: `packages/core/src/web/helpers/api/open-cv.ts` (`OpenCVWebSocket`, used by the Sharpen dialog `app/components/dialogs/image/Sharpen.tsx`)

## Connection

No URL parameters. Commands are plain-text frames `<cmd> <params...>` dispatched via `cmd_mapping` (`fluxghost/api/opencv.py:19-22`, `fluxghost/api/misc.py:29-56`). The connection holds per-session state: `self.imgs`, a dict mapping the client-supplied URL string to the decoded OpenCV image, plus an access-order history deque (`fluxghost/api/opencv.py:23-31`). State is lost when the socket closes.

## Commands

### `upload <img_url> <file_length>`

Uploads an image and caches it under `img_url` (`fluxghost/api/opencv.py:33-48`). `img_url` is an opaque key — the server never fetches it; the client sends the actual bytes. The image is decoded with PIL and converted `RGBA → BGRA` (`cv2.COLOR_RGBA2BGRA`), so it should have an alpha channel (Beam Studio uploads the blob fetched from an object URL).

```
→ upload blob:file:///1234-abcd 152833
← {"status": "continue"}
→ <binary chunks totalling 152833 bytes>
← {"status": "ok"}
```

Binary upload follows the standard `BinaryUploadHelper` flow (`fluxghost/api/misc.py:59-89`): stream binary frames until exactly `file_length` bytes have arrived.

### `sharpen <img_url> <sharpness> <radius>`

Applies an unsharp mask to the previously uploaded image (`fluxghost/api/opencv.py:50-65`). `sharpness` is parsed as float, `radius` as int. Implementation: Gaussian blur with kernel size `2 * radius + 1`, then `cv2.addWeighted(img, 1 + sharpness, blur, -sharpness, 0)`. The result is PNG-encoded and sent as a **single raw binary frame** with no preceding JSON header.

```
→ sharpen blob:file:///1234-abcd 3.5 2
← <binary frame: PNG bytes>
```

If `img_url` has not been uploaded on this connection:

```
→ sharpen blob:file:///1234-abcd 3.5 2
← {"status": "need_upload"}
```

The Beam Studio client reacts to `need_upload` by fetching the URL, running `upload`, and re-sending the same `sharpen` command (`open-cv.ts:82-112`).

### `detect_blobs <file_length> [<json_params>]`

Detects dark circular blobs (e.g. printed alignment marks) with `cv2.SimpleBlobDetector` (`find_blob_centers` in `fluxghost/utils/camera/corner_detection/find_corners.py`). Unlike `sharpen`, this is a one-shot command: the image is streamed directly after the command and is not cached in `self.imgs`.

`json_params` is an optional JSON object; recognized keys are forwarded to `find_blob_centers`: `min_threshold`, `max_threshold`, `min_area`, `max_area`, `min_circularity`, `max_circularity`, `min_convexity`, `max_convexity`. Unknown keys are ignored. The uploaded image is decoded with PIL, converted to RGB then BGR, so any common format (PNG/JPEG, with or without alpha) works.

Response `points` are blob centers in image pixel coordinates.

```
→ detect_blobs 152833 {"min_area": 500, "max_area": 3000, "min_circularity": 0.7}
← {"status": "continue"}
→ <binary chunks totalling 152833 bytes>
← {"status": "ok", "points": [[102.5, 88.1], [1893.2, 87.4], [103.0, 1401.8], [1894.1, 1400.2]]}
```

- **Beam Studio client**: `OpenCVWebSocket.detectBlobs` (`packages/core/src/web/helpers/api/open-cv.ts`), used by `app/components/dialogs/PrintAndCut/utils/alignByCamera.ts`.

### `detect_tags <file_length> [<json_params>]`

Detects printed ArUco tags (`DICT_4X4_50`, dark on bright) with `find_tags` in `fluxghost/utils/camera/auto_pnp.py` — the detector behind `auto_pnp_tags` on `/ws/camera-calibration`, here without inverted polarity and without undistortion: the image is expected to be rectified already (Beam Studio sends its preview image). One-shot command like `detect_blobs`, decoded the same way.

`json_params` is an optional JSON object with one key, `tag_size`: the width of a tag in image px, when the client knows it. The detector then sizes its adaptive threshold windows by the tag's cells (one to three cells) instead of the OpenCV defaults (3 to 23 px), which are too small for a tag seen up close: on a 120 px tag with mottled black they break the border apart and the tag is not found.

Response `tags` holds every tag found, a repeated id included; picking the ids to use is the client's job. `corners` are in image pixel coordinates, refined to sub-pixel, clockwise from the tag's own top-left whichever way the tag is turned.

```
→ detect_tags 152833 {"tag_size": 120}
← {"status": "continue"}
→ <binary chunks totalling 152833 bytes>
← {"status": "ok", "tags": [{"id": 0, "corners": [[20.0, 20.0], [79.0, 20.0], [79.0, 79.0], [20.0, 79.0]]}]}
```

- **Beam Studio client**: `OpenCVWebSocket.detectTags` (`packages/core/src/web/helpers/api/open-cv.ts`), used by Print and Cut's ArUco marks.

### `image_contour <file_length> [<json_params>]`

Detects the outer silhouette of the image content and returns its contours — used by Beam Studio's Print and Cut, which builds the offset cut path client-side (round-join ClipperOffset on the raw silhouette). One-shot command like `detect_blobs`.

The mask comes from the alpha channel when the alpha channel actually contains background pixels (some `alpha == 0`; the mask is then `alpha > 0`, so anti-aliased thin strokes are kept). A merely translucent pixel — e.g. a resize artifact on the last row of an otherwise opaque PNG — does not switch to alpha mode; otherwise from luminance (`gray < threshold`, i.e. dark content on a light background), then `cv2.findContours(RETR_EXTERNAL)` + `approxPolyDP(epsilon)`. Contours smaller than `min_area` are dropped, where size is the filled pixel count (`contourArea + arcLength/2 + 1`, Pick's theorem) rather than the raw polygon area, so a 1 px-wide stroke of length ≥ `min_area` — e.g. a hairline along the image edge — is kept.

`json_params` keys (all optional): `threshold` (int, default 242, i.e. ~95% brightness), `epsilon` (float, default 1.0), `min_area` (float, default 100).

Response `contours` is a list of contours, each a list of `[x, y]` points in image pixel coordinates.

```
→ image_contour 152833 {"threshold": 250, "epsilon": 1.0}
← {"status": "continue"}
→ <binary chunks totalling 152833 bytes>
← {"status": "ok", "contours": [[[18.0, 42.0], [305.0, 12.0], ...]]}
```

- **Beam Studio client**: `OpenCVWebSocket.imageContour` (`packages/core/src/web/helpers/api/open-cv.ts`), used by `app/components/dialogs/PrintAndCut/utils/computeCutPathD.ts` (caches the contours per design, offsets them with ClipperOffset, and falls back to a bounding-box outline when this call fails).

### `galvo_probe_*` — HEXA G galvo calibration by probe passes

Six commands for Beam Studio's galvo calibration (spec: beam-studio `docs/prd/hexa-ii-galvo/galvo-probe-calibration.md`). The galvo marks a sheet in seven passes — the pattern, then one pass per shape parameter — among dots the nozzle engraved first; every galvo ring is placed by the dots around it in the same photo, so the head camera's own error cancels. Implementation: `fluxghost/utils/camera/galvo_probe/` (`layout`, `photo`, `measure`, `solve`, `coarse`, `pitch`; `api.py` is what these commands call). Nothing is kept between commands: a photo command answers with what was read, and the solving commands take those answers back.

Photo commands are `<command> <file_length> <json_params>` → `continue` → the **raw** head-camera frame (not a remap; EXIF orientation is applied as everywhere else) → `ok` / `fail`. JSON commands are `<command> <json_params>`. Common photo keys: `camera` (`{k, d, rvec, tvec}`, the head camera's saved parameters), `park` (`[x, y]` bed mm of the head when the frame was taken), `centre` (`[x, y]` bed mm the lens centre was commanded to), `field` (70 / 90 / 110), `polarity` (`"bright"`: marks lighter than the sheet, black card; `"dark"`: darker, cardboard or wood), `box` (optional `[x0, y0, x1, y1]`, the head-relative bed area read from a frame, default `[-160, 0, 0, 140]`). The frame is rectified to 20 px/mm with the camera parameters, which only have to be good to about 1.5 mm.

A stage that cannot give a result answers `{"status": "fail", "info": <code>, "reason": <text>}`:

| `info` | meaning |
|---|---|
| `BAD_PARAMS` | a key is missing or malformed, or there is no layout for the field |
| `DOTS_TOO_FEW` | the dot-scale photos do not share enough marks |
| `RINGS_MISSING` | a node, most of a pass's probe rings or most edge rings were not read; `reason` lists the nodes |
| `MIRRORED` | the identity ring (or the coarse pattern's tick) is on the wrong side: an axis is inverted |
| `COARSE_NOT_READ` | the coarse pattern's frames or tick are not in the photo |
| `COARSE_OUT_OF_RANGE` | the coarse pattern is under 0.6 or over 1.6 of its size, or the bulge change did not move it |
| `RESPONSE_OUT_OF_RANGE` | a probe pass moved the marks under 0.4 or over 2.5 times what its parameter should |
| `ILL_CONDITIONED` | the measurement does not tell the parameters apart |
| `TILE_OUT_OF_RANGE` | a tile larger than the field |

| command | params | answer |
|---|---|---|
| `galvo_probe_layout` | `{field}` | `passes` (7 × `{pass, paths, key?, param?, change?}`, field mm polylines; passes 1–6 name the card key / `galvoParameters` entry to change and by how much), `dots` (nozzle dots, field mm), `dot_r`, `dot_pitch`, `coarse` (`set_a`, `set_b`, `change`), `parks` (six head positions for the measurement photos, relative to the lens centre), `pitch_check` (`{pitches, move}`), `extent` |
| `galvo_probe_coarse` (photo) | common keys | `size_x`, `size_y` (the pattern against its commanded size), `bow_a`, `bow_b` (corners against the middle of each side: left, right, top, bottom), `tick`, `centre` |
| `galvo_probe_coarse_solve` | `{field, baseline, readings}` — `readings` the answers above, `baseline` `{galvoParameters}` set A was marked with | `galvoParameters` (new scale and bulge, the rest as given), `size`, `bow`, `gain`, `edge_error_mm`, `converged` (these marks were already within 0.6 mm at the field edge) |
| `galvo_probe_pitch` (photo) | `camera`, `polarity`, `box`; for the second photo also `first` (the first answer's `marks`), `move` (mm the head moved) and `axis` (`"x"` / `"y"`) | first photo: `marks`; second: `scale` (fraction, + = the sheet's dots are further apart than designed), `scale_se`, `matched`, `turn_deg` |
| `galvo_probe_detect` (photo) | common keys; optional `band` (`[low, high]` sheet brightness wanted) and `min_share` (default 0.85) | `rings` (`[x, y, r, w]` bed mm), `dots_found`, `dots_in_view`, `halves` (near / far half of the frame: `expected`, `found`, `sheet`, `saturated`, `advice` = `ok` / `raise` / `lower` / `none` for the exposure) |
| `galvo_probe_solve` | `{baseline, tiles?}` plus either `{field, centre, photos, changes, dot_scale?}` (`photos`: the `rings` of every photo, `changes`: the six passes' parameter changes, `dot_scale`: the two `scale` figures) or `{record}` (a kept measurement) | `sets` (keyed `"50"`, `"80"`, …, `"full"`: `{field: {angle}, galvoParameters, predicted, tile, walk}`), `as_marked`, `record` (the solver's whole input, to keep on the machine), `default_tile`, `measured` |

`tiles` is `[{"tile": 50, "walk": 7.5}, {"tile": 80}, {"tile": null}]` (`null` = the whole field); left out, the field's usual sizes are solved (70: 50, 60, full; 90: 50, 80, 90, full; 110: 50, 100, 110, full; the 50 mm tile with a ±7.5 mm seam walk). `baseline` is `{field: {angle}, galvoParameters}` the sheet was marked with. Each set is solved so the two sides of that tile's seams land on each other, with the marks' own errors at weight 0.3; `predicted` gives the seam mismatch before and after and the marks' residual.

```
→ galvo_probe_detect 381236 {"camera": {...}, "park": [420, 200], "centre": [350, 250], "field": 90, "polarity": "bright"}
← {"status": "continue"}
→ <binary chunks totalling 381236 bytes>
← {"status": "ok", "rings": [[311.99, 212.03, 1.24, 0.38], ...], "dots_found": 283, "dots_in_view": 304, "halves": [{"half": "near", "expected": 200, "found": 192, "sheet": 13.0, "saturated": 0.0, "advice": "ok"}, ...]}
```

Tests: `tests/usage/test_galvo_probe.py` (synthetic sheets for the three lenses and both polarities, and the 2026-12-11 MOPA 90 run kept in `tests/usage/fixtures/galvo_probe/`); `tools/ws_smoke.py` covers the commands.

- **Beam Studio client**: `packages/core/src/web/helpers/api/open-cv.ts`, used by `helpers/device/galvoProbe/`.

### `save_galvo_capture <file_length> <json_meta>`

Keeps the client's side of a galvo calibration capture next to the frames the camera endpoint kept for it (`require_frame d<dpmm>` with `GHOST_DEBUG_IMG=1`, see camera.md: `<GHOST_DEBUG_IMG_DIR>/frames/<session>/`; without it there are no frames and the answer is `NO_DUMP`). Same two-phase upload as `solve_galvo_coupon`: `continue`, then the stitched image's bytes. Nothing is computed; it is for looking at a failed solve stage by stage. Implementation: `fluxghost/utils/camera/frame_dump.py` (`save_capture`).

Written into the most recent frame folder (`frame_dump.latest_folder()`):

- `stitched.png` — the uploaded bytes as they are;
- `capture.json` — `json_meta` pretty-printed. Beam Studio sends `{ center, originMm, pxPerMm, patchMm, grid, aimInsetMm, tiles: [{ frame, point, camera, shift, anchor, rect }], warnings }`;
- `NN-patch.png` — for every tile whose `frame` (1-based, the frame's number in the folder) and `rect` (`{sx, sy, sw, sh}` in that frame's remap pixels) are set, that rectangle cut from `NN-remap-*.jpg`: the pixels the client stitched. A tile with `rect: null` was left blank and gets no patch.

Replies `{"status": "ok", "folder": "<path>", "written": ["stitched.png", "capture.json", "01-patch.png", ...]}`; `{"status": "fail", "info": "NO_DUMP"}` when no frames were kept (dump disabled, or none asked for at an explicit dpmm on this fluxghost run); `{"status": "fail", "info": "WRITE_FAILED", "reason": ...}` when the folder could not be written.

### `solve_galvo_coupon <file_length> [<json_params>]`

Solves a HEXA G galvo field-lens calibration coupon: the galvo engraves a 9x9 node grid (plus discovery / validation / identity marks) on a dark sheet and the nozzle cuts 8 L marks around it as the ruler; Beam Studio captures the sheet with the head camera (`require_frame d20`, see camera.md), stitches a bed-coordinate image and sends it here. One-shot upload like `detect_blobs`. Implementation: `fluxghost/utils/camera/galvo_coupon.py` (`solve_galvo_coupon`), a port of the factory `correction.html` method; spec in beam-studio `docs/prd/hexa-ii-galvo/hexa-g-galvo-calibration.md` §7.2 (pattern), §7.8 (algorithm), §7.9 (outputs).

The image is decoded with PIL and converted to RGB (then BGR); PNG is expected (JPEG blurs the groove walls). Coordinates: image +x right, +y down; `expected_center_px` is where the galvo field centre C (= the nozzle position the L frame was cut around) lies in the image.

`json_params` (every key optional; defaults are the PRD §7.2 pattern):

| key | default | meaning |
|---|---|---|
| `px_per_mm` | 20 | nominal scale of the image; the real scale comes from the L frame |
| `pitch`, `grid` | 11, 9 | node spacing (mm) and nodes per side |
| `node_r`, `arm` | 1.25, [2.0, 4.5] | node ring radius and cross-arm extent (mm) |
| `discovery`, `validation` | 12 / 8 points | X-mark and validation-ring centres (command mm) |
| `identity`, `identity_r` | [-44, -51], 0.5 | identity ring centre and radius |
| `l_frame` | {"half": 70, "arm": 8} | L vertices on the square C +- half, arm length |
| `expected_center_px` | image centre | C in image px; may be off by several mm (the ruler is re-searched around its own origin) |
| `invert` | [true, true] | Beam Studio's `field.invertX/Y`; only the orientation prior when the identity ring is not found |
| `guided` | true | look for each L where the layout puts it, as two straight arms in a thin-line response (top-hat + black-hat, kernels 1 / 1.5 / 2 mm) that does not care whether the groove photographs bright or dark; only the middle of each arm (2–6.5 mm from the vertex) is used, clear of a corner that did not cut and of the burn blob at a stroke's end, and each L is refined once around the vertex it found. Runs before the threshold masks; `false` leaves only the masks, as on the factory's scans |
| `ruler_model` | "affine" | `affine` (px = A·mm + b: a stitched capture or a scan), `projective` (a homography: a hand-held photograph of the flat sheet), or `auto` (affine, then projective when its self-check fails). A projective ruler reports `px_per_mm_x/y` from its local affine at the origin |
| `locate` | false | find the coupon first: on a map of small-component centroids (specks and anything big, such as a scan's border, left out) a box filter a tenth of the image wide peaks on the coupon; the region at half that peak is its extent, the centroid of the marks in it the centre, its side (2 × 51.7 mm at scale 1) a first px/mm, swept 0.7–1.4× (then 15–100 % of the image if that fails) and from a ±20 mm grid of starting centres with the guided detection; `px_per_mm` and `expected_center_px` are then only a starting point. For a photograph of unknown scale. The result carries `located: {center_px, px_per_mm}` |
| `rotate` | "none" | `auto` tries the image as it is and turned by 90, 180 and 270 degrees (a sheet goes on a scanner any way up) and answers with the first way up whose identity ring lands where the layout puts it with the galvo axes within 45° of the frame's; the result's `rotated_deg` says which, and the annotated image is of that way up |
| `polarity` | "auto" | `dark` (a dark sheet with bright marks, the factory's), `light` (white paper with burnt marks: the image is inverted before anything looks at it), or `auto` (inverted when the median luminance is above 127). The result's `inverted` says what was done; the annotated image is of the inverted image when it was |
| `thresholds.galvo_green` | "auto" | galvo marks = green channel > this (on a grayscale image: luminance). `auto` puts it 40 % of the way from the image's median (the sheet) to its 99.9th percentile (the marks), at least 10 above the median; the factory's scans used 150. The result's `galvo_threshold` is the value used |
| `thresholds.l_frame` | [[200,"any"],[160,"red"],[120,"red"],[100,"any"],[60,"any"],[40,"any",2],[28,"any",2],[18,"any",2]] | tried in order: `[threshold, channel]` or `[threshold, channel, tophat_mm]`, channel `any` (luminance) / `red` / `green` / `blue`; channels other than `any` also exclude galvo-mask pixels (skipped on grayscale images). With `tophat_mm` the channel is first top-hat filtered with an ellipse of that diameter, so the threshold is a height above the local background rather than an absolute brightness: the head camera's stitched photograph has L grooves only 30–60 above a background that itself drifts by that much from tile to tile, and a burn smear wider than the kernel vanishes with the background. The first set whose ruler passes the self-check wins |
| `annotate` | false | also send a JPEG with the detections |

Algorithm (factory order; the "do not" items are measured failures on real scans): (1) masks — galvo marks by green channel, L frame by the threshold sequence restricted to a ring around C; (2) ruler — first guided (see `guided` above), then 6.5–11 mm connected components, two line fits per L and their intersection (groove geometric centre, not intensity centroid); an L whose corner did not cut, or that a burn blob at a stroke end split, is two arm-sized components (4.5–11 mm long, ≤ 3 mm thick) whose fitted lines are paired when they meet within 2.5 mm of one end of each and the far ends are 5–11.5 mm away; vertices binned into the 3x3 nominal grid, least squares `px = A*mm + b`, one-at-a-time rejection of the worst vertex until residuals <= 0.5 mm with at least 6 kept, self-check: max vertex span within 2% of 197.99 mm and RMS < 0.5 mm; (3) nodes — rings by radial distribution (not hole filling), lattice from pairwise vectors grouped by direction (not length), orientation from the identity ring (which corner is (-44,-44) and which axis is Y), a conic (ellipse) fit per node; (4) affine `p = L c + t`, `L = R U` (QR, R rotation, U upper triangular with positive diagonal), `scale_x = U11`, `scale_y = sqrt(U12^2 + U22^2)`, `skew = atan2(U12, U22)`; (5) the 8 validation rings predicted by affine only and by affine + bilinear interpolation of the node residuals; (6) field centre = galvo origin in the L-frame coordinate system. Node coordinates are mapped to mm with the full `A^-1` (not only the two per-axis px/mm), so a rotated or anisotropic stitch does not leak into skew; the frame's own rotation is reported as `rotation_deg`.

Result (all mm unless noted; a quantity that could not be measured is `null`):

```
→ solve_galvo_coupon 1523311 {"px_per_mm": 20, "expected_center_px": [1800, 1800], "invert": [true, true], "annotate": true}
← {"status": "continue"}
→ <binary chunks totalling 1523311 bytes>
← {"status": "ok",
   "ruler": {"px_per_mm_x": 19.98, "px_per_mm_y": 20.01, "vertices_used": 8, "vertices_found": 8,
             "rms_mm": 0.07, "span_mm": 197.9, "threshold": ["guided", 1.0], "model": "affine"},
   "located": null, "rotated_deg": 0, "inverted": false, "galvo_threshold": 128,
   "nodes_found": 81,
   "scale_x": 1.0203, "scale_y": 0.9798, "skew_deg": 0.31,
   "rotation_deg": 5.0, "mirrored": false,
   "affine_rms": 0.05, "affine_max": 0.12,
   "raw_rms": 0.82, "raw_max": 1.41,
   "validation_affine": {"rms": 0.04, "max": 0.07, "count": 8},
   "validation_bilinear": {"rms": 0.03, "max": 0.05, "count": 8},
   "field_center_mm": [3.2, -1.7],
   "orientation": {"source": "identity", "matches_invert": true, "identity_distance_mm": 0.03}}
← <binary frame: annotated JPEG>          (only with "annotate": true)
```

- `scale_x`, `scale_y`: actual mm / commanded mm (1.0 = correct); `skew_deg`: deviation of the axis angle from 90 deg.
- `affine_rms` / `affine_max`: `(p - Lc - t)` mapped back to galvo coordinates — the non-linear part. `raw_rms` / `raw_max`: `R^T (p - t) - c` — how far marks land from the commanded position, keeping scale and skew. The two are different quantities.
- `field_center_mm`: the galvo origin relative to C in the L-frame (nozzle) coordinate system, i.e. the measured "field centre relative to nozzle" (`toolhead_shift`).
- `rotation_deg`: galvo axes vs the L frame (extra, not in the factory output). `mirrored`: `det(L) < 0`; the Y axis is flipped before the decomposition so the scales stay positive.
- `orientation.source`: `identity` when the identity ring fixed the orientation, `invert` when the prior had to be used. `matches_invert` compares the two. Prior semantics (to be confirmed on the first real coupon): with `invert = [true, true]` (Beam Studio's CO2 default) command +X runs along image +x and +Y along image +y; a differing flag mirrors that axis.

Failure (no `ok`, no binary frame):

```
← {"status": "fail", "info": "RULER_INVALID", "reason": "200/any: only 4 L vertices found, need 6; ..."}
← {"status": "fail", "info": "GRID_INVALID", "reason": "only 3 ring candidates found"}
```

`RULER_INVALID` is the §7.8 self-check (fewer than 6 usable vertices, span or RMS out of range) for every threshold set; `GRID_INVALID` means no 9x9 lattice could be built or fewer than 6 nodes were measured. A failed ruler is "wrong", not "imprecise" — it is also the go/no-go for the camera capture path (PRD §7.6).

- **Tests**: `tests/usage/test_galvo_coupon.py` (synthetic coupon from `tests/usage/galvo_coupon_synth.py`, known affine recovered within 0.1 % / 0.02 deg; `RULER_INVALID` path) and `tools/ws_smoke.py` (`opencv.solve_galvo_coupon`).

## Errors

- Unknown command, or non-numeric `sharpness`/`radius`/`file_length`, or malformed `json_params` (`ValueError`) → `{"status": "Error", "message": "BAD_PARAM_TYPE"}` — capitalized `Error` (`fluxghost/api/misc.py:50-52`).
- Text frame during an active upload → `{"status": "fatal", "symbol": ["PROTOCOL_ERROR"], "error": "PROTOCOL_ERROR"}` (`fluxghost/api/misc.py:48`).
- Binary frame with no upload in progress → fatal `BAD_PROTOCOL`; more bytes than declared → fatal `BAD_LENGTH...` (`fluxghost/api/misc.py:17-27`, `86-89`).
- `sharpen` on an unknown key is not an error — it returns `{"status": "need_upload"}` as shown above.
- There is no try/except around image decoding or sharpening; a corrupt upload raises an uncaught exception in the handler instead of producing an error frame.

## Example Session

```
→ sharpen blob:file:///1234-abcd 3.5 2
← {"status": "need_upload"}
→ upload blob:file:///1234-abcd 152833
← {"status": "continue"}
→ <binary: 152833 bytes of PNG>
← {"status": "ok"}
→ sharpen blob:file:///1234-abcd 3.5 2
← <binary frame: sharpened PNG>
→ sharpen blob:file:///1234-abcd 5.0 4
← <binary frame: sharpened PNG>
```

## Notes

- Because the source image stays cached, the Sharpen dialog can re-run `sharpen` with different parameters cheaply after the first upload.
- `update_history` (`fluxghost/api/opencv.py:26-31`) keeps a most-recently-used deque capped at 5 entries, but only the deque is trimmed — evicted URLs are **not** deleted from `self.imgs`, so decoded images accumulate for the lifetime of the connection.
- `sharpness` and `radius` are not range-checked. `radius` values ≥ 0 yield valid odd kernel sizes; the client UI is responsible for sensible bounds.
- The binary response is a bare `send_binary` (`fluxghost/api/opencv.py:65`) — unlike `ApiBase.send_binary_buffer` there is no `{"status": "binary", ...}` preamble. The frontend simply resolves the first Blob it receives.
