"""Sinais de formatação por intervalo. Não reproduz a renderização do Word."""

from lxml import etree

from .word_text import children, value, w, w_names

_FLAGS = w_names('b i strike dstrike caps vanish')
_VALUES = w_names('sz color u highlight vertAlign')


def _runs(root):
    runs = {}
    stack = [(root, '/w:document[1]')]
    while stack:
        node, path = stack.pop()
        if node.tag == w('r'):
            for _, locator in children(node, path):
                runs[locator] = node
        else:
            stack.extend(children(node, path))
    return runs


def _apply(props, pr, *, style=False):
    if pr is None:
        return
    for node in pr:
        key = etree.QName(node).localname
        if node.tag in _FLAGS:
            on = value(node) not in {'0', 'false', 'off'}
            if style and key != 'dstrike':
                if on:
                    props[key] = not props.get(key, False)
            else:
                props[key] = on
        elif node.tag in _VALUES:
            props[key] = value(node) or '1'


def formatting(package, risks):
    tree = package.trees.get(package.related_part(package.main_part, 'styles'))
    styles = {}
    defaults = {}
    if tree is not None:
        styles = {value(n, 'styleId'): n for n in tree.findall(w('style'))}
        _apply(
            defaults,
            tree.find('/'.join(map(w, ['docDefaults', 'rPrDefault', 'rPr']))),
        )
    runs = _runs(package.trees[package.main_part])
    max_depth = 32

    def inherit(props, name):
        chain = []
        while name:
            if name not in styles or len(chain) >= max_depth:
                risks.add('Herança de estilo incompleta.')
                break
            node = styles[name]
            chain.append(node)
            name = value(node.find(w('basedOn')))
        for node in reversed(chain):
            _apply(props, node.find(w('rPr')), style=True)

    cache = {}

    def signature(paragraph, run):
        name = value(run.find(w('rPr') + '/' + w('rStyle')))
        key = (paragraph, name)
        if key not in cache:
            props = defaults.copy()
            inherit(props, paragraph)
            inherit(props, name)
            cache[key] = props
        props = cache[key].copy()
        _apply(props, run.find(w('rPr')))
        return ', '.join(f'{k}={v}' for k, v in sorted(props.items()) if v)

    def spans(unit, view):
        result = []
        for seg in view.segments:
            run = runs.get(seg.locator)
            if run is None:
                risks.add('Segmento sem formatação identificável.')
                continue
            mark = signature(unit.style_id, run)
            if result and mark == result[-1][1]:
                continue
            result.append((seg.start, mark))
        return tuple(result)

    return spans
