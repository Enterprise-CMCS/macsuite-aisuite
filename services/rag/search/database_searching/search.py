import json
import numpy as np
from data_embeddings_storage.database.connection import get_connection, release_connection
from search.database_searching.aws_embedding_client import BedrockEmbeddingClient
from search.database_searching.reranker import CohereReranker
from common.utils.helper import Helper
from data_embeddings_storage.database.embeddings_schema import quoted_table_name

# Search defaults (properties.<env>.ini).
SEMANTIC_LIMIT = Helper.get_int_property("search_semantic_limit")
HYBRID_LIMIT = Helper.get_int_property("search_hybrid_limit")
DENSE_LIMIT = Helper.get_int_property("search_dense_limit")
LEXICAL_LIMIT = Helper.get_int_property("search_lexical_limit")
DENSE_WEIGHT = Helper.get_float_property("search_dense_weight")
LEXICAL_WEIGHT = Helper.get_float_property("search_lexical_weight")
RRF_K = Helper.get_int_property("search_rrf_k")
from common.utils.logger import log


def _parse_metadata(metadata):
    """asyncpg hands JSONB back as text unless a codec is registered."""
    if isinstance(metadata, str):
        try:
            return json.loads(metadata)
        except (json.JSONDecodeError, TypeError):
            return {}
    return metadata if isinstance(metadata, dict) else {}


class SearchEngine:
    def __init__(self, table_name=None):
        self.bedrock_client = BedrockEmbeddingClient()
        self.reranker = CohereReranker()
        self.table_name = table_name or Helper.get_embeddings_table_name()
        # Validated and quoted for SQL: a manifest table can start with a digit.
        self._table_sql = quoted_table_name(self.table_name)

    async def embed_query(self, query_text):
        embedding = await self.bedrock_client.get_embedding(query_text, input_type="search_query")

        if isinstance(embedding, list):
            return np.array(embedding).flatten()
        return np.array(embedding.get('float', [])).flatten()

    async def fulltext_search(self, query: str, limit: int = 30):
        connection = await get_connection()
        try:
            results = await connection.fetch(f"""
                SELECT
                    id,
                    text,
                    metadata,
                    ts_rank_cd(search_tsv, query, 32) AS rank
                FROM {self._table_sql},
                     to_tsquery('english',NULLIF(replace(plainto_tsquery('english', $1)::text,' & ',' | '),'')) AS query
                WHERE search_tsv @@ query
                ORDER BY rank DESC
                LIMIT $2
            """, query, limit)

            return [dict(row) for row in results] if results else []
        finally:
            await release_connection(connection)

    async def semantic_search(self, query_text, limit=SEMANTIC_LIMIT):
        embedding_flattened = await self.embed_query(query_text)

        connection = await get_connection()
        try:
            results = await connection.fetch(f"""
                SELECT
                    id,
                    text,
                    metadata,
                    embedding <=> $1::vector AS distance,
                    1-(embedding <=> $1::vector) AS retrieval_confidence
                FROM {self._table_sql}
                ORDER BY embedding <=> $1::vector
                LIMIT $2
            """, embedding_flattened, limit)

            return [dict(row) for row in results] if results else []
        finally:
            await release_connection(connection)

    async def hybrid_search(self, query_text, limit=HYBRID_LIMIT, dense_limit=DENSE_LIMIT, lexical_limit=LEXICAL_LIMIT,
                             dense_weight=DENSE_WEIGHT, lexical_weight=LEXICAL_WEIGHT, rrf_k=RRF_K):
        embedding_flattened = await self.embed_query(query_text)

        connection = await get_connection()
        try:
            async with connection.transaction():

                results = await connection.fetch(f"""
                    WITH dense AS (
                        SELECT
                            id,
                            text,
                            metadata,
                            embedding <=> $1::vector AS distance,
                            ROW_NUMBER() OVER (ORDER BY embedding <=> $1::vector) AS position
                        FROM {self._table_sql}
                        ORDER BY embedding <=> $1::vector
                        LIMIT $3
                    ),
                    lexical AS (
                        SELECT
                            id,
                            text,
                            metadata,
                            embedding <=> $1::vector AS distance,
                            ts_rank_cd(search_tsv, query, 32) AS lexical_rank,
                            ROW_NUMBER() OVER (ORDER BY ts_rank_cd(search_tsv, query, 32) DESC) AS position
                        FROM {self._table_sql},
                             to_tsquery('english',NULLIF(replace(plainto_tsquery('english', $2)::text,' & ',' | '),'')) AS query
                        WHERE search_tsv @@ query
                        ORDER BY lexical_rank DESC
                        LIMIT $4
                    )
                    SELECT
                        COALESCE(d.id, l.id) AS id,
                        COALESCE(d.text, l.text) AS text,
                        COALESCE(d.metadata, l.metadata) AS metadata,
                        COALESCE(d.distance, l.distance) AS distance,
                        CASE WHEN COALESCE(d.distance, l.distance) IS NOT NULL
                             THEN ROUND(GREATEST(0, LEAST(1, 1 - COALESCE(d.distance, l.distance)))::numeric, 4)::float8
                        END AS retrieval_confidence,
                        l.lexical_rank,
                        d.position AS dense_position,
                        l.position AS lexical_position,
                        (COALESCE({dense_weight} / ($5 + d.position), 0)
                            + COALESCE({lexical_weight} / ($5 + l.position), 0))::float8 AS fused_score
                    FROM dense d
                    FULL OUTER JOIN lexical l ON d.id = l.id
                    ORDER BY fused_score DESC
                    LIMIT $6
                """, embedding_flattened, query_text, dense_limit, lexical_limit, rrf_k, limit)

            return [dict(row, metadata=_parse_metadata(row["metadata"])) for row in results] if results else []
        finally:
            await release_connection(connection)
