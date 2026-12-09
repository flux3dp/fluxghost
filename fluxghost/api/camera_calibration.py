import json
import logging
from math import cos, radians, sin
from time import time

import cv2
import numpy as np

from fluxghost.debug import WRITE_DEBUG_IMG, debug_imwrite
from fluxghost.utils.camera.auto_pnp import WEAK_MIN_AREA, detect_marks, detect_tags, match_marks
from fluxghost.utils.camera.calibration import (
    calibrate_camera,
    calibrate_fisheye_camera,
    distort_points,
    find_chessboard,
    get_remap_img,
    project_points,
    remap_corners,
)
from fluxghost.utils.camera.charuco.detect import get_calibration_data_from_charuco
from fluxghost.utils.camera.constants import B_PAD, CHESSBOARD, L_PAD, R_PAD, T_PAD
from fluxghost.utils.camera.corner_detection import apply_points
from fluxghost.utils.camera.corner_detection.find_corners import find_blob_centers
from fluxghost.utils.camera.corner_detection.match_points import match_projected_points
from fluxghost.utils.camera.general import open_frame, pad_image
from fluxghost.utils.camera.perspective import calculate_regional_perspective_points, generate_grid_objects
from fluxghost.utils.camera.solve_pnp import solve_pnp

from .misc import BinaryHelperMixin, BinaryUploadHelper, OnTextMessageMixin

logger = logging.getLogger('API.CAMERA_CALIBRATION')


def camera_calibration_api_mixin(cls):
    class CameraCalibrationApi(OnTextMessageMixin, BinaryHelperMixin, cls):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            # TODO: add all in one fisheye calibration
            self.cmd_mapping = {
                'upload': [self.cmd_upload_image],
                'calibrate_camera': [self.cmd_calibrate_camera],
                # Deprecated, use calibrate_camera instead
                'calibrate_fisheye': [self.cmd_calibrate_fisheye],
                'detect_charuco': [self.cmd_detect_charuco],
                'start_fisheye_calibration': [self.cmd_start_fisheye_calibration],
                'add_fisheye_calibration_image': [self.cmd_add_fisheye_calibration_image],
                'do_fisheye_calibration': [self.cmd_do_fisheye_calibration],
                'calibrate_chessboard': [self.cmd_calibrate_chessboard],
                'solve_pnp_find_corners': [self.cmd_solve_pnp_find_corners],
                'solve_pnp_calculate': [self.cmd_solve_pnp_calculate],
                'auto_pnp_detect': [self.cmd_auto_pnp_detect],
                'auto_pnp_match': [self.cmd_auto_pnp_match],
                'auto_pnp_tags': [self.cmd_auto_pnp_tags],
                'check_pnp': [self.cmd_check_pnp],
                'update_data': [self.cmd_update_data],
                'extrinsic_regression': [self.cmd_extrinsic_regression],
                'interrupt': [self.cmd_interrupt],
                'remap_image': [self.cmd_remap_image],
            }
            self.init_fisheye_params()
            self.init_calibration_params()

        def init_fisheye_params(self):
            self.fisheye_calibrate_heights = []
            self.fisheye_calibrate_imgs = []
            self.k = None
            self.d = None
            self.interrupted = False

        def init_calibration_params(self):
            self.calibration_params = {}

        def cmd_interrupt(self, message):
            self.interrupted = True
            self.send_ok()

        def check_interrupted(self):
            return self.interrupted

        def on_progress(self, progress):
            self.timer = time()
            self.send_json(status='progress', progress=progress)

        def cmd_upload_image(self, message):
            message = message.split(' ')

            def upload_callback(buf):
                img = open_frame(buf)
                img_cv = np.array(img)
                result = calc_picture_shape(img_cv)
                if result is None:
                    self.send_json(status='none')
                elif result == 'Fail':
                    self.send_json(status='fail')
                else:
                    self.send_ok(
                        x=result['x'],
                        y=result['y'],
                        angle=result['angle'],
                        width=result['width'],
                        height=result['height'],
                    )

            file_length = int(message[0])
            helper = BinaryUploadHelper(int(file_length), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_start_fisheye_calibration(self, message):
            self.init_fisheye_params()
            self.send_ok()

        def cmd_update_data(self, message):
            data = json.loads(message)
            for key in ['k', 'd', 'rvec', 'tvec', 'rvec_polyfit', 'tvec_polyfit', 'levelingData']:
                if key in data:
                    self.calibration_params[key] = np.array(data[key])
            if data.get('is_fisheye') is not None:
                self.calibration_params['is_fisheye'] = data['is_fisheye']
            self.send_ok()

        def cmd_add_fisheye_calibration_image(self, message):
            message = message.split(' ')

            def upload_callback(buf):
                img = open_frame(buf)
                img_cv = np.array(img)
                img_cv = cv2.cvtColor(img_cv, cv2.COLOR_RGBA2BGR)
                img_z = float(message[1])
                self.fisheye_calibrate_heights.append(img_z)
                self.fisheye_calibrate_imgs.append(img_cv)
                self.send_ok()

            file_length = int(message[0])
            helper = BinaryUploadHelper(int(file_length), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_do_fisheye_calibration(self, message):
            try:
                ret, k, d, rvecs, tvecs, heights = calibrate_fisheye_camera(
                    self.fisheye_calibrate_imgs, self.fisheye_calibrate_heights, CHESSBOARD, self.on_progress
                )
                if self.check_interrupted():
                    return
                self.k = k
                self.d = d
                rvecs = np.array(rvecs)
                tvecs = np.array(tvecs)
                # difference between chessboard origin and laser origin
                tvecs = tvecs + np.array(([35], [55], [0]))
                rvec_polyfit = np.polyfit(heights, rvecs.reshape(-1, 3), 1)
                tvec_polyfit = np.polyfit(heights, tvecs.reshape(-1, 3), 1)
                rvec_0 = np.dot([0, 1], rvec_polyfit)
                tvec_0 = np.dot([0, 1], tvec_polyfit)
                self.send_ok(
                    ret=ret,
                    k=k.tolist(),
                    d=d.tolist(),
                    rvec=rvec_0.tolist(),
                    tvec=tvec_0.tolist(),
                    rvec_polyfit=rvec_polyfit.tolist(),
                    tvec_polyfit=tvec_polyfit.tolist(),
                )

            except Exception as e:
                if self.check_interrupted():
                    return
                self.send_json(status='fail', reason=str(e))
                raise (e)

        def cmd_calibrate_chessboard(self, message):
            message = message.split(' ')
            file_length = int(message[0])
            height = float(message[1])
            chess_w = int(message[2])
            chess_h = int(message[3])

            def upload_callback(buf):
                img = open_frame(buf)
                img_cv = np.array(img)
                img_cv = cv2.cvtColor(img_cv, cv2.COLOR_RGBA2BGR)
                try:
                    calibrate_ret, k, d, rvecs, tvecs, _ = calibrate_fisheye_camera(
                        [img_cv], [height], (chess_w, chess_h), self.on_progress
                    )
                    rvecs = np.array(rvecs)
                    tvecs = np.array(tvecs)
                    remap = pad_image(img_cv)
                    remap = get_remap_img(remap, k, d)
                    objp = np.zeros((chess_w * chess_h, 1, 3), np.float64)
                    objp[:, :, :2] = np.mgrid[0:chess_w, 0:chess_h].T.reshape(-1, 1, 2) * 10
                    objp[:, :, 2] = -height
                    _, ret, corners = find_chessboard(
                        remap, (chess_w, chess_h), 2, do_subpix=True, try_denoise=False, k=k, d=d
                    )
                    projected = project_points(objp, rvecs[0], tvecs[0], k, d)
                    projected = remap_corners(projected, k, d).reshape(chess_h, chess_w, 2)
                    corners = np.array(corners).reshape(chess_h, chess_w, 2) if ret else None
                    for i in range(chess_h):
                        for j in range(chess_w):
                            if corners is not None:
                                p = tuple(corners[i][j].astype(int))
                                cv2.circle(remap, p, 0, (0, 0, 255), -1)
                                cv2.circle(remap, p, 3, (0, 0, 255), 1)
                                if i > 0:
                                    cv2.line(remap, p, tuple(corners[i - 1][j].astype(int)), (0, 0, 255))
                                if j > 0:
                                    cv2.line(remap, p, tuple(corners[i][j - 1].astype(int)), (0, 0, 255))
                            p = tuple(projected[i][j].astype(int))
                            cv2.circle(remap, p, 0, (255, 0, 0), -1)
                            cv2.circle(remap, p, 3, (255, 0, 0), 1)
                            if i > 0:
                                cv2.line(remap, p, tuple(projected[i - 1][j].astype(int)), (255, 0, 0))
                            if j > 0:
                                cv2.line(remap, p, tuple(projected[i][j - 1].astype(int)), (255, 0, 0))
                    remap = apply_points(
                        remap,
                        projected,
                        [i * 10 for i in range(chess_w)],
                        [i * 10 for i in range(chess_h)],
                        padding=150,
                    )

                    # difference between chessboard origin and laser origin
                    tvecs = tvecs + np.array(([35], [55], [0]))
                    self.calibration_params['k'] = k
                    self.calibration_params['d'] = d
                    self.calibration_params['rvec'] = rvecs[0]
                    self.calibration_params['tvec'] = tvecs[0]
                    _, array_buffer = cv2.imencode('.jpg', remap)
                    img_bytes = array_buffer.tobytes()
                    self.send_binary(img_bytes)
                    self.send_ok(
                        ret=calibrate_ret, k=k.tolist(), d=d.tolist(), rvec=rvecs[0].tolist(), tvec=tvecs[0].tolist()
                    )
                except Exception as e:
                    if self.check_interrupted():
                        return
                    self.send_json(status='fail', reason=str(e))
                    logger.exception('calibrate chessboard failed')

            helper = BinaryUploadHelper(int(file_length), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_remap_image(self, message):
            message = message.split(' ')
            args = json.loads(message[0])
            size = args['size']
            params = args.get('params', {})

            k = params.get('k', self.calibration_params.get('k'))
            d = params.get('d', self.calibration_params.get('d'))
            is_fisheye = params.get('is_fisheye', self.calibration_params.get('is_fisheye', True))

            if k is None or d is None:
                self.send_json(status='fail', info='NO_DATA', reason='No calibration data found')
                return
            k, d = np.array(k), np.array(d)

            def upload_callback(buf):
                img = open_frame(buf)
                img_cv = np.array(img)
                img_cv = cv2.cvtColor(img_cv, cv2.COLOR_RGBA2BGR)
                if is_fisheye:
                    img_cv = pad_image(img_cv, (0, 0, 0))
                img_cv = get_remap_img(img_cv, k, d, is_fisheye=is_fisheye)
                _, array_buffer = cv2.imencode('.jpg', img_cv)
                img_bytes = array_buffer.tobytes()
                self.send_binary(img_bytes)

            helper = BinaryUploadHelper(int(size), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        # solve pnp step 1: given img and dh, find corners, return corners for user to check
        def cmd_solve_pnp_find_corners(self, message):
            if self.calibration_params.get('k') is None:
                self.send_json(status='fail', info='NO_DATA', reason='No calibration data found')
                return
            k = self.calibration_params['k']
            d = self.calibration_params['d']
            rvec = self.calibration_params['rvec']
            tvec = self.calibration_params['tvec']
            is_fisheye = self.calibration_params.get('is_fisheye', True)
            message = message.split(' ')
            ref_points = json.loads(message[0])
            dh = round(float(message[1]), 2)
            ref_points = np.array([(x, y, -dh) for x, y in ref_points]).reshape(-1, 1, 3)
            file_length = int(message[2])
            interest_area = message[3] if len(message) > 3 else None
            if interest_area:
                interest_area = json.loads(interest_area)

            def upload_callback(buf):
                img = open_frame(buf)
                img_cv = np.array(img)
                img_cv = cv2.cvtColor(img_cv, cv2.COLOR_RGBA2BGR)
                if is_fisheye:
                    img_cv = pad_image(img_cv, (0, 0, 0))
                img_cv = get_remap_img(img_cv, k, d, is_fisheye=is_fisheye)
                debug_imwrite('solve-pnp-input.png', img_cv)
                if interest_area:
                    x, y = interest_area['x'], interest_area['y']
                    width, height = interest_area['width'], interest_area['height']
                    interested_img = img_cv[y : y + height, x : x + width]
                    corners = find_blob_centers(interested_img)
                    if len(corners) > 0:
                        corners = corners + np.array([x, y])
                else:
                    corners = find_blob_centers(img_cv)
                projected_points = project_points(ref_points, rvec, tvec, k, d, is_fisheye=is_fisheye)
                projected_points = remap_corners(projected_points, k, d, is_fisheye=is_fisheye).reshape(-1, 2)

                if WRITE_DEBUG_IMG:
                    img_copy = img_cv.copy()
                    if interest_area:
                        cv2.rectangle(img_copy, (x, y), (x + width, y + height), (0, 0, 255), 1)
                    for c in corners:
                        cv2.circle(img_copy, tuple(c.astype(int)), 0, (0, 0, 255), -1)
                        cv2.circle(img_copy, tuple(c.astype(int)), 3, (0, 0, 255), 1)
                    for p in projected_points:
                        cv2.circle(img_copy, tuple(p.astype(int)), 0, (255, 0, 0), -1)
                        cv2.circle(img_copy, tuple(p.astype(int)), 5, (255, 0, 0), 1)

                result_img_points = None
                match = match_projected_points(corners, projected_points)
                if match is not None:
                    result_img_points = match.points
                    if WRITE_DEBUG_IMG:
                        for i, p in enumerate(match.matched):
                            color = (255, 0, 255) if i == match.ref_index else (0, 255, 0)
                            cv2.circle(img_copy, tuple(p.astype(int)), 0, color, -1)
                            cv2.circle(img_copy, tuple(p.astype(int)), 4, color, 1)
                            cv2.putText(
                                img_copy,
                                '%d:%.2f' % (i, match.score_detail[i]),
                                tuple((p + np.array([6, -6])).astype(int)),
                                cv2.FONT_HERSHEY_SIMPLEX,
                                0.5,
                                color,
                                1,
                            )
                        # raw match, before low-score points are replaced by ref point + offset
                        debug_imwrite('solve-pnp-matched.png', img_copy)

                if result_img_points is None:
                    logger.info('[solve_pnp] Fail to use found points, projected points directly.')
                    if interest_area:
                        x, y = interest_area['x'], interest_area['y']
                        width, height = interest_area['width'], interest_area['height']
                        interest_center = np.array([x + width / 2, y + height / 2])
                        projected_points_center = np.average(projected_points, axis=0)
                        result_img_points = projected_points + (interest_center - projected_points_center)
                    else:
                        result_img_points = projected_points

                if interest_area:
                    x, y = interest_area['x'], interest_area['y']
                    width, height = interest_area['width'], interest_area['height']
                    min_x, min_y = x + 0.05 * width, y + 0.05 * height
                    max_x, max_y = x + 0.95 * width, y + 0.95 * height
                    result_img_points[:, 0] = np.clip(result_img_points[:, 0], min_x, max_x)
                    result_img_points[:, 1] = np.clip(result_img_points[:, 1], min_y, max_y)

                self.send_ok(points=result_img_points.tolist())
                _, array_buffer = cv2.imencode('.jpg', img_cv)
                img_bytes = array_buffer.tobytes()
                self.send_binary(img_bytes)
                if WRITE_DEBUG_IMG:
                    for p in result_img_points:
                        cv2.circle(img_copy, tuple(p.astype(int)), 0, (255, 255, 0), -1)
                        cv2.circle(img_copy, tuple(p.astype(int)), 5, (255, 255, 0), 1)
                    debug_imwrite('solve-pnp-corner.png', img_copy)

            helper = BinaryUploadHelper(int(file_length), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_solve_pnp_calculate(self, message):
            if self.calibration_params.get('k') is None:
                self.send_json(status='fail', info='NO_DATA', reason='No calibration data found')
                return
            k = self.calibration_params['k']
            d = self.calibration_params['d']
            is_fisheye = self.calibration_params.get('is_fisheye', True)
            message = message.split(' ')
            ref_points = json.loads(message[0])
            dh = round(float(message[1]), 2)
            objpoints = np.array([(x, y, -dh) for x, y in ref_points]).reshape(-1, 1, 3)
            imgpoints = np.array(json.loads(message[2]))
            distorted = distort_points(imgpoints, k, d, is_fisheye=is_fisheye)

            try:
                ret, new_rvec, new_tvec = solve_pnp(objpoints, distorted.reshape(-1, 1, 2), k, d, is_fisheye=is_fisheye)
                if not ret:
                    self.send_json(status='fail', reason='solve pnp failed')
                    return
                projected = project_points(objpoints, new_rvec, new_tvec, k, d, is_fisheye=is_fisheye)
                projected = remap_corners(projected, k, d, is_fisheye=is_fisheye).reshape(-1, 2)
                reproj_error = np.mean(projected - imgpoints, axis=0)
                logger.info('[solve_pnp] Reprojection error: {}'.format(reproj_error))
                self.calibration_params['rvec'] = new_rvec
                self.calibration_params['tvec'] = new_tvec
                # per-point distance; the mean above cancels opposite errors and is only logged
                rms = float(np.sqrt(((projected - imgpoints.reshape(-1, 2)) ** 2).sum(axis=1).mean()))
                self.send_ok(rvec=new_rvec.tolist(), tvec=new_tvec.tolist(), rms=rms)
            except Exception as e:
                self.send_json(status='fail', reason='solve pnp failed' + str(e))

        def cmd_auto_pnp_detect(self, message):
            if self.calibration_params.get('k') is None:
                self.send_json(status='fail', info='NO_DATA', reason='No calibration data found')
                return
            k = self.calibration_params['k']
            d = self.calibration_params['d']
            is_fisheye = self.calibration_params.get('is_fisheye', True)

            def upload_callback(buf):
                img = cv2.cvtColor(np.array(open_frame(buf).convert('RGB')), cv2.COLOR_RGB2BGR)
                # GHOST_DEBUG_IMG=1: a run shoots up to 7 exposures, so keep the last 8 photos and no more
                self._auto_pnp_shots = getattr(self, '_auto_pnp_shots', 0) + 1
                debug_imwrite('auto-pnp-input-%d.png' % (self._auto_pnp_shots % 8), img)
                blobs = detect_marks(img, k, d, is_fisheye=is_fisheye)
                weak = detect_marks(img, k, d, min_area=WEAK_MIN_AREA, is_fisheye=is_fisheye)
                logger.info('[auto_pnp] detect: %d blobs, %d weak', len(blobs), len(weak))
                self.send_ok(blobs=blobs, weak=weak)

            self.set_binary_helper(BinaryUploadHelper(int(message.split(' ')[0]), upload_callback))
            self.send_json(status='continue')

        def cmd_auto_pnp_tags(self, message):
            if self.calibration_params.get('k') is None:
                self.send_json(status='fail', info='NO_DATA', reason='No calibration data found')
                return
            k = self.calibration_params['k']
            d = self.calibration_params['d']
            is_fisheye = self.calibration_params.get('is_fisheye', True)

            def upload_callback(buf):
                img = cv2.cvtColor(np.array(open_frame(buf).convert('RGB')), cv2.COLOR_RGB2BGR)
                debug_imwrite('auto-pnp-tags-input.png', img)
                tags, rejected = detect_tags(img, k, d, is_fisheye=is_fisheye)
                logger.info('[auto_pnp] tags: %s, %d rejected', [t['id'] for t in tags], rejected)
                self.send_ok(tags=tags, rejected=rejected)

            self.set_binary_helper(BinaryUploadHelper(int(message.split(' ')[0]), upload_callback))
            self.send_json(status='continue')

        def cmd_auto_pnp_match(self, message):
            args = json.loads(message)
            res = match_marks(
                args['blobs'],
                args['ref_points'],
                args.get('weak'),
                args.get('r_max'),
                args.get('tight_tol'),
                args.get('max_anisotropy'),
            )
            logger.info(
                '[auto_pnp] match: %d/%d marks (%d from weak blobs), rms %s mm, %s%s',
                res['matched'],
                len(args['ref_points']),
                res['filled'],
                res['rms'],
                res['reason'] or 'accepted',
                ', search timed out' if res['timed_out'] else '',
            )
            extra = {
                'matched': res['matched'],
                'filled': res['filled'],
                'rms': res['rms'],
                'timed_out': res['timed_out'],
            }
            if res['reason']:
                # the points go along: after HIGH_RESIDUAL the caller may let the user keep them, and after
                # NOT_ENOUGH_MARKS place the missing ones by hand, starting from the predicted positions
                self.send_json(
                    status='fail', reason=res['reason'], points=res['points'], predicted=res['predicted'], **extra
                )
                return
            self.send_ok(points=res['points'], **extra)

        def cmd_check_pnp(self, message):
            message = message.split(' ')
            args = json.loads(message[0])
            size = args['size']
            params = args['params']
            dh = args['dh']
            grid = args['grid']

            def upload_callback(buf):
                img = open_frame(buf)
                img = np.array(img)
                img = cv2.cvtColor(img, cv2.COLOR_RGBA2BGR)
                k, d = np.array(params['k']), np.array(params['d'])
                is_fisheye = params.get('is_fisheye', True)
                if is_fisheye:
                    img = pad_image(img, (0, 0, 0))
                img = get_remap_img(img, k, d, is_fisheye=is_fisheye)

                rvec, tvec = params.get('rvec'), params.get('tvec')
                points = None
                if rvec is not None and tvec is not None:
                    xgrid, ygrid, objp = generate_grid_objects(grid['x'], grid['y'])
                    objp[:, :, 2] = -dh
                    points = project_points(
                        objp.reshape(-1, 1, 3).astype(np.float32),
                        np.array(rvec),
                        np.array(tvec),
                        k,
                        d,
                        is_fisheye=is_fisheye,
                    )
                    points = remap_corners(points, k, d, is_fisheye=is_fisheye).reshape(objp.shape[0], objp.shape[1], 2)
                else:
                    rvecs, tvecs = params.get('rvecs', None), params.get('tvecs', None)
                    if rvecs is not None and tvecs is not None:
                        for key in rvecs:
                            rvecs[key] = np.array(rvecs[key])
                        for key in tvecs:
                            tvecs[key] = np.array(tvecs[key])
                        points, xgrid, ygrid = calculate_regional_perspective_points(
                            grid['x'],
                            grid['y'],
                            dh,
                            k,
                            d,
                            rvecs,
                            tvecs,
                            is_fisheye=is_fisheye,
                        )
                if points is None:
                    self.send_json(status='fail', reason='No pnp provided')
                    return

                xgrid -= xgrid[0]
                ygrid -= ygrid[0]
                img = apply_points(img, points, xgrid, ygrid, padding=0)

                _, array_buffer = cv2.imencode('.jpg', img)
                img_bytes = array_buffer.tobytes()
                self.send_binary(img_bytes)
                if WRITE_DEBUG_IMG:
                    debug_imwrite('check_pnp.png', img)

            helper = BinaryUploadHelper(int(size), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_extrinsic_regression(self, message):
            message = message.split(' ')
            rvecs = np.array(json.loads(message[0]))
            tvecs = np.array(json.loads(message[1]))
            heights = np.array(json.loads(message[2]))
            rvec_polyfit = np.polyfit(heights, rvecs.reshape(-1, 3), 1)
            tvec_polyfit = np.polyfit(heights, tvecs.reshape(-1, 3), 1)
            self.send_ok(rvec_polyfit=rvec_polyfit.tolist(), tvec_polyfit=tvec_polyfit.tolist())

        def cmd_detect_charuco(self, message):
            message = message.split(' ')
            file_length = int(message[0])
            squares_x = int(message[1])
            squares_y = int(message[2])
            opts = {}
            if len(message) > 3:
                try:
                    opts = json.loads(message[3])
                except Exception as e:
                    logger.warning(
                        'Failed to parse options for detect_charuco, using default options. Error: {}'.format(e)
                    )

            def upload_callback(buf):
                img = open_frame(buf)
                img_cv = np.array(img)
                img_cv = cv2.cvtColor(img_cv, cv2.COLOR_RGBA2BGR)
                res = get_calibration_data_from_charuco(
                    img_cv, squares_x, squares_y, is_vertical=opts.get('is_vertical', False)
                )
                if res is None:
                    self.send_json(status='fail', reason='Failed to detect image.')
                    return
                imgp, objp, found_ratio = res
                self.send_ok(imgp=imgp.tolist(), objp=objp.tolist(), ratio=found_ratio)

            helper = BinaryUploadHelper(int(file_length), upload_callback)
            self.set_binary_helper(helper)
            self.send_json(status='continue')

        def cmd_calibrate_fisheye(self, message):
            logger.warning('calibrate_fisheye is deprecated, use calibrate_camera instead')
            self.cmd_calibrate_camera(message)

        def cmd_calibrate_camera(self, message):
            message = message.split(' ')
            objpoints = [np.array(objp).reshape(1, -1, 3).astype(np.float32) for objp in json.loads(message[0])]
            imgpoints = [np.array(imgp).reshape(1, -1, 2).astype(np.float32) for imgp in json.loads(message[1])]
            img_size = json.loads(message[2])
            is_fisheye = True
            if len(message) > 3:
                is_fisheye = message[3].lower() == 'true'
            indices = list(range(len(objpoints)))

            if is_fisheye:
                # apply padding
                # TODO: support different padding value?
                for i in range(len(imgpoints)):
                    imgpoints[i] += np.array([L_PAD, T_PAD]).astype(np.float32)
                img_size = (img_size[0] + L_PAD + R_PAD, img_size[1] + T_PAD + B_PAD)

            try:
                ret, k, d, rvecs, tvecs, indices = calibrate_camera(
                    objpoints, imgpoints, indices, img_size, is_fisheye=is_fisheye
                )
                self.calibration_params['k'] = k
                self.calibration_params['d'] = d
                self.calibration_params['rvec'] = rvecs[0]
                self.calibration_params['tvec'] = tvecs[0]
                self.calibration_params['is_fisheye'] = is_fisheye
                self.send_ok(
                    ret=ret,
                    k=k.tolist(),
                    d=d.tolist(),
                    rvec=rvecs[0].tolist(),
                    tvec=tvecs[0].tolist(),
                    indices=indices,
                    is_fisheye=is_fisheye,
                )
            except Exception as e:
                self.send_json(status='fail', reason=str(e))
                raise (e)

    def calc_picture_shape(img):
        PI = np.pi

        def calc_it(img):
            gray_image = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

            lines = _find_four_main_lines(gray_image)

            if lines is None:
                return None
            elif lines == 'Fail':
                return 'Fail'

            angle = _get_angle(lines)
            [width, height] = _get_size(lines)
            [x, y] = _get_center(lines)

            # output_img = np.copy(img)
            # for rho, theta in lines:
            #     a = cos(theta)
            #     b = sin(theta)
            #     x0 = a*rho
            #     y0 = b*rho
            #     x1 = int(x0 + 1000*(-b))
            #     y1 = int(y0 + 1000*(a))
            #     x2 = int(x0 - 1000*(-b))
            #     y2 = int(y0 - 1000*(a))

            #     cv2.line(output_img,(x1,y1),(x2,y2),255,1)

            # cv2.imwrite('houghlines.jpg',output_img)
            ret = {'x': x, 'y': y, 'angle': angle, 'width': float(width), 'height': float(height)}

            return ret

        # use opencv to find four main lines of calibration image
        # return four lines, each contains [rho, theta]. see HoughLine to know what is rho and theta
        def _find_four_main_lines(img):
            img_blur = cv2.medianBlur(img, 5)
            img_threshold = 255 - cv2.adaptiveThreshold(
                img_blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 11, 2
            )

            # another technique to find edge
            # img_edge = cv2.Canny(img, 50, 150, apertureSize = 3)

            image_to_use = img_threshold  # img_edge
            raw_lines = cv2.HoughLines(image_to_use, 1, radians(1), 100)

            if raw_lines is None:
                return None
            elif np.isnan(raw_lines).tolist().count([True, True]) > 0:
                return 'Fail'

            # make lines = [ [rho, theta], ... ]
            lines = [x[0] for x in raw_lines]
            # make (rho >= 0), and (-PI < theta < PI)
            lines = [[x[0], x[1]] if (x[0] >= 0) else [-x[0], x[1] - PI] for x in lines]

            # group lines
            deviation = radians(15)
            h_lines = [x for x in lines if (abs(x[1] - PI / 2) < deviation)]
            v_lines = [x for x in lines if (abs(x[1] - 0) < deviation)]

            # np.mean() is average()
            # use average as watershed to seperate top, bottom, left, right lines
            h_average_rho = np.mean([x[0] for x in h_lines])
            v_average_rho = np.mean([x[0] for x in v_lines])

            # get four lines
            lines_top = [x for x in h_lines if (x[0] < h_average_rho)]
            lines_bottom = [x for x in h_lines if (x[0] > h_average_rho)]
            lines_left = [x for x in v_lines if (x[0] < v_average_rho)]
            lines_right = [x for x in v_lines if (x[0] > v_average_rho)]

            def mean_line(line):
                rho = np.mean([x[0] for x in line])
                theta = np.mean([x[1] for x in line])
                return [rho, theta]

            return [mean_line(lines_top), mean_line(lines_bottom), mean_line(lines_left), mean_line(lines_right)]

        # return angle in radian
        def _get_angle(lines):
            [top, bottom, left, right] = lines
            average_angle = (left[1] + right[1] + (top[1] - PI / 2) + (bottom[1] - PI / 2)) / 4
            return average_angle

        # return size in pixel
        def _get_size(lines):
            [top, bottom, left, right] = lines
            width = right[0] - left[0]
            height = bottom[0] - top[0]
            return (width, height)

        # return [x, y] in pixel
        def _get_center(lines):
            [top, bottom, left, right] = lines

            # this is magic
            def get_intersection(line1, line2):
                r, a = line1
                s, b = line2
                t = (r * cos(a - b) - s) / sin(a - b)
                x = r * cos(a) - t * sin(a)
                y = r * sin(a) + t * cos(a)
                return [x, y]

            i1 = get_intersection(top, left)
            i2 = get_intersection(top, right)
            i3 = get_intersection(bottom, left)
            i4 = get_intersection(bottom, right)

            center_x = np.mean([ii[0] for ii in [i1, i2, i3, i4]])
            center_y = np.mean([ii[1] for ii in [i1, i2, i3, i4]])

            return (center_x, center_y)

        return calc_it(img)

    return CameraCalibrationApi
