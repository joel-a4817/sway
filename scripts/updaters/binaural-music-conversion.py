#!/usr/bin/env python3
"""Portable Binaural Playlist Conversion using Demucs + MuS3D (psychoacoustically tuned 360° 3D stereo zones, repo-driven taxonomy, continuous spherical HRIR interpolation, timed P0135 SOFA) and ALAC output."""

import argparse
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import termios
import tty
import warnings
from math import gcd
from pathlib import Path

warnings.filterwarnings('ignore', category=UserWarning)
warnings.filterwarnings('ignore', category=FutureWarning)
warnings.filterwarnings('ignore', category=SyntaxWarning)


def detect_physical_cores() -> int:
    """Dynamically detect physical CPU cores across Linux/macOS/Windows without hardcoding."""
    try:
        core_ids = set()
        for cpu_dir in Path('/sys/devices/system/cpu').glob('cpu[0-9]*'):
            pkg_file = cpu_dir / 'topology/physical_package_id'
            core_file = cpu_dir / 'topology/core_id'
            if pkg_file.is_file() and core_file.is_file():
                core_ids.add((pkg_file.read_text().strip(), core_file.read_text().strip()))
        if core_ids:
            return max(1, len(core_ids))
    except Exception:
        pass
    try:
        import psutil
        phys = psutil.cpu_count(logical=False)
        if phys:
            return max(1, int(phys))
    except Exception:
        pass
    logical = os.cpu_count() or 2
    return max(1, logical // 2 if logical >= 4 else logical)


def configure_environment():
    """Dynamically configure user/Nix paths, physical CPU thread count, and SSL CA certificates."""
    user = os.environ.get('USER') or getpass.getuser()
    extra_paths = [
        str(Path.home() / '.local/bin'),
        str(Path.home() / '.local/share/uv/tools/demucs/bin'),
        str(Path.home() / '.nix-profile/bin'),
        f'/etc/profiles/per-user/{user}/bin',
        '/run/current-system/sw/bin',
        '/opt/homebrew/bin',
        '/usr/local/bin',
    ]
    existing = os.environ.get('PATH', '').split(':')
    os.environ['PATH'] = ':'.join(dict.fromkeys(p for p in extra_paths + existing if p and Path(p).is_dir()))

    threads = str(detect_physical_cores())
    os.environ.setdefault('OMP_NUM_THREADS', threads)
    os.environ.setdefault('MKL_NUM_THREADS', threads)
    os.environ.setdefault('OPENBLAS_NUM_THREADS', threads)

    if not (os.environ.get('SSL_CERT_FILE') and Path(os.environ['SSL_CERT_FILE']).is_file()):
        candidates = [
            '/etc/ssl/certs/ca-bundle.crt',
            '/etc/ssl/certs/ca-certificates.crt',
            '/etc/pki/tls/certs/ca-bundle.crt',
            '/etc/ssl/cert.pem',
        ]
        for c in candidates:
            if Path(c).is_file():
                os.environ['SSL_CERT_FILE'] = c
                os.environ.setdefault('REQUESTS_CA_BUNDLE', c)
                break
        else:
            try:
                import certifi
                os.environ['SSL_CERT_FILE'] = certifi.where()
                os.environ.setdefault('REQUESTS_CA_BUNDLE', certifi.where())
            except ImportError:
                pass


configure_environment()


def find_mus3d_dir() -> Path:
    """Dynamically locate the MuS3D repository on any machine."""
    env_dir = os.environ.get('MUS3D_DIR')
    if env_dir:
        p = Path(env_dir).expanduser()
        if p.is_dir():
            return p
    home = Path.home()
    candidates = [
        home / 'Mus3D',
        home / 'mus3d',
        home / 'src/Mus3D',
        home / 'repos/Mus3D',
        home / 'projects/Mus3D',
        Path.cwd() / 'Mus3D',
        Path.cwd(),
    ]
    for c in candidates:
        if (c / 'src/inference.py').is_file() or (c / 'pyproject.toml').is_file():
            return c
    return home / 'Mus3D'


def ensure_runtime_python():
    """
    If invoked with a bare system Python lacking h5py/numpy/scipy/soundfile,
    transparently re-exec using an environment that has them (Mus3D venv or demucs uv tool).
    """
    try:
        import h5py  # noqa: F401
        import numpy  # noqa: F401
        import scipy  # noqa: F401
        import soundfile  # noqa: F401
        return
    except ImportError:
        pass

    if os.environ.get('_BINAURAL_REEXEC') == '1':
        raise RuntimeError('Required Python packages (h5py, numpy, scipy, soundfile) not found in any environment.')

    mus3d_dir = find_mus3d_dir()
    py_candidates = [
        mus3d_dir / '.venv/bin/python',
        Path.home() / '.local/share/uv/tools/demucs/bin/python',
    ]
    env = os.environ.copy()
    env['_BINAURAL_REEXEC'] = '1'
    for py in py_candidates:
        if py.is_file():
            os.execve(str(py), [str(py), *sys.argv], env)

    if shutil.which('uv') and mus3d_dir.is_dir():
        os.execvpe('uv', ['uv', 'run', '--no-sync', '--project', str(mus3d_dir), 'python', *sys.argv], env)

    raise RuntimeError('Could not locate a Python environment with h5py, numpy, scipy, and soundfile.')


ensure_runtime_python()

import h5py
import numpy as np
import soundfile as sf
from scipy.signal import fftconvolve, resample_poly
from scipy.spatial import ConvexHull, cKDTree

MUSIC = Path(os.environ.get('BINAURAL_MUSIC_DIR', str(Path.home() / 'Music'))).expanduser()
DEMUCS_ROOT = Path(os.environ.get('BINAURAL_STEMS_DIR', str(Path.home() / 'separated'))).expanduser()
MUS3D_DIR = find_mus3d_dir()
DEMUCS_MODEL = os.environ.get('DEMUCS_MODEL', 'htdemucs')
EXTS = {'.m4a', '.aac', '.mp3', '.flac', '.wav', '.ogg', '.opus'}

# Core 3D zones: (center_azimuth_deg, stereo_width_deg, elevation_deg, distance_m)
# Positive azimuth = listener's left, 0 = front, +-180 = rear.
# Drums sit slightly off-axis (+162° with 84° spread -> -156° to +120°) to avoid
# dead-180° cone-of-confusion internalization while enveloping the rear half of the room.
CORE_STAGE = {
    'vocals': (0.0, 14.0, 4.0, 2.0),       # Front-center, eye-level, intimate focus
    'drums': (162.0, 84.0, -5.0, 3.0),     # Wide rear surround arc (-156° to +120°), grounded
    'bass': (36.0, 16.0, -10.0, 2.55),     # Front-left low-end anchor
}

SPEED = 343.0
DEFAULT_SOFA = Path.home() / 'Documents/prefs/audio/P0135/HRTF/HRTF/96kHz/P0135_FreeFieldComp_96kHz.sofa'
SILENCE_DBFS = -55.0

MUS3D_WORKER_CODE = 'import warnings\nwarnings.filterwarnings("ignore", category=UserWarning)\nwarnings.filterwarnings("ignore", category=FutureWarning)\nwarnings.filterwarnings("ignore", category=SyntaxWarning)\n\nimport contextlib\nimport io\nimport json\nimport os\nimport re\nimport sys\nimport time\nfrom pathlib import Path\n\n\ndef detect_physical_cores() -> int:\n    """Dynamically detect physical CPU cores across Linux/macOS/Windows without hardcoding."""\n    try:\n        core_ids = set()\n        for cpu_dir in Path("/sys/devices/system/cpu").glob("cpu[0-9]*"):\n            pkg_file = cpu_dir / "topology/physical_package_id"\n            core_file = cpu_dir / "topology/core_id"\n            if pkg_file.is_file() and core_file.is_file():\n                core_ids.add((pkg_file.read_text().strip(), core_file.read_text().strip()))\n        if core_ids:\n            return max(1, len(core_ids))\n    except Exception:\n        pass\n    try:\n        import psutil\n        phys = psutil.cpu_count(logical=False)\n        if phys:\n            return max(1, int(phys))\n    except Exception:\n        pass\n    logical = os.cpu_count() or 2\n    return max(1, logical // 2 if logical >= 4 else logical)\n\n\nNUM_THREADS = detect_physical_cores()\nos.environ.setdefault("OMP_NUM_THREADS", str(NUM_THREADS))\nos.environ.setdefault("MKL_NUM_THREADS", str(NUM_THREADS))\n\ntry:\n    import certifi\n    os.environ.setdefault("SSL_CERT_FILE", certifi.where())\n    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())\nexcept Exception:\n    pass\n\nimport numpy as np\nimport soundfile as sf\nimport torch\nimport torchaudio\n\ntorch.set_num_threads(NUM_THREADS)\n\nREPO_ROOT = Path(__file__).resolve().parent\nsys.path.insert(0, str(REPO_ROOT / "src"))\n\nfrom source_embedding_generator import protocol\nfrom source_embedding_generator.separator_io import load_separator, load_seg\nfrom classifiers.stem_classifier import StemClassifier\nfrom utils.torch_common import set_seed\n\nSAMPLE_RATE = 44100\nCHUNK_SEC = 10.0\nOVERLAP_SEC = 1.0\n\n\ndef slug(name: str) -> str:\n    keep = [c if (c.isalnum() or c in "-_") else "_" for c in name]\n    return "".join(keep).strip("_").replace("__", "_") or "source"\n\n\ndef resolve_repo_bleed_map(clf) -> dict[str, str]:\n    core_groups = {"vocals", "drums", "bass"}\n    bleed_map: dict[str, str] = {}\n\n    raw_labels = []\n    for attr_name in ("classes_", "labels", "track_names", "stem_names", "names", "class_names"):\n        val = getattr(clf, attr_name, None)\n        if isinstance(val, (list, tuple, np.ndarray)):\n            raw_labels.extend(str(x) for x in val)\n        elif isinstance(val, dict):\n            raw_labels.extend(str(k) for k in val.keys())\n            raw_labels.extend(str(v) for v in val.values())\n\n    for obj in (clf, protocol):\n        for attr_name in dir(obj):\n            if any(k in attr_name.lower() for k in ("track_to_stem", "stem_to_track", "taxonomy", "hierarchy", "groups", "stem_map")):\n                mapping = getattr(obj, attr_name, None)\n                if isinstance(mapping, dict):\n                    for k, v in mapping.items():\n                        ks, vs = slug(str(k)), slug(str(v))\n                        if vs in core_groups:\n                            bleed_map[ks] = vs\n                        elif ks in core_groups and isinstance(v, (list, tuple, set)):\n                            for item in v:\n                                bleed_map[slug(str(item))] = ks\n\n    for sub in ("src", "dataset", "configs"):\n        base_dir = REPO_ROOT / sub\n        if not base_dir.is_dir():\n            continue\n        for fpath in base_dir.rglob("*"):\n            if fpath.suffix not in (".json", ".py", ".yaml", ".yml") or fpath.stat().st_size > 512_000:\n                continue\n            try:\n                text = fpath.read_text(encoding="utf-8", errors="ignore")\n            except Exception:\n                continue\n            if fpath.suffix == ".json":\n                try:\n                    data = json.loads(text)\n                    if isinstance(data, dict):\n                        for k, v in data.items():\n                            ks = slug(str(k))\n                            if ks in core_groups and isinstance(v, list):\n                                for item in v:\n                                    bleed_map[slug(str(item))] = ks\n                            elif isinstance(v, str) and slug(v) in core_groups:\n                                bleed_map[ks] = slug(v)\n                except Exception:\n                    pass\n            elif fpath.suffix == ".py" and any(w in text for w in ("vocals", "drums", "bass")):\n                for grp in core_groups:\n                    for m in re.finditer(rf"""[\'"]{grp}[\'"]\\s*:\\s*\\[([^\\]]+)\\]""", text, re.IGNORECASE):\n                        for item in re.findall(r"""[\'"]([^\'"]+)[\'"]""", m.group(1)):\n                            bleed_map[slug(item)] = grp\n                    for m in re.finditer(rf"""[\'"]([^\'"]+)[\'"]\\s*:\\s*[\'"]{grp}[\'"]""", text, re.IGNORECASE):\n                        bleed_map[slug(m.group(1))] = grp\n\n    for lbl in raw_labels:\n        s = slug(lbl)\n        if s in bleed_map:\n            continue\n        if s in core_groups:\n            bleed_map[s] = s\n        elif any(k in s for k in ("vocal", "singer", "choir", "voice", "speech", "rap")):\n            bleed_map[s] = "vocals"\n        elif any(k in s for k in ("drum", "kick", "snare", "cymbal", "hi_hat", "hihat", "overhead", "tom")):\n            bleed_map[s] = "drums"\n        elif s.startswith("bass_") or s.endswith("_bass") or s in ("bass", "contrabass"):\n            bleed_map[s] = "bass"\n\n    return bleed_map\n\n\n@torch.no_grad()\ndef main():\n    other_wav = Path(sys.argv[1])\n    out_dir = Path(sys.argv[2])\n    out_dir.mkdir(parents=True, exist_ok=True)\n\n    ckpts = REPO_ROOT / "checkpoints"\n    if torch.cuda.is_available():\n        device = "cuda"\n        hw_desc = f"CUDA ({torch.cuda.get_device_name(0)})"\n    elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():\n        device = "mps"\n        hw_desc = "Apple MPS"\n    else:\n        device = "cpu"\n        hw_desc = f"CPU ({NUM_THREADS} threads)"\n\n    t0 = time.time()\n    print(f"  [MuS3D] Loading models on {hw_desc}...", end="", flush=True)\n    with contextlib.redirect_stdout(io.StringIO()):\n        seg = load_seg(str(ckpts / "SEG_mixemb"), device=device, use_ema=False)\n        seg.separator = load_separator(str(ckpts / "BS-Locoformer_query"), device=device, use_ema=False)\n        seg.sep_steps = None\n        seg.sep_churn = 0.0\n        clf = StemClassifier.load(str(ckpts / "classifiers/stem_classifier_pcatrain.pkl"))\n        clf.check_basis(seg)\n    bleed_map = resolve_repo_bleed_map(clf)\n    print(f" done ({time.time() - t0:.1f}s)", flush=True)\n\n    data, sr = sf.read(str(other_wav), dtype="float32", always_2d=True)\n    wav = torch.from_numpy(data.T)\n    if sr != SAMPLE_RATE:\n        wav = torchaudio.functional.resample(wav, sr, SAMPLE_RATE)\n    wav = wav[:2] if wav.shape[0] >= 2 else wav.repeat(2, 1)\n\n    total_samples = wav.shape[-1]\n    chunk_samples = int(CHUNK_SEC * SAMPLE_RATE)\n    ov_samples = int(OVERLAP_SEC * SAMPLE_RATE)\n    hop_samples = chunk_samples - ov_samples\n\n    mono_full = wav.mean(0, keepdim=True)\n    if total_samples <= chunk_samples:\n        disc_seg = torch.nn.functional.pad(mono_full, (0, chunk_samples - total_samples))\n    else:\n        energies = mono_full.squeeze(0).unfold(0, chunk_samples, hop_samples).pow(2).mean(dim=1)\n        best_idx = int(torch.argmax(energies).item())\n        start_i = best_idx * hop_samples\n        disc_seg = mono_full[:, start_i:start_i + chunk_samples]\n\n    t1 = time.time()\n    print("  [MuS3D] Discovering instruments...", end="", flush=True)\n    set_seed(42)\n    with contextlib.redirect_stdout(io.StringIO()):\n        run = seg.inference(\n            disc_seg.unsqueeze(0).to(device),\n            level=protocol.LEVEL_TRACK,\n            max_steps=8,\n            steps=24,\n            churn=0.1,\n            audio=False,\n        )\n\n    raw_names = list(clf.predict(run["emb"], "track"))\n    if not raw_names or run["n"] == 0:\n        print(f" none found ({time.time() - t1:.1f}s)", flush=True)\n        (out_dir / "manifest.json").write_text(json.dumps([]))\n        return\n\n    counts = {}\n    names = []\n    base_slugs = []\n    for nm in raw_names:\n        s = slug(nm)\n        base_slugs.append(s)\n        counts[s] = counts.get(s, 0) + 1\n        names.append(s if counts[s] == 1 else f"{s}_{counts[s]}")\n\n    num_sources = len(names)\n    print(f" found {num_sources}: {\', \'.join(names)} ({time.time() - t1:.1f}s)", flush=True)\n\n    accum = np.zeros((num_sources, 2, total_samples), dtype=np.float64)\n    weights = np.zeros(total_samples, dtype=np.float64)\n\n    starts = list(range(0, max(1, total_samples - chunk_samples + 1), hop_samples))\n    if starts[-1] + chunk_samples < total_samples:\n        starts.append(max(0, total_samples - chunk_samples))\n\n    total_chunks = len(starts)\n    t2 = time.time()\n    for idx, s_idx in enumerate(starts):\n        c_start = time.time()\n        e_idx = min(total_samples, s_idx + chunk_samples)\n        seg_len = e_idx - s_idx\n        chunk = wav[:, s_idx:e_idx]\n        if seg_len < chunk_samples:\n            chunk = torch.nn.functional.pad(chunk, (0, chunk_samples - seg_len))\n\n        with contextlib.redirect_stdout(io.StringIO()):\n            audio = seg.separate(chunk.unsqueeze(0).to(device), run)\n        est = audio["est"][:, :, :seg_len].detach().float().cpu().numpy()\n\n        win = np.ones(seg_len, dtype=np.float64)\n        if idx > 0 and ov_samples > 0:\n            fi = min(ov_samples, seg_len)\n            win[:fi] *= 0.5 * (1.0 - np.cos(np.pi * np.arange(fi) / fi))\n        if idx < total_chunks - 1 and ov_samples > 0:\n            fo = min(ov_samples, seg_len)\n            win[-fo:] *= 0.5 * (1.0 + np.cos(np.pi * np.arange(fo) / fo))\n\n        accum[:, :, s_idx:e_idx] += est * win[None, None, :]\n        weights[s_idx:e_idx] += win\n\n        elapsed = time.time() - t2\n        eta = (elapsed / (idx + 1)) * (total_chunks - (idx + 1))\n        print(\n            f"\\r  [MuS3D] Separating: chunk {idx + 1}/{total_chunks} "\n            f"({time.time() - c_start:.1f}s/chunk, ETA {eta:.0f}s)   ",\n            end="",\n            flush=True,\n        )\n    print(f"\\n  [MuS3D] Separation complete in {time.time() - t2:.1f}s", flush=True)\n\n    valid = weights > 1e-8\n    accum[:, :, valid] /= weights[None, None, valid]\n\n    manifest = []\n    for i, nm in enumerate(names):\n        base_s = base_slugs[i]\n        bleed_target = bleed_map.get(base_s)\n        if bleed_target is None:\n            if any(k in base_s for k in ("vocal", "singer", "choir", "voice", "speech", "rap")):\n                bleed_target = "vocals"\n            elif any(k in base_s for k in ("drum", "kick", "snare", "cymbal", "hi_hat", "hihat", "overhead", "tom")):\n                bleed_target = "drums"\n            elif base_s.startswith("bass_") or base_s.endswith("_bass") or base_s in ("bass", "contrabass"):\n                bleed_target = "bass"\n\n        out_path = out_dir / f"{nm}.wav"\n        sf.write(str(out_path), accum[i].T, SAMPLE_RATE, format="WAV", subtype="PCM_24")\n        manifest.append({\n            "name": nm,\n            "base_label": base_s,\n            "bleed_target": bleed_target,\n            "path": str(out_path),\n        })\n\n    (out_dir / "manifest.json").write_text(json.dumps(manifest))\n\n\nif __name__ == "__main__":\n    main()\n'


def pause_before_close(prompt='Press any key to close...'):
    """Equivalent to bash `read -n 1 -rsp` so popup terminals stay open until a key is pressed."""
    if not sys.stdin.isatty():
        return
    try:
        print(f'\n{prompt}', end='', flush=True)
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        print()
    except Exception:
        pass


def wrap_deg(deg):
    """Normalize any angle in degrees into [-180.0, 180.0]."""
    return float(((deg + 180.0) % 360.0) - 180.0)


def attr(obj, key, default=''):
    v = obj.attrs.get(key, default)
    if isinstance(v, np.ndarray):
        v = v.reshape(-1)[0] if v.size else default
    if isinstance(v, bytes):
        v = v.decode('utf-8', 'replace')
    return str(v)


class SphericalHRIRInterpolator:
    """Continuous barycentric interpolation on any closed 4-pi SOFA spherical mesh."""

    def __init__(self, dirs):
        self.dirs = np.asarray(dirs, dtype=np.float64)
        hull = ConvexHull(self.dirs)
        if not np.all(hull.equations[:, -1] < -1e-10):
            raise RuntimeError('SOFA directions do not enclose the origin')
        self.faces = hull.simplices
        tri = self.dirs[self.faces]
        self.inv = np.linalg.inv(np.transpose(tri, (0, 2, 1)))
        centers = tri.sum(axis=1)
        centers /= np.linalg.norm(centers, axis=1, keepdims=True)
        self.tree = cKDTree(centers)
        a, b, c = tri[:, 0], tri[:, 1], tri[:, 2]
        area = 2.0 * np.arctan2(
            np.abs(np.einsum('ij,ij->i', a, np.cross(b, c))),
            1.0 + np.einsum('ij,ij->i', a, b) + np.einsum('ij,ij->i', b, c) + np.einsum('ij,ij->i', c, a),
        )
        if not np.isclose(area.sum(), 4.0 * np.pi, rtol=1e-7):
            raise RuntimeError('SOFA angular mesh does not cover 4pi')

    def query(self, direction):
        d = np.asarray(direction, dtype=np.float64)
        d /= np.linalg.norm(d)
        k = min(32, len(self.faces))
        cands = np.atleast_1d(self.tree.query(d, k=k)[1])
        lam = np.einsum('kij,j->ki', self.inv[cands], d)
        score = lam.min(axis=1)
        j = int(np.argmax(score))
        if score[j] < -1e-9:
            lam = np.einsum('kij,j->ki', self.inv, d)
            score = lam.min(axis=1)
            j = int(np.argmax(score))
            chosen = j
        else:
            chosen = int(cands[j])
        w = np.maximum(lam[j], 0.0)
        if w.sum() <= 0:
            raise RuntimeError('Could not locate direction in SOFA spherical mesh')
        w /= w.sum()
        return self.faces[chosen], w


def load_sofa(path):
    if not path.is_file():
        raise RuntimeError(f'SOFA not found: {path}')
    with h5py.File(path, 'r') as f:
        if attr(f, 'SOFAConventions') != 'SimpleFreeFieldHRIR':
            raise RuntimeError('Requires a SimpleFreeFieldHRIR SOFA file')
        descriptor = ' '.join([path.name] + [attr(f, k) for k in ('Title', 'Comment', 'History')]).lower()
        is_minphase = any(t in descriptor for t in ('minphase', 'minimum phase', 'minimum-phase'))
        if is_minphase:
            print('NOTE: Minimum-phase SOFA detected: using approximate spherical-head ITDs.')
        ir = np.asarray(f['Data.IR'], dtype=np.float64)
        fs_values = np.asarray(f['Data.SamplingRate'], dtype=float).ravel()
        if not len(fs_values) or not np.allclose(fs_values, fs_values[0]):
            raise RuntimeError('Variable SOFA sample rates unsupported')
        fs = int(round(float(fs_values[0])))
        posds = f['SourcePosition']
        pos = np.asarray(posds, dtype=float)
        if pos.ndim == 3 and pos.shape[-1] == 1:
            pos = pos[..., 0]
        if pos.ndim != 2 or pos.shape[1] != 3 or ir.ndim != 3 or ir.shape[0] != len(pos) or ir.shape[1] != 2:
            raise RuntimeError('Unsupported SOFA dimensions')
        typ = attr(posds, 'Type').lower()
        units = attr(posds, 'Units').lower()
        if typ == 'spherical':
            a, e = pos[:, 0], pos[:, 1]
            if 'degree' in units:
                a, e = np.deg2rad(a), np.deg2rad(e)
            elif 'radian' not in units:
                raise RuntimeError('Unrecognized SOFA angular units')
            dirs = np.column_stack((np.cos(e) * np.cos(a), np.cos(e) * np.sin(a), np.sin(e)))
        elif typ == 'cartesian':
            dirs = pos / np.linalg.norm(pos, axis=1)[:, None]
        else:
            raise RuntimeError('Unrecognized SOFA source coordinate type')
        delays = np.asarray(f['Data.Delay'], dtype=float) if 'Data.Delay' in f else np.zeros((1, 2))
        delay_units = attr(f['Data.Delay'], 'Units', 'samples').lower() if 'Data.Delay' in f else 'samples'
        if delays.shape == (2,):
            delays = delays[None, :]
        if delays.shape == (1, 2):
            delays = np.repeat(delays, len(ir), axis=0)
        if delays.shape != (len(ir), 2) or not np.isfinite(delays).all() or np.any(delays < 0):
            raise RuntimeError('Unsupported or invalid Data.Delay')
        if 'second' in delay_units:
            delays = delays * fs
        elif 'sample' not in delay_units:
            raise RuntimeError(f'Unrecognized Data.Delay units: {delay_units}')
        if not np.isfinite(ir).all() or not np.any(ir):
            raise RuntimeError('Invalid SOFA impulse responses')
        delays = delays - delays.min()
        if is_minphase and np.allclose(delays[:, 0], delays[:, 1]) and np.allclose(delays, delays[0]):
            print('NOTE: SOFA Data.Delay is constant; directional timing approximated.')
        interp = SphericalHRIRInterpolator(dirs)
        return ir, fs, interp, delays, is_minphase


def apply_fractional_delay(sig, delay_samples):
    """Apply exact integer + 33-tap Kaiser-sinc fractional delay with fixed 16-sample latency."""
    whole = int(np.floor(delay_samples))
    frac = float(delay_samples - whole)
    if frac > 1e-8:
        n = np.arange(-16, 17, dtype=float)
        kernel = np.sinc(n - frac) * np.kaiser(len(n), 8)
        kernel /= kernel.sum()
        h = np.convolve(sig, kernel, mode='full')
        return np.pad(h, (whole, 0))
    return np.pad(sig, (whole + 16, 16))


def directional_hrir(ir, interp, delays, fs, az, el, is_minphase):
    """
    Compute binaural HRIR pair for (az, el) using barycentric interpolation
    across the enclosing SOFA spherical triangle, preserving per-vertex arrival delays.
    """
    a, e = np.deg2rad([az, el])
    d = np.array([np.cos(e) * np.cos(a), np.cos(e) * np.sin(a), np.sin(e)])
    verts, weights = interp.query(d)

    if is_minphase:
        angle = np.deg2rad(wrap_deg(az))
        side = abs(angle)
        head_radius = 0.0875
        itd = head_radius / SPEED * (side + np.sin(side))
        lag = itd * fs
        minphase_pair = (0.0, lag) if angle >= 0 else (lag, 0.0)

    output = []
    for ear in range(2):
        ear_ir = None
        for v_idx, w in zip(verts, weights):
            if w <= 1e-9:
                continue
            delay = float(minphase_pair[ear]) if is_minphase else float(delays[v_idx, ear])
            h_v = apply_fractional_delay(ir[v_idx, ear], delay) * float(w)
            if ear_ir is None:
                ear_ir = h_v
            else:
                if len(h_v) > len(ear_ir):
                    ear_ir = np.pad(ear_ir, (0, len(h_v) - len(ear_ir)))
                elif len(h_v) < len(ear_ir):
                    h_v = np.pad(h_v, (0, len(ear_ir) - len(h_v)))
                ear_ir += h_v
        output.append(ear_ir)
    return output


def has_audio(stereo_signal, threshold_db=SILENCE_DBFS):
    if stereo_signal.size == 0:
        return False
    rms = np.sqrt(np.mean(np.square(stereo_signal)))
    if rms <= 1e-12:
        return False
    db = 20.0 * np.log10(rms)
    return db > threshold_db


def align_and_add_bleed(core_stereo, bleed_stereo):
    """
    Sample-align and sum a MuS3D bleed stem back into its parent Demucs stem
    so all audio energy is reunited in the same 3D spatial zone without phase mismatch.
    """
    n_core = len(core_stereo)
    n_bleed = len(bleed_stereo)
    if n_bleed < n_core:
        bleed_stereo = np.pad(bleed_stereo, ((0, n_core - n_bleed), (0, 0)))
    elif n_bleed > n_core:
        bleed_stereo = bleed_stereo[:n_core]
    return core_stereo + bleed_stereo


def _zone_profile_for_instrument(stem_key):
    """
    Choose psychoacoustically tuned stereo width (deg), elevation (deg), and distance (m)
    based on the discovered instrument type while keeping elevations within [-10°, +22°]
    to avoid high-frequency pinna notch coloration on non-individualized HRTFs.
    """
    lbl = stem_key.lower()
    if any(k in lbl for k in ('pad', 'string', 'choir', 'organ', 'ambient', 'fx')):
        return 30.0, 18.0, 2.85   # Wide, elevated atmospheric bed
    if any(k in lbl for k in ('piano', 'keys', 'synth', 'harp')):
        return 22.0, 10.0, 2.55   # Medium-wide harmonic layer slightly above ear level
    if any(k in lbl for k in ('guitar', 'banjo', 'mandolin', 'ukulele', 'plucked')):
        return 18.0, 2.0, 2.40    # Focused, punchy ear-level instrument body
    if any(k in lbl for k in ('brass', 'flute', 'reed', 'wind', 'horn', 'sax')):
        return 16.0, 14.0, 2.65   # Crisp, slightly elevated horn/wind section
    if 'percussion' in lbl:
        return 26.0, 12.0, 2.75   # Elevated auxiliary percussion shimmer
    return 20.0, 6.0, 2.50


def build_dynamic_stage(active_core_names, discovered_names):
    """
    Distribute stems across a 360° spherical band arrangement with instrument-aware
    stereo widths, staggered elevations (-10° to +22°), and anti-masking spacing.
    """
    stage = {}
    for name in active_core_names:
        stage[name] = CORE_STAGE[name]

    n = len(discovered_names)
    if n == 0:
        return stage

    candidate_slots = [
        -38.0,   # Front-right (symmetrically balances bass at +36°)
        -85.0,   # Direct right side
        85.0,    # Direct left side
        -122.0,  # Rear-right
        118.0,   # Rear-left (clear of drums arc)
        -62.0,   # Mid-front right
        62.0,    # Mid-front left
        -104.0,  # Mid-rear right
        102.0,   # Mid-rear left
        -22.0,   # Inner front-right
        138.0,   # Far rear-left
        -140.0,  # Far rear-right
    ]

    el_offsets = [0.0, 4.0, -6.0, 6.0, -4.0, 2.0]
    dist_offsets = [0.0, 0.15, -0.10, 0.20, -0.05]

    for idx, name in enumerate(discovered_names):
        if idx < len(candidate_slots):
            center_az = candidate_slots[idx]
        else:
            center_az = wrap_deg(-150.0 + (300.0 * idx / max(1, n)))

        base_w, base_el, base_dist = _zone_profile_for_instrument(name)
        el = float(np.clip(base_el + el_offsets[idx % len(el_offsets)], -10.0, 22.0))
        dist = float(np.clip(base_dist + dist_offsets[idx % len(dist_offsets)], 2.25, 3.15))
        stage[name] = (center_az, base_w, el, dist)

    return stage


def decode_audio(path, output):
    subprocess.run(
        ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
         '-i', str(path), '-vn', '-ac', '2', '-c:a', 'pcm_f32le', str(output)],
        check=True,
    )


def encode_alac_with_metadata(raw_wav, original_source, temp_m4a, target_fs):
    cmd = [
        'ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
        '-i', str(raw_wav),
        '-i', str(original_source),
        '-map', '0:a:0',
        '-map', '1:v?',
        '-map_metadata', '1',
        '-map_chapters', '1',
        '-c:a', 'alac',
        '-ar', str(target_fs),
        '-c:v', 'copy',
        '-disposition:v:0', 'attached_pic',
        str(temp_m4a),
    ]
    subprocess.run(cmd, check=True)


def run_mus3d_full_track(other_wav, mus3d_out_dir):
    if not MUS3D_DIR.is_dir():
        raise RuntimeError(f'MuS3D repository not found at {MUS3D_DIR} (set MUS3D_DIR if located elsewhere)')
    mus3d_out_dir.mkdir(parents=True, exist_ok=True)
    worker_path = MUS3D_DIR / '.binaural_mus3d_worker.py'
    worker_path.write_text(MUS3D_WORKER_CODE, encoding='utf-8')

    env = os.environ.copy()
    env['PYTHONWARNINGS'] = 'ignore::UserWarning,ignore::FutureWarning,ignore::SyntaxWarning'
    if 'SSL_CERT_FILE' in os.environ:
        env['SSL_CERT_FILE'] = os.environ['SSL_CERT_FILE']
        env['REQUESTS_CA_BUNDLE'] = os.environ['SSL_CERT_FILE']

    try:
        cmd = [
            'uv', 'run', '--no-sync', 'python', '-u',
            str(worker_path),
            str(other_wav.resolve()),
            str(mus3d_out_dir.resolve()),
        ]
        subprocess.run(cmd, cwd=str(MUS3D_DIR), env=env, check=True)
    finally:
        if worker_path.exists():
            worker_path.unlink()

    manifest_file = mus3d_out_dir / 'manifest.json'
    if not manifest_file.is_file():
        return []
    return json.loads(manifest_file.read_text(encoding='utf-8'))


def load_and_resample_stereo(wav_path, target_fs):
    """Load audio as [N, 2] float64 stereo and resample to target_fs without collapsing to mono."""
    data, rate = sf.read(wav_path, always_2d=True, dtype='float64')
    if data.shape[1] == 1:
        stereo = np.repeat(data, 2, axis=1)
    else:
        stereo = data[:, :2]
    if rate != target_fs:
        g = gcd(int(rate), target_fs)
        up, down = target_fs // g, int(rate) // g
        left = resample_poly(stereo[:, 0], up, down)
        right = resample_poly(stereo[:, 1], up, down)
        stereo = np.column_stack((left, right))
    return stereo


def convert_one(source, playlist, sofa, output_dir, keep_stems):
    ir, fs, interp, delays, is_minphase = sofa
    key = hashlib.sha256(str(source.resolve()).encode()).hexdigest()[:12]
    stem_name = re.sub(r'[^A-Za-z0-9_.-]+', '_', source.stem)[:70] + '_' + key
    demucs_dir = DEMUCS_ROOT / DEMUCS_MODEL / stem_name
    mus3d_dir = DEMUCS_ROOT / 'mus3d' / stem_name

    target = output_dir / (source.stem + '.m4a')
    if target.exists():
        print(f'Already exists, skipping: {target.name}')
        return target

    with tempfile.TemporaryDirectory(prefix='binaural-') as td:
        td_path = Path(td)
        wav = td_path / (stem_name + '.wav')
        decode_audio(source, wav)

        core_files = ['vocals.wav', 'drums.wav', 'bass.wav', 'other.wav']
        if not all((demucs_dir / f).exists() for f in core_files):
            print(f'Demucs (4-stem): {source.name}', flush=True)
            subprocess.run(['demucs', '-n', DEMUCS_MODEL, '-o', str(DEMUCS_ROOT), str(wav)], check=True)

        stems = {}
        active_core = []
        for name in CORE_STAGE:
            stereo = load_and_resample_stereo(demucs_dir / f'{name}.wav', fs)
            if has_audio(stereo):
                stems[name] = stereo
                active_core.append(name)
            else:
                print(f'  [Skip silent core stem]: {name}')

        other_stereo = load_and_resample_stereo(demucs_dir / 'other.wav', fs)
        discovered_names = []
        if has_audio(other_stereo):
            print(f'MuS3D (full-track discovery & separation): {source.name}', flush=True)
            entries = run_mus3d_full_track(demucs_dir / 'other.wav', mus3d_dir)
            merged_summary = []
            for item in entries:
                label = item['name']
                bleed_target = item.get('bleed_target')
                p = Path(item['path'])
                d_stereo = load_and_resample_stereo(p, fs)
                if not has_audio(d_stereo):
                    print(f'  [Skip silent MuS3D stem]: {label}')
                    continue

                if bleed_target is not None:
                    if bleed_target in stems:
                        stems[bleed_target] = align_and_add_bleed(stems[bleed_target], d_stereo)
                    else:
                        stems[bleed_target] = d_stereo
                        active_core.append(bleed_target)
                    merged_summary.append(f'{label} -> {bleed_target}')
                else:
                    unique_key = f'other_{label}'
                    stems[unique_key] = d_stereo
                    discovered_names.append(unique_key)

            if merged_summary:
                print('  [Merged bleed into core zones]:', ', '.join(merged_summary))

            if not discovered_names and not merged_summary:
                stems['other_fallback'] = other_stereo
                discovered_names.append('other_fallback')
        else:
            print('  [Skip silent core stem]: other')

        if not stems:
            raise RuntimeError(f'All separated stems were silent for {source.name}')

        song_stage = build_dynamic_stage(active_core, discovered_names)
        print('  3D Surround Zones:', ', '.join(
            f'{k} (az={v[0]:+.0f}°±{v[1]/2:.0f}°, el={v[2]:+.0f}°, d={v[3]:.2f}m)'
            for k, v in song_stage.items()
        ))

        min_distance = min(v[3] for v in song_stage.values())
        rendered = []

        for name, (center_az, width_deg, el, distance) in song_stage.items():
            stem_lr = stems[name]
            half_w = width_deg / 2.0
            if abs(wrap_deg(center_az)) > 90.0:
                az_left = wrap_deg(center_az - half_w)
                az_right = wrap_deg(center_az + half_w)
            else:
                az_left = wrap_deg(center_az + half_w)
                az_right = wrap_deg(center_az - half_w)

            sub_sources = [
                (stem_lr[:, 0], az_left, el, distance),
                (stem_lr[:, 1], az_right, el, distance),
            ]

            for ch_sig, sub_az, sub_el, sub_dist in sub_sources:
                hpair = directional_hrir(ir, interp, delays, fs, sub_az, sub_el, is_minphase)
                extra = int(round((sub_dist - min_distance) / SPEED * fs))
                gain = (min_distance / sub_dist) * 0.70710678
                for ear in range(2):
                    sig = fftconvolve(ch_sig, hpair[ear]) * gain
                    rendered.append((ear, extra, sig))

        total = max(extra + len(sig) for _, extra, sig in rendered)
        out = np.zeros((total, 2), dtype=np.float64)
        for ear, extra, sig in rendered:
            out[extra:extra + len(sig), ear] += sig

        peak = np.max(np.abs(out))
        if peak > 0.98:
            out *= 0.98 / peak

        temp_wav = td_path / 'render.wav'
        temp_m4a = td_path / 'render.m4a'
        sf.write(temp_wav, out, fs, format='WAV', subtype='PCM_24')
        encode_alac_with_metadata(temp_wav, source, temp_m4a, fs)

        output_dir.mkdir(parents=True, exist_ok=True)
        os.replace(temp_m4a, target)

    if not keep_stems:
        shutil.rmtree(demucs_dir, ignore_errors=True)
        shutil.rmtree(mus3d_dir, ignore_errors=True)

    print(f'Rendered (ALAC): {target}')
    return target


def audio_files(folder):
    return sorted(
        (p for p in folder.iterdir() if p.is_file() and not p.name.startswith('.') and p.suffix.lower() in EXTS),
        key=lambda p: [int(x) if x.isdigit() else x.lower() for x in re.split(r'(\d+)', p.name)],
    )


def select_folder():
    folders = sorted(
        (p for p in MUSIC.iterdir() if p.is_dir() and not p.name.startswith('.') and not p.name.endswith(' [Binaural]')),
        key=lambda p: p.name.lower(),
    )
    if not folders:
        raise RuntimeError(f'No source playlist folders in {MUSIC}')
    while True:
        print('\nBinaural Playlist Conversion\n\n[E] Exit')
        for i, p in enumerate(folders, 1):
            print(f'[{i}] {p.name}')
        print(f'[{len(folders) + 1}] Select all playlists')
        c = input('\nSelect playlist: ').strip()
        if c.lower() == 'e':
            sys.exit(0)
        if c.isdecimal() and 1 <= int(c) <= len(folders) + 1:
            return folders if int(c) == len(folders) + 1 else [folders[int(c) - 1]]
        print('Invalid playlist selection. Try again.')


def select_songs(folder):
    """Return a list of selected songs, or None if the user chooses [B] Back."""
    songs = audio_files(folder)
    if not songs:
        print(f'No songs in {folder.name}')
        return []
    while True:
        print(f'\n{folder.name}: select songs\n[A] Convert all songs\n[B] Back\n[E] Exit')
        for i, p in enumerate(songs, 1):
            print(f'[{i}] {p.name}')
        c = input('\nSelection (e.g. 1,2,3): ').strip()
        if c.lower() == 'e':
            sys.exit(0)
        if c.lower() == 'b':
            return None
        if c.lower() == 'a':
            return songs
        parts = [x.strip() for x in c.split(',')]
        if parts and all(x.isdecimal() and 1 <= int(x) <= len(songs) for x in parts):
            return [songs[i - 1] for i in sorted(set(map(int, parts)))]
        print('Invalid song selection. Try again.')


def write_playlist(folder):
    output_dir = MUSIC / (folder.name + ' [Binaural]')
    playlist = MUSIC / (folder.name + ' [Binaural].m3u')
    songs = audio_files(output_dir) if output_dir.exists() else []
    if not songs:
        return
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=MUSIC, prefix='.binaural-', delete=False) as f:
        tmp = Path(f.name)
        f.write('#EXTM3U\n')
        for p in songs:
            f.write(f'{output_dir.name}/{p.name}\n')
    os.replace(tmp, playlist)
    print(f'Playlist saved: {playlist}')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--sofa', type=Path, default=Path(os.environ.get('P0135_TIMED_SOFA', str(DEFAULT_SOFA))),
                    help='SOFA file path (defaults to P0135_FreeFieldComp_96kHz.sofa or P0135_TIMED_SOFA)')
    ap.add_argument('--delete-stems', action='store_true', help='Remove Demucs and MuS3D stems after successful render')
    args = ap.parse_args()
    for cmd in ('demucs', 'ffmpeg', 'uv'):
        if not shutil.which(cmd):
            raise RuntimeError(f'Missing executable: {cmd}')
    if not MUSIC.is_dir():
        raise RuntimeError(f'Missing music directory: {MUSIC}')
    sofa = load_sofa(args.sofa.expanduser())

    while True:
        folders = select_folder()
        went_back = False
        failures = 0
        for folder in folders:
            selected = select_songs(folder)
            if selected is None:
                went_back = True
                break
            outdir = MUSIC / (folder.name + ' [Binaural]')
            for source in selected:
                try:
                    convert_one(source, folder, sofa, outdir, not args.delete_stems)
                except Exception as e:
                    failures += 1
                    print(f'ERROR processing {source.name}: {e}', file=sys.stderr)
            write_playlist(folder)
        if not went_back:
            if failures:
                raise RuntimeError(f'{failures} song(s) failed; originals were not changed.')
            break


if __name__ == '__main__':
    exit_code = 0
    try:
        main()
    except SystemExit as e:
        exit_code = e.code if isinstance(e.code, int) else (1 if e.code else 0)
    except (RuntimeError, KeyboardInterrupt) as e:
        print(f'Error: {e}', file=sys.stderr)
        exit_code = 1
    finally:
        pause_before_close()
    sys.exit(exit_code)
