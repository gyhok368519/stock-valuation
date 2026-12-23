# -*- coding: utf-8 -*-
"""
股票数据库季度自动更新脚本（GitHub Actions 用）
忠实移植自 PB_PE_ROE_calc.html 的 startApiFetch/fetchEmwebData 逻辑：
- 每股 4 次 datacenter-web API + 3 次 emweb API（北交所跳过 emweb）
- 字段序号 = DB_FIELD_IDX（0..20）
- 产出 db_data.json（{"d":[...],"_meta":{v,d,t,c}}）+ db_meta.json
用法:
  python update_db.py --mode dry  --sample 5   # 试运行：只抓前 N 只，不写文件
  python update_db.py --mode full             # 全量：更新并写 db_data.json + db_meta.json
"""
import argparse, json, re, sys, time, threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import requests

FIDX = dict(CODE=0, NAME=1, ABBR=2, MKT_CAP=3, TOTAL_REV=4, PE=5, PB=6, PEG=7, PS=8,
            GROSS_MARGIN=9, NET_MARGIN=10, ROE=11, DEBT_RATIO=12, DIVIDEND=13, FUNDRAISE=14,
            CASH_DIV=15, PAYOUT_RATIO=16, DIV_YIELD=17, HOLDER_RATIO=18, CTRL_HOLDER=19, MAIN_BUS=20)

DC = 'https://datacenter-web.eastmoney.com/api/data/v1/get'
EMWEB = 'https://emweb.securities.eastmoney.com/PC_HSF10/'

S = requests.Session()
S.headers.update({
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36',
    'Referer': 'https://emweb.securities.eastmoney.com/',
    'Accept': '*/*',
})
_local = threading.local()

def sess():
    if not hasattr(_local, 's'):
        _local.s = requests.Session()
        _local.s.headers.update(S.headers)
    return _local.s

def mkt_of(code):
    if code[:3] == '920': return 'BJ'
    ch = code[0]
    if ch in ('6', '9'): return 'SH'
    if ch in ('4', '8'): return 'BJ'
    return 'SZ'

def http_json(url, params=None, timeout=12, tries=3):
    last = None
    for i in range(tries):
        try:
            r = sess().get(url, params=params, timeout=timeout)
            if r.status_code == 200 and r.text.strip():
                return r.json()
            last = 'HTTP %d' % r.status_code
        except Exception as e:
            last = str(e)[:120]
        time.sleep(1 + i)
    print('    ! fetch fail %s: %s' % (url.split('?')[0], last))
    return None

# ---------- datacenter 接口 ----------
def build_params(report, columns, code, pagesize, sort=None):
    p = {'reportName': report, 'columns': columns,
         'filter': '(SECURITY_CODE="%s")' % code, 'pageNumber': 1, 'pageSize': pagesize,
         'source': 'WEB', 'client': 'WEB'}
    if sort: p['sortColumns'] = sort; p['sortTypes'] = '-1'
    return p

def parse_valuation(res):
    r = {}
    try:
        items = (res or {}).get('result', {}).get('data') or []
        if items:
            d = items[0]
            if d.get('SECURITY_NAME_ABBR'): r['abbr'] = d['SECURITY_NAME_ABBR']
            if d.get('TOTAL_MARKET_CAP') is not None: r['mktCap'] = round(d['TOTAL_MARKET_CAP'] / 1e8, 2)
            if d.get('PE_TTM') is not None: r['pe'] = round(float(d['PE_TTM']), 2)
            if d.get('PB_MRQ') is not None and d['PB_MRQ'] > 0: r['pb'] = round(float(d['PB_MRQ']), 2)
            if d.get('PEG_CAR') is not None: r['peg'] = round(float(d['PEG_CAR']), 2)
            if d.get('PS_TTM') is not None: r['ps'] = round(float(d['PS_TTM']), 2)
            if d.get('CLOSE_PRICE') is not None: r['close'] = round(float(d['CLOSE_PRICE']), 2)
    except Exception:
        pass
    return r

def parse_financial(res):
    r = {}
    try:
        items = (res or {}).get('result', {}).get('data') or []
        roe = None
        for it in items:  # ROE 年报优先（非0）
            if it.get('DATATYPE') and '年报' in it['DATATYPE'] and it.get('WEIGHTAVG_ROE') is not None:
                v = float(it['WEIGHTAVG_ROE'])
                if v == v and v != 0: roe = v; break
        if roe is None:
            for it in items:
                if it.get('WEIGHTAVG_ROE') is not None:
                    roe = float(it['WEIGHTAVG_ROE']); break
        if roe is not None: r['roe'] = roe
        for it in items:  # 毛利率：最新非空
            if it.get('XSMLL') is not None:
                r['gm'] = round(float(it['XSMLL']) / 100, 6); break
    except Exception:
        pass
    return r

def parse_main(res):
    r = {}
    try:
        items = (res or {}).get('result', {}).get('data') or []
        if items:
            d = items[0]
            if d.get('XSJLL') is not None: r['nm'] = round(float(d['XSJLL']) / 100, 6)
            if d.get('ZCFZL') is not None: r['dr'] = round(float(d['ZCFZL']) / 100, 6)
            if d.get('TOTALOPERATEREVE') is not None: r['rev'] = round(d['TOTALOPERATEREVE'] / 1e8, 2)
            if d.get('PARENTNETPROFIT') is not None: r['np'] = d['PARENTNETPROFIT']
    except Exception:
        pass
    return r

def parse_holder(res):
    try:
        items = (res or {}).get('result', {}).get('data') or []
        for it in items:
            if it.get('HOLDER_RATIO_TOTAL') is not None:
                return round(float(it['HOLDER_RATIO_TOTAL']) / 100, 6)
    except Exception:
        pass
    return None

# ---------- emweb 接口（分红/概况/股东） ----------
def emw(path, mkt, code):
    return http_json(EMWEB + path, params={'code': mkt + code})

HOLDER_RE = [re.compile(x) for x in (
    r'控股股东为(.+?)[，。,；\n]', r'控股股东是(.+?)[，。,；\n]',
    r'控股股东[：:]\s*(.+?)[，。,；\n]', r'实际控制人为(.+?)[，。,；\n]', r'实际控制人[：:]\s*(.+?)[，。,；\n]')]

def fill_emweb(code, mkt, row, close, net_profit):
    if mkt == 'BJ': return  # 北交所无 emweb F10
    # p3 ShareholderResearch：控股股东（优先级最高，无条件覆盖）
    d = emw('ShareholderResearch/PageAjax', mkt, code) or {}
    try:
        sjkzr = d.get('sjkzr') or []
        if sjkzr and sjkzr[0].get('HOLDER_NAME'):
            row[FIDX['CTRL_HOLDER']] = sjkzr[0]['HOLDER_NAME'].strip()
        if row[FIDX['CTRL_HOLDER']] is None:
            sdgd = d.get('sdgd') or []
            if sdgd and sdgd[0].get('HOLDER_NAME'):
                row[FIDX['CTRL_HOLDER']] = sdgd[0]['HOLDER_NAME'].strip()
    except Exception:
        pass
    # p2 CompanySurvey：主营业务 + 控股股东正则兜底
    d = emw('CompanySurvey/PageAjax', mkt, code) or {}
    try:
        jbzl = d.get('jbzl') or []
        if jbzl:
            org = jbzl[0].get('ORG_PROFILE')
            if org:
                row[FIDX['MAIN_BUS']] = org[:500].strip()
                if row[FIDX['CTRL_HOLDER']] is None:
                    for rex in HOLDER_RE:
                        m = rex.search(org)
                        if m and m.group(1):
                            row[FIDX['CTRL_HOLDER']] = m.group(1).strip(); break
    except Exception:
        pass
    # p1 BonusFinancing：分红/募资/派现/股息率/支付率
    d = emw('BonusFinancing/PageAjax', mkt, code) or {}
    try:
        lnfhrz = d.get('lnfhrz') or []
        if lnfhrz and lnfhrz[0].get('TOTAL_DIVIDEND') is not None:
            row[FIDX['DIVIDEND']] = round(lnfhrz[0]['TOTAL_DIVIDEND'] / 1e8, 2)
        raise_total = 0.0
        for it in (d.get('zfmx') or []):
            if it.get('NET_RAISE_FUNDS'): raise_total += it['NET_RAISE_FUNDS']
        fxxg = d.get('fxxg') or {}
        if fxxg.get('NET_RAISE_FUNDS'): raise_total += fxxg['NET_RAISE_FUNDS']
        if raise_total > 0: row[FIDX['FUNDRAISE']] = round(raise_total / 1e8, 2)
        fhyx = d.get('fhyx') or []
        latest = next((it for it in fhyx if it.get('ASSIGN_PROGRESS') == '实施方案' and it.get('IMPL_PLAN_PROFILE')), None)
        if latest:
            m = re.search(r'10派([\d.]+)元', latest['IMPL_PLAN_PROFILE'] or '')
            if m:
                per10 = float(m.group(1))
                if per10 == per10 and per10 > 0 and close and close > 0:
                    row[FIDX['DIV_YIELD']] = round((per10 / 10) / close, 6)
        if row[FIDX['DIVIDEND']] is not None:
            row[FIDX['CASH_DIV']] = row[FIDX['DIVIDEND']]
            if net_profit and net_profit > 0:
                dpr = row[FIDX['DIVIDEND']] * 1e8 / net_profit
                if 0 < dpr <= 1.5: row[FIDX['PAYOUT_RATIO']] = round(min(dpr, 1), 6)
            if row[FIDX['DIV_YIELD']] is None and row[FIDX['MKT_CAP']] and row[FIDX['MKT_CAP']] > 0:
                dy = row[FIDX['DIVIDEND']] / row[FIDX['MKT_CAP']]
                if 0 < dy < 0.2: row[FIDX['DIV_YIELD']] = round(dy, 6)
    except Exception:
        pass

def fetch_one(code, name, old_row):
    mkt = mkt_of(code)
    v = http_json(DC, build_params('RPT_VALUEANALYSIS_DET',
        'SECURITY_CODE,SECURITY_NAME_ABBR,PE_TTM,PB_MRQ,PS_TTM,PEG_CAR,TOTAL_MARKET_CAP,CLOSE_PRICE', code, 1))
    f = http_json(DC, build_params('RPT_LICO_FN_CPD',
        'SECURITY_CODE,WEIGHTAVG_ROE,XSMLL,BPS,YSHZ,SJLHZ,QDATE,DATATYPE', code, 8, 'UPDATE_DATE'))
    m = http_json(DC, build_params('RPT_F10_FINANCE_MAINFINADATA',
        'SECURITY_CODE,XSJLL,ZCFZL,TOTALOPERATEREVE,PARENTNETPROFIT,REPORT_DATE_NAME', code, 4, 'UPDATE_DATE'))
    h = http_json(DC, build_params('RPT_F10_EH_HOLDERNUM',
        'SECURITY_CODE,HOLDER_RATIO_TOTAL', code, 3, 'END_DATE'))
    val, fin, main = parse_valuation(v), parse_financial(f), parse_main(m)
    holder_ratio = parse_holder(h)
    has_data = val.get('pe') is not None or val.get('pb') is not None or fin.get('roe') is not None
    if not has_data:
        return old_row, False
    row = list(old_row) if old_row else [code, name, ''] + [None] * 18
    if val.get('abbr') is not None: row[FIDX['ABBR']] = val['abbr']
    if val.get('mktCap') is not None: row[FIDX['MKT_CAP']] = val['mktCap']
    if main.get('rev') is not None: row[FIDX['TOTAL_REV']] = main['rev']
    if val.get('pe') is not None: row[FIDX['PE']] = val['pe']
    if val.get('pb') is not None: row[FIDX['PB']] = val['pb']
    if val.get('peg') is not None: row[FIDX['PEG']] = val['peg']
    if val.get('ps') is not None: row[FIDX['PS']] = val['ps']
    if fin.get('gm') is not None: row[FIDX['GROSS_MARGIN']] = fin['gm']
    if main.get('nm') is not None: row[FIDX['NET_MARGIN']] = main['nm']
    if fin.get('roe') is not None: row[FIDX['ROE']] = round(fin['roe'] / 100, 6)
    if main.get('dr') is not None: row[FIDX['DEBT_RATIO']] = main['dr']
    if holder_ratio is not None: row[FIDX['HOLDER_RATIO']] = holder_ratio
    fill_emweb(code, mkt, row, val.get('close'), main.get('np'))
    return row, True

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mode', choices=['dry', 'full'], default='dry')
    ap.add_argument('--sample', type=int, default=5)
    ap.add_argument('--workers', type=int, default=16)
    args = ap.parse_args()

    idx = json.load(open('stock_index.json', encoding='utf-8'))
    stocks = idx['stocks']
    print('stock_index: %d codes' % len(stocks))

    base = {}
    old_v = 1
    old = None
    try:
        old = json.load(open('db_data.json', encoding='utf-8'))
        old_v = int(old.get('_meta', {}).get('v', 1))
        for r in old.get('d', []):
            base[r[0]] = r
        print('existing db: v%d, %d rows' % (old_v, len(base)))
    except FileNotFoundError:
        print('no existing db_data.json, building from scratch')

    codes = list(stocks.keys())
    if args.mode == 'dry':
        codes = codes[:args.sample]

    results, done, updated, failed = {}, 0, 0, 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(fetch_one, c, stocks[c], base.get(c)): c for c in codes}
        for fu in as_completed(futs):
            c = futs[fu]
            try:
                row, ok = fu.result()
                results[c] = row
                if ok: updated += 1
                else: failed += 1
            except Exception as e:
                failed += 1
                print('    ! %s exception: %s' % (c, str(e)[:100]))
            done += 1
            if done % 500 == 0:
                print('progress %d/%d updated=%d failed=%d elapsed=%.0fs' % (done, len(codes), updated, failed, time.time() - t0))

    print('DONE: %d fetched, updated=%d failed=%d, %.0fs' % (len(results), updated, failed, time.time() - t0))
    if failed and failed / max(1, len(results)) > 0.2:
        print('FATAL: failure rate %.1f%% > 20%%, aborting' % (100 * failed / max(1, len(results))))
        sys.exit(2)

    show = list(results.items())[:3]
    for c, row in show:
        print('SAMPLE %s: %s' % (c, json.dumps(row, ensure_ascii=False)[:400]))

    if args.mode != 'full':
        print('DRY RUN: no files written')
        return

    # 顺序：旧库顺序优先，新代码按 stock_index 顺序追加
    order = [r[0] for r in old['d']] if old else []
    final = []
    seen = set()
    for c in order:
        if c in results and results[c] is not None:
            final.append(results[c]); seen.add(c)
        elif c in base and base[c] is not None:
            final.append(base[c]); seen.add(c)
    for c in codes:
        if c not in seen and c in results and results[c] is not None:
            final.append(results[c]); seen.add(c)

    bj = datetime.now(timezone(timedelta(hours=8)))
    new_v = old_v + 1
    meta = {'v': new_v, 'd': bj.strftime('%Y-%m-%d'), 't': int(bj.timestamp() * 1000), 'c': len(final)}
    payload = {'d': final, '_meta': meta}
    with open('db_data.json', 'w', encoding='utf-8') as fp:
        json.dump(payload, fp, ensure_ascii=False, separators=(',', ':'))
    with open('db_meta.json', 'w', encoding='utf-8') as fp:
        json.dump(meta, fp, ensure_ascii=False, separators=(',', ':'))
    print('WROTE db_data.json v%d %s count=%d size=%d' % (
        new_v, meta['d'], meta['c'], len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')))))

if __name__ == '__main__':
    main()
