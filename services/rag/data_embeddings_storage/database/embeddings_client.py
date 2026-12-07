import json
import asyncio
import time
import numpy as np
from botocore.config import Config

from common.utils.helper import Helper
from common.utils.settings import aws_client
from common.utils.settings import MODEL_ID, EMBEDDING_DIMENSION

BEDROCK_CLIENT_CONFIG = Config(
    connect_timeout=Helper.get_int_property("embed_connect_timeout_seconds"),
    read_timeout=Helper.get_int_property("embed_read_timeout_seconds"),
    retries={"mode": "standard", "total_max_attempts": Helper.get_int_property("embed_max_attempts")},
)
MAX_TEXTS_PER_REQUEST = Helper.get_int_property("embed_max_texts_per_request")
MAX_CONCURRENT_REQUESTS = Helper.get_int_property("embed_max_concurrent_requests")
EMBED_TOKENS_PER_MINUTE = Helper.get_int_property("embed_tokens_per_minute")
EMBED_MAX_CONCURRENT_WORKERS = Helper.get_int_property("embed_max_concurrent_workers")
CHARS_PER_TOKEN = Helper.get_int_property("embed_chars_per_token")


def tokens_per_minute_per_worker(tokens_per_minute, workers):
    """Each embeddings Lambda's share of the budget; a share under 1 token/minute is a config error."""
    share = tokens_per_minute // workers if workers >= 1 else 0
    if share < 1:
        raise ValueError(
            f"embed_tokens_per_minute ({tokens_per_minute}) / embed_max_concurrent_workers ({workers}) "
            "must give each embeddings Lambda at least 1 token per minute."
        )
    return share


# Checked at import, so a bad INI fails at startup rather than on the first embed.
TOKENS_PER_MINUTE_PER_WORKER = tokens_per_minute_per_worker(EMBED_TOKENS_PER_MINUTE, EMBED_MAX_CONCURRENT_WORKERS)


def estimate_tokens(texts):
    return sum(len(str(text)) // CHARS_PER_TOKEN + 1 for text in texts)


class TokenRateLimiter:
    """Paces requests to tokens_per_minute. Starts full; a caller that overdraws waits off the debt."""

    def __init__(self, tokens_per_minute, clock=time.monotonic, sleep=asyncio.sleep):
        self.capacity = tokens_per_minute
        self._rate = tokens_per_minute / 60.0
        self._available = float(tokens_per_minute)
        self._clock = clock
        self._sleep = sleep
        self._updated = clock()

    async def acquire(self, tokens, cancelled=None):
        now = self._clock()
        self._available = min(self.capacity, self._available + (now - self._updated) * self._rate)
        self._updated = now
        self._available -= tokens
        if self._available >= 0:
            return True
        delay = -self._available / self._rate
        if cancelled is None:
            await self._sleep(delay)
            return True
        sleeping = asyncio.ensure_future(self._sleep(delay))
        stopping = asyncio.ensure_future(cancelled.wait())
        try:
            await asyncio.wait({sleeping, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeping.cancel()
            stopping.cancel()
        if cancelled.is_set():
            self._available += tokens  # never sent
            return False
        return True


def parse_batch_embeddings(response_body, expected_count):
    embeddings_obj = response_body.get('embeddings')
    embeddings_list = embeddings_obj.get('float') if isinstance(embeddings_obj, dict) else embeddings_obj
    if not isinstance(embeddings_list, list):
        raise ValueError(f"Unexpected response format. Keys: {list(response_body.keys())}")
    if len(embeddings_list) != expected_count:
        raise ValueError(f"Expected {expected_count} embedding(s) from Bedrock, got {len(embeddings_list)}")
    return [np.array(vector, dtype=np.float32) for vector in embeddings_list]


_shared_rate_limiter = None


def shared_rate_limiter():
    """One limiter per process. A warm Lambda embeds one file per invocation; sharing the limiter makes it
    remember what earlier files sent, so back-to-back small files are paced instead of each starting full."""
    global _shared_rate_limiter
    if _shared_rate_limiter is None:
        _shared_rate_limiter = TokenRateLimiter(TOKENS_PER_MINUTE_PER_WORKER)
    return _shared_rate_limiter


def plan_request_groups(texts, max_texts=MAX_TEXTS_PER_REQUEST, max_tokens=None):
    """Split texts, in order, into requests of at most max_texts texts and (if given) max_tokens tokens."""
    groups, group, group_tokens = [], [], 0
    for text in texts:
        tokens = estimate_tokens([text])
        if group and (len(group) == max_texts or (max_tokens is not None and group_tokens + tokens > max_tokens)):
            groups.append(group)
            group, group_tokens = [], 0
        group.append(text)
        group_tokens += tokens
    if group:
        groups.append(group)
    return groups


class BedrockEmbeddingClient:

    def __init__(self, rate_limiter=None):
        self.client = aws_client('bedrock-runtime', config=BEDROCK_CLIENT_CONFIG)
        self.model_id = MODEL_ID
        self.dimension = EMBEDDING_DIMENSION
        self.rate_limiter = rate_limiter or shared_rate_limiter()

    def invoke_model_batch_sync(self, texts):
        """Embed up to MAX_TEXTS_PER_REQUEST texts in one call."""
        if not texts:
            return []
        if len(texts) > MAX_TEXTS_PER_REQUEST:
            raise ValueError(f"At most {MAX_TEXTS_PER_REQUEST} texts per request, got {len(texts)}")
        if any(not text or not str(text).strip() for text in texts):
            raise ValueError("Cannot generate embedding for empty text")
        try:
            response = self.client.invoke_model(
                modelId=self.model_id,
                contentType='application/json',
                accept='application/json',
                body=json.dumps({"texts": list(texts), "input_type": "search_document"})
            )
        except Exception as e:
            print(f"Error invoking model '{self.model_id}' for {len(texts)} text(s): {type(e).__name__}: {e}")
            raise
        return parse_batch_embeddings(json.loads(response['body'].read()), len(texts))

    async def batch_get_embeddings(self, texts, max_concurrent_requests=MAX_CONCURRENT_REQUESTS,
                                   stop_on_failure=False):
        """Embed texts; each result is a vector or the exception for its request.

        With stop_on_failure, once a request fails the requests not yet sent are skipped, not sent and retried.
        """
        texts = list(texts)
        groups = plan_request_groups(texts, max_tokens=self.rate_limiter.capacity)
        semaphore = asyncio.Semaphore(max_concurrent_requests)
        loop = asyncio.get_running_loop()
        first_failure = None
        # Set on the first failure, to wake requests waiting in the rate limiter so they skip at once.
        failed = asyncio.Event() if stop_on_failure else None

        def skip_if_failed(group):
            if first_failure is not None:
                raise RuntimeError(
                    f"Skipped {len(group)} text(s): an earlier request failed "
                    f"({type(first_failure).__name__}: {first_failure})"
                )

        async def bounded_request(group):
            nonlocal first_failure
            async with semaphore:
                skip_if_failed(group)
                await self.rate_limiter.acquire(estimate_tokens(group), cancelled=failed)
                skip_if_failed(group)
                try:
                    return await loop.run_in_executor(None, self.invoke_model_batch_sync, group)
                except Exception as exc:
                    if stop_on_failure and first_failure is None:
                        first_failure = exc
                        failed.set()
                    raise

        group_results = await asyncio.gather(*(bounded_request(group) for group in groups), return_exceptions=True)
        results = []
        for group, group_result in zip(groups, group_results):
            # BaseException, not Exception: a cancelled request comes back as CancelledError.
            results.extend([group_result] * len(group) if isinstance(group_result, BaseException) else group_result)
        return results