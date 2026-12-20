"""AI super-resolution (Real-ESRGAN realesr-general-x4v3) murni numpy.

Bobot disimpan di file .npz (diekspor dari ONNX resmi hasil konversi).
Arsitektur SRVGGNetCompact: 34 Conv 3x3, 33 PReLU, lalu DepthToSpace(4, CRD)
ditambah input yang diperbesar 4x (nearest). Hanya butuh numpy.
"""
import numpy as np

MODEL_SCALE = 4
TILE = 192
PAD = 16

_net = None
_net_path = None


def load(path):
    global _net, _net_path
    if _net is not None and _net_path == path:
        return _net
    z = np.load(path)
    n = sum(1 for k in z.files if k.startswith("w"))
    _net = {
        "w": [np.ascontiguousarray(z["w%d" % i]) for i in range(n)],
        "b": [np.ascontiguousarray(z["b%d" % i]) for i in range(n)],
        "p": [np.ascontiguousarray(z["p%d" % i]) for i in range(n - 1)],
    }
    _net_path = path
    return _net


def _conv(src, w, b, acc, tmp, N, Wp):
    """Konvolusi 3x3 tanpa salinan memori: src adalah array ter-pad yang
    diratakan (Hp*Wp, Cin); tiap pergeseran (dy, dx) cukup irisan bersebelahan."""
    first = True
    a = acc[:N]
    for dy in range(3):
        for dx in range(3):
            off = dy * Wp + dx
            s = src[off:off + N]
            if first:
                np.matmul(s, w[dy, dx], out=a)
                first = False
            else:
                t = tmp[:N, :a.shape[1]]
                np.matmul(s, w[dy, dx], out=t)
                a += t
    a += b


def forward(net, x):
    """x: float32 (H, W, 3) rentang 0..1. Hasil float32 (4H, 4W, 3)."""
    H, W, _ = x.shape
    Hp, Wp = H + 2, W + 2
    N = (H - 1) * Wp + W
    ws, bs, ps = net["w"], net["b"], net["p"]
    last = len(ws) - 1
    feat = ws[0].shape[3]
    xin = np.zeros((Hp, Wp, 3), dtype=np.float32)
    xin[1:H + 1, 1:W + 1] = x
    buf = np.zeros((Hp, Wp, feat), dtype=np.float32)
    acc = np.empty((H * Wp, feat), dtype=np.float32)
    tmp = np.empty((H * Wp, feat), dtype=np.float32)
    interior = buf[1:H + 1, 1:W + 1]
    src = xin.reshape(Hp * Wp, 3)
    bflat = buf.reshape(Hp * Wp, feat)
    accv = acc.reshape(H, Wp, feat)
    for i in range(last):
        _conv(src, ws[i], bs[i], acc, tmp, N, Wp)
        v = accv[:, :W]
        neg = np.minimum(v, 0.0)
        np.maximum(v, 0.0, out=interior)
        neg *= ps[i]
        interior += neg
        src = bflat
    cout = ws[last].shape[3]
    acc2 = np.empty((H * Wp, cout), dtype=np.float32)
    tmp2 = np.empty((H * Wp, cout), dtype=np.float32)
    _conv(src, ws[last], bs[last], acc2, tmp2, N, Wp)
    r = MODEL_SCALE
    y = acc2.reshape(H, Wp, cout)[:, :W]
    # DepthToSpace CRD: kanal = c*r*r + i*r + j
    y = y.reshape(H, W, 3, r, r).transpose(0, 3, 1, 4, 2).reshape(H * r, W * r, 3)
    y += np.repeat(np.repeat(x, r, axis=0), r, axis=1)
    return y


def upscale(rgb, factor, model_path, progress=None, cancelled=None):
    """rgb: uint8 (H, W, 3). factor: 1, 2 atau 4.
    Tiap tile diperbesar 4x lalu langsung diperkecil ke `factor` (rata-rata area)
    supaya memori kecil. Mengembalikan uint8 (H*factor, W*factor, 3),
    atau None kalau dibatalkan."""
    if factor not in (1, 2, 4):
        raise ValueError("factor harus 1, 2 atau 4")
    net = load(model_path)
    H, W, _ = rgb.shape
    mode = "reflect" if min(H, W) > PAD else "edge"
    padded = np.pad(rgb, ((PAD, PAD), (PAD, PAD), (0, 0)), mode=mode)
    out = np.empty((H * factor, W * factor, 3), dtype=np.uint8)
    k = MODEL_SCALE // factor
    ys = list(range(0, H, TILE))
    xs = list(range(0, W, TILE))
    total = len(ys) * len(xs)
    done = 0
    for y in ys:
        th = min(TILE, H - y)
        for x in xs:
            if cancelled and cancelled():
                return None
            tw = min(TILE, W - x)
            patch = padded[y:y + th + 2 * PAD, x:x + tw + 2 * PAD].astype(np.float32) / 255.0
            res = forward(net, patch)
            c = MODEL_SCALE * PAD
            res = res[c:c + MODEL_SCALE * th, c:c + MODEL_SCALE * tw]
            np.clip(res, 0.0, 1.0, out=res)
            if k > 1:
                res = res.reshape(th * factor, k, tw * factor, k, 3).mean(axis=(1, 3))
            out[y * factor:(y + th) * factor, x * factor:(x + tw) * factor] = np.rint(res * 255.0).astype(np.uint8)
            done += 1
            if progress:
                progress(done / total)
    return out
