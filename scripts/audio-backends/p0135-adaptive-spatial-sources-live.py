#!/usr/bin/env python3
"""96 kHz stereo-guided P0135 binaural renderer with geometric concert hall.

S32_LE stereo ALSA -> F32_LE binaural stdout for CamillaDSP Stdin.
The 45 x 30 x 22 m hall is simulated, NOT a measurement of Sydney Opera House.
"""
import os
os.environ.setdefault('OPENBLAS_NUM_THREADS','1')
os.environ.setdefault('OMP_NUM_THREADS','1')
import argparse, subprocess, sys
from pathlib import Path
import numpy as np
from scipy.spatial import cKDTree
FS=96000; FFT=4096; HOP=2048
SOFA=Path.home()/'Documents/prefs/audio/P0135/HRTF/HRTF/96kHz/P0135_FreeFieldComp_96kHz.sofa'
# World: x right, y forward, z up. Listener at origin, room walls relative to listener.
ROOM=(30.,45.,22.)
LISTENER=(0.,0.,1.65)
# Distances from listener to nearest walls; stage ahead in +y.
WALLS={'left':-15.,'right':15.,'front':18.,'back':-27.,'floor':-1.65,'ceiling':20.35}
REFLECT=[('left',.66),('right',.66),('front',.60),('back',.55),('floor',.47),('ceiling',.58)]
C=343.0
AZ=np.linspace(-100,100,9)
EL=np.array([-45.,0.,60.])
DIRECTIONS=np.array([(a,e) for e in EL for a in AZ],dtype=float)
FREQ=np.fft.rfftfreq(FFT,1/FS)
LOGF=np.geomspace(20,20000,512)
LOGBINS=np.searchsorted(FREQ,LOGF).clip(1,len(FREQ)-1)

def read_sofa(path):
    try:
        import h5py
        with h5py.File(path,'r') as h:
            ir=np.asarray(h['Data.IR'],dtype=np.float32)
            pos=np.asarray(h['SourcePosition'],dtype=float)
            rate=float(np.asarray(h['Data.SamplingRate']).flat[0])
            typ=h['SourcePosition'].attrs.get('Type','spherical')
    except ImportError:
        from netCDF4 import Dataset
        with Dataset(path) as h:
            ir=np.asarray(h.variables['Data.IR'][:],dtype=np.float32)
            pos=np.asarray(h.variables['SourcePosition'][:],dtype=float)
            rate=float(np.asarray(h.variables['Data.SamplingRate'][:]).flat[0])
            typ=getattr(h.variables['SourcePosition'],'Type','spherical')
    if isinstance(typ,bytes):typ=typ.decode()
    if rate!=FS or ir.ndim!=3 or ir.shape[1]!=2 or str(typ).lower()!='spherical':
        raise ValueError('Expected 96 kHz spherical stereo SOFA')
    az=np.deg2rad(pos[:,0]);el=np.deg2rad(pos[:,1])
    vec=np.column_stack((np.sin(az)*np.cos(el),np.cos(az)*np.cos(el),np.sin(el)))
    return ir,cKDTree(vec)

def unit(az,el):
    a=np.deg2rad(az);e=np.deg2rad(el)
    return np.array([np.sin(a)*np.cos(e),np.cos(a)*np.cos(e),np.sin(e)])

def bank(path=SOFA):
    ir,tree=read_sofa(path)
    response=[]
    for a,e in DIRECTIONS:
        dist,ids=tree.query(unit(a,e),k=min(4,len(ir)))
        w=1/np.maximum(np.atleast_1d(dist),1e-5)**2;w/=w.sum()
        h=np.tensordot(w,ir[np.atleast_1d(ids)],axes=(0,0))
        H=np.fft.rfft(h,n=FFT,axis=-1)
        # One shared gain across ears, preserving ILD and relative phase.
        db=20*np.log10(np.maximum(np.abs(H[:,LOGBINS]),1e-9))
        H*=10**(-db.mean()/20)
        response.append(H)
    return np.asarray(response,dtype=np.complex64)

def direction(vector):
    x,y,z=vector
    return float(np.rad2deg(np.arctan2(x,y))),float(np.rad2deg(np.arctan2(z,np.hypot(x,y))))

def image(source,wall):
    v=source.copy()
    if wall=='left':v[0]=2*WALLS['left']-v[0]
    elif wall=='right':v[0]=2*WALLS['right']-v[0]
    elif wall=='front':v[1]=2*WALLS['front']-v[1]
    elif wall=='back':v[1]=2*WALLS['back']-v[1]
    elif wall=='floor':v[2]=2*WALLS['floor']-v[2]
    elif wall=='ceiling':v[2]=2*WALLS['ceiling']-v[2]
    return v

class Hall:
    """Eight delayed stereo paths, with cross-ear late diffusion and damping."""
    def __init__(self):
        self.delay=np.array([5711,6229,6997,7759,8363,9199,10037,11003])
        self.buf=[np.zeros((int(d)+HOP,2),dtype=np.float32) for d in self.delay]
        self.at=np.zeros(len(self.delay),dtype=int)
        self.damp=np.zeros((len(self.delay),2))
        self.fb=np.linspace(.89,.93,len(self.delay))
    def block(self,x):
        ix=np.arange(len(x));taps=[]
        for i,d in enumerate(self.delay):
            b=self.buf[i];p=int(self.at[i]);taps.append(b[(p+ix-d)%len(b)].copy())
        v=np.stack(taps)
        # Hadamard-like energy-preserving feedback mixing.
        mean=v.mean(axis=0)
        out=np.mean(v,axis=0)
        for i in range(len(self.delay)):
            b=self.buf[i];p=int(self.at[i]);other=(2*mean-v[i])
            filt=.72*other+.28*self.damp[i]
            self.damp[i]=filt[-1].copy()
            cross=filt[:,::-1]*.22+filt*.78
            b[(p+ix)%len(b)]=(.12*x+self.fb[i]*cross).astype(np.float32)
            self.at[i]=(p+len(x))%len(b)
        return out


def downstream_transfer(profile_path):
    """Read the actual CamillaDSP stereo filter chain, excluding playback gain.

    Returns 2x2 complex transfer functions. No master-volume values are read.
    """
    import yaml, soundfile as sf
    cfg=yaml.safe_load(Path(profile_path).read_text())
    filters=cfg.get('filters') or {};mixers=cfg.get('mixers') or {}
    matrix=np.zeros((2,2,len(FREQ)),dtype=np.complex128)
    matrix[0,0]=matrix[1,1]=1
    cache={}
    for stage in cfg.get('pipeline') or []:
        if stage['type']=='Mixer':
            mapping=mixers[stage['name']]['mapping']
            out=np.zeros_like(matrix)
            for row in mapping:
                for src in row.get('sources',[]):
                    gain=10**(float(src.get('gain',0))/20)
                    out[int(row['dest'])]+=gain*matrix[int(src['channel'])]
            matrix=out
        elif stage['type']=='Filter':
            for ch in stage.get('channels',[]):
                for name in stage.get('names',[]):
                    f=filters[name]
                    if f['type']=='Conv':
                        par=f['parameters']
                        if par['type']!='Wav':raise ValueError('Unsupported Conv type')
                        filename=str(Path(par['filename']).expanduser())
                        key=(filename,int(par['channel']))
                        if key not in cache:
                            wav,rate=sf.read(filename,always_2d=True,dtype='float64')
                            if rate!=FS:raise ValueError('Correction WAV must be 96 kHz')
                            signal=wav[:,key[1]]
                            n=max(FFT,1<<(len(signal)-1).bit_length())
                            response=np.fft.rfft(signal,n=n)
                            freq=np.fft.rfftfreq(n,1/FS)
                            cache[key]=np.interp(FREQ,freq,response.real)+1j*np.interp(FREQ,freq,response.imag)
                        matrix[int(ch)]*=cache[key]
                    elif f['type']=='Gain':
                        matrix[int(ch)]*=10**(float(f['parameters']['gain'])/20)
                    else:raise ValueError('Unsupported downstream filter '+f['type'])
        else:raise ValueError('Unsupported downstream stage '+stage['type'])
    return matrix

def active_profile_path():
    # The backend starts the processor BEFORE writing the new active-profile.
    # Use the currently selected device directory, not the old profile stem.
    provided=os.environ.get('SPATIAL_PROFILE')
    if provided:
        path=Path(provided).expanduser()
        if path.name!='adaptive-spatial-sources.yml' or not path.is_file():raise ValueError('Invalid SPATIAL_PROFILE')
        return path
    state=Path.home()/'.local/state/sway/audio-runtime/active-profile'
    selected=Path(state.read_text().strip())
    if len(selected.parts)!=2:raise ValueError('Cannot resolve selected headphone directory')
    path=Path.home()/'Documents/prefs/audio/filters'/selected.parent/'adaptive-spatial-sources.yml'
    if not path.is_file():raise FileNotFoundError(path)
    return path

def hall_transfer():
    """Linear late-hall response measured from its actual feedback network."""
    n=FS*2;out=np.zeros((2,2,len(FREQ)),dtype=np.complex128)
    for source in range(2):
        hall=Hall();imp=np.zeros((HOP,2),dtype=np.float32);imp[0,source]=1
        data=[]
        for block in range((n+HOP-1)//HOP):
            data.append(hall.block(imp));imp[:]=0
        ir=np.concatenate(data)[:n]
        for ear in range(2):
            nfft=max(FFT,1<<(n-1).bit_length())
            H=np.fft.rfft(ir[:,ear],n=nfft)
            grid=np.fft.rfftfreq(nfft,1/FS)
            out[ear,source]=np.interp(FREQ,grid,H.real)+1j*np.interp(FREQ,grid,H.imag)
    return out

class Renderer:
    def __init__(self,hrtf,post=None):
        self.hrtf=hrtf
        self.win=np.sqrt(np.hanning(FFT+1)[:-1])
        self.hist=np.zeros((FFT,2));self.ola=np.zeros((FFT,2));self.norm=np.zeros(FFT)
        self.power=np.ones((2,FFT//2+1))*1e-7
        self.cross=np.zeros(FFT//2+1,dtype=np.complex128)
        self.bal=np.zeros(FFT//2+1)
        self.level=np.ones(2)*1e-4
        self.depth=np.ones(2)*3.5
        self.gain=1.0
        self.post=np.eye(2,dtype=np.complex128)[:,:,None]*np.ones(len(FREQ)) if post is None else post
        self.hall_response=hall_transfer()
        self.hall=Hall()
        # Delay line stores original source channels; early reflection taps are
        # generated from the same input, preserving L and R independently.
        self.input_delay=np.zeros((32768,2),dtype=np.float32);self.delay_at=0
        self.angles=DIRECTIONS[:,0];self.elev=DIRECTIONS[:,1]
        self.reflection_gains=np.sqrt(np.mean(np.abs(hrtf[:,:,LOGBINS])**2,axis=2))
    def weights(self,az,el,width=22):
        d=(self.angles-az+180)%360-180
        return np.exp(-.5*(d/width)**2-.5*((self.elev-el)/22)**2)
    def hrtf_at(self,az,el):
        w=self.weights(np.clip(az,-100,100),np.clip(el,-45,60))
        w/=max(w.sum(),1e-12)
        return np.einsum('k,kef->ef',w,self.hrtf,optimize=False)
    def block(self,x):
        self.hist[:-HOP]=self.hist[HOP:];self.hist[-HOP:]=x
        spec=np.fft.rfft(self.hist*self.win[:,None],axis=0).T
        powers=np.abs(spec)**2
        self.power=.9*self.power+.1*powers
        self.cross=.9*self.cross+.1*spec[0]*spec[1].conj()
        bal=(self.power[1]-self.power[0])/(self.power.sum(axis=0)+1e-12)
        self.bal=.95*self.bal+.05*bal
        coherence=np.clip(np.abs(self.cross)**2/(self.power[0]*self.power[1]+1e-12),0,1)
        source_az=np.array([-52.,52.])
        angles=np.clip(source_az[:,None]+30*self.bal[None,:],-100,100)
        # Weighted HRTF bank with a stable stereo-driven frontal stage.
        spread=23+22*(1-coherence)
        delta=self.angles[None,:,None]-angles[:,None,:]
        w=np.exp(-.5*(delta/spread[None,None,:])**2)
        w*=np.exp(-.5*(self.elev[None,:,None]/(14+20*(1-coherence))[None,None,:])**2)
        w+=.005*(1-coherence)[None,None,:]
        w/=np.maximum(w.sum(axis=1,keepdims=True),1e-12)
        rms=np.sqrt(np.mean(x*x,axis=0)+1e-12)
        self.level=.995*self.level+.005*rms
        prominence=np.clip(rms/(self.level+1e-8),.35,2.5)
        self.depth=.97*self.depth+.03*np.clip(4-np.log(prominence),1.5,8)
        direct=np.einsum('ckf,kef->cef',w,self.hrtf,optimize=False)
        direct*=np.exp(-(self.depth[:,None,None]-1.5)*FREQ[None,None,:]/(FS*1.7))
        # Calibrate the complete frozen transfer: P0135 direct field, geometric
        # early reflections, late hall and the actual downstream Camilla filters.
        # Hall geometry changes slowly, so early paths are evaluated per block.
        early_response=np.zeros_like(direct)
        for channel in range(2):
            az=float(np.median(angles[channel,::32]));r=float(self.depth[channel]);src=r*unit(az,0)
            for wall,reflectivity in REFLECT:
                img=image(src,wall);path=float(np.linalg.norm(img))
                delay=int(round((path-r)/C*FS))
                if delay<0:continue
                ra,re=direction(img)
                weights=self.weights(np.clip(ra,-100,100),np.clip(re,-45,60))
                weights/=max(weights.sum(),1e-12)
                ear_gain=weights@self.reflection_gains
                early_response[channel]+=((.16*reflectivity*r/max(path,1.0))*ear_gain[:,None]
                                          *np.exp(-2j*np.pi*FREQ[None,:]*delay/FS))
        complete=direct+early_response
        # Hall output is 0.25 * late(direct + 0.5*early).
        late_input=direct+.5*early_response
        complete+=.25*np.einsum('aef,eif->aif',late_input,self.hall_response,optimize=False)
        complete=np.einsum('oef,cef->cof',self.post,complete,optimize=False)
        # Signed log-frequency area of all active source-to-ear curves.
        db=20*np.log10(np.maximum(np.abs(complete[:,:,LOGBINS]),1e-9))
        desired=10**(-db.mean()/20)
        self.gain=.9*self.gain+.1*desired
        ears=np.einsum('cf,cef->ef',spec,direct,optimize=False)
        frame=np.fft.irfft(ears,n=FFT,axis=1).T*self.win[:,None]
        self.ola+=frame;self.norm+=self.win**2
        dry=(self.ola[:HOP]/np.maximum(self.norm[:HOP,None],1e-7)).astype(np.float32)
        self.ola[:-HOP]=self.ola[HOP:];self.ola[-HOP:]=0
        self.norm[:-HOP]=self.norm[HOP:];self.norm[-HOP:]=0
        # Geometric image-source reflections: each input channel has its own
        # physical source. Direction and delay follow the image-source path.
        ix=np.arange(HOP);early=np.zeros((HOP,2),dtype=np.float32)
        for channel in range(2):
            az=float(np.median(angles[channel,::32]));r=float(self.depth[channel])
            src=r*unit(az,0)
            for wall,reflectivity in REFLECT:
                img=image(src,wall)
                path=float(np.linalg.norm(img));delay=int(round((path-r)/C*FS))
                if delay<HOP or delay>=len(self.input_delay)-HOP:continue
                tap=self.input_delay[(self.delay_at+ix-delay)%len(self.input_delay),channel]
                ra,re=direction(img)
                # HRTF reflection direction is approximated by broadband ear
                # gains; true per-reflection convolution is a future refinement.
                weights=self.weights(np.clip(ra,-100,100),np.clip(re,-45,60))
                weights/=max(weights.sum(),1e-12)
                ear_gain=weights@self.reflection_gains
                gain=.16*reflectivity*r/max(path,1.0)
                early+=tap[:,None]*(gain*ear_gain)[None,:]
        self.input_delay[(self.delay_at+ix)%len(self.input_delay)]=x
        self.delay_at=(self.delay_at+HOP)%len(self.input_delay)
        wet=self.hall.block(dry+.5*early)
        return ((dry+early+.25*wet)*self.gain).astype('<f4')

def read_exact(stream,n):
    b=bytearray()
    while len(b)<n:
        chunk=stream.read(n-len(b))
        if not chunk:break
        b.extend(chunk)
    return b

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--self-test',action='store_true');a=ap.parse_args()
    if a.self_test:
        h=np.full((len(DIRECTIONS),2,FFT//2+1),.5,dtype=np.complex64)
        r=Renderer(h);rng=np.random.default_rng(2)
        for _ in range(24):
            y=r.block(rng.normal(0,.02,(HOP,2)).astype(np.float32))
            assert y.shape==(HOP,2) and np.isfinite(y).all()
        print('PASS: geometric hall synthetic 96 kHz stereo blocks');return
    r=Renderer(bank(),downstream_transfer(active_profile_path()))
    cap=subprocess.Popen(['/run/current-system/sw/bin/arecord','-q','-D','hw:Loopback,1,0','-r','96000','-f','S32_LE','-c','2','-t','raw'],stdout=subprocess.PIPE)
    try:
        while True:
            raw=read_exact(cap.stdout,HOP*8)
            if not raw:break
            if len(raw)!=HOP*8:raise RuntimeError('Incomplete capture block')
            x=np.frombuffer(raw,dtype='<i4').astype(np.float32).reshape(HOP,2)/2147483648.
            sys.stdout.buffer.write(r.block(x).tobytes())
    except BrokenPipeError:pass
    finally:
        cap.terminate();cap.wait(timeout=3)
if __name__=='__main__':main()
