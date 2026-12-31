"""Coordenação entre a publicação dos originais e a transação do envio."""

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field

from .documents.model import DocumentRevision
from .documents.storage import LocalDocumentStorage

_ORIGINAL_LOCK_NAMESPACE = 0x434145


async def _lock_originals(
    connection, revisions: Collection[DocumentRevision]
) -> None:
    keys = {
        int.from_bytes(bytes.fromhex(revision.sha256[:8]), signed=True)
        for revision in revisions
    }
    # A mesma ordem em qualquer lote evita deadlocks com hashes em comum.
    for key in sorted(keys):
        await connection.execute(
            'SELECT pg_advisory_xact_lock(%s, %s)',
            (_ORIGINAL_LOCK_NAMESPACE, key),
        )


@dataclass(slots=True)
class SubmissionOriginals:
    storage: LocalDocumentStorage
    raw_files: Sequence[bytes]
    revisions: tuple[DocumentRevision, ...]
    _created: set[DocumentRevision] = field(
        default_factory=set, init=False, repr=False
    )

    def _save(self) -> None:
        for revision, raw in zip(self.revisions, self.raw_files, strict=True):
            self.storage.save(revision, raw, on_published=self._created.add)

    async def publish(self, connection) -> None:
        await _lock_originals(connection, self.revisions)
        writing = asyncio.create_task(asyncio.to_thread(self._save))
        cancelled = None
        # Uma thread de I/O continua após cancelamento da requisição.
        # Mantenha os locks até ela terminar para a compensação ver tudo.
        while not writing.done():
            try:
                await asyncio.wait((writing,))
            except asyncio.CancelledError as error:
                cancelled = error
        try:
            writing.result()
        finally:
            if cancelled is not None:
                raise cancelled

    async def compensate(self, pool) -> None:
        if not self._created:
            return
        async with pool.connection() as connection:
            await connection.execute(
                'SET TRANSACTION ISOLATION LEVEL READ COMMITTED'
            )
            await _lock_originals(connection, self._created)
            # Uma transação concorrente pode ter aceitado o mesmo hash,
            # ou o commit anterior pode ter ocorrido sem resposta do banco.
            cursor = await connection.execute(
                'SELECT DISTINCT sha256 FROM cae_domain.document_revisions '
                'WHERE sha256 = ANY(%s) UNION SELECT sha256 FROM '
                'cae_domain.return_files WHERE sha256 = ANY(%s)',
                ([revision.sha256 for revision in self._created],) * 2,
            )
            referenced = {row['sha256'] for row in await cursor.fetchall()}
            for revision in self._created:
                if revision.sha256 not in referenced:
                    self.storage.discard(revision)
