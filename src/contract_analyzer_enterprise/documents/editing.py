"""Condições do pacote compartilhadas entre proposta e exportação."""

from copy import deepcopy

from lxml import etree

from .opc import W

_W = '{' + W + '}'


def editing_blocker(package):
    name = package.related_part(package.main_part, 'settings')
    if name not in package.trees or any(
        'digital-signature' in t for t in package.content_types.values()
    ):
        return 'Configurações ausentes ou documento assinado.'
    try:
        enable_tracking(deepcopy(package.trees[name]))
    except ValueError as error:
        return str(error)
    return None


def enable_tracking(settings):
    if (
        settings.tag != _W + 'settings'
        or settings.find('.//' + _W + 'writeProtection') is not None
        or any(
            node.get(_W + 'enforcement') not in {'0', 'false', 'off'}
            for node in settings.iter(_W + 'documentProtection')
        )
    ):
        raise ValueError('Proteção de edição ou configuração incompatível.')
    flags = list(settings.iter(_W + 'trackRevisions'))
    if not flags:
        # Ordem de CT_Settings nos documentos homologados.
        followers = {
            _W + name
            for name in (
                'doNotTrackMoves',
                'doNotTrackFormatting',
                'documentProtection',
                'autoFormatOverride',
                'styleLockTheme',
                'styleLockQFSet',
                'defaultTabStop',
            )
        }
        marker = next((el for el in settings if el.tag in followers), None)
        if marker is None:
            raise ValueError('Configuração de rastreamento sem suporte.')
        settings.insert(
            settings.index(marker), etree.Element(_W + 'trackRevisions')
        )
    elif len(flags) == 1 and flags[0].getparent() is settings:
        if flags[0].get(_W + 'val') not in {None, '1', 'true', 'on'}:
            flags[0].set(_W + 'val', 'true')
    else:
        raise ValueError('Configuração de rastreamento ambígua.')
