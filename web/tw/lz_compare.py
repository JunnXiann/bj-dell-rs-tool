#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
乾隆藏(LZ) 与 永乐北藏(YB)、径山藏(JS) 文本比对报告

参考表：
  data/乾隆藏vs径山藏vs永乐北藏.xlsx   经目(经对照)、卷目(特殊卷对照)
  data/20260320_永乐北藏卷目.xlsx      YB卷数据(YB卷的起止册/页/列)

文本来源：
  LZ  正式库(tw-prod-readonly) 页数据，按reel的起止页/列截取，去掉版心列(is_center)
  YB  正式库页数据，按YB卷目Excel的起止页/列截取（库中YB卷边界已过时），去掉版心列(is_center)
  JS  测试库(tw-test-readonly) 页数据(最新校对)，按reel的起止页/列截取，去掉reel.format中标为G(版心)的列

三组报告，每组对YB、JS各一份总表+逐项报告：
  1_LZ0001分卷  LZ0001逐卷对比 YB0001/JS0001 同卷号
  2_全经        经目中除LZ0001外，每部经的正文卷(无x1/z1等后缀)合并后整经对比
  3_特殊卷      卷目中的卷逐卷对比

用法（在web/tw目录下）：
  python lz_compare.py --func=run_all
  python lz_compare.py --func=run_lz0001 --target=YB --only=LZ0001_001,LZ0001_002
  python lz_compare.py --func=run_sutras --target=JS --only=LZ0002,LZ0405
  python lz_compare.py --func=run_special --target=YB
  本地通过ssh隧道访问时加 --port=29019 --page_batch=1
  已生成的逐项结果会跳过，--force=True 重新生成
"""
import json
import os
import re
import sys
import time
from datetime import datetime
from os import path as osp

import pandas as pd
import pymongo

BASE_DIR = osp.dirname(osp.dirname(osp.dirname(osp.abspath(__file__))))
sys.path.append(BASE_DIR)

import helper as hlp
from util.diff import diff_v3
from util.uni2std import normalize as vt_normalize

DATA_DIR = osp.join(osp.dirname(osp.abspath(__file__)), 'data')
MASTER_XLSX = osp.join(DATA_DIR, '乾隆藏vs径山藏vs永乐北藏.xlsx')
YB_XLSX = osp.join(DATA_DIR, '20260320_永乐北藏卷目.xlsx')
VARIANTS = osp.join(osp.dirname(osp.abspath(__file__)), 'variants.txt')

SUFFIX_PAT = re.compile(r'_\d+[a-z]+\d+$')  # 如 _001x1、_040z1、_009az1，非正文卷（_009a等仍为正文卷）
EXCEL_CELL_MAX = 32000
GROUPS = {'lz0001': '1_LZ0001分卷', 'sutras': '2_全经', 'special': '3_特殊卷'}


# ---------------------------------------------------------------- 基础

class Ctx:
    """ 运行上下文：数据库连接、参考表、缓存"""

    def __init__(self, prod='tw-prod-readonly', test='tw-test-readonly', port=None, page_batch=20,
                 out_dir=None, master_xlsx=MASTER_XLSX, yb_xlsx=YB_XLSX):
        self.prod = connect(prod, port)
        self.test = connect(test, port)
        self.page_batch = int(page_batch)
        self.out_dir = out_dir or osp.join(DATA_DIR, f'LZ_compare_{datetime.now():%Y%m%d}')
        self.master_xlsx = master_xlsx
        self.vdict = json.load(open(VARIANTS, encoding='utf-8')) if osp.exists(VARIANTS) else {}
        self.yb = load_yb_reels(yb_xlsx)
        self._norm = {}

    def norm(self, ch):
        """ 异体字归一，只接受一对一的映射，保证位置不变"""
        if ch not in self._norm:
            n = vt_normalize(ch)
            self._norm[ch] = n if len(n) == 1 else ch
        return self._norm[ch]


def connect(key, port=None):
    conf = hlp.load_config()[f'mongodb-{key}']
    auth = conf.get('auth') or conf.get('name')
    host = conf.get('host') or '127.0.0.1'
    port = port or conf.get('port', 27017)
    cred = f'{conf["user"]}:{conf["password"]}@' if conf.get('user') else ''
    client = pymongo.MongoClient(f'mongodb://{cred}{host}:{port}/{auth}', connectTimeoutMS=30000,
                                 serverSelectionTimeoutMS=30000, socketTimeoutMS=600000)
    return client[conf['name']]


def is_plain(reel_code):
    return not SUFFIX_PAT.search(reel_code)


def split_codes(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return []
    return [c.strip() for c in str(v).replace('，', ',').split(',') if c.strip()]


def to_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def load_yb_reels(xlsx):
    df = pd.read_excel(xlsx, 'YB卷数据', dtype=str).fillna('')  # 空单元格读出为NaN(float)，统一为''
    df = df[df['卷编码'].str.strip() != '']
    return {r['卷编码'].strip(): r for r in df.to_dict('records')}


# ---------------------------------------------------------------- 取文本
# 每个文本表示为 (chars, locs)：chars为字列表，locs为对应的 (卷编码, 页名, 列cid)

def fetch_pages(db, start_name, end_name, page_batch=20):
    """ 按页码范围取页，返回 (pages, 缺页说明列表)"""
    lo, hi = hlp.align_code(start_name), hlp.align_code(end_name)
    names = [d['name'] for d in db.page.find({'page_code': {'$gte': lo, '$lte': hi}}, {'name': 1, '_id': 0})]
    names = sorted({n for n in names if n.split('_')[0] == start_name.split('_')[0]}, key=hlp.align_code)
    proj = {'name': 1, 'chars.txt': 1, 'chars.block_no': 1, 'chars.column_no': 1, 'chars.char_no': 1,
            'chars.deleted': 1, 'columns.cid': 1, 'columns.block_no': 1, 'columns.column_no': 1,
            'columns.is_center': 1, '_id': 0}
    pages = {}
    for i in range(0, len(names), page_batch):
        chunk = names[i:i + page_batch]
        if len(chunk) == 1:
            p = db.page.find_one({'name': chunk[0]}, proj)
            if p:
                pages[p['name']] = p
        else:
            for p in db.page.find({'name': {'$in': chunk}}, proj):
                pages[p['name']] = p
    issues = []
    for n in (start_name, end_name):
        if n not in pages:
            issues.append(f'缺页{n}')
    # 同册内页码不连续
    prev = None
    for n in names:
        vol, no = n.rsplit('_', 1)
        if prev and prev[0] == vol and int(no) > prev[1] + 1:
            issues.append(f'缺页{vol}_{prev[1] + 1}~{int(no) - 1}')
        prev = (vol, int(no))
    return [pages[n] for n in names if n in pages], issues


def page_range_txt(ctx, db, reel_code, start_name, end_name, start_cid=None, end_cid=None, skip_cids=None):
    """ 从页数据取文本：去掉删除字、版心列(is_center，或skip_cids={页名: {列cid}})，起止页按列cid截取"""
    pages, issues = fetch_pages(db, start_name, end_name, ctx.page_batch)
    skip_cids = skip_cids or {}
    chars, locs = [], []
    for p in pages:
        colmap = {(c.get('block_no'), c.get('column_no')): c for c in p.get('columns', [])}
        skip = skip_cids.get(p['name'], set())
        cols = {}
        for ch in p.get('chars', []):
            if ch.get('deleted'):
                continue
            col = colmap.get((ch.get('block_no'), ch.get('column_no')))
            if col is None or col.get('is_center') or col.get('cid') in skip:
                continue
            cid = col.get('cid') or 0
            if p['name'] == start_name and start_cid and cid < start_cid:
                continue
            if p['name'] == end_name and end_cid and cid > end_cid:
                continue
            t = ch.get('txt') or '■'
            cols.setdefault(cid, []).append((ch.get('char_no') or 0, ctx.vdict.get(t, t)))
        for cid in sorted(cols):
            for _, t in sorted(cols[cid], key=lambda x: x[0]):
                for c in t:
                    chars.append(c)
                    locs.append((reel_code, p['name'], cid))
    return chars, locs, issues


REEL_FIELDS = ['reel_code', 'reel_type', 'start_volume', 'start_page', 'start_column',
               'end_volume', 'end_page', 'end_column']


def get_lz_reel(ctx, reel_code):
    """ LZ卷：正式库页数据"""
    r = ctx.prod.reel.find_one({'reel_code': reel_code}, {f: 1 for f in REEL_FIELDS})
    if not r:
        return None, f'DB中未找到{reel_code}'
    if r.get('reel_type') == '空卷':
        return None, f'{reel_code}为空卷'
    s, e = f"{r['start_volume']}_{r['start_page']}", f"{r['end_volume']}_{r['end_page']}"
    chars, locs, issues = page_range_txt(ctx, ctx.prod, reel_code, s, e, to_int(r.get('start_column')),
                                         to_int(r.get('end_column')))
    return (chars, locs), '；'.join(issues)


def get_js_reel(ctx, reel_code):
    """ JS卷：测试库页数据(最新校对)，按reel起止页/列截取；JS页无is_center，版心按reel.format中的G列去掉"""
    r = ctx.test.reel.find_one({'reel_code': reel_code}, {**{f: 1 for f in REEL_FIELDS}, 'format.name': 1,
                                                          'format.columns': 1})
    if not r:
        return None, f'DB中未找到{reel_code}'
    if r.get('reel_type') == '空卷':
        return None, f'{reel_code}为空卷'
    g = {f.get('name'): {c[1] for c in f.get('columns', []) if c and c[0] == 'G'} for f in r.get('format') or []}
    s, e = f"{r['start_volume']}_{r['start_page']}", f"{r['end_volume']}_{r['end_page']}"
    chars, locs, issues = page_range_txt(ctx, ctx.test, reel_code, s, e, to_int(r.get('start_column')),
                                         to_int(r.get('end_column')), skip_cids=g)
    if not r.get('format'):
        issues.insert(0, f'{reel_code}无format，未去版心')
    return (chars, locs), '；'.join(issues)


def get_yb_reel(ctx, reel_code):
    """ YB卷：按YB卷目Excel的起止页/列从正式库页数据截取"""
    row = ctx.yb.get(reel_code)
    if row is None:
        return None, f'YB卷目中未找到{reel_code}'
    if (row.get('类型') or '').strip() == '空卷':
        note = (row.get('备注') or '').strip()
        return None, f'{reel_code}为空卷' + (f'({note})' if note else '')
    s, e = (row.get('起始页') or '').strip(), (row.get('终止页') or '').strip()
    if not s or not e:
        return None, f'YB卷目中{reel_code}缺起止页'
    chars, locs, issues = page_range_txt(ctx, ctx.prod, reel_code, s, e, to_int(row.get('起始列')),
                                         to_int(row.get('终止列')))
    return (chars, locs), '；'.join(issues)


def get_reel(ctx, src, reel_code):
    return {'LZ': get_lz_reel, 'JS': get_js_reel, 'YB': get_yb_reel}[src](ctx, reel_code)


def list_plain_reels(ctx, src, sutra_code):
    """ 某部经的正文卷(无后缀)，按卷号排序"""
    if src == 'YB':
        codes = [c for c, r in ctx.yb.items() if (r.get('经编码') or '').strip() == sutra_code]
    else:
        db = ctx.prod if src == 'LZ' else ctx.test
        codes = [r['reel_code'] for r in db.reel.find({'sutra_code': sutra_code}, {'reel_code': 1, '_id': 0})]
    return sorted([c for c in codes if is_plain(c)], key=hlp.align_reel_code)


def get_reels_txt(ctx, src, reel_codes):
    """ 取多卷文本并合并，返回 ((chars, locs), 备注列表, 实际取到的卷)"""
    chars, locs, remarks, got = [], [], [], []
    for code in reel_codes:
        res, remark = get_reel(ctx, src, code)
        if remark:
            remarks.append(remark)
        if res and res[0]:
            chars += res[0]
            locs += res[1]
            got.append(code)
        elif res is not None:
            remarks.append(f'{code}无文本')
    return (chars, locs), remarks, got


# ---------------------------------------------------------------- 比对

def fmt_loc(loc, with_reel=False):
    if not loc:
        return ''
    reel, page, cid = loc
    s = f'{page}:{cid}' if cid is not None else page
    return f'{reel} {s}' if with_reel else s


def compare(ctx, base, cmp):
    """ base/cmp 为 (chars, locs)；返回逐段结果及统计"""
    b_chars, b_locs = base
    c_chars, c_locs = cmp
    b_norm = ''.join(ctx.norm(c) for c in b_chars)
    c_norm = ''.join(ctx.norm(c) for c in c_chars)
    segs = diff_v3(b_norm, c_norm, normalize=False, restore=False)
    rows, i, j = [], 0, 0
    for s in segs:
        i2, j2 = i + len(s['base']), j + len(s['cmp'])
        rows.append({'no': s['no'], 'is_same': s['is_same'], 'len_diff': s['len_diff'],
                     'base': ''.join(b_chars[i:i2]), 'cmp': ''.join(c_chars[j:j2]),
                     'b_span': (i, i2), 'c_span': (j, j2)})
        i, j = i2, j2
    assert i == len(b_chars) and j == len(c_chars)
    return rows


def span_locs(locs, span):
    """ 片段对应的位置；空片段取其后一个字（结尾处取前一个字）的位置"""
    s, e = span
    if s < e:
        return locs[s], locs[e - 1]
    if not locs:
        return None, None
    loc = locs[min(s, len(locs) - 1)]
    return loc, loc


def loc_range(locs, span, with_reel=False):
    a, b = span_locs(locs, span)
    if a is None:
        return ''
    return fmt_loc(a, with_reel) if a == b else f'{fmt_loc(a, with_reel)}~{fmt_loc(b, with_reel)}'


def cell(txt):
    if len(txt) <= EXCEL_CELL_MAX:
        return txt
    half = EXCEL_CELL_MAX // 2 - 20
    return f'{txt[:half]}…(共{len(txt)}字，中间省略)…{txt[-half:]}'


def diff_stats(rows, base, cmp):
    b_locs, c_locs = base[1], cmp[1]
    diffs = [r for r in rows if not r['is_same']]
    same = sum(len(r['base']) for r in rows if r['is_same'])
    b_pages, c_pages, b_reels, c_reels = {}, {}, {}, {}
    for r in diffs:
        for locs, span, pages, reels in ((b_locs, r['b_span'], b_pages, b_reels),
                                         (c_locs, r['c_span'], c_pages, c_reels)):
            for loc in set(span_locs(locs, span)) - {None}:
                pages.setdefault(loc[1], 1)
                reels.setdefault(loc[0], 1)
            for loc in locs[span[0]:span[1]]:
                pages.setdefault(loc[1], 1)
                reels.setdefault(loc[0], 1)
    n = max(len(base[0]), len(cmp[0])) or 1
    return {
        '相同字数': same,
        '匹配率': round(same / n, 4),
        '差异段数': len(diffs),
        '总文本长度差异': sum(abs(r['len_diff']) for r in rows),
        '正差异': sum(r['len_diff'] for r in rows if r['len_diff'] > 0),
        '负差异': sum(r['len_diff'] for r in rows if r['len_diff'] < 0),
        'LZ差异卷码': list(b_reels), '目标差异卷码': list(c_reels),
        'LZ差异页码': list(b_pages), '目标差异页码': list(c_pages),
    }


def write_item_report(out_path, rows, base, cmp, target, with_reel=False):
    data = []
    for r in rows:
        data.append({
            '序号': r['no'],
            '是否相同': '是' if r['is_same'] else '否',
            'LZ': cell(r['base']),
            target: cell(r['cmp']),
            '文本长度差异': r['len_diff'],
            'LZ位置': loc_range(base[1], r['b_span'], with_reel),
            f'{target}位置': loc_range(cmp[1], r['c_span'], with_reel),
        })
    pd.DataFrame(data).to_excel(out_path, index=False)


def run_item(ctx, group, target, key, lz_codes, tgt_codes, name, force=False, label=None):
    """ 比对一项并保存逐项报告和json小结；返回小结dict"""
    d = osp.join(ctx.out_dir, GROUPS[group], f'LZ_{target}')
    os.makedirs(d, exist_ok=True)
    fname = f"{key}_{'+'.join(label or tgt_codes) or '无'}"
    jpath, xpath = osp.join(d, f'{fname}.json'), osp.join(d, f'{fname}.xlsx')
    if not force and osp.exists(jpath):
        return json.load(open(jpath, encoding='utf-8'))

    t0 = time.time()
    summary = {'LZ编码': key, '目标编码': ','.join(tgt_codes), '经名': name, 'LZ卷': ','.join(lz_codes)}
    base, b_remarks, b_got = get_reels_txt(ctx, 'LZ', lz_codes)
    cmp, c_remarks, c_got = get_reels_txt(ctx, target, tgt_codes)
    summary.update({'目标卷': ','.join(c_got), 'LZ卷数': len(b_got), '目标卷数': len(c_got),
                    'LZ字数': len(base[0]), '目标字数': len(cmp[0])})
    remarks = b_remarks + c_remarks
    if not base[0] or not cmp[0]:
        summary.update({'状态': '缺数据', '备注': '；'.join(remarks or ['无文本'])})
    else:
        rows = compare(ctx, base, cmp)
        st = diff_stats(rows, base, cmp)
        write_item_report(xpath, rows, base, cmp, target, with_reel=(group == 'sutras'))
        summary.update(st)
        summary.update({'状态': '已比对', '备注': '；'.join(remarks), '报告文件': osp.basename(xpath)})
    summary['耗时秒'] = round(time.time() - t0, 1)
    json.dump(summary, open(jpath, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print(f"[{group}/{target}] {key} vs {summary['目标编码']}: {summary['状态']} "
          f"{summary.get('差异段数', '')} {summary['备注']} ({summary['耗时秒']}s)", flush=True)
    return summary


SUMMARY_COLS = ['序号', 'LZ编码', '目标编码', '经名', '状态', 'LZ卷数', '目标卷数', 'LZ字数', '目标字数', '相同字数',
                '匹配率', '差异段数', '总文本长度差异', '正差异', '负差异', 'LZ差异卷码', '目标差异卷码',
                'LZ差异页码', '目标差异页码', '备注', '报告文件', 'LZ卷', '目标卷']


def write_summary(ctx, group, target, summaries, partial=False):
    rows = []
    for i, s in enumerate(summaries, 1):
        row = {c: s.get(c, '') for c in SUMMARY_COLS}
        row['序号'] = i
        for c in ['LZ差异卷码', '目标差异卷码', 'LZ差异页码', '目标差异页码']:
            v = s.get(c) or []
            row[c] = cell('\n'.join(v)) if isinstance(v, list) else v
        rows.append(row)
    d = osp.join(ctx.out_dir, GROUPS[group], f'LZ_{target}')
    os.makedirs(d, exist_ok=True)
    out = osp.join(d, '总表_部分.xlsx' if partial else '总表.xlsx')
    df = pd.DataFrame(rows, columns=SUMMARY_COLS)
    for c in ['LZ卷数', '目标卷数', 'LZ字数', '目标字数', '相同字数', '差异段数', '总文本长度差异', '正差异', '负差异']:
        df[c] = pd.to_numeric(df[c], errors='coerce').astype('Int64')
    df = df.rename(columns={'目标编码': f'{target}编码', '目标卷数': f'{target}卷数', '目标字数': f'{target}字数',
                            '目标差异卷码': f'{target}差异卷码', '目标差异页码': f'{target}差异页码',
                            '目标卷': f'{target}卷'})
    df.to_excel(out, index=False)
    counts = df['状态'].value_counts().to_dict()
    print(f'==> {out}  {len(df)}行 {counts}', flush=True)
    return out


def skip_row(key, tgt_codes, name, remark, status='跳过'):
    return {'LZ编码': key, '目标编码': ','.join(tgt_codes), '经名': name, '状态': status, '备注': remark}


def parse_only(only):
    if not only:
        return None
    if isinstance(only, (list, tuple)):
        return {str(x).strip() for x in only}
    return set(split_codes(only))


def check_target(target):
    target = target.upper()
    assert target in ('YB', 'JS'), 'target应为YB或JS'
    return target


# ---------------------------------------------------------------- 三组任务

def master_sheet(ctx, sheet):
    return pd.read_excel(ctx.master_xlsx, sheet, dtype=str).fillna('').to_dict('records')


def run_lz0001(target='YB', only=None, force=False, ctx=None, **kw):
    """ LZ0001逐卷：LZ0001_NNN 对 目标经_NNN"""
    ctx, target, only = ctx or Ctx(**kw), check_target(target), parse_only(only)
    row = next(r for r in master_sheet(ctx, '经目') if r['LZ经编码'] == 'LZ0001')
    tgt_sutra = split_codes(row[f'{target}经编码'])
    name = row.get('经 名') or ''
    lz_reels = list_plain_reels(ctx, 'LZ', 'LZ0001')
    summaries = []
    for code in lz_reels:
        if only and code not in only and code.split('_')[-1] not in only:
            continue
        tgt = [f"{s}_{code.split('_')[-1]}" for s in tgt_sutra]
        if not tgt:
            summaries.append(skip_row(code, [], name, f'无对应{target}经', '缺数据'))
            continue
        summaries.append(run_item(ctx, 'lz0001', target, code, [code], tgt, name, force))
    # 目标经有而LZ没有的卷
    lz_nums = {c.split('_')[-1] for c in lz_reels}
    for s in tgt_sutra:
        for c in list_plain_reels(ctx, target, s):
            if c.split('_')[-1] not in lz_nums and not only:
                summaries.append(skip_row('', [c], name, f'LZ0001无对应卷', '缺数据'))
    return write_summary(ctx, 'lz0001', target, summaries, partial=bool(only))


def run_sutras(target='YB', only=None, force=False, ctx=None, **kw):
    """ 经目：整经比对（正文卷合并），LZ0001另见分卷报告"""
    ctx, target, only = ctx or Ctx(**kw), check_target(target), parse_only(only)
    summaries = []
    for row in master_sheet(ctx, '经目'):
        lz = (row.get('LZ经编码') or '').strip()
        if only and lz not in only:
            continue
        name = row.get('经 名') or ''
        tgt = split_codes(row.get(f'{target}经编码'))
        if not lz:
            summaries.append(skip_row('', tgt, name, 'LZ经编码为空'))
        elif '-' in lz:
            summaries.append(skip_row(lz, tgt, name, 'LZ编码含"-"，跳过'))
        elif lz == 'LZ0001':
            summaries.append(skip_row(lz, tgt, name, 'LZ0001按卷比对，见1_LZ0001分卷'))
        elif not tgt:
            summaries.append(skip_row(lz, tgt, name, f'无对应{target}经', '缺数据'))
        else:
            lz_reels = list_plain_reels(ctx, 'LZ', lz)
            tgt_reels = [c for s in tgt for c in list_plain_reels(ctx, target, s)]
            missing = [s for s in tgt if not any(c.startswith(s + '_') for c in tgt_reels)]
            if not lz_reels:
                summaries.append(skip_row(lz, tgt, name, f'DB中未找到{lz}的卷', '缺数据'))
                continue
            if not tgt_reels:
                where = 'YB卷目' if target == 'YB' else 'DB'
                summaries.append(skip_row(lz, tgt, name, f'{where}中未找到{",".join(tgt)}的卷', '缺数据'))
                continue
            s = run_item(ctx, 'sutras', target, lz, lz_reels, tgt_reels, name, force, label=tgt)
            if missing:
                s = dict(s, 备注='；'.join(filter(None, [s.get('备注'), f'未找到{",".join(missing)}的卷'])))
            s['目标编码'] = ','.join(tgt)
            summaries.append(s)
    return write_summary(ctx, 'sutras', target, summaries, partial=bool(only))


def run_special(target='YB', only=None, force=False, ctx=None, **kw):
    """ 卷目：特殊卷逐卷比对"""
    ctx, target, only = ctx or Ctx(**kw), check_target(target), parse_only(only)
    summaries = []
    for row in master_sheet(ctx, '卷目'):
        lz = (row.get('LZ卷编码') or '').strip()
        if only and lz not in only:
            continue
        name = row.get('经名') or ''
        tgt = split_codes(row.get(f'{target}卷编码'))
        if not lz:
            summaries.append(skip_row('', tgt, name, 'LZ卷编码为空'))
        elif '-' in lz.split('_')[0]:
            summaries.append(skip_row(lz, tgt, name, 'LZ编码含"-"，跳过'))
        elif not tgt:
            summaries.append(skip_row(lz, tgt, name, f'无对应{target}卷', '缺数据'))
        else:
            summaries.append(run_item(ctx, 'special', target, lz, [lz], tgt, name, force))
    return write_summary(ctx, 'special', target, summaries, partial=bool(only))


def run_all(targets='YB,JS', groups='lz0001,sutras,special', force=False, **kw):
    ctx = Ctx(**kw)
    print(f'输出目录: {ctx.out_dir}', flush=True)
    for g in split_codes(groups):
        for t in split_codes(targets):
            {'lz0001': run_lz0001, 'sutras': run_sutras, 'special': run_special}[g](t, force=force, ctx=ctx)


def main(func='run_all', **kwargs):
    t0 = time.time()
    eval(func)(**kwargs)
    print(f'完成，用时{(time.time() - t0) / 60:.1f}分钟')


if __name__ == '__main__':
    import fire

    fire.Fire(main)
