#!/usr/bin/env python3
"""Hybrid original-stereo-front binaural playlist conversion using Demucs + MuS3D (STFT spectral-projected residual reconstruction, studio band 3D stage, continuous spherical HRIR interpolation, timed P0135 SOFA) and ALAC output."""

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

def enforce_resource_scope():
    """Fail closed unless the whole conversion tree is inside a bounded cgroup."""
    if os.environ.get('_BINAURAL_RESOURCE_SCOPE') == '1':
        # A marker alone is not proof: require an actual cgroup v2 memory limit.
        try:
            cgroup = Path('/proc/self/cgroup').read_text().splitlines()
            relative = next(line.split(':', 2)[2] for line in cgroup if line.startswith('0::'))
            limit_file = Path('/sys/fs/cgroup') / relative.lstrip('/') / 'memory.max'
            if limit_file.read_text().strip().isdigit():
                return
        except (OSError, StopIteration):
            pass
        raise RuntimeError('Resource scope marker present but memory cgroup limit is not active')
    runner = shutil.which('systemd-run')
    if not runner:
        raise RuntimeError('systemd-run is required for safe resource limits on NixOS')
    try:
        mem_kib = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines()
                           if line.startswith('MemTotal:')))
    except (OSError, ValueError, StopIteration) as exc:
        raise RuntimeError('Cannot determine system RAM for safe limit') from exc
    # Leave at least 35% RAM for the desktop and other processes.
    memory_bytes = int(mem_kib * 1024 * 0.65)
    if memory_bytes < 3 * 1024**3:
        raise RuntimeError('Less than 3 GiB available under the 65% RAM safety budget')
    logical = os.cpu_count() or 2
    threads = max(1, logical // 2)
    cpu_quota = threads * 100
    env = os.environ.copy()
    env['_BINAURAL_RESOURCE_SCOPE'] = '1'
    for name in ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS',
                 'NUMEXPR_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS'):
        env[name] = str(threads)
    env['TORCH_NUM_THREADS'] = str(threads)
    print(f'Resource safety: CPU <= {threads} logical cores ({cpu_quota}% quota), '
          f'RAM <= {memory_bytes / 1024**3:.1f} GiB (65% of physical RAM).', flush=True)
    cmd = [runner, '--user', '--scope', '--quiet', '--collect',
           '-p', f'CPUQuota={cpu_quota}%',
           '-p', f'MemoryHigh={int(memory_bytes * 0.85)}',
           '-p', f'MemoryMax={memory_bytes}',
           '-p', 'MemorySwapMax=0',
           '-p', 'TasksMax=256',
           sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]]
    os.execvpe(runner, cmd, env)


enforce_resource_scope()

warnings.filterwarnings('ignore', category=UserWarning)
warnings.filterwarnings('ignore', category=FutureWarning)
warnings.filterwarnings('ignore', category=SyntaxWarning)


def detect_physical_cores() -> int:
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

    threads = str(min(detect_physical_cores(), max(1, (os.cpu_count() or 2) // 2)))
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
from scipy.signal import butter, oaconvolve, resample_poly, sosfiltfilt
from scipy.spatial import ConvexHull, cKDTree

MUSIC = Path(os.environ.get('BINAURAL_MUSIC_DIR', str(Path.home() / 'Music'))).expanduser()
DEMUCS_ROOT = Path(os.environ.get('BINAURAL_STEMS_DIR', str(Path.home() / 'separated'))).expanduser()
MUS3D_DIR = find_mus3d_dir()
DEMUCS_MODEL = os.environ.get('DEMUCS_MODEL', 'htdemucs')
EXTS = {'.m4a', '.aac', '.mp3', '.flac', '.wav', '.ogg', '.opus'}

# Cohesive "live band in a studio room" layout around the listener:
CORE_STAGE = {
    'vocals': (0.0, 10.0, 3.0, 1.85),       # Intimate front-center lead vocal
    'drums': (158.0, 96.0, -4.0, 2.50),     # Cohesive rear-surround drum kit arc
    'bass': (28.0, 14.0, -8.0, 2.20),       # Tight front-left bass anchor
}

SPEED = 343.0
DEFAULT_SOFA = Path.home() / 'Documents/prefs/audio/P0135/HRTF/HRTF/96kHz/P0135_FreeFieldComp_96kHz.sofa'
SILENCE_DBFS = -55.0

MUS3D_WORKER_CODE = 'import warnings\nwarnings.filterwarnings("ignore", category=UserWarning)\nwarnings.filterwarnings("ignore", category=FutureWarning)\nwarnings.filterwarnings("ignore", category=SyntaxWarning)\n\nimport contextlib\nimport io\nimport json\nimport os\nimport re\nimport sys\nimport time\nfrom pathlib import Path\n\n\ndef detect_physical_cores() -> int:\n    try:\n        core_ids = set()\n        for cpu_dir in Path("/sys/devices/system/cpu").glob("cpu[0-9]*"):\n            pkg_file = cpu_dir / "topology/physical_package_id"\n            core_file = cpu_dir / "topology/core_id"\n            if pkg_file.is_file() and core_file.is_file():\n                core_ids.add((pkg_file.read_text().strip(), core_file.read_text().strip()))\n        if core_ids:\n            return max(1, len(core_ids))\n    except Exception:\n        pass\n    try:\n        import psutil\n        phys = psutil.cpu_count(logical=False)\n        if phys:\n            return max(1, int(phys))\n    except Exception:\n        pass\n    logical = os.cpu_count() or 2\n    return max(1, logical // 2 if logical >= 4 else logical)\n\n\nNUM_THREADS = min(detect_physical_cores(), max(1, (os.cpu_count() or 2) // 2))\nos.environ.setdefault("OMP_NUM_THREADS", str(NUM_THREADS))\nos.environ.setdefault("MKL_NUM_THREADS", str(NUM_THREADS))\n\ntry:\n    import certifi\n    os.environ.setdefault("SSL_CERT_FILE", certifi.where())\n    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())\nexcept Exception:\n    pass\n\nimport numpy as np\nimport soundfile as sf\nimport torch\nimport torchaudio\n\ntorch.set_num_threads(NUM_THREADS)\n\nREPO_ROOT = Path(__file__).resolve().parent\nsys.path.insert(0, str(REPO_ROOT / "src"))\n\nfrom source_embedding_generator import protocol\nfrom source_embedding_generator.separator_io import load_separator, load_seg\nfrom classifiers.stem_classifier import StemClassifier\nfrom utils.torch_common import set_seed\n\nSAMPLE_RATE = 44100\nCHUNK_SEC = 10.0\nOVERLAP_SEC = 1.0\n\n\ndef slug(name: str) -> str:\n    keep = [c if (c.isalnum() or c in "-_") else "_" for c in name]\n    return "".join(keep).strip("_").replace("__", "_") or "source"\n\n\ndef resolve_repo_bleed_map(clf) -> dict[str, str]:\n    core_groups = {"vocals", "drums", "bass"}\n    bleed_map: dict[str, str] = {}\n\n    raw_labels = []\n    for attr_name in ("classes_", "labels", "track_names", "stem_names", "names", "class_names"):\n        val = getattr(clf, attr_name, None)\n        if isinstance(val, (list, tuple, np.ndarray)):\n            raw_labels.extend(str(x) for x in val)\n        elif isinstance(val, dict):\n            raw_labels.extend(str(k) for k in val.keys())\n            raw_labels.extend(str(v) for v in val.values())\n\n    for obj in (clf, protocol):\n        for attr_name in dir(obj):\n            if any(k in attr_name.lower() for k in ("track_to_stem", "stem_to_track", "taxonomy", "hierarchy", "groups", "stem_map")):\n                mapping = getattr(obj, attr_name, None)\n                if isinstance(mapping, dict):\n                    for k, v in mapping.items():\n                        ks, vs = slug(str(k)), slug(str(v))\n                        if vs in core_groups:\n                            bleed_map[ks] = vs\n                        elif ks in core_groups and isinstance(v, (list, tuple, set)):\n                            for item in v:\n                                bleed_map[slug(str(item))] = ks\n\n    for sub in ("src", "dataset", "configs"):\n        base_dir = REPO_ROOT / sub\n        if not base_dir.is_dir():\n            continue\n        for fpath in base_dir.rglob("*"):\n            if fpath.suffix not in (".json", ".py", ".yaml", ".yml") or fpath.stat().st_size > 512_000:\n                continue\n            try:\n                text = fpath.read_text(encoding="utf-8", errors="ignore")\n            except Exception:\n                continue\n            if fpath.suffix == ".json":\n                try:\n                    data = json.loads(text)\n                    if isinstance(data, dict):\n                        for k, v in data.items():\n                            ks = slug(str(k))\n                            if ks in core_groups and isinstance(v, list):\n                                for item in v:\n                                    bleed_map[slug(str(item))] = ks\n                            elif isinstance(v, str) and slug(v) in core_groups:\n                                bleed_map[ks] = slug(v)\n                except Exception:\n                    pass\n            elif fpath.suffix == ".py" and any(w in text for w in ("vocals", "drums", "bass")):\n                for grp in core_groups:\n                    for m in re.finditer(rf"""[\'"]{grp}[\'"]\\s*:\\s*\\[([^\\]]+)\\]""", text, re.IGNORECASE):\n                        for item in re.findall(r"""[\'"]([^\'"]+)[\'"]""", m.group(1)):\n                            bleed_map[slug(item)] = grp\n                    for m in re.finditer(rf"""[\'"]([^\'"]+)[\'"]\\s*:\\s*[\'"]{grp}[\'"]""", text, re.IGNORECASE):\n                        bleed_map[slug(m.group(1))] = grp\n\n    for lbl in raw_labels:\n        s = slug(lbl)\n        if s in bleed_map:\n            continue\n        if s in core_groups:\n            bleed_map[s] = s\n        elif any(k in s for k in ("vocal", "singer", "choir", "voice", "speech", "rap")):\n            bleed_map[s] = "vocals"\n        elif any(k in s for k in ("drum", "kick", "snare", "cymbal", "hi_hat", "hihat", "overhead", "tom")):\n            bleed_map[s] = "drums"\n        elif s.startswith("bass_") or s.endswith("_bass") or s in ("bass", "contrabass"):\n            bleed_map[s] = "bass"\n\n    return bleed_map\n\n\n@torch.no_grad()\ndef main():\n    other_wav = Path(sys.argv[1])\n    out_dir = Path(sys.argv[2])\n    out_dir.mkdir(parents=True, exist_ok=True)\n    ckpt_path = out_dir / "chunk_checkpoint.npz"\n\n    ckpts = REPO_ROOT / "checkpoints"\n    if torch.cuda.is_available():\n        device = "cuda"\n        hw_desc = f"CUDA ({torch.cuda.get_device_name(0)})"\n    elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():\n        device = "mps"\n        hw_desc = "Apple MPS"\n    else:\n        device = "cpu"\n        hw_desc = f"CPU ({NUM_THREADS} threads)"\n\n    t0 = time.time()\n    print(f"  [MuS3D] Loading models on {hw_desc}...", end="", flush=True)\n    with contextlib.redirect_stdout(io.StringIO()):\n        seg = load_seg(str(ckpts / "SEG_mixemb"), device=device, use_ema=False)\n        seg.separator = load_separator(str(ckpts / "BS-Locoformer_query"), device=device, use_ema=False)\n        seg.sep_steps = None\n        seg.sep_churn = 0.0\n        clf = StemClassifier.load(str(ckpts / "classifiers/stem_classifier_pcatrain.pkl"))\n        clf.check_basis(seg)\n    bleed_map = resolve_repo_bleed_map(clf)\n    print(f" done ({time.time() - t0:.1f}s)", flush=True)\n\n    data, sr = sf.read(str(other_wav), dtype="float32", always_2d=True)\n    wav = torch.from_numpy(data.T)\n    if sr != SAMPLE_RATE:\n        wav = torchaudio.functional.resample(wav, sr, SAMPLE_RATE)\n    wav = wav[:2] if wav.shape[0] >= 2 else wav.repeat(2, 1)\n\n    total_samples = wav.shape[-1]\n    chunk_samples = int(CHUNK_SEC * SAMPLE_RATE)\n    ov_samples = int(OVERLAP_SEC * SAMPLE_RATE)\n    hop_samples = chunk_samples - ov_samples\n\n    mono_full = wav.mean(0, keepdim=True)\n    if total_samples <= chunk_samples:\n        disc_seg = torch.nn.functional.pad(mono_full, (0, chunk_samples - total_samples))\n    else:\n        energies = mono_full.squeeze(0).unfold(0, chunk_samples, hop_samples).pow(2).mean(dim=1)\n        best_idx = int(torch.argmax(energies).item())\n        start_i = best_idx * hop_samples\n        disc_seg = mono_full[:, start_i:start_i + chunk_samples]\n\n    t1 = time.time()\n    print("  [MuS3D] Discovering instruments...", end="", flush=True)\n    set_seed(42)\n    with contextlib.redirect_stdout(io.StringIO()):\n        run = seg.inference(\n            disc_seg.unsqueeze(0).to(device),\n            level=protocol.LEVEL_TRACK,\n            max_steps=8,\n            steps=24,\n            churn=0.1,\n            audio=False,\n        )\n\n    raw_names = list(clf.predict(run["emb"], "track"))\n    if not raw_names or run["n"] == 0:\n        print(f" none found ({time.time() - t1:.1f}s)", flush=True)\n        (out_dir / "manifest.json").write_text(json.dumps([]))\n        return\n\n    counts = {}\n    names = []\n    base_slugs = []\n    for nm in raw_names:\n        s = slug(nm)\n        base_slugs.append(s)\n        counts[s] = counts.get(s, 0) + 1\n        names.append(s if counts[s] == 1 else f"{s}_{counts[s]}")\n\n    num_sources = len(names)\n    print(f" found {num_sources}: {\', \'.join(names)} ({time.time() - t1:.1f}s)", flush=True)\n\n    starts = list(range(0, max(1, total_samples - chunk_samples + 1), hop_samples))\n    if starts[-1] + chunk_samples < total_samples:\n        starts.append(max(0, total_samples - chunk_samples))\n    total_chunks = len(starts)\n\n    start_chunk = 0\n    accum = np.zeros((num_sources, 2, total_samples), dtype=np.float64)\n    weights = np.zeros(total_samples, dtype=np.float64)\n\n    if ckpt_path.is_file():\n        try:\n            ckpt = np.load(str(ckpt_path), allow_pickle=True)\n            saved_names = list(ckpt["names"])\n            saved_next = int(ckpt["next_chunk"])\n            if saved_names == names and ckpt["accum"].shape == accum.shape and 0 < saved_next < total_chunks:\n                accum = ckpt["accum"]\n                weights = ckpt["weights"]\n                start_chunk = saved_next\n                print(f"  [MuS3D] Resuming from checkpoint at chunk {start_chunk + 1}/{total_chunks}", flush=True)\n        except Exception:\n            start_chunk = 0\n\n    t2 = time.time()\n    for idx in range(start_chunk, total_chunks):\n        s_idx = starts[idx]\n        c_start = time.time()\n        e_idx = min(total_samples, s_idx + chunk_samples)\n        seg_len = e_idx - s_idx\n        chunk = wav[:, s_idx:e_idx]\n        if seg_len < chunk_samples:\n            chunk = torch.nn.functional.pad(chunk, (0, chunk_samples - seg_len))\n\n        with contextlib.redirect_stdout(io.StringIO()):\n            audio = seg.separate(chunk.unsqueeze(0).to(device), run)\n        est = audio["est"][:, :, :seg_len].detach().float().cpu().numpy()\n\n        # Avoid independent chunk RMS gains; overlap-add blends estimates.\n\n        win = np.ones(seg_len, dtype=np.float64)\n        if idx > 0 and ov_samples > 0:\n            fi = min(ov_samples, seg_len)\n            win[:fi] *= 0.5 * (1.0 - np.cos(np.pi * np.arange(fi) / fi))\n        if idx < total_chunks - 1 and ov_samples > 0:\n            fo = min(ov_samples, seg_len)\n            win[-fo:] *= 0.5 * (1.0 + np.cos(np.pi * np.arange(fo) / fo))\n\n        accum[:, :, s_idx:e_idx] += est * win[None, None, :]\n        weights[s_idx:e_idx] += win\n\n        tmp_ckpt = out_dir / "chunk_checkpoint.tmp.npz"\n        np.savez(\n            str(tmp_ckpt),\n            names=np.array(names, dtype=object),\n            next_chunk=np.array(idx + 1, dtype=np.int64),\n            accum=accum,\n            weights=weights,\n        )\n        os.replace(tmp_ckpt, ckpt_path)\n\n        done_now = idx - start_chunk + 1\n        elapsed = time.time() - t2\n        eta = (elapsed / done_now) * (total_chunks - (idx + 1))\n        print(\n            f"\\r  [MuS3D] Separating: chunk {idx + 1}/{total_chunks} "\n            f"({time.time() - c_start:.1f}s/chunk, ETA {eta:.0f}s)   ",\n            end="",\n            flush=True,\n        )\n    print(f"\\n  [MuS3D] Separation complete in {time.time() - t2:.1f}s", flush=True)\n\n    valid = weights > 1e-8\n    accum[:, :, valid] /= weights[None, None, valid]\n\n    manifest = []\n    for i, nm in enumerate(names):\n        base_s = base_slugs[i]\n        bleed_target = bleed_map.get(base_s)\n        if bleed_target is None:\n            if any(k in base_s for k in ("vocal", "singer", "choir", "voice", "speech", "rap")):\n                bleed_target = "vocals"\n            elif any(k in base_s for k in ("drum", "kick", "snare", "cymbal", "hi_hat", "hihat", "overhead", "tom")):\n                bleed_target = "drums"\n            elif base_s.startswith("bass_") or base_s.endswith("_bass") or base_s in ("bass", "contrabass"):\n                bleed_target = "bass"\n\n        out_path = out_dir / f"{nm}.wav"\n        sf.write(str(out_path), accum[i].T, SAMPLE_RATE, format="WAV", subtype="PCM_24")\n        manifest.append({\n            "name": nm,\n            "base_label": base_s,\n            "bleed_target": bleed_target,\n            "path": str(out_path),\n        })\n\n    (out_dir / "manifest.json").write_text(json.dumps(manifest))\n    if ckpt_path.is_file():\n        ckpt_path.unlink()\n\n\nif __name__ == "__main__":\n    main()\n'


def pause_before_close(prompt='Press any key to close...'):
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
    return float(((deg + 180.0) % 360.0) - 180.0)


def attr(obj, key, default=''):
    v = obj.attrs.get(key, default)
    if isinstance(v, np.ndarray):
        v = v.reshape(-1)[0] if v.size else default
    if isinstance(v, bytes):
        v = v.decode('utf-8', 'replace')
    return str(v)


class SphericalHRIRInterpolator:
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


def _zone_profile_for_instrument(stem_key):
    lbl = stem_key.lower()
    if any(k in lbl for k in ('pad', 'string', 'choir', 'organ', 'ambient', 'fx', 'residual')):
        return 24.0, 10.0, 2.40
    if any(k in lbl for k in ('piano', 'keys', 'synth', 'harp')):
        return 18.0, 6.0, 2.20
    if any(k in lbl for k in ('guitar', 'banjo', 'mandolin', 'ukulele', 'plucked')):
        return 16.0, 2.0, 2.15
    if any(k in lbl for k in ('brass', 'flute', 'reed', 'wind', 'horn', 'sax')):
        return 14.0, 8.0, 2.25
    if 'percussion' in lbl:
        return 20.0, 8.0, 2.35
    return 18.0, 4.0, 2.20


def build_dynamic_stage(active_core_names, discovered_names):
    stage = {}
    for name in active_core_names:
        stage[name] = CORE_STAGE[name]

    n = len(discovered_names)
    if n == 0:
        return stage

    candidate_slots = [
        -32.0,   # Front-right (balances bass at +28°)
        -72.0,   # Mid-right
        72.0,    # Mid-left
        -108.0,  # Rear-right (just ahead of drum arc)
        104.0,   # Rear-left (just ahead of drum arc)
        -52.0,   # Inner front-right
        52.0,    # Inner front-left
        -90.0,   # Direct right
        90.0,    # Direct left
        -126.0,  # Outer rear-right
        122.0,   # Outer rear-left
        -18.0,   # Near center-right
    ]

    el_offsets = [0.0, 2.0, -3.0, 3.0, -2.0, 1.0]
    dist_offsets = [0.0, 0.08, -0.05, 0.12, -0.04]

    for idx, name in enumerate(discovered_names):
        if idx < len(candidate_slots):
            center_az = candidate_slots[idx]
        else:
            center_az = wrap_deg(-135.0 + (270.0 * idx / max(1, n)))

        base_w, base_el, base_dist = _zone_profile_for_instrument(name)
        el = float(np.clip(base_el + el_offsets[idx % len(el_offsets)], -8.0, 14.0))
        dist = float(np.clip(base_dist + dist_offsets[idx % len(dist_offsets)], 2.05, 2.60))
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


def load_cached_mus3d_entries(mus3d_out_dir):
    manifest_file = mus3d_out_dir / 'manifest.json'
    if not manifest_file.is_file():
        return None
    try:
        entries = json.loads(manifest_file.read_text(encoding='utf-8'))
    except Exception:
        return None
    if not isinstance(entries, list):
        return None
    for item in entries:
        p = Path(item.get('path', ''))
        if not p.is_file():
            alt = mus3d_out_dir / f"{item.get('name', '')}.wav"
            if alt.is_file():
                item['path'] = str(alt)
            else:
                return None
    return entries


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


def match_length(sig, n):
    if len(sig) < n:
        return np.pad(sig, ((0, n - len(sig)), (0, 0)))
    if len(sig) > n:
        return sig[:n]
    return sig


def _sanitize_other_block(discovered_stems, ref_other, fs):
    """
    Eliminate MuS3D's 'weird sounds' and uneven loudness at the source:
    1. Project each MuS3D stem onto Demucs's clean ground-truth other.wav in 20ms STFT frames,
       capping any time-frequency bin to 1.05x of other.wav so hallucinated warbles and chunk-to-chunk
       volume spikes are stripped out cleanly.
    2. Recover the exact residual (`ref_other - sum(cleaned_mus3d)`) as `other_ambient_bed` so 100%
       of the song's original harmonic content and natural loudness envelope are preserved.
    """
    n = len(ref_other)
    if not discovered_stems:
        return {'other_ambient_bed': ref_other}

    n_fft = 2048
    hop = 512
    win = np.hanning(n_fft)

    def stft_2ch(x):
        pad = n_fft
        xp = np.pad(x, ((pad, pad), (0, 0)))
        num_frames = 1 + (len(xp) - n_fft) // hop
        frames = np.lib.stride_tricks.sliding_window_view(xp, n_fft, axis=0)[::hop][:num_frames]
        return np.fft.rfft(frames * win[None, None, :], axis=-1)

    def istft_2ch(S, target_len):
        pad = n_fft
        num_frames = S.shape[0]
        out_len = (num_frames - 1) * hop + n_fft
        y = np.zeros((out_len, 2), dtype=np.float64)
        wsum = np.zeros(out_len, dtype=np.float64)
        frames = np.fft.irfft(S, n=n_fft, axis=-1) * win[None, None, :]
        win_sq = win ** 2
        for i in range(num_frames):
            pos = i * hop
            y[pos:pos + n_fft] += frames[i].T
            wsum[pos:pos + n_fft] += win_sq
        valid = wsum > 1e-8
        y[valid] /= wsum[valid, None]
        return y[pad:pad + target_len]

    S_ref = stft_2ch(ref_other)
    mag_ref = np.abs(S_ref)
    eps = 1e-8

    S_sum = np.zeros_like(S_ref)
    cleaned_stems = {}

    for k, s in discovered_stems.items():
        s_aligned = match_length(s, n)
        S_k = stft_2ch(s_aligned)
        mag_k = np.abs(S_k)

        cap_ratio = np.minimum(1.0, (1.05 * mag_ref) / np.maximum(mag_k, eps))
        S_k_clean = S_k * cap_ratio
        S_sum += S_k_clean
        cleaned_stems[k] = S_k_clean

    mag_sum = np.abs(S_sum)
    total_cap = np.minimum(1.0, mag_ref / np.maximum(mag_sum, eps))

    out_stems = {}
    reconstructed_sum = np.zeros_like(ref_other)
    for k, S_k_clean in cleaned_stems.items():
        stem_time = istft_2ch(S_k_clean * total_cap, n)
        out_stems[k] = stem_time
        reconstructed_sum += stem_time

    residual = ref_other - reconstructed_sum
    # Full-track residual is calculated after joining all blocks.
    return out_stems



def sanitize_and_reconstruct_other(discovered_stems, ref_other, fs):
    """Process short overlapping-context blocks to bound STFT working memory."""
    if not discovered_stems:
        return {'other_ambient_bed': ref_other}
    n = len(ref_other)
    if not n:
        return {'other_ambient_bed': ref_other}
    # 5-second blocks; 2048-sample context prevents artificial FFT boundaries.
    block = max(2048, int(fs * 5))
    context = 2048
    keys = list(discovered_stems)
    # Allocate only the output stems, not full-track complex STFT arrays.
    outputs = {key: np.zeros_like(ref_other) for key in keys}
    count = (n + block - 1) // block
    print(f'  [MuS3D] Cleaning {len(keys)} stems in {count} bounded blocks...', flush=True)
    for idx, start in enumerate(range(0, n, block), 1):
        end = min(n, start + block)
        lo = max(0, start - context)
        hi = min(n, end + context)
        slices = {key: value[lo:hi] if len(value) >= hi else match_length(value, hi)[lo:hi] for key, value in discovered_stems.items()}
        cleaned = _sanitize_other_block(slices, ref_other[lo:hi], fs)
        trim = slice(start - lo, end - lo)
        for key in keys:
            if key in cleaned:
                outputs[key][start:end] = cleaned[key][trim]
        print(f'\r  [MuS3D] Cleaning: {idx}/{count} blocks', end='', flush=True)
    print('', flush=True)
    outputs = {key: value for key, value in outputs.items() if has_audio(value)}
    reconstruction = np.zeros_like(ref_other)
    for value in outputs.values():
        reconstruction += value
    residual = ref_other - reconstruction
    outputs['other_ambient_bed'] = residual
    return outputs


def make_hall_impulse(fs, seed, cross=False):
    """Deterministic synthetic spacious-hall reflection response, wet-only."""
    rng = np.random.default_rng(seed)
    duration = 2.6
    n = int(fs * duration)
    ir = np.zeros(n, dtype=np.float64)
    # Long initial gap and diffuse early reflections, not a small-room slap.
    early_ms = [46, 63, 81, 107, 139, 178, 224, 285]
    for idx, ms in enumerate(early_ms):
        delay = int(fs * (ms / 1000 + (0.011 if cross else 0.0)))
        if delay < n:
            ir[delay] += (0.16 if not cross else 0.10) * (0.79 ** idx) * (-1 if idx % 3 == 0 else 1)
    # Sparse late reflections with an approximately 2.2-second RT60.
    # Small impulses avoid creating a dense, harsh white-noise reverb tail.
    count = 3200
    indices = rng.integers(int(fs * .30), n, size=count)
    times = indices / fs
    envelope = np.power(10.0, -3.0 * times / 2.2)
    ir[indices] += rng.normal(size=count) * envelope * (0.010 if not cross else 0.008)
    # Gentle high-frequency rolloff across late reflections.
    ir = np.convolve(ir, np.array([0.15, 0.35, 0.35, 0.15]), mode='full')[:n]
    return ir


def ensemble_layout(index, total):
    """Create a layout from the actual discovered stem count, not label names.

    Every discovered source receives a distinct angular slot and two depth rows.
    No instrument taxonomy or fixed list of instrument names is required.
    """
    total = max(1, total)
    # Distribute across a wide 260-degree arc, alternating left and right.
    rank = index // 2
    side = -1 if index % 2 == 0 else 1
    radius = 25.0 + 105.0 * (rank + 0.5) / max(1, (total + 1) // 2)
    azimuth = side * radius
    width = min(36.0, max(12.0, 260.0 / total * 0.65))
    # Stagger the ensemble in depth and height independently of instrument name.
    depth = 5.0 + 3.5 * ((index * 0.61803398875) % 1.0)
    height = 1.40 + 1.20 * ((index * 0.41421356237) % 1.0)
    return azimuth, width, depth, height, True


def apply_room_glue_and_master(out, fs):
    """Wide synthetic concert hall with bounded-memory stereo reverb."""
    n = len(out)
    if not n:
        return out
    block = max(4096, int(fs * 3))
    count = (n + block - 1) // block
    kernels = ((make_hall_impulse(fs, 101), make_hall_impulse(fs, 202, True)),
               (make_hall_impulse(fs, 303, True), make_hall_impulse(fs, 404)))
    wet_level = 0.16
    with tempfile.TemporaryDirectory(prefix='binaural-hall-') as tmp:
        wet = np.memmap(str(Path(tmp) / 'hall.dat'), mode='w+', dtype='float64', shape=out.shape)
        wet[:] = 0
        print(f'  [Hall] Rendering 2.6-second diffuse reflections in {count} blocks...', flush=True)
        for idx, start in enumerate(range(0, n, block), 1):
            end = min(n, start + block)
            for input_ch in range(2):
                source = out[start:end, input_ch]
                for output_ch in range(2):
                    response = oaconvolve(source, kernels[input_ch][output_ch])
                    stop = min(n, start + len(response))
                    wet[start:stop, output_ch] += response[:stop-start]
            if idx == 1 or idx % 5 == 0 or idx == count:
                print(f'\r  [Hall] Reflections: {idx}/{count}', end='', flush=True)
        print('', flush=True)
        peak_rms = 0.0
        print('  [Hall] Mixing spacious ambience and measuring loudness...', flush=True)
        for start in range(0, n, block):
            end = min(n, start + block)
            out[start:end] += wet_level * wet[start:end]
            x = out[start:end]
            peak_rms = max(peak_rms, float(np.sqrt(np.max(np.mean(x*x, axis=1)))))
        del wet
    # Match original active-frame RMS normalization, without a full-track mask.
    sum_sq = 0.0
    samples = 0
    all_sq = 0.0
    if peak_rms > 1e-8:
        for start in range(0, n, block):
            x = out[start:min(n, start + block)]
            power = np.mean(x*x, axis=1)
            active = power > (peak_rms * 0.15)**2
            sum_sq += float(np.sum(power[active])) * 2
            samples += int(np.count_nonzero(active)) * 2
            all_sq += float(np.sum(power)) * 2
        ref_rms = np.sqrt(sum_sq / samples) if samples else np.sqrt(all_sq / (2*n))
        gain = (10.0**(-15.5 / 20.0) / ref_rms) if ref_rms > 1e-8 else 1.0
    else:
        gain = 1.0
    print('  [Master] Applying gain and soft peak limiting...', flush=True)
    ceiling, threshold = 0.96, 0.85
    headroom = ceiling - threshold
    for idx, start in enumerate(range(0, n, block), 1):
        x = out[start:min(n, start + block)]
        x *= gain
        if np.max(np.abs(x)) > ceiling:
            mask = np.abs(x) > threshold
            x[mask] = np.sign(x[mask]) * (threshold + headroom * np.tanh((np.abs(x[mask]) - threshold) / headroom))
        print(f'\r  [Master] Finalizing: {idx}/{count}', end='', flush=True)
    print('', flush=True)
    return out


def find_existing_target(output_dir, source):
    exact = output_dir / (source.stem + '.m4a')
    if exact.exists():
        return exact
    if output_dir.is_dir():
        stem_lower = source.stem.lower()
        for p in output_dir.iterdir():
            if p.is_file() and p.stem.lower() == stem_lower and p.suffix.lower() in EXTS:
                return p
    return None


def convert_one(source, playlist, sofa, output_dir, keep_stems, re_render=False, refresh_mus3d=False):
    ir, fs, interp, delays, is_minphase = sofa
    key = hashlib.sha256(str(source.resolve()).encode()).hexdigest()[:12]
    stem_name = re.sub(r'[^A-Za-z0-9_.-]+', '_', source.stem)[:70] + '_' + key
    demucs_dir = DEMUCS_ROOT / DEMUCS_MODEL / stem_name
    mus3d_dir = DEMUCS_ROOT / 'mus3d' / stem_name

    existing_target = find_existing_target(output_dir, source)
    if existing_target is not None and not re_render:
        print(f'Already exists, skipping (use --re-render to overwrite): {existing_target.name}')
        return existing_target

    with tempfile.TemporaryDirectory(prefix='binaural-') as td:
        td_path = Path(td)
        core_files = ['vocals.wav', 'drums.wav', 'bass.wav', 'other.wav']
        if not all((demucs_dir / f).exists() for f in core_files):
            wav = td_path / (stem_name + '.wav')
            decode_audio(source, wav)
            print(f'Demucs (4-stem): {source.name}', flush=True)
            subprocess.run(['demucs', '-n', DEMUCS_MODEL, '-o', str(DEMUCS_ROOT), str(wav)], check=True)
        else:
            print(f'  [Cache] Reusing Demucs stems for {source.name}', flush=True)

        stems = {}
        active_core = []
        n_samples = 0
        for name in CORE_STAGE:
            stereo = load_and_resample_stereo(demucs_dir / f'{name}.wav', fs)
            n_samples = max(n_samples, len(stereo))
            if has_audio(stereo):
                stems[name] = stereo
                active_core.append(name)
            else:
                print(f'  [Skip silent core stem]: {name}')

        other_stereo = load_and_resample_stereo(demucs_dir / 'other.wav', fs)
        n_samples = max(n_samples, len(other_stereo))
        for name in list(stems.keys()):
            stems[name] = match_length(stems[name], n_samples)
        other_stereo = match_length(other_stereo, n_samples)

        discovered_names = []
        if has_audio(other_stereo):
            entries = None if refresh_mus3d else load_cached_mus3d_entries(mus3d_dir)
            if entries is not None:
                print(f'  [Cache] Reusing {len(entries)} MuS3D stem(s) for {source.name}', flush=True)
            else:
                if refresh_mus3d:
                    (mus3d_dir / 'chunk_checkpoint.npz').unlink(missing_ok=True)
                print(f'MuS3D (full-track discovery & separation): {source.name}', flush=True)
                entries = run_mus3d_full_track(demucs_dir / 'other.wav', mus3d_dir)

            raw_discovered = {}
            skipped_bleed = []
            for item in entries:
                label = item['name']
                bleed_target = item.get('bleed_target')
                if bleed_target is not None:
                    skipped_bleed.append(f'{label} ({bleed_target})')
                    continue
                p = Path(item['path'])
                d_stereo = load_and_resample_stereo(p, fs)
                if has_audio(d_stereo):
                    raw_discovered[f'other_{label}'] = d_stereo

            if skipped_bleed:
                print('  [Filtered duplicate bleed stems]:', ', '.join(skipped_bleed))

            reconstructed_other = sanitize_and_reconstruct_other(raw_discovered, other_stereo, fs)
            stems.update(reconstructed_other)
            discovered_names = list(reconstructed_other.keys())
        else:
            print('  [Skip silent core stem]: other')

        if not stems:
            raise RuntimeError(f'All separated stems were silent for {source.name}')

        # Hybrid mix: retain the actual stereo master as the front foundation.
        # Subtract exactly the portion of each estimated stem redistributed to
        # virtual side/rear/height sources, avoiding doubled instrument energy.
        original_wav = td_path / 'original-stereo.wav'
        decode_audio(source, original_wav)
        front = match_length(load_and_resample_stereo(original_wav, fs), n_samples)

        # Heights are absolute metres above the floor, not elevation angles.
        # Seated listener ear height: 1.05 m. Stage: 0.75 m above floor.
        # Front virtual speaker acoustic centre: 1.65 m above floor.
        ear_height = 1.05
        front_distance = 5.5
        front_height = 1.65
        front_elevation = float(np.degrees(np.arctan2(front_height - ear_height, front_distance)))
        # Redistribution fractions are conservative starting values, not
        # source loudness normalization or directional gain compensation.
        fractions = {'vocals': 0.0, 'bass': 0.10, 'drums': 0.20}
        default_fraction = 0.30
        ambient_fraction = 0.15
        song_stage = build_dynamic_stage(active_core, discovered_names)
        surround = []
        dynamic_order = {name: i for i, name in enumerate(discovered_names)}
        for name, (az, width, _old_el, distance) in song_stage.items():
            multiple_rows = False
            if name == 'other_ambient_bed':
                fraction, height, distance = ambient_fraction, 2.20, 12.0
            elif name == 'drums':
                fraction, height, distance = fractions[name], 1.55, 7.5
            elif name == 'bass':
                fraction, height, distance = fractions[name], 1.20, 4.2
            elif name == 'vocals':
                fraction, height, distance = fractions[name], 1.65, 5.5
            else:
                fraction = default_fraction
                az, width, distance, height, multiple_rows = ensemble_layout(
                    dynamic_order[name], len(discovered_names))
            if fraction <= 0:
                continue
            stem = stems[name]
            # Same sample-aligned stereo component is removed from the front.
            # Bound temporary memory while subtracting the redistributed part.
            for offset in range(0, n_samples, max(4096, fs * 3)):
                stop = min(n_samples, offset + max(4096, fs * 3))
                front[offset:stop] -= fraction * stem[offset:stop]
            elevation = float(np.degrees(np.arctan2(height - ear_height, distance)))
            surround.append((name, stem, az, width, elevation, distance, fraction, height, multiple_rows))

        print(f'  [Hybrid] Front stereo: L=-30 deg, R=+30 deg, height={front_height:.2f}m, '
              f'listener ears={ear_height:.2f}m, stage=0.75m', flush=True)
        for name, _stem, az, width, elevation, distance, fraction, height, multiple_rows in surround:
            print(f'  [Hybrid] {name}: {fraction:.0%} redistributed, az={az:+.0f} deg, '
                  f'el={elevation:+.1f} deg, height={height:.2f}m, distance={distance:.2f}m, '
                  f'rows={2 if multiple_rows else 1}', flush=True)

        # Each source channel is convolved to BOTH ears using the P0135 HRIR.
        # Never route a left source only to the left ear or vice versa.
        render_sources = [
            ('front_left', front[:, 0], -30.0, front_elevation, front_distance, 1.0),
            ('front_right', front[:, 1], +30.0, front_elevation, front_distance, 1.0),
        ]
        for name, stem, az, width, elevation, distance, fraction, height, multiple_rows in surround:
            # Ensemble-like labels can occupy a near and a far row.
            # The weights sum to the original redistribution fraction: no duplication.
            layers = ((0.65, distance, height, 0.0),
                      (0.35, distance + 3.0, height + 0.45, 9.0)) if multiple_rows else ((1.0, distance, height, 0.0),)
            for row, (weight, row_distance, row_height, az_offset) in enumerate(layers):
                row_az = wrap_deg(az + az_offset)
                row_elevation = float(np.degrees(np.arctan2(row_height - ear_height, row_distance)))
                half_width = width / 2.0
                if abs(wrap_deg(row_az)) > 90.0:
                    left_az, right_az = wrap_deg(row_az - half_width), wrap_deg(row_az + half_width)
                else:
                    left_az, right_az = wrap_deg(row_az + half_width), wrap_deg(row_az - half_width)
                render_sources.append((f'{name}_row{row}_L', stem[:, 0], left_az, row_elevation, row_distance, fraction * weight))
                render_sources.append((f'{name}_row{row}_R', stem[:, 1], right_az, row_elevation, row_distance, fraction * weight))

        min_distance = min(item[4] for item in render_sources)
        max_distance = max(item[4] for item in render_sources)
        max_extra = int(round((max_distance - min_distance) / SPEED * fs))
        max_delay = int(np.ceil(np.max(delays))) if not is_minphase else int(fs * 0.001)
        capacity = n_samples + ir.shape[-1] + max_delay + max_extra + 128
        out = np.zeros((capacity, 2), dtype=np.float64)
        used = 0
        progress_total = len(render_sources) * 2
        progress_done = 0
        print(f'  [Hybrid] Rendering {progress_total} channel/ear convolutions...', flush=True)
        for name, signal, az, elevation, distance, fraction in render_sources:
            hpair = directional_hrir(ir, interp, delays, fs, az, elevation, is_minphase)
            extra = int(round((distance - min_distance) / SPEED * fs))
            # Existing geometric attenuation is retained; no HRTF/direction
            # loudness equalization is introduced.
            gain = ((min_distance / distance) ** 0.25) * 0.70710678 * fraction
            for ear in range(2):
                # Convolve short contiguous segments and overlap-add their
                # complete tails. This is algebraically the same linear FIR
                # convolution, without full-track FFT temporary buffers.
                kernel = np.asarray(hpair[ear], dtype=np.float64)
                chunk_samples = max(4096, fs * 2)
                chunks = (len(signal) + chunk_samples - 1) // chunk_samples
                for part, offset in enumerate(range(0, len(signal), chunk_samples), 1):
                    segment = signal[offset:offset + chunk_samples]
                    convolved = oaconvolve(segment, kernel)
                    begin = extra + offset
                    stop = begin + len(convolved)
                    if stop > len(out):
                        raise RuntimeError('Hybrid output exceeds calculated buffer capacity')
                    out[begin:stop, ear] += convolved * gain
                    used = max(used, stop)
                    del convolved
                    if part == 1 or part % 5 == 0 or part == chunks:
                        print(f'\r  [Hybrid] Convolution {progress_done + 1}/{progress_total}, '
                              f'block {part}/{chunks}', end='', flush=True)
                progress_done += 1
                print(f'\r  [Hybrid] Rendering: {progress_done}/{progress_total} complete', flush=True)
        print('', flush=True)
        # Leave room for the long hall tail after the last direct sound.
        out = np.pad(out[:used], ((0, int(fs * 2.6)), (0, 0)))
        print('  [Hybrid] Applying spacious concert-hall ambience and mastering...', flush=True)
        out = apply_room_glue_and_master(out, fs)

        temp_wav = td_path / 'render.wav'
        temp_m4a = td_path / 'render.m4a'
        print('  [Binaural] Writing PCM and encoding ALAC...', flush=True)
        sf.write(temp_wav, out, fs, format='WAV', subtype='PCM_24')
        encode_alac_with_metadata(temp_wav, source, temp_m4a, fs)

        output_dir.mkdir(parents=True, exist_ok=True)
        final_target = output_dir / (source.stem + '.m4a')
        if existing_target is not None and existing_target != final_target and existing_target.exists():
            existing_target.unlink()
        os.replace(temp_m4a, final_target)
        os.utime(final_target, None)

    if not keep_stems:
        shutil.rmtree(demucs_dir, ignore_errors=True)
        shutil.rmtree(mus3d_dir, ignore_errors=True)

    print(f'Rendered (ALAC, {final_target.stat().st_size / 1_048_576:.1f} MB): {final_target}')
    return final_target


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


def select_songs(folder, outdir, re_render=False):
    songs = audio_files(folder)
    if not songs:
        print(f'No songs in {folder.name}')
        return []
    while True:
        mode_tag = ' [RE-RENDER MODE]' if re_render else ''
        print(f'\n{folder.name}: select songs{mode_tag}\n[A] Convert all songs\n[B] Back\n[E] Exit')
        for i, p in enumerate(songs, 1):
            done = ' [converted]' if find_existing_target(outdir, p) is not None else ''
            print(f'[{i}] {p.name}{done}')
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
    ap.add_argument('--re-render', action='store_true',
                    help='Overwrite existing .m4a outputs using cached Demucs/MuS3D stems')
    ap.add_argument('--refresh-mus3d', action='store_true',
                    help='Rebuild MuS3D cache without per-chunk RMS gain changes')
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
            outdir = MUSIC / (folder.name + ' [Binaural]')
            selected = select_songs(folder, outdir, re_render=args.re_render)
            if selected is None:
                went_back = True
                break
            for source in selected:
                try:
                    convert_one(source, folder, sofa, outdir, not args.delete_stems, re_render=args.re_render, refresh_mus3d=args.refresh_mus3d)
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
