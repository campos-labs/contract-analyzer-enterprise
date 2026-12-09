"""Retomada de resultados intermediários após falha de um bloco."""

import asyncio
import os
from collections import Counter
from operator import add
from typing import Annotated, TypedDict
from uuid import uuid4

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import START, StateGraph

from contract_analyzer_enterprise.database import checkpoint_conninfo
from contract_analyzer_enterprise.migrate import migrate
from contract_analyzer_enterprise.settings import Settings

TEST_DSN = os.getenv('CAE_TEST_DATABASE_URL')


class ReviewState(TypedDict):
    evidence: Annotated[list[str], add]


@pytest.mark.skipif(
    not TEST_DSN,
    reason='Defina CAE_TEST_DATABASE_URL em um banco descartável.',
)
def test_parallel_review_resumes_only_failed_block():
    calls: Counter[str] = Counter()
    config = {'configurable': {'thread_id': str(uuid4())}}

    def graph(saver):
        async def principal(_state):
            calls['principal'] += 1
            return {'evidence': ['principal']}

        async def attachment(_state):
            calls['attachment'] += 1
            if calls['attachment'] == 1:
                # Falhe apenas depois de confirmar a saída intermediária
                # no banco, sem depender de uma ordem entre os blocos.
                async with asyncio.timeout(10):
                    while True:
                        saved = await saver.aget_tuple(config)
                        if saved and any(
                            channel == 'evidence' and value == ['principal']
                            for _, channel, value in saved.pending_writes
                        ):
                            raise RuntimeError('falha simulada no anexo')
                        await asyncio.sleep(0.01)
            return {'evidence': ['attachment']}

        builder = StateGraph(ReviewState)
        builder.add_node(principal)
        builder.add_node(attachment)
        builder.add_edge(START, 'principal')
        builder.add_edge(START, 'attachment')
        return builder.compile(checkpointer=saver)

    async def exercise():
        await migrate(TEST_DSN, Settings(database_url=TEST_DSN))
        uri = checkpoint_conninfo(TEST_DSN)
        async with AsyncPostgresSaver.from_conn_string(uri) as saver:
            with pytest.raises(RuntimeError, match='falha simulada no anexo'):
                await graph(saver).ainvoke(
                    {'evidence': []}, config, durability='sync'
                )
        assert calls == {'principal': 1, 'attachment': 1}

        async with AsyncPostgresSaver.from_conn_string(uri) as saver:
            result = await graph(saver).ainvoke(
                None, config, durability='sync'
            )
        assert calls == {'principal': 1, 'attachment': 2}
        assert sorted(result['evidence']) == ['attachment', 'principal']

    asyncio.run(exercise(), loop_factory=asyncio.SelectorEventLoop)
