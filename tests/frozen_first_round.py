"""Offline freeze evaluation. Decisions describe the inspected image, never dispatch work."""
import argparse
import csv
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from core.io import file_sha256
from core.release_manifest import image_attempt_phase, receipt_source_attachments


def _review(record, native, old=None):
    """Record independent visual observations. Never infer them from a legacy grade."""
    fields={'商品事实':('正确','错误'), '核心用途':('达成','未达成'), '设计执行':('完整','有偏差'),
            '处置建议':('替换','省略','重做')}
    previous=old.get('review',{}) if old and old['native_sha256']==native else {}
    review={k:(record.get(k,previous.get(k)) or '').strip() for k in (*fields,'判断依据')}
    for key, options in fields.items():
        if review[key] and (not native or review[key] not in options):
            raise ValueError(f'{record.get("子体")}/{record.get("图位")} {key} needs a native image and one of {options}')
    facts, purpose, design=review['商品事实'],review['核心用途'],review['设计执行']
    if not native:
        quality='缺图'
    elif facts=='错误' or purpose=='未达成':
        quality='不宜使用'
    elif not (facts and purpose):
        quality='待核实'
    else:
        quality='可用待优化' if design=='有偏差' else '直接接受'
    if review['处置建议'] and (quality!='不宜使用' or not review['判断依据']):
        raise ValueError('替换、省略或重做需要指出具体的商品错误或用途缺失及判断依据')
    return dict(quality=quality,review=review)


def _summary(rows, *, first=False):
    """Keep the frozen denominator. Unknown judgments are visible, never scored as a failure or a pass."""
    def rate(n, total, pending=0):
        return dict(count=n,total=total,pending=pending,
                    percent=round(100*n/total,2) if total and not pending else None)

    counts=Counter(r['quality'] for r in rows)
    returned=[r for r in rows if r['native_sha256']]
    total,native=len(rows),len(returned)
    usable=counts['直接接受']+counts['可用待优化']
    metrics={'首轮出图率' if first else '出图率':rate(native,total)}
    for name,field,yes in [('商品事实正确率','商品事实','正确'),('核心用途达成率','核心用途','达成'),
                           ('设计完整执行率','设计执行','完整')]:
        answers=Counter(r['review'][field] for r in returned)
        metrics[name]=rate(answers[yes],native,answers[''])
    metrics['实际可用率']=rate(usable,total,counts['待核实'])
    actions=Counter(r['review']['处置建议'] or '待判断' for r in returned if r['quality']=='不宜使用')
    metrics['必要重做率']=rate(actions['重做'],native,counts['待核实']+actions['待判断'])
    return dict(expected=total,native=native,usable=usable,quality=dict(counts),actions=dict(actions),metrics=metrics)


def capture(inventory, observations, *, previous=None, version='', gallery=None):
    """Score the fixed population and the original provider attempt, including absent rows."""
    key=lambda row:(row['子体'],row['图位'])
    slots={key(row):row for row in inventory}
    initial=[r for r in observations if (r.get('组别') or '首轮')=='首轮']
    seen={key(row):row for row in initial}
    if not slots or len(slots)!=len(inventory) or len(seen)!=len(initial):
        raise ValueError('Empty frozen inventory or ambiguous duplicate slot')
    scope=sha256(json.dumps(sorted((child,role,r['品类'],r.get('源图',''),r.get('原图SHA256','')) for (child,role),r in slots.items()),
                            ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
    expected_sources={(r['子体'], r['源图'], r['原图SHA256']) for r in gallery or ()}
    goals=sorted((child,role,r['专项']) for (child,role),r in slots.items() if r.get('专项'))
    if gallery is not None or goals:
        scope=sha256(json.dumps([scope, sorted(expected_sources), goals],ensure_ascii=False).encode()).hexdigest()
    if previous and (previous['scope_sha256']!=scope or version and version!=previous['version']):
        raise ValueError('Frozen inventory changed')
    prior={(r['child'],r['role']):r for r in (previous or {}).get('slots',[])}
    rows=[]
    for (child,role),item in slots.items():
        record=seen.get((child,role),{})
        old=prior.get((child,role),{})
        path=record.get('原回执')
        receipt=json.loads(Path(path).read_text(encoding='utf-8-sig')) if path else {}
        audit=receipt.get('request_audit',{})
        attempt=audit.get('attempt_id') or record.get('首笔实发号') or old.get('attempt_id','')
        native=record.get('原生回图')
        if receipt and (audit.get('logical_task_id')!=f'generate:{child}:{role}' or receipt.get('replaces')
                        or audit.get('revision_mode')!='initial' or not audit.get('attempt_id')
                        or record.get('首笔实发号') not in (None,'',attempt)):
            raise ValueError(f'{child}/{role} original receipt identity mismatch')
        if old and attempt!=old['attempt_id']:
            raise ValueError(f'{child}/{role} cannot substitute a later attempt')
        native_hash=file_sha256(Path(native)) if native else ''
        if native_hash and (not receipt or native_hash!=receipt.get('raw_sha256')):
            raise ValueError(f'{child}/{role} native image does not match the original receipt')
        if old.get('native_sha256') and native_hash and native_hash!=old['native_sha256']:
            raise ValueError(f'{child}/{role} original image bytes changed')
        native_hash=native_hash or old.get('native_sha256','')
        phase=image_attempt_phase(receipt,path) if receipt else old.get('phase','')
        attempts=(list(receipt_source_attachments(receipt,(child,role),path,include_pending=True))
                  if receipt else old.get('request_attachments',old.get('sent_sources',[])))
        uses=attempts if receipt.get('status')=='finalized' and receipt.get('raw_sha256') else old.get('sent_sources',[])
        dispatch={'prepared':'仅准备','local_submission_started':'已开始提交，未确认到达',
                  'gateway_result_unknown':'网关已响应，结果未知','provider_failed':'已确认失败',
                  'response_received':'已收到响应'}.get(phase,'仅登记请求号' if attempt else '未记录')
        goal=item.get('专项','')
        focus=record.get('专项结果') or old.get('focus_result') or '待核对'
        if goal and (focus not in ('命中','未覆盖','待核对') or focus=='命中' and not native_hash):
            raise ValueError(f'{child}/{role} invalid focus result')
        rows.append(dict(sent_sources=uses,request_attachments=attempts,focus=goal,focus_result=focus if goal else '',child=child,role=role,category=item['品类'],source=item.get('源图',''),
            planning=record.get('首轮规划') or old.get('planning') or ('已形成' if attempt else '未记录'),
            planning_id=record.get('首笔规划号') or old.get('planning_id',''),
            attempt_id=attempt,phase=phase,dispatch=dispatch if attempt else record.get('首轮派工') or old.get('dispatch','未记录'),
            task_fingerprint=audit.get('task_fingerprint') or old.get('task_fingerprint',''),
            prompt_sha256=(audit.get('request_fields') or {}).get('prompt_sha256') or old.get('prompt_sha256',''),
            receipt_status=receipt.get('status') or old.get('receipt_status',''),
            provider=receipt.get('provider') or old.get('provider',''),model=audit.get('model') or old.get('model',''),
            native_sha256=native_hash,**_review(record,native_hash,old)))
    categories,groups=defaultdict(list),defaultdict(list)
    for row in rows:
        categories[row['category']].append(row)
        groups[row['category']+'/'+row['role'].split('_')[0]].append(row)
    def originals(field, phases=None):
        return expected_sources & {(r['child'],u['source_id'],u['original_sha256']) for r in rows
                                    if phases is None or r['phase'] in phases for u in r[field]}
    covered=originals('sent_sources')
    started=originals('request_attachments')
    acknowledged=originals('request_attachments',{'gateway_result_unknown','provider_failed','response_received'})
    coverage=None if gallery is None else dict(expected=len(expected_sources),covered=len(covered),
        complete=bool(expected_sources) and expected_sources<=covered,missing=sorted(expected_sources-covered),
        submission_unconfirmed=sorted(started-acknowledged-covered),acknowledged_undelivered=sorted(acknowledged-covered),
        not_submitted=sorted(expected_sources-started-covered))
    # A correction or a fixed-plan control never fills a hole in the frozen population.
    separate={name:[dict(r,**_review({},r['native_sha256'],r)) for r in (previous or {}).get(name,[])]
              for name in ('supplements','controls')}
    attempts={r['attempt_id'] for r in rows if r['attempt_id']}
    attempts.update(r['attempt_id'] for group in separate.values() for r in group)
    for record in observations:
        group=record.get('组别') or '首轮'
        if group=='首轮':continue
        if group not in {'补图','固定规划对照'} or key(record) not in slots:
            raise ValueError('Unknown frozen comparison or slot')
        child,role=key(record)
        path=Path(record['原回执'])
        receipt=json.loads(path.read_text(encoding='utf-8-sig'))
        audit=receipt.get('request_audit') or {}
        attempt=audit.get('attempt_id')
        native=file_sha256(Path(record['原生回图'])) if record.get('原生回图') else ''
        if (not attempt or attempt in attempts or audit.get('logical_task_id')!=f'generate:{child}:{role}'
                or native and native!=receipt.get('raw_sha256')):
            raise ValueError('Comparison receipt or image mismatch')
        attempts.add(attempt)
        separate['supplements' if group=='补图' else 'controls'].append(dict(
            child=child,role=role,attempt_id=attempt,phase=image_attempt_phase(receipt,path),
            native_sha256=native,**_review(record,native),
            sent_sources=list(receipt_source_attachments(receipt,(child,role),path)),
            prompt_sha256=(audit.get('request_fields') or {}).get('prompt_sha256','')))
    return dict(**_summary(rows,first=True),source_coverage=coverage,**separate,
        comparisons={name:_summary(group) for name,group in separate.items()},
        all_returned=all(r['native_sha256'] for r in rows),dispatch=dict(Counter(r['dispatch'] for r in rows)),
        focus=dict(Counter(r['focus_result'] for r in rows if r['focus'])),scope_sha256=scope,version=version or (previous or {}).get('version',''),observed_at=datetime.now(timezone.utc).isoformat(),slots=rows,
        by_category={name:_summary(group,first=True) for name,group in categories.items()},
        by_role={name:_summary(group,first=True) for name,group in groups.items()},
        later_discovered=[list(k) for k in sorted(seen.keys()-slots.keys())])


def main():
    parser=argparse.ArgumentParser(description='Seal first-round results separately from corrections. Output is create-only.')
    parser.add_argument('--inventory',required=True,type=Path,help='Pre-frozen CSV with 品类,子体,图位,源图')
    parser.add_argument('--observations',required=True,type=Path,help='CSV with 子体,图位,原回执,原生回图. Optional 组别 (首轮/补图/固定规划对照), 商品事实 (正确/错误), 核心用途 (达成/未达成), 设计执行 (完整/有偏差), 处置建议 (替换/省略/重做), 判断依据. Leave unknowns blank.')
    parser.add_argument('--gallery',type=Path,help='Independent source inventory with 子体,源图,原图SHA256')
    parser.add_argument('--previous',type=Path,help='Original capture when recording a late result for the same attempt')
    parser.add_argument('--version',help='Revision recorded for the run when its scope was frozen')
    parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args()
    def read(path):
        with path.open(encoding='utf-8-sig',newline='') as stream:
            return list(csv.DictReader(stream))
    result=capture(read(args.inventory),read(args.observations),version=args.version or '',gallery=read(args.gallery) if args.gallery else None,
                   previous=json.loads(args.previous.read_text(encoding='utf8')) if args.previous else None)
    with args.output.open('x',encoding='utf8') as stream:
        json.dump(result,stream,ensure_ascii=False,indent=2)


if __name__=='__main__':
    main()
