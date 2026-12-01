import asyncio

from retrieval_service import RetrievalService


class _EmptyResult:
    def fetchall(self):
        return []


class _FakeAsyncSession:
    def __init__(self):
        self.parameters = []

    async def execute(self, _statement, parameters):
        self.parameters.append(parameters)
        return _EmptyResult()


def test_async_vector_queries_bind_embedding_as_a_list():
    embedding = [0.1, -0.2, 0.3]
    db = _FakeAsyncSession()

    async def run_queries():
        await RetrievalService.search_similar_chunks(db, embedding)
        await RetrievalService._vector_chunk_rows(db, embedding, top_k=5)
        await RetrievalService.search_ancestry_data(db, embedding, top_k=5)

    asyncio.run(run_queries())

    assert len(db.parameters) == 3
    for parameters in db.parameters:
        assert parameters["embedding"] == embedding
        assert isinstance(parameters["embedding"], list)
