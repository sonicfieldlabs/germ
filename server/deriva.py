"""Single-source terrain. Runs only in the isolated audio child."""

from collections import OrderedDict
import hashlib
import math
from typing import Protocol
import numpy as np
import sys

if __package__:
    from .rate_conversion import resample
else:
    from rate_conversion import resample


class LatentCodecDriver(Protocol):
    driver_id: str
    sample_rate: int
    channels: int
    latent_dim: int
    frame_rate_hz: float
    supports_streaming: bool
    supports_discrete: bool

    def load(self, device: str, checkpoint: str | None = None) -> None: ...
    def unload(self) -> None: ...
    def encode(self, waveform: np.ndarray, sr: int, discrete: bool = False) -> np.ndarray: ...
    def decode_chunk(self, latents: np.ndarray) -> np.ndarray: ...
    def reset_state(self) -> None: ...


class Transform:
    """Reversible stereo transform for local use without neural weights."""

    sample_rate = 48000
    channels = 2
    supports_streaming = False
    supports_discrete = False

    def __init__(self, name):
        self.driver_id = name

    def load(self, device, checkpoint=None):
        pass

    def unload(self):
        pass

    def reset_state(self):
        pass

    def encode(self, waveform, sr, discrete=False):
        if sr != self.sample_rate or discrete:
            raise ValueError("Incompatible representation")
        self.length = len(waveform)
        self.frame_rate_hz = sr / self.length
        if self.driver_id == "haar":
            x = waveform.copy()
            n = len(x)
            while n > 1:
                half = n // 2
                a, b = x[: 2 * half : 2].copy(), x[1 : 2 * half : 2].copy()
                x[:half] = (a + b) * 0.7071067811865476
                x[half : 2 * half] = (a - b) * 0.7071067811865476
                n = half
            self.latent_dim = 2
            return x.T
        z = np.fft.rfft(waveform, axis=0, norm="ortho")
        self.latent_dim = 4
        return np.concatenate([z.real, z.imag], axis=1).T

    def decode_chunk(self, z):
        if self.driver_id == "haar":
            x = z.T.copy()
            n = len(x)
            steps = []
            while n > 1:
                n //= 2
                steps.append(n)
            for half in reversed(steps):
                a, b = x[:half].copy(), x[half : 2 * half].copy()
                x[: 2 * half : 2] = (a + b) * 0.7071067811865476
                x[1 : 2 * half : 2] = (a - b) * 0.7071067811865476
            return x
        return np.fft.irfft((z[:2] + 1j * z[2:]).T, n=self.length, axis=0, norm="ortho")


class Neural:
    def __init__(self, name, cfg):
        self.cfg = cfg
        self.driver_id = name
        self.sample_rate = cfg["sample_rate"]
        self.channels = cfg["channels"]
        self.latent_dim = cfg["latent_dim"]
        self.frame_rate_hz = cfg["frame_rate_hz"]
        self.supports_streaming = cfg.get("stateful", False)
        self.supports_discrete = name == "codicodec"

    def load(self, device, checkpoint=None):
        self.device = device
        name = self.driver_id
        if name == "same_s_mlx":
            import mlx.core as mx

            sys.path.insert(0, self.cfg["mlx_root"])
            from models.defs import same_s_encoder, same_s_decoder

            self.enc = same_s_encoder.load_model(
                weights_path=checkpoint, dtype=mx.float32, compile_=False
            )
            self.net = same_s_decoder.load_model(
                weights_path=self.cfg["decoder"], dtype=mx.float32, compile_=False
            )
            return
        if name == "same_s_onnx":
            import onnxruntime as ort

            self.enc = ort.InferenceSession(checkpoint, providers=["CPUExecutionProvider"])
            self.net = ort.InferenceSession(self.cfg["decoder"], providers=["CPUExecutionProvider"])
            return
        import torch

        torch.set_grad_enabled(False)
        torch.manual_seed(42)
        if name in ("codicodec", "music2latent"):
            if name == "codicodec":
                from codicodec import EncoderDecoder
            else:
                from music2latent import EncoderDecoder
            self.net = EncoderDecoder(load_path_inference=checkpoint, device=device)
        elif name in ("rave_brave", "brave"):
            self.net = torch.jit.load(checkpoint, map_location=device).eval()
        elif name == "same_s":
            from stable_audio_3 import AutoencoderModel

            self.net = AutoencoderModel.from_pretrained("same-s")
        else:
            raise ValueError("Codec unavailable")

    def reset_state(self):
        if hasattr(self.net, "reset"):
            self.net.reset()
        elif self.supports_streaming:
            self.load(self.device, self.cfg["checkpoint"])

    def unload(self):
        self.net = None

    def encode(self, waveform, sr, discrete=False):
        if sr != self.sample_rate or (discrete and not self.supports_discrete):
            raise ValueError("Codec input")
        if self.driver_id == "same_s_mlx":
            import mlx.core as mx

            x = waveform.reshape(-1, waveform.shape[-2], 2).transpose(0, 2, 1)
            b, _, n = x.shape
            patches = x.reshape(b, 2, n // 256, 256).transpose(0, 1, 3, 2).reshape(b, 512, n // 256)
            return np.array(self.enc(mx.array(patches)))
        x = waveform.T[None].astype("float32")
        if self.driver_id == "same_s_onnx":
            return self.enc.run(None, {self.enc.get_inputs()[0].name: x})[0]
        import torch

        tens = torch.from_numpy(x).to(self.device)
        if self.driver_id == "same_s":
            z = self.net.encode(tens, sr)
        elif self.driver_id == "codicodec":
            z = self.net.encode(tens[0], discrete=discrete, preprocess_on_gpu=False)
        elif self.driver_id == "music2latent":
            z = self.net.encode(tens[0])
        else:
            z = self.net.encode(tens)
        return z.detach().cpu().numpy()

    def decode_chunk(self, z):
        if self.driver_id == "same_s_mlx":
            import mlx.core as mx
            from models.defs.sa3_pipeline import patched_decode

            return np.array(patched_decode(self.net(mx.array(z)), patch_size=256, channels=2))[0].T
        if self.driver_id == "same_s_onnx":
            data = self.net.run(None, {self.net.get_inputs()[0].name: z.astype("float32")})[0]
        else:
            import torch

            lat = torch.as_tensor(z, dtype=torch.float32, device=self.device)
            if self.driver_id == "codicodec" and self.supports_streaming:
                data = self.net.decode_next(lat)
            else:
                data = self.net.decode(lat)
            data = data.detach().cpu().numpy()
        return data.reshape(self.channels, -1).T


def positions(x, window, hop, mode, limit):
    starts = np.arange(0, max(1, len(x) - window + hop), hop)
    starts = starts[starts < len(x)]
    if mode == "onset" and len(x) > 2048:
        frames = np.lib.stride_tricks.sliding_window_view(x.mean(1), 1024)[::256]
        spec = np.abs(np.fft.rfft(frames * np.hanning(1024), axis=1))
        flux = np.maximum(np.diff(spec, axis=0), 0).sum(1)
        found = [0]
        for n in np.flatnonzero(flux > np.mean(flux) + np.std(flux)):
            t = (int(n) + 1) * 256
            if t - found[-1] >= hop:
                found.append(t)
        starts = np.array(found)
    if len(starts) > limit:
        starts = starts[np.linspace(0, len(starts) - 1, limit, dtype=int)]
    return starts.tolist()


def neighborhood(points, point):
    """Compact inverse-distance weights. Entering neighbors start at zero."""
    distance = np.sum((points - point) ** 2, axis=1, dtype=np.float64)
    order = np.argsort(distance, kind="stable")
    if distance[order[0]] <= 1e-16:
        indices = order[distance[order] <= 1e-16]
        return indices, np.full(len(indices), 1 / len(indices))
    if len(order) > 4:
        radius = distance[order[4]] + 0.1 * distance[order[0]]
        indices = order[distance[order] < radius]
        w = (1 / distance[indices] - 1 / radius) ** 2
    else:
        indices = order
        w = 1 / distance[indices]
    return indices, w / w.sum()


class Mesh:
    """Fixed XY Delaunay triangles and a continuous nearest-hull extension.

    Construct once per terrain with NumPy so isolated codecs do not need
    SciPy. Identical projections share a vertex. Rank-one clouds use a line.
    """

    def __init__(self, points):
        xy = np.zeros((len(points), 2))
        xy[:, : min(2, points.shape[1])] = points[:, :2]
        self.points, inverse = np.unique(xy.round(8), axis=0, return_inverse=True)
        self.groups = [np.flatnonzero(inverse.ravel() == i) for i in range(len(self.points))]
        self.triangles = None
        if (
            len(self.points) < 3
            or np.linalg.matrix_rank(self.points - self.points[0], tol=1e-7) < 2
        ):
            self.axis = int(np.argmax(np.ptp(self.points, axis=0)))
            self.order = np.argsort(self.points[:, self.axis])
            return
        n = len(self.points)
        p = np.vstack((self.points, [[-64, -32], [64, -32], [0, 64]]))
        triangles = np.array([[n, n + 1, n + 2]])
        for i, vertex in enumerate(self.points):
            a, b, c = (p[triangles[:, k]] - vertex for k in range(3))
            # A CCW triangle contains the new vertex in its circumcircle
            # when this determinant is positive.
            remove = (
                np.sum(a * a, axis=1) * cross(b, c)
                + np.sum(b * b, axis=1) * cross(c, a)
                + np.sum(c * c, axis=1) * cross(a, b)
            ) > 0
            boundary = {}
            for x, y, z in triangles[remove]:
                for u, v in ((x, y), (y, z), (z, x)):
                    if (v, u) in boundary:
                        del boundary[v, u]
                    else:
                        boundary[u, v] = None
            add = [(u, v, i) for u, v in boundary if cross(p[u] - vertex, p[v] - vertex) > 1e-14]
            if add:
                triangles = np.vstack((triangles[~remove], add))
        triangles = triangles[(triangles < n).all(axis=1)]
        if not len(triangles):
            self.axis = int(np.argmax(np.ptp(self.points, axis=0)))
            self.order = np.argsort(self.points[:, self.axis])
            return
        self.triangles = triangles
        self.a, self.b, self.c = (p[triangles[:, k]] for k in range(3))
        self.area = cross(self.b - self.a, self.c - self.a)
        edges = np.sort(
            np.vstack([triangles[:, [0, 1]], triangles[:, [1, 2]], triangles[:, [2, 0]]]), axis=1
        )
        edges, counts = np.unique(edges, axis=0, return_counts=True)
        self.edges = edges[counts == 1]
        self.starts = p[self.edges[:, 0]]
        self.lines = p[self.edges[:, 1]] - self.starts
        self.length2 = (self.lines**2).sum(1)

    def weights(self, point):
        if self.triangles is None:
            values = self.points[self.order, self.axis]
            end = np.searchsorted(values, point[self.axis])
            if end == 0 or end == len(values):
                return [self.order[0 if end == 0 else -1]], [1.0]
            t = (point[self.axis] - values[end - 1]) / (values[end] - values[end - 1])
            return self.order[end - 1 : end + 1], [1 - t, t]
        u = cross(self.b - point, self.c - point) / self.area
        v = cross(self.c - point, self.a - point) / self.area
        w = 1 - u - v
        inside = np.flatnonzero((u >= -1e-10) & (v >= -1e-10) & (w >= -1e-10))
        if len(inside):
            k = inside[0]
            return self.triangles[k], [u[k], v[k], w[k]]
        t = np.clip(((point - self.starts) * self.lines).sum(1) / self.length2, 0, 1)
        k = np.argmin(np.sum((self.starts + t[:, None] * self.lines - point) ** 2, axis=1))
        return self.edges[k], [1 - t[k], t[k]]

    def blend(self, point):
        vertices, weights = self.weights(point)
        groups = [self.groups[i] for i in vertices]
        return np.concatenate(groups), np.concatenate(
            [np.full(len(group), w / len(group)) for group, w in zip(groups, weights, strict=True)]
        )


def cross(a, b):
    return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]


class Projection:
    def __init__(self, grains):
        self.shape = grains.shape[1:]
        self.grid = {}
        self.mesh = None
        matrix = grains.reshape(len(grains), -1)
        self.mean = matrix.mean(0, dtype=np.float64).astype("float32")
        matrix -= self.mean
        self.scale = matrix.std(0).clip(min=1e-5)
        matrix /= self.scale
        self.matrix = matrix
        gram = matrix @ matrix.T
        values, vectors = np.linalg.eigh(gram.astype("float64"))
        rank = min(4, len(grains) - 1, int((values > max(1e-7, values[-1] * 1e-6)).sum()))
        q = vectors[:, ::-1][:, :rank]
        if rank:
            q *= np.where(q[np.abs(q).argmax(0), np.arange(rank)] < 0, -1, 1)
        self.basis = np.ascontiguousarray(q.T.astype("float32") @ matrix)
        self.basis /= np.maximum(np.sqrt(values[::-1][:rank, None]), 1e-9)
        coords = matrix @ self.basis.T
        self.ranges = np.maximum(np.max(abs(coords), axis=0), 1e-8)
        self.points = coords / self.ranges
        self.hash = hashlib.sha256(
            self.mean.tobytes() + self.scale.tobytes() + self.basis.tobytes()
        ).hexdigest()

    def grid_weights(self, xy):
        # Each vertex has fixed, local support in the projected XY cloud.
        pos = np.clip((xy + 1) * 4, 0, 8)
        i, j = np.minimum(pos.astype(int), 7)
        x, y = pos - (i, j)
        weights = np.zeros(len(self.matrix))
        for u, v, weight in (
            (i, j, (1 - x) * (1 - y)),
            (i + 1, j, x * (1 - y)),
            (i, j + 1, (1 - x) * y),
            (i + 1, j + 1, x * y),
        ):
            if (u, v) not in self.grid:
                vertex = np.array([u, v]) / 4 - 1
                self.grid[u, v] = neighborhood(
                    self.points[:, :2], vertex[: min(2, len(self.ranges))]
                )
            ids, w = self.grid[u, v]
            weights[ids] += weight * w
        ids = np.flatnonzero(weights)
        return ids, weights[ids]

    def inverse(self, coords, method):
        point = np.asarray(coords[: len(self.ranges)], dtype=np.float64)
        if method == "barycentric":
            if self.mesh is None:
                self.mesh = Mesh(self.points)
            ids, w = self.mesh.blend(coords[:2])
        elif method == "bilinear":
            ids, w = self.grid_weights(coords[:2])
        else:
            ids, w = neighborhood(self.points, point)
        primary = int(ids[np.argmax(w)])
        if method == "slerp" and len(ids) > 1:
            # Fold in fixed corpus order. A zero-weight neighbor cannot
            # change the path when the nearest-grain ordering changes.
            y = None
            total = 0.0
            for i in np.argsort(ids):
                if w[i] <= 0:
                    continue
                v = self.matrix[ids[i]]
                total += w[i]
                if y is None:
                    y = v
                    continue
                t = w[i] / total
                angle = math.acos(
                    np.clip(y @ v / max(np.linalg.norm(y) * np.linalg.norm(v), 1e-8), -1, 1)
                )
                sine = math.sin(angle)
                if abs(sine) < 0.01:
                    y = (1 - t) * y + t * v
                else:
                    y = (math.sin((1 - t) * angle) * y + math.sin(t * angle) * v) / sine
        else:
            y = w.astype("float32") @ self.matrix[ids]
            if method == "pca":
                # Blend residuals without materializing another latent bank.
                y += ((point - w @ self.points[ids]) * self.ranges).astype("float32") @ self.basis
        return (self.mean + self.scale * y).astype("float32").reshape(self.shape), primary


def describe(chunk, rate):
    # Measure before padding. Preserve energy across stereo cancellation.
    rms = float(np.sqrt(np.mean(chunk**2, dtype=np.float64)))
    count = min(len(chunk), 4096)
    start = (len(chunk) - count) // 2
    x = chunk[start : start + count] * np.hanning(count)[:, None]
    magnitude = np.linalg.norm(np.fft.rfft(x, axis=0), axis=1)
    centroid = float(magnitude @ np.fft.rfftfreq(count, 1 / rate) / max(1e-12, magnitude.sum()))
    return dict(rms=rms, centroid=centroid, window_frames=count)


class Terrain:
    def __init__(self, req, cfg):
        self.req = req
        name = req["model"]
        driver = self.codec = (
            Transform(name) if name in ("mock", "spectral", "haar") else Neural(name, cfg)
        )
        driver.load(cfg.get("runtime_backend", "cpu"), cfg.get("checkpoint"))
        if name == "same_s_mlx":
            raw = np.load("input.npy", allow_pickle=False)
            sr = cfg["source_rate"]
        else:
            import soundfile as sf

            raw, sr = sf.read("input.wav", always_2d=True, dtype="float32")
        self.rate = rate = driver.sample_rate
        if driver.channels == 1:
            raw = raw.mean(axis=1, keepdims=True)
        raw = np.broadcast_to(raw, (len(raw), driver.channels))
        x = resample(raw, sr, rate)
        size = max(round(rate * req["window_ms"] / 1000), cfg.get("context_frames", 0))
        step = round(rate * req["hop_ms"] / 1000)
        starts = positions(
            x, size, step, req["slicing"], min(256, 6000000 // (size * driver.channels))
        )
        grains = []
        batch = []
        offsets = []
        descriptors = []
        for start in starts:
            chunk = x[start : start + size]
            descriptors.append(describe(chunk, rate))
            offsets.append(
                [
                    round(start * sr / rate),
                    round(min(len(x), start + size) * sr / rate),
                    size - len(chunk),
                ]
            )
            padded = math.ceil(size / 8192) * 8192 if name == "same_s_mlx" else size
            block = np.pad(chunk, ((0, padded - len(chunk)), (0, 0)))
            if name == "same_s_mlx":
                batch.append(block)
                if len(batch) == 8 or start == starts[-1]:
                    codes = driver.encode(np.stack(batch), rate)
                    if not np.isfinite(codes).all() or len(codes) != len(batch):
                        raise ValueError("Invalid MLX grain batch")
                    grains.extend(code[None] for code in codes)
                    batch.clear()
                continue
            grain = driver.encode(block, rate)
            if not np.isfinite(grain).all() or grain.size * len(starts) > 12000000:
                raise ValueError("Invalid codec terrain")
            grains.append(grain)
        self.map = Projection(np.array(grains, dtype="float32"))
        self.terrain = dict(
            points=self.map.points.round(6).tolist(),
            projection=dict(
                method="pca",
                n_components=len(self.map.ranges),
                ranges=self.map.ranges.tolist(),
                basis_sha256=self.map.hash,
                residual="continuous-local",
                interpolations=dict(
                    barycentric="delaunay-xy", bilinear="fixed-grid-xy", pca="weighted-residual"
                ),
                shape=list(self.map.shape),
            ),
            intervals=offsets,
            descriptors=descriptors,
            sample_rate=rate,
            channels=driver.channels,
            source_rate=sr,
            latent_dim=driver.latent_dim,
            frame_rate_hz=driver.frame_rate_hz,
        )
        self.fade = (0.5 - 0.5 * np.cos(np.linspace(0, np.pi, 480)))[:, None]
        self.reset()

    def reset(self):
        self.codec.reset_state()
        self.rng = np.random.default_rng(self.req["seed"])
        self.cursor = None
        self.phase = 0.0
        self.cache = OrderedDict()
        self.cache_size = 0
        self.hits = 0
        self.walk = np.zeros(4)
        self.tail = np.zeros((480, 2))

    def pull(self, c, i):
        if i == 0:
            self.reset()
        center = np.array(c["coords"], float)
        phase = self.phase
        self.phase = (self.phase + 0.04 * 2 * math.pi * c["speed"]) % (2 * math.pi)
        if c["orbit"] == "circle":
            center[:2] += c["radius"] * np.array([math.cos(phase), math.sin(phase)])
        if c["orbit"] == "lissajous":
            center += c["radius"] * np.sin(phase * np.array([2, 3, 5, 7]) + np.array([0, 1, 0, 1]))
        if c["orbit"] == "walk":
            self.walk = np.clip(self.walk + self.rng.normal(0, c["speed"] * 0.05, 4), -1, 1)
            center += c["radius"] * self.walk
        center = np.clip(center + self.rng.normal(0, c["jitter"], 4), -1, 1)
        inertia = c.get("inertia", 0.65)
        self.cursor = (
            center if self.cursor is None else self.cursor + (center - self.cursor) * (1 - inertia)
        )
        method = c["interpolation"]
        dims = 2 if method in ("barycentric", "bilinear") else 4
        key = (method, self.cursor[: min(dims, len(self.map.ranges))].tobytes())
        if key in self.cache:
            self.hits += 1
            self.cache.move_to_end(key)
            y, grain = self.cache[key]
        else:
            z, grain = self.map.inverse(self.cursor, method)
            y = self.codec.decode_chunk(z)
            if self.codec.driver_id == "same_s_mlx":
                y = y[: round(self.rate * self.req["window_ms"] / 1000)]
            if not len(y) or not np.isfinite(y).all():
                raise ValueError("Empty grain")
            y = resample(np.broadcast_to(y, (len(y), 2)), self.rate, 48000)
            if not self.codec.supports_streaming and y.nbytes <= 16 * 1024**2:
                while self.cache and (
                    self.cache_size + y.nbytes > 16 * 1024**2 or len(self.cache) >= 8
                ):
                    self.cache_size -= self.cache.popitem(last=False)[1][0].nbytes
                self.cache[key] = (y, grain)
                self.cache_size += y.nbytes
        if self.codec.supports_streaming:
            if len(y) != 1920:
                raise ValueError("Unqualified stateful packet")
            output = y
        else:
            pos = (i * 1920) % len(y)
            block = y[(pos + np.arange(2400)) % len(y)]
            output = block[:1920].copy()
            output[:480] = output[:480] * self.fade + self.tail * (1 - self.fade)
            self.tail = block[1920:]
        return output, dict(active_grain=grain, position=self.cursor.tolist(), cache_hits=self.hits)
