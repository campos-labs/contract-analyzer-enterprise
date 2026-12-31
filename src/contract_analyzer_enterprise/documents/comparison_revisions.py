"""Detecta indícios de substituições parcialmente resolvidas no Word."""

from collections import Counter

from .model import EventKind


def _operations(block):
    # Os offsets de exclusão pertencem à base e os de inserção à proposta.
    # Removendo as marcas anteriores de cada visão, eventos vizinhos de
    # uma substituição coincidem no texto comum. IDs do Word podem mudar.
    removed = Counter()
    pending = None
    for kind, text, start in block.revisions:
        common = start - removed[kind]
        position = common + removed[EventKind.INSERT]
        removed[kind] += len(text)
        if pending:
            offset, pos, previous, value = pending
            if offset == common and previous != kind:
                if previous == EventKind.DELETE:
                    yield pos, value, text
                else:
                    yield pos, text, value
                pending = None
                continue
            yield _single(pos, previous, value)
        pending = common, position, kind, text
    if pending:
        yield _single(*pending[1:])


def _single(position, kind, text):
    if kind == EventKind.DELETE:
        return position, text, ''
    return position, '', text


def _inventory(blocks, aligned):
    return Counter(
        (pos if aligned else None, old, new)
        for block in blocks
        for pos, old, new in _operations(block)
    )


def possible_partial(left, right):
    """Sinal para conferência, sem atribuir aceites a uma pessoa."""
    if not left or not right:
        return False
    # Em grupos ou reescritas não há coordenada comum comprovada.
    aligned = len(left) == len(right) == 1 and left[0].text == right[0].text
    before = _inventory(left, aligned)
    after = _inventory(right, aligned)
    missing = [
        (pos, old, new) for pos, old, new in before - after if old and new
    ]
    if not missing:
        return False
    positions = {pos for pos, _, _ in missing if pos is not None}
    deleted = {old for _, old, _ in missing}
    inserted = {new for _, _, new in missing}
    for pos, old, new in after - before:
        if old and new:
            # Metades de dois pares podem ter ficado contíguas.
            if old in deleted and new in inserted:
                return True
        elif pos in positions or old in deleted or new in inserted:
            return True
    return False
