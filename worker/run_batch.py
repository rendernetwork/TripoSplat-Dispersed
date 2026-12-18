"""Instrument the copied production batch runner; apply the two tested fixes."""
from pathlib import Path
import hashlib, json, resource, shutil, sys, time
import numpy as np
import torch
from plyfile import PlyData
import triposplat
import triposplat_batch as production

model_root=Path(__file__).resolve().parent
# Each GPU owns its private inbox, progress and report. Outputs share one dataset
# directory; globally unique manifest names prevent workers writing the same asset.
root=Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else model_root
jobs=root/'jobs'; dataset=jobs/'datasets'
assert not (jobs/'inbox').exists(), 'Use a fresh result directory'
(jobs/'inbox').mkdir(parents=True)
if root != model_root:
    dataset.symlink_to(model_root/'jobs'/'datasets', target_is_directory=True)
manifest=json.loads((root/'input-manifest.json').read_text())
for item in manifest:
    src=model_root/'inputs'/item['name']
    assert hashlib.sha256(src.read_bytes()).hexdigest()==item['sha256']
    shutil.copy2(src,jobs/'inbox'/src.name)

def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):h.update(block)
    return h.hexdigest()

def atomic(name,value):
    target=root/name; temp=target.with_suffix('.tmp')
    temp.write_text(json.dumps(value,indent=2)); temp.replace(target)

def verify_asset(folder):
    ply=next(folder.glob('*.ply')); splat=next(folder.glob('*.splat'))
    vertices=PlyData.read(str(ply))['vertex'].data
    assert len(vertices)==393216
    assert all(np.isfinite(vertices[n]).all() for n in vertices.dtype.names)
    packed=np.fromfile(splat,dtype=np.uint8).reshape(-1,32)
    assert len(packed)==393216
    values=packed[:,:24].copy().view('<f4').reshape(-1,6)
    assert np.isfinite(values).all() and (values[:,3:6]>0).all()
    result={'gaussians':len(vertices),'all_ply_floats_finite':True,'splat_geometry_valid':True,
            'ply_bytes':ply.stat().st_size,'splat_bytes':splat.stat().st_size,
            'ply_sha256':sha(ply),'splat_sha256':sha(splat)}
    atomic_file=folder/'validation.json'; atomic_file.write_text(json.dumps(result,indent=2))
    return result

original_encode=triposplat.TripoSplatPipeline.encode_image
def seeded_encode(self,image,generator=None):
    if generator is not None:
        torch.manual_seed(generator.initial_seed()); torch.cuda.manual_seed_all(generator.initial_seed())
    return original_encode(self,image,generator=generator)
triposplat.TripoSplatPipeline.encode_image=seeded_encode
original_ply=triposplat.Gaussian._get_ply_data
def finite_ply(self,transform=None):
    values=list(original_ply(self,transform=transform))
    values[3]=(self._opacity.float()+self.opacity_bias_val.float()).detach().cpu().numpy()
    assert np.isfinite(values[3]).all()
    return tuple(values)
triposplat.Gaussian._get_ply_data=finite_ply

observations=[]; active=None; pipeline=None; model_load=None; inference_count=0
original_init=triposplat.TripoSplatPipeline.__init__
def load(self,*a,**kw):
    global pipeline,model_load
    started=time.perf_counter(); original_init(self,*a,**kw); torch.cuda.synchronize()
    model_load=time.perf_counter()-started; pipeline=self
triposplat.TripoSplatPipeline.__init__=load

def finish_active():
    global active
    if active is None:return
    torch.cuda.synchronize()
    record={'input':active['input'],'processing_seconds':time.perf_counter()-active['start'],
            'peak_allocated_bytes':torch.cuda.max_memory_allocated(),
            'allocated_at_end_bytes':torch.cuda.memory_allocated(),
            'reserved_at_end_bytes':torch.cuda.memory_reserved(),
            'cpu_peak_rss_kib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            'free_disk_bytes':shutil.disk_usage(root).free}
    folder=dataset/production.slug_for(Path(active['input']).stem)
    try:
        record.update(verify_asset(folder))
        assert (jobs/'completed'/active['input']).exists()
        record['state']='complete'
    except Exception as exc:
        record['state']='failed';record['error']=str(exc)
    observations.append(record);atomic('progress.json',{'model_load_seconds':model_load,'runs':observations})
    print('PROGRESS',len(observations),record['state'],record['processing_seconds'],flush=True)
    active=None

original_preprocess=triposplat.TripoSplatPipeline.preprocess_image
def preprocess(self,path,*a,**kw):
    global active
    finish_active()
    if shutil.disk_usage(root).free<1536*1024**2:raise SystemExit('Free disk below 1.5 GiB; preserve results and stop')
    torch.cuda.synchronize(); torch.cuda.reset_peak_memory_stats()
    active={'input':Path(path).name,'start':time.perf_counter()}
    return original_preprocess(self,path,*a,**kw)
triposplat.TripoSplatPipeline.preprocess_image=preprocess
original_sample=triposplat.TripoSplatPipeline.sample_latent
def sample(self,*a,**kw):
    global inference_count
    inference_count+=1
    return original_sample(self,*a,**kw)
triposplat.TripoSplatPipeline.sample_latent=sample

from datetime import datetime, timezone

if not manifest:
    raise SystemExit("Empty batch")
started_at = datetime.now(timezone.utc).isoformat()
started = time.perf_counter()
sys.argv = [
    "triposplat_batch.py", "--root", str(jobs), "--triposplat-repo", str(model_root),
    "--num-gaussians", "393216", "--guidance-scale", "4.5",
    "--seeds", "42", "--splat",
]
try:
    exit_code = production.main()
finally:
    finish_active()
wall = time.perf_counter() - started

expected = {item["name"] for item in manifest}
seen = {observation["input"] for observation in observations}
complete = [record for record in observations if record["state"] == "complete"]
seconds = np.array([record["processing_seconds"] for record in complete])
report = {
    "state": "passed" if len(complete) == len(expected) and seen == expected else "partial",
    "started_at_utc": started_at,
    "finished_at_utc": datetime.now(timezone.utc).isoformat(),
    "gpu": torch.cuda.get_device_name(0),
    "vram_total_bytes": torch.cuda.get_device_properties(0).total_memory,
    "peak_allocated_bytes": max((item["peak_allocated_bytes"] for item in observations), default=0),
    "torch": torch.__version__,
    "cuda": torch.version.cuda,
    "input_count": len(manifest),
    "completed_count": len(complete),
    "model_load_seconds": model_load,
    "batch_wall_seconds": wall,
    "processing_mean_seconds": float(seconds.mean()) if len(seconds) else None,
    "processing_median_seconds": float(np.median(seconds)) if len(seconds) else None,
    "processing_p95_seconds": float(np.percentile(seconds, 95)) if len(seconds) else None,
    "processing_max_seconds": float(seconds.max()) if len(seconds) else None,
    "output_bytes": sum(p.stat().st_size for item in manifest
                        for p in (dataset/production.slug_for(Path(item["name"]).stem)).rglob("*")
                        if p.is_file()),
    "settings": {"preset":"T2","count":393216,"cfg":4.5,"steps":20,"shift":3.0,"erode_radius":1,"seed":42},
    "production_exit_code": exit_code,
    "inference_count": inference_count,
    "missing_inputs": sorted(expected - seen),
    "runs": observations,
}
atomic("batch-report.json", report)
print(json.dumps({key: value for key, value in report.items() if key != "runs"}, indent=2), flush=True)
raise SystemExit(0 if report["state"] == "passed" else 2)
