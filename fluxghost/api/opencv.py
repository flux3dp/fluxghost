import collections
import contextlib
import json
import logging

import cv2
import numpy as np

from fluxghost.utils.camera import frame_dump
from fluxghost.utils.camera.auto_pnp import find_tags
from fluxghost.utils.camera.corner_detection.find_corners import find_blob_centers
from fluxghost.utils.camera.galvo_coupon import SolveError, solve_galvo_coupon
from fluxghost.utils.camera.galvo_probe import ProbeError
from fluxghost.utils.camera.galvo_probe import api as galvo_probe
from fluxghost.utils.camera.general import open_frame

from .misc import BinaryHelperMixin, BinaryUploadHelper, OnTextMessageMixin

logger = logging.getLogger('API.OPEN_CV')


def opencv_mixin(cls):
    class OpenCVApi(OnTextMessageMixin, BinaryHelperMixin, cls):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            self.cmd_mapping = {
                'upload': [self.cmd_upload_image],
                'sharpen': [self.cmd_sharpen],
                'detect_blobs': [self.cmd_detect_blobs],
                'detect_tags': [self.cmd_detect_tags],
                'image_contour': [self.cmd_image_contour],
                'solve_galvo_coupon': [self.cmd_solve_galvo_coupon],
                'save_galvo_capture': [self.cmd_save_galvo_capture],
                'galvo_probe_layout': [self.cmd_galvo_probe_json, galvo_probe.get_layout],
                'galvo_probe_coarse': [self.cmd_galvo_probe_photo, galvo_probe.coarse_photo],
                'galvo_probe_coarse_solve': [self.cmd_galvo_probe_json, galvo_probe.coarse_solve],
                'galvo_probe_pitch': [self.cmd_galvo_probe_photo, galvo_probe.pitch_photo],
                'galvo_probe_detect': [self.cmd_galvo_probe_photo, galvo_probe.detect],
                'galvo_probe_solve': [self.cmd_galvo_probe_json, galvo_probe.probe_solve],
            }
            self.imgs = {}
            self.imgs_history = collections.deque([])

        def update_history(self, img_url):
            with contextlib.suppress(ValueError):
                self.imgs_history.remove(img_url)
            self.imgs_history.appendleft(img_url)
            if len(self.imgs_history) > 5:
                self.imgs_history.pop()

        def cmd_upload_image(self, params):
            params = params.split(' ')
            img_url = params[0]
            file_length = int(params[1])

            def upload_callback(buf):
                img = open_frame(buf)
                open_cv_img = np.array(img)
                open_cv_img = cv2.cvtColor(open_cv_img, cv2.COLOR_RGBA2BGRA)
                self.imgs[img_url] = open_cv_img
                self.update_history(img_url)
                self.send_ok()

            helper = BinaryUploadHelper(int(file_length), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_detect_blobs(self, params):
            # detect_blobs <file_length> [<json_params>]
            # json_params: optional kwargs for find_blob_centers,
            # e.g. {"min_area": 100, "max_area": 1000, "min_circularity": 0.7}
            params = params.split(' ', 1)
            file_length = int(params[0])
            options = json.loads(params[1]) if len(params) > 1 and params[1].strip() else {}
            allowed_keys = (
                'min_threshold',
                'max_threshold',
                'min_area',
                'max_area',
                'min_circularity',
                'max_circularity',
                'min_convexity',
                'max_convexity',
            )
            kwargs = {key: options[key] for key in allowed_keys if key in options}

            def upload_callback(buf):
                img = open_frame(buf).convert('RGB')
                open_cv_img = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
                logger.info('Detecting blobs with params: {}'.format(kwargs))
                centers = find_blob_centers(open_cv_img, **kwargs)
                logger.info('Detected {} blobs'.format(len(centers)))
                self.send_ok(points=[[float(x), float(y)] for x, y in centers])

            helper = BinaryUploadHelper(int(file_length), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_detect_tags(self, params):
            # detect_tags <file_length> [<json_params>]
            # json_params: {"tag_size": 120}, the width of a tag in image px when known
            # Printed (dark on bright) ArUco tags, corners in the image's own px
            params = params.split(' ', 1)
            file_length = int(params[0])
            options = json.loads(params[1]) if len(params) > 1 and params[1].strip() else {}
            tag_size = options.get('tag_size')

            def upload_callback(buf):
                img = open_frame(buf).convert('RGB')
                ids, corners, rejected = find_tags(cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR), tag_size=tag_size)
                logger.info('Detected tags {} ({} rejected)'.format(ids, rejected))
                self.send_ok(tags=[{'id': i, 'corners': c.tolist()} for i, c in zip(ids, corners)])

            helper = BinaryUploadHelper(file_length, upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_image_contour(self, params):
            # image_contour <file_length> [<json_params>]
            # json_params: {"threshold": 242, "epsilon": 1.0, "min_area": 100}
            # Detects the outer silhouette of the image content (alpha channel when
            # present, otherwise dark-on-light with luminance < threshold) and returns
            # the outer contours in image pixel coordinates. Offsetting/smoothing the
            # outline is done client-side (Beam Studio runs a ClipperOffset on it).
            params = params.split(' ', 1)
            file_length = int(params[0])
            options = json.loads(params[1]) if len(params) > 1 and params[1].strip() else {}
            threshold = int(options.get('threshold', 242))  # ~95% of 255
            epsilon = float(options.get('epsilon', 1.0))
            min_area = float(options.get('min_area', 100))

            def upload_callback(buf):
                img = open_frame(buf).convert('RGBA')
                arr = np.array(img)
                alpha = arr[:, :, 3]
                # use alpha only if it actually carves out background (some alpha == 0);
                # a stray translucent edge row (resize/export artifact) must not switch
                # modes. Any non-zero alpha counts so anti-aliased thin strokes survive.
                if (alpha == 0).any():
                    mask = (alpha > 0).astype(np.uint8) * 255
                else:
                    gray = cv2.cvtColor(arr, cv2.COLOR_RGBA2GRAY)
                    mask = (gray < threshold).astype(np.uint8) * 255
                # pad so content touching the image border still closes its contour
                pad = 1
                mask = cv2.copyMakeBorder(mask, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0)
                contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                result = []
                for contour in contours:
                    # contourArea traces pixel centres, so a 1px line is 0 px². Count the
                    # filled pixels instead (Pick's theorem: A + B/2 + 1) so thin strokes,
                    # e.g. a hairline along the image edge, survive min_area.
                    if cv2.contourArea(contour) + cv2.arcLength(contour, True) / 2 + 1 < min_area:
                        continue
                    approx = cv2.approxPolyDP(contour, epsilon, True)
                    result.append([[float(point[0][0] - pad), float(point[0][1] - pad)] for point in approx])
                logger.info('Detected {} contours'.format(len(result)))
                self.send_ok(contours=result)

            helper = BinaryUploadHelper(int(file_length), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_solve_galvo_coupon(self, params):
            # solve_galvo_coupon <file_length> [<json_params>]
            # Solves a HEXA G galvo calibration coupon (9x9 node grid + nozzle L frame)
            # captured in bed mm: ruler from the L frame, node centres, affine QR ->
            # scale_x / scale_y / skew, validation errors, field centre. json_params and
            # the result keys are documented in docs/api/opencv.md. One-shot like
            # detect_blobs; with "annotate": true a JPEG of the detections follows the JSON.
            params = params.split(' ', 1)
            file_length = int(params[0])
            options = json.loads(params[1]) if len(params) > 1 and params[1].strip() else {}

            def upload_callback(buf):
                img = open_frame(buf).convert('RGB')
                open_cv_img = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
                logger.info('Solving galvo coupon %dx%d with params: %s', img.width, img.height, options)
                try:
                    result, annotated = solve_galvo_coupon(open_cv_img, options)
                except SolveError as e:
                    logger.warning('Galvo coupon solve failed: %s: %s', e.info, e.reason)
                    self.send_json(status='fail', info=e.info, reason=e.reason)
                    return
                logger.info(
                    'Galvo coupon solved: nodes=%d scale=(%.5f, %.5f) skew=%.4f',
                    result['nodes_found'],
                    result['scale_x'],
                    result['scale_y'],
                    result['skew_deg'],
                )
                self.send_ok(**result)
                if annotated is not None:
                    _, array_buffer = cv2.imencode('.jpg', annotated)
                    self.send_binary(array_buffer.tobytes())

            helper = BinaryUploadHelper(int(file_length), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_save_galvo_capture(self, params):
            # save_galvo_capture <file_length> <json_meta>
            # Keeps the client's side of a galvo calibration capture (the stitched
            # image, capture.json, and the patch cut from each saved frame) in the
            # folder the camera endpoint wrote the capture's frames to; see
            # utils/camera/frame_dump.py. Nothing is computed from it.
            params = params.split(' ', 1)
            file_length = int(params[0])
            meta = json.loads(params[1]) if len(params) > 1 and params[1].strip() else {}

            def upload_callback(buf):
                folder = frame_dump.latest_folder()
                if not folder or not frame_dump.is_enabled():
                    self.send_json(status='fail', info='NO_DUMP', reason='no frames were kept to put the capture with')
                    return
                try:
                    written = frame_dump.save_capture(folder, buf, meta)
                except Exception as e:
                    logger.exception('could not save the galvo capture')
                    self.send_json(status='fail', info='WRITE_FAILED', reason=str(e))
                    return
                self.send_ok(folder=folder, written=written)

            helper = BinaryUploadHelper(int(file_length), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def _galvo_probe_run(self, handler, *args):
            # HEXA G probe calibration (utils/camera/galvo_probe, docs/api/opencv.md). A stage that
            # cannot give a result answers fail with a code Beam Studio has a message for.
            try:
                result = handler(*args)
            except ProbeError as e:
                logger.warning('galvo probe %s failed: %s: %s', handler.__name__, e.info, e.reason)
                self.send_json(status='fail', info=e.info, reason=e.reason)
                return
            except (KeyError, ValueError, TypeError) as e:
                logger.exception('galvo probe %s: bad parameters', handler.__name__)
                self.send_json(status='fail', info='BAD_PARAMS', reason='%s: %s' % (type(e).__name__, e))
                return
            self.send_ok(**result)

        def cmd_galvo_probe_json(self, params, handler):
            # <command> <json_params>
            try:
                options = json.loads(params)
            except ValueError as e:
                self.send_json(status='fail', info='BAD_PARAMS', reason=str(e))
                return
            self._galvo_probe_run(handler, options)

        def cmd_galvo_probe_photo(self, params, handler):
            # <command> <file_length> <json_params>: continue, then the raw head-camera frame
            params = params.split(' ', 1)
            file_length = int(params[0])
            try:
                options = json.loads(params[1])
            except (IndexError, ValueError) as e:
                self.send_json(status='fail', info='BAD_PARAMS', reason=str(e))
                return

            def upload_callback(buf):
                self._galvo_probe_run(handler, buf, options)

            helper = BinaryUploadHelper(file_length, upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_sharpen(self, params):
            params = params.split(' ')
            img_url = params[0]
            sharpness = float(params[1])
            radius = int(params[2])
            if img_url not in self.imgs:
                return self.send_json(status='need_upload')
            open_cv_image = self.imgs[img_url]
            ksize = 2 * radius + 1
            logger.info('Sharpening img: {} with sharpness {}, radius {}'.format(img_url, sharpness, radius))
            gaussian_blur = cv2.GaussianBlur(open_cv_image, (ksize, ksize), 0)
            unsharp_img = cv2.addWeighted(open_cv_image, 1 + sharpness, gaussian_blur, -sharpness, 0)
            logger.info('Sharpen completed')
            _, array_buffer = cv2.imencode('.png', unsharp_img)
            img_bytes = array_buffer.tobytes()
            self.send_binary(img_bytes)

    return OpenCVApi
