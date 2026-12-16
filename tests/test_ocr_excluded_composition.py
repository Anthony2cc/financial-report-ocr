import json

from src.ocr_retry import collapsed_table_pages


def test_composition_damage_does_not_retry_but_retained_damage_still_does(tmp_path):
    def damaged(title, prefix=''):
        return ('<table>' + prefix + '<tr><td colspan="9">' + title + '</td></tr>'
                '<tr><td rowspan="20" colspan="8">项目</td><td></td></tr>'
                + '<tr><td></td></tr>' * 19 + '</table>')

    composition = damaged('现金及现金等价物的构成')
    mixed = damaged('现金及现金等价物的构成',
                    '<tr><td>现金的期末余额</td><td>12</td><td>9</td></tr>')
    retained = damaged('现金及现金等价物净变动情况')
    layout = {'pdf_info': [
        {'page_idx': 0, 'preproc_blocks': [{'html': composition}]},
        {'page_idx': 1, 'preproc_blocks': [{'html': mixed}]},
        {'page_idx': 2, 'preproc_blocks': [{'html': composition}, {'html': retained}]},
    ]}
    path = tmp_path / 'layout.json'
    path.write_text(json.dumps(layout))
    assert collapsed_table_pages(path) == [2, 3]
