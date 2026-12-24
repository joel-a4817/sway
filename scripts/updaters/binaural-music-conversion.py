#!/home/joel/.local/share/uv/tools/demucs/bin/python
"""Binaural Playlist Conversion using Demucs + MuS3D (360° 3D stereo zones, timed P0135 SOFA) and ALAC output."""

import argparse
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
from math import gcd
from pathlib import Path

# Ensure user/Nix binary directories are always on PATH even when launched directly from Sway
_EXTRA_PATHS = [
    str(Path.home() / '.local/bin'),
    str(Path.home() / '.local/share/uv/tools/demucs/bin'),
    str(Path.home() / '.nix-profile/bin'),
    '/etc/profiles/per-user/joel/bin',
    '/run/current-system/sw/bin',
]
os.environ['PATH'] = ':'.join(
    p for p in _EXTRA_PATHS + os.environ.get('PATH', '').split(':') if p
)

import h5py
import numpy as np
import soundfile as sf
from scipy.signal import fftconvolve, resample_poly

MUSIC = Path.home() / 'Music'
DEMUCS_ROOT = Path.home() / 'separated'
MUS3D_DIR = Path.home() / 'Mus3D'
EXTS = {'.m4a', '.aac', '.mp3', '.flac', '.wav', '.ogg', '.opus'}

# Core 3D zones: (center_azimuth_deg, stereo_width_deg, elevation_deg, distance_m)
# Positive azimuth = listener's left, 0 = front, +-180 = rear
CORE_STAGE = {
    'vocals': (0.0, 14.0, 5.0, 2.0),       # Front-center, slightly elevated, intimate
    'drums': (180.0, 70.0, -5.0, 3.1),     # Rear surround arc (-145° to +145°), grounded
    'bass': (38.0, 16.0, -12.0, 2.6),      # Front-left grounded low-end zone
}
SPEED = 343.0
DEFAULT_SOFA = Path.home() / 'Documents/prefs/audio/P0135/HRTF/HRTF/96kHz/P0135_FreeFieldComp_96kHz.sofa'
SILENCE_DBFS = -55.0

MUS3D_WORKER_CODE = 'import json\nimport os\nimport sys\nfrom pathlib import Path\n\ntry:\n    import certifi\n    os.environ.setdefault("SSL_CERT_FILE", certifi.where())\n    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())\nexcept Exception:\n    pass\n\nimport numpy as np\nimport soundfile as sf\nimport torch\nimport torchaudio\n\nREPO_ROOT = Path(__file__).resolve().parent\nsys.path.insert(0, str(REPO_ROOT / "src"))\n\nfrom source_embedding_generator import protocol\nfrom source_embedding_generator.separator_io import load_separator, load_seg\nfrom classifiers.stem_classifier import StemClassifier\nfrom utils.torch_common import set_seed\n\nSAMPLE_RATE = 44100\nCHUNK_SEC = 10.0\nOVERLAP_SEC = 2.0\n\n\ndef slug(name: str) -> str:\n    keep = [c if (c.isalnum() or c in "-_") else "_" for c in name]\n    return "".join(keep).strip("_").replace("__", "_") or "source"\n\n\n@torch.no_grad()\ndef main():\n    other_wav = Path(sys.argv[1])\n    out_dir = Path(sys.argv[2])\n    out_dir.mkdir(parents=True, exist_ok=True)\n\n    ckpts = REPO_ROOT / "checkpoints"\n    device = "cuda" if torch.cuda.is_available() else "cpu"\n\n    seg = load_seg(str(ckpts / "SEG_mixemb"), device=device, use_ema=False)\n    seg.separator = load_separator(str(ckpts / "BS-Locoformer_query"), device=device, use_ema=False)\n    seg.sep_steps = None\n    seg.sep_churn = 0.0\n    clf = StemClassifier.load(str(ckpts / "classifiers/stem_classifier_pcatrain.pkl"))\n    clf.check_basis(seg)\n\n    data, sr = sf.read(str(other_wav), dtype="float32", always_2d=True)\n    wav = torch.from_numpy(data.T)\n    if sr != SAMPLE_RATE:\n        wav = torchaudio.functional.resample(wav, sr, SAMPLE_RATE)\n    wav = wav[:2] if wav.shape[0] >= 2 else wav.repeat(2, 1)\n\n    total_samples = wav.shape[-1]\n    chunk_samples = int(CHUNK_SEC * SAMPLE_RATE)\n    ov_samples = int(OVERLAP_SEC * SAMPLE_RATE)\n    hop_samples = chunk_samples - ov_samples\n\n    mono_full = wav.mean(0, keepdim=True)\n    if total_samples <= chunk_samples:\n        disc_seg = torch.nn.functional.pad(mono_full, (0, chunk_samples - total_samples))\n    else:\n        energies = mono_full.squeeze(0).unfold(0, chunk_samples, hop_samples).pow(2).mean(dim=1)\n        best_idx = int(torch.argmax(energies).item())\n        start_i = best_idx * hop_samples\n        disc_seg = mono_full[:, start_i:start_i + chunk_samples]\n\n    set_seed(42)\n    run = seg.inference(\n        disc_seg.unsqueeze(0).to(device),\n        level=protocol.LEVEL_TRACK,\n        max_steps=16,\n        steps=32,\n        churn=0.1,\n        audio=False,\n    )\n\n    raw_names = list(clf.predict(run["emb"], "track"))\n    if not raw_names or run["n"] == 0:\n        (out_dir / "manifest.json").write_text(json.dumps([]))\n        return\n\n    counts = {}\n    names = []\n    for nm in raw_names:\n        s = slug(nm)\n        counts[s] = counts.get(s, 0) + 1\n        names.append(s if counts[s] == 1 else f"{s}_{counts[s]}")\n\n    num_sources = len(names)\n    accum = np.zeros((num_sources, 2, total_samples), dtype=np.float64)\n    weights = np.zeros(total_samples, dtype=np.float64)\n\n    starts = list(range(0, max(1, total_samples - chunk_samples + 1), hop_samples))\n    if starts[-1] + chunk_samples < total_samples:\n        starts.append(max(0, total_samples - chunk_samples))\n\n    for idx, s_idx in enumerate(starts):\n        e_idx = min(total_samples, s_idx + chunk_samples)\n        seg_len = e_idx - s_idx\n        chunk = wav[:, s_idx:e_idx]\n        if seg_len < chunk_samples:\n            chunk = torch.nn.functional.pad(chunk, (0, chunk_samples - seg_len))\n\n        audio = seg.separate(chunk.unsqueeze(0).to(device), run)\n        est = audio["est"][:, :, :seg_len].detach().float().cpu().numpy()\n\n        win = np.ones(seg_len, dtype=np.float64)\n        if idx > 0 and ov_samples > 0:\n            fi = min(ov_samples, seg_len)\n            win[:fi] *= 0.5 * (1.0 - np.cos(np.pi * np.arange(fi) / fi))\n        if idx < len(starts) - 1 and ov_samples > 0:\n            fo = min(ov_samples, seg_len)\n            win[-fo:] *= 0.5 * (1.0 + np.cos(np.pi * np.arange(fo) / fo))\n\n        accum[:, :, s_idx:e_idx] += est * win[None, None, :]\n        weights[s_idx:e_idx] += win\n\n    valid = weights > 1e-8\n    accum[:, :, valid] /= weights[None, None, valid]\n\n    manifest = []\n    for i, nm in enumerate(names):\n        out_path = out_dir / f"{nm}.wav"\n        sf.write(str(out_path), accum[i].T, SAMPLE_RATE, format="WAV", subtype="PCM_24")\n        manifest.append({"name": nm, "path": str(out_path)})\n\n    (out_dir / "manifest.json").write_text(json.dumps(manifest))\n    print(f"MuS3D full-track discovered {num_sources} sources: {\', \'.join(names)}", flush=True)\n\n\nif __name__ == "__main__":\n    main()\n'


def pause_before_close(prompt='Press any key to close...'):
    """Equivalent to bash `read -n 1 -rsp` so Sway popup windows stay open until a key is pressed."""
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


def configure_ssl_certs():
    """Ensure SSL_CERT_FILE points to a valid CA bundle (fixes NixOS + uv standalone Python SSL)."""
    if os.environ.get('SSL_CERT_FILE') and Path(os.environ['SSL_CERT_FILE']).is_file():
        return
    candidates = [
        '/etc/ssl/certs/ca-bundle.crt',
        '/etc/ssl/certs/ca-certificates.crt',
        '/etc/pki/tls/certs/ca-bundle.crt',
    ]
    for c in candidates:
        if Path(c).is_file():
            os.environ['SSL_CERT_FILE'] = c
            os.environ.setdefault('REQUESTS_CA_BUNDLE', c)
            return
    try:
        import certifi
        os.environ['SSL_CERT_FILE'] = certifi.where()
        os.environ.setdefault('REQUESTS_CA_BUNDLE', certifi.where())
    except ImportError:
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


def load_sofa(path):
    if not path.is_file():
        raise RuntimeError(f'SOFA not found: {path}')
    with h5py.File(path, 'r') as f:
        if attr(f, 'SOFAConventions') != 'SimpleFreeFieldHRIR':
            raise RuntimeError('Requires a SimpleFreeFieldHRIR SOFA file')
        descriptor = ' '.join([path.name] + [attr(f, k) for k in ('Title', 'Comment', 'History')]).lower()
        is_minphase = any(t in descriptor for t in ('minphase', 'minimum phase', 'minimum-phase'))
        if is_minphase:
            print('NOTE: Minimum-phase P0135: using approximate spherical-head ITDs, not measured arrival times.')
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
        if delays.shape == (2,):
            delays = delays[None, :]
        if delays.shape == (1, 2):
            delays = np.repeat(delays, len(ir), axis=0)
        if delays.shape != (len(ir), 2) or not np.isfinite(delays).all() or np.any(delays < 0):
            raise RuntimeError('Unsupported or invalid Data.Delay')
        if not np.isfinite(ir).all() or not np.any(ir):
            raise RuntimeError('Invalid SOFA impulse responses')
        if is_minphase and np.allclose(delays[:, 0], delays[:, 1]) and np.allclose(delays, delays[0]):
            print('NOTE: SOFA Data.Delay is constant; directional timing must be in Data.IR or approximated.')
        return ir, fs, dirs, delays, is_minphase


def directional_hrir(ir, dirs, delays, fs, az, el, is_minphase):
    a, e = np.deg2rad([az, el])
    d = np.array([np.cos(e) * np.cos(a), np.cos(e) * np.sin(a), np.sin(e)])
    idx = int(np.argmax(dirs @ d))
    angle_error = np.rad2deg(np.arccos(np.clip(dirs[idx] @ d, -1, 1)))
    if angle_error > 15:
        raise RuntimeError(f'No measured direction within 15 degrees of az={az}, el={el}; nearest={angle_error:.1f}')
    if is_minphase:
        angle = np.deg2rad(wrap_deg(az))
        side = abs(angle)
        head_radius = 0.0875
        itd = head_radius / SPEED * (side + np.sin(side))
        lag = itd * fs
        delays_pair = (0.0, lag) if angle >= 0 else (lag, 0.0)
    else:
        delays_pair = delays[idx]

    output = []
    for ear in range(2):
        delay = float(delays_pair[ear])
        whole = int(np.floor(delay))
        frac = delay - whole
        if frac > 1e-8:
            n = np.arange(-16, 17, dtype=float)
            kernel = np.sinc(n - frac) * np.kaiser(len(n), 8)
            kernel /= kernel.sum()
            h = np.convolve(ir[idx, ear], kernel, mode='full')
            h = np.pad(h, (whole, 0))
        else:
            h = np.pad(ir[idx, ear], (whole + 16, 16))
        output.append(h)
    return output


def has_audio(stereo_signal, threshold_db=SILENCE_DBFS):
    if stereo_signal.size == 0:
        return False
    rms = np.sqrt(np.mean(np.square(stereo_signal)))
    if rms <= 1e-12:
        return False
    db = 20.0 * np.log10(rms)
    return db > threshold_db


def build_dynamic_stage(active_core_names, discovered_names):
    """
    Distribute stems across a 360° spherical band arrangement with staggered
    elevations (-12° to +24°) and stereo zone widths so each stem occupies
    a physical area around the listener rather than a single point.
    """
    stage = {}
    for name in active_core_names:
        stage[name] = CORE_STAGE[name]

    n = len(discovered_names)
    if n == 0:
        return stage

    candidate_slots = [
        -45.0,   # Front-right (balances bass at +38°)
        -90.0,   # Direct right
        90.0,    # Direct left
        -125.0,  # Rear-right
        125.0,   # Rear-left
        -68.0,   # Mid-front right
        68.0,    # Mid-front left
        -108.0,  # Mid-rear right
        108.0,   # Mid-rear left
        -25.0,   # Inner front-right
        142.0,   # Far rear-left
        -142.0,  # Far rear-right
    ]

    elevations = [6.0, 18.0, -6.0, 24.0, 0.0, 14.0, -10.0, 20.0]
    distances = [2.35, 2.75, 2.55, 2.95, 2.45, 2.85]
    widths = [22.0, 28.0, 20.0, 32.0, 24.0]

    for idx, name in enumerate(discovered_names):
        if idx < len(candidate_slots):
            center_az = candidate_slots[idx]
        else:
            center_az = wrap_deg(-160.0 + (320.0 * idx / max(1, n)))

        width = widths[idx % len(widths)]
        el = elevations[idx % len(elevations)]
        dist = distances[idx % len(distances)]
        stage[name] = (center_az, width, el, dist)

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
    mus3d_out_dir.mkdir(parents=True, exist_ok=True)
    worker_path = MUS3D_DIR / '.binaural_mus3d_worker.py'
    worker_path.write_text(MUS3D_WORKER_CODE, encoding='utf-8')

    env = os.environ.copy()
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
        return {}
    entries = json.loads(manifest_file.read_text(encoding='utf-8'))
    return {item['name']: Path(item['path']) for item in entries}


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
    ir, fs, dirs, delays, is_minphase = sofa
    key = hashlib.sha256(str(source.resolve()).encode()).hexdigest()[:12]
    stem_name = re.sub(r'[^A-Za-z0-9_.-]+', '_', source.stem)[:70] + '_' + key
    demucs_dir = DEMUCS_ROOT / 'htdemucs' / stem_name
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
            subprocess.run(['demucs', '-n', 'htdemucs', '-o', str(DEMUCS_ROOT), str(wav)], check=True)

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
            stitched_map = run_mus3d_full_track(demucs_dir / 'other.wav', mus3d_dir)
            for label, p in stitched_map.items():
                d_stereo = load_and_resample_stereo(p, fs)
                if has_audio(d_stereo):
                    unique_key = f'other_{label}'
                    stems[unique_key] = d_stereo
                    discovered_names.append(unique_key)
                else:
                    print(f'  [Skip silent MuS3D stem]: {label}')

            if not discovered_names:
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
                hpair = directional_hrir(ir, dirs, delays, fs, sub_az, sub_el, is_minphase)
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
        raise RuntimeError('No source playlist folders in ~/Music')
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
    configure_ssl_certs()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--sofa', type=Path, default=Path(os.environ.get('P0135_TIMED_SOFA', str(DEFAULT_SOFA))),
                    help='P0135 SOFA; defaults to P0135_FreeFieldComp_96kHz.sofa (or set P0135_TIMED_SOFA)')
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
