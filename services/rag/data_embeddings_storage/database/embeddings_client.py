import json 
import asyncio
import time
import numpy as np
from botocore.config import Config

from common.utils.settings import aws_client
from common.utils.settings import MODEL_ID, EMBEDDING_DIMENSION

BEDROCK_CLIENT_CONFIG = Config(
    connect_timeout=5,
    read_timeout=20,
    retries={"mode": "adaptive", "max_attempts": 10},
)

MAX_TEXTS_PER_REQUEST = 96

EMBED_TOKENS_PER_MINUTE = 60_000
CHARS_PER_TOKEN = 4


def parse_batch_embeddings(response_body, expected_count):
    embeddings_obj = response_body.get('embeddings')
    embeddings_list = embeddings_obj.get('float') if isinstance(embeddings_obj, dict) else embeddings_obj
    if not isinstance(embeddings_list, list):
        raise ValueError(f"Unexpected response format. Keys: {list(response_body.keys())}")
    if len(embeddings_list) != expected_count:
        raise ValueError(f"Expected {expected_count} embedding(s) from Bedrock, got {len(embeddings_list)}")
    return [np.array(vector, dtype=np.float32) for vector in embeddings_list]


def estimate_tokens(texts):
    return max(1, sum(len(text) for text in texts) // CHARS_PER_TOKEN)


class TokenRateLimiter:
    def __init__(self, tokens_per_minute, clock=time.monotonic, sleep=asyncio.sleep):
        self.capacity = float(tokens_per_minute)
        self.rate_per_second = tokens_per_minute / 60.0
        self._clock = clock
        self._sleep = sleep
        self._available = 0.0
        self._updated = clock()
        self._lock = None

    def _refill(self):
        now = self._clock()
        self._available = min(self.capacity, self._available + (now - self._updated) * self.rate_per_second)
        self._updated = now

    async def acquire(self, tokens):
        if self.capacity <= 0:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        tokens = min(tokens, self.capacity)
        async with self._lock:
            self._refill()
            if self._available < tokens:
                await self._sleep((tokens - self._available) / self.rate_per_second)
                self._refill()
            self._available -= tokens


class BedrockEmbeddingClient:

    def __init__(self):
        self.client = aws_client('bedrock-runtime', config=BEDROCK_CLIENT_CONFIG)
        self.model_id = MODEL_ID
        self.dimension = EMBEDDING_DIMENSION
        self.rate_limiter = TokenRateLimiter(EMBED_TOKENS_PER_MINUTE)

    def invoke_model_batch_sync(self, texts):
        if not texts:
            return []
        if len(texts) > MAX_TEXTS_PER_REQUEST:
            raise ValueError(f"At most {MAX_TEXTS_PER_REQUEST} texts per request, got {len(texts)}")
        if any(not text or not str(text).strip() for text in texts):
            raise ValueError("Cannot generate embedding for empty text")
        response = self.client.invoke_model(
            modelId=self.model_id,
            contentType='application/json',
            accept='application/json',
            body=json.dumps({"texts": list(texts), "input_type": "search_document"})
        )
        return parse_batch_embeddings(json.loads(response['body'].read()), len(texts))

    async def batch_get_embeddings(self, texts, max_concurrent_requests=10):

        texts = list(texts)
        groups = [texts[i:i + MAX_TEXTS_PER_REQUEST] for i in range(0, len(texts), MAX_TEXTS_PER_REQUEST)]
        semaphore = asyncio.Semaphore(max_concurrent_requests)
        loop = asyncio.get_running_loop()

        async def bounded_request(group):
            async with semaphore:
                await self.rate_limiter.acquire(estimate_tokens(group))
                return await loop.run_in_executor(None, self.invoke_model_batch_sync, group)

        group_results = await asyncio.gather(*(bounded_request(group) for group in groups), return_exceptions=True)
        results = []
        for group, group_result in zip(groups, group_results):
            results.extend([group_result] * len(group) if isinstance(group_result, Exception) else group_result)
        return results

