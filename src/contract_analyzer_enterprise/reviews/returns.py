"""Vínculo permanente ao envio. A adoção é uma transação separada."""

import json
import logging
from asyncio import to_thread
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID, uuid4

from fastapi import HTTPException

from .. import workspaces
from ..documents.model import DocumentRevision
from ..documents.storage import LocalDocumentStorage, StorageError
from ..submission_originals import SubmissionOriginals

logger = logging.getLogger(__name__)


async def owner(conn, workspace, user, *, lock=False):
    cursor = await conn.execute(
        """
        SELECT w.current_version FROM cae_domain.workspaces w
        JOIN cae_domain.users u ON u.id=w.owner_id
        WHERE w.id=%s AND u.id=%s AND u.active
        """
        + (' FOR UPDATE OF w FOR SHARE OF u' if lock else ''),
        (workspace, user),
    )
    if not (row := await cursor.fetchone()):
        raise HTTPException(404, 'Workspace indisponível.')
    return row['current_version']


async def sources(conn, workspace, run_id=None):
    cursor = await conn.execute(
        """
        SELECT d.run_id,d.manifest,d.created_at,i.version
        FROM cae_domain.redlines d
        JOIN cae_domain.focal_runs r ON r.id=d.run_id
        JOIN cae_domain.inspections i ON i.id=r.inspection_id
        WHERE i.workspace_id=%s AND (%s::uuid IS NULL OR d.run_id=%s)
        AND d.manifest->>'workspace_id'=i.workspace_id::text
        AND d.manifest->>'run_id'=d.run_id::text
        AND d.manifest->>'inspection_id'=i.id::text
        AND d.manifest->'documents'=r.snapshot->'documents'
        AND d.manifest->>'version'=i.version::text
        ORDER BY d.created_at DESC
        """,
        (workspace, run_id, run_id),
    )
    rows = await cursor.fetchall()
    for row in rows:
        row['annex_numbers'] = [
            d.get('annex_number') for d in row['manifest']['documents'][1:]
        ]
    if run_id is None:
        return rows
    if not rows:
        raise HTTPException(404, 'Cópia de origem indisponível.')
    return rows[0]


async def receipts(conn, workspace, receipt_id=None):
    cursor = await conn.execute(
        """
        SELECT n.id,n.run_id,n.created_at,n.fingerprint,i.version,
               a.version AS adopted_version,
        ARRAY(SELECT annex_number FROM cae_domain.return_files
              WHERE return_id=n.id AND position>0
              ORDER BY position) AS annex_numbers
        FROM cae_domain.negotiation_returns n
        JOIN cae_domain.focal_runs r ON n.run_id=r.id
        JOIN cae_domain.inspections i ON i.id=r.inspection_id
        LEFT JOIN cae_domain.return_adoptions p ON n.id=p.return_id
        LEFT JOIN cae_domain.inspections a ON a.id=p.inspection_id
        WHERE n.workspace_id=%s AND i.workspace_id=n.workspace_id
        AND (%s::uuid IS NULL OR n.id=%s)
        ORDER BY n.created_at DESC
        """,
        (workspace, receipt_id, receipt_id),
    )
    rows = await cursor.fetchall()
    if receipt_id is None:
        return rows
    if not rows:
        raise HTTPException(404, 'Devolução não encontrada.')
    return rows[0]


async def files(conn, receipt_id):
    cursor = await conn.execute(
        """
        SELECT position,sha256,byte_size,annex_number
        FROM cae_domain.return_files WHERE return_id=%s ORDER BY position
        """,
        (receipt_id,),
    )
    return await cursor.fetchall()


async def current_files(conn, workspace, version):
    cursor = await conn.execute(
        """
        SELECT id FROM cae_domain.inspections
        WHERE workspace_id=%s AND version=%s
        """,
        (workspace, version),
    )
    inspection_id = (await cursor.fetchone())['id']
    revisions = await workspaces._revisions(conn, inspection_id)
    adopted = await adopted_files(conn, workspace, inspection_id, revisions)
    return adopted if adopted is not None else revisions


async def adopted_files(conn, workspace, inspection_id, revisions):
    """Revalidar a origem da numeração antes de comparar ou reanalisar."""
    cursor = await conn.execute(
        """
        SELECT return_id FROM cae_domain.return_adoptions
        WHERE inspection_id=%s
        """,
        (inspection_id,),
    )
    if not (adoption := await cursor.fetchone()):
        return None
    receipt = await receipts(conn, workspace, adoption['return_id'])
    source = await sources(conn, workspace, receipt['run_id'])
    docs = await bound_files(conn, receipt, source)
    if [(d['position'], revision(d)) for d in docs] != [
        (d['position'], revision(d)) for d in revisions
    ]:
        raise HTTPException(409, 'Inspeção divergente da devolução adotada.')
    return docs


def revision(doc):
    return DocumentRevision(doc['sha256'], doc['byte_size'])


def _digest(*parts):
    return sha256(
        json.dumps(parts, sort_keys=True, default=str).encode()
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class Receipt:
    key: UUID
    source: dict
    originals: SubmissionOriginals
    numbers: list[int]


async def receive(pool, workspace, user, command):
    try:
        async with pool.connection() as conn:
            await owner(conn, workspace, user, lock=True)
            return await _record(conn, workspace, user, command)
    except BaseException:
        try:
            await command.originals.compensate(pool)
        except Exception:
            logger.exception('Falha ao compensar o envio da devolução.')
        raise


def _binding(source, numbers, revisions):
    return _digest(
        source['run_id'],
        source['manifest'],
        numbers,
        [(d.sha256, d.byte_size) for d in revisions],
    )


async def bound_files(conn, receipt, source):
    docs = await files(conn, receipt['id'])
    binding = _binding(
        source,
        [d['annex_number'] for d in docs[1:]],
        [revision(d) for d in docs],
    )
    if binding != receipt['fingerprint'] or any(
        d['position'] != i for i, d in enumerate(docs)
    ):
        raise HTTPException(409, 'Devolução divergente do registro de origem.')
    return docs


async def _record(conn, workspace, user, command):
    key = command.key
    source = command.source
    originals = command.originals
    numbers = command.numbers
    run_id = source['run_id']
    fingerprint = _binding(source, numbers, originals.revisions)
    cursor = await conn.execute(
        """
        SELECT id,fingerprint FROM cae_domain.negotiation_returns
        WHERE workspace_id=%s AND idempotency_key=%s
        """,
        (workspace, key),
    )
    if previous := await cursor.fetchone():
        if previous['fingerprint'] != fingerprint:
            raise HTTPException(409, 'Chave reutilizada para outra devolução.')
        return {'id': previous['id']}
    new_id = uuid4()
    await conn.execute(
        """
        INSERT INTO cae_domain.negotiation_returns
        (id,workspace_id,run_id,received_by,idempotency_key,fingerprint)
        VALUES (%s,%s,%s,%s,%s,%s)
        """,
        (new_id, workspace, run_id, user, key, fingerprint),
    )
    for pos, doc in enumerate(originals.revisions):
        await conn.execute(
            """
            INSERT INTO cae_domain.return_files
            (return_id,position,annex_number,sha256,byte_size)
            VALUES (%s,%s,%s,%s,%s)
            """,
            (
                new_id,
                pos,
                numbers[pos - 1] if pos else None,
                doc.sha256,
                doc.byte_size,
            ),
        )
    await originals.publish(conn)
    return {'id': new_id}


def _verify(root, revisions):
    store = LocalDocumentStorage(root)
    try:
        for item in revisions:
            store.read(item)
    except (OSError, StorageError) as exc:
        raise HTTPException(409, 'Devolução ausente ou corrompida.') from exc


async def adopt(state, request, receipt_id, confirm):
    async with state.pool.connection() as conn:
        w = request.workspace_id
        await owner(conn, w, request.owner_id, lock=True)
        receipt = await receipts(conn, w, receipt_id)
        source = await sources(conn, w, receipt['run_id'])
        docs = await bound_files(conn, receipt, source)
        fingerprint = _digest(
            'return',
            receipt_id,
            source['manifest'],
            docs,
            request.expected_version,
            confirm,
        )
        old = await workspaces._check_submission(
            conn, request, fingerprint, lock=True
        )
        if old:
            return old
        if receipt['adopted_version']:
            raise HTTPException(409, 'Devolução já adotada.')
        if receipt['version'] != request.expected_version and not confirm:
            raise HTTPException(409, 'Confira também a versão atual.')
        revisions = tuple(revision(d) for d in docs)
        await to_thread(_verify, state.settings.storage_root, revisions)
        result = await workspaces._register_inspection(
            conn, state.queue, request, fingerprint, revisions
        )
        await conn.execute(
            """
            INSERT INTO cae_domain.return_adoptions (return_id,inspection_id)
            VALUES (%s,%s)
            """,
            (receipt_id, result['command_id']),
        )
        return result
