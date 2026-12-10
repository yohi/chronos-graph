"""Build-stage only: fetch the pinned embedding model and write its manifest.

Usage: python download_model.py <revision> <target_dir>

The runtime never downloads anything (HF_HUB_OFFLINE=1); startup checks the
manifest written here against REMOTE_MODEL_REVISION and EMBEDDING_DIMENSION.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from huggingface_hub import snapshot_download

REPO_ID = "cl-nagoya/ruri-v3-310m"
DIMENSION = 768
ALLOW_PATTERNS = [
    "modules.json",
    "config.json",
    "config_sentence_transformers.json",
    "sentence_bert_config.json",
    "model.safetensors",
    "tokenizer.json",
    "tokenizer.model",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "1_Pooling/config.json",
]


def main(revision: str, target: Path) -> None:
    if not revision:
        raise SystemExit("MODEL_REVISION is required")
    snapshot_download(
        repo_id=REPO_ID,
        revision=revision,
        local_dir=target,
        allow_patterns=ALLOW_PATTERNS,
    )
    manifest = {"repo_id": REPO_ID, "revision": revision, "dimension": DIMENSION}
    (target / "chronos-model.json").write_text(json.dumps(manifest, indent=2) + "\n")
    # snapshot_download keeps a download cache under local_dir; it is not needed at runtime.
    cache = target / ".cache"
    if cache.exists():
        import shutil

        shutil.rmtree(cache)


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
