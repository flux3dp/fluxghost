"""HEXA G galvo calibration by probe passes, read against nozzle-marked dots.

Spec: beam-studio docs/prd/hexa-ii-galvo/galvo-probe-calibration.md. The galvo marks a sheet in
seven passes (the pattern, then one pass per shape parameter); the head camera photographs it, and
every galvo ring is placed by the nozzle dots around it in the same photo, so the camera's own
error cancels.

    layout   what the galvo and the nozzle mark, for each field lens
    photo    a raw head-camera frame -> dots and rings in bed mm
    measure  rings -> where every mark landed and how each parameter moves the field
    solve    that -> one parameter set per tile size
    coarse   the first rough size / bulge estimate, camera alone
    pitch    the dot sheet's own scale against gantry moves
"""


class ProbeError(Exception):
    """A stage that cannot give a result. `info` is the code Beam Studio shows a message for."""

    def __init__(self, info, reason):
        super().__init__('%s: %s' % (info, reason))
        self.info = info
        self.reason = reason
