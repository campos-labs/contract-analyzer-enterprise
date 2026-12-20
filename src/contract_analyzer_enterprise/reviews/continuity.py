"""Uma espera por revisão. O domínio decide quando há autorização para sair."""

from typing import TYPE_CHECKING, NotRequired, TypedDict
from uuid import UUID

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import START, StateGraph
from langgraph.types import Command, interrupt
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

if TYPE_CHECKING:
    from .focal import Attempt


class _Review(TypedDict):
    run_id: str
    resume_job_id: NotRequired[int]


def _decisions(state: _Review) -> dict:
    return {'resume_job_id': interrupt(state['run_id'])}


async def _graph(connection: AsyncConnection, run_id: UUID):
    # Domínio e checkpoint compartilham a conexão e a transação do worker.
    # Nenhum I/O externo ou espera por uma pessoa dentro desse lock.
    await connection.execute(
        'SET LOCAL search_path = cae_checkpoint, cae_queue, public'
    )
    builder = StateGraph(_Review)
    builder.add_node('decisions', _decisions)
    builder.add_edge(START, 'decisions')
    graph = builder.compile(checkpointer=AsyncPostgresSaver(connection))
    config = {'configurable': {'thread_id': f'decisions:{run_id}'}}
    return graph, config


async def wait_for_decisions(
    connection: AsyncConnection, run_id: UUID
) -> None:
    graph, config = await _graph(connection, run_id)
    state = await graph.ainvoke(
        {'run_id': str(run_id)}, config, durability='sync'
    )
    if not state.get('__interrupt__'):
        raise RuntimeError('A revisão não entrou em espera.')


async def _resume(
    connection: AsyncConnection, run_id: UUID, job_id: int
) -> None:
    graph, config = await _graph(connection, run_id)
    pending = await graph.aget_state(config)
    if [item.value for item in pending.interrupts] != [str(run_id)]:
        raise RuntimeError('Checkpoint de espera ausente ou incompatível.')
    state = await graph.ainvoke(
        Command(resume=job_id), config, durability='sync'
    )
    if state != {'run_id': str(run_id), 'resume_job_id': job_id}:
        raise RuntimeError('Checkpoint incompatível com a retomada.')


async def process(
    pool: AsyncConnectionPool, run_id: UUID, attempt: Attempt
) -> None:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT r.id FROM cae_domain.focal_runs r
            JOIN cae_queue.procrastinate_jobs j ON j.id = r.continuity_job_id
            WHERE r.id = %s AND r.continuity_status = 'resuming'
              AND j.id = %s AND j.status = 'doing'
              AND j.worker_id = %s AND j.attempts = %s
            FOR UPDATE OF j, r
            """,
            (run_id, attempt.job_id, attempt.worker_id, attempt.number),
        )
        if await cursor.fetchone() is None:
            return
        await _resume(connection, run_id, attempt.job_id)
        await connection.execute(
            """
            UPDATE cae_domain.focal_runs SET continuity_status = 'completed'
            WHERE id = %s
            """,
            (run_id,),
        )
