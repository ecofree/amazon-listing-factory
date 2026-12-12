from __future__ import annotations

import re
from typing import Any

from .text_evidence import normalize_text, extract_measurements, us_measurement_text, dimension_axes


def sourced_template_attributes(job, family, child):
    """Read listing-only fields from the child's original, hash-bound product specifications."""
    from .io import file_sha256, read_json
    from .source_fetch.apify import raw_source_directory
    from .source_fetch.apify_client import returned_asin
    from products.generic_extractors import detail_rows, norm_key, clean_text
    from .template_field_plan import _known_enum_value

    asin = child['asin']
    expected = family.get('source', {}).get('raw_sha256', {}).get(asin)
    if not expected:
        return {}
    path = raw_source_directory(job, family['family']['marketplace']) / (asin + '.json')
    if not path.is_file() or file_sha256(path) != expected:
        return {}
    raw = read_json(path)
    if returned_asin(raw) != asin:
        return {}
    cabinet = family.get('category_id') in {'bathroom_cabinet', 'medicine_cabinet'}
    details = list(detail_rows(raw))
    fields = {
        'model_name': ['Model Name'], 'model_number': ['Model Number', 'Item Model Number'],
        'occasion_type': ['Occasion', 'Occasion Type'], 'recommended_uses': ['Recommended Uses For Product'],
        'included_components': ['Included Components', 'Included Accessories'],
        'batteries_required': ['Batteries Required', 'Batteries Required?'],
        'required_product_compliance_certificate': ['Product Compliance Certificate'],
        'fabric_type': ['Fabric Type', 'Fabric Composition'], 'shape':['Shape','Item Shape'],
        'part_number': ['Part Number', 'Manufacturer Part Number'],
        'special_feature': ['Special Feature', 'Special Features', 'Additional Features', 'Other Special Features of the Product'],
        'construction_type': ['Construction Type'], 'door_style': ['Door Style'],
        'assembly_required': ['Assembly Required', 'Is Assembly Required'],
        'is_fragile': ['Is Fragile', 'Fragile'],
        'finish_type': ['Finish Type', 'Finish Types', 'Finish'],
    }
    labels = {norm_key(label): key for key, names in fields.items() for label in names}
    found = {}
    for _, label, value in details:
        key = labels.get(norm_key(label))
        if key and value:
            if key in {'batteries_required','assembly_required','is_fragile'}:
                value = _known_enum_value(key, value, ['Yes','No']) or value
            found.setdefault(key, {})[value.casefold()] = value
    # Existing, bound source prose is evidence too; preserve conflicting observations.
    snippets=[('title',raw.get('title','')),('description',raw.get('description') or raw.get('productDescription',''))]
    snippets.extend((label,v) for _,label,v in details if norm_key(label)=='assemblyinstructionsdescription')
    bullets=raw.get('features') or raw.get('bulletPoints') or []
    snippets.extend((f'features[{i}]',v) for i,v in enumerate(bullets if isinstance(bullets,list) else [bullets]))
    proof, denied = {}, {}
    rules = (
        ('occasion_type','Wedding',r'\b(?:ideal|suitable)\s+for\s+weddings?\b|\bapplicable\s+to\s+weddings?\b'),
        ('included_component','User Manual',r'\b(?:\d+\s*x\s*(?:instruction(?:s| manual)?|user guide)|included (?:guidebook|instruction manual)|instructions well-packed)\b'),
        ('mounting_type','Floor Mount',r'\b(?:free[- ]?standing|floor cabinet|floor[- ]mount(?:ed)?)\b'),
        ('mounting_type','Wall Mount',r'\bwall[- ]mount(?:ed)?\b(?!\s+or\s+(?!recessed\b))'),
        ('special_feature1','Anti-Tipping',r'\banti[- ](?:toppling|tipping) (?:kit|device)\b'),
        ('special_feature1','No Box Spring Needed',r'\bno box spring (?:is )?(?:needed|required)\b'),
        ('finish_type','Painted',r'\b(?:painted finish|safe painting)\b'),
        ('construction_type','MDF Board Construction',r'\bconstructed (?:with|from) (?:high[- ]quality |sturdy )?MDF board\b'),
        ('assembly_required','Yes',r'\brequires?\s+(?:some\s+)?assembly\b|\bassembly\s+(?:is\s+)?(?:needed|required)\b|\b(?:easy|simple|detailed)\s+assembly\b|\bfor\s+assembly\b'),
    )
    if cabinet:
        rules += (
            ('door_style','Glass Front',r'(?<=\bcabinet has )(?:an? )?(?:tempered )?glass (?:doors?|front)\b|'
                r'(?<=\bcabinet with )(?:an? )?(?:tempered )?glass (?:doors?|front)\b|'
                r'(?<=\bno )(?:tempered )?glass (?:doors?|front)\b|'
                r'\btempered glass of this mirrored (?:medicine |bathroom )?cabinet\b[^.;]{0,130}\b(?:HD imaging|reflection)\b'),
            ('included_component','Shelves',r'\b(?:there (?:is|are)|it includes|cabinet includes)\s+(?:an?\s+)?'
                r'(?:(?:\d+-level|adjustable|removable|interior|fixed)\s+){0,3}shel(?:f|ves)\s+(?:behind (?:the )?doors?|inside (?:the )?cabinet)\b'),
        )
    def observe(key, value, field, quote, *, negated=False):
        target = denied if negated else found
        target.setdefault(key,{})[value.casefold()] = value
        proof.setdefault(key,[]).append({'field':field,'quote':quote,'value':value,'negated':negated})
    for field,value in snippets:
        text=re.sub(r'(?<=[a-z])(?=[A-Z][a-z])',' ',clean_text(value))
        for clause in re.split(r'[.;!?\n]|\b(?:but|however|whereas)\b',text,flags=re.I):
            assembly_no=r'\b(?:does\s+not|do\s+not|doesn[’\x27]t|never)\s+require\s+(?:any\s+)?assembly\b|\b(?:no|without)\s+assembly(?:\s+(?:is\s+)?(?:needed|required))?\b|\bassembly\s+(?:(?:is|was)\s+)?(?:not|never)\s+(?:needed|required)\b'
            for match in re.finditer(assembly_no,clause,re.I):
                observe('assembly_required','No',field,clause.strip())
            for key,canonical,pattern in rules:
                segment=re.sub(assembly_no,' ',clause,flags=re.I) if key=='assembly_required' else clause
                for match in re.finditer(pattern,segment,re.I):
                    before=re.split(r',|\band (?:it|the|this|includes?|features?|comes|is|has)\b',segment[:match.start()],flags=re.I)[-1]
                    after=segment[match.end():]
                    negative=bool(re.search(r"\b(?:no|non|not(?!\s+only\b)|without|never|neither|nor|excluding|lacks?|doesn['’]t|isn['’]t)\b"
                        r"(?:[\s-]+(?:a|an|the|any|be|been|being|come|comes|include[ds]?|feature[ds]?|have|has|supplied|provided|equipped|sold|designed|with|as|fully|actually))*[\s-]*$",before,re.I)
                        or re.match(r"\s*(?:[,(-]\s*)?(?:(?:is|are|was)\s+)?(?:not\s+(?:included|provided|supplied|supported)|sold separately|not supplied)\b",after,re.I))
                    observe(key,canonical,field,clause.strip(),negated=negative)
    if cabinet and not found.get('construction_type'):
        frames = {re.sub(r'\baluminium\b','aluminum',value,flags=re.I).casefold(): (label,value)
                  for _,label,value in details if norm_key(label) in {'framematerial','framematerialtype'} and value}
        if len(frames)==1 and frames.keys()<={'aluminum','engineered wood'}:
            frame,(label,original) = next(iter(frames.items()))
            observe('construction_type',frame.title()+' Frame',label,original)
    door_styles = found.get('door_style', {})
    if 'glass front' in door_styles and 'glass front' not in denied.get('door_style',{}):
        # A count is a number-of-doors fact, not evidence against the front material.
        for style in list(door_styles):
            if all(re.fullmatch(r'(?:single|double|one|two|[12]) doors?',part.strip()) for part in style.split(',')):
                del door_styles[style]
    conflicts = {key:list(values.values()) for key,values in found.items() if len(values)>1 and key!='included_component'}
    for key,values in denied.items():
        for token,canonical in values.items():
            if token in found.get(key,{}):
                conflicts[key]=list(dict.fromkeys([*found[key].values(),'Excluded: '+canonical]))
    result={key:next(iter(values.values())) for key,values in found.items() if len(values)==1 and key not in conflicts}
    if len(found.get('included_component', {}))>1 and 'included_component' not in conflicts:
        result['included_component'] = list(found['included_component'].values())
    if proof:result['_source_field_evidence']=proof
    if family.get('category_id') == 'artificial_tree':
        from .product_family import effective_product_facts
        from products.generic_extractors import usage_environment
        facts = effective_product_facts(child)
        environment = usage_environment(facts.get('indoor_outdoor', ''))
        if environment and 'recommended_uses' not in conflicts:
            observed = usage_environment(result.get('recommended_uses',''))
            if observed and observed != environment:
                conflicts['recommended_uses'] = [observed, environment]
                result.pop('recommended_uses')
            else:
                result['recommended_uses'] = observed or environment
        # This template column asks about CARB, not general electrical certification.
        materials = [part.strip() for part in re.split(r'[,;/&]|\band\b', str(facts.get('material', '')).casefold()) if part.strip()]
        if (materials and set(materials) <= {'pvc','polyvinyl chloride','pe','polyethylene','metal','iron','steel','plastic'}
                and not result.get('required_product_compliance_certificate')):
            result['required_product_compliance_certificate'] = 'Not Applicable'
    if conflicts:
        result['_source_field_conflicts'] = conflicts
    return result


def template_dimensions_from_facts(facts: dict[str, Any], *, category_id: str = "") -> dict[str, str]:
    dimensions: dict[str, str] = {}
    keys_by_alias = {
        "length": ("length", "item_length"),
        "width": ("width", "item_width"),
        "height": ("height", "item_height"),
        "item_depth": ("item_depth", "depth"),
        "item_weight": ("item_weight", "weight"),
    }
    # Length is never silently renamed depth because the product is a cabinet.
    axes=dimension_axes(_first(facts,'dimensions','product_dimensions','item_dimensions','overall_dimensions'))
    for alias, keys in keys_by_alias.items():
        value = _first(facts, *keys) or axes.get(alias,'')
        if value:
            unit = _first(facts, *(f"{key}_unit" for key in keys))
            parsed = extract_measurements(value)
            if not parsed and not unit and alias in axes:
                measured=extract_measurements(axes[alias])
                if len(measured)==1 and _clean_dimension_number(value)==_clean_dimension_number(measured[0]['number']):
                    value=axes[alias];parsed=measured
            separate = extract_measurements('1 ' + unit) if unit else []
            if parsed and separate and parsed[0]['unit'] != separate[0]['unit']:
                raise ValueError(f'Conflicting explicit units for {alias}: {parsed[0]["unit"]} and {separate[0]["unit"]}')
            display = us_measurement_text(value if parsed else f"{value} {unit}")
            parsed = extract_measurements(display)
            if len(parsed) == 1:
                row = parsed[0]
                number, label = row['number'], row['unit']
                if label == 'ft':
                    number, label = str(float(row['canonical_value']) / 25.4), 'in'
                elif label == 'in' and '/' in number:
                    number = str(float(row['canonical_value']) / 25.4)
                dimensions[alias] = _clean_dimension_number(number)
                dimensions[f"{alias}_unit"] = {'in': 'Inches', 'lb': 'Pounds', 'oz': 'Ounces'}.get(label, label)
            else:
                dimensions[alias] = str(value)
    return dimensions


def color_map_value(color: Any, *, category_id: str = "", allowed=()) -> str:
    text = normalize_text(color).casefold()
    if not text:
        return ""
    for value in allowed:
        if value.casefold() == text or text == 'gray' and value.casefold() == 'grey':
            return value
    colors=[]
    for token, value in (
        ("black", "Black"),
        ("white", "White"),
        ("gray", "Gray"),
        ("grey", "Gray"),
        ("brown", "Brown"),
        ("caramel", "Brown"),
        ("green", "Green"),
        ("blue", "Blue"),
        ("red", "Red"),
        ("pink", "Pink"),
        ("beige", "Beige"),
        ("natural", "Natural"),
        ("gold", "Gold"),
        ("silver", "Silver"),
        ("clear", "Clear"),
    ):
        if re.search(r'\b'+re.escape(token)+r'\b',text) and value not in colors:
            colors.append(value)
    return 'Multicolor' if len(colors)>1 else colors[0] if colors else ''


def repeated_attribute_values(value, allowed, alias):
    """Tile each complete positive phrase with the current column's vocabulary."""
    if not value or not allowed:
        return [value] if value else []
    text = ', '.join(map(str, value)) if isinstance(value, (list,tuple)) else str(value)
    if re.search(r"\b(?:no|not|without|excluding|except|pending|free|or)\b", text, re.I):
        return [text]
    names = {s.casefold():s for s in allowed}
    if alias=='included_component':
        from .template_field_plan import _known_enum_value
        for term in ('User Manual','Installation Manual','Instruction Manual','Instructions','Guidebook','User Guide'):
            equivalent=_known_enum_value(alias,term,allowed)
            if equivalent:names[term.casefold()]=equivalent
    equivalents = {
        'included_component': {'gloves':'Protective Glove','protective gloves':'Protective Glove',
                               'user guide':'Instruction Manual','user manual':'Instruction Manual'},
        'material': {'pvc':'Polyvinyl Chloride','pe':'Polyethylene'},
        'recommended_uses': {'indoor use':'Indoor','outdoor use':'Outdoor'},
    }
    names.update({key:val for key,val in equivalents.get(alias,{}).items() if val in allowed})
    pattern = re.compile('(?:'+'|'.join(re.escape(key) for key in sorted(names,key=len,reverse=True))+r')(?=\s|$)')
    accepted, unmatched = [], []
    for chunk in re.split(r'\s*(?:[,;/&]|\band\b)\s*', text, flags=re.I):
        part = chunk.strip().casefold()
        if alias == 'included_component':
            part = re.sub(r'^\d+\s*(?:x\s+|pairs? of\s+)?', '', part)
        matches = []
        while part:
            match = pattern.match(part)
            if not match:
                break
            matches.append(names[match.group()])
            part = part[match.end():].strip()
        if part:
            unmatched.append(chunk)
        else:
            accepted.extend(matches)
    return list(dict.fromkeys([*accepted,*unmatched]))


def light_color_value(category_id: str, attributes: dict[str, Any]) -> str:
    for key in ("light_color", "lighting_color", "light_colour"):
        value = attributes.get(key)
        if value:
            return str(value)
    return ""  # Missing lighting evidence is not proof of non-applicability.


def _first(values: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = values.get(key)
        if value not in (None, "", [], {}):
            return str(value)
    return ""


def _clean_dimension_number(value: Any) -> str:
    text = str(value or "").strip()
    return text[:-2] if text.endswith(".0") else text
