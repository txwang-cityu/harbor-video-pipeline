#!/usr/bin/env python3
"""Build a source-only, checksum-verifiable portable handoff. No run data/keys."""
from pathlib import Path
import hashlib
import io
import json
import tarfile

root = Path(__file__).resolve().parents[1]
version = '0.1.0'
output = root / 'dist'
output.mkdir(exist_ok=True)
name = f'harbor-video-pipeline-{version}'
paths = [root / n for n in ('README.md', 'pyproject.toml', 'uv.lock', '.gitignore')]
for directory in ('src', 'tests', 'docs', 'scripts'):
    paths.extend(p for p in (root / directory).rglob('*') if p.is_file()
                 and '__pycache__' not in p.parts and p.suffix not in ('.pyc', '.key'))
paths = sorted(set(paths))
checksums = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
archive = output / f'{name}.tar.gz'
with tarfile.open(archive, 'w:gz') as bundle:
    for p in paths:
        if p.is_symlink():
            raise ValueError(f'No symlinks allowed in portable package: {p}')
        bundle.add(p, arcname=f'{name}/{p.relative_to(root)}', recursive=False)
    manifest = (json.dumps(checksums, indent=2) + '\n').encode()
    info = tarfile.TarInfo(f'{name}/PACKAGE_MANIFEST.json')
    info.size = len(manifest)
    info.mode = 0o644
    bundle.addfile(info, io.BytesIO(manifest))
checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
(archive.with_suffix(archive.suffix + '.sha256')).write_text(f'{checksum}  {archive.name}\n')
print(json.dumps({'archive': str(archive), 'bytes': archive.stat().st_size,
                  'files': len(paths)+1, 'sha256': checksum}, indent=2))
