"""Offline desktop embeddings. The bundled model has no network or credential path."""

import asyncio
import hashlib
import threading
from pathlib import Path

import numpy as np
from esperanto import EmbeddingModel
from esperanto.common_types import Model as ModelInfo
from loguru import logger

NAME = "bge-small-zh-v1.5"
DIRECTORY = Path(__file__).resolve().parents[1] / "models" / NAME
FILES = {
    "model_quantized.onnx": "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
}
_lock = threading.Lock()
_engine = None


def _load():
    global _engine
    if _engine is None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        for filename, expected in FILES.items():
            with (DIRECTORY / filename).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"Corrupt bundled model file: {filename}")
        tokenizer = Tokenizer.from_file(str(DIRECTORY / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=512)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        session = ort.InferenceSession(
            str(DIRECTORY / "model_quantized.onnx"),
            options,
            providers=["CPUExecutionProvider"],
        )
        _engine = tokenizer, session
    return _engine


class LocalEmbedding(EmbeddingModel):
    @property
    def provider(self):
        return "builtin"

    def _get_default_model(self):
        return NAME

    def _get_models(self):
        return [ModelInfo(id=NAME, owned_by="BAAI", context_window=512)]

    async def aembed(self, texts, **kwargs):
        return await asyncio.to_thread(self.embed, texts)

    def embed(self, texts, **kwargs):
        # Bound memory and CPU contention across concurrent worker jobs.
        with _lock:
            tokenizer, session = _load()
            result = []
            for text in texts:
                encoded = tokenizer.encode(text)
                # Include overflow for long notes. Pool normalized CLS vectors
                # by token count, so a short final window cannot dominate.
                total = np.zeros(512, dtype=np.float32)
                for part in [encoded, *encoded.overflowing]:
                    ids = np.array([part.ids], dtype=np.int64)
                    hidden = session.run(
                        ["last_hidden_state"],
                        {
                            "input_ids": ids,
                            "attention_mask": np.ones_like(ids),
                            "token_type_ids": np.zeros_like(ids),
                        },
                    )[0]
                    cls = hidden[0, 0]
                    total += cls * (
                        max(1, len(part.ids) - 2) / max(np.linalg.norm(cls), 1e-12)
                    )
                norm = np.linalg.norm(total)
                if not np.isfinite(norm) or norm == 0:
                    raise ValueError("Invalid local embedding")
                result.append((total / norm).tolist())
            return result


async def register_local_embedding():
    from open_notebook.ai.models import DefaultModels, Model
    from open_notebook.database.repository import repo_query

    # Never select a broken bundle or silently change an existing vector space.
    await LocalEmbedding(model_name=NAME).aembed(["本地向量测试"])
    models = await Model.get_models_by_type("embedding")
    local = next(
        (m for m in models if m.provider == "builtin" and m.name == NAME), None
    )
    if local is None:
        local = Model(provider="builtin", name=NAME, type="embedding")
        await local.save()
    defaults = await DefaultModels.get_instance()
    if defaults.default_embedding_model:
        return
    for table in ("source_embedding", "note", "source_insight"):
        if await repo_query(
            f"SELECT id FROM {table} WHERE embedding != NONE AND array::len(embedding) > 0 LIMIT 1"
        ):
            logger.warning(
                "Existing vectors found without a default. Select a model before rebuilding."
            )
            return
    defaults.default_embedding_model = local.id
    await defaults.update()
    logger.info("Enabled offline embeddings: {}", NAME)
