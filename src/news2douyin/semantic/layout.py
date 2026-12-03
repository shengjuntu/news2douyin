"""Daily semantic layout. A bounded reference discovers topics; every row gets scored."""
from datetime import date, timedelta
from hashlib import blake2b
import heapq
from itertools import islice
from tempfile import TemporaryFile

import numpy as np


LAYOUT_VERSION = 'signed-sketch128-spherical-topics-pca-v1'
SKETCH_DIM = 128
REFERENCE_PER_DAY = 512
MAX_POINTS = 1500
MAX_CLUSTERS = 128
BATCH = 512
MIN_COSINE = 0.82
MIN_BASIS_ROWS = 32


def _units(matrix):
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or (norms <= 0).any():
        raise ValueError('无效的进展向量')
    return matrix / norms


class _Sketch:
    """Signed random feature hashing; the same model always uses the same bins."""

    def __init__(self, dimensions, profile):
        self.dimensions = dimensions
        self.width = min(SKETCH_DIM, dimensions)
        seed = int.from_bytes(blake2b(profile.encode(), digest_size=8).digest(), 'big')
        rng = np.random.default_rng(seed)
        self.order = rng.permutation(dimensions)
        self.sign = rng.choice(np.array([-1, 1], dtype=np.float32), dimensions)
        self.pad = -dimensions % self.width

    def encode(self, matrix):
        if matrix.shape[1] != self.dimensions:
            raise ValueError('语义地图同一版本的向量维数必须一致')
        if self.width == self.dimensions:
            return _units(matrix)
        signed = matrix[:, self.order] * self.sign
        if self.pad:
            signed = np.pad(signed, ((0, 0), (0, self.pad)))
        folded = signed.reshape(len(matrix), -1, self.width).sum(axis=1)
        cancelled = (~folded.any(axis=1)) & matrix.any(axis=1)
        if cancelled.any():
            # Exact cancellation in the hash sketch can occur for sparse vectors.
            subset = signed[cancelled]
            largest = np.abs(subset).argmax(axis=1)
            folded[np.flatnonzero(cancelled), largest % self.width] = subset[np.arange(len(subset)), largest]
        return _units(folded)


def _retain(heap, priority, key, item, limit):
    # Unique action keys also deterministically break hash collisions.
    entry = (-priority, key, item)
    if len(heap) < limit:
        heapq.heappush(heap, entry)
    elif entry[:2] > heap[0][:2]:
        heapq.heapreplace(heap, entry)


def _point(row, day):
    prior_week = (date.fromisoformat(row['day']) - timedelta(days=7)).isoformat()
    return dict(action_id=row['action_id'], title=row['title'], day=row['day'],
                progress_key=row['progress_key'], story_id=row['story_id'],
                country=row.get('country') or '', category=row.get('category') or '',
                occurred_on=row.get('occurred_on') or '', is_today=row['day'] == day,
                historical=bool(row.get('occurred_on') and row['occurred_on'] < prior_week))


def _axes(reference, basis):
    """Store the fitted axes, means and scales. Subsequent days never refit silently."""
    width = reference.shape[1]
    if basis is not None:
        center, axes, scale = (np.asarray(basis[name], dtype=np.float64) for name in ('center', 'axes', 'scale'))
        if (center.shape != (width,) or axes.shape != (2, width) or scale.shape != (2,)
                or not all(np.isfinite(a).all() for a in (center, axes, scale)) or (scale <= 0).any()):
            raise ValueError('语义地图参考坐标与当前向量配置不一致')
        return center, axes, scale, None, False
    if len(reference) >= MIN_BASIS_ROWS and width >= 2:
        ref = reference.astype(np.float64)
        center = ref.mean(axis=0)
        shifted = ref - center
        covariance = np.einsum('ni,nj->ij', shifted, shifted) / len(ref)
        variance, directions = np.linalg.eigh(covariance)
        if variance[-2] > 1e-9:
            axes = directions[:, -2:][:, ::-1].T.copy()
            # Fix eigenvector signs independently of the LAPACK convention.
            for axis in axes:
                if axis[np.argmax(np.abs(axis))] < 0:
                    axis *= -1
            scale = np.sqrt(variance[-2:][::-1]) * 2
            fitted = dict(center=center.tolist(), axes=axes.tolist(), scale=scale.tolist())
            return center, axes, scale, fitted, False
    return np.zeros(width), np.eye(2, width), np.ones(2), None, True


def _position(vector, axes, center, scale):
    x, y = np.tanh(axes @ (vector - center) / scale)
    return dict(x=round(float(x), 6), y=round(float(y), 6))


def project_vectors(matrix, profile, basis):
    """Place extra selected points on exactly the axes used by a published daily map."""
    sketch = _Sketch(matrix.shape[1], profile).encode(matrix)
    center, axes, scale, _, _ = _axes(np.empty((0, sketch.shape[1])), basis)
    return [_position(vector, axes, center, scale) for vector in sketch]


def _similarities(rows, centers):
    # einsum avoids launching a large BLAS thread pool for short repeated batches.
    return np.einsum('ij,kj->ik', rows, centers, optimize=False)


def _centers(reference, ordered, checkpoint):
    """Find dense seed neighborhoods on a fixed-size, day-stratified sample."""
    # Never allocate a pairwise matrix over the day's full population.
    support = np.zeros(len(reference), dtype=np.int32)
    for offset in range(0, len(reference), BATCH):
        if checkpoint:
            checkpoint()
        matrix = _similarities(reference[offset:offset+BATCH], reference)
        support[offset:offset+BATCH] = (matrix >= MIN_COSINE).sum(axis=1)
    free = np.ones(len(reference), dtype=bool)
    centers = []
    ids = []
    labels = []
    for i in np.argsort(-support, kind='stable'):
        if support[i] < 2 or len(centers) == MAX_CLUSTERS:
            break
        if not free[i]:
            continue
        similarity = np.einsum('ij,j->i', reference, reference[i])
        neighbors = free & (similarity >= MIN_COSINE)
        if np.count_nonzero(neighbors) < 2:
            continue
        center = reference[neighbors].mean(axis=0)
        center /= np.linalg.norm(center)
        free[neighbors] = False
        local_scores = np.where(neighbors, np.einsum('ij,j->i', reference, center), -2)
        representative = ordered[int(np.argmax(local_scores))][1]
        label = representative['title']
        # The id is scoped to a snapshot, not a persistent editorial story id.
        ids.append('sc_' + blake2b(representative['action_id'].encode(), digest_size=10).hexdigest())
        centers.append(center)
        labels.append(label)
    return np.asarray(centers, dtype=np.float32).reshape(-1, reference.shape[1]), ids, labels


def _assign(matrix, centers):
    if not len(centers):
        return np.full(len(matrix), -1, dtype=np.int32), np.zeros(len(matrix), dtype=np.float32)
    cosine = _similarities(matrix, centers)
    assignment = cosine.argmax(axis=1)
    score = cosine[np.arange(len(matrix)), assignment]
    return np.where(score >= MIN_COSINE, assignment, -1), score


def _result():
    return dict(version=LAYOUT_VERSION, projection='固定参考的二维 PCA', algorithm='余弦相似度聚类',
                provisional=True, clusters=[], points=[], point_count=0, displayed_count=0,
                today_count=0, noise_count=0, reference_count=0)


def build_layout(rows, *, day, profile, basis=None, checkpoint=None):
    """Read unique ready actions once. Spool 128-D half-precision sketches for the full assignment."""
    result = _result()
    first = (date.fromisoformat(day) - timedelta(days=6)).isoformat()
    sampled = {}
    shown, today_shown = [], []
    sketch = None
    rows = iter(rows)
    with TemporaryFile() as spool:
        while batch := list(islice(rows, BATCH)):
            if checkpoint:
                checkpoint()
            vectors = [np.frombuffer(r['vector'], dtype='<f4') if isinstance(r['vector'], (bytes, bytearray, memoryview))
                       else np.asarray(r['vector'], dtype=np.float32) for r in batch]
            if sketch is None:
                sketch = _Sketch(len(vectors[0]), profile)
                dtype = np.dtype([('vector', '<f2', (sketch.width,)), ('today', '?')])
            matrix = sketch.encode(np.stack(vectors))
            packed = np.empty(len(batch), dtype=dtype)
            packed['vector'] = matrix
            packed['today'] = [r['day'] == day for r in batch]
            spool.write(packed.tobytes())
            result['point_count'] += len(batch)
            result['today_count'] += int(packed['today'].sum())
            for row, vector in zip(batch, matrix):
                if not first <= row['day'] <= day:
                    raise ValueError('进展日期超出语义地图的七天窗口')
                key = row['action_id']
                priority = int.from_bytes(blake2b(key.encode(), digest_size=8).digest(), 'big')
                sample = sampled.setdefault(row['day'], [])
                if ((len(sample) < REFERENCE_PER_DAY or priority <= -sample[0][0])
                        or len(shown) < MAX_POINTS or priority <= -shown[0][0]
                        or row['day'] == day and (len(today_shown) < MAX_POINTS // 2
                                                 or priority <= -today_shown[0][0])):
                    item = (vector.copy(), _point(row, day))
                    _retain(sample, priority, key, item, REFERENCE_PER_DAY)
                    _retain(shown, priority, key, item, MAX_POINTS)
                    if row['day'] == day:
                        _retain(today_shown, priority, key, item, MAX_POINTS // 2)

        if not result['point_count']:
            result['provisional'] = basis is None
            return result
        entries = [record for group in sampled.values() for record in group]
        ordered = [record[2] for record in sorted(entries, key=lambda e: e[:2], reverse=True)]
        reference = np.stack([v for v, _ in ordered])
        result['reference_count'] = len(reference)
        center, axes, scale, fitted, provisional = _axes(reference, basis)
        result['provisional'] = provisional
        if provisional:
            result['projection'] = '临时坐标'
        if fitted is not None:
            result['_basis'] = fitted
        centers, ids, labels = _centers(reference, ordered, checkpoint)

        def xy(vector):
            return _position(vector, axes, center, scale)

        clusters = [dict(id=id_, label=label, count=0, today_count=0, examples=[], **xy(vector))
                    for id_, label, vector in zip(ids, labels, centers)]
        counts = np.zeros(len(clusters), dtype=np.int64)
        today_counts = counts.copy()
        spool.seek(0)
        while block := spool.read(dtype.itemsize * BATCH):
            if checkpoint:
                checkpoint()
            packed = np.frombuffer(block, dtype=dtype)
            assignment, _ = _assign(_units(packed['vector'].astype(np.float32)), centers)
            matched = assignment >= 0
            counts += np.bincount(assignment[matched], minlength=len(clusters))
            today_counts += np.bincount(assignment[matched & packed['today']], minlength=len(clusters))

    for cluster, count, today_count in zip(clusters, counts, today_counts):
        cluster.update(count=int(count), today_count=int(today_count))
    result['noise_count'] = result['point_count'] - int(counts.sum())

    def place(items):
        matrix = np.stack([item[0] for item in items])
        # Match the exact encoding used to assign all spool records.
        assignments, scores = _assign(_units(matrix.astype(np.float16).astype(np.float32)), centers)
        return [(int(idx), float(score), dict(point, **xy(vector), cluster_id=ids[idx] if idx >= 0 else None))
                for (vector, point), idx, score in zip(items, assignments, scores)]

    for idx, _, point in sorted(place(ordered), key=lambda record: -record[1]):
        if idx >= 0 and len(clusters[idx]['examples']) < 3:
            clusters[idx]['examples'].append(point)
    # Reserve space for today's actions even if a preceding day was unusually busy.
    # Take the remainder from the global bottom-hash sample without duplicate dots.
    selected = {entry[1]: entry for entry in today_shown}
    for entry in sorted(shown, key=lambda e: e[:2], reverse=True):
        if len(selected) >= MAX_POINTS:
            break
        selected.setdefault(entry[1], entry)
    displayed = [entry[2] for entry in sorted(selected.values(), key=lambda e: e[:2], reverse=True)]
    result['points'] = [point for _, _, point in place(displayed)]
    result['displayed_count'] = len(displayed)
    result['clusters'] = sorted((c for c in clusters if c['count']),
                                key=lambda c: (-c['today_count'], -c['count'], c['id']))
    return result
