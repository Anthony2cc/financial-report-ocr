from decimal import Decimal

from src.diagnostics import resolve_repaired_inputs
from src.glyph_repair import repair_dual_rule_intersections
from src.reconciler import Cell, Equation, Graph


def test_atomic_unparseable_nonblank_members_get_exact_independent_proofs():
    graph = Graph()
    for name in ('x', 'y'):
        graph.cells[name] = Cell(name, None, 'OCR?', Decimal(1), name, {},
                                 {'missing_reason': 'unparseable', 'unit': '元'})
        graph.skipped.append({'rule_id': 'input.amount', 'status': 'blocked', 'suspect_cells': [name]})
    for name in ('a', 'b'):
        graph.cells[name] = Cell(name, Decimal('1234.56'), '1234.56', Decimal(1), name, {})
    graph.equations = [
        Equation('a', '', '', {'x': Decimal(1), 'a': Decimal(-1)}, 'x'),
        Equation('b', '', '', {'y': Decimal(1), 'b': Decimal(-1)}, 'y'),
        Equation('linked', '', '', {'x': Decimal(1), 'y': Decimal(-1)}, 'x'),
    ]
    result = repair_dual_rule_intersections(graph)
    assert result.overrides == {'x': Decimal('1234.56'), 'y': Decimal('1234.56')}
    assert len({item['atomic_batch_id'] for item in result.logs}) == 1
    assert all(item['ocr_candidate_evidence'] == {'kind': 'arithmetic_consensus'} for item in result.logs)
    resolved, resolutions = resolve_repaired_inputs(graph, result.overrides, result.logs)
    assert len(resolutions) == 2
    assert all(item['status'] == 'resolved_by_repair' for item in resolved.skipped)
    # A single-cell proof contained unchanged in this atomic proof is compatible,
    # not a rival that should prevent recovery of the still unreadable partner.
    graph.cells['c'] = Cell('c', Decimal('1234.56'), '1234.56', Decimal(1), 'c', {})
    graph.equations.append(Equation('c', '', '', {'x': Decimal(1), 'c': Decimal(-1)}, 'x'))
    assert repair_dual_rule_intersections(graph).overrides == result.overrides
