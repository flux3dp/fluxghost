"""From the rings of the photographed sheet to what the solver needs: where every pass-0 mark landed and how
far each probe pass moved each cluster. Rings come in bed mm (placed by the nozzle dots), and the field's axes
are the bed's, so everything stays in bed axes; positions are taken relative to where the field centre landed.
"""

import numpy as np

from . import ProbeError, layout

NODE_SPLIT = 1.0  # a ring of at least this radius (mm, at the sheet's own scale) is a node


def cubic(f):
    x, y = np.asarray(f, float).reshape(-1, 2).T / 100.0
    return np.stack([1 + 0 * x, x, y, x * x, x * y, y * y, x**3, x * x * y, x * y * y, y**3], axis=1)


def cubic_jac(f):
    x, y = np.asarray(f, float).reshape(-1, 2).T / 100.0
    z = 0 * x
    dx = np.stack([z, 1 + z, z, 2 * x, y, z, 3 * x * x, 2 * x * y, y * y, z], axis=1) / 100.0
    dy = np.stack([z, z, 1 + z, z, x, 2 * y, z, x * x, 2 * x * y, 3 * y * y], axis=1) / 100.0
    return dx, dy


def _nearest(pred, pts, tol, taken=None):
    """For each predicted place the nearest free point within tol: index or -1. A point goes to one place only,
    the nearest claims first."""
    out = np.full(len(pred), -1)
    if not len(pts):
        return out
    d = np.linalg.norm(pred[:, None, :] - pts[None, :, :], axis=2)
    taken = np.zeros(len(pts), bool) if taken is None else taken
    for i in np.argsort(d.min(axis=1)):
        row = np.where(taken, np.inf, d[i])
        j = int(np.argmin(row))
        if row[j] <= tol:
            out[i] = j
            taken[j] = True
    return out


def _place_nodes(big, nominal, centre):
    """Match the node rings to the grid: start from the commanded centre, then let an affine and a cubic follow
    the sheet. The first step allows nearly half a pitch, which is what the module offset may be out by."""
    aff = np.array([[1.0, 0.0], [0.0, 1.0], centre])  # rows: x coefficient, y coefficient, constant
    idx = None
    for tol in (0.45 * layout.PITCH, 0.3 * layout.PITCH, 1.5):
        pred = np.c_[nominal, np.ones(len(nominal))] @ aff
        idx = _nearest(pred, big, tol)
        ok = idx >= 0
        if ok.sum() < 6:
            raise ProbeError(
                'RINGS_MISSING', 'only %d of %d node rings found near where they were marked' % (ok.sum(), len(nominal))
            )
        aff = np.linalg.lstsq(np.c_[nominal[ok], np.ones(ok.sum())], big[idx[ok]], rcond=None)[0]
    return idx


def measure(rings, field, centre, edge_min_share=0.7):
    """rings: (N, 4) x, y, r, w in bed mm. centre: where the lens centre was commanded, bed mm.

    Returns a dict:
        nodes, err_nodes        nominal (field mm) and landed - nominal, about the landed field centre
        edge, err_edge          the same for the edge rings (NaN rows where one was not read)
        clusters, err_clusters  the same for the cluster centres (NaN where not read)
        resp                    (6, clusters, 2): how far pass k moved each cluster (NaN where not read)
        origin                  bed mm of the landed field centre
        identity                'ok', 'mirrored_x', 'mirrored_y', 'mirrored_xy' or 'missing'
    """
    r = np.asarray(rings, float).reshape(-1, 4)
    centre = np.asarray(centre, float)
    n_nodes = layout.check_field(field) ** 2
    if len(r) < n_nodes:
        raise ProbeError('RINGS_MISSING', 'only %d rings read, the sheet has %d nodes alone' % (len(r), n_nodes))
    # ring sizes follow the scale the sheet was marked at: the largest are the nodes
    k = np.median(np.sort(r[:, 2])[-max(n_nodes // 2, 4) :]) / layout.NODE_R
    big = r[r[:, 2] > NODE_SPLIT * k, :2]
    small = r[r[:, 2] <= NODE_SPLIT * k, :2]

    nodes = layout.nodes(field)
    idx = _place_nodes(big, nodes, centre)
    if (idx < 0).any():
        missing = nodes[idx < 0]
        raise ProbeError(
            'RINGS_MISSING',
            '%d of %d node rings not read, at field mm %s'
            % (len(missing), len(nodes), ', '.join('(%g, %g)' % tuple(p) for p in missing[:8])),
        )
    node_pos = big[idx]
    coef = np.linalg.lstsq(cubic(nodes), node_pos, rcond=None)[0]

    # small rings: cluster centres first (nothing moves them), then each pass's slot, then the edge
    taken = np.zeros(len(small), bool)
    clusters = layout.clusters(field)
    ci = _nearest(cubic(clusters) @ coef, small, 1.0, taken)
    centre_pos = np.where((ci >= 0)[:, None], small[np.maximum(ci, 0)], np.nan)
    jx, jy = cubic_jac(clusters)
    slots = np.full((6, len(clusters), 2), np.nan)
    local = np.zeros((6, len(clusters), 2))
    for p in range(6):
        off = np.array(layout.slot(p + 1))
        local[p] = (jx @ coef) * off[0] + (jy @ coef) * off[1]  # where pass 0 would have put the slot offset
        guess = np.where(np.isfinite(centre_pos), centre_pos, cubic(clusters) @ coef) + local[p]
        si = _nearest(guess, small, 1.3, taken)  # a probe moves its ring by up to about a millimetre; slots are 3 apart
        slots[p] = np.where((si >= 0)[:, None], small[np.maximum(si, 0)], np.nan)
    resp = slots - centre_pos[None] - local

    edge = layout.edge_rings(field)
    have = np.isfinite(centre_pos[:, 0])
    fit_f = np.vstack([nodes, clusters[have]])
    fit_p = np.vstack([node_pos, centre_pos[have]])
    coef = np.linalg.lstsq(cubic(fit_f), fit_p, rcond=None)[0]
    ei = _nearest(cubic(edge) @ coef, small, 1.2, taken)
    edge_pos = np.where((ei >= 0)[:, None], small[np.maximum(ei, 0)], np.nan)
    seen = np.isfinite(edge_pos[:, 0])
    if seen.sum() < edge_min_share * len(edge):
        raise ProbeError('RINGS_MISSING', 'only %d of %d edge rings read' % (seen.sum(), len(edge)))
    if seen.any():
        coef = np.linalg.lstsq(cubic(np.vstack([fit_f, edge[seen]])), np.vstack([fit_p, edge_pos[seen]]), rcond=None)[0]

    for p in range(6):
        if np.isfinite(resp[p, :, 0]).sum() < 0.8 * len(clusters):
            raise ProbeError(
                'RINGS_MISSING',
                'pass %d: only %d of %d probe rings read' % (p + 1, np.isfinite(resp[p, :, 0]).sum(), len(clusters)),
            )

    # the identity ring is the one mark that tells a mirrored axis
    ident = np.array(layout.identity(field), float)
    identity = 'missing'
    for name, sign in (('ok', (1, 1)), ('mirrored_x', (-1, 1)), ('mirrored_y', (1, -1)), ('mirrored_xy', (-1, -1))):
        if (_nearest(cubic(ident * sign) @ coef, small, 1.0, taken.copy()) >= 0).all():
            identity = name
            break

    origin = (cubic(np.zeros((1, 2))) @ coef)[0]
    return {
        'field': field,
        'nodes': nodes,
        'err_nodes': node_pos - origin - nodes,
        'edge': edge,
        'err_edge': edge_pos - origin - edge,
        'clusters': clusters,
        'err_clusters': centre_pos - origin - clusters,
        'resp': resp,
        'origin': origin,
        'centre_error': origin - centre,
        'identity': identity,
        'ring_scale': float(k),
        'unassigned': int((~taken).sum()),
    }
