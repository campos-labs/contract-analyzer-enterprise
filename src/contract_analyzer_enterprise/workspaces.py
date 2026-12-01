"""Workspaces, revisões imutáveis e execução da inspeção documental."""

import logging
from asyncio import to_thread
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from .documents.model import DocumentRevision, DocumentRole
from .documents.opc import PackageError, PackageLimits
from .documents.service import (
    InspectedDocument,
    InspectionReport,
    validate_document,
)
from .documents.storage import LocalDocumentStorage
from .documents.word import map_document
from .jobs import enqueue_inspection
from .submission_originals import SubmissionOriginals

logger = logging.getLogger(__name__)


class WorkspaceNotFound(LookupError):
    pass


class WorkspaceConflict(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class InspectionRequest:
    workspace_id: UUID
    owner_id: UUID
    expected_version: int
    key: UUID


async def create_workspace(pool, owner_id: UUID, name: str) -> dict:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            INSERT INTO cae_domain.workspaces (id, name, owner_id)
            VALUES (%s, %s, %s) RETURNING id, name, current_version, created_at
            """,
            (uuid4(), name, owner_id),
        )
        return await cursor.fetchone()


async def list_workspaces(pool, owner_id: UUID) -> list[dict]:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT id, name, current_version, created_at
            FROM cae_domain.workspaces WHERE owner_id = %s
            ORDER BY created_at DESC, id LIMIT 100
            """,
            (owner_id,),
        )
        return await cursor.fetchall()


async def get_workspace(pool, workspace_id: UUID, owner_id: UUID) -> dict:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT w.id, w.name, w.current_version, w.created_at,
                   i.id AS current_inspection_id
            FROM cae_domain.workspaces w
            LEFT JOIN cae_domain.inspections i
                ON i.workspace_id = w.id AND i.version = w.current_version
            WHERE w.id = %s AND w.owner_id = %s
            """,
            (workspace_id, owner_id),
        )
        if (workspace := await cursor.fetchone()) is None:
            raise WorkspaceNotFound
        return workspace


def validate_originals(
    raw_files: Sequence[bytes],
) -> tuple[DocumentRevision, ...]:
    limits = PackageLimits()
    revisions = []
    for raw in raw_files:
        revision, package = validate_document(raw, limits)
        limits = replace(
            limits, max_xml_nodes=limits.max_xml_nodes - package.xml_node_count
        )
        revisions.append(revision)
    return tuple(revisions)


def _fingerprint(
    request: InspectionRequest, revisions: tuple[DocumentRevision, ...]
) -> str:
    return sha256(
        ':'.join([
            str(request.expected_version),
            *(revision.sha256 for revision in revisions),
        ]).encode()
    ).hexdigest()


async def _check_submission(
    connection, request: InspectionRequest, fingerprint: str, *, lock: bool
) -> dict | None:
    sql = """
        SELECT w.current_version FROM cae_domain.workspaces w
        JOIN cae_domain.users u ON u.id = w.owner_id
        WHERE w.id = %s AND w.owner_id = %s AND u.active
        """
    cursor = await connection.execute(
        sql + (' FOR UPDATE OF w' if lock else ''),
        (request.workspace_id, request.owner_id),
    )
    if (workspace := await cursor.fetchone()) is None:
        raise WorkspaceNotFound
    cursor = await connection.execute(
        """
        SELECT id AS command_id, version, input_sha256
        FROM cae_domain.inspections
        WHERE workspace_id = %s AND idempotency_key = %s
        """,
        (request.workspace_id, request.key),
    )
    if (existing := await cursor.fetchone()) is not None:
        if existing.pop('input_sha256') != fingerprint:
            raise WorkspaceConflict('Chave reutilizada para outro envio.')
        return existing
    if workspace['current_version'] != request.expected_version:
        raise WorkspaceConflict('A versão corrente mudou.')
    return None


async def check_submission(
    pool, request: InspectionRequest, revisions: tuple[DocumentRevision, ...]
) -> dict | None:
    async with pool.connection() as connection:
        return await _check_submission(
            connection, request, _fingerprint(request, revisions), lock=False
        )


async def schedule_inspection(
    pool,
    queue,
    request: InspectionRequest,
    originals: SubmissionOriginals,
) -> dict:
    fingerprint = _fingerprint(request, originals.revisions)
    try:
        async with pool.connection() as connection:
            existing = await _check_submission(
                connection, request, fingerprint, lock=True
            )
            if existing is not None:
                return existing
            accepted = await _register_inspection(
                connection, queue, request, fingerprint, originals.revisions
            )
            await originals.publish(connection)
            return accepted
    except BaseException:
        # A conexão acima já encerrou a transação. Consulte referências sob
        # os mesmos locks usando outra transação antes de remover arquivos.
        try:
            await originals.compensate(pool)
        except Exception:
            logger.exception('Falha ao compensar a publicação de originais.')
        raise


async def _register_inspection(
    connection,
    queue,
    request: InspectionRequest,
    fingerprint: str,
    revisions: tuple[DocumentRevision, ...],
) -> dict:
    workspace_id = request.workspace_id
    command_id = uuid4()
    version = request.expected_version + 1
    job_id = await enqueue_inspection(
        queue, connection, command_id, workspace_id
    )
    await connection.execute(
        """
        INSERT INTO cae_domain.inspections
            (id, workspace_id, requested_by, version, idempotency_key,
             input_sha256, job_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            command_id,
            workspace_id,
            request.owner_id,
            version,
            request.key,
            fingerprint,
            job_id,
        ),
    )
    async with connection.cursor() as cursor:
        await cursor.executemany(
            """
            INSERT INTO cae_domain.document_revisions
                (id, inspection_id, position, sha256, byte_size)
            VALUES (%s, %s, %s, %s, %s)
            """,
            [
                (uuid4(), command_id, position, doc.sha256, doc.byte_size)
                for position, doc in enumerate(revisions)
            ],
        )
    await connection.execute(
        """
        UPDATE cae_domain.workspaces SET current_version = %s WHERE id = %s
        """,
        (version, workspace_id),
    )
    return {'command_id': command_id, 'version': version}


async def _revisions(connection, command_id: UUID) -> list[dict]:
    cursor = await connection.execute(
        """
        SELECT id, position, sha256, byte_size
        FROM cae_domain.document_revisions WHERE inspection_id = %s
        ORDER BY position
        """,
        (command_id,),
    )
    return await cursor.fetchall()


def _role(position: int) -> DocumentRole:
    return DocumentRole.PRIMARY if position == 0 else DocumentRole.ATTACHMENT


async def get_inspection(
    pool, workspace_id: UUID, owner_id: UUID, command_id: UUID
) -> dict:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT i.id AS command_id, i.version, i.created_at, i.completed_at,
                   i.report, coalesce(j.attempts, 0) AS attempts,
                   CASE WHEN i.report IS NOT NULL THEN 'complete'
                        WHEN j.status = 'todo' THEN 'queued'
                        WHEN j.status = 'doing' THEN 'running'
                        ELSE 'failed' END AS status
            FROM cae_domain.inspections i
            JOIN cae_domain.workspaces w ON w.id = i.workspace_id
            LEFT JOIN cae_queue.procrastinate_jobs j ON j.id = i.job_id
            WHERE w.id = %s AND w.owner_id = %s AND i.id = %s
            """,
            (workspace_id, owner_id, command_id),
        )
        if (inspection := await cursor.fetchone()) is None:
            raise WorkspaceNotFound
        documents = await _revisions(connection, command_id)
    for document in documents:
        document['role'] = _role(document.pop('position'))
    inspection['documents'] = documents
    return inspection


async def get_revision(
    pool, workspace_id: UUID, owner_id: UUID, revision_id: UUID
) -> DocumentRevision:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT d.sha256, d.byte_size
            FROM cae_domain.document_revisions d
            JOIN cae_domain.inspections i ON i.id = d.inspection_id
            JOIN cae_domain.workspaces w ON w.id = i.workspace_id
            WHERE w.id = %s AND w.owner_id = %s AND d.id = %s
            """,
            (workspace_id, owner_id, revision_id),
        )
        if (row := await cursor.fetchone()) is None:
            raise WorkspaceNotFound
    return DocumentRevision(**row)


def _inspect_revisions(
    storage_root: Path, revisions: list[dict]
) -> InspectionReport:
    if not revisions:
        raise PackageError('A inspeção não tem documentos.')
    storage = LocalDocumentStorage(storage_root)
    limits = PackageLimits()
    documents = []
    for row in revisions:
        revision = DocumentRevision(row['sha256'], row['byte_size'])
        raw = storage.read(revision)
        _, package = validate_document(raw, limits)
        document = map_document(package, revision)
        documents.append(
            InspectedDocument(
                _role(row['position']),
                storage.key(revision),
                document,
                document.coverage_complete,
            )
        )
        limits = replace(
            limits, max_xml_nodes=limits.max_xml_nodes - package.xml_node_count
        )
    return InspectionReport(tuple(documents))


async def process_inspection(
    pool, storage_root: Path, command_id: UUID, *, worker_id: int, attempt: int
) -> None:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT report IS NOT NULL AS complete
            FROM cae_domain.inspections WHERE id = %s
            """,
            (command_id,),
        )
        existing = await cursor.fetchone()
        if existing is None:
            raise ValueError('Comando de inspeção inexistente.')
        if existing['complete']:
            return
        revisions = await _revisions(connection, command_id)

    report = await to_thread(_inspect_revisions, storage_root, revisions)
    payload = Jsonb(asdict(report))
    async with pool.connection() as connection:
        # A mesma linha coordena recuperação, ACK e publicação. Um worker
        # que perdeu a tentativa não pode publicar na tentativa seguinte.
        cursor = await connection.execute(
            """
            SELECT j.id
            FROM cae_queue.procrastinate_jobs j
            JOIN cae_domain.inspections i ON i.job_id = j.id
            WHERE i.id = %s AND j.status = 'doing' AND j.worker_id = %s
                  AND j.attempts = %s
            FOR UPDATE OF j
            """,
            (command_id, worker_id, attempt),
        )
        if await cursor.fetchone() is not None:
            await connection.execute(
                """
                UPDATE cae_domain.inspections
                SET report = %s, completed_at = now()
                WHERE id = %s AND report IS NULL
                """,
                (payload, command_id),
            )
