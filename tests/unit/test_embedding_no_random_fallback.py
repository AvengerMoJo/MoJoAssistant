"""The Hugging Face embedding backend must fail loudly, never substitute random vectors.

Regression: a broken `triton` install made `import sentence_transformers` fail. The backend
silently swapped in a deterministic random backend, so ~2,600 saved memories got meaningless
vectors and every search returned nothing, with no error anywhere.
"""
import pytest

from mojo_memory.embeddings.backends import huggingface_backend as hf


def test_unimportable_sentence_transformers_raises(monkeypatch):
    monkeypatch.setattr(hf, "SentenceTransformer", None)
    monkeypatch.setattr(hf, "_IMPORT_ERROR", ImportError("cannot import name 'ir'"))
    with pytest.raises(hf.EmbeddingModelUnavailable, match="cannot be imported"):
        hf.HuggingFaceBackend(model_name="BAAI/bge-m3")


def test_model_load_failure_raises(monkeypatch):
    def boom(*a, **k):
        raise OSError("weights missing")

    monkeypatch.setattr(hf, "SentenceTransformer", boom)
    with pytest.raises(hf.EmbeddingModelUnavailable, match="failed to load"):
        hf.HuggingFaceBackend(model_name="BAAI/bge-m3")


def test_encode_failure_propagates_instead_of_fabricating_a_vector(monkeypatch):
    class Model:
        def get_sentence_embedding_dimension(self):
            return 4

        def encode(self, *a, **k):
            raise RuntimeError("device error")

    monkeypatch.setattr(hf, "SentenceTransformer", lambda *a, **k: Model())
    backend = hf.HuggingFaceBackend(model_name="BAAI/bge-m3")
    with pytest.raises(RuntimeError, match="device error"):
        backend.get_text_embedding("hello")
    with pytest.raises(RuntimeError, match="device error"):
        backend.get_batch_embeddings(["hello"])
