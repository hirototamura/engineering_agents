"""Create private, checksummed workspace evidence packs; never include credentials."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import zipfile

from restore_workspace import RECORD_DIRECTORY, _record_directory

RECORD_PACK = "wabi-record-evidence-objects"
PACKS = {
    "engineering-agents-results": [
        "engineering_agents/experiments/eclss/results",
        "engineering_agents/experiments/balancing_cube/results",
    ],
    RECORD_PACK: [f"{RECORD_DIRECTORY}/projects/balancing-cube/store/commits"],
    "cube-results": ["balancing-cube-simulation/results"],
    "research-reports": ["reports"],
    "cad-source-inputs": ["Self balancing cube (cubli) - 6695891", "Self_Balancing_Cube_BOM.xlsx"],
    "website-cad": ["engineering_agents/website/public/cube-cad"],
    "downloadable-archives": ["engineering_agents/experiments/balancing_cube/results", "balancing-cube-simulation/results", "reports"],
}


def allowed(path: Path) -> bool:
    return not any(part in {".git", "__pycache__", ".DS_Store", ".vercel", "node_modules"}
                   or part.startswith((".env", ".venv")) for part in path.parts)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("workspace", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    manifest = {"schema_version": 1, "visibility": "private", "assets": []}
    for name, roots in PACKS.items():
        dest = args.output / (name + ".zip")
        count = 0
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            for root in roots:
                source = args.workspace / root
                if name == RECORD_PACK:
                    source = args.workspace / _record_directory(args.workspace) / Path(root).relative_to(RECORD_DIRECTORY)
                if not source.exists():
                    raise FileNotFoundError(source)
                for path in sorted(source.rglob("*")) if source.is_dir() else [source]:
                    rel = path.relative_to(args.workspace)
                    if not path.is_file() or path.is_symlink() or not allowed(rel):
                        continue
                    if name == RECORD_PACK and "objects" not in rel.parts:
                        continue  # Canonical records are in Git; indexes are rebuilt.
                    if (path.suffix in {".zip", ".gz"}) != (name == "downloadable-archives"):
                        continue  # Keep original downloadable files in a separate pack.
                    archived_path = Path(RECORD_DIRECTORY, *rel.parts[1:]) if name == RECORD_PACK else rel
                    archive.write(path, archived_path.as_posix())
                    count += 1
        with dest.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        entry = {"name": dest.name, "sha256": sha, "size": dest.stat().st_size, "files": count}
        manifest["assets"].append(entry)
        print(json.dumps(entry), flush=True)
    (args.output / "evidence-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    main()
