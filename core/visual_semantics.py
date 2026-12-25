from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from .io import read_json, write_json
from .text_evidence import extract_measurements
from .product_family import effective_product_facts, fact_resolutions, fact_statement_issues


def _attempt_trace(path: Path, *, observer: Any = None) -> tuple[list[dict[str, Any]], Any]:
    events: list[dict[str, Any]] = read_json(path) if path.is_file() else []
    trace_id = uuid.uuid4().hex

    def record(event: dict[str, Any]) -> None:
        if observer is not None:
            observer(event)
        if event.get('event') == 'request_count':
            return
        summary = {key: event.get(key) for key in (
            "request_id", "provider", "model", "protocol", "attempt", "status", "elapsed_ms",
            "finish_reasons", "usage", "max_output_tokens", "output_token_cap", "response_body_sha256", "physical_request_count",
            "semantic_valid_rows", "semantic_failed_rows", "semantic_errors", "transport",
        )}
        summary["error"] = str(event.get("error") or "")[:1200]
        summary["validation_errors"] = [str(row["validation_error"])[:1200]
            for row in event.get("response_candidates") or [] if row.get("validation_error")]
        response = str(event.get("response_text") or "")
        summary["response_char_count"] = len(response)
        transport = event.get('transport') or {}
        artifacts = [('request', event.get('request_text')), ('response', response)]
        if not transport.get('durable_checkpoint'):
            artifacts.append(('raw_response', event.get('response_body')))
        for kind, content in artifacts:
            if content or kind == 'raw_response' and transport.get('response_complete') is True:
                target = path.with_name(f'{path.stem}.{trace_id}.{len(events) + 1}.{kind}.txt')
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(content or ''), encoding='utf-8', newline='')
                summary[kind + '_path'] = target.name
        events.append(summary)
        write_json(path, events)

    return events, record


def source_fact_records(child: dict[str, Any]) -> dict[str, str]:
    """Keep complete source statements; commerce defaults do not prove claims."""
    records: dict[str, str] = {}

    def visit(value: Any, prefix: str) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if str(key).endswith('_unit') and str(key)[:-5] in value:
                    continue
                unit = value.get(f'{key}_unit')
                visit(f'{item} {unit}' if unit and not isinstance(item, (dict, list)) and not extract_measurements(item) else item, f"{prefix}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, f"{prefix}.{index}")
        elif value is not None and str(value).strip():
            records[prefix] = str(value).strip()

    for field in ("title", "bullets", "description", "features"):
        visit(child.get(field), f"product.{field}")
    facts = effective_product_facts(child)
    if fact_resolutions(child).get('sold_unit_count', {}).get('status') != 'confirmed':
        facts.pop('sold_unit_count', None)
    visit(facts, 'product.specs')
    resolutions = fact_resolutions(child)
    title = str(child.get('title') or '')
    for key, value in list(records.items()):
        if key.startswith('product.specs.') or not fact_statement_issues(value, resolutions, product_title=title):
            continue
        del records[key]
        # Keep independently asserted sentences with their source location. A modifier
        # with disputed scope cannot suppress the separately stated sold components.
        for index, sentence in enumerate(re.split(r'(?<=[.!?])\s+(?=[A-Z])|[;；]', value)):
            sentence = sentence.strip()
            if not sentence:
                continue
            issues = fact_statement_issues(sentence, resolutions, product_title=title)
            if issues == ['indoor_outdoor']:
                # Only remove a positive usage modifier immediately before a finite
                # verb. Never invert a negation, condition, restriction or exclusion.
                if not re.search(r'\b(?:not|no|only|if|without|never|unless|except)\b', sentence, re.I):
                    claim = re.search(r'\b(?:indoors?|outdoors?)\s+((?:comes?|has|is|features?|includes?)\b.+)', sentence, re.I)
                    if claim:sentence = claim[1]
            elif issues == ['number_of_shelves'] and not re.search(r'\b(?:not|no|without|if|unless|up to)\b',sentence,re.I):
                claim=re.search(r'\b(?:adjustable|removable|fixed)\s+shel(?:f|ves)\b',sentence,re.I)
                if claim:sentence=claim[0]
            if not fact_statement_issues(sentence, resolutions, product_title=title):
                records[f'{key}.statement_{index}'] = sentence
    for key, row in resolutions.items():
        records[f'product.fact_resolutions.{key}'] = json.dumps({"field": key, **row}, ensure_ascii=False, sort_keys=True)
    return records


def fact_identity(records: dict[str, str]) -> dict:
    """Compare factual meaning, retaining raw statements and provenance elsewhere.

    A size alias is redundant only when it is a bare length already stated as
    the product height AND in the title. Conflicts and non-length sizes remain.
    """
    def value(text, field):
        text = ' '.join(str(text).split())
        text = re.sub(r'^' + re.escape(field.replace('_', ' ')) + r'\s*:\s*', '', text, flags=re.I)
        try:measures = extract_measurements(text)
        except ValueError:return text  # malformed evidence keeps its exact identity
        if len(measures) == 1 and text.casefold() == measures[0]['raw_text'].casefold():
            return measures[0]['canonical_pair']
        return text
    from .product_family import physical_fact_field
    result = {}
    for path, text in records.items():
        if path.startswith(('product.specs.', 'product.product_specific.')) and not physical_fact_field(path):
            continue
        field = path.rsplit('.', 1)[-1]
        if path.startswith('product.fact_resolutions.'):
            row = json.loads(text)
            result[path] = {k: value(row[k], field) for k in ('status', 'value') if k in row}
            if row.get('status') != 'confirmed':
                result[path]['candidates'] = sorted(value(v, field) for v in row.get('candidates', []))
        else:
            result[path] = value(text, field)
    size = result.get('product.specs.size')
    decision = result.get('product.fact_resolutions.size', {})
    heights = {result.get('product.specs.height')}
    for path,text in records.items():
        if path in {'product.specs.dimensions','product.specs.physical_dimensions','product.specs.product_dimensions'}:
            for match in re.finditer(r'(\d+(?:\.\d+)?\s*(?:["\u2033]|in(?:ches)?|cm|ft))\s*H\b',text,re.I):
                heights.add(value(match[1],'height'))
    try:title_lengths = {m['canonical_pair'] for m in extract_measurements(records.get('product.title', ''))}
    except ValueError:title_lengths=set()
    if (isinstance(size, str) and size.startswith('length_mm:') and size in heights and size in title_lengths
            and (not decision or decision.get('status') == 'confirmed' and decision.get('value') == size)):
        result.pop('product.specs.size', None); result.pop('product.fact_resolutions.size', None)
    return result


def same_fact_meaning(left: dict[str, str], right: dict[str, str]) -> bool:
    """Compare evidence meaning without changing any persisted fact/cache identity."""
    def meaning(records):
        result = fact_identity(records)
        from .text_evidence import dimension_axes
        # Compare explicit labelled axes only. Do not change stored facts,
        # infer axis order or collapse an unresolved decision.
        for path,item in result.items():
            if not path.endswith(('.dimensions','.physical_dimensions','.product_dimensions')):continue
            if isinstance(item,dict) and item.get('status')!='confirmed':continue
            raw=item.get('value') if isinstance(item,dict) else item
            try:axes=dimension_axes(raw)
            except ValueError:continue
            if axes:
                normalized=json.dumps(axes,sort_keys=True)
                if isinstance(item,dict):item['value']=normalized
                else:result[path]=normalized
        for path, decision in list(result.items()):
            if not path.startswith('product.fact_resolutions.') or decision.get('status') != 'confirmed':
                continue
            field = path.removeprefix('product.fact_resolutions.')
            value = result.get('product.specs.' + field)
            if value is not None and str(value).casefold() == str(decision.get('value')).casefold():
                del result[path]
        return result
    return meaning(left) == meaning(right)


def recovery_facts_match(left, right, *, category_id='', referenced_fields=()):
    """Check sealed evidence reuse, retaining changes to every consumed fact.

    A category may declare additional unconsumed descriptors or lossless typed
    field relocation. This is not cache identity or a rewritten authorization.
    """
    if same_fact_meaning(left, right):
        return True
    from .plugin import load_plugin
    declaration=load_plugin(category_id).merged_config().get('recovery_fact_policy',{}) if category_id else {}
    if not declaration:return False
    a, b = fact_identity(left), fact_identity(right)
    if any(a.get(key) != b.get(key) for key in referenced_fields):
        return False
    a, b = dict(left), dict(right)
    descriptors=declaration.get('unconsumed_additions',[]);relocations=declaration.get('preserved_value_fields',[])
    if (set(declaration)!={'unconsumed_additions','preserved_value_fields'} or not isinstance(descriptors,list)
            or not isinstance(relocations,list) or set(relocations)-set(descriptors)
            or any(not isinstance(k,str) or not re.fullmatch('[a-z][a-z0-9_]*',k) for k in descriptors)):
        raise ValueError('Invalid category recovery fact declaration')
    old, new = fact_identity(a), fact_identity(b)
    type_values = {new.get('product.specs.' + field) for field in relocations}
    for field in descriptors:
        path = 'product.specs.' + field
        resolution = 'product.fact_resolutions.' + field
        decision = new.get(resolution, {})
        if decision and decision.get('status') != 'confirmed':
            return False
        if path in referenced_fields or resolution in referenced_fields:
            continue
        # Existing counts/light colors cannot change. A type value may move to
        # its other typed field only if the exact original value is preserved.
        if path not in old or field in relocations and old[path] in type_values:
            for records in (a, b):
                records.pop(path, None)
                records.pop(resolution, None)
    return same_fact_meaning(a, b)
