# Camera (live preview / monitoring)

`ws://127.0.0.1:<port>/ws/camera/<uuid>` or `ws://127.0.0.1:<port>/ws/camera/usb/<usb_addr>`

Streams JPEG frames from a connected machine's camera and accepts camera-control commands. For fisheye-camera models the backend can undistort and perspective-correct each frame before sending it to the client.

- **Handler**: [fluxghost/websocket/camera.py](../../fluxghost/websocket/camera.py) (`WebsocketCamera`) built from [fluxghost/api/camera.py](../../fluxghost/api/camera.py) (`camera_api_mixin`), which combines [fluxghost/api/fisheye_camera_mixin.py](../../fluxghost/api/fisheye_camera_mixin.py) and [fluxghost/api/control_base.py](../../fluxghost/api/control_base.py). Routes are registered in [fluxghost/http_websocket_route.py](../../fluxghost/http_websocket_route.py). - **Beam Studio client**: `packages/core/src/web/helpers/api/camera.ts` (class `Camera`).

## Connection

Two URL forms (see the route regexes in `http_websocket_route.py`):

- `/ws/camera/<uuid>` — `uuid` is a 32-hex-digit device UUID discovered over the network (`camera/(?P<uuid>[0-9a-fA-F]{32})`).
- `/ws/camera/usb/<usb_addr>` — `usb_addr` is a 1-3 digit USB (host-to-host) address (`camera/usb/(?P<usb_addr>[0-9]{1,3})`). Beam Studio picks this form when `device.source === 'h2h'`.

The **first text message must be the client's RSA key** (PEM). `control_base.py` loads it with `KeyObject.load_keyobj` and then tries to open the camera connection, emitting connection-stage messages:

```
← {"status": "connecting", "stage": "discover"}
← {"status": "connecting", "stage": "connecting"}
← {"status": "connected"}
```

For UUID targets the device must already be present in the discover cache, and `device.connect_camera(...)` is used (`get_robot_from_device` in `camera.py`, which also records `device.version` as `remote_version` and `device.model_id` as `remote_model`). For USB targets `FluxCamera.from_usb(...)` is used. On success the camera socket is added to the select loop (`CameraWrapper` in `camera.py`) and every frame the device pushes is forwarded to the websocket as a **binary JPEG** message.

Connection failures are sent as `status: "fatal"` and close the socket: `KEYOBJ_BAD_PARAMS` / `RSA_BAD_PARAMS` (bad key), `NOT_FOUND` (unknown UUID), `UNKNOWN_DEVICE` (unknown USB address), `PROTOCOL_ERROR` (USB open failed), `DISCONNECTED` (socket error), plus any robot error symbol (e.g. `REMOTE_IDENTIFY_ERROR`).

## Commands

All commands below are only handled when the device firmware version is greater than `1.0` (`remote_version > CRITICAL_VERSION` in `camera.py`); on older firmware every command is silently ignored and the endpoint is stream-only.

### `enable_streaming`

Calls `robot.enable_streaming()`. No JSON reply; frames then arrive continuously as binary messages.

### `require_frame` / `require_frame l` / `require_frame d<dpmm>`

Requests a single frame (`robot.require_frame()`). With the `l` argument, requests a low-resolution frame (`robot.require_frame(True)`) and flags the next incoming image as low resolution for fisheye processing. No JSON reply; the frame arrives as a binary message.

With `d<dpmm>` (a positive integer, e.g. `require_frame d20`) the next frame is a full-resolution frame whose fisheye/perspective remap is rendered at `dpmm` px/mm instead of the default `DPMM = 5` (`fluxghost/utils/camera/constants.py`): `handle_fisheye_image(..., dpmm=20)` forwards it to `apply_points(perspective_pixel_per_mm=...)` (params `v: 2/3/4`) or `apply_perspective_points_transform(dpmm=...)` (`v: 1`), so the output image is `dpmm / 5` times larger on each side. It applies to that one frame only; it adds no information beyond the camera's native resolution (HEXA G: 5–7 px/mm), it only stops the default remap from discarding it — used by Beam Studio's galvo calibration capture (`getPhotoFromMachine({ dpmm })`). A malformed argument (`d0`, `dx`) is ignored and behaves like a plain `require_frame`. As a development aid, with `GHOST_DEBUG_IMG=1` (the switch of fluxghost's other debug images, `fluxghost/debug`; off by default) every frame asked for this way is also **kept on disk** on the computer running fluxghost (`fluxghost/utils/camera/frame_dump.py`): `<GHOST_DEBUG_IMG_DIR>/frames/<YYYYmmdd-HHMMSS>/NN-raw.jpg` (`debug-imgs/frames/...` by default) (the device's bytes, EXIF tag and all) and `NN-remap-<dpmm>ppm.jpg` (what was sent back), one folder per camera connection named for its first such frame, numbered in arrival order. Plain previews are never kept. A write failure is logged and the frame is still sent. The opencv endpoint's `save_galvo_capture` (opencv.md) adds the client's side of the capture to the same folder. On non-fisheye models, or before `set_fisheye_matrix`, the raw frame is forwarded as usual. `preview_downsample` (the OOM fallback below) still applies; note that at 20 px/mm a full HEXA frame is ~16x the pixels of the preview remap.

### `get_camera_count`

Sends the text command `camera_number` to the device and forwards the reply:

```
← {"status": "ok", "success": true, "data": "<raw device reply>"}
```

Beam Studio parses the count from the last `:`-separated token of `data`.

### `set_camera <idx>`

Sends `camera_change:<idx>` to the device. Reply has the same `{"status": "ok", "success": ..., "data": ...}` shape. (Matched with `cmd.startswith('set_camera')`.)

### `send_text <text>`

Raw text passthrough to the device (`robot.send_text`). Same reply shape as above. Beam Studio uses it for `get_exposure`, `set_exposure:<value>`, `get_exposure_auto`, `set_exposure_auto:<value>` and `get_camera_mode`.

### Fisheye parameter commands

Handled by `FisheyeCameraMixin.on_command` (reached via `super().on_command(...)`); unknown commands fall through it silently. All reply `{"status": "ok"}` on success or `{"status": "error", "error": ["Invalid version"]}` on version mismatch.

- `set_fisheye_matrix <json>` — camera calibration parameters. The `v` field selects the format:
  - `v` absent / `1` *(deprecated)*: `{k, d, points}` — per-height perspective points.
  - `v: 2`: `{v, k, d, refHeight, rvec_polyfit, tvec_polyfit, is_fisheye?}` — immediately computes perspective points for height 0 (equivalent to `set_fisheye_height 0`).
  - `v: 3`: `{v, k, d, rvec, tvec, is_fisheye?}` — requires a later `set_fisheye_grid` before frames can be transformed.
  - `v: 4`: `{v, k, d, rvec_polyfits, tvec_polyfits, grids, is_fisheye?, total_width?, total_height?}` — 9-region polyfits; immediately computes points for height 0.
  - Any other `v` → `{"status": "error", "error": ["Invalid version"]}`.
  - Optional on `v: 2/3/4`: `offset: [x, y]` — manual bed-plane correction in mm (right/down positive, Beam Studio "Manual Configuration"). It is added to every grid object point **before** projection, so the warped image shifts by exactly that much on the bed while the output size and origin stay the same. Absent = `[0, 0]`.
  - Optional on `v: 4` only: `region_offsets: {topLeft, top, topRight, left, center, right, bottomLeft, bottom, bottomRight: [x, y]}` — per-region override of `offset`, keyed like `rvec_polyfits`. The region is chosen from the unshifted point; regions missing from the map fall back to `offset`.
  - `region_offsets.blend: true|false` (absent = `true`) — sample the table as a plateau-and-ramp surface: the exact cell value over the middle two thirds of each region, a linear ramp across a band one third of a region wide centred on each border (`REGION_OFFSET_BLEND_BAND` in `perspective.py`), bilinear in x and y. A border therefore gets the midpoint of its two neighbours, and a uniform table is unaffected. `false` steps at the border. Extrinsics always come from the step region.
- `set_fisheye_height <h>` — recomputes perspective points for object height `h` (mm). Only valid for `v: 2` and `v: 4` params; otherwise replies `Invalid version` error. For `v: 2`, leveling data (if set) is subtracted per 3×3 region and the work area comes from `HW_PROFILE[model]` (fallback `430×320`).
- `set_fisheye_grid <json>` — `{"x": [start, end, step], "y": [start, end, step]}` (see `PerspectiveGrid` in Beam Studio's `FisheyePreview.d.ts`). Only valid for `v: 3` params. The `v: 3` `offset` is applied here.
- `set_leveling_data <json>` — 3×3 leveling offsets keyed `A`–`I`.
- `set_crop_param <json>` *(deprecated v1)* — `{width, height, cx, cy, top?, left?}`.
- `set_3d_rotation <json>` *(deprecated v1)* — `{rx, ry, rz, h, tx, ty}` (radians / mm). Also handled directly in `camera.py::on_command`.

### `set_pose_check <json>`

Camera pose check for Beam Studio's auto full-area preview on fbb2 / fhx2rf (spec: beam-studio `docs/prd/auto-full-area-preview-pose-check.md`). The wide-angle camera sits in the lid and the v4 calibration was shot with the lid at its open stop, so a frame is only usable at that pose; the check tells the client, per frame, whether the lid was there.

- `{"enabled": true, "tolerance_deg": 1.5}` — enables it. Needs `v: 4` parameters with their height already evaluated (`set_fisheye_matrix` does that for height 0), otherwise `{"status": "error", "error": ["No fisheye params"]}`. `tolerance_deg` is optional (default 1.5). Reply `{"status": "ok"}`.
- `{"enabled": false}` — disables it. Reply `{"status": "ok"}`.

While enabled, every frame is preceded by one text message:

```
← {"status": "frame", "pose": {"ok": true, "left": 1.9, "right": -2.1, "expected_left": 2.0, "expected_right": -2.0}}
← <binary JPEG>
```

`expected_*` come from the bed's side edges (x = 0 and x = bed width from `grids`) projected through the `left` / `right` region extrinsics (`fluxghost/utils/camera/pose_check.py` `expected_rims`): the angle of the projected line over the rows of the chosen rim segment, or of the whole line when no rim is found. `left` / `right` are the angles of the chassis rims measured on the raw frame before the remap (`measure_rims`: Canny + probabilistic Hough at 1280 px, longest segment near the expected curve), `null` when no rim is found there. Degrees from vertical, positive when the lower end is to the right of the upper end, rounded to 0.1. `ok` is true when both rims are found within `tolerance_deg` of their expected angle. With fisheye parameters (`is_fisheye`, fbb2) the bare bed's edge has no contrast, so the check scores the LED highlight on the chassis edge instead (`measure_ridges`): `left` / `right` are the mean highlight strength along each side's projected chassis-edge curve, `expected_*` the threshold (`RIDGE_MIN`, 30), `ok` true when either side reaches it, and `tolerance_deg` is unused. The expected lines are computed from the current parameters for every frame, so a later `set_fisheye_matrix` or `set_fisheye_height` is picked up at once; if the parameters no longer carry v4 extrinsics the message reports `ok: false` with every angle `null`. If the measurement raises, the check disables itself for the connection (logged once) and frames keep flowing without the message. Sessions that never send `set_pose_check` see no new message.

## Binary frames

Every camera frame is sent to the client as one **binary websocket message containing a JPEG**. For the fisheye models `fad1`, `ado1`, `fbb2`, `fbm2`, `fhx2rf`, `fhx2galvo` (list in `camera.py`), if `set_fisheye_matrix` has been called, the frame is decoded, undistorted/perspective-transformed by `FisheyeCameraMixin.handle_fisheye_image` and re-encoded to JPEG first; otherwise the device's bytes are forwarded untouched. The frame is decoded with `open_frame` (`utils/camera/general.py`), which applies the JPEG's EXIF Orientation before any pixel work: the HEXA II galvo head's camera is mounted upside down and the device tags every frame with Orientation=3 instead of rotating it, so without this the undistort would run on a 180-rotated frame while the browser shows it upright. If decoding the fisheye frame fails, the raw bytes are forwarded as-is. If the undistort/transform itself raises a `cv2.error` (seen as OOM on low-memory devices), the frame is retried at increasing downsample (2, then 4 — sticky for the rest of the connection); only if downsample 4 also fails is the frame dropped and logged.

## Errors

- Connection-phase failures: `{"status": "fatal", "symbol": [...], "error": "<SYMBOL>"}` followed by socket close (see Connection above).
- `{"status": "error", "error": ["Invalid version"]}` — fisheye command with missing/incompatible `fisheye_param` version.
- On camera feed `RuntimeError` the websocket is closed by the server (`CameraWrapper.on_read`).
- Idle timeout: the base websocket closes the connection after 600 s without traffic (`WebSocketBase.TIMEOUT`).

## Example Session

```
→ -----BEGIN RSA PRIVATE KEY-----\n...          (rsaKey() from Beam Studio)
← {"status": "connecting", "stage": "discover"}
← {"status": "connecting", "stage": "connecting"}
← {"status": "connected"}
→ set_fisheye_matrix {"v": 2, "k": [[...]], "d": [[...]], "refHeight": 0, "rvec_polyfit": [...], "tvec_polyfit": [...]}
← {"status": "ok"}
→ set_fisheye_height 3.000
← {"status": "ok"}
→ require_frame l
← <binary JPEG frame>
→ get_camera_count
← {"status": "ok", "success": true, "data": "camera_number:2"}
→ enable_streaming
← <binary JPEG frame>
← <binary JPEG frame>
...
```

## Notes

- **Version gate**: `CRITICAL_VERSION = StrictVersion('1.0')` — every command requires `device.version > 1.0`. There is no error reply for older firmware; commands are dropped.
- **EXIF orientation**: raw frames forwarded untouched keep their Orientation tag and the browser applies it; processed frames are re-encoded upright and carry no tag. Every endpoint that touches camera pixels (`camera`, `camera-calibration`, `camera-transform`, `opencv`) decodes through the same `open_frame`, so a `k`/`d`/`rvec`/`tvec` set produced by the calibration endpoint is valid for the preview. `tests/usage/test_camera_orientation.py` guards this.
- **Fisheye model list vs. params**: fisheye processing needs both a model in `fisheye_models` *and* a prior `set_fisheye_matrix`; other models always get raw frames even if params were sent.
- **Low resolution frames**: `require_frame l` sets `is_next_image_low_resolution`, which makes `handle_fisheye_image` upscale-aware (pads via `pad_low_resolution_image` and divides the camera matrix by the computed downsample factor, `fisheye_camera_mixin.py`).
- **Frontend quirks** (`camera.ts`): Beam Studio retries `require_frame` up to 20 times at 500 ms intervals when a received blob is not a decodable image, and shows a "camera cable" alert after 10 retries. On non-Ador legacy models (`fbb1b`, `fbm1`, `fhexa1`, ...) it flips/crops the image client-side, and determines flipping by opening a *separate* `/ws/control/<uuid>` socket to run `config get camera_offset`.
- The docstring at the top of `websocket/camera.py` mentions `/ws/control/...`; it is a stale copy-paste — the real route is `/ws/camera/...`.
