import json
import logging
from time import perf_counter

import cv2
import numpy as np

from fluxclient.hw_profile import HW_PROFILE
from fluxghost.debug import WRITE_DEBUG_IMG, debug_imwrite
from fluxghost.utils.camera.calibration import get_remap_img, project_points, remap_corners
from fluxghost.utils.camera.constants import (
    CHESSBOARD,
    IMAGE_H,
    IMAGE_W,
    PADDED_H,
    PADDED_W,
    PERSPECTIVE_SPLIT,
)
from fluxghost.utils.camera.corner_detection import apply_points
from fluxghost.utils.camera.general import pad_image, pad_low_resolution_image
from fluxghost.utils.camera.perspective import (
    apply_perspective_points_transform,
    calculate_regional_perspective_points,
    generate_grid_objects,
)
from fluxghost.utils.camera.pose_check import DEFAULT_TOLERANCE_DEG, expected_rims
from fluxghost.utils.camera.rotation import apply_matrix_to_perspective_points, calculate_3d_rotation_matrix

logger = logging.getLogger(__file__)

CX = 1321
CY = 1100
DPMM = 5


# deprecated v1 functions
def crop_transformed_img(img, cx=CX, cy=CY, width=430, height=300, top=None, left=None):
    cx = int(cx)
    cy = int(cy)
    width = int(width) * DPMM
    height = int(height) * DPMM
    left = cx - width // 2 if left is None else cx - int(left) * DPMM
    top = cy - height // 2 if top is None else cy - int(top) * DPMM
    img = img[top : top + height, left : left + width]
    return img


class FisheyeCameraMixin:
    cmd_mapping = None
    fisheye_param = None
    leveling_data = None
    perspective_points = None
    # {'tolerance': deg} while the client asked for the camera pose check on each frame (camera.py on_image)
    pose_check = None
    # deprecated v1 parameters
    crop_param = None
    camera_3d_rotation = None
    rotated_perspective_points = None

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.cmd_mapping = {
            'set_fisheye_matrix': [self.set_fisheye_matrix],
            'set_leveling_data': [self.set_leveling_data],
            'set_fisheye_grid': [self.set_fisheye_grid],
        }

    def on_command(self, message):
        msgs = message.split(' ', 1)
        cmd = msgs[0]
        data = msgs[1] if len(msgs) > 1 else ''
        if cmd == 'set_fisheye_matrix':
            self.set_fisheye_matrix(data)
        elif cmd == 'set_leveling_data':
            self.set_leveling_data(data)
        elif cmd == 'set_fisheye_grid':
            self.set_fisheye_grid(data)
        elif cmd == 'set_fisheye_height':
            height = float(msgs[1])
            remote_model = getattr(self, 'remote_model', None)
            self.set_fisheye_height(height, remote_model)
        elif cmd == 'set_pose_check':
            self.set_pose_check(data)
        # deprecated v1 commands
        elif cmd == 'set_crop_param':
            self.set_crop_param(data)
        elif cmd == 'set_3d_rotation':
            self.set_3d_rotation(data)

    def reset_params(self):
        self.fisheye_param = None
        self.leveling_data = None
        self.perspective_points = None
        self.pose_check = None
        # deprecated v1 parameters
        self.crop_param = None
        self.camera_3d_rotation = None
        self.rotated_perspective_points = None

    # deprecated v1 functions
    def set_crop_param(self, data):
        data = json.loads(data)
        self.crop_param = {
            'width': data['width'],
            'height': data['height'],
            'cx': data['cx'],
            'cy': data['cy'],
            'top': data.get('top', None),
            'left': data.get('left', None),
        }
        self.send_ok()

    # deprecated v1 functions
    def set_3d_rotation(self, data):
        data = json.loads(data)
        self.camera_3d_rotation = data
        if self.fisheye_param:
            self.apply_3d_rotaion_to_perspective_points()
        self.send_ok()

    # deprecated v1 functions
    def apply_3d_rotaion_to_perspective_points(self):
        if self.camera_3d_rotation is None or self.fisheye_param is None:
            return
        rx = self.camera_3d_rotation['rx']
        ry = self.camera_3d_rotation['ry']
        rz = self.camera_3d_rotation['rz']
        h = self.camera_3d_rotation['h']
        self.rotated_perspective_points = apply_matrix_to_perspective_points(
            self.fisheye_param['perspective_points'], calculate_3d_rotation_matrix(rx, ry, rz), h
        )

    def set_fisheye_matrix(self, data):
        data = json.loads(data)
        version = data.get('v', 1)
        if version == 1:
            logger.warning('Deprecated fisheye parameter version: 1')
            perspective_points = data['points']
            self.fisheye_param = {
                'k': np.array(data['k']),
                'd': np.array(data['d']),
                'perspective_points': np.array(perspective_points),
            }
            if self.camera_3d_rotation:
                self.apply_3d_rotaion_to_perspective_points()
        elif version == 2:
            self.fisheye_param = {
                'v': version,
                'k': np.array(data['k']),
                'd': np.array(data['d']),
                'ref_height': data['refHeight'],
                'rvec_polyfit': np.array(data['rvec_polyfit']),
                'tvec_polyfit': np.array(data['tvec_polyfit']),
                'is_fisheye': data.get('is_fisheye', True),
                'offset': tuple(data.get('offset', (0, 0))),
            }

            remote_model = getattr(self, 'remote_model', None)
            return self.set_fisheye_height(0, remote_model)
        elif version == 3:
            self.fisheye_param = {
                'v': version,
                'k': np.array(data['k']),
                'd': np.array(data['d']),
                'rvec': np.array(data['rvec']),
                'tvec': np.array(data['tvec']),
                'is_fisheye': data.get('is_fisheye', True),
                'offset': tuple(data.get('offset', (0, 0))),
            }
        elif version == 4:
            self.fisheye_param = {
                'v': version,
                'k': np.array(data['k']),
                'd': np.array(data['d']),
                'rvec_polyfits': data['rvec_polyfits'],
                'tvec_polyfits': data['tvec_polyfits'],
                'grids': data['grids'],
                'is_fisheye': data.get('is_fisheye', True),
                'total_width': data.get('total_width', None),
                'total_height': data.get('total_height', None),
                'offset': tuple(data.get('offset', (0, 0))),
                'region_offsets': data.get('region_offsets', None),
            }

            remote_model = getattr(self, 'remote_model', None)
            return self.set_fisheye_height(0, remote_model)
        else:
            self.send_error('Invalid version')
            return
        self.send_ok()

    def set_leveling_data(self, data):
        data = json.loads(data)
        self.leveling_data = data
        self.send_ok()

    def set_fisheye_height(self, h, model_name):
        if not self.fisheye_param:
            self.send_error('Invalid version')
            return
        version = self.fisheye_param.get('v', 1)
        is_fisheye = self.fisheye_param.get('is_fisheye', True)
        if version == 2:
            k = self.fisheye_param['k']
            d = self.fisheye_param['d']
            rvec_polyfit = self.fisheye_param['rvec_polyfit']
            tvec_polyfit = self.fisheye_param['tvec_polyfit']
            dh = h - self.fisheye_param['ref_height']
            X = np.array([dh, 1])
            rvec = np.dot(X, rvec_polyfit)
            tvec = np.dot(X, tvec_polyfit)
            hw_profile = HW_PROFILE.get(model_name, {'width': 430, 'length': 320})
            width, height = hw_profile['width'], hw_profile['length']
            xgrid, ygrid = range(0, width + 1, 10), range(0, height + 1, 10)
            objp = np.zeros((len(xgrid) * len(ygrid), 1, 3), np.float64)
            ox, oy = self.fisheye_param.get('offset', (0, 0))
            keyMap = ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I']
            for i in range(len(ygrid)):
                for j in range(len(xgrid)):
                    h = dh
                    if self.leveling_data is not None:
                        x = min(int((xgrid[j] / width) * 3), 2)
                        y = min(int((ygrid[i] / height) * 3), 2)
                        key = keyMap[y * 3 + x]
                        h -= self.leveling_data[key]
                    objp[i * len(xgrid) + j] = [xgrid[j] + ox, ygrid[i] + oy, -h]
            projected_points = project_points(objp, rvec, tvec, k, d, is_fisheye=is_fisheye)
            perspective_points = remap_corners(projected_points, k, d).reshape(len(ygrid), len(xgrid), 2)
            self.fisheye_param.update({'xgrid': xgrid, 'ygrid': ygrid, 'perspective_points': perspective_points})
        elif version == 4:
            k = self.fisheye_param['k']
            d = self.fisheye_param['d']
            rvec_polyfits = self.fisheye_param['rvec_polyfits']
            tvec_polyfits = self.fisheye_param['tvec_polyfits']
            rvecs = {}
            tvecs = {}
            X = np.array([h, 1])
            for key in rvec_polyfits:
                rvec = np.dot(X, rvec_polyfits[key])
                tvec = np.dot(X, tvec_polyfits[key])
                rvecs[key] = rvec
                tvecs[key] = tvec
            grids = self.fisheye_param['grids']

            perspective_points, x_grid, y_grid = calculate_regional_perspective_points(
                grids['x'],
                grids['y'],
                h,
                k,
                d,
                rvecs,
                tvecs,
                is_fisheye=is_fisheye,
                total_width=self.fisheye_param.get('total_width', None),
                total_height=self.fisheye_param.get('total_height', None),
                offset=self.fisheye_param.get('offset', (0, 0)),
                region_offsets=self.fisheye_param.get('region_offsets', None),
            )

            self.fisheye_param.update(
                {
                    'xgrid': x_grid - x_grid[0],
                    'ygrid': y_grid - y_grid[0],
                    'perspective_points': perspective_points,
                    'rvecs': rvecs,
                    'tvecs': tvecs,
                }
            )

        else:
            self.send_error('Invalid version')
            return
        self.send_ok()

    def compute_expected_rims(self):
        """Rim lines for the camera at its calibrated pose from the current parameters, or None without v4
        extrinsics (set_fisheye_height not run). Computed per frame rather than cached, so a later parameter or
        height change can never leave a stale reference behind."""
        param = self.fisheye_param
        if not param or param.get('v') != 4 or 'rvecs' not in param:
            return None
        grids = param['grids']
        return expected_rims(
            param['k'], param['d'], param['rvecs'], param['tvecs'], grids['x'][1], grids['y'][1], param['is_fisheye']
        )

    def set_pose_check(self, data):
        """`{"enabled": true, "tolerance_deg": 1.5}` asks for a `{"status": "frame", "pose": ...}` message before each
        frame (camera.py on_image); `{"enabled": false}` stops it. Beam Studio's auto full-area preview uses it to
        draw only photos taken with the lid at its calibrated stop."""
        data = json.loads(data)
        if not data.get('enabled', True):
            self.pose_check = None
            self.send_ok()
            return
        if self.compute_expected_rims() is None:
            self.send_error('No fisheye params')
            return
        self.pose_check = {'tolerance': float(data.get('tolerance_deg', DEFAULT_TOLERANCE_DEG))}
        self.send_ok()

    def set_fisheye_grid(self, data):
        data = json.loads(data)
        if not self.fisheye_param or self.fisheye_param.get('v', 1) != 3:
            self.send_error('Invalid version')
            return
        xgrid, ygrid, objp = generate_grid_objects(data['x'], data['y'])
        k = self.fisheye_param['k']
        d = self.fisheye_param['d']
        rvec = self.fisheye_param['rvec']
        tvec = self.fisheye_param['tvec']
        is_fisheye = self.fisheye_param.get('is_fisheye', True)
        # manual bed-plane offset: shift the object points, never the grid axes or the pixels
        objp = objp + np.array([*self.fisheye_param.get('offset', (0, 0)), 0])
        points = project_points(objp.reshape(-1, 1, 3).astype(np.float32), rvec, tvec, k, d, is_fisheye=is_fisheye)
        points = remap_corners(points, k, d).reshape(objp.shape[0], objp.shape[1], 2)
        self.fisheye_param.update({'xgrid': xgrid - xgrid[0], 'ygrid': ygrid - ygrid[0], 'perspective_points': points})
        self.send_ok()

    def write_preview_remap_grid_image(self, img, xgrid, ygrid):
        if not WRITE_DEBUG_IMG:
            return
        remap = img.copy()
        for i in range(len(ygrid)):
            for j in range(len(xgrid)):
                color = (255, 0, 0)
                p = tuple(self.fisheye_param['perspective_points'][i][j].astype(int))
                cv2.circle(remap, p, 0, color, -1)
                cv2.circle(remap, p, 3, color, 1)
                if i > 0:
                    cv2.line(
                        remap,
                        p,
                        tuple(self.fisheye_param['perspective_points'][i - 1][j].astype(int)),
                        color,
                    )
                if j > 0:
                    cv2.line(
                        remap,
                        p,
                        tuple(self.fisheye_param['perspective_points'][i][j - 1].astype(int)),
                        color,
                    )
        debug_imwrite('preview-remap.png', remap)

    def handle_fisheye_image(
        self, open_cv_img, downsample=1, is_low_resolution=False, expected_size=(IMAGE_W, IMAGE_H), dpmm=DPMM
    ):
        # dpmm: output px/mm of the perspective-corrected frame. Default DPMM (5)
        # is the preview scale; `require_frame d<dpmm>` asks for more (e.g. 20)
        # so thin engraved marks keep the camera's native detail. Callers that
        # do not pass it get a byte-identical output to before.
        dpmm = int(dpmm)
        version = self.fisheye_param.get('v', 1)
        if version == 1:
            perspective_points = (
                self.rotated_perspective_points
                if self.rotated_perspective_points is not None
                else self.fisheye_param['perspective_points']
            )
            img = apply_perspective_points_transform(
                open_cv_img,
                self.fisheye_param['k'],
                self.fisheye_param['d'],
                PERSPECTIVE_SPLIT,
                CHESSBOARD,
                perspective_points,
                downsample=downsample,
                dpmm=dpmm,
            )
            if self.crop_param is not None:
                cx = self.crop_param['cx']
                cy = self.crop_param['cy']
                if self.camera_3d_rotation is not None:
                    cx += self.camera_3d_rotation['tx']
                    cy += self.camera_3d_rotation['ty']
                img = crop_transformed_img(
                    img,
                    cx,
                    cy,
                    width=self.crop_param['width'],
                    height=self.crop_param['height'],
                    top=self.crop_param['top'],
                    left=self.crop_param['left'],
                )
        elif version == 2 or version == 3 or version == 4:
            k = self.fisheye_param['k']
            d = self.fisheye_param['d']
            xgrid = self.fisheye_param['xgrid']
            ygrid = self.fisheye_param['ygrid']
            h, w = open_cv_img.shape[:2]
            is_fisheye = self.fisheye_param.get('is_fisheye', True)
            if is_low_resolution and w < expected_size[0]:
                #  Assuming the image is proportionally smaller
                downsample = max(1, round(expected_size[0] / w))
                img = pad_low_resolution_image(open_cv_img, (0, 0, 0))
            else:
                img = pad_image(open_cv_img, (0, 0, 0)) if is_fisheye else open_cv_img
                if downsample > 1:
                    img = cv2.resize(img, (img.shape[1] // downsample, img.shape[0] // downsample))

            t0 = perf_counter()
            if downsample > 1:
                k = k.copy()
                k[0][0] /= downsample
                k[1][1] /= downsample
                k[0][2] /= downsample
                k[1][2] /= downsample
                img = get_remap_img(img, k, d, is_fisheye=is_fisheye)
                img = cv2.resize(img, (PADDED_W, PADDED_H))
            else:
                img = get_remap_img(img, k, d, is_fisheye=is_fisheye)
            t_remap = perf_counter()
            padding = 150 if version == 2 else 0

            self.write_preview_remap_grid_image(img, xgrid, ygrid)
            t_debug = perf_counter()

            img = apply_points(
                img,
                self.fisheye_param['perspective_points'],
                xgrid,
                ygrid,
                padding=padding,
                perspective_pixel_per_mm=dpmm,
            )
            img = img[padding:, padding:]
            t_grid = perf_counter()
            logger.info(
                '[timing] remap %.1f ms, debug img %.1f ms, apply grid %.1f ms (downsample=%d, size=%dx%d)',
                (t_remap - t0) * 1000,
                (t_debug - t_remap) * 1000,
                (t_grid - t_debug) * 1000,
                downsample,
                w,
                h,
            )
        return img
