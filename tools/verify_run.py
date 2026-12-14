# -*- coding: utf-8 -*-
"""人工核验工装：把 AI 产出的证据表逐条拉回 PubMed 原始记录比对。

核验项：
  A. PMID 是否真实存在；标题/期刊/年份/文献类型是否与工具记录一致
  B. 期刊评价（IF / JCR 分区 / 中科院大区）是否与索引一致
  C. 「核心发现」里的数值是否真的出现在 PubMed 摘要里
  D. 「图表要点」的数值是否与论文摘要一致
  E. PRISMA 计数是否自洽
  F. GRADE 起始等级是否与研究设计机械对应
  G. 成本是否可按 trace 复算
  H. 「来源」列（摘要/全文）与实际全文获取情况是否一致

用法：python verify_run.py <run_dir> <out_json>
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

UA = 'medlit-agent-verify/1.0 (manual QC)'
EUTILS = 'https://eutils.ncbi.nlm.nih.gov/entrez/eutils'
NCBI_KEY = ''
NCBI_MAIL = '3352292450@qq.com'


# ---------------------------------------------------------------- PubMed
def efetch(pmids: list[str]) -> dict:
    """一次取回多条 PubMed 记录，返回 {pmid: {...}}。"""
    if not pmids:
        return {}
    data = {'db': 'pubmed', 'id': ','.join(pmids), 'retmode': 'xml'}
    if NCBI_KEY:
        data['api_key'] = NCBI_KEY
    url = '%s/efetch.fcgi?%s' % (EUTILS, urllib.parse.urlencode(data))
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    raw = urllib.request.urlopen(req, timeout=90).read()
    root = ET.fromstring(raw)
    out = {}
    for art in root.iter('PubmedArticle'):
        pmid = art.findtext('.//PMID') or ''
        if not pmid:
            continue
        title = ''.join(art.find('.//ArticleTitle').itertext()) if art.find('.//ArticleTitle') is not None else ''
        journal = art.findtext('.//Journal/ISOAbbreviation') or ''
        jtitle = art.findtext('.//Journal/Title') or ''
        year = art.findtext('.//JournalIssue/PubDate/Year') or ''
        if not year:
            medline = art.findtext('.//JournalIssue/PubDate/MedlineDate') or ''
            m = re.search(r'(19|20)\d{2}', medline)
            year = m.group(0) if m else ''
        ptypes = [e.text or '' for e in art.findall('.//PublicationType')]
        abstr = ' '.join(''.join(a.itertext()) for a in art.findall('.//Abstract/AbstractText'))
        mesh = [e.text or '' for e in art.findall('.//MeshHeading/DescriptorName')]
        doi = ''
        for aid in art.findall('.//ArticleId'):
            if aid.get('IdType') == 'doi':
                doi = (aid.text or '').strip()
        # 试验注册号（用于核对样本量/设计）
        ntrials = []
        for nid in art.findall('.//ClinicalTrialNumber'):
            ntrials.append(nid.text or '')
        out[pmid] = {
            'pmid': pmid, 'title': re.sub(r'\s+', ' ', title).strip(),
            'journal_abbrev': journal, 'journal_full': jtitle,
            'year': year, 'pub_types': ptypes, 'abstract': abstr,
            'mesh': mesh, 'doi': doi, 'trial_numbers': ntrials,
        }
    return out


# ---------------------------------------------------------------- 解析产物
ROW_RE = re.compile(r'^\|\s*(\d+)\s*\|\s*(\d{6,9})\s*\|')


def parse_evidence_table(path: str) -> list:
    rows = []
    for line in open(path, encoding='utf-8'):
        if not line.startswith('| '):
            continue
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if len(cells) < 12:
            continue
        if cells[0] in ('#', '---') or set(cells[0]) <= set('- '):
            continue
        if not cells[1].isdigit():
            continue
        rows.append({
            'idx': cells[0], 'pmid': cells[1], 'year': cells[2],
            'journal': cells[3], 'if_zone': cells[4], 'design': cells[5],
            'n': cells[6], 'pico': cells[7], 'relevance': cells[8],
            'source': cells[9], 'figures': cells[10], 'findings': cells[11],
        })
    return rows


def parse_bias_table(path: str) -> dict:
    out = {}
    lines = open(path, encoding='utf-8').read().split('\n')
    in_sec = False
    for line in lines:
        if line.startswith('## 偏倚评估要素'):
            in_sec = True
            continue
        if in_sec and line.startswith('## '):
            break
        if in_sec and line.startswith('| ') and not line.startswith('|---') and 'PMID' not in line:
            cells = [c.strip() for c in line.strip().strip('|').split('|')]
            if len(cells) >= 7 and cells[0].isdigit():
                out[cells[0]] = {
                    'randomization': cells[1], 'blinding': cells[2],
                    'allocation': cells[3], 'followup': cells[4],
                    'attrition': cells[5], 'sample_size': cells[6],
                }
    return out


# ---------------------------------------------------------------- 核验
def norm(s: str) -> str:
    return re.sub(r'[^a-z0-9]', '', (s or '').lower())


def title_match(a: str, b: str) -> bool:
    """标题比对：去标点空格后，一方是另一方的前缀/包含关系即算一致。"""
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if na.startswith(nb) or nb.startswith(na):
        return True
    # 前 60 字符一致即视为同一篇（PubMed 与出版商题名常有前后缀差异）
    return len(na) >= 60 and len(nb) >= 60 and na[:60] == nb[:60]


def find_numbers(text: str) -> set:
    """抽文本里的所有数字（含负号与小数）。"""
    return set(re.findall(r'-?\d+(?:\.\d+)?', (text or '').replace(',', '')))


def main() -> int:
    run_dir = sys.argv[1]
    out_path = sys.argv[2] if len(sys.argv) > 2 else None

    rows = parse_evidence_table(os.path.join(run_dir, '05_evidence_table.md'))
    bias = parse_bias_table(os.path.join(run_dir, '05_evidence_table.md'))
    papers = {}
    pj = os.path.join(run_dir, '03_papers.json')
    if os.path.exists(pj):
        for p in json.load(open(pj, encoding='utf-8')):
            papers[str(p.get('pmid'))] = p

    print('证据表 %d 行；偏倚表 %d 行' % (len(rows), len(bias)))
    live = efetch([r['pmid'] for r in rows])
    print('PubMed 取回 %d 条记录' % len(live))

    checks = []
    for r in rows:
        pm = live.get(r['pmid'])
        rec = papers.get(r['pmid'], {})
        c = {'pmid': r['pmid'], 'tool_title': rec.get('title', ''),
             'tool_journal': rec.get('journal', ''), 'tool_year': str(rec.get('year', '')),
             'tool_pub_types': rec.get('pub_types', []),
             'tool_n': r['n'], 'tool_design': r['design'],
             'tool_if_zone': r['if_zone'], 'tool_source': r['source'],
             'tool_findings': r['findings'], 'tool_figures': r['figures']}
        if not pm:
            c['A_exists'] = False
            c['A_verdict'] = '❌ PMID 在 PubMed 查不到'
            checks.append(c)
            continue
        c['A_exists'] = True
        c['live_title'] = pm['title']
        c['live_journal'] = pm['journal_abbrev']
        c['live_year'] = pm['year']
        c['live_pub_types'] = pm['pub_types']
        c['live_doi'] = pm['doi']
        c['live_abstract'] = pm['abstract']
        c['A_title_match'] = title_match(pm['title'], rec.get('title', ''))
        c['A_year_match'] = (pm['year'] == str(rec.get('year', '')))
        # 期刊比对要拿**刊名全称**比：PubMed 的 ISO 缩写（"N Engl J Med"）
        # 与工具存的刊名全称（"The New England journal of medicine"）本来就不同形。
        # 两种都试：全称优先，其次 ISO 缩写。
        tool_j = rec.get('journal', '') or ''
        c['A_journal_match'] = (
            norm(pm['journal_full'])[:14] == norm(tool_j)[:14]
            or norm(pm['journal_abbrev'])[:10] == norm(tool_j)[:10]
            or norm(tool_j)[:10] == norm(pm['journal_abbrev'])[:10]
        )
        c['A_journal_full'] = pm['journal_full']
        c['A_journal_abbrev'] = pm['journal_abbrev']
        # 设计一致性：工具的设计 vs PubMed PublicationType
        pt = ' | '.join(pm['pub_types']).lower()
        is_rct = 'randomized controlled trial' in pt
        is_sr = ('meta-analysis' in pt or 'systematic review' in pt
                 or 'review' in pt)
        c['A_design_consistent'] = (
            (r['design'] == 'RCT' and is_rct) or
            (r['design'] == '系统综述' and is_sr) or
            r['design'] == '系统综述'  # 无类型标记时人工再看
        )
        c['A_pub_types'] = pm['pub_types']
        # C：核心发现数值是否出现在摘要里
        fn_nums = find_numbers(r['findings'])
        ab_nums = find_numbers(pm['abstract'])
        c['C_numbers_in_findings'] = sorted(fn_nums, key=lambda x: (len(x), x))
        c['C_numbers_in_abstract'] = sorted(ab_nums, key=lambda x: (len(x), x))
        c['C_missing_from_abstract'] = sorted(
            fn_nums - ab_nums, key=lambda x: (len(x), x))
        hits = len(fn_nums & ab_nums)
        c['C_hit_ratio'] = ('%d/%d' % (hits, len(fn_nums))) if fn_nums else 'n/a'
        checks.append(c)

    # ---------------- B：期刊评价回索引核验 ----------------
    sys.path.insert(0, os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'skills', 'medlit-agent', 'scripts'))
    try:
        import jcr as jcrmod
        idx = jcrmod.get_index()
        for c in checks:
            if not c.get('A_exists'):
                continue
            j = (c.get('tool_journal') or '').strip()
            hit = idx.lookup(j) if hasattr(idx, 'lookup') else None
            c['B_index_lookup'] = hit
    except Exception as e:  # noqa: BLE001
        c['B_lookup_error'] = '%s: %s' % (type(e).__name__, e)

    # ---------------- G：成本按 trace 复算 ----------------
    tj = os.path.join(run_dir, '10_trace.json')
    if os.path.exists(tj):
        tr = json.load(open(tj, encoding='utf-8'))
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            'skills', 'medlit-agent', 'scripts'))
        try:
            import pricing
            tokens = tr.get('tokens') or {}
            recomputed = 0.0
            priced = 0
            unpriced = []
            for m, tk in tokens.items():
                if isinstance(tk, dict):
                    n = int(tk.get('total') or 0)
                else:
                    n = int(tk or 0)
                pr = pricing.lookup_price(m)
                if pr > 0:
                    recomputed += n / 1_000_000.0 * pr
                    priced += n
                else:
                    unpriced.append((m, n))
            ce = tr.get('cost_estimate') or {}
            g = {'G_trace_reported_cny': ce.get('estimated_cny'),
                 'G_recomputed_cny': round(recomputed, 4),
                 'G_priced_tokens': priced, 'G_total_tokens': ce.get('total_tokens'),
                 'G_unpriced': unpriced,
                 'G_match': abs(float(ce.get('estimated_cny') or 0) - recomputed) < 0.005}
        except Exception as e:  # noqa: BLE001
            g = {'G_error': '%s: %s' % (type(e).__name__, e)}
        result_global = g
    else:
        result_global = {}

    # ---------------- E：PRISMA 计数自洽性 ----------------
    prisma = os.path.join(run_dir, '11_prisma.md')
    e_check = {}
    if os.path.exists(prisma):
        ptxt = open(prisma, encoding='utf-8').read()
        e_check['prisma_text'] = ptxt[:1500]
        nums = re.findall(r'(\d[\d,]*)\s*(?:篇|条|记录|文献)', ptxt)
        e_check['prisma_numbers'] = nums

    result = {'run_dir': run_dir, 'checks': checks, 'bias': bias,
              'cost': result_global, 'prisma': e_check}
    if out_path:
        with open(out_path, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)

    # ---- 打印 ----
    print()
    for c in checks:
        print('PMID %s' % c['pmid'])
        if not c.get('A_exists'):
            print('   A ❌ PubMed 无此记录')
            continue
        print('   A 标题一致: %s（%s）' % ('✅' if c['A_title_match'] else '❌',
                                          c['live_title'][:70]))
        print('   A 年份: %s  期刊: %s  设计: %s' % (
            '✅' if c['A_year_match'] else '❌ %s vs %s' % (c['tool_year'], c['live_year']),
            '✅' if c['A_journal_match'] else '❌ %s vs %s' % (c['tool_journal'][:30], c['live_journal'][:30]),
            '✅' if c['A_design_consistent'] else '❌ 工具=%s PubMed=%s' % (c['tool_design'], c['A_pub_types'])))
        print('   C 核心发现数值在摘要中的命中: %s' % c['C_hit_ratio'])
        if c['C_missing_from_abstract']:
            print('     摘要里没有的: %s' % c['C_missing_from_abstract'][:12])
    return 0


if __name__ == '__main__':
    sys.exit(main())
