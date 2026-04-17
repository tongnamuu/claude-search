"""BGE-M3 임베딩 모듈 — 실수 감지용 시맨틱 검색."""

import json
from pathlib import Path

SEED_FILE = Path(__file__).parent / "mistake_seeds.json"
MODEL_NAME = "BAAI/bge-m3"
MAX_TEXT_LENGTH = 400

_model = None
_seed_cache = None


def _get_model():
    """모델 lazy-load."""
    global _model
    if _model is None:
        from sentence_transformers import SentenceTransformer
        print(f"임베딩 모델 로드 중: {MODEL_NAME}")
        _model = SentenceTransformer(MODEL_NAME)
        print("모델 로드 완료")
    return _model


def embed_texts(texts: list[str], batch_size: int = 64) -> list[list[float]]:
    """텍스트 리스트를 임베딩 벡터로 변환. 400자로 truncation."""
    model = _get_model()
    truncated = [t[:MAX_TEXT_LENGTH] for t in texts]
    embeddings = model.encode(truncated, batch_size=batch_size, normalize_embeddings=True)
    return embeddings.tolist()


def load_seed_embeddings() -> list[dict]:
    """mistake_seeds.json 로드 + 임베딩 계산 (캐싱)."""
    global _seed_cache
    if _seed_cache is not None:
        return _seed_cache

    seeds = json.loads(SEED_FILE.read_text())
    texts = [s["text"] for s in seeds]
    embeddings = embed_texts(texts)

    _seed_cache = []
    for seed, embedding in zip(seeds, embeddings):
        _seed_cache.append({
            "text": seed["text"],
            "category": seed["category"],
            "embedding": embedding,
        })
    return _seed_cache
