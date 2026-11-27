"""Sentence embeddings on the CPU: all-MiniLM-L6-v2 through onnxruntime.

The model files are pinned to one Hugging Face revision and checked against
their SHA-256. Heavy imports happen only when a model is loaded, so commands
that need no embedding start fast.
"""

import hashlib
import os
import urllib.request
from pathlib import Path

REPO = "sentence-transformers/all-MiniLM-L6-v2"
REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
MODEL_ID = f"all-MiniLM-L6-v2@{REVISION[:7]}"  # stored with every vector
FILES = {  # local name -> (path in the repo, sha256)
    "model.onnx": ("onnx/model.onnx", "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452"),
    "tokenizer.json": ("tokenizer.json", "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037"),
}
MAX_TOKENS = 256  # the model's limit; longer text is cut
THREADS = 4  # onnxruntime would otherwise start one thread per core in every process
EMBED_CHARS = 1000  # title and opening lines; the tokenizer cuts the rest


class ModelMissing(Exception):
    pass


def model_dir(home: Path) -> Path:
    return home / "models" / MODEL_ID


def embed_text(title: str, body: str) -> str:
    """A post's own title and opening lines; a reply (no title) embeds only its body,
    so no vector depends on another post that may be purged."""
    return f"{title}\n{body}".strip()[:EMBED_CHARS]


def fetch(dest: Path) -> None:
    """Download the pinned model files into dest, verifying each hash."""
    dest.mkdir(parents=True, exist_ok=True)
    for name, (path, sha) in FILES.items():
        target = dest / name
        if target.exists():
            continue
        url = f"https://huggingface.co/{REPO}/resolve/{REVISION}/{path}"
        partial = target.with_suffix(target.suffix + ".partial")
        digest = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=60) as r, open(partial, "wb") as f:
            while chunk := r.read(1 << 20):
                digest.update(chunk)
                f.write(chunk)
        if digest.hexdigest() != sha:
            partial.unlink()
            raise RuntimeError(f"{url} has sha256 {digest.hexdigest()}, expected {sha}")
        os.replace(partial, target)


class Embedder:
    def __init__(self, directory: Path):
        if not all((directory / name).exists() for name in FILES):
            raise ModelMissing(f"embedding model not found in {directory}")
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_truncation(MAX_TOKENS)
        self.tokenizer.enable_padding()
        options = ort.SessionOptions()
        options.intra_op_num_threads = THREADS
        options.inter_op_num_threads = 1
        options.log_severity_level = 3
        self.session = ort.InferenceSession(
            str(directory / "model.onnx"), options, providers=["CPUExecutionProvider"]
        )

    def embed(self, texts: list[str]):
        """Return unit-length float32 vectors, one row per text (mean pooling)."""
        np = self.np
        encoded = self.tokenizer.encode_batch(texts)
        ids = np.array([e.ids for e in encoded], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
        hidden = self.session.run(
            None, {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
        )[0]
        weights = mask[..., None].astype(np.float32)
        vectors = (hidden * weights).sum(axis=1) / weights.sum(axis=1).clip(min=1e-9)
        vectors /= np.linalg.norm(vectors, axis=1, keepdims=True).clip(min=1e-12)
        return vectors.astype("<f4")
