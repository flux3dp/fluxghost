# OpenCV

`ws://127.0.0.1:8000/ws/opencv`

General OpenCV image service. The client uploads an image once (keyed by its URL), then can request unsharp-mask sharpening of that cached image; the sharpened result is returned as a PNG binary frame. It also provides one-shot circular-blob detection (`detect_blobs`) and ArUco tag detection (`detect_tags`) used by Beam Studio's Print and Cut alignment.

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

## Errors

- Unknown command, or non-numeric `sharpness`/`radius`/`file_length` (`ValueError`) → `{"status": "Error", "message": "BAD_PARAM_TYPE"}` — capitalized `Error` (`fluxghost/api/misc.py:50-52`).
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
