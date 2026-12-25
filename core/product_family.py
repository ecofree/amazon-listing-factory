from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .io import read_json
from .schema import validate_data


MEASUREMENT_FACTS = {'length', 'width', 'height', 'item_weight', 'weight_capacity', 'load_capacity', 'item_depth'}
_DIMENSION_AXES = {'length': 'length', 'width': 'width', 'height': 'height', 'depth': 'item_depth'}
_BED_PART_DIMENSIONS = {'inner_width', 'inner_length', 'mattress_width', 'mattress_length', 'clearance'}
_BED_SIZE = r'California[ -]+King|Cal[ -]+King|Twin(?:[ -]*(?:XL|Extra[ -]+Long))?|Full(?:[ -]+XL)?|Queen|King'
_ATTRIBUTE_GROUPS = {'attributes', 'productDetails', 'product_details', 'manufacturerAttributes', 'productOverview'}


def physical_fact_field(path: str) -> bool:
    """Keep unfamiliar product facts; exclude only named operational metadata.

    Planning separately includes any excluded field actually cited by the design.
    """
    return path.startswith(('product.specs.', 'product.product_specific.', 'product.fact_resolutions.')) and not (
        {'shipping_box_code', 'best_sellers_rank', 'sales_rank', 'availability', 'price'} & set(path.split('.')))

PRODUCT_FAMILY_POLICY_VERSION = "product-family-v3-resolved-facts-v21-semantic-fields-and-nominal-size"


def fact_key(value: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "_", str(value).casefold()).strip("_")
    return {'colour': 'color', 'colour_name': 'color', 'color_name': 'color', 'size_name': 'size',
            'size_class': 'size', 'style_name': 'style'}.get(key, key)


def identity_values_equal(left: str, right: str) -> bool:
    """Known lexical aliases or an equivalent whole variation measurement; never vote away a conflict."""
    normalize = lambda text: re.sub(r'[-_\s]+', ' ', str(text).casefold()).strip()
    a, b = normalize(left), normalize(right)
    aliases = {'twin extra long': 'twin xl', 'twinxl': 'twin xl', 'cal king': 'california king'}
    if aliases.get(a, a) == aliases.get(b, b):
        return True
    from .text_evidence import extract_measurements, measurement_values_match, normalize_text
    first, second = extract_measurements(left), extract_measurements(right)
    if len(first) != 1 or len(second) != 1:
        return False
    remaining = lambda text, measurement: re.sub(r'[^a-z0-9]+', ' ', normalize_text(text).casefold().replace(measurement['raw_text'].casefold(), '')).strip()
    return remaining(left, first[0]) == remaining(right, second[0]) and measurement_values_match(left, right)


def fact_resolutions(child: dict[str, Any]) -> dict[str, dict[str, Any]]:
    normalized = child.get('normalized_facts') or {}
    rows = {fact_key(key): dict(row) for key, row in (normalized.get('resolved_facts') or {}).items()
            if isinstance(row, dict) and row.get('status') in {'confirmed', 'conflicted', 'unconfirmed'}}
    count_status = normalized.get('sold_unit_count_status') or child.get('sold_unit_count_status')
    if child.get('sold_unit_count_source') in {'apify_invalid_pack_count','apify_missing_pack_count'}:
        count_status = 'unconfirmed'
    count = normalized.get('sold_unit_count', child.get('sold_unit_count'))
    if count_status in {'conflicted', 'unconfirmed'}:
        rows['sold_unit_count'] = {'status': count_status, 'value': None,
                                  'candidates': normalized.get('sold_unit_count_candidates') or child.get('sold_unit_count_candidates') or []}
    elif child.get('sold_unit_count_source') == 'apify_explicit_pack_count' and count is not None:
        rows['sold_unit_count'] = {'status': 'confirmed', 'value': count}
    if child.get('package_quantity_source') == 'apify_missing_package_quantity':
        rows['package_quantity'] = {'status':'unconfirmed','value':None}
    if not rows:
        return rows
    candidates_by_fact = {key: list(row.get('candidates') or []) for key, row in rows.items()}
    for container in (child.get('specs') or {}, *(child.get('product_specific') or {}).values()):
        if not isinstance(container, dict):
            continue
        for name, value in container.items():
            key = fact_key(name)
            if key in rows and value not in (None, '', [], {}):
                if key in MEASUREMENT_FACTS and container.get(name + '_unit'):
                    value = f"{value} {container[name + '_unit']}"
                candidates_by_fact[key].append(value)
    for key, candidates in candidates_by_fact.items():
        if candidates:
            rows[key]['candidates'] = list({str(value): value for value in candidates}.values())
    return rows


def effective_product_facts(child: dict[str, Any], category_id: str = '') -> dict[str, Any]:
    """Project existing ProductFamily decisions; never resolve conflicts again."""
    facts = {fact_key(key): value for key, value in (child.get('specs') or {}).items()
             if not fact_key(key).startswith('source_') and value not in (None, '', [], {})}
    for category, values in (child.get('product_specific') or {}).items():
        if isinstance(values, dict) and (not category_id or category == category_id):
            facts.update({fact_key(key): value for key, value in values.items()
                          if not fact_key(key).startswith('source_') and value not in (None, '', [], {})})
    normalized = child.get('normalized_facts') or {}
    for source in (normalized.get('variation') or {}, normalized, child.get('variation_values') or {}):
        source = {fact_key(key): value for key, value in source.items()}
        for key in ('color', 'style'):
            if facts.get(key) in (None, '', [], {}) and source.get(key) not in (None, '', [], {}):
                facts[key] = source[key]
    for key in ('physical_dimensions', 'item_weight', 'item_weight_unit', 'weight'):
        if key not in facts and normalized.get(key) not in (None, '', [], {}):
            facts[key] = normalized[key]
    for key in ('sold_unit_count', 'package_quantity'):
        value = normalized.get(key, child.get(key))
        if value not in (None, '', [], {}):
            facts[key] = value
    for key, row in fact_resolutions(child).items():
        facts.pop(key, None)
        if row['status'] != 'confirmed':
            facts.pop(key + '_unit', None)
            if key == 'dimensions':
                for derived in ('physical_dimensions', 'product_dimensions', *_DIMENSION_AXES.values()):
                    if derived in (normalized.get('resolved_facts') or {}):
                        continue
                    facts.pop(derived, None)
                    facts.pop(derived + '_unit', None)
        if key == 'sold_unit_count':
            facts.pop('number_of_items', None)
            facts.pop('item_count', None)
        if row['status'] == 'confirmed' and row.get('value') not in (None, '', [], {}):
            facts[key] = row['value']
            if key in MEASUREMENT_FACTS:
                from products.generic_extractors import parse_quantity_unit
                quantity = parse_quantity_unit(str(row['value']))
                if quantity:
                    facts[key], facts[key + '_unit'] = quantity
    if category_id == 'artificial_tree' or not category_id and ('artificial_tree' in (child.get('product_specific') or {}) or 'light_count' in facts):
        state = lighting_state(facts)
        if state is None and re.search(r'\bunlit\b', str(child.get('title') or ''), re.I):
            state = False
        if state is not None:
            facts['has_lights'] = 'Yes' if state else 'No'
            if not state:
                for name in ('light_color','lighting_color','light_colour','light_type'):
                    facts.pop(name,None)
    return facts


def lighting_state(facts):
    count = str(facts.get('light_count','')).replace(',','').strip()
    if re.fullmatch(r'\d+(?:\.\d+)?',count):
        return float(count)>0
    for key in ('has_lights','has_builtin_light','light_included','has_led','light_type'):
        if facts.get(key) is None:continue
        value = str(facts[key]).strip().casefold()
        if value in {'no','false','0','unlit','no lights','none'}:return False
        if value in {'yes','true','1'}:return True
    return None


def _bed_size_names(text: str, *, origin: str) -> list[str]:
    if origin == 'title':
        pattern = rf'\b({_BED_SIZE})\b'
    elif origin == 'source_image':
        pattern = rf'^\s*(?:(?:applicable\s+)?(?:mattress\s+)?size\s*[:=]\s*)?({_BED_SIZE})(?:\s+(?:size|size\s+bed\s+frame))?\s*$'
    else:
        pattern = rf'^\s*({_BED_SIZE})\s*$'
    sizes = []
    for match in re.finditer(pattern, text, re.I):
        if origin == 'title':
            before, after = text[:match.start()], text[match.end():]
            # Anchor the size to this product noun within its own title phrase.
            # Unfamiliar mechanism/material words are valid modifiers.
            following_sizes = rf'(?:\s*(?:/|&|\bor\b)\s*(?:{_BED_SIZE})\b)*'
            direct = re.match('^' + following_sizes + r'[\s-]+(?P<description>[^,;:|/()]*?)\b(?:beds?|bedframes?)\b', after, re.I)
            if direct and re.search(r'\b(?:mattress(?:es)?|sheets?|bedding|pillows?|fits?|for|compatible|with|and|or)\b',direct['description'],re.I):
                direct = None
            named = re.search(r'\b(?:beds?|frames?)\b', before, re.I) and (
                re.search(r'(?:\bframes?|\bbeds?|[,(/|])\s*$', before, re.I)
                and re.match(r'^\s*(?:[)-]|[,/|]|$)', after))
            if re.search(r'\b(?:fits?|for|compatible with)\s*$', before, re.I) or not (
                    direct or named or not before.strip() and not after.strip()):
                continue
        name = re.sub(r'[-\s]+', ' ', match[1]).strip().casefold()
        sizes.append({'twinxl': 'Twin XL', 'twin xl': 'Twin XL', 'twin extra long': 'Twin XL',
                      'full xl': 'Full XL', 'cal king': 'California King'}.get(name, name.title()))
    return sizes


def _size_decisions(child, category_id, images):
    """Resolve each named physical field from same-child evidence in source order."""
    from .copy_measurements import _records
    from .text_evidence import dimension_axes, normalize_text

    current = fact_resolutions(child)
    bed = category_id.casefold() == 'bed_frame'
    title = str(child.get('title') or '')
    tiers = [{}, {}, {}]

    def add(tier, key, value, field, **proof):
        if value:
            tiers[tier].setdefault(key, []).append({
                'key': key, 'owner': 'product', 'field': field, 'value': str(value), **proof})

    if bed:
        for name in _bed_size_names(title, origin='title'):
            add(0, 'size', name, 'title', source='title', quote=title)
        own_images = []
        for image in images:
            image_lines=image['ocr_evidence']['lines']
            names={name for line in image_lines for name in _bed_size_names(normalize_text(line),origin='source_image')}
            if len(names)>1:
                continue  # Shared chart headings describe different products. Panel evidence stays available to the slot.
            own_images.append(image)
            for name in names:
                add(1,'size',name,next(line for line in image_lines if name in _bed_size_names(normalize_text(line),origin='source_image')),
                    source='source_image',source_index=image['source_index'],source_sha256=image['source_sha256'])
    else:
        own_images = images
    labels = r'(?:(?:overall|product|item|assembled|bed(?:\s+frame)?|frame)\s+)?'
    for tier, line, proof in [(0, clause, {'source': 'title'}) for clause in re.split(r'[,;]|(?<!\d)\.(?!\d)', title)] + [
        (1, line, {'source': 'source_image', 'source_index': image['source_index'], 'source_sha256': image['source_sha256']})
        for image in own_images for line in image.get('ocr_evidence', {}).get('lines', [])]:
        # An unlabelled list of numbers or a scoped clearance/mattress/part label cannot prove an outer axis.
        normalized = normalize_text(line)
        try:
            measures = _records(normalized)
        except ValueError:
            continue
        for record in measures:
            axis = record['axis']
            if record['relations']:continue
            if bed and re.search(r'\b(?:under[ -]+(?:the[ -]+)?bed|floor|ground)\b.*\b(?:clearance|height)\b|\bclearance\b', normalized, re.I):
                if axis in ('height','') and len(measures)==1:
                    add(tier, 'clearance', record['text'], line, **proof)
            elif bed and axis in ('width','length') and re.search(r'\b(?:inner|inside|interior)\s+'+axis+r'\b',normalized,re.I):
                add(tier, 'inner_'+axis, record['text'], line, **proof)
            elif bed and axis in ('width','length') and record['owner']=='mattress':
                add(tier, 'mattress_'+axis, record['text'], line, **proof)
            elif (axis in _DIMENSION_AXES and record['owner'] == 'product'
                  and (tier == 0 or re.match(r'^' + labels + r'(?:dimensions?\b|length\b|width\b|height\b|depth\b|\d)', normalized, re.I))
                  and not re.search(r'\b(headboard|footboard|under[ -]bed|clearance|mattress|slats?|inner|inside|interior)\b', normalized, re.I)):
                add(tier, _DIMENSION_AXES[axis], record['text'], line, **proof)

    size_evidence = current.get('size', {}).get('evidence') or []
    for row in size_evidence:
        source = row.get('source')
        value = row.get('value')
        if source in _ATTRIBUTE_GROUPS:
            names = _bed_size_names(str(value), origin='attribute') if bed else []
            add(2, 'size', names[0] if names else value, row['field'], source=source)
        elif source in {'title', 'title_nominal_size'}:
            add(0, 'size', value, row['field'], source=source)
    if not size_evidence:
        for container in [child.get('specs') or {}, (child.get('product_specific') or {}).get(category_id, {})]:
            for key, value in container.items():
                if fact_key(key) == 'size' and value not in (None, '', [], {}):
                    add(2, 'size', value, key, source='attributes')

    def choose(key):
        rows = [row for tier in tiers for row in tier.get(key, ())]
        best = next((tier[key] for tier in tiers if key in tier), [])
        values = list(dict.fromkeys(row['value'] for row in best))
        consistent = bool(values) and all(identity_values_equal(values[0], value) for value in values)
        status = 'confirmed' if consistent else 'conflicted' if values else 'unconfirmed'
        return {'status': status, 'value': values[0] if consistent else '', 'owner': 'product',
                'source_priority': best[0]['source'] if best else '', 'evidence': rows,
                'candidates': list(dict.fromkeys(row['value'] for row in rows))}

    decisions = {'size': choose('size')} if bed or size_evidence or any(tier.get('size') for tier in tiers) else {}
    if not any(set(tier) - {'size'} for tier in tiers[:2]):
        return decisions
    facts = effective_product_facts(child, category_id)
    for field in sorted(_BED_PART_DIMENSIONS & (set(tiers[0]) | set(tiers[1]))):
        if facts.get(field):
            add(2, field, facts[field], field, source='attributes')
        decisions[field] = choose(field)
    if not set(_DIMENSION_AXES.values()).intersection(set(tiers[0])|set(tiers[1])):
        return decisions
    # A priority change to one outer axis updates the assembled tuple from the
    # same decisions. Lower-priority values still need an explicitly named axis.
    for row in current.get('dimensions', {}).get('evidence', []):
        if row.get('source') not in _ATTRIBUTE_GROUPS or row.get('scope_conflict'):
            continue
        try:
            measured = dimension_axes(row['value'], source_field=row['field'])
        except ValueError:
            continue
        for axis, value in measured.items():
            add(2, axis, value, row['field'], source=row['source'])
    for axis in _DIMENSION_AXES.values():
        if not tiers[2].get(axis) and facts.get(axis) and not current.get(axis, {}).get('status') in {'conflicted', 'unconfirmed'}:
            value = facts[axis]
            if facts.get(axis + '_unit'):
                value = f"{value} {facts[axis + '_unit']}"
            add(2, axis, value, axis, source='attributes')
        if any(axis in tier for tier in tiers):
            decisions[axis] = choose(axis)
    axes = [axis for axis in ('length', 'width', 'height', 'item_depth') if axis in decisions]
    tuple_axes = ('length', 'width', 'height') if 'length' in axes else ('item_depth', 'width', 'height')
    values = [('D' if axis == 'item_depth' else axis[0].upper(), decisions.get(axis, {}).get('value')) for axis in tuple_axes]
    full = ' x '.join(f'{value} {symbol}' for symbol, value in values) if all(v for _, v in values) else ''
    decisions['dimensions'] = {'status': 'confirmed' if full else 'unconfirmed', 'value': full,
                              'owner': 'product', 'evidence': [row for axis in tuple_axes for row in decisions.get(axis, {}).get('evidence', [])]}
    return decisions


def supports_fact(facts: dict[str, Any], pattern: str, *, claim_context: str = "") -> bool:
    """A specific affirmative property, not the presence of its dictionary key."""
    matcher = re.compile(pattern, re.I)
    supported = False
    denied = False
    def owner(text: str) -> str:
        for name, terms in (('packaging', r'packaging|shipping|package'), ('prop', r'props?'),
                            ('shelf', r'shel(?:f|ves)'), ('drawer', r'drawers?'), ('door', r'doors?'),
                            ('coating', r'coating|paint|finish')):
            if re.search(r'\b(?:' + terms + r')\b', text, re.I):
                return name
        return 'product'
    claimed_owner = owner(claim_context)

    def visit(value: Any, context: str = '') -> None:
        nonlocal supported, denied
        if isinstance(value, dict):
            for key, item in value.items():
                if key == '_fact_resolutions':
                    for name, record in item.items():
                        if matcher.search(name.replace('_', ' ')) and record.get('status') != 'confirmed':
                            denied = True
                    continue
                visit(item, f'{context} {key}'.replace('_', ' ').strip())
        elif isinstance(value, list):
            for item in value:
                visit(item, context)
        else:
            for clause in re.split(r'[.;\n]|\bbut\b', str(value), flags=re.I):
                statement = f'{context}: {clause}'
                if owner(statement) != claimed_owner:
                    continue
                for match in matcher.finditer(statement):
                    before, after = statement[:match.start()], statement[match.end():]
                    negative = value is None or value is False or str(value).strip().lower() in {'0', 'no', 'false', 'unknown', 'unconfirmed'}
                    negative = negative or bool(re.search(r"\b(?:not|no|without|isn't|is not)\s+(?:\w+\s+){0,2}$", before, re.I))
                    negative = negative or bool(re.match(r'\s*(?:is|:)?\s*(?:false|no|unknown|unconfirmed|not (?:confirmed|supported|available|applicable))\b', after, re.I))
                    if negative:
                        denied = True
                    elif matcher.search(clause) or str(value).strip().casefold() in {'true', 'yes', '1', 'confirmed', 'supported'}:
                        supported = True
                    elif re.search(r'\bwarranty\b', context, re.I) and re.fullmatch(r'\s*(?:lifetime|\d+[- ](?:years?|months?))\s*', clause, re.I):
                        supported = True
    visit(facts)
    return supported and not denied


def whole_part_counts(text: str, part: str) -> list[str]:
    """Unqualified totals only; local counts still require their own evidence review."""
    words = {'one': '1', 'two': '2', 'three': '3', 'four': '4', 'five': '5', 'six': '6', 'seven': '7', 'eight': '8', 'nine': '9', 'ten': '10'}
    normalized = re.sub(r'\b(' + '|'.join(words) + r')\b', lambda m: words[m[0].lower()], text, flags=re.I)
    local = r'upper|lower|top|bottom|left|right|sides?|internal|interior|adjustable|fixed|base(?=\s+(?:cabinet|compartment|section)\b)'
    local_owner = r'upper|lower|top|bottom|left|right|sides?|internal|interior|base(?=\s+(?:cabinet|compartment|section)\b)'
    owner_prefix = (r'\b(?:' + local_owner + r')(?:\s+(?:cabinet|compartment|section))?'
                    r'\s*(?:[: -]\s*|(?:holds?|contains?|includes?|has|have|adds?|features?)'
                    r'\s+(?:a\s+total\s+of\s+)?)?$')
    values = []
    for match in re.finditer(r'\b(\d+)\s*[- ]?(?:(?:' + local + r'|deep)\s+)*' + part + r'\b', normalized, re.I):
        before, after = normalized[:match.start()], normalized[match.end():]
        if (re.search(r'\b(?:' + local + r')\b', match[0], re.I)
                or re.search(owner_prefix, before, re.I)
                or re.match(r'\s+(?:(?:in|inside|within|for|of|at)\s+(?:the\s+)?)?(?:' + local + r')\b', after, re.I)):
            continue
        values.append(match[1])
    return values


def fact_statement_issues(text: str, resolutions: dict[str, dict[str, Any]], *, product_title: str = '') -> list[str]:
    """Reject statements about the same scope as a resolved fact."""
    issues = []
    count_objects = {'number_of_doors': 'doors?', 'number_of_drawers': 'drawers?', 'number_of_shelves': 'shel(?:f|ves)'}
    from products.generic_extractors import MATERIAL_OWNERS
    for key, row in resolutions.items():
        values = []
        if key in count_objects:
            values = whole_part_counts(text, count_objects[key])
        elif key == 'sold_unit_count':
            from products.generic_extractors import product_pack_counts
            values = [str(value) for value in product_pack_counts(text, title=product_title)]
        elif key == 'tip_count':
            for claim in re.finditer(r'\b(\d+(?:,\d{3})*)[ -]+((?:(?:dense|lush|pine|PVC|branch)[ -]+)*)tips?\b', text, re.I):
                if (claim[2] or re.match(r'[ -]+(?:artificial|pine|tree|branches|build|create|provide)\b',text[claim.end():],re.I)
                        or re.search(r'\b(?:tree|trees)\s+(?:contains?|containing|has|having|with)\s*$',text[:claim.start()],re.I)):
                    values.append(claim[1].replace(',', ''))
            values.extend(n.replace(',', '') for n in re.findall(r'\b(?:number of (?:branch )?tips|(?:branch )?tip count)\s*:\s*(\d+(?:,\d{3})*)',text,re.I))
        elif key in {'width','length','height','item_depth'} and any(r.get('scope_conflict') for r in row.get('evidence', [])):
            from .copy_measurements import _records
            axis = 'depth' if key == 'item_depth' else key
            values = [r['text'] for r in _records(text) if r['owner'] == 'product' and r['axis'] == axis]
        elif key == 'size' and 'source_priority' in row and any(
            _bed_size_names(str(candidate), origin='attribute') for candidate in row.get('candidates', [])
        ):
            values = [size for token in re.findall(rf'\b(?:{_BED_SIZE})\b', text, re.I)
                      for size in _bed_size_names(token, origin='attribute')]
        else:
            for value in row.get('candidates') or []:
                if not isinstance(value, str) or len(value) < 3:
                    continue
                for match in re.finditer(r'\b' + re.escape(value) + r'\b', text, re.I):
                    if key in MATERIAL_OWNERS:
                        before, after = text[max(0, match.start()-45):match.start()], text[match.end():match.end()+45]
                        owner = _material_claim_owner(before, after)
                        if owner != MATERIAL_OWNERS[key]:
                            whole = resolutions.get('material') or {}
                            if (owner == 'product' and key != 'material' and
                                    (re.search(r'\b(?:entirely|wholly|entire|whole)\s+(?:made\s+)?(?:of\s+)?$', before, re.I)
                                     or re.match(r'\s+(?:trees?|cabinets?|chairs?)\b', after, re.I))
                                    and not (whole.get('status') == 'confirmed' and str(whole.get('value')).casefold() == value.casefold())):
                                issues.append(key)
                            continue
                    values.append(value)
        def matches(value):
            expected = str(row.get('value'))
            if key == 'tip_count':
                return str(value).replace(',', '') == expected.replace(',', '')
            if key == 'size' or key in MEASUREMENT_FACTS:
                return identity_values_equal(str(value), expected)
            return str(value).casefold() == expected.casefold()
        if values and (row.get('status') != 'confirmed' or any(not matches(value) for value in values)):
            issues.append(key)
    return list(dict.fromkeys(issues))


def _material_claim_owner(before: str, after: str) -> str:
    for owner, noun in (('leaf', r'leaves|leaf'), ('trunk', r'trunk'), ('pot', r'pot|planter'),
                        ('frame', r'(?:bed\s+)?frame'), ('top', r'top|tabletop|countertop'), ('fabric', r'fabric')):
        if (re.match(r'\s+(?:' + noun + r')\b', after, re.I)
                or re.search(r'\b(?:' + noun + r')\s+(?:material\s+)?(?:(?:is|are|made|constructed)\s+)*(?:of|from)?\s*$', before, re.I)):
            return owner
    return 'product'


def family_variation_issues(family: dict[str, Any], *, allowed_themes: list[str] | None = None,
                            listing_axes: bool = False) -> list[str]:
    """Validate the evidenced relation once, for production admission and templates."""
    dimensions = family.get('variation_dimensions') or []
    theme = str(family.get('variation_theme') or '')
    issues = []
    if family.get('unconfirmed_variant_asins'):
        issues.append('Unsettled family membership: ' + ', '.join(family['unconfirmed_variant_asins']))
    if not dimensions and not theme and len(family.get('children') or []) == 1:
        return issues
    if not dimensions or not theme:
        return [*issues, 'Source variation dimensions/theme are missing for parent/child output']
    from products.generic_extractors import theme_from_dimensions
    if sorted(fact_key(v) for v in theme.split('/')) != sorted(fact_key(v) for v in dimensions):
        issues.append('Variation theme does not describe the evidenced source axes')
    if allowed_themes is not None and not theme_from_dimensions(dimensions, allowed_themes):
        issues.append(f'Source variation theme {theme} has no approved category template mapping')
    previous = []
    axes = family_variation_axes(family, listing_axes=listing_axes)
    for child in family.get('children') or []:
        values = axes[child['asin']]
        current = [values.get(fact_key(d), '') for d in dimensions]
        if 'number_of_items' in dimensions:
            count = fact_resolutions(child).get('sold_unit_count') or {}
            if count.get('status') != 'confirmed' or values.get('number_of_items') != str(count.get('value')):
                issues.append(f"Variation quantity lacks a matching confirmed sold count: {child.get('asin')}")
        if not all(current):
            issues.append(f"Missing source variation values for {child.get('asin')}")
            continue
        for asin, prior in previous:
            if all(identity_values_equal(a,b) for a,b in zip(prior,current)):
                issues.append(f"Duplicate variation tuple: {asin} and {child.get('asin')}")
        previous.append((child.get('asin'), current))
    return issues


def family_variation_axes(family, *, listing_axes=False):
    children = {child['asin']: child for child in family.get('children', [])}
    axes = {asin: variation_axis_values(child, listing_axes=listing_axes) for asin, child in children.items()}
    dimensions = [fact_key(axis) for axis in family.get('variation_dimensions', [])]
    if not listing_axes or 'set_name' not in dimensions:
        return axes

    # A corrected physical size can merge the source selector's tuples. Use the
    # existing free-text set axis only when direct attributes prove distinct models.
    pending = {asin: [values.get(axis, '') for axis in dimensions] for asin, values in axes.items()}
    while pending:
        asin, values = pending.popitem()
        if not all(values):
            continue
        matches = [other for other, labels in pending.items()
                   if all(identity_values_equal(a, b) for a, b in zip(values, labels))]
        if not matches:
            continue
        for other in matches:
            pending.pop(other)
        members = [asin, *matches]
        models = []
        for member in members:
            row = fact_resolutions(children[member]).get('model_number', {})
            number = str(row.get('value') or '').strip()
            if row.get('status') != 'confirmed' or not any(
                e.get('source') in _ATTRIBUTE_GROUPS and identity_values_equal(e.get('value', ''), number)
                for e in row.get('evidence', ())
            ):
                break
            if not number or any(identity_values_equal(number, prior) for prior in models):
                break
            models.append(number)
        if len(models) == len(members):
            for member, model in zip(members, models, strict=True):
                axes[member]['set_name'] += ' (' + model + ')'
    return axes


def variation_axis_values(child, *, listing_axes=False):
    values = {fact_key(k): str(v).strip() for k, v in (child.get('variation_values') or {}).items()}
    if listing_axes:
        facts = effective_product_facts(child)
        for axis in ('color', 'size', 'style'):
            values.pop(axis, None)
            if facts.get(axis):
                values[axis] = str(facts[axis])
    return values


class ProductFamilyError(RuntimeError):
    pass


def read_product_family(job_dir: str | Path, *, allow_metadata_stale: bool = False,
                        source_snapshot: bool = False, fact_children: set[str] | None = None) -> dict[str, Any]:
    job_path = Path(job_dir)
    path = job_path if job_path.name == "product_family_v3.json" else job_path / "source" / "product_family_v3.json"
    data = read_json(path)
    try:
        validate_data(data, "product_family.schema.json", label="ProductFamilyV3", parsed_json=True)
    except Exception as exc:
        raise ProductFamilyError(f"Unsupported ProductFamilyV3; preserve this job and explicitly revalidate its sources under the current fact contract; do not relabel old evidence: {exc}") from exc
    policy = str((data.get("source") or {}).get("policy_version") or "")
    if policy != PRODUCT_FAMILY_POLICY_VERSION:
        raise ProductFamilyError(
            f"Unsupported ProductFamilyV3 extraction policy {policy or 'missing'}; preserve this job and explicitly revalidate its sources, without resetting unresolved receipts"
        )
    identity = data['source']['request_identity']
    if (identity['seed_asin'] != data['source']['seed_asin'] or identity['marketplace'] != data['family']['marketplace']
            or identity['category_id'] != data['category_id']):
        raise ProductFamilyError('ProductFamily source identity disagrees with its own projection')
    root = path.parent.parent
    job = {}
    if (root / 'job.json').is_file():
        from .job import load_job
        job = load_job(root)
        if any(identity[k] != str(job.get(k) or ('US' if k == 'marketplace' else '')).upper() for k in ('seed_asin', 'marketplace')) or identity['category_id'] != job['category_id']:
            raise ProductFamilyError('ProductFamily belongs to another requested source identity; explicit reconciliation required')
        if not allow_metadata_stale and any(data['family'][k] != job[k] for k in ('brand', 'sku_prefix')):
            raise ProductFamilyError('ProductFamily operator metadata is stale; rerun fetch for local reprojection without a new source request')
    asins = [str(row.get("asin") or "") for row in data["family"]["children"]]
    if len(asins) != len(set(asins)):
        raise ProductFamilyError("ProductFamilyV3 contains duplicate child ASINs")
    for child in data['family']['children']:
        for field, source, explicit in (('sold_unit_count','sold_unit_count_source','apify_explicit_pack_count'),
                                        ('package_quantity','package_quantity_source','apify_explicit_package_quantity')):
            value=child[field]
            if child[source]==explicit:
                if type(value) is not int or value<1:raise ProductFamilyError(f'Explicit {field} needs a positive integer')
            elif value is not None:
                raise ProductFamilyError(f'Unconfirmed {field} must stay null, not a business default')
            normalized=child.get('normalized_facts') or {}
            if field in normalized and normalized[field]!=value:
                raise ProductFamilyError(f'{field} projection differs from its source decision')
        if child.get('offer') and child['offer'].get('owner_asin') != child['asin']:
            raise ProductFamilyError('ProductFamily offer is not owned by this child')
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    errors = source.get("child_fetch_errors") if isinstance(source.get("child_fetch_errors"), list) else []
    failed_asins = [str(row.get("asin") or "") for row in errors if isinstance(row, dict)]
    if len(failed_asins) != len(set(failed_asins)):
        raise ProductFamilyError("ProductFamilyV3 contains duplicate child fetch errors")
    if set(asins) & set(failed_asins):
        raise ProductFamilyError("ProductFamilyV3 child cannot be both successful and failed")
    if len(asins) + len(failed_asins) != int(source.get("expected_child_count") or 0):
        raise ProductFamilyError(
            "ProductFamilyV3 successful and failed child inventory does not match expected_child_count"
        )
    if not source_snapshot:
        images = {}
        from .final_source_intents import FINAL_SOURCE_INTENT_ARTIFACT, read_final_source_intents
        if (root / 'reports' / FINAL_SOURCE_INTENT_ARTIFACT).is_file():
            for row in read_final_source_intents(root, children=fact_children, dimension_evidence_only=True):
                images.setdefault(row['child'], []).append(row)
        for child in data['family']['children']:
            asin = child['asin']
            if fact_children is None or asin in fact_children:
                normalized = child.setdefault('normalized_facts', {})
                declaration = job.get('confirmed_materials', {}).get(asin)
                if declaration:
                    resolved = normalized.setdefault('resolved_facts', {})
                    for part, value in declaration['parts'].items():
                        key = fact_key(part + ' material')
                        prior = resolved.get(key, {})
                        resolved[key] = {
                            'status': 'confirmed', 'value': value,
                            'candidates': list(dict.fromkeys([value, *prior.get('candidates', [])])),
                            'evidence': [*prior.get('evidence', []), {
                                'source': declaration['source'], 'asin': asin, 'owner': part, 'value': value}],
                        }
                decisions = _size_decisions(child, data['category_id'], images.get(asin, ()))
                if decisions:
                    # Title-derived dimensions already project the full tuple on
                    # the first read. Only a new image-derived tuple can replace
                    # previously inline axes.
                    supplied = {} if any(decisions.get(axis,{}).get('source_priority')=='title'
                                         for axis in _DIMENSION_AXES.values()) else effective_product_facts(child)
                    prior = normalized.setdefault('resolved_facts', {})
                    for key, decision in decisions.items():
                        old = prior.get(key, {})
                        value = decision['value']
                        # A first corroborating read can also confirm an inline
                        # source value that never needed a resolution.
                        recorded=old.get('value') if old else supplied.get(key)
                        if not old and recorded and supplied.get(key+'_unit'):
                            recorded=f"{recorded} {supplied[key+'_unit']}"
                        equivalent = (decision['status']=='confirmed' and recorded and
                            (old.get('status')=='confirmed' if old else key in _DIMENSION_AXES.values())
                            and identity_values_equal(str(recorded),value) and all(
                                identity_values_equal(candidate,value) for candidate in decision.get('candidates',[])))
                        if equivalent:
                            # Preserve byte-stable consumer inputs after independent
                            # confirmation of the same value. Provenance is kept on
                            # the product view, outside copy/role cache identity.
                            child.setdefault('dimension_evidence',{})[key] = decision['evidence']
                        else:
                            prior[key] = decision
    return data
