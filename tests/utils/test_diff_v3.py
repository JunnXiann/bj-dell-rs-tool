import glob
from os import path as osp

from util.diff import diff_v2, diff_v3
from util.uni2std import normalize

DATA = osp.join(osp.dirname(osp.dirname(__file__)), 'data')


def _joined(segs, key):
    return ''.join(s[key] for s in segs)


def _diff_chars(segs):
    return sum(max(len(s['base']), len(s['cmp'])) for s in segs if not s['is_same'])


def test_identical_is_one_equal_segment():
    segs = diff_v3('如是我聞一時佛在舍衛國', '如是我聞一時佛在舍衛國')
    assert len(segs) == 1 and segs[0]['is_same']


def test_output_schema_matches_v2():
    a, b = '如是我聞一時佛在舍衛國祇樹給孤獨園', '如是我聞一時佛住舍衛國祇樹給孤獨園'
    keys2 = {k for s in diff_v2(a, b) for k in s}
    keys3 = {k for s in diff_v3(a, b) for k in s}
    assert keys2 == keys3


def test_text_conserved():
    a = '若菩薩摩訶薩於眼界若作大小不作大小於色界若作大小' * 3
    b = a.replace('色界', '聲界', 1)
    segs = diff_v3(a, b)
    assert _joined(segs, 'base') == normalize(a)
    assert _joined(segs, 'cmp') == normalize(b)


def test_repeated_template_paragraphs_align_to_right_copy():
    """5段只差一个词的模板段落 vs 只有其中3段（耳、鼻被省略），缺失应恰好为耳、鼻两段"""
    tpl = '復次世尊若菩薩摩訶薩起如是想如是般若波羅蜜多於{x}界若作大小不作大小於{x}界若作集散不作集散世尊是菩薩摩訶薩名大有所得'
    terms = ['眼', '耳', '鼻', '舌', '身']
    base = ''.join(tpl.format(x=t) for t in terms)
    cmp = ''.join(tpl.format(x=t) for t in ['眼', '舌', '身'])
    segs = diff_v3(base, cmp)
    diffs = [s for s in segs if not s['is_same']]
    assert sum(len(s['base']) for s in diffs) == 2 * len(tpl.format(x='耳'))
    assert all(s['cmp'] == '' for s in diffs)
    assert '耳界' in _joined(diffs, 'base') and '鼻界' in _joined(diffs, 'base')
    assert '眼界' not in _joined(diffs, 'base')


def test_tiny_equal_between_big_diffs_is_absorbed():
    base = '甲' * 30 + '若' + '乙' * 30
    cmp = '丙' * 30 + '若' + '丁' * 30
    segs = diff_v3(base, cmp)
    assert len(segs) == 1 and not segs[0]['is_same']


def test_daboruo_files_run_and_not_worse_than_v2():
    files = sorted(glob.glob(osp.join(DATA, '大般若经第四卷-*.txt')))
    cbeta = [f for f in files if 'CBETA' in f]
    assert cbeta, 'missing tests/data/大般若经第四卷-CBETA*.txt'
    base = open(cbeta[0], encoding='utf-8').read()
    for f in files:
        if f == cbeta[0]:
            continue
        cmp = open(f, encoding='utf-8').read()
        s2, s3 = diff_v2(base, cmp), diff_v3(base, cmp)
        assert _joined(s3, 'base') == _joined(s2, 'base')
        assert _joined(s3, 'cmp') == _joined(s2, 'cmp')
        # 单页对整卷时，v2会散落偶然的小同文，diff字数不可比；只对卷级文本要求不劣于v2
        if len(cmp) > 1000:
            assert _diff_chars(s3) <= _diff_chars(s2), osp.basename(f)
