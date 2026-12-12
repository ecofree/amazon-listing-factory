"""Deterministic plan compilation. The planner owns visual meaning; no second judge."""
from __future__ import annotations

from copy import deepcopy
import json
import re
from typing import Any

from .image_reference_context import product_features, has_visible_product_evidence, planned_edit_source, selected_objects, valid_copy_target, project_reference_uses, valid_source_box
from .image_task_inputs import task_specs, display_quantity_issues, copy_occurrence
from .measurement_sources import measurement_authority, printed_weight_read
from .copy_measurements import _axis, _owner
from .text_evidence import (has_bad_encoding, us_measurement_text, extract_measurements, normalize_text,
                            measurement_qualifiers, measurement_values_match)
from .planning_identity import content_key
from .planning_contract import ART_FIELDS, DESIGN_FIELD_SCHEMAS, brief_schema, schema_issues, duplicate_issues
from .required_role_policy import authorized_staging_targets, compiled_image_policy

PLANNING_POLICY = 'planner-owned-plan-v1'
_SOCIAL_PROOF = re.compile(r'\b(?:users?|customers?|buyers?|owners?|reviewers?)\s+(?:would\s+)?(?:recommend|report|agree|prefer|love|trust)\b'
    r'|\b(?:(?:customer|user|buyer|star)[ -]ratings?|testimonials?|verified (?:reviews?|customers?)|(?:five|5)[ -]star reviews?|ranked top|recommend(?:ed)? by|'
    r'loved (?:and|&) trusted|top (?:pick|choice)|endorsed by|editor.s choice|to (?:their )?family and friends|our community of satisfied|global statistics|customer survey|design awards?|award[ -]winning|customer (?:service|support))\b'
    r'|\b(?:data sourced from|survey (?:conducted|commissioned) by)\b|\brated\s+\d+(?:\.\d+)?\s+(?:out of|/)\s*5\b',re.I)
_ATTRIBUTION = re.compile(r'(?:\b(?:sourced from|source:|conducted by|commissioned by)\s+)([\w& -]+?)(?:\s+(?:global statistics|survey|data)|[,.;]|$)',re.I)
_REFERRED_BRAND = re.compile(r'(?:\brecommend\s+|^(?!.*\brecommend\b))([\w& -]{1,60}?)\s+to (?:their )?family and friends',re.I)
_QUALIFIED_CLAIM = re.compile(
    r"\b(?:no|not|never|only|cannot|can.t|must|without|supports|support (?:up to|all|any)|supported|unsupported|allows?|prevents?|protects?|"
    r"incompatible|compatible|fits? (?:all|any)|required|optional|includes?|included|supplied|provided|bundled|comes with|sold separately|"
    r"safe(?:ty)?|certified|approved|rated|guaranteed|proof|resistant|capacity|limit)\b", re.I)
_FALLBACK_LIMIT = re.compile(r"\b(?:no|not|never|only|cannot|must|without|prevent\w*|protect\w*|sold separately)\b",re.I)
_INCLUDED_FIELDS = {'included components','included items','included in the box'}
_INCLUDED = re.compile(r"\b(?:includ(?:e[ds]?|ing)|(?:comes?|supplied|provided|bundled) with)\b",re.I)


def _ground_caption(binding, evidence, source_for_id):
    """Project fact-changing wording onto a cited statement; leave ordinary design copy editable."""
    if not isinstance(binding,dict) or not isinstance(binding.get('text'),str):
        return binding
    ids = binding.get('evidence_ids')
    if not isinstance(ids,list) or not ids or any(not isinstance(i,str) or i not in evidence for i in ids):
        return binding  # Structural errors are reported by the existing evidence validator.
    wording = binding['text'].strip()
    cited = [evidence[i] for i in ids]
    def comparable(value):
        value=us_measurement_text(value).casefold().replace('’',"'")
        value=re.sub(r'(?<=\d)(?=[a-z])',' ',value)
        value=re.sub(r'(?<=[a-z])[-‐‑](?=[a-z])',' ',value)
        value=re.sub(r'\s*[|·•]\s*',' | ',value)
        value=re.sub(r'\binclud(?:es|ed|ing)\b','include',value)
        return ' '.join(value.split()).strip(' .:;')
    wanted = comparable(wording)
    readings = [comparable(v) for v in cited]
    if wanted in readings:
        return binding
    # The planner orders the output. The citations identify evidence, not its display order.
    target=binding.get('target') or {}
    origins = [source_for_id.get(i) for i in ids]
    if all(origins) and {o[0] for o in origins}=={target.get('source_id')}:
        step = re.fullmatch(r'(?:step\s*)?(\d+)[.):\-]\s*(.+)',wanted)
        if step and 'step '+step[1] in readings:
            body = re.split(r'[.):\-]\s*',wording,1)[1]
            action = {**binding,'text':body,'evidence_ids':[i for i,r in zip(ids,readings) if r!='step '+step[1]]}
            return binding if action['evidence_ids'] and _ground_caption(action,evidence,source_for_id)==action else None
    photo = sorted(((o,s.lstrip('✓✔ ')) for o,s in zip(origins,cited) if o),key=lambda p:p[0][1])
    if len(photo)>1 and len({o[0] for o,_ in photo})==1:
        locations, phrases = zip(*photo)
        shared_box = locations[0][2] and all(o[2] and _common_region(locations[0][2],o[2]) for o in locations[1:])
        # A single printed statement can span OCR lines, including a separate value
        # with its own comparison sign. Never join fragments from different panels.
        combined=' '.join(phrases)
        if shared_box and wanted==comparable(combined):
            return binding
        consecutive = all(b[1]==a[1]+1 for a,b in zip(locations,locations[1:]))
        if (consecutive and not any(o[2] for o in locations) and len(photo)==2
                and comparable(phrases[-1]) in {'needed','required','included','only'} and wanted==comparable(combined)):
            return binding
        # Match complete selected inscriptions in the authored text, never slot
        # values into unnamed parts or treat a shared OCR box as a list by itself.
        spans=[]
        for phrase in phrases:
            literal=comparable(phrase)
            match=re.search(r'(?<!\w)'+re.escape(literal)+r'(?!\w)',wanted) if literal else None
            if match:spans.append((match.start(),match.end(),phrase))
        if len(spans)==len(phrases):
            spans.sort()
            tail=wanted[spans[-1][1]:].strip()
            named=tail.isalpha() and any(not o and tail in s.split() for o,s in zip(origins,readings))
            if (not spans[0][0] and (not tail or named) and all(
                    a[1]<b[0] and re.fullmatch(r'\s*[,|/&;:]?\s*(?:and\s*)?',wanted[a[1]:b[0]])
                    for a,b in zip(spans,spans[1:]))):
                return {**binding,'text':' · '.join(s[2] for s in spans)}
        if shared_box and consecutive and len(photo)==len(cited):
            # A paraphrase may need the full source wording. Keep the whole
            # photographed statement together, never choose a single line by rank.
            cited=[' · '.join(phrases) if all(s[:1].isupper() for s in phrases) else combined]
    sources = [s.strip(' -') for v in cited for s in re.split(r'(?<=[.!?;])\s+|(?<=[a-z])\.(?=[A-Z])|\s+\|\s+',v) if s.strip(' -')]
    try:
        values = extract_measurements(wording)
    except ValueError:
        return None
    numeric = bool(values or re.search(r'\b\d+(?:\.\d+)?\b|\b(?:two|three|four|five|six|seven|eight|nine|ten)\s+\w+',wording,re.I))
    if _SOCIAL_PROOF.search(wording):
        endorsement=next((s for s in sources if _SOCIAL_PROOF.search(s) and not _ATTRIBUTION.search(s)),None)
        return {**binding,'text':endorsement} if endorsement else None
    def subject_words(phrase):
        words = set(re.findall(r'[a-z]+',phrase)) - {'a','an','the','to','from','in','is','on','and','for','of','with'}
        return {re.sub(r'(?:ing|ed|s)$','',word) if len(word)>5 else word for word in words}
    words = subject_words(wanted)
    if len(values)==1 and target.get('subject'):
        # The physical target owns the dimension. Multiple citations can prove
        # the same span without authorizing a second description of it.
        subject=target['subject'].casefold()
        owner=subject_words(subject)
        spans=[v for v in cited if measurement_values_match(v,wording) and owner & subject_words(v.casefold())
               and not _FALLBACK_LIMIT.search(v) and not _QUALIFIED_CLAIM.search(v)]
        literal=values[0]['raw_text']
        if wording==literal and spans:
            return binding
        if (len(spans)==len(cited)>1 and _owner(subject)!='product'
                and _owner(wording) in {'product',_owner(subject)}
                and all(_owner(s)==_owner(subject) for s in spans)
                and _axis(wording) and {_axis(s) for s in spans if _axis(s)}=={_axis(wording)}
                and not measurement_qualifiers(wording) and not _FALLBACK_LIMIT.search(wanted)):
            return {**binding,'text':literal}
    qualified=_QUALIFIED_CLAIM.search(wording)
    # The selected relation and its object must survive together. The other
    # citation may describe that same object more precisely (e.g. its colour).
    if _INCLUDED.search(wanted) and not _FALLBACK_LIMIT.search(wanted):
        noun_phrase = _INCLUDED.sub(' ',wanted).strip()
        subject = subject_words(noun_phrase)
        head = subject_words(noun_phrase.split()[-1]) if subject else set()
        numbers = re.findall(r'\b(?:\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten)\b',noun_phrase)
        for clause in (c for s in sources for c in re.split(r'[,;]|\bbut\b',s.casefold())):
            match = _INCLUDED.search(clause)
            if not match or _FALLBACK_LIMIT.search(clause) or re.search(r"\b(?:may|might|can|if|unless|doesn.t)\b",clause):
                continue
            after = clause[match.end():].strip()
            object_words = subject_words(after or clause[:match.start()])
            if (head & object_words and all(re.search(r'\b'+re.escape(n)+r'\b',clause) for n in numbers) and
                    (subject <= object_words or any(subject <= subject_words(s.casefold()) for s in sources))):
                return binding
        return None
    def alternatives(phrase):
        return set(re.split(r'\s*(?:,\s*(?:or\s+)?|\bor\b)\s*',phrase))
    selected=re.fullmatch(r'no ([a-z ,]+?)(?: (?:needed|required))?',wanted)
    for statement in sources:
        original=comparable(statement)
        # A coordinated list shares its governing predicate: "requires no A, B or C".
        if selected and re.fullmatch(r'[^,;:]*?\brequires? no [a-z ,]+(?: ever)?',original):
            items=re.split(r'\brequires? no ',original,maxsplit=1)[1]
            if (not re.search(r'\b(?:if|unless|only|not|except|when|may|might|but|however|occasionally|sometimes)\b',original)
                    and alternatives(selected[1]) <= alternatives(items.removesuffix(' ever'))):
                return binding
        match=re.search(r'(?<!\w)'+re.escape(wanted)+r'(?!\w)',original) if wanted else None
        if match and not _FALLBACK_LIMIT.search(original[:match.start()].rsplit(',',1)[-1]) and not (
                numeric and wanted!=original or re.search(r'^\s+(?:only|not|limit)\b',original[match.end():])):
            return binding
    if not numeric and not qualified:
        # A restriction on another clause does not revoke a visual feature or material description.
        # Reusing the restricted predicate itself without its negation can reverse the source fact.
        qualified=any(_FALLBACK_LIMIT.search(s) and re.search(r'\b(?:falls?|hinged|mounted|can|must|will|fits|tips)\b',wanted)
                      and len(words & subject_words(s.casefold()))>=2 for s in sources)
        if not qualified:
            return binding
    # Only restore an unambiguous cited statement. A competing caption or an
    # unrelated numeric statement is not an alternative to the selected claim.
    if len(set(sources))!=1:
        return None
    statement=sources[0]
    if len(statement)>150 or _SOCIAL_PROOF.search(statement):
        return None
    original=comparable(statement)
    if numeric:
        if re.sub(r'\s*\+\s*','+',wanted)==re.sub(r'\s*\+\s*','+',original):
            return {**binding,'text':statement}
        if not values:
            # Preserve a count with its evidenced noun. A different owner or
            # qualifier cannot be inferred from a matching standalone number.
            names=('one','two','three','four','five','six','seven','eight','nine','ten')
            def counts(phrase):
                return [str(1+names.index(v)) if v in names else v
                        for v in re.findall(r'\b(?:\d+(?:\.\d+)?|'+'|'.join(names)+r')\b',phrase)]
            if (counts(wanted)==counts(original)
                    and len(words & subject_words(original))>=2):
                return {**binding,'text':statement}
            return None
        # Standalone spec headings may express the same clearance as a floor-relative
        # height. Use the actual spec wording, never infer an overall height or width.
        if (len(values)==1 and not target and measurement_values_match(statement,wording) and _owner(statement)=='clearance'
                and _axis(wording)=='height' and _owner(wording)=='product'
                and re.fullmatch(r'height (?:off|above|from) (?:the )?(?:ground|floor)',wanted.replace(comparable(values[0]['raw_text']),'',1).strip())):
            return {**binding,'text':statement}
        if not measurement_values_match(statement,wording) or not (
                words & subject_words(original) - {'lb','lbs','kg','in','inch','pound','mm','cm'}):
            return None
        if target and wanted not in original:
            return None
    elif not _QUALIFIED_CLAIM.search(statement) and not subject_words(original)<=words:
        return None
    elif not words.intersection(subject_words(original)):
        return None
    return {**binding,'text':statement}


def _common_region(a, b, coverage=0.75, *, locator=False):
    """Return only the visible overlap when both boxes describe substantially the same area."""
    box=[max(a[0],b[0]),max(a[1],b[1]),min(a[2],b[2]),min(a[3],b[3])]
    area = (a[2]-a[0])*(a[3]-a[1])
    if not locator:area=max(area,(b[2]-b[0])*(b[3]-b[1]))
    return box if max(0,box[2]-box[0])*max(0,box[3]-box[1]) >= coverage*area else None


def scoped_source_claims(row, brand):
    """Source transcription stays intact. Only the listing brand can own an endorsement."""
    from .final_source_intents import demonstration_captions
    from .status import input_revision_id
    ocr=row.get('ocr_evidence') or {};claims=list(row.get('claims') or [])
    labels=demonstration_captions(ocr) if row.get('role')=='func' else []
    from .image_reference_context import valid_source_box
    boxes={}
    printed = set(ocr.get('lines') or ()) if row.get('role') in {'func','size'} else set()
    if row.get('role')=='size' and not row.get('measurements'):
        # A located heading on an unread chart does not create a feature claim.
        printed.intersection_update(c['text'] for c in claims)
    for span in ocr.get('text_positions') or ():
        if span.get('text') in printed and valid_source_box(span.get('box')):
            located = boxes.setdefault(span['text'], [])
            box = span['box']
            if not any(_common_region(box, prior) for prior in located):
                located.append(box)
    # A seller's two-column comparison owns its conclusions as well as its headings.
    # Locate the two columns on this original. The opposite heading need not say "Others".
    tight = {label:min(spans, key=lambda b:(b[2]-b[0])*(b[3]-b[1])) for label,spans in boxes.items()}
    headers = {t for t in printed if t.strip().casefold() == 'ours'}
    pairs = [(a,b,t) for name in headers if name in tight for a in [tight[name]]
             for t,b in tight.items() if (a[2] < b[0] or b[2] < a[0])
             and (max(a[1],b[1]) < min(a[3],b[3])
                  or t.strip().casefold() in {'others','theirs'}
                  or any(block in boxes[t] for block in boxes[name]))]
    headers.update(t for _,_,t in pairs)
    top = min((min(a[1],b[1]) for a,b,_ in pairs), default=1001)
    # A separate full-width section below both headings ends the comparison.
    end = min((p[1] for p in tight.values() for a,b,_ in pairs if p[1] > max(a[3],b[3])
               and p[0] <= min(a[0],b[0]) and p[2] >= max(a[2],b[2])), default=1001)
    def comparison_label(text):
        if text in headers:
            return True
        if not pairs or text not in tight:
            return False
        p = tight[text]
        if top <= p[1] < end:
            return True
        # A shared multi-line masthead belongs to the seller's poster. Independent
        # product captions have their own location or an independent child fact.
        return p[1] == min(b[1] for b in tight.values()) and p[3] <= top and any(
            other != text and b == p for other,b in tight.items())
    texts={r['text'] for r in claims};sha=row['source_sha256']
    for label in dict.fromkeys([*labels, *boxes]):
        if label not in texts:
            claims.append(dict(text=label,source_sha256=sha,evidence_id=input_revision_id({'source_sha256':sha,'text':label})[:20],
                               type='source_visible',confidence='source_visible'))
    named={m[1].strip().casefold() for line in ocr.get('lines',[]) for m in _ATTRIBUTION.finditer(line)}
    target=' '.join(str(brand or '').split()).casefold()
    def scope(claim):
        text=claim['text']
        if text in ocr.get('attribution_lines', ()):
            return {**claim,'type':'excluded_endorsement'}
        if comparison_label(text):
            return {**claim,'type':'excluded_comparison',**({'label_box':boxes[text][0]} if text in boxes else {})}
        if _SOCIAL_PROOF.search(text):
            explicit=_REFERRED_BRAND.search(text)
            identified=bool(target and target not in {'generic','unbranded','unknown'} and
                (not explicit or explicit[1].strip().casefold()==target)
                and (named=={target} or not named and re.search(r'(?<!\w)'+re.escape(target)+r'(?!\w)',text,re.I)))
            return {**claim,'type':'brand_endorsement' if identified else 'excluded_endorsement'}
        if text in labels:
            located=boxes.get(text,[])
            return {**claim,'type':'demonstration_label',**({'label_box':located[0]} if located else {})}
        return {**claim, 'label_box':boxes[text][0]} if text in boxes and claim.get('type')=='source_visible' else claim
    scoped=[scope(c) for c in claims]
    captions={c['text']:c for c in scoped if c.get('type')=='demonstration_label'}
    result=[]
    for claim in [*(c for c in scoped if c.get('type')!='demonstration_label'),
                  *(captions[label] for label in labels if label in captions)]:
        result.append(claim)
        if claim.get('type') not in {'demonstration_label','source_visible'}:
            continue
        label=claim['text']
        for box in boxes.get(label, [])[1:]:
            key = input_revision_id({'source_sha256':sha, 'text':label, 'box':box})[:20]
            result.append({**claim, 'evidence_id':key, 'label_box':box})
    return result


class VisualDesignKitCompileError(ValueError):
    def __init__(self, message: str, *, failure_owner: str = 'brief'):
        super().__init__(message)
        self.failure_owner = failure_owner


BINDING_FIELDS = {'source_id', 'source_intent_revision_id', 'source_sha256', 'role'}
DRAFT_FIELDS = {'role', 'source_id', 'image_direction', 'display_copy', 'evidence_assessment', 'retained_object_ids'}
_COPY_INSTRUCTION = re.compile(
    r'(?:^|[\r\n;])\s*(?:text|title|caption|slogan|headline|label|copy)\s*:\s*'
    r'|\b(?:render|write|print|spell|include|display|show|place)\s+(?:the\s+)?(?:following\s+)?'
    r'(?:text|title|caption|slogan|headline|label|words|copy)\s*(?:[:=]|["\u201c])', re.I)


def cleaned_source_claims(source: dict) -> list[dict]:
    result, seen = [], set()
    for claim in source.get('claims') or []:
        if not isinstance(claim, dict) or claim.get('type') in {'excluded_endorsement','excluded_comparison'}:
            continue
        identity, text = str(claim.get('evidence_id') or '').strip(), ' '.join(str(claim.get('text') or '').split())
        words = re.findall(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)?", text)
        if (not identity or not text or has_bad_encoding(text) or not words
                or any(len(w) == 1 and w.casefold() not in {'x', 'a', 'i'} and not w.isdigit() for w in words)):
            continue
        location = (text.casefold(), tuple(claim.get('label_box') or ()))
        if location not in seen:
            seen.add(location); result.append({'evidence_id': identity, 'text': text,
                **({'label_box':claim['label_box']} if claim.get('label_box') else {})})
    return result


def bind_planner_response(raw: dict, inventory: list[dict], *, sources=()) -> dict:
    if not isinstance(raw, dict) or not isinstance(raw.get('image_briefs'), list):
        raise VisualDesignKitCompileError('Planner response needs image_briefs')
    anchors = {row['role']: row['source_id'] for row in inventory}
    briefs = []
    for row in raw['image_briefs']:
        if not isinstance(row, dict) or not isinstance(row.get('role'), str) or row['role'] not in anchors:
            continue
        forbidden = set(row) & {'source_id', 'source_sha256', 'source_intent_revision_id', '_wire_error',
            'status','draft','error','failure_owner','display_copy_contract','measurement_authority'}
        bound = {**row, 'source_id': anchors[row['role']]}
        if duplicate_issues(row):
            bound['_wire_error'] = 'Planner repeated fields: ' + ', '.join(e['path'] for e in duplicate_issues(row))
        elif forbidden:
            bound['_wire_error'] = 'Planner returned program-owned fields: ' + ', '.join(sorted(forbidden))
        if bound.get('_wire_error'):
            bound = {'role':row['role'], 'source_id':anchors[row['role']], '_wire_error':bound['_wire_error']}
        else:
            direction=bound.get('image_direction')
            if direction is not None and (not isinstance(direction,dict) or any(
                    field in direction and (not isinstance(direction[field],list) or
                    not all(isinstance(item,str) for item in direction[field]))
                    for field in ('product_sources','measurement_ids'))):
                bound={'role':row['role'],'source_id':anchors[row['role']], '_wire_error':'Invalid image_direction source or measurement list'}
        if not bound.get('source_id') and not bound.get('_wire_error'):
            bound['source_id']=planned_edit_source(bound,sources)
        briefs.append(bound)
    return {'family_art_direction': raw.get('family_art_direction'), 'image_briefs': briefs}


def brief_draft(brief: dict) -> dict:
    if brief.get('status') == 'pending' and not brief.get('_wire_error') and isinstance(brief.get('draft'),dict):
        return deepcopy(brief['draft'])
    result = {k: deepcopy(v) for k, v in brief.items() if k in DRAFT_FIELDS}
    if 'display_copy_contract' in brief:
        copy = brief['display_copy_contract']; rows = copy['bindings']; title = bool(copy['title'])
        result['display_copy'] = {'title': deepcopy(rows[0]) if title else None,
                                  'labels': deepcopy(rows[1:] if title else rows)}
    return result


def canonical_draft(draft: dict) -> dict:
    result = brief_draft(draft)
    copy = result.get('display_copy')
    if isinstance(copy, dict) and isinstance(copy.get('labels'), list):
        for binding in [copy.get('title'), *copy['labels']]:
            if isinstance(binding, dict) and isinstance(binding.get('text'), str):
                binding['text'] = us_measurement_text(binding['text'])
    return result


def _printed_capacity(row, claims):
    """Admit a qualified capacity caption only with the same scope, value and current evidence."""
    if not isinstance(row,dict) or row.get('target') or not isinstance(row.get('text'),str):
        return False
    ids=row.get('evidence_ids')
    if not isinstance(ids,list):return False
    text=row['text']
    values=extract_measurements(text)
    if len(values)!=1 or values[0]['kind']!='weight_g' or not re.fullmatch(
            r'(?:max(?:imum)?[. ]*)?(?:weight |load )?capacity[: ]+[\d,.]+\s*(?:lb[s]?|pounds?|kg|kilograms?)',text.strip(),re.I):
        return False
    for c in claims or ():
        if (c.get('evidence_id') in ids and c.get('field_path') in
                {'product.specs.weight_capacity','product.specs.max_weight','product.specs.load_capacity'}
                and not re.search(r'\b(?:per|each|shel[fv]|drawer|lifting|distributed|static|dynamic)\w*\b',c['text'],re.I)
                and [v['canonical_pair'] for v in extract_measurements(c['text'])]==[values[0]['canonical_pair']]):
            return True
    return False


def _printed_size_caption(row, anchor, product_claims):
    """Authorize a selected printed cell or a complete, source-bound configuration range."""
    if not isinstance(row, dict) or not isinstance(row.get('text'), str):
        return False
    ids = row.get('evidence_ids')
    if not isinstance(ids, list) or not ids or not all(isinstance(k, str) for k in ids):
        return False
    def norm(text):
        return ''.join(normalize_text(text).casefold().split())
    claims = [c for c in anchor.get('claims', ()) if c.get('type') == 'source_visible']
    target = row.get('target')
    if target and (not valid_copy_target(target) or target.get('source_id') != anchor.get('source_id')):
        return False
    proposed = row['text']
    for claim in claims:
        if claim['evidence_id'] not in ids:
            continue
        printed = claim['text']
        heading, sep, value = printed.partition(':')
        if sep and ':' in proposed and 'range' in measurement_qualifiers(value):
            name, _, interval = proposed.partition(':')
            def range_heading(label):
                words = normalize_text(label).casefold().replace('recommended', 'recommend').split()
                if words[-1:] == ['only']:
                    words = ['only', *words[:-1]]
                return ''.join(words)
            if (range_heading(name) == range_heading(heading) and
                    measurement_values_match(value, interval.removesuffix(' total')) and
                    re.fullmatch(r'(?:[0-9.,]+\s*(?:"|inches|inch|in|cm|mm|ft)?\s*)-\s*[0-9.,]+\s*(?:"|inches|inch|in|cm|mm|ft)?',
                                 normalize_text(interval.removesuffix(' total')), re.I)):
                return True
    if target:
        return False
    title = next((c['text'] for c in product_claims if c.get('field_path') == 'product.title'), '')
    tables = [c for c in claims if '|' in c['text']]
    owners = {c['text'].split('|')[0].strip().casefold() for c in tables}
    matching = [o for o in owners if o and re.search(r'(?<!\w)' + re.escape(o) + r'(?!\w)', title, re.I)]
    matching = [o for o in matching if not any(o != other and o in other for other in matching)]
    for index, claim in enumerate(tables):
        if claim['evidence_id'] not in ids:
            continue
        cells = [c.strip() for c in claim['text'].split('|')]
        if len(matching) == 1 and cells[0].casefold() == matching[0]:
            if any(norm(proposed) == norm(cell) and re.search(r'\d', cell) for cell in cells[1:]):
                return True
        # One OCR table region can contain a column header and the next row of values.
        if not index or not claim.get('label_box') or claim['label_box'] != tables[index-1].get('label_box'):
            continue
        headers = [c.strip() for c in tables[index-1]['text'].split('|')]
        if len(headers) != len(cells) or not all(extract_measurements(cell) for cell in cells):
            continue
        axis = re.split(r'\b[LDWH]\s*[x×]\s*[LDWH]\b', headers[0], flags=re.I)[0].strip()
        if axis and not re.search(r'(?<!\w)' + re.escape(axis) + r'(?!\w)', title, re.I):
            continue
        for header, cell in zip(headers, cells):
            if norm(proposed) in {norm(cell), norm(header + ': ' + cell)}:
                return True
    return False


def _child_finish_projection(draft, claims):
    """A photographed configuration can establish operation without owning the child's finish."""
    evidence=next((c.get('text') for c in claims if c.get('field_path')=='product.fact_resolutions.color'),None)
    if not evidence:return draft
    try:resolution=json.loads(evidence)
    except (TypeError,ValueError):return draft
    if not isinstance(resolution,dict) or resolution.get('status') != 'confirmed' or not isinstance(resolution.get('value'), str):
        return draft
    finish = resolution['value'].strip()
    direction = draft['image_direction']
    if not finish or not isinstance(direction, dict):
        return draft
    from .template_field_values import color_map_value
    option_lists = (group for c in claims for group in re.findall(
        r'\b(?:colou?rs?|finishes)\s*\(([^()]+)\)',str(c.get('text','')),re.I))
    alternatives = {v.strip().casefold() for group in option_lists for v in group.split(',')}
    def foreign(value):
        value=normalize_text(value).casefold()
        if not value or re.search(r'(?<!\w)'+re.escape(value)+r'(?!\w)',finish,re.I):return False
        shade=color_map_value(value)
        return value in alternatives or bool(shade and shade!=color_map_value(finish))
    def reconcile(text):
        if not isinstance(text,str):return text
        def replace(match):
            return f"Use the current child's {finish} finish" if foreign(match['shade']) else match[0]
        return re.sub(r"\b(?:keep|retain|preserve|show|render|use) (?:its|their|the product's|the demonstrated product in (?:a|the)) "
                      r"(?P<shade>[\w-]+(?: [\w-]+){0,2}?) finish(?: visibly)?(?: unchanged)?"
                      r"(?: and (?:label|caption|describe|identify|distinguish) (?:it|them|the examples) [^.!?;]*)?",replace,text,flags=re.I)
    projected = {k:reconcile(v) if k in {'visual_goal','placement','supporting_view'} else v for k,v in direction.items()}
    copy = draft.get('display_copy')
    if isinstance(copy,dict) and set(copy)=={'title','labels'} and isinstance(copy['labels'],list):
        def other_finish(row):
            text=row.get('text') if isinstance(row,dict) and not row.get('target') else None
            match=re.fullmatch(r'.*\b(?:configurations?|examples?|product|finish) (?:shown |illustrated )?in ([\w -]+)[.]?',text,re.I) if isinstance(text,str) else None
            return match and foreign(match[1])
        copy={**copy,'title':None if other_finish(copy['title']) else copy['title'],
              'labels':[r for r in copy['labels'] if not other_finish(r)]}
    return {**draft,'image_direction':projected,**({'display_copy':copy} if copy is not None else {})}


def project_edit_brief(draft, sources, product_claims=(), *, authority=None, category_id='', reference_regions=None):
    """Project model proposals onto the editable layers of the source image."""
    family = draft.get('role', '').split('_', 1)[0]
    if family=='func' and isinstance(draft.get('image_direction'),dict):
        draft=_child_finish_projection(draft,product_claims)
    direction = draft.get('image_direction') or {}
    dropped_sources=set()
    if isinstance(direction,dict):
        effective = project_reference_uses(direction)
        if effective is not direction:
            dropped_sources=set(direction['product_sources'])-set(effective['product_sources'])
            direction=effective
            draft={**draft,'image_direction':direction}
    from .measurement_sources import measurement_source
    assessment=draft.get('evidence_assessment')
    read=assessment.get('read_text') if isinstance(assessment,dict) else None
    originals=direction.get('product_sources') if isinstance(direction,dict) else None
    if isinstance(read,dict) and 'printed_weight' in read and (
            family!='size' or not isinstance(originals,list) or not originals or not printed_weight_read(assessment,measurement_source(direction,sources))):
        assessment={**assessment}
        if assessment.get('status')=='supported':
            assessment.pop('read_text')
        else:assessment['read_text']={k:v for k,v in read.items() if k!='printed_weight'}
        draft={**draft,'evidence_assessment':assessment}
    presentation = direction.get('presentation') if isinstance(direction, dict) else None
    if isinstance(presentation,dict) and 'matched_joints' in presentation:
        pairs=presentation['matched_joints']
        valid=[]
        for p in pairs if family=='func' and isinstance(pairs,list) and isinstance(originals,list) else ():
            if not (isinstance(p,dict) and p.get('source_id') in originals and valid_source_box(p.get('box'))
                    and isinstance(p.get('action'),str) and 0<len(p['action'].strip())<=160):
                continue
            joint={key:p[key] for key in ('source_id','box','action')}
            mark=p.get('mark')
            if isinstance(mark,str) and re.fullmatch(r'[\w-]{1,12}',mark.strip()):
                joint['mark']=mark.strip()
            valid.append(joint)
        if not valid or valid!=pairs:
            presentation={k:v for k,v in presentation.items() if k!='matched_joints'}
            if valid:presentation['matched_joints']=valid
            direction={**direction,'presentation':presentation}
            draft={**draft,'image_direction':direction}
    if isinstance(presentation,dict) and 'detail_panel' in presentation:
        detail=presentation['detail_panel']
        if (not isinstance(detail,dict) or (family!='func' and not (family in {'main','scene'} and detail.get('use')=='selected_product')) or set(detail)-{'use'}!={'source_id','box'}
                or detail['source_id'] not in (originals or ()) or not valid_source_box(detail['box'])
                or detail['box']==[0,0,1000,1000]):
            presentation = {k:v for k,v in presentation.items() if k!='detail_panel'}
            direction = {**direction,'presentation':presentation}
            draft = {**draft,'image_direction':direction}
    if isinstance(presentation,dict) and 'measurement_panel_content' in presentation and (
            family != 'size' or presentation['measurement_panel_content'] not in ('complete_product','measurement_only')):
        presentation = {k:v for k,v in presentation.items() if k != 'measurement_panel_content'}
        direction = {**direction,'presentation':presentation}
        draft = {**draft,'image_direction':direction}
    if isinstance(presentation, dict) and direction.get('environment_mode') in {'designed_environment','graphic_canvas','source_setting'}:
        components = presentation.get('components')
        if components and isinstance(components, list) and all(isinstance(c, str) for c in components):
            policy = _category_palette_policy(category_id)
            known = authorized_staging_targets(policy)
            allowed = authorized_staging_targets(policy, role=family, environment_mode=direction['environment_mode'])
            retained = [c for c in components if c not in known or c in allowed]
            if retained != components:
                draft = {**draft, 'image_direction': {**direction, 'presentation': {**presentation, 'components': retained}}}
    if family not in {'func', 'size'}:
        return draft
    copy = draft.get('display_copy')
    if (not isinstance(copy, dict) or set(copy) != {'title','labels'} or not isinstance(copy['labels'], list)
            or any(not isinstance(label,dict) for label in copy['labels'])):
        return draft
    if family != 'func' and copy['title'] is None and not copy['labels']:
        return draft
    if authority is None and (family == 'size' or isinstance(direction,dict) and direction.get('measurement_ids')):
        try:
            authority = measurement_authority(draft['role'], draft['image_direction'], sources, product_claims)
        except (ValueError, KeyError, TypeError):
            return draft
    selected = {key: row for row in (authority or {}).get('measurement_groups', [])
                for key in row.get('equivalent_source_ids', [row['id']])}
    cited_measurements = {f"measurement:{s['source_id']}:{i}": selected.get(f"{s['source_id']}:{m['source_occurrence']}")
                         for s in sources for i, m in enumerate(s.get('measurements', []))}
    annotations = (authority or {}).get('source_annotations') or {}
    diagram_id = annotations.get('source_id') if annotations.get('measurement_panel') == [0,0,1000,1000] else None
    assessment=draft.get('evidence_assessment')
    read_region=assessment.get('read_text') if isinstance(assessment,dict) and assessment.get('status')=='supported' else None
    load_readings=[]
    for source in sources:
        if source['source_id'] == diagram_id:
            for i, mark in enumerate(source['measurements']):
                key = f'measurement:{diagram_id}:{i}'
                if cited_measurements[key] is None:
                    cited_measurements[key] = {'id':key,'measured_part':mark['source_label'],
                        'canonical_value':mark['canonical_pair'],'render_text':mark['text']}
    available = _available_claims(sources,product_claims)
    source_for_id = {c['evidence_id']:(s['source_id'],i,c.get('label_box'))
                     for s in sources for i,c in enumerate(s.get('claims',()))}
    claim_types={c['evidence_id']:c.get('type') for s in sources for c in s.get('claims',[])}
    claim_types.update({r['evidence_id']:'excluded_endorsement' for r in product_claims
                        if _SOCIAL_PROOF.search(str(r.get('text',''))) and r.get('type')!='brand_endorsement'})
    def permitted(binding):
        if not isinstance(binding,dict) or not isinstance(binding.get('text'),str) or not isinstance(binding.get('evidence_ids'),list):return True
        if re.search(r'(?<![a-z])(?:lbs?|pounds?|kg|kilograms?|oz)\b',binding['text'],re.I):
            try:
                weights=[m for m in extract_measurements(binding['text']) if m['kind']=='weight_g']
            except ValueError:
                return False
            if weights and all(m['canonical_value']=='0' for m in weights):
                return False
        kinds={claim_types.get(k) for k in binding['evidence_ids'] if isinstance(k,str)}
        return not kinds.intersection({'excluded_endorsement','excluded_comparison'}) and (not _SOCIAL_PROOF.search(binding['text']) or 'brand_endorsement' in kinds)
    def project(row):
        if (not isinstance(row, dict) or set(row) != {'text','target','evidence_ids'} or row['target'] is not None
                or not isinstance(row['text'], str) or not isinstance(row['evidence_ids'], list)):
            return row
        ids = row['evidence_ids']
        if not all(isinstance(k,str) and (k in cited_measurements or k in available) for k in ids):
            return row
        occurrences = [cited_measurements[k] for k in ids if k in cited_measurements]
        text = normalize_text(row['text'])
        # A measurement establishes a span. It does not establish that the part
        # extends along that span. Keep an evidenced shorter heading on the diagram.
        heading = re.fullmatch(r'(adjustable(?: [\w-]+){0,4}) (width|height|depth|length|diameter)', text, re.I)
        if family == 'size' and heading:
            label, axis = heading.groups()
            label, axis = label.casefold(), axis.casefold()
            subject = label.removeprefix('adjustable').strip()
            statements = [str(available[k]).casefold() for k in ids if k in available]
            statements.extend(str(group['measured_part']).casefold() for group in occurrences if group)
            clauses = [part for phrase in statements for part in re.split(r'[.;!?\n]|\b(?:whereas|but|while)\b', phrase)]
            if subject:
                clauses = [part for part in clauses if re.search(r'\b'+re.escape(subject)+r'\b',part)]
            explicit = (r'\b(?:'+re.escape(label)+' '+axis+'|adjustable(?: in)? '+axis+'|'+axis+
                        r'[- ]adjustable|'+axis+r' (?:can be adjusted|is adjustable|adjusts|extends)|'
                        r'adjust(?:s|ing|ed)? (?:to fit )?(?:(?:the|its) )?'+axis+r')\b')
            fixed = r'\b(?:fixed '+axis+'|'+axis+r' (?:is (?:fixed|not adjustable)|cannot be adjusted))\b'
            if not any(re.search(explicit, part) and not re.search(fixed, part) for part in clauses):
                return {**row,'text':heading[1]} if subject and any(label in part for part in clauses) else None
        numbers = extract_measurements(text)
        if not occurrences or not all(occurrences):
            # A planner may read a load inside an icon which OCR only named. Carry its
            # location and reading to the photo edit without making it an independent claim.
            if (family=='size' and diagram_id and isinstance(read_region,dict) and read_region.get('source_id')==diagram_id
                    and len(numbers)==1 and numbers[0]['kind']=='weight_g'):
                from .final_source_intents import _CAPACITY_HEADING
                source=next(s for s in sources if s['source_id']==diagram_id)
                local_claims={c['evidence_id']:c.get('text','') for c in source.get('claims',[])}
                box=read_region.get('box')
                if (isinstance(box,list) and len(box)==4 and all(type(v) is int for v in box)
                        and 0<=box[0]<box[2]<=1000 and 0<=box[1]<box[3]<=1000
                        and set(ids)<=local_claims.keys() and any(_CAPACITY_HEADING.fullmatch(local_claims[k].strip()) for k in ids)):
                    load_readings.append(numbers[0]['raw_text'])
            return None if family == 'size' and numbers else row
        allowed = {g['canonical_value'] for g in occurrences}
        for group in occurrences:
            if group.get('equivalent_source_ids'):
                allowed.update(v['canonical_pair'] for v in extract_measurements(group['measured_part']))
            allowed.update(v['canonical_pair'] for v in extract_measurements(group['render_text']))
        if not numbers:
            return row
        if any(n['canonical_pair'] not in allowed for n in numbers):
            return None if family == 'size' else row
        part = text
        for number in numbers:part = part.replace(number['raw_text'], '', 1)
        part = part.strip(' -:()/|,')
        if not part or re.fullmatch(r'[\sx×,/()|]+',part,re.I):
            return None
        axes = {'height','width','length','depth','diameter'}
        if len({g['id'] for g in occurrences}) != 1:
            # One printed range has separate evidence IDs for its two endpoints.
            labels = {(g.get('source_id'), g['measured_part']) for g in occurrences}
            source_label = occurrences[0]['measured_part']
            if (len(labels) == 1 and occurrences[0].get('source_id') and 'range' in measurement_qualifiers(text)
                    and measurement_values_match(source_label, text)
                    and (_owner(source_label) == 'product' or (_owner(part), _axis(part)) == (_owner(source_label), _axis(source_label)))):
                return None
            # A generic heading over a tuple adds no claim about the spans.
            return None if re.fullmatch(r'(?:(?:overall|product|item|assembled)\s+)?(?:size|dimensions?|measurements?)', part, re.I) else row
        source_part = occurrences[0]['measured_part'].lower()
        if axes.intersection(source_part.split()) and axes.intersection(part.lower().split())-set(source_part.split()):
            return row
        # A caption can drop the duplicate numeric span. Keep a part name only
        # when the original label or an additional current claim actually names it.
        supporting = [source_part, *(available[k].lower() for k in ids if k in available)]
        if any(part.lower() in s for s in supporting):
            return {**row, 'text':part}
        if all(number['kind']=='weight_g' for number in numbers):
            printed=source_part
            for number in extract_measurements(source_part):
                printed=printed.replace(number['raw_text'], '', 1)
            printed=printed.strip(' -:()/|,')
            if printed and re.search(r'\b(capacity|load|limit)\b',printed,re.I):
                return {**row,'text':printed}
        return None

    anchor=next((s for s in sources if s['source_id']==draft.get('source_id') or
                 not draft.get('source_id') and originals and s['source_id']==originals[0]),{})
    from .image_reference_context import edit_regions, source_attachment, AttachmentRegionMissing
    regions = reference_regions if family == 'func' else []
    if regions is None:
        regions = edit_regions(draft) if family == 'func' and originals and isinstance(presentation,dict) else []
        # Evidence belonging to one printed row or marked option set travels
        # together, independently of any separate product close-up.
        scales,options={},{}
        for item in copy['labels'] if regions else ():
            target=item.get('target')
            ids=item.get('evidence_ids')
            if (not isinstance(target,dict) or not valid_source_box(target.get('box')) or not isinstance(ids,list)
                    or not isinstance(item.get('text'),str) or not permitted(item)):
                continue
            sid=target.get('source_id')
            panels=[r['detail_panel'] for r in regions if r['source_id']==sid and r.get('detail_panel')]
            if not panels or any(not isinstance(k,str) or k not in available for k in ids):continue
            own=[k for k in ids if source_for_id.get(k,('',))[0]==sid and claim_types.get(k) in {'source_visible','demonstration_label'}]
            if target.get('mark') in ('check','cross') and own:
                options.setdefault(sid,[]).append((target['mark'],target['box']))
                continue
            fixed=presentation.get('detail_panel') or {}
            if (isinstance(fixed,dict) and fixed.get('use')=='selected_product' and fixed.get('source_id')==sid
                    or any(_common_region(target['box'],p,locator=True) for p in panels)):continue
            for k in own:
                label=source_for_id[k][2]
                value=available.get(k,'').strip()
                if (valid_source_box(label)
                        and re.fullmatch(r'\d+(?:\.\d+)?\s*[^\W\d_]*[%°]?',value) and not extract_measurements(value)
                        and re.search(r'(?<!\w)'+re.escape(value)+r'(?!\w)',item['text'])):
                    scales.setdefault(sid,{})[k]=(label,target['box'])
        views=[]
        for sid,items in options.items():
            if {mark for mark,_ in items}=={'check','cross'}:
                views.append((sid,[box for _,box in items],'Printed options and their check or cross only; not product appearance'))
        for sid,marks in scales.items():
            if len(marks)<2:continue
            labels,targets=zip(*marks.values())
            # Every label must align with its own mark on a common row or column.
            if not any(all(max(b[j] for b in row)<min(b[j+2] for b in row) for row in (labels,targets))
                       and all(a[i]<b[i+2] and b[i]<a[i+2] for a,b in marks.values())
                       and max(a[i] for a in labels)>=min(a[i+2] for a in labels) for i,j in ((0,1),(1,0))):continue
            views.append((sid,labels+targets,'Printed control scale with its settings in physical order'))
        for sid,boxes,subject in views:
            if len(direction.get('reference_uses',[]))>=32:break
            box=[f(b[i] for b in boxes) for i,f in enumerate((min,min,max,max))]
            if any(r['source_id']==sid and r.get('detail_panel') and
                   _common_region(box,r['detail_panel'],coverage=1,locator=True) for r in regions):continue
            use=dict(source_id=sid,use='state_independent',subject=subject,box=box)
            direction={**direction,'reference_uses':[*direction.get('reference_uses',[]),use]}
            draft={**draft,'image_direction':direction}
            regions=edit_regions(draft)
    located_spans=[]
    def selected_copy(row):
        if row is None or not permitted(row):
            return None
        target=row.get('target') if isinstance(row,dict) else None
        if isinstance(target,dict) and isinstance(target.get('source_id'),str) and target['source_id'] in dropped_sources:
            return None
        # An already selected measurement is rendered by the span, including in
        # mixed feature/measurement photos. Never count a citation as a second label.
        if family=='func' and selected and isinstance(row,dict) and isinstance(row.get('text'),str) and (target is None or isinstance(target,dict)):
            ids=row.get('evidence_ids')
            marks=[cited_measurements[k] for k in ids if isinstance(k,str) and k in cited_measurements] if isinstance(ids,list) else []
            if (marks and all(isinstance(k,str) and k in available for k in ids)
                    and all(g and g.get('source_id')==(target or anchor).get('source_id') for g in marks)):
                literal=row['text']
                for value in extract_measurements(row['text']):
                    literal=literal.replace(value['raw_text'],'',1)
                if (not literal.strip(' /·|') and measurement_values_match(' / '.join(g['render_text'] for g in marks),row['text'])):
                    return None
        if regions and isinstance(target,dict) and valid_source_box(target.get('box')):
            try:source_attachment(target.get('source_id'),regions,box=target['box'],subject_locator=True)
            except AttachmentRegionMissing:
                # A locator describes a photographed surface, not the printed
                # wording. Bind the visible portion only on a unique same-source view.
                matches=[]
                for ref in regions:
                    panel=ref.get('detail_panel')
                    if ref['source_id']!=target['source_id'] or not panel:continue
                    # A tighter view can cover the whole useful surface while
                    # excluding its margin. Do not loosen the cut across an edge.
                    box=target['box']
                    inside=box[0]<=panel[0] and box[1]<=panel[1] and panel[2]<=box[2] and panel[3]<=box[3]
                    overlap=_common_region(box,panel) if inside else _common_region(box,panel,coverage=0.9,locator=True)
                    if overlap:matches.append(overlap)
                if len(matches)!=1:return None
                row={**row,'target':{**target,'box':matches[0]}}
        if family == 'size':
            if _printed_size_caption(row,anchor,product_claims) or _printed_capacity(row,product_claims):
                return row
            # Position-bound spans are already rendered by the measurement contract.
            if isinstance(target,dict) and target.get('source_id') and target['source_id']==anchor.get('source_id') and isinstance(row.get('text'),str):
                numbers = extract_measurements(row.get('text',''))
                box=target.get('box')
                # A selected source inscription can be one scoped limit or a tuple of axes.
                # A caption can refine its locator, but is not another printable measurement.
                label = normalize_text(row.get('text','')).casefold()
                ids = row.get('evidence_ids')
                cited = isinstance(ids,list) and any(
                    source_for_id.get(k,())[:1]==(target['source_id'],) and claim_types.get(k)=='source_visible'
                    and normalize_text(available.get(k,'')).casefold()==label for k in ids if isinstance(k,str))
                if numbers and cited and valid_copy_target(target) and (len(numbers)>1 or
                        normalize_text(numbers[0]['raw_text']).casefold()!=label):
                    groups = {g['id']:g for g in selected.values() if g.get('source_id')==target['source_id']
                              and normalize_text(g['measured_part']).casefold()==label}
                    values = {g['canonical_value'] for g in groups.values()}
                    if all(n['canonical_pair'] in values for n in numbers):
                        panel=annotations.get('measurement_panel') or [0,0,1000,1000]
                        area=next(iter(groups.values())).get('source_box') if len(groups)==1 else None
                        if (len(numbers)==1 and numbers[0]['kind']=='weight_g' and area and valid_source_box(box)
                                and isinstance(target.get('subject'),str) and len(target['subject'])<=120
                                and max(area[0],panel[0])<=box[0]<box[2]<=min(area[2],panel[2])
                                and max(area[1],panel[1])<=box[1]<box[3]<=min(area[3],panel[3])):
                            located_spans.append({'text':numbers[0]['raw_text'],'part':target['subject'],'box':box})
                        return None
                if (len(numbers)==1 and numbers[0]['kind']=='length_mm' and numbers[0]['raw_text']==row['text'].strip()
                        and box and valid_copy_target(target) and isinstance(target.get('subject'),str) and len(target['subject'])<=120
                        and not measurement_qualifiers(row['text']) and isinstance(presentation,dict)
                        and isinstance(row.get('evidence_ids'),list) and row['evidence_ids']
                        and all(isinstance(k,str) for k in row['evidence_ids'])):
                    # The planner located a diagram inscription more precisely than the OCR block.
                    # Keep the location with the physical span and remove the redundant copy.
                    typed={g['id'] for k in row['evidence_ids'] if (g:=cited_measurements.get(k))}
                    same_source=all(k in available and source_for_id.get(k,('',))[0]==target['source_id']
                                    and measurement_values_match(available[k],row['text']) for k in row['evidence_ids'])
                    matches={g['id'] for g in selected.values() if g.get('source_id')==target['source_id']
                             and (g['id'] in typed or same_source)
                             and measurement_values_match(g['render_text'],row['text']) and (b:=g.get('source_box'))
                             and b[0]<box[2] and box[0]<b[2] and b[1]<box[3] and box[1]<b[3]}
                    if len(matches)==1:
                        located_spans.append({'text':row['text'],'part':target['subject'],'box':box})
                        return None
                if (not box and valid_copy_target(target) and len(numbers)==1 and
                        normalize_text(numbers[0]['raw_text'])==normalize_text(row['text']) and
                        isinstance(row.get('evidence_ids'),list) and row['evidence_ids'] and
                        all(isinstance(k,str) and source_for_id.get(k,('',))[0]==target['source_id']
                            and measurement_values_match(available.get(k,''),row['text']) for k in row['evidence_ids']) and
                        any(g.get('source_id')==target['source_id'] and measurement_values_match(g['render_text'],row['text'])
                            for g in selected.values())):
                    return None
                caption=row['text'].lower()
                for number in numbers:caption=caption.replace(number['raw_text'].lower(),' ',1)
                words = set(re.findall(r'[a-z]+', caption))
                words = {{'thick':'thickness','tall':'height','wide':'width','deep':'depth','long':'length'}.get(w,w) for w in words}
                matched={group['id'] for group in selected.values()
                         if group.get('evidence_type') in {'printed_on_original','ocr_text_label'} and group.get('source_id')==target['source_id']
                         and numbers and measurement_values_match(group['render_text'],row['text'])
                         and words and words <= set(re.findall(r'[a-z]+',group['measured_part'].lower()))
                         and (not target.get('box') or target['box']==group.get('source_box'))}
                if len(matched)==1:return None
            row = project(row)
            if (isinstance(row,dict) and isinstance(row.get('evidence_ids'),list) and row['evidence_ids']
                    and extract_measurements(row.get('text',''))):
                # Only the dimension projection owns spans. Do not let an unrelated
                # cited phrase erase a conflicting part or axis before validation.
                return None if all(isinstance(k,str) and k in cited_measurements for k in row['evidence_ids']) else row
        grounded=_ground_caption(row,available,source_for_id) if row is not None else None
        if family!='func' or not originals or not isinstance(row,dict) or grounded==row:
            return grounded
        # A matching caption on the selected original can support wording missing
        # from the cited catalog sentence. Never borrow it from a neighbouring panel.
        owner=target.get('source_id') if isinstance(target,dict) else originals[0]
        # A standalone control name remains selectable when an appended list
        # of settings has no support. It must be an entire cited inscription.
        text=row['text'].strip()
        name,sep,settings=text.partition('·')
        suffix=bool(sep and re.fullmatch(r'[\s\d%./|·]+',settings) and '%' in settings)
        for key,(source_id,_,box) in source_for_id.items():
            if (owner not in originals or source_id!=owner or claim_types.get(key) not in {'source_visible','demonstration_label'}
                    or key not in available):continue
            inscription=available[key].strip().casefold()
            part=bool(suffix and not grounded and key in row['evidence_ids'] and inscription==name.strip().casefold())
            if not part and inscription!=text.casefold():continue
            views = [r for r in regions if r['source_id'] == owner]
            if views and all(r.get('detail_panel') for r in views):
                if not valid_source_box(box):
                    continue
                try:source_attachment(owner, views, box=box, subject_locator=True)
                except AttachmentRegionMissing:continue
            return {**row,'text':name.strip() if part else text,'evidence_ids':[key]}
        return grounded

    title = selected_copy(copy['title'])
    if (family == 'size' and isinstance(title,dict) and isinstance(title.get('text'),str)
            and isinstance(title.get('evidence_ids'),list) and all(isinstance(k,str) and k in cited_measurements for k in title['evidence_ids'])
            and title.get('evidence_ids') and _axis(title['text']) and annotations and not (authority or {}).get('optional_source_marks')):
        title_owner, title_axis = _owner(title['text']), _axis(title['text'])
        spans = [label.partition(':')[0].split() for label in annotations.get('title_spans', [])]
        spans.extend([_owner(g['measured_part']),g['axis']] for g in selected.values() if g.get('axis'))
        if any(len(span)==2 and span[1] and tuple(span) != (title_owner,title_axis) for span in spans):
            title = None
    labels = []
    seen = {copy_occurrence(title)} if isinstance(title,dict) else set()
    for original in copy['labels']:
        row = selected_copy(original)
        if row is not None and copy_occurrence(row) not in seen:
            labels.append(row)
            seen.add(copy_occurrence(row))
    if located_spans:
        marks=list(presentation['visual_measurements']) if isinstance(presentation.get('visual_measurements'),list) else []
        for mark in located_spans:
            if not any(isinstance(m,dict) and m.get('text')==mark['text'] and m.get('box')==mark['box'] for m in marks) and len(marks)<32:
                marks.append(mark)
        draft={**draft,'image_direction':{**direction,'presentation':{**presentation,'visual_measurements':marks}}}
    if load_readings and len(set(load_readings))==1:
        if 'printed_weight' not in read_region:
            draft={**draft,'evidence_assessment':{**assessment,
                'read_text':{**read_region,'printed_weight':load_readings[0]}}}
    return {**draft,'display_copy':{**copy,'title':title,'labels':labels}} if title!=copy.get('title') or labels!=copy['labels'] else draft


def plan_key(draft: dict, art: dict, sources: list[dict], product_claims=(), design_references=(), *, main_policy='') -> str:
    return content_key(draft, art, sources, product_claims, design_references,main_policy)


def compile_visual_design_kit_response(raw: Any, *, source_manifest: list[dict], output_inventory: list[dict],
        category_id: str = '', main_policy: str = '', product_claims=(), design_references=None) -> dict:
    if not isinstance(raw, dict) or not isinstance(raw.get('image_briefs'), list):
        raise VisualDesignKitCompileError('Planner response needs an image_briefs array')
    art = _compile_art_direction(raw.get('family_art_direction'), category_id=category_id, sources=source_manifest)
    specs = task_specs({}, source_manifest, inventory=output_inventory, include_optional=True)
    roles = {r['role'] for r in specs}; by_role, duplicates = {}, set()
    for row in raw['image_briefs']:
        if not isinstance(row, dict) or not isinstance(row.get('role'), str) or row['role'] not in roles:
            continue
        if row['role'] in by_role:
            duplicates.add(row['role'])
        by_role[row['role']] = row
    briefs = []
    for spec in specs:
        source, role = spec['source'] or {}, spec['role']
        draft = deepcopy(by_role.get(role) or {})
        binding = {'role': role, 'source_id': source.get('source_id', ''),
            'source_sha256': source.get('source_sha256', ''), 'source_intent_revision_id': source.get('input_revision_id', '')}
        try:
            draft = project_edit_brief(draft, source_manifest, product_claims, category_id=category_id)
            if role in duplicates:
                raise VisualDesignKitCompileError('Duplicate output brief')
            if not source:
                raise VisualDesignKitCompileError(spec['reason'], failure_owner='observation')
            if draft.get('source_id') != source['source_id']:
                raise VisualDesignKitCompileError('Output evidence anchor does not match its inventory')
            validate_image_brief_draft(draft, source, art, source_manifest, category_id,
                product_claims=product_claims, design_references=design_references)
            if draft['evidence_assessment']['status'] != 'supported':
                raise VisualDesignKitCompileError('Planner evidence unresolved: ' + draft['evidence_assessment']['reason'])
            brief = {**binding, **{k: draft[k] for k in ('image_direction', 'evidence_assessment', 'retained_object_ids')}, 'status': 'ready'}
            # Preserve the approved representation. Dropping an explicit empty
            # main/scene copy declaration changes the key during kit validation.
            if role.split('_', 1)[0] in {'main', 'scene'} and 'display_copy' in draft:
                brief['display_copy'] = deepcopy(draft['display_copy'])
            family = role.split('_', 1)[0]
            if family in {'func', 'size'}:
                brief['display_copy_contract'] = _compile_display_copy(source_manifest, draft.get('display_copy'), product_claims=product_claims)
            if family == 'size':
                brief['measurement_authority']=('selected_product_statements' if measurement_authority(role,draft['image_direction'],source_manifest,product_claims)['mode']=='product_statement' else 'selected_source_measurements')
        except (ValueError,KeyError,TypeError) as exc:
            brief = {**binding, 'status': 'pending', 'draft': {} if role in duplicates else draft,
                'failure_owner': getattr(exc, 'failure_owner', 'brief'), 'error': str(exc)}
        briefs.append(brief)
    result = {'family_art_direction': art, 'image_briefs': briefs, 'output_inventory': output_inventory}
    validate_compiled_visual_design_kit(result, source_manifest=source_manifest, category_id=category_id,
        main_policy=main_policy, product_claims=product_claims, design_references=design_references)
    return result


def issue(path, message, *, kind='contract', code='invalid_value', actual=None):
    return {'kind':kind,'code':code,'path':path,'message':str(message),'actual':actual}


def product_selection_issues(draft, sources, product_claims=()):
    """Bind retained product instances to the selected original photo and sold quantity."""
    errors=[];direction=draft.get('image_direction') or {};catalog={s['source_id']:s for s in sources}
    ids=direction.get('product_sources') if isinstance(direction,dict) else None
    if not isinstance(ids,list) or not ids or any(not isinstance(k,str) or k not in catalog for k in ids):
        return [issue('/image_direction/product_sources','Select registered source IDs')]
    base=catalog[ids[0]]
    unavailable=[(index,k) for index,k in enumerate(ids) if not has_visible_product_evidence(catalog[k]['observation'])]
    if unavailable:
        alternatives=any(has_visible_product_evidence(s['observation']) for s in sources)
        return [issue('/image_direction/product_sources/'+str(index),'Selected original is unresolved; choose a verified same-child reference',
                      kind='contract' if alternatives else 'source',code='source_not_usable',actual=k) for index,k in unavailable]
    try:
        selected_ids = draft.get('retained_object_ids')
        eligible = {o['object_id'] for o in base['observation'].get('objects', [])
                    if o.get('sale_membership') in {'product', 'included_accessory'}}
        eligible.update(f['object_id'] for f in base['observation'].get('product_features', []))
        if not isinstance(selected_ids, list) or any(not isinstance(i, str) or i not in eligible for i in selected_ids):
            return [issue('/retained_object_ids', 'Select observed product or included accessory IDs from the edit base')]
        presentation=direction.get('presentation') or {}
        if not isinstance(presentation,dict):return [issue('/image_direction/presentation','Presentation must be an object')]
        if presentation.get('scope') not in ('whole_product','detail_only') or not isinstance(presentation.get('state'),str) or not presentation['state'].strip():
            errors.append(issue('/image_direction/presentation','Product presentation needs a scope and product state'))
        family=str(draft.get('role','')).split('_',1)[0]
        if family in {'main','scene','func'}:
            # This applies to deliberately excluded models, never to repeated views of the same item.
            claims = base.get('claims',[])
            series = any(re.search(r'\b(?:collection|assortment|product line|series)\b',str(c.get('text','')),re.I) for c in claims)
            excludes_neighbours = re.search(r'\b(?:exclude|omit|remove|ignore)\b[^.!?]{0,85}\b(?:other|neighboring|adjacent|variants?|models?)\b',str(presentation.get('state','')),re.I)
            captions = [c for c in claims if c.get('type')=='demonstration_label' and valid_source_box(c.get('label_box'))]
            def named_columns(a,b):
                left,right = a['label_box'],b['label_box']
                if left[2]>right[0] or max(left[1],right[1])>=min(left[3],right[3]):return False
                one,two=(re.findall(r'[a-z]+',c['text'].casefold()) for c in (a,b))
                return one!=two and bool(set(zip(one,one[1:])).intersection(zip(two,two[1:])))
            single=sum(v.get('depicts')=='independent_product' for v in presentation.get('visible_instances',[]) if isinstance(v,dict))==1
            separate = excludes_neighbours or single and any(named_columns(a,b) for a in captions for b in captions)
            detail = presentation.get('detail_panel') or {}
            if separate and series and not (isinstance(detail,dict) and detail.get('use')=='selected_product'
                    and detail.get('source_id')==ids[0] and valid_source_box(detail.get('box')) and detail['box']!=[0,0,1000,1000]):
                errors.append(issue('/image_direction/presentation/detail_panel',
                    'Locate the selected product and its action on the edit original with a selected_product box; exclude the other models.'))
        if str(draft.get('role','')).split('_',1)[0]=='main' and presentation.get('scope')!='whole_product':
            errors.append(issue('/image_direction/presentation/scope','Main image requires the whole sold-product scope',kind='semantic'))
        if presentation.get('scope')=='whole_product':
            primary={o['object_id'] for o in base['observation'].get('objects',[]) if o['sale_membership']=='product'}
            selected=set(selected_ids) & primary
            if str(draft.get('role','')).split('_',1)[0] in {'main','scene'} and not selected:
                errors.append(issue('/retained_object_ids','Whole-product main/scene needs retained product instances'))
            if str(draft.get('role','')).split('_',1)[0] in {'main','scene'} and selected:
                kinds={str(o['kind']).strip().casefold() for o in base['observation']['objects'] if o['object_id'] in selected}
                ambiguous=[o['object_id'] for o in base['observation']['objects'] if o['visibility']=='visible'
                           and o['sale_membership']=='unknown' and str(o['kind']).strip().casefold() in kinds]
                if ambiguous:
                    errors.append(issue('/image_direction/product_sources', 'Unresolved additional primary instances ' + ', '.join(ambiguous)
                        + '; clarify their source membership or explicitly choose an unambiguous edit base. Unknown is not permission to retain or delete them.'))
            quantity=next((json.loads(r['text']) for r in product_claims if r.get('field_path')=='product.fact_resolutions.sold_unit_count'),{})
            count=sum(o['sale_membership']=='product' for o in selected_objects(draft,base))
            family = str(draft.get('role','')).split('_',1)[0]
            if family in {'main','scene'} and quantity.get('status')=='confirmed' and count>quantity['value']:
                errors.append({**issue('/retained_object_ids','Selected independent product instances exceed confirmed sold quantity; locate only the units retained in the output',kind='semantic'),
                               'related_paths':['/image_direction/presentation/visible_instances','/image_direction/product_sources']})
            elif family=='main' and quantity.get('status')=='confirmed' and count!=quantity['value']:
                errors.append({**issue('/retained_object_ids','Locate the confirmed sold units on the edit base or choose a complete same-child original',kind='semantic'),
                               'related_paths':['/image_direction/presentation/visible_instances','/image_direction/product_sources']})
    except (ValueError,KeyError,TypeError) as exc:
        errors.append(issue('/retained_object_ids',exc))
    return errors


def collect_brief_issues(draft, source, art, sources, category_id='', *, product_claims=(),design_references=None):
    if not isinstance(draft,dict):return [issue('/','Brief must be an object')]
    if draft.get('_wire_error'):return [issue('/',draft['_wire_error'],code='program_owned_fields')]
    draft=project_edit_brief(draft,sources,product_claims,category_id=category_id)
    errors=schema_issues(draft,brief_schema(draft.get('role',''),sources,art,product_claims,design_references,bound=True,anchor=source.get('source_id','')),role=draft.get('role',''))
    if not isinstance(draft.get('image_direction'),dict):return errors
    direction=draft['image_direction'];family=str(draft.get('role','')).split('_',1)[0]
    if family=='func' and isinstance(direction.get('product_sources'),list):
        from .image_reference_context import require_assigned_edit_original
        try:require_assigned_edit_original(draft,source,sources=sources)
        except ValueError as exc:
            errors.append({**issue('/image_direction/product_sources',exc),
                           'related_paths':['/image_direction/reference_uses','/retained_object_ids']})
    assessment=draft.get('evidence_assessment')
    if isinstance(assessment,dict) and assessment.get('status')=='unresolved':
        errors.append({**issue('/evidence_assessment',assessment.get('reason','Identify the specific disputed component or fact'),kind='semantic',code='evidence_question'),
                       'related_paths':['/display_copy','/image_direction','/retained_object_ids']})
    presentation=direction.get('presentation')
    selected_components=presentation.get('components', []) if isinstance(presentation,dict) else []
    if isinstance(selected_components,list) and selected_components and all(isinstance(c,str) for c in selected_components):
        policy=_category_palette_policy(category_id)
        permitted=authorized_staging_targets(policy, sources, role=family, environment_mode=direction.get('environment_mode', ''))
        for target in selected_components:
            if target in permitted:continue
            errors.append({**issue('/image_direction/presentation/components',
                'Select only registered non-product staging targets from allowed_values.',actual=target),
                'allowed_values':sorted(permitted)})
    errors.extend(product_selection_issues(draft,sources,product_claims))
    authority={}
    try:authority=measurement_authority(draft['role'],direction,sources,product_claims)
    except (ValueError,TypeError,KeyError) as exc:
        path = '/image_direction/presentation/measurement_panel' if str(exc).startswith('measurement_panel') else '/image_direction/measurement_ids'
        errors.append(issue(path,exc))
    try:_validate_reference_approval(direction,family,design_references or [])
    except (ValueError,TypeError,KeyError) as exc:errors.append(issue('/image_direction/design_transfer',exc))
    if family in {'func','size'}:
        copy = draft.get('display_copy')
        anchor=next((s for s in sources if s['source_id']==next(iter(direction.get('product_sources') or []),None)),{})
        entries,copy_errors=_copy_bindings(copy,_available_claims(sources,product_claims))
        errors.extend(issue('/display_copy',message) for message in copy_errors)
        for location,bound in entries:
            if ((family=='size' or any(k.startswith('measurement:') for k in bound['evidence_ids'])) and extract_measurements(bound['text'])
                    and not (_printed_size_caption(bound,anchor,product_claims) or _printed_capacity(bound,product_claims))):
                errors.append(issue('/display_copy',f'{location}: Numeric dimensions must match the selected measurement evidence'))
            if bound['target'] and bound['target']['source_id'] not in (direction.get('product_sources') or []):
                errors.append(issue('/display_copy','Copy target needs its selected product photograph'))
            if family=='func' and bound['target'] and 'feature_id' in bound['target'] and bound['target']['source_id']==next(iter(direction.get('product_sources') or []),None):
                base=next((s for s in sources if s['source_id']==bound['target']['source_id']),{})
                feature=next((f for f in base.get('observation',{}).get('product_features',[]) if f['feature_id']==bound['target']['feature_id']),None)
                targets=draft.get('retained_object_ids',[])
                if feature and isinstance(targets,list) and feature['object_id'] not in targets:
                    message='Physical copy target '+feature['feature_id']+' belongs to unselected owner '+feature['object_id']+'; correct the copy target or the retained instance in the same plan'
                    errors.append({**issue('/display_copy',message,actual={'source_id':base['source_id'],'feature_id':feature['feature_id'],'owner':feature['object_id']}),
                        'related_paths':['/retained_object_ids']})
    if isinstance(direction.get('presentation'),dict):
        presentation=direction['presentation'];base=next((s for s in sources if s['source_id']==next(iter(direction.get('product_sources') or []),None)),None)
        targets=draft.get('retained_object_ids')
        if family in {'main','scene','func'} and base and isinstance(targets,list) and all(isinstance(t,str) for t in targets):
            try:count=sum(o['sale_membership']=='product' for o in selected_objects(draft,base))
            except (KeyError,TypeError,ValueError):count=0
            product_title=next((r['text'] for r in product_claims if r.get('field_path')=='product.title'),'') if family=='func' else ''
            counts=display_quantity_issues(direction,count,category_id,product_title=product_title)
            errors.extend(issue('/image_direction/'+path,message) for path,message in counts.items())
            if family=='func' and counts:
                errors.append(issue('/retained_object_ids','Retained instances and the explicit display count must agree; a repeated view is not another sold unit'))
        if presentation.get('scope')=='whole_product' and base and base['observation']['product_extent'] not in {'whole_view','unassessed'}:
            errors.append({**issue('/image_direction/product_sources','Whole-product output needs a complete edit base; a source-supported detail goal may instead use detail_only scope',code='view_extent_mismatch'),
                'related_paths':['/image_direction/presentation/scope','/image_direction/presentation/state','/image_direction/visual_goal'] if family!='main' else []})
        if family=='main' and presentation.get('scope')!='whole_product':errors.append(issue('/image_direction/presentation/scope','Main must depict the complete sold product'))
    texts=[('/image_direction/visual_goal',direction.get('visual_goal'),None)]
    if isinstance(direction.get('presentation'),dict):texts.append(('/image_direction/presentation/state',direction['presentation'].get('state'),600))
    transfers=direction.get('design_transfer')
    if isinstance(transfers,list) and all(isinstance(r,dict) and isinstance(r.get('reference_id'),str) for r in transfers):
        if len({r['reference_id'] for r in transfers})!=len(transfers):errors.append(issue('/image_direction/design_transfer','Design transfer needs unique approved identities'))
        texts.extend((f'/image_direction/design_transfer/{i}/{k}',r.get(k),350) for i,r in enumerate(transfers) for k in ('inherit','adapt'))
    for path,text,maximum in texts:
        if isinstance(text,str):
            try:_required_text(text,path,maximum)
            except ValueError as exc:errors.append(issue(path,exc))
            if path.endswith('/state') and re.search(r'#[0-9a-fA-F]{6}',text):
                errors.append(issue(path,'Product state describes the source. Place styling colors in the shot goal.'))
    return list({(e['kind'],e['path'],e['message']):e for e in errors}.values())


def validate_image_brief_draft(draft: dict, source: dict, art: dict, sources: list[dict], category_id: str = '', *,
        product_claims=(), design_references=None, include_copy=True) -> None:
    errors=collect_brief_issues(draft,source,art,sources,category_id,product_claims=product_claims,
        design_references=design_references)
    if not include_copy:errors=[e for e in errors if not e['path'].startswith('/display_copy')]
    if errors:
        exception=VisualDesignKitCompileError('; '.join(e['path']+': '+e['message'] for e in errors),
            failure_owner='observation' if any(e['kind']=='source' for e in errors) else 'brief')
        exception.issues=errors
        raise exception


def validate_compiled_visual_design_kit(data: Any, *, source_manifest: list[dict], category_id: str = '',
        main_policy: str = '', product_claims=(), design_references=None) -> None:
    if not isinstance(data, dict) or set(data) != {'family_art_direction', 'image_briefs', 'output_inventory'}:
        raise VisualDesignKitCompileError('Visual plan fields do not match the current contract')
    art = _compile_art_direction(data['family_art_direction'], category_id=category_id, sources=source_manifest)
    if art != data['family_art_direction']:
        raise VisualDesignKitCompileError('Art direction is not canonical')
    expected = {r['role']: r['source'] or {} for r in task_specs({}, source_manifest, inventory=data['output_inventory'], include_optional=True)}
    if not isinstance(data['image_briefs'], list) or len(data['image_briefs']) != len(expected):
        raise VisualDesignKitCompileError('Plan must retain every output slot')
    seen = set()
    for row in data['image_briefs']:
        if not isinstance(row, dict) or row.get('role') not in expected or row['role'] in seen:
            raise VisualDesignKitCompileError('Missing, unknown or duplicate role')
        seen.add(row['role']); source = expected[row['role']]
        if any(row.get(k) != source.get(k, '') for k in ('source_id', 'source_sha256')) or row.get('source_intent_revision_id') != source.get('input_revision_id', ''):
            raise VisualDesignKitCompileError('Source binding changed')
        if row.get('status') == 'pending':
            if (set(row) != BINDING_FIELDS | {'status', 'error', 'draft', 'failure_owner'} or not row.get('error')
                    or not isinstance(row.get('draft'), dict) or row['failure_owner'] not in {'brief', 'observation', 'tool'}):
                raise VisualDesignKitCompileError('Malformed pending plan')
            continue
        required = BINDING_FIELDS | {'status', 'image_direction', 'retained_object_ids', 'evidence_assessment'}
        family = row['role'].split('_', 1)[0]
        if family in {'main', 'scene'} and 'display_copy' in row:
            required.add('display_copy')
        if family in {'func', 'size'}:
            required.add('display_copy_contract')
        if family == 'size':
            required.add('measurement_authority')
        if row.get('status') != 'ready' or set(row) != required:
            raise VisualDesignKitCompileError('Ready plan fields changed')
        draft = brief_draft(row)
        validate_image_brief_draft(draft, source, art, source_manifest, category_id,
            product_claims=product_claims, design_references=design_references)
        if row['evidence_assessment']['status'] != 'supported':
            raise VisualDesignKitCompileError('Unresolved evidence cannot become ready')
        if family in {'func', 'size'} and _compile_display_copy(source_manifest, draft['display_copy'], product_claims=product_claims) != row['display_copy_contract']:
            raise VisualDesignKitCompileError('Display copy binding changed')
        expected_measurement=('selected_product_statements' if family=='size' and measurement_authority(row['role'],row['image_direction'],source_manifest,product_claims)['mode']=='product_statement' else 'selected_source_measurements')
        if family == 'size' and row['measurement_authority'] != expected_measurement:
            raise VisualDesignKitCompileError('Measurement authority changed')


def _category_palette_policy(category_id: str) -> dict:
    if not category_id:
        return {'replaceable_staging': []}
    from .plugin import load_plugin
    return compiled_image_policy(load_plugin(category_id))


def _compile_art_direction(value: Any, *, category_id='', sources=(), recorded_policy=None) -> dict:
    if duplicate_issues(value):raise VisualDesignKitCompileError('Shared design contains ambiguous repeated fields')
    if isinstance(value,dict) and ('staging_palette' in value or 'palette_direction' in value):
        def palette_parts(raw):
            if not isinstance(raw,dict):raise VisualDesignKitCompileError('Palette must be an object')
            nested={}
            for group,parts in raw.items():
                if isinstance(group,str) and group.count('.')==1:
                    group,part=group.split('.')
                    parts={part:parts}
                if not isinstance(parts,dict) or not parts:
                    raise VisualDesignKitCompileError('Malformed palette component IDs')
                slots=nested.setdefault(group,{})
                for part,swatch in parts.items():
                    if part in slots and str(slots[part]).casefold()!=str(swatch).casefold():
                        raise VisualDesignKitCompileError('Conflicting palette swatches for one staging target')
                    slots.setdefault(part,swatch)
            return nested
        palettes=[palette_parts(value[k]) for k in ('palette_direction','staging_palette') if k in value]
        if len(palettes)==2 and {(g,p,str(c).casefold()) for g,parts in palettes[0].items() for p,c in parts.items()}!={
                (g,p,str(c).casefold()) for g,parts in palettes[1].items() for p,c in parts.items()}:
            raise VisualDesignKitCompileError('Shared palette declarations disagree')
        value={**value,'palette_direction':palettes[0]}
        value.pop('staging_palette',None)
    if not isinstance(value, dict) or value.keys() - ART_FIELDS or not {'audience_and_market','palette_direction'} <= value.keys():
        raise VisualDesignKitCompileError('family_art_direction needs current child design fields')
    result = {'audience_and_market': _required_text(value['audience_and_market'], 'audience_and_market', 2200)}
    for field, schema in DESIGN_FIELD_SCHEMAS.items():
        settings = value.get(field, {})
        if not isinstance(settings, dict):
            raise VisualDesignKitCompileError(f'{field} must be an object')
        allowed = set(schema)
        if field == 'graphic_direction':
            allowed.update({'backing_color','backed_symbol_color'})
        if settings.keys() - allowed:
            raise VisualDesignKitCompileError(f'Unknown design settings in {field}')
        result[field] = {key: _required_text(item, f'{field}.{key}', 2200) for key,item in settings.items()}
    # The role supplies the scene light. Preserve the photographed exposure when no override was requested.
    photo, graphic = result['photography_direction'], result['graphic_direction']
    photo.setdefault('lighting','role')
    photo.setdefault('exposure','source')
    if photo['lighting'] not in {'role','source','soft_daylight','diffuse_studio'} or photo['exposure'] not in {'source','balanced'}:
        raise VisualDesignKitCompileError('Photography supports lighting/exposure only')
    # Optional stroke choices can arrive as prose. Only carry a single approved style into execution.
    for key, rule in DESIGN_FIELD_SCHEMAS['graphic_direction'].items():
        if 'enum' not in rule or key not in graphic:
            continue
        words = re.findall(r'[a-z]+',graphic[key].casefold())
        choices = set(words).intersection(rule['enum'])
        if len(choices) == 1 and words[0] in choices:
            graphic[key] = words[0]
        else:
            graphic.pop(key)
    palette = value['palette_direction']
    if not isinstance(palette, dict):
        raise VisualDesignKitCompileError('Palette must select non-sold policy targets')
    allowed=authorized_staging_targets(_category_palette_policy(category_id), sources) if palette else {}
    retired = authorized_staging_targets(recorded_policy or {}).keys() - allowed.keys()
    result['palette_direction'] = {}
    for group, parts in palette.items():
        if (not isinstance(group, str) or not re.fullmatch('[a-z][a-z0-9_]*', group)
                or not isinstance(parts, dict) or not parts
                or any(not isinstance(p, str) or not re.fullmatch('[a-z][a-z0-9_]*', p) for p in parts)):
            raise VisualDesignKitCompileError('Malformed palette component IDs')
        for part,color in parts.items():
            if f'{group}.{part}' in retired:
                continue
            if f'{group}.{part}' not in allowed:
                raise VisualDesignKitCompileError(f'palette_direction.{group}.{part}: target is not an authorized non-sold policy slot')
            if not isinstance(color,str) or not re.fullmatch(r'#[0-9A-Fa-f]{6}',color):
                raise VisualDesignKitCompileError(f'palette_direction.{group}.{part}: color must be exactly #RRGGBB')
            result['palette_direction'].setdefault(group, {})[part]=color
    return result


def _validate_reference_approval(direction: dict, role: str, references: list[dict]) -> None:
    approved = {r['source_id']: r for r in references}
    if any(r['reference_id'] not in approved or role not in approved[r['reference_id']]['roles'] for r in direction['design_transfer']):
        raise VisualDesignKitCompileError('Design reference is not approved for this role')


def _copy_bindings(value: Any, available: dict) -> tuple[list, list]:
    if not isinstance(value, dict) or set(value) != {'title', 'labels'} or not isinstance(value['labels'], list):
        return [], ['Display copy needs an explicit title choice and label list']
    entries = ([('title', value['title'])] if value['title'] is not None else []) + [(f'label:{i}', r) for i, r in enumerate(value['labels'])]
    bindings, errors = [], []
    for location, row in entries:
        try:
            bindings.append((location, _copy_binding(row, available)))
        except ValueError as exc:
            errors.append(f'{location}: {exc}')
    return bindings, errors


def _copy_binding(value: Any, available: dict) -> dict:
    if not isinstance(value, dict) or set(value) != {'evidence_ids', 'text', 'target'}:
        raise VisualDesignKitCompileError('Display copy binding is malformed')
    ids, text = value['evidence_ids'], value['text']
    if (not isinstance(ids, list) or not ids or any(not isinstance(k, str) or k not in available for k in ids)
            or len(ids) != len(set(ids)) or not isinstance(text, str) or not 1 <= len(text.strip()) <= 240 or has_bad_encoding(text)):
        raise VisualDesignKitCompileError('Display copy has invalid text or foreign/missing evidence IDs')
    target = value['target']
    if not valid_copy_target(target) or (target and 'feature_id' in target and
            not any(k.startswith(f"physical:{target['source_id']}:{target['feature_id']}:") for k in available)):
        raise VisualDesignKitCompileError('Copy target must name a visible subject on its original or an observed feature')
    exact_table=any('|' in available[k] and normalize_text(text) in
                    [normalize_text(v.strip()) for v in available[k].split('|')[1:]] for k in ids)
    return {'text': text.strip() if exact_table else us_measurement_text(text), 'evidence_ids': list(ids), 'target': deepcopy(target)}


def _compile_display_copy(sources: list[dict], value: Any, *, product_claims=None) -> dict:
    entries, errors = _copy_bindings(value, _available_claims(sources, product_claims))
    if errors:
        raise VisualDesignKitCompileError('; '.join(errors))
    strings = [r['text'] for _, r in entries]
    if len({copy_occurrence(r) for _, r in entries}) != len(strings) or sum(map(len, strings)) > 1200:
        raise VisualDesignKitCompileError('Display copy is duplicated or exceeds its content budget')
    has_title = bool(entries and entries[0][0] == 'title')
    return {'mode': 'source_claims', 'title': strings[0] if has_title else '',
        'labels': strings[1:] if has_title else strings, 'bindings': [r for _, r in entries]}


def _available_claims(sources: list[dict], product_claims=None) -> dict:
    rows = [*(r for s in sources for r in cleaned_source_claims(s)), *(product_claims or [])]
    evidence = {}
    for row in rows:
        text = str(row.get('text') or '').strip()
        if row.get('type') == 'fact_resolution' or not row.get('evidence_id') or not text:continue
        field = row.get('field_path') or ''
        if field.startswith('product.raw.') and field.rsplit('.',1)[-1].casefold() in _INCLUDED_FIELDS:
            text = 'Included components: ' + text
        evidence[str(row['evidence_id'])] = text
    for source in sources:
        observation=source.get('observation') or {}
        for feature in product_features(observation) if has_visible_product_evidence(observation) else []:
            for i, fact in enumerate(feature['physical_facts']):
                evidence[f"physical:{source['source_id']}:{feature['feature_id']}:{i}"] = fact
        for i, row in enumerate(source.get('measurements') or []):
            evidence[f"measurement:{source['source_id']}:{i}"] = str(row.get('source_label') or row.get('text') or '')
    return evidence


def _required_text(value: Any, label: str, maximum: int | None) -> str:
    if not isinstance(value, str) or not value.strip() or (maximum is not None and len(value) > maximum) or has_bad_encoding(value):
        raise VisualDesignKitCompileError(f'{label} needs bounded readable text')
    _reject_renderable_copy_instruction(value, label)
    return ' '.join(value.split())


def _reject_renderable_copy_instruction(value: str, label: str) -> None:
    if _COPY_INSTRUCTION.search(value):
        raise VisualDesignKitCompileError(f'{label}: renderable-copy instruction belongs to display_copy')
