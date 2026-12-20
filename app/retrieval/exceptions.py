class RetrievalError(Exception):
    """Base error for chunking, embedding, indexing, and retrieval failures."""


class IndexNotBuiltError(RetrievalError):
    """Raised when querying a vector index that has not been built yet."""


class EmbeddingModelMismatchError(RetrievalError):
    """Raised when querying or appending to an index built with a different model or dimension."""
