from __future__ import annotations
import re
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Any
from .asset_manager import download_artifacts_current, read_download_manifest
from .image_pixel_evidence import inspect_image_pixel_evidence, PIXEL_EVIDENCE_VERSION, has_edge_scale
from .image_role_ocr import PADDLEOCR_RECEIPTS, diagram_caption_lines, ocr_evidence_for_image
from .io import read_json, file_sha256, read_jsonl, write_jsonl
from .plugin import ProductPlugin
from .paths import resolve_job_owned_path
from .product_family import read_product_family
from .run_scope import ensure_run_scope, read_run_scope, row_in_scope
from .status import input_revision_id, logical_task_id
from .text_evidence import extract_measurements
from .visual_semantics import source_fact_records
FINAL_SOURCE_INTENT_SCHEMA_VERSION = "final-source-intent-v2"
FINAL_SOURCE_INTENT_ARTIFACT = "final_source_intents_v2.jsonl"
FINAL_SOURCE_INTENT_POLICY_VERSION = "final-source-intent-policy-v43-source-framing"
SOURCE_INTENT_REVIEW_SCHEMA_VERSION = "source-intent-review-v2"
SOURCE_INTENT_REVIEW_ARTIFACT = "source_intent_reviews_v2.jsonl"
SOURCE_INTENT_REVIEW_ROLES = frozenset({"main", "scene", "func", "size", "reference_only", "excluded_wrong_variant"})
PLANNING_SOURCE_ROLES = frozenset({"main", "scene", "func", "size", "reference_only"})
STORAGE_REPLACEMENT_INTENT = 'show storage using a structurally consistent photograph'
_DIMENSION_WORD = re.compile(r"\b(dimensions?|size|length|width|height|depth)\b", re.I)
_CHART_UNIT = r'(?:in(?:ch(?:es)?)?|cm|mm|ft|feet|centimet(?:er|re)s?|millimet(?:er|re)s?)'
_CHART_HEADING = re.compile(r'^(?:(?:(?:[a-z][a-z-]*\s+){1,4}(?:dimensions|measurements)|(?:(?:overall|product|item|assembled|bed|frame|mattress|twin(?: xl)?|full|queen|king)\s+)*'
                            r'(?:size|dim(?:ension)?s?|measurements?))(?:\s+(?:chart|diagram|guide|information))?|units?)'
                            rf'(?:[\s:.(\[-]+(?:in\s+)?{_CHART_UNIT})?[\s:.)\]-]*$',re.I)
_CLEARANCE_TITLE = re.compile(r'\b(?:under[- ]\w+(?:[- ]storage)?[- ](?:space|gap|clearance)|(?:floor|ground|overhead|vertical|horizontal)[- ]clearance)\b', re.I)
_AXIS_WORD = re.compile(r"\b(length|width|height|depth|diameter|thickness)\b", re.I)
_OCR_INCH_VALUE = r'(\d+(?:\.\d+)?)\s*(?:"|″|\^\{\s*\\prime\s*\\prime\s*\})'
_OCR_DIMENSION_TUPLE = re.compile(
    r"\s*(?:\$\$\s*)?" + r"\s*(?:[xX×]|\\times)\s*".join([_OCR_INCH_VALUE]*3) + r"\s*(?:\$\$)?\s*"
)
_OCR_SUBSCRIPT_LENGTH = re.compile(
    r'(?<=\d)\s*(?P<math>\${1,2})\s*_\s*(?P<brace>\{)?\s*'
    r'(?P<unit>feet|foot|ft|inches|inch|in|(?:centi|milli)?meters?|cm|mm|m)'
    r'\s*(?(brace)\})\s*(?P=math)(?!\$)', re.I,
)
_WORD = re.compile(r"[A-Za-z]{3,}")
_OCR_LAYOUT_TABLE = re.compile(r'\\begin\{(?:array|tabular|[pbvBV]?matrix)\}')
_SOURCE_EXCLUSION = re.compile(r"\b(?:not (?:included|supplied)|sold separately|directly (?:insert|plant)|insert into your)\b", re.I)


class FinalSourceIntentError(RuntimeError):
    pass


class SourceIntentPolicyStale(FinalSourceIntentError):
    """The captured pixels can be classified again with the current rules."""


class SourceRoleReviewPending(FinalSourceIntentError):
    """A SHA-bound role decision is newer than its local classification."""
    def __init__(self,child,index,review_fingerprint):
        super().__init__(f"FinalSourceIntentV2 has not applied current source review: {child}/{index}")
        self.review_fingerprint=review_fingerprint


def build_final_source_intents(*, job_dir: str | Path, plugin: ProductPlugin, workers: int = 0, limit: int = 0,
                               deadline_monotonic: float | None = None, work_children: tuple[str, ...] = (),
                               allow_ocr_submit: bool = True) -> dict[str, Any]:
    """Build one immutable, final role decision for every scoped downloaded source."""
    job = Path(job_dir).resolve()
    ensure_run_scope(job_dir=job, limit=limit)
    from .run_scope import execution_children
    selected=execution_children(job,work_children)
    downloads_current, download_issues = download_artifacts_current(job,children=selected)
    if not downloads_current:
        raise FinalSourceIntentError(
            "DownloadManifestV2 is not current for classification: "
            + "; ".join(download_issues[:5])
        )
    scope = read_run_scope(job)
    downloads = [
        row
        for row in read_download_manifest(job)["rows"]
        if row.get('status') == 'ok' and row_in_scope(job,row,scope=scope) and row.get('child') in selected
    ]
    artifact = resolve_job_owned_path(job, job / "reports" / FINAL_SOURCE_INTENT_ARTIFACT)
    previous=read_jsonl(artifact) if artifact.is_file() else []
    prior_ocr={(r['child'],r['source_index'],r['source_sha256']):r['ocr_evidence'] for r in previous
               if isinstance(r,dict) and r.get('child') in selected and
               (not allow_ocr_submit or any(r.get('ocr_evidence',{}).get(k) for k in ('job_id','next_read','unknown_receipt')))}
    text_roles=set()
    readable=set()
    if any(r.get('terminal') for r in prior_ocr.values()):
        from .required_role_policy import required_role_policy
        text_roles={role for role in ('func','size') if required_role_policy(plugin).counts.get(role,0)}
        current_sources={(d['child'],d['source_sha256']) for d in downloads}
        readable={(r['child'],r['role']) for r in previous if isinstance(r,dict) and
                  (r.get('child'),r.get('source_sha256')) in current_sources and r.get('ocr_evidence',{}).get('available')
                  and (r.get('claims') or r.get('measurements'))}
    source_reviews = _current_source_intent_reviews(job, downloads)
    family = read_product_family(job, source_snapshot=True)
    children = {str(row["asin"]): row for row in family["family"]["children"]}

    # Resolve and create the shared directory before Windows workers can race
    # to resolve partially created paths with different namespace prefixes.
    receipt_root = None
    if downloads:
        try:
            directory = resolve_job_owned_path(job, PADDLEOCR_RECEIPTS)
            directory.mkdir(parents=True, exist_ok=True)
            receipt_root = directory
        except (OSError, ValueError):
            pass  # OCR records the unavailable directory on each source.

    def classify(download):
        asin = str(download["child"])
        key = (asin, _source_index(download), download["source_sha256"])
        try:
            return asin, _prepare_source(job, plugin, download, children[asin],
                                         source_reviews.get(key), receipt_root, deadline_monotonic, original=prior_ocr.get(key),
                                         transcription=(None if allow_ocr_submit else prior_ocr.get(key) or
                                                        {'available':False,'lines':[],'error':'Awaiting original transcription','job_id':''}),
                                         allow_submit=allow_ocr_submit,
                                         replace_failed=any((asin,role) not in readable for role in text_roles))
        except (OSError, ValueError, FinalSourceIntentError) as exc:
            return asin, {"final_row": _failure_row(plugin, download, exc)}

    prepared_by_child: dict[str, list[dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(4, workers or 4))) as pool:
        for asin, prepared in pool.map(classify, downloads):
            prepared_by_child.setdefault(asin, []).append(prepared)
    rows: list[dict[str, Any]] = []
    for child in sorted(prepared_by_child):
        rows.extend(_finalize_child(prepared_by_child[child]))
    for row in rows:
        previous_result=prior_ocr.get((row['child'],row['source_index'],row['source_sha256']),{})
        if previous_result.get('job_id')==row['ocr_evidence'].get('job_id'):
            for field in ('pending_roles','dispatched_roles','requested_for','requested_regions','whole_image_job_id'):
                if previous_result.get(field):row['ocr_evidence'].setdefault(field,previous_result[field])
    active_rows=list(rows)
    rows.extend(row for row in previous if not isinstance(row,dict) or str(row.get('child') or '') not in selected)
    rows.sort(key=lambda row: (str(row.get('child') or ''), row.get('source_index') if type(row.get('source_index')) is int else -1)
              if isinstance(row,dict) else ('',-1))
    write_jsonl(artifact, rows, activation=True)
    persisted = read_jsonl(artifact)
    if len(persisted) != len(rows):
        raise FinalSourceIntentError("FinalSourceIntentV2 write verification changed the source inventory")
    for row in (r for r in persisted if isinstance(r,dict) and isinstance(r.get('child'),str) and r['child'] in selected):
        _validate_row(row)
    usable_children = {row['child'] for row in active_rows if row['role'] in {'main', 'scene', 'func', 'size'}}
    reviews = [row for row in active_rows if row['role'] == 'review_required']
    return {
        "schema_version": FINAL_SOURCE_INTENT_SCHEMA_VERSION,
        "tasks": active_rows,
        "reviews": reviews,
        "failures": [_stage_failure(row) for row in active_rows if row['status'] == 'failed'
                     or row['role'] == 'review_required' and row['child'] not in usable_children],
    }


def read_final_source_intents(job_dir: str | Path, *, plugin: ProductPlugin | None = None,
                              require_current: bool = True, children: set[str] | None = None,
                              source_keys: set[tuple[str,int]] | None = None,
                              dimension_evidence_only: bool = False) -> list[dict[str, Any]]:
    job = Path(job_dir).resolve()
    artifact = resolve_job_owned_path(job, job / "reports" / FINAL_SOURCE_INTENT_ARTIFACT)
    if not artifact.is_file():
        raise FinalSourceIntentError(f"Current FinalSourceIntentV2 artifact is missing: {artifact}")
    try:
        rows = read_jsonl(artifact)
        family = read_product_family(job, source_snapshot=True)
        scope = read_run_scope(job, family=family)
        downloads = {
            (str(row.get("child") or ""), _source_index(row)): row
            for row in read_download_manifest(job)["rows"]
            if row.get("status") == "ok" and (children is None or row.get('child') in children)
            and (source_keys is None or (row.get('child'),_source_index(row)) in source_keys)
            and row_in_scope(job, row, scope=scope)
        }
        reviews = _current_source_intent_reviews(job, list(downloads.values())) if dimension_evidence_only else {}
    except (OSError, ValueError, RuntimeError):
        if dimension_evidence_only:
            return []
        raise
    actual: set[tuple[str, int]] = set()
    by_key: dict[tuple[str, int], dict[str, Any]] = {}
    dimension_rows = {}
    child_facts = {
        str(child["asin"]): source_fact_records(child)
        for child in family["family"]["children"]
        if children is None or child['asin'] in children
    } if require_current else {}
    fact_revisions = {asin: input_revision_id(facts) for asin, facts in child_facts.items()}
    for row in rows:
        if children is not None and (not isinstance(row, dict) or not isinstance(row.get('child'), str) or row['child'] not in children):
            continue
        if source_keys is not None and (not isinstance(row, dict) or not isinstance(row.get('child'), str)
                or type(row.get('source_index')) is not int or (row['child'], row['source_index']) not in source_keys):
            continue
        if dimension_evidence_only and (
            not isinstance(row, dict) or row.get('status') != 'success' or row.get('role') not in {'size', 'func', 'reference_only'}
            or not isinstance(row.get('ocr_evidence'),dict) or not row['ocr_evidence'].get('lines')
        ):
            continue
        try:
            _validate_row(row)
        except FinalSourceIntentError:
            if dimension_evidence_only:
                continue
            raise
        if plugin is not None and row.get("category_id") != plugin.category_id:
            raise FinalSourceIntentError("FinalSourceIntentV2 category does not match active plugin")
        key = (str(row["child"]), int(row["source_index"]))
        if key in actual:
            if dimension_evidence_only:
                dimension_rows.pop(key, None)
                continue
            raise FinalSourceIntentError(f"Duplicate FinalSourceIntentV2 row: {key[0]}/{key[1]}")
        actual.add(key)
        by_key[key] = row
        if not require_current:
            continue
        download = downloads.get(key)
        try:
            source = _job_path(job, row.get("source_path"))
            source_sha = file_sha256(source) if source and source.is_file() else ''
        except (OSError,FinalSourceIntentError):
            if dimension_evidence_only:continue
            raise
        expected_sha = str((download or {}).get("source_sha256") or "")
        visual = row["visual_evidence"]
        issue = ''
        if row['status'] == 'success' and visual.get("child_facts_revision_id") != fact_revisions.get(key[0]):
            issue = 'Local source evidence has stale child facts'
        elif download is None or not source_sha:
            issue = 'FinalSourceIntentV2 has no current download'
        elif row.get("source_sha256") != expected_sha or source_sha != expected_sha:
            issue = 'Source image SHA changed'
        elif row.get("input_revision_id") != _semantic_revision(row):
            issue = 'FinalSourceIntentV2 semantic revision changed'
        elif (row.get('role')=='func' and not row['measurements'] and not visual.get('review_fingerprint')
              and _unbound_photo_text(row['signals'],row['ocr_evidence'],row['trusted_text'],child_facts[key[0]])):
            issue = 'Unlocated photograph text needs current source classification'
        elif row['status'] == 'success' and (row['role'] in PLANNING_SOURCE_ROLES or row['classification_reason'].startswith('configuration_conflict: ')):
            conflict = _cabinet_configuration_conflict(row['category_id'], row['ocr_evidence'].get('lines', ()), child_facts[key[0]],
                                                       row['ocr_evidence'].get('text_positions', ()))
            if bool(conflict) != (row['role'] == 'excluded_wrong_variant'):
                issue = 'Source configuration must be classified against its sold product'
        if dimension_evidence_only:
            from .image_role_ocr import source_transcription_matches
            review = reviews.get((*key, expected_sha))
            if (not issue and visual.get('review_fingerprint', '') == (review or {}).get('review_fingerprint', '')
                    and source_transcription_matches(job, row)):
                dimension_rows[key] = row
        elif issue:
            raise FinalSourceIntentError(f"{issue}: {key[0]}/{key[1]}")
    if dimension_evidence_only:
        return list(dimension_rows.values())
    consumed_actual = {key for key in actual if children is None or key[0] in children}
    consumed_downloads = {key for key in downloads if children is None or key[0] in children}
    if require_current and source_keys is not None:
        if not source_keys <= consumed_actual & consumed_downloads:
            raise FinalSourceIntentError('A selected role has a missing source classification or download')
        consumed_actual &= source_keys
        consumed_downloads &= source_keys
    if require_current and consumed_actual != consumed_downloads:
        missing = sorted(consumed_downloads - consumed_actual)[:5]
        extra = sorted(consumed_actual - consumed_downloads)[:5]
        raise FinalSourceIntentError(f"FinalSourceIntentV2 inventory mismatch: missing={missing}, extra={extra}")
    if require_current:
        reviews = _current_source_intent_reviews(job, list(downloads.values()))
        for (child, source_index, _sha), review in reviews.items():
            if children is not None and child not in children:continue
            if source_keys is not None and (child,source_index) not in source_keys:continue
            row = by_key.get((child, source_index), {})
            if row.get("status") == "failed":
                continue
            if (
                row.get("role") != review.get("role")
                or str(review.get("review_fingerprint") or "") not in str(row.get("classification_reason") or "")
            ):
                raise SourceRoleReviewPending(child,source_index,review['review_fingerprint'])
        reviewed_keys = {(child, source_index) for child, source_index, _sha in reviews}
        stale_embedded = [
            key for key, row in by_key.items()
            if str(row.get("classification_reason") or "").startswith("human_source_role_review=")
            and key not in reviewed_keys and key in consumed_actual
        ]
        if stale_embedded:
            raise FinalSourceIntentError(
                f"FinalSourceIntentV2 contains stale source review: {stale_embedded[0][0]}/{stale_embedded[0][1]}"
            )
    return list(by_key.values())


def record_source_intent_review(
    job_dir: str | Path, *, child: str, source_index: int, role: str, reason: str,
    expected_source_sha256: str = '',
) -> dict[str, Any]:
    """Record SHA-bound human evidence consumed by FinalSourceIntentV2."""
    from .status import job_run_lock
    with job_run_lock(job_dir):
        job = Path(job_dir).resolve()
        role = str(role or "").strip().lower()
        reason = " ".join(str(reason or "").split())
        if role not in SOURCE_INTENT_REVIEW_ROLES:
            raise FinalSourceIntentError(
                f"Source review role must be one of {sorted(SOURCE_INTENT_REVIEW_ROLES)}"
            )
        if not reason:
            raise FinalSourceIntentError("Source review requires a reason")
        ensure_run_scope(job_dir=job)
        download = next(
            (
                row for row in read_download_manifest(job)["rows"]
                if row.get("status") == "ok"
                and row_in_scope(job, row)
                and str(row.get("child") or "") == str(child)
                and _source_index(row) == int(source_index)
            ),
            None,
        )
        if not isinstance(download, dict):
            raise FinalSourceIntentError(f"Current downloaded source not found: {child}/{source_index}")
        if expected_source_sha256 and download.get('source_sha256')!=expected_source_sha256:
            raise FinalSourceIntentError('Source pixels changed since review; refresh the evidence')
        # A gallery has one primary photo and may have multiple distinct dimension diagrams.
        existing_reviews = _current_source_intent_reviews(job, read_download_manifest(job)["rows"])
        proposed_key = (str(child), int(source_index), str(download.get("source_sha256") or ""))
        for key, current_row in existing_reviews.items():
            if key == proposed_key:
                continue
            if key[0] == str(child) and current_row.get("role") == role and role == "main":
                raise FinalSourceIntentError(f"Child already has a current {role} review: {child}/{key[1]}")
        source_sha = str(download.get("source_sha256") or "")
        row = {
            "schema_version": SOURCE_INTENT_REVIEW_SCHEMA_VERSION,
            "child": str(child),
            "source_index": int(source_index),
            "source_sha256": source_sha,
            "role": role,
            "reason": reason[:300],
        }
        row["review_fingerprint"] = input_revision_id(row)
        path = resolve_job_owned_path(job, job / "reports" / SOURCE_INTENT_REVIEW_ARTIFACT)
        existing = read_jsonl(path) if path.is_file() else []
        current = [
            item for item in existing
            if isinstance(item, dict)
            and not (
                str(item.get("child") or "") == str(child)
                and int(item.get("source_index") or 0) == int(source_index)
            )
        ]
        write_jsonl(path, [*current, row], activation=True)
        return row


def selected_task_source_intents(
    job_dir: str | Path, *, plugin: ProductPlugin, child: str = "", children: set[str] | None = None, source_keys=None, include_excluded=False,
) -> list[dict[str, Any]]:
    """Return registered sources, including rows awaiting local source review."""
    return [row for row in read_final_source_intents(job_dir, plugin=plugin, require_current=True, children={child} if child else children,source_keys=source_keys)
            if (include_excluded or row.get('role') != 'excluded_wrong_variant')
            and (not child or str(row.get('child') or '') == str(child))]


def _current_source_intent_reviews(
    job: Path, downloads: list[dict[str, Any]],
) -> dict[tuple[str, int, str], dict[str, Any]]:
    path = resolve_job_owned_path(job, job / "reports" / SOURCE_INTENT_REVIEW_ARTIFACT)
    if not path.is_file():
        return {}
    current_downloads = {
        (
            str(row.get("child") or ""),
            _source_index(row),
            str(row.get("source_sha256") or ""),
        )
        for row in downloads
    }
    decisions: dict[tuple[str, int, str], dict[str, Any]] = {}
    current_children = {key[0] for key in current_downloads}
    for row in read_jsonl(path):
        if isinstance(row,dict) and isinstance(row.get('child'),str):
            if row['child'] not in current_children:
                continue
            if type(row.get('source_index')) is int and isinstance(row.get('source_sha256'),str) and (
                    row['child'],row['source_index'],row['source_sha256']) not in current_downloads:
                continue
        if not isinstance(row, dict) or set(row) != {
            "schema_version", "child", "source_index", "source_sha256",
            "role", "reason", "review_fingerprint",
        }:
            raise FinalSourceIntentError("Invalid source intent review row")
        fingerprint = str(row.get("review_fingerprint") or "")
        payload = {key: value for key, value in row.items() if key != "review_fingerprint"}
        if (
            row.get("schema_version") != SOURCE_INTENT_REVIEW_SCHEMA_VERSION
            or row.get("role") not in SOURCE_INTENT_REVIEW_ROLES
            or not str(row.get("reason") or "").strip()
            or fingerprint != input_revision_id(payload)
        ):
            raise FinalSourceIntentError("Invalid source intent review contract")
        key = (
            str(row.get("child") or ""),
            int(row.get("source_index") or 0),
            str(row.get("source_sha256") or ""),
        )
        if key not in current_downloads:
            continue
        if key in decisions:
            raise FinalSourceIntentError(
                f"Duplicate current source intent review: {key[0]}/{key[1]}"
            )
        decisions[key] = row
    return decisions


def final_source_intents_current(job_dir: str | Path, plugin: ProductPlugin,
                                 limit: int = 0, *, children: set[str] | None = None, source_keys=None) -> tuple[bool, list[str]]:
    del limit
    try:
        rows = read_final_source_intents(job_dir, plugin=plugin, require_current=True, children=children,source_keys=source_keys)
        if not rows:
            return False, ["FinalSourceIntentV2 has no scoped source rows"]
        # A full classify pass refreshes the pixel heuristic. A scoped edit already
        # verifies the exact bytes and cited facts of its frozen original references.
        if source_keys is None and any(r.get('status')=='success' and (
                r.get('signals',{}).get('version')!=PIXEL_EVIDENCE_VERSION or
                r['role']=='scene' and _empty_ruler_crop(r['signals'],r.get('ocr_evidence',{}))) for r in rows):
            return False, ['Local source classification changed for the selected gallery']
        for row in rows if source_keys is None else ():
            ocr=row.get('ocr_evidence',{});lines=ocr.get('lines',[])
            if row.get('status')!='success' or (row.get('visual_evidence') or {}).get('review_fingerprint'):
                continue
            marks=row.get('measurements',[])
            pixels=row.get('signals',{})
            if (row['role']=='func' and not marks and not pixels.get('demonstration_regions')
                    and _unmeasured_dimension_original(pixels,ocr,
                        any(_CHART_HEADING.fullmatch(line.strip()) for line in row.get('trusted_text',[])[:4]),
                        [line for line in row['trusted_text'] if _source_feature_line(line)],False)):
                return False,['Ruled original needs local size classification']
            for label in {m['source_label'] for m in marks if len(_AXIS_WORD.findall(m['source_label']))>1}:
                recorded=[m for m in marks if m['source_label']==label]
                parsed=_local_measurements([label])
                if ([m['canonical_pair'] for m in recorded]==[m['canonical_pair'] for m in parsed]
                        and [m['axis_hint'] for m in recorded]!=[m['axis_hint'] for m in parsed]):
                    return False,['Original names different axes on a single OCR line']
            if (row['role']=='reference_only' and pixels.get('white_background') and not pixels.get('dimension_regions')
                    and _source_pixels(Path(job_dir)/row['source_path'],row['source_sha256']).get('capped_rulers')):
                return False,['A printed ruler on an alternate original needs local classification']
            if (row['role']=='size' and not marks and row.get('classification_reason')=='product diagram visible on original; numeric transcription unavailable'
                    and not any(s.split('_')[0]=='size' for s in ocr.get('requested_for') or ())
                    and not _unmeasured_dimension_original(pixels,ocr,ocr.get('dimension_heading') or any(
                        _CHART_HEADING.fullmatch(t.strip()) or _clearance_heading(t) for t in row.get('trusted_text',[])[:4]),
                        [c['text'] for c in row.get('claims',())],False)):
                return False,['Unmarked gallery photograph needs local role reassignment']
            if (row['role']=='size' and len(_product_spans(marks,lines,ocr.get('text_positions',[]))) < len(marks)
                    or row['role']=='func' and not marks and any('+' in line and re.search(r'\b(?:set|pack)\s*$',line,re.I)
                                                              and _local_measurements([line]) for line in lines)):
                return False, ['Source measurements need reclassification against the saved original text']
        return True, []
    except Exception as exc:
        from .io import local_read_issue
        return False, [local_read_issue(exc) or f"{type(exc).__name__}: {exc}"]
@lru_cache(maxsize=128)
def _source_pixels(path,verified_sha):
    return inspect_image_pixel_evidence(path)


def _diagram_tiles():
    return [{'box': [x, y, x + 550, y + 550], 'rotation': 0} for y in (0, 450) for x in (0, 450)]


def _clearance_heading(line):
    """A compact measurement headline describes its own span without naming an overall axis."""
    if not _CLEARANCE_TITLE.search(line):
        return False
    values = extract_measurements(line)
    return (len(values) == 1 and values[0]['kind'] == 'length_mm'
            and bool(_CLEARANCE_TITLE.fullmatch(line.replace(values[0]['raw_text'], '', 1).strip(' :–—-'))))


def _empty_ruler_crop(pixels, read):
    areas=read.get('regions') or []
    return bool(pixels.get('dimension_regions') and read.get('available') and not read.get('lines') and areas
                and not read.get('whole_image_job_id') and not any(r.get('box')==[0,0,1000,1000] for r in areas)
                and all(r.get('regions') for r in read.get('prior_reads',[])))


def _instruction_sheet(lines):
    return (len(lines)>2 and re.search(r'\b(?:use guide|assembly guide|installation guide|instructions?|steps)\s*$',lines[0],re.I)
            and not any(extract_measurements(line) for line in lines))


def _coarse_diagram_regions(read):
    # A single large paragraph can hide a second copy of the same mark.
    # Read only its intersecting tiles, once, when multiple sizes have no local position.
    if read.get('whole_image_job_id') or read.get('prior_reads') or read.get('empty_result'):return []
    if read.get('regions') and not any(r['box']==[0,0,1000,1000] for r in read['regions']):return []
    boxes={}
    for span in read.get('text_positions',[]):
        values={q['canonical_pair'] for q in extract_measurements(span['text']) if q['kind']=='length_mm'}
        if values:boxes.setdefault(tuple(span['box']),set()).update(values)
    if len(boxes)!=1:return []
    (l,t,r,b),values=next(iter(boxes.items()))
    if len(values)<3 or (r-l)*(b-t)<500000:return []
    return [tile for tile in _diagram_tiles() if tile['box'][0]<r and l<tile['box'][2]
            and tile['box'][1]<b and t<tile['box'][3] and tile not in read.get('regions',[])]


def _read_layout_text(source, pixels, receipt_root, deadline, *, original, transcription, replace_failed, settings, allow_submit):
    from .image_role_ocr import normalized_text_regions
    rulers = pixels.get('dimension_regions') or []
    captions = pixels.get('caption_regions') or []
    # A caption panel and a diagram can occupy opposite sides of the photograph.
    full_frame = {'box': [0, 0, 1000, 1000], 'rotation': 0}
    context = [full_frame] if captions else []
    # Preserve the native diagram layout. A small second view can improve faint labels.
    diagram = bool(rulers and (pixels.get('white_background') or pixels.get('capped_rulers'))
                   and not pixels.get('demonstration_regions'))
    if pixels.get('isolated_unit_labels'):
        regions=normalized_text_regions(rulers[:4])
    else:
        regions=[] if diagram or not captions else normalized_text_regions((context + rulers + captions)[:4])
    options = dict(receipt_root=receipt_root, deadline_monotonic=deadline, settings=settings)
    read = transcription
    pending = (original or {}).get('next_read') or {}
    if pending and read is None and (not allow_submit or pending['at']>time.time()):
        return dict(original)
    if read is None:
        # A completed whole read and its deferred crop are different requests.
        # Consume only the recorded region, retaining the prior evidence below.
        owner = original if original and (original.get('job_id') or original.get('unknown_receipt')) else None
        selected=(original.get('regions') or []) if owner else pending.get('regions',regions)
        read = ocr_evidence_for_image(source, **options, original=owner, replace_failed=replace_failed,
                                      regions=selected)
    lineage=('requested_for','requested_regions','whole_image_job_id','prior_reads','dimension_heading')
    read = {**{k:original[k] for k in lineage if original and k in original}, **read}
    if not read.get('available'):
        return read
    clearance = next((line for line in read['lines'][:1] if _clearance_heading(line)), '')
    heading = bool(clearance) or any(_CHART_HEADING.fullmatch(line.strip()) for line in read['lines'][:4])
    prior_regions = read.get('regions') or []
    attempted = [prior_regions, *(p['regions'] for p in read.get('prior_reads', []) if 'regions' in p)]
    if read.get('whole_image_job_id'):
        attempted.append([])
    requested = read.get('requested_regions')
    if (original or {}).get('next_read') and original.get('available') and transcription is None:
        follow=original['next_read']['regions']
        if follow in attempted:return read
    elif requested and requested not in attempted:
        follow = requested
    elif read.get('requested_for') or not heading and _instruction_sheet(read.get('lines') or []):
        return read
    elif (rulers or captions or heading) and (tiles:=_coarse_diagram_regions(read)):
        follow=normalized_text_regions(tiles)
    elif _empty_ruler_crop(pixels,read):
        follow = []
    elif (diagram or heading or read.get('chart_without_text') or
          len(rulers)>=2 and any(extract_measurements(line) for line in read['lines'])) and not any(
            m['measurement_kind']=='dimension' and m['source_label']!=clearance for m in _local_measurements(read['lines'])):
        # Recover already-paid long-strip reads through a genuinely different input.
        targeted = normalized_text_regions(((rulers or captions)[:3] if diagram or heading or read.get('chart_without_text') else []) or _diagram_tiles())
        follow = next((view for view in ([], targeted) if view not in attempted), None)
        if follow is None:
            return read
    elif (context and (pixels.get('whole_image_caption') or len(captions)>1) and prior_regions
          and full_frame not in prior_regions and not rulers and regions not in attempted):
        follow = regions
    elif (not prior_regions and len(captions)>1 and not _incidental_digits(pixels,read) and not pixels.get('isolated_product_view') and
          not any(_source_feature_line(line) or extract_measurements(line) for line in read['lines'])):
        follow = normalized_text_regions(captions[:3])
        if follow in attempted:
            return read
    else:
        return read
    if not allow_submit:
        return {**read,'next_read':{'at':0,'regions':follow,'after':read['job_id']}}
    extra = ocr_evidence_for_image(source, **options, regions=follow)
    if not extra.get('job_id') and not extra.get('unknown_receipt'):
        return {**read,**({'next_read':extra['next_read']} if extra.get('next_read') else {}),
                'region_read_error':extra.get('error') or 'Supplementary OCR acknowledgement unavailable'}
    for key in ('requested_for','requested_regions','whole_image_job_id','prior_reads'):
        if key in read:extra[key] = read[key]
    if prior_regions:
        extra['prior_reads'] = [*read.get('prior_reads', []),
                                {k: read[k] for k in ('job_id','endpoint','regions')}]
    else:
        extra['whole_image_job_id'] = read['job_id']
    if heading or read.get('dimension_heading'):extra['dimension_heading'] = True
    if read.get('chart_without_text') and not extra.get('lines'):extra['chart_without_text'] = True
    if extra.get('available'):
        return _read_layout_text(source,pixels,receipt_root,deadline,original=None,transcription=extra,
                                 replace_failed=False,settings=settings,allow_submit=False)
    return extra


def _prepare_source(job: Path, plugin: ProductPlugin, download: dict[str, Any],
                    child: dict[str, Any], review: dict[str, Any] | None,
                    receipt_root: Path | None, deadline_monotonic: float | None, *, transcription=None,
                    original=None, replace_failed=False, settings=None, allow_submit=True) -> dict[str, Any]:
    path = _relative_source_path(job, download.get("raw_path"))
    source = job / path
    sha = download["source_sha256"]
    if not source.is_file() or file_sha256(source) != sha:
        raise FinalSourceIntentError(f"Source path is invalid or changed: {path}")

    pixels = _source_pixels(source,sha)
    index = _source_index(download)
    is_photo = pixels['photo_detail'] and not pixels['white_background']
    regions = pixels.get('dimension_regions') or []
    primary_photo = (index == 0 and pixels['has_content'] and (is_photo or pixels['white_background'])
                     and not (regions or pixels['has_callout_text'] or pixels.get('cropped_detail')
                              or pixels.get('demonstration_regions') or pixels.get('framing') in {'close','separate'}))
    if review:
        role, reason = review['role'], f"human_source_role_review={review['review_fingerprint']}; {review['reason']}"
    elif primary_photo:
        if is_photo and plugin.merged_config()['image_generation']['main_image_policy']=='white_background':
            role, reason = 'scene', 'primary gallery photograph in a setting; available as an appearance reference'
        else:
            role, reason = 'main', 'primary listing gallery image and local pixel evidence'
    elif pixels.get('demonstration_regions'):
        role, reason = 'func', 'aligned instructional symbols on distinct product detail views'
    elif pixels['has_content'] and regions:
        role, reason = 'size', 'locally detected diagram annotations to transcribe'
    elif pixels['has_content'] and pixels['has_callout_text']:
        role, reason = 'func', 'locally detected printed captions to transcribe'
    elif pixels['white_background'] and (pixels['photo_detail'] or pixels.get('isolated_product_view')) and pixels['has_content']:
        role, reason = 'reference_only', ('foreground continues out of frame; use as product detail' if pixels.get('clipped_cutout')
                                         else 'alternate same-child product view on an uninterrupted white background')
    elif pixels.get('cropped_detail'):
        role, reason = 'func', 'uncaptioned close-up with multiple cropped surfaces; show the visible detail or use'
    elif is_photo:
        role, reason = 'scene', 'local photographic detail without a callout layout'
    else:
        role, reason = 'review_required', 'local evidence did not establish a source purpose'

    directed = (transcription or {}).get('requested_for') or (original or {}).get('requested_for')
    requested_graphic = any(r.split('_',1)[0] in {'size','func'} for r in directed or ())
    # A localized inscription belongs to its original, independently of where
    # that photograph will later be used. Only the graphic role may print it.
    located=bool(pixels.get('caption_regions') or regions)
    pending_read=any((original or {}).get(k) for k in ('job_id','next_read','unknown_receipt'))
    needs_text = role!='excluded_wrong_variant' and (requested_graphic or located or pending_read or
                  role in {'func','size'} and pixels['has_callout_text'])
    ocr = (_read_layout_text(source, pixels, receipt_root, deadline_monotonic, original=original,
                             transcription=transcription, replace_failed=replace_failed, settings=settings, allow_submit=allow_submit)
           if needs_text else {'available': False, 'lines': [], 'error': '', 'job_id': ''})
    ocr = {**ocr, 'requested': needs_text}
    for field in ('requested_for','whole_image_job_id','requested_regions','prior_reads'):
        if field in (original or {}) and field not in ocr:ocr[field]=original[field]
    if ocr.get('prior_reads') or ocr.get('whole_image_job_id'):
        from .image_role_ocr import combined_transcription
        ocr['lines']=combined_transcription(receipt_root or job/PADDLEOCR_RECEIPTS,sha,ocr,ocr['lines'],image=source)
    # Ignore isolated letter/number noise. Keep readable text as evidence, even
    # when neither its intended role nor its applicability can be established.
    lines = [_printed_ocr_line(line) for line in ocr['lines']
             if not re.fullmatch(r'(?:the |this )?image is too (?:blurry|blurred|unclear) to (?:read|recognize)(?: any)? text(?: content)?[.!]?',line.strip(),re.I)]
    # A maker's signature on a lifestyle photo does not describe a product function.
    attribution = {value for name, byline in zip(lines, lines[1:])
                   if re.fullmatch(r"[A-Z][A-Z0-9&.-]{2,30}", name)
                   and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", child.get('title', ''), re.I)
                   and re.fullmatch(r"by\s+[A-Z][\w&. -]+", byline)
                   for value in (name, byline)}
    if attribution:
        ocr['attribution_lines'] = sorted(attribution)
        lines = [line for line in lines if line not in attribution]
    trusted = [line for line in lines if len(_WORD.findall(line)) >= 2 or
               _OCR_DIMENSION_TUPLE.fullmatch(line) or extract_measurements(line)]
    heading = (ocr.get('dimension_heading') or any(_CHART_HEADING.fullmatch(line.strip()) for line in trusted[:4])
               or bool(trusted and _clearance_heading(trusted[0])))
    measure_lines = trusted
    positions = ocr.get("text_positions", [])
    if plugin.category_id=='bed_frame':
        from .product_family import _bed_size_names
        groups=[(i,names[0]) for i,line in enumerate(lines) if (names:=_bed_size_names(line,origin='source_image'))]
        if len({name for _,name in groups})>1:
            title_sizes=_bed_size_names(child.get('title',''),origin='title')
            measure_lines=[]
            # Keep the coordinates from the selected occurrence when two panels print identical text.
            by_text={}
            for span in positions:
                by_text.setdefault(_printed_ocr_line(span['text']), []).append(span)
            by_text={line:spans for line,spans in by_text.items() if len(spans)==lines.count(line)}
            aligned=[spans.pop(0) if (spans:=by_text.get(line)) else None for line in lines]
            positions=[]
            if len(title_sizes)==1:
                for position,(i,name) in enumerate(groups):
                    if name==title_sizes[0]:
                        end=groups[position+1][0] if position+1<len(groups) else len(lines)
                        measure_lines.extend(lines[i+1:end])
                        positions.extend(span for span in aligned[i+1:end] if span)
    facts = source_fact_records(child)
    capacity_values = {q['canonical_pair'] for field in ('product.specs.weight_capacity', 'product.specs.max_weight', 'product.specs.load_capacity')
                       for q in extract_measurements(facts.get(field, '')) if q['kind'] == 'weight_g'}
    measurements = _local_measurements(measure_lines, capacity_values=capacity_values, positions=positions,
                                       diagram=role=='size' or bool(regions))
    dimensions = [row for row in measurements if row['measurement_kind'] == 'dimension']
    feature_lines = [line for line in trusted if _source_feature_line(line)]
    # OCR can join a size caption with promotional prose. Keep the measured
    # evidence for a feature photo without promoting the rest of the line.
    nominal_caption=False
    if is_photo and not regions and not feature_lines and len(dimensions)==1:
        from .measurement_sources import title_measurements
        mark=dimensions[0]
        title=title_measurements([dict(field_path='product.title',text=facts.get('product.title',''))])
        axis=title.get(('product',mark.get('axis_hint')))
        nominal_caption=bool(axis and {q['canonical_pair'] for q,_ in axis}=={mark['canonical_pair']}
                             and mark['source_label'].strip().startswith(mark['raw_text']))

    crops=ocr.get('regions') or []
    incidental=False
    if is_photo and feature_lines:
        left,top,right,bottom=crops[0]['box'] if len(crops)==1 else (0,0,0,0)
        # Words printed inside small photographed artwork or a prop can span multiple OCR lines.
        embedded = 0 < ocr.get('embedded_text_fraction', 1) <= .02
        small_caption = (not directed and len(crops) == 1 and len(trusted) == len(feature_lines) and
                         (right-left)*(bottom-top) <= 200_000 and
                         (embedded or len(feature_lines) == 1 and top >= 500))
        mixed_diagram = not directed and bool(dimensions) and _wide_diagram_read(pixels, ocr)
        if not measurements and _unbound_photo_text(pixels,ocr,trusted,facts):
            feature_lines=[]
            incidental=True
        elif small_caption or mixed_diagram:
            # Keep a printed caption even when the catalog does not repeat it.
            captions = (diagram_caption_lines(receipt_root or job/PADDLEOCR_RECEIPTS, sha, ocr, pixels['caption_regions'])
                        if mixed_diagram else set())
            product_words = _product_words(facts)
            feature_lines = [line for line in feature_lines
                             if line in captions or product_words.intersection(_WORD.findall(line.casefold()))]
            incidental = small_caption and not feature_lines
    if needs_text and not review and not primary_photo:
        read_complete = not (ocr.get('next_read') or ocr.get('region_read_error'))
        diagram_layout = bool(pixels.get('capped_rulers') or pixels['white_background'] and regions or not is_photo and regions)
        size_citation=any(role.split('_',1)[0]=='size' for role in directed or ()) and ocr.get('regions') and not feature_lines
        edge_only = (is_photo and pixels.get('edge_candidates') and not pixels.get('capped_rulers')
                     and all(r in pixels['edge_candidates'] for r in regions) and not pixels.get('caption_regions')
                     and not pixels.get('whole_image_caption') and not pixels.get('demonstration_regions'))
        fit_labels = [line for line in trusted if re.match(r'^(?:suitable for|compatible with|fits)\s',line,re.I)
                      and extract_measurements(line) and re.search(r'\b[a-z]{3,}\s*$',line,re.I)]
        installation = fit_labels and any(re.search(r'\b(?:reserved space|recommend(?:ed)? space|mounting clearance|installation clearance)\b',line,re.I) for line in trusted)
        if attribution and is_photo and not (dimensions or feature_lines or heading or pixels.get('demonstration_regions') or pixels.get('capped_rulers')):
            role, reason = 'scene', 'same-child photograph with a maker attribution'
        elif _incidental_digits(pixels,ocr) and not (heading or size_citation or measurements or feature_lines):
            role = 'reference_only' if pixels['white_background'] else 'scene'
            reason = 'product photograph with unbound incidental digits'
        elif installation:
            # Anonymous numbers on the host furniture and installation margins do not measure the sold item.
            role, reason = 'func', 'installation and fit guide with a named host and separate clearances'
            feature_lines = list(dict.fromkeys([*fit_labels,*feature_lines]))
            measurements = [m for m in measurements if m.get('measurement_kind')=='dimension'
                            and m.get('axis_hint') and m['source_label'] not in fit_labels
                            and not re.search(r'\b(space|clearance|reserved|recommended|fits)\b',m['source_label'],re.I)]
        elif measurements and (heading or size_citation):
            role, reason = 'size', 'source-bound measurement in a dimension diagram or cited size region'
        elif pixels.get('demonstration_regions'):
            role, reason = 'func', 'aligned instructional symbols on distinct product detail views'
        elif (dimensions and feature_lines and len({m['source_label'] for m in dimensions}) == 1
              and any(re.search(r'\b(?:height|position|spacing|level)s? (?:options?|settings?|increments?)\b',line,re.I)
                      for line in feature_lines)):
            role, reason = 'func', 'adjustment demonstration with a printed interval'
        elif dimensions and (regions or len(pixels.get('studio_labels', [])) >= 2 or len({m['canonical_pair'] for m in dimensions}) >= 2):
            role, reason = 'size', 'source-bound measurement in a dimension diagram or cited size region'
        elif (edge_only and read_complete and ocr.get('available') and not (heading or size_citation or measurements or feature_lines)):
            role, reason = 'scene', 'photographic edge with a completed read and no product annotation'
        elif not measurements and _unmeasured_dimension_original(pixels,ocr,heading,feature_lines,size_citation):
            role, reason = 'size', 'product diagram visible on original; numeric transcription unavailable'
            if ocr.get('chart_without_text'):
                feature_lines=[]
        elif (ocr.get('available') and pixels.get('isolated_product_view')
                and not (heading or measurements or trusted or ocr.get('chart_without_text') or pixels.get('capped_rulers'))):
            role, reason = 'reference_only', 'alternate same-child product view without a printed measurement'
            ocr.pop('next_read',None)
        elif not measurements and (heading or size_citation or ocr.get('chart_without_text') or (diagram_layout or regions) and not feature_lines):
            role, reason = 'review_required', 'diagram evidence remains without a readable product measurement'
        elif incidental:
            role, reason = 'scene', 'photograph with isolated text unbound to the listed product'
        elif feature_lines or nominal_caption:
            role, reason = 'func', 'local callout layout with readable feature text'
        elif any(_SOURCE_EXCLUSION.search(line) for line in trusted):
            role, reason = 'reference_only', 'same-child usage or package exclusion printed in the original'
        elif not ocr['available']:
            role,reason = 'review_required','Source OCR unavailable: ' + ocr['error']
        elif (pixels.get('isolated_product_view') and not heading and not pixels.get('capped_rulers')
                and not dimensions and read_complete):
            role, reason = 'reference_only', 'alternate same-child product view on an uninterrupted white background'
        elif (is_photo and not diagram_layout and not (len(regions)>=2 and pixels.get('whole_image_caption') and not trusted)
              and not dimensions and not feature_lines and read_complete
              and (not trusted or len(pixels.get('caption_regions') or []) < 2)):
            role, reason = 'scene', 'same-child photograph; completed read found no usable product annotation'
        else:
            role,reason = 'review_required',ocr.get('region_read_error') or 'Local callout text did not establish a function or measurement'

    if role == 'size' and not (regions or review and review.get('role')=='size'):
        measurements = _local_measurements(measure_lines, capacity_values=capacity_values,
                                           positions=positions, diagram=True)
    if role == 'func':
        captions=list(dict.fromkeys([*demonstration_captions(ocr),*(line for line in lines if line not in trusted
                     and _source_feature_line(line,short_phrase=True))]))
        trusted=list(dict.fromkeys([*trusted,*captions]))
        feature_lines=list(dict.fromkeys([*feature_lines,*captions]))
    # A count such as "2 doors" can identify the pictured model without qualifying as copy.
    conflict = _cabinet_configuration_conflict(plugin.category_id, ocr['lines'], facts, ocr.get('text_positions',())) if role in PLANNING_SOURCE_ROLES else ''
    if conflict:
        role, reason = 'excluded_wrong_variant', 'configuration_conflict: ' + conflict
    return dict(plugin=plugin, download=download, path=str(path), sha=sha, index=index, role=role,
                reason=reason, review=review, facts=facts, trusted=trusted, pixels=pixels, ocr=ocr,
                measurements=measurements if role in {'func','size'} or directed or pixels.get('demonstration_regions')
                    or (located and role in PLANNING_SOURCE_ROLES and not incidental) else [], feature_lines=feature_lines)


def _incidental_digits(pixels, read):
    lines = read.get('lines') or []
    regions = read.get('regions') or []
    whole_read = not regions or read.get('whole_image_job_id') or any(r.get('box')==[0,0,1000,1000] for r in regions)
    return (read.get('available') and pixels.get('photo_detail') and lines
            and (whole_read or not pixels.get('whole_image_caption'))
            and not (pixels.get('dimension_regions') or pixels.get('capped_rulers') or pixels.get('demonstration_regions')
                     or read.get('requested_for') or read.get('dimension_heading') or read.get('chart_without_text'))
            and all(re.fullmatch(r'\s*\d+(?:[:.]\d+)*\s*', line) for line in lines))


def _configuration_statements(lines,positions):
    """Join only lines uniquely located in the same OCR block, never adjacent panels."""
    boxes={}
    for span in positions:
        if span.get('box'):
            boxes.setdefault(span['text'],set()).add(tuple(span['box']))
    blocks={}
    for i,line in enumerate(lines):
        located=boxes.get(line,())
        key=next(iter(located)) if len(located)==1 else i
        blocks.setdefault(key,[]).append(line)
    return [' '.join(block) for block in blocks.values()]


def _cabinet_configuration_conflict(category_id, lines, facts, positions=()):
    """Exclude an explicitly incompatible configuration, never infer zero drawers from a missing attribute."""
    from .product_family import whole_part_counts
    if category_id not in {'bathroom_cabinet', 'medicine_cabinet'}:
        return ''
    if re.search(r'\b(?:compare|comparison|options|collection|series|sold separately)\b',' '.join(lines),re.I):
        return ''
    parts = {part:facts.get('product.specs.number_of_'+part) for part in ('doors','drawers')}
    # A statement about both compartments contradicts a poster that names just one
    # cabinet together with a different storage mechanism.
    descriptions = [v for k,v in facts.items() if k.startswith(('product.bullets.', 'product.description'))]
    separate = any(re.search(r'\bupper and (?:a |the )?lower cabinets?\b',s,re.I) for s in descriptions)
    statements = []
    totals = {part: set() for part in ('drawer', 'door', 'cabinet')}
    for line in _configuration_statements(lines,positions):
        text=re.sub(r'\b(?:large|small)\s+(?=drawers?\b)', '', line, flags=re.I)
        counts={part:whole_part_counts(text, part+'s?') for part in totals}
        for part, values in counts.items():
            totals[part].update(values)
        if sum(bool(v) for v in counts.values()) >= 2:
            statements.append((line, counts))
    # Several configurations on one original require selection of the child's panel.
    if any(len(values) > 1 for values in totals.values()):
        return ''
    for line, counts in statements:
        for part in ('drawer','door'):
            expected = parts.get(part+'s')
            if str(expected).isdigit() and len(counts[part])==1 and int(expected)!=int(counts[part][0]):
                return f'{line} / same-child {part} count {expected}'
        if separate and counts['drawer'] and counts['cabinet']==['1']:
            return f'{line} / same-child upper and lower cabinets'
    return ''


def _printed_ocr_line(line: str) -> str:
    """Read a typeset numeric unit without changing the supplier's transcription."""
    return _OCR_SUBSCRIPT_LENGTH.sub(r' \g<unit>', line) if '$' in line else line


def _unmeasured_dimension_original(pixels,ocr,heading,features,size_citation):
    headings = [line.strip() for line in ocr.get('lines', []) if line.strip()]
    if heading and headings and all(_CHART_HEADING.fullmatch(line) for line in headings) and pixels.get('caption_layout'):
        return True
    # A lone heading above intact rulers says nothing about the untranscribed spans.
    rulers=pixels.get('capped_rulers') if isinstance(pixels.get('capped_rulers'),list) else ()
    spans=ocr.get('text_positions') or ()
    title_only=(len(headings)==len(spans)==1 and len(rulers)>=2 and
                all(isinstance(r,dict) and r.get('box') and spans[0]['box'][3] <= r['box'][1] for r in rulers))
    return (heading or title_only or ocr.get('chart_without_text') or
            not any(diagram_feature_caption(line) for line in features)) and (
                size_citation or _unread_diagram(pixels,ocr,heading))


def _unread_diagram(pixels,ocr,heading):
    rulers=pixels.get('capped_rulers')
    rulers=rulers if isinstance(rulers,list) else []
    edge_scale=has_edge_scale(rulers)
    lines=[line.strip() for line in ocr.get('lines') or ()]
    if not heading and (_instruction_sheet(lines) or len(lines)>2 and
            re.search(r'\b(?:options?|methods?)\s*$',lines[0],re.I) and not any(extract_measurements(line) for line in lines)):
        return False
    numbers_in_table=any(_OCR_LAYOUT_TABLE.search(line) and len(re.findall(r'\d+(?:\.\d+)?',line))>=2
                         for line in ocr.get('lines') or ())
    regions=pixels.get('dimension_regions') or []
    # Short horizontal or vertical strokes inside a multi-caption photo can be
    # feature pointers. Keep its text read pending until their meaning is evidenced.
    photo_pointers=(pixels.get('photo_detail') and pixels.get('whole_image_caption')
                    and len(pixels.get('caption_regions') or [])>len(rulers)
                    and not edge_scale and not ocr.get('available'))
    return bool(edge_scale or regions and (heading or ocr.get('chart_without_text') and len(regions)>1 and bool(ocr.get('regions'))
                or len(rulers)>=2 and not photo_pointers or numbers_in_table and len(pixels.get('studio_labels') or [])>=2))


def _wide_diagram_read(pixels, ocr):
    rulers, captions = pixels.get('dimension_regions'), pixels.get('caption_regions')
    views = ocr.get('regions') or []
    return bool(rulers and captions and (not views or any(region not in captions or region in rulers for region in views)))


def demonstration_captions(ocr):
    """Bind short printed labels to their actual source positions, including a single caption."""
    lines=set(ocr.get('lines') or ()) - set(ocr.get('attribution_lines') or ());items=[]
    headings={line.strip().casefold() for line in lines}
    # An anonymous sales comparison is evidence for the planner. Its columns and
    # competitor copy are not mandatory product captions.
    if 'ours' in headings and headings & {'others','theirs'}:
        return []
    token=r"(?:[A-Za-z]+\d+[A-Za-z0-9]*|[A-Za-z]{2,}|\d+[A-Za-z]{1,4}|\d+)"
    control_scale=any(re.search(r'\b(?:brightness|dimm(?:er|able|ing)|speed setting|power level|volume level)\b',line,re.I) for line in lines)
    for span in ocr.get('text_positions') or ():
        label=span.get('text','').strip();box=span.get('box')
        state_value=control_scale and re.fullmatch(r'(?:100|[1-9]?\d)\s*%',label)
        if (label not in lines or len(label)>72 or not (state_value or re.fullmatch(rf"{token}(?:[ :/&–-]+{token})*",label))
                or label.isdigit()
                or extract_measurements(label)
                or not isinstance(box,list) or len(box)!=4
                or not all(isinstance(n,(int,float)) for n in box)):continue
        x,y,r,b=box
        if re.fullmatch(r'[A-Z]{2}',label) and r-x <= 1.4*(b-y):
            continue  # Near-square icon misread as two letters, not a printed caption.
        if (0 < r-x <= 430 and 0 < b-y <= 100 and not _CHART_HEADING.fullmatch(label)
                and (len(label.split()) > 1 or not re.fullmatch(r'logo|brand|model|size|www|http',label,re.I))):
            items.append(label)
    return list(dict.fromkeys(items))


def _product_words(facts):
    text=' '.join(str(v) for k,v in facts.items() if 'fact_resolutions' not in k)
    return set(_WORD.findall(text.casefold())) - {'the','and','for','with','are','from','this'}


def _unbound_photo_text(pixels, ocr, lines, facts):
    # A page-sized OCR block locates the photograph, not a printed product caption.
    if (not lines or not pixels.get('photo_detail') or pixels.get('white_background') or
            not pixels.get('whole_image_caption') or ocr.get('regions') or
            any(pixels.get(k) for k in ('caption_regions','demonstration_regions','dimension_regions',
                                        'capped_rulers','cropped_detail','studio_labels'))):
        return False
    from .image_reference_context import valid_source_box
    for span in ocr.get('text_positions') or ():
        if not isinstance(span,dict) or not valid_source_box(span.get('box')):continue
        left,top,right,bottom=span['box']
        if right-left < 900 or bottom-top < 900:
            return False
    # Corroborate the block, not each line of a multi-line product explanation.
    return _product_words(facts).isdisjoint(_WORD.findall(' '.join(lines).casefold()))


def _source_feature_line(line,*,short_phrase=False):
    words=_WORD.findall(line)
    readable=len(words)>=2 or (short_phrase and words and re.fullmatch(r'[A-Za-z]{2,}(?:[ /-]+[A-Za-z]{2,}){1,3}[.!]?',line.strip()))
    return (bool(readable) and not _OCR_LAYOUT_TABLE.search(line) and not extract_measurements(line)
            and not _SOURCE_EXCLUSION.search(line) and not _CHART_HEADING.fullmatch(line.strip())
            and not re.search(r'\b(?:customer ratings?|verified customers?|reviews?|best seller)\b', line, re.I))


_CAPACITY_HEADING = re.compile(r'(?:(?:[A-Za-z][\w-]*[\s.]+){0,6}(?:capacity|load limit|weight limit)|max(?:imum)?[.]? (?:load|weight)|supports? up to)(?:\s+(?:of|for|per)\s+(?:[A-Za-z][\w-]*\s*){1,6})?\s*[:：-]?',re.I)


def diagram_feature_caption(text):
    """A product use or feature separate from the chart's measurements and load heading."""
    # A table cell or typesetting fragment has no independent product-use claim.
    return (not re.search(r'[|$\\{}]|\d\s*[/×x]\s*\d', text) and
            _source_feature_line(text,short_phrase=True) and not _CAPACITY_HEADING.fullmatch(text.strip()))


def _product_spans(rows, lines, positions):
    """In an unpacking diagram, exclude anonymous spans in the separately pictured shipping panel."""
    if not any(re.search(r'^\s*1[.)].*\b(?:packag\w*|carton|box|unpack\w*)\b',line,re.I) for line in lines):
        return rows
    steps = [span['box'] for span in positions if re.match(r'^\s*\d+[.)]\s+\S',span['text'])]
    weights = [span['box'] for span in positions if re.match(r'^(?:(?:gross|shipping|package)\s+)?weight\s*:',span['text'],re.I)]
    if len(steps)<2 or not weights:
        return rows
    left,top = min(s[0] for s in steps), min(s[1] for s in steps)
    right,bottom = max(s[2] for s in steps), max(s[3] for s in steps)
    # Use the side containing the packing label. A corner label alone does not
    # make the whole adjoining row and column shipping measurements.
    panels = []
    for w in weights:
        gaps = [left-w[2],w[0]-right,top-w[3],w[1]-bottom]
        gap = max(gaps)
        if gap >= 0 and gaps.count(gap) == 1:panels.append(gaps.index(gap))
    def shipping_span(row):
        box=row.get('source_box')
        if not box or row.get('axis_hint') or row['measurement_kind']!='dimension':
            return False
        outside = [box[2]<=left,box[0]>=right,box[3]<=top,box[1]>=bottom]
        return any(outside[side] for side in panels)
    return [row for row in rows if not shipping_span(row)]


def _local_measurements(lines: list[str], *, capacity_values=(), positions=(), diagram=False) -> list[dict[str, Any]]:
    """Transcribe original spans and load labels. A bare weight needs evidence of its meaning."""
    axes = dict(l='length', w='width', h='height', d='depth')
    result = []
    locations = {}
    for span in positions:
        locations.setdefault(_printed_ocr_line(span['text']), []).append(span['box'])
    lines = [_printed_ocr_line(s) for s in lines]
    # A coarse paragraph must not consume its smaller, disjoint readings.
    for label,areas in locations.items():
        if len(areas)>1 and extract_measurements(label):
            locations[label]=[a for a in areas if not any(b!=a and a[0]<=b[0] and a[1]<=b[1]
                                                            and a[2]>=b[2] and a[3]>=b[3] for b in areas)]
    boxes = [items.pop(0) if (items := locations.get(s)) else None for s in lines]
    # Whole-image and crop receipts can share one transcription line for separate printed labels.
    used = {}
    for line,box in zip(lines,boxes):
        if box:used.setdefault(line,[]).append(box)
    for line,extra in locations.items():
        if line not in used:continue
        for box in extra:
            if all(box[2]<=old[0] or old[2]<=box[0] or box[3]<=old[1] or old[3]<=box[1] for old in used[line]):
                lines.append(line)
                boxes.append(box)
                used[line].append(box)
    weight_label=re.compile(r'(?:(?:item|net|product|package|packaging|shipping|gross|carton|human|person|body|model)(?:[’\']s)? weight|weight of (?:the )?(?:model|person|package|product))\s*[:：-]?', re.I)
    def weight_heading(index):
        box=boxes[index]
        def qualified(heading, heading_boxes):
            if not re.match(r'capacity (?:of|for|per)\b',heading,re.I):
                return heading
            prefixes=set()
            for text,area in zip(lines,boxes):
                if not area or not re.fullmatch(r'(?:(?:max(?:imum)?[.]?|rated)\s+)?(?:static|dynamic|working)\s+load',text,re.I):
                    continue
                if any(area==b or (0<=b[1]-area[3]<=max(4,b[3]-b[1]) and
                       min(area[2],b[2])-max(area[0],b[0]) >= .5*min(area[2]-area[0],b[2]-b[0])) for b in heading_boxes):
                    prefixes.add(text)
            return next(iter(prefixes))+' '+heading if len(prefixes)==1 else heading
        if (index and box and boxes[index-1]==box
                and (_CAPACITY_HEADING.fullmatch(lines[index-1]) or weight_label.fullmatch(lines[index-1]))):
            return qualified(lines[index-1],[box])
        if box:
            nearby=[]
            for heading,prior in zip(lines,boxes):
                if not prior or not (_CAPACITY_HEADING.fullmatch(heading) or weight_label.fullmatch(heading)):continue
                x_gap=max(0,box[0]-prior[2],prior[0]-box[2])
                y_gap=max(0,box[1]-prior[3],prior[1]-box[3])
                if (x_gap==0 and y_gap<=max(55,prior[3]-prior[1])) or (y_gap==0 and x_gap<=75):
                    nearby.append((x_gap+y_gap,heading,prior))
            if nearby:
                distance=min(d for d,_,_ in nearby)
                nearest={h for d,h,_ in nearby if d==distance}
                if len(nearest)!=1:
                    return 'ambiguous'
                heading=next(iter(nearest))
                return qualified(heading,[box]+[b for d,h,b in nearby if d==distance and h==heading])
        if index and (not box or not boxes[index-1]):
            return lines[index-1]
        return ''
    for line_number, line in enumerate(lines):
        box = boxes[line_number]
        location = {'source_box':box} if box else {}
        line = re.sub(r'\\n(?=\s*\d)', ' ', line)
        # PaddleOCR can write an inch tuple as a LaTeX formula. The tuple
        # supplies three values, but only explicit labels can supply axes.
        inch_tuple = _OCR_DIMENSION_TUPLE.fullmatch(line)
        if inch_tuple:
            values = extract_measurements(' x '.join(f'{number} in' for number in inch_tuple.groups()))
        else:
            if re.search(r"\b(package|packaging|carton|shipping|net weight|item weight|product weight|gross weight|human|person|woman|man|model height)\b", line, re.I):
                continue
            values = extract_measurements(line)
        explicit_axes=list(_AXIS_WORD.finditer(line))
        label=next(iter(explicit_axes),None)
        remainder = line.replace('″', '"').replace('′', "'")
        for value in values:
            remainder = remainder.replace(value['raw_text'], '', 1)
        prefix = remainder.strip()
        if (len(values)==1 and re.fullmatch(r'[0-9]+[.,][0-9]+',prefix) and line.startswith(prefix+' ')
                and len(prefix)<len(values[0]['number']) and values[0]['number'].startswith(prefix.replace(',','.'))):
            # OCR can print a truncated prefix and the complete labelled value in one block.
            line, remainder = values[0]['raw_text'], ''
        bare = bool(values) and re.fullmatch(r'[\s/|:()×x,=\-]*', remainder) is not None
        if (len(values) >= 2 and '+' in remainder and all(v['kind']=='length_mm' for v in values)
                and re.fullmatch(r'\s*(?:\+\s*)+(?:set|pack)\s*', remainder, re.I)):
            bare=True
        if values and all(value['kind'] == 'weight_g' for value in values):
            named = re.search(r'\b(?:capacity|load(?: limit)?|weight limit|maximum weight|max\.? weight)\b', line, re.I)
            if not named:
                named = any(re.search(r'\b(?:supports?|holds?)\s+(?:up to\s+)?' + re.escape(v['raw_text']), line, re.I)
                            for v in values)
            if not named and len(values) == 1 and '|' in line:
                header, cell = line.rsplit('|', 1)
                named = (re.match(r'^\s*(?:holds?|supports?)\b', header, re.I)
                         and not re.search(r'\d|\b(?:not|never|cannot)\b', header, re.I)
                         and cell.strip() == values[0]['raw_text'])
            heading = weight_heading(line_number) if bare else ''
            if heading=='ambiguous' or weight_label.fullmatch(heading):continue
            if _CAPACITY_HEADING.fullmatch(heading):
                line = heading+' '+line
                named = True
            from .measurement_sources import _printed_unit_span
            pair = _printed_unit_span(line) if len(values)==2 and bare else None
            for i, value in enumerate(values):
                corroborated = bare and len(values)==1 and len(capacity_values)==1 and value['canonical_pair'] in capacity_values
                located_mark = diagram and bare and (len(values)==1 or pair and pair[2]) and box and not heading
                if pair and pair[2] and located_mark and not named and i:
                    continue  # One printed inscription, including both original units.
                if float(value['canonical_value']) > 0 and (named or corroborated or located_mark):
                    result.append(dict(**location, text=value['text'], raw_text=line if pair and located_mark and not named else value['raw_text'], canonical_pair=value['canonical_pair'],
                        source_label=line, source_occurrence=f'ocr_{line_number}_{i}', axis_hint='', confidence='source_visible',
                        measurement_kind='capacity' if named or corroborated else 'printed_weight', evidence_type='ocr_text_label'))
            continue
        if re.search(r'\b(?:mattress|weight|capacity|up to|max(?:imum)?)\b', line, re.I) and not label:
            continue
        axes_in_order = re.findall(r'\b([LWHD])\b', remainder, re.I) if values else []
        if len(axes_in_order)==len(values) and re.fullmatch(r'[LWHD\s×x/,]*',remainder,re.I):
            bare=True
        else:axes_in_order=[]
        trailing_axis = {'wide':'width','tall':'height','deep':'depth','long':'length','thick':'thickness'}.get(remainder.strip().lower())
        if not (inch_tuple or label or bare or trailing_axis or any(v.get('axis_hint') for v in values) or _clearance_heading(line)):
            continue
        offset=0
        for i, value in enumerate(values):
            if value['kind'] != 'length_mm':
                continue
            axis=axes.get((value.get('axis_hint') or (axes_in_order[i] if axes_in_order else '')).lower(),'') or trailing_axis or ''
            if not axis:
                start=line.find(value['raw_text'],offset)
                preceding=_AXIS_WORD.search(line[offset:start]) if start>=offset else None
                if preceding and not line[offset+preceding.end():start].strip(' :=-'):
                    axis=preceding[0].lower()
                elif len(explicit_axes)==1:
                    axis=label[0].lower()
                if start>=offset:offset=start+len(value['raw_text'])
            result.append(dict(**location, text=value['text'], raw_text=value['raw_text'], canonical_pair=value['canonical_pair'],
                source_label=line, source_occurrence=f'ocr_{line_number}_{i}', axis_hint=axis,
                confidence='source_visible', measurement_kind='dimension', evidence_type='ocr_text_label'))
    return sorted(_product_spans(result,lines,positions),key=lambda row: row['measurement_kind'] == 'capacity')


def _finalize_child(prepared_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    classified = [row for row in prepared_rows if 'final_row' not in row]
    reviewed_main = next((row for row in classified if row['role'] == 'main' and row['review']), None)
    rows = []
    for row in prepared_rows:
        if 'final_row' in row:
            rows.append(row['final_row'])
            continue
        if row['role'] == 'main' and reviewed_main is not None and row is not reviewed_main:
            row.update(role='scene', reason='listing photo with a different SHA-reviewed main source')
        rows.append(_build_final_row(row))
    return sorted(rows, key=lambda row: row['source_index'])


def _build_final_row(prepared: dict[str, Any]) -> dict[str, Any]:
    role = prepared['role']
    sha = prepared['sha']
    facts = prepared['facts']
    # A catalog subject is a reference to the same child's gallery, not a
    # visual inventory of individual components or a measurement of its shape.
    usable = role in PLANNING_SOURCE_ROLES
    pixels = prepared['pixels']
    pending_photo = (role == 'review_required' and not prepared['review'] and pixels['has_content']
                     and (pixels.get('photo_detail') or pixels.get('isolated_product_view') or pixels.get('white_background') and not prepared['trusted'] and not prepared['measurements']))
    scene_view = (pending_photo and pixels['photo_detail'] and not pixels['white_background']
                  and prepared['ocr'].get('available') and not (prepared['trusted'] or prepared['measurements']
                  or prepared['ocr'].get('chart_without_text') or pixels.get('caption_regions') or pixels.get('studio_labels')))
    visible = usable or pending_photo
    # A primary use (e.g. demonstration) cannot erase an intact product photograph.
    intact = visible and not any(pixels.get(k) for k in ('cropped_detail','clipped_cutout','demonstration_regions'))
    photo = intact and pixels.get('photo_detail') and not pixels.get('white_background')
    plain = intact and pixels.get('white_background') and not (
        prepared['measurements'] or prepared['trusted'] or pixels.get('studio_labels') or
        pixels.get('caption_regions') or prepared['ocr'].get('chart_without_text'))
    appearance = role=='main' or intact and (pixels.get('complete_view_candidate') or plain or
        photo and (role=='scene' or pending_photo or not pixels.get('capped_rulers') and not prepared['measurements']))
    scene_view = scene_view or photo and appearance and role=='func'
    framing = pixels.get('framing','') if visible and not prepared['measurements'] else ''
    extent = 'unassessed'
    if not visible:
        extent = 'none'
    elif pixels.get('clipped_cutout') and role!='main':
        extent = 'detail'
    elif appearance and (role=='main' or plain or framing in {'framed','open_structure'}):
        extent = 'whole_view'
    visual = dict(
        status='success' if visible else 'unresolved',
        evidence_origin='local_gallery', child_facts_revision_id=input_revision_id(facts),
        review_fingerprint=(prepared['review'] or {}).get('review_fingerprint', ''),
        objects=[dict(object_id='product', kind='catalog product', sale_membership='product',
                      visibility='visible', state='catalog gallery subject',
                      membership_evidence=[dict(fact_id='gallery.child', quote=prepared['download']['child'])])] if visible else [],
        product_features=[], product_extent=extent, framing=framing,
        reference_purposes=(['appearance'] if appearance else []) +
                           (['measurement'] if role=='size' or prepared['measurements'] else []) + (['scene'] if scene_view else []),
    )
    if prepared['pixels'].get('demonstration_regions') and usable:
        visual['reference_purposes'].append('demonstration')
    claims = [
        {'evidence_id': input_revision_id({'source_sha256': sha, 'text': text})[:20],
         'source_sha256': sha, 'text': text, 'type': 'source_visible', 'confidence': 'source_visible'}
        for text in dict.fromkeys(prepared['trusted'] if role=='reference_only' else prepared['feature_lines'] if usable else [])
    ]
    warnings = ['source_review_required'] if role == 'review_required' else []
    if role=='size' and not prepared['measurements']:warnings.append('diagram_measurements_unread')
    if role=='scene' and prepared['ocr']['lines'] and not claims:warnings.append('unbound_source_text')
    if prepared['ocr'].get('empty_result'):warnings.append('ocr_region_empty')
    if prepared['ocr'].get('unknown_receipt'):warnings.append('ocr_submission_unknown')
    if prepared['ocr']['requested'] and not prepared['ocr']['available']:
        warnings.append('supplementary_ocr_incomplete' if prepared['trusted'] else 'source_ocr_unavailable')
    row = {
        "schema_version": FINAL_SOURCE_INTENT_SCHEMA_VERSION, "policy_version": FINAL_SOURCE_INTENT_POLICY_VERSION,
        "category_id": prepared["plugin"].category_id, "child": prepared["download"]["child"],
        "source_index": prepared["index"], "source_path": prepared["path"], "source_sha256": sha,
        "status": "success", "role": role, "classification_reason": prepared['reason'],
        "signals": prepared["pixels"],
        "evidence_flags": {"readable_text": bool(prepared['trusted']), "ocr_available": prepared['ocr']['available']},
        "ocr_evidence": prepared['ocr'], "visual_evidence": visual, "trusted_text": prepared['trusted'],
        "claims": claims, "measurements": prepared['measurements'],
        "shopping_intent": (STORAGE_REPLACEMENT_INTENT if role=='excluded_wrong_variant' and prepared['reason'].startswith('configuration_conflict: ')
                            else _shopping_intent(role, prepared['measurements'])), "warnings": warnings,
        "logical_task_id": logical_task_id("classify", child=prepared["download"]["child"], source_id=str(prepared['index'])),
    }
    row["input_revision_id"] = _semantic_revision(row)
    return row


def _shopping_intent(role: str, measurements: list[dict[str, Any]]) -> str:
    if role == "main":
        return "quickly identify the exact product"
    if role == "scene":
        return "show the product in a realistic use context or alternate product state"
    if role == "size":
        return "verify source-visible product dimensions and measured fit"
    if role == "func":
        return "What does the photographed component, material or demonstrated action tell the buyer?"
    if measurements:
        return "review an unresolved source containing measurement evidence"
    return "review unresolved source purpose"
def read_requested_source_text(job,category,child,role,request,deadline,*,optional=False):
    """Fulfil a planner's specific source citation through the existing OCR authority."""
    from .image_role_ocr import normalized_text_regions
    from .process_lock import process_file_lock
    from .plugin import load_plugin
    if role.split('_',1)[0] not in {'func','size'} or not isinstance(request,dict):return ''
    source_id=request.get('source_id','')
    if not re.fullmatch(r'source_\d+',source_id):return 'Unknown source identifier for text request'
    try:regions=normalized_text_regions([{k:request[k] for k in ('box','rotation')}])
    except (ValueError,KeyError):return 'Invalid region for indicated source'
    index=int(source_id[7:])
    artifact=job/'reports'/FINAL_SOURCE_INTENT_ARTIFACT
    with process_file_lock(artifact.with_suffix('.source-update.lock')):
        rows=read_jsonl(artifact)
        row=next((r for r in rows if (r['child'],r['source_index'])==(child,index)),None)
        if not row or row.get('status')!='success' or row['role']=='excluded_wrong_variant':return 'Unavailable source for this child'
        path=resolve_job_owned_path(job,row['source_path'])
        if file_sha256(path)!=row['source_sha256']:return 'Selected source file has changed'
        old=row['ocr_evidence']
        if old.get('next_read'):
            return 'Awaiting the recorded source read for its original region'
        if old.get('unknown_receipt'):
            return 'Original OCR submission is unresolved. Reconcile its receipt before another read.'
        previous=old.get('regions') or []
        if (role.split('_',1)[0]=='size' and regions[0]['box']==[0,0,1000,1000]
                and (identified:=row['signals'].get('dimension_regions'))):
            regions=normalized_text_regions(_diagram_tiles()+identified+(row['signals'].get('caption_regions') or []))
        elif regions[0] in previous:
            regions=previous
        elif (role.split('_',1)[0]=='size' and not old.get('whole_image_job_id')
              and not (old.get('available') and not previous)):
            # One OCR submission includes the cited label and the rest of the same diagram.
            regions=normalized_text_regions(_diagram_tiles()+regions)
        if old.get('regions')==regions and old.get('available'):
            return row if old.get('lines') and not old.get('empty_result') else 'The cited region contains no readable text'
        if old.get('regions')==regions and old.get('terminal'):
            return old.get('error') or 'The cited text request failed'
        pending=old.get('job_id') and not (old.get('available') or old.get('terminal'))
        combined=sorted(set(old.get('requested_for',[]))|{role})
        if pending:
            if old.get('requested_regions') and old['requested_regions']!=regions:
                return 'Another region of this original is awaiting its receipt'
            old.update(requested_for=combined,requested_regions=regions)
            write_jsonl(artifact,rows,activation=True)
            return 'Awaiting the original source text receipt '+old['job_id']
        evidence=ocr_evidence_for_image(path,receipt_root=job/PADDLEOCR_RECEIPTS,regions=regions,deadline_monotonic=deadline,submit_only=optional)
        evidence.update(requested=True,requested_for=combined,requested_regions=regions)
        if old.get('whole_image_job_id'):evidence['whole_image_job_id']=old['whole_image_job_id']
        if old.get('prior_reads'):evidence['prior_reads']=old['prior_reads']
        if old.get('available') and old.get('job_id') and old['job_id']!=evidence.get('job_id'):
            if old.get('regions'):
                evidence['prior_reads']=[*old.get('prior_reads',[]),{k:old[k] for k in ('job_id','endpoint','regions')}]
            else:evidence['whole_image_job_id']=old['job_id']
        if not evidence.get('available'):
            if any(evidence.get(k) for k in ('job_id','next_read','terminal','unknown_receipt')):
                from .image_role_ocr import combined_transcription
                evidence['lines']=combined_transcription(job/PADDLEOCR_RECEIPTS,row['source_sha256'],evidence,[],image=path)
                row['ocr_evidence']=evidence
                write_jsonl(artifact,rows,activation=True)
            return evidence.get('error') or 'Source text request pending'
        plugin=load_plugin(category)
        download=next(d for d in read_download_manifest(job)['rows'] if (d['child'],_source_index(d),d.get('source_sha256'))==
                      (child,index,row['source_sha256']))
        facts=next(c for c in read_product_family(job,source_snapshot=True)['family']['children'] if c['asin']==child)
        review=_current_source_intent_reviews(job,[download]).get((child,index,row['source_sha256']))
        updated=_build_final_row(_prepare_source(job,plugin,download,facts,review,job/PADDLEOCR_RECEIPTS,deadline,transcription=evidence))
        _validate_row(updated)
        empty=evidence.get('empty_result') or not evidence.get('lines')
        if not empty:updated['ocr_evidence']['pending_roles']=combined
        rows[rows.index(row)]=updated
        write_jsonl(artifact,rows,activation=True)
    return 'The cited region contains no readable text' if empty else updated


def reconcile_ocr_results(job, plugin, *, queue, settings, active=lambda: True, persist=None, read_sources=None, before_plan=(),local_sources=None):
    """Apply an original read. Only a claimed source work item may submit a subsequent read."""
    import time
    from .status import job_run_lock
    from .visual_design_kit import VISUAL_DESIGN_KIT_ARTIFACT, _source_manifest, current_output_inventory, _read_previous
    from .release_manifest import RELEASE_ARTIFACT
    artifact=job/'reports'/FINAL_SOURCE_INTENT_ARTIFACT
    if not artifact.is_file():return
    if persist is None:persist=lambda rows:write_jsonl(artifact,rows,activation=True)
    pending=[]
    scope=read_run_scope(job)
    permitted=set(scope['selected_children'])
    # The original result can be durable even if a previous process exited before
    # it wrote a wake. Compare its current anchor to the persisted missing slot.
    saved=job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT
    if before_plan:
        from contextlib import nullcontext
        permitted.intersection_update(before_plan)
    problems=[]
    previous=_read_previous(job,plugin.category_id,children=permitted,issues=problems)
    permitted.difference_update(e['child'] for e in problems)
    if before_plan:
        permitted.difference_update(previous)
    if not permitted:return
    lock = nullcontext if before_plan else lambda: job_run_lock(job)
    if saved.is_file() and read_sources is None and queue is not None and not before_plan:
        from .image_role_ocr import source_transcription_matches
        originals=read_jsonl(artifact)
        release=job/'reports'/RELEASE_ARTIFACT
        closed={(r['child'],r['role']) for r in read_json(release)['rows'] if r.get('candidate_sha256')
                or r.get('final_decision')=='approved' or r.get('request_outcome')=='unknown'} if release.is_file() else set()
        for child,kit in previous.items():
            prior={s['role']:s['source_id'] for s in kit.get('output_inventory',[])}
            if not prior:continue
            selected=[r for r in originals if r.get('child')==child and r.get('status')=='success']
            slots=current_output_inventory(job,plugin,scope,kit,selected)
            for slot in slots:
                if (not slot['source_id'] or prior.get(slot['role'])==slot['source_id']
                        or (child,slot['role']) in closed):continue
                row=next(r for r in selected if slot['source_id']==f"source_{r['source_index']:02d}")
                proof=row['ocr_evidence']
                if (not proof.get('available') or proof.get('empty_result') and slot['role'] in proof.get('requested_for',[])
                        or slot['role'] in proof.get('dispatched_roles',[]) or
                        not source_transcription_matches(job,row)):continue
                with job_run_lock(job):
                    if not active():return
                    rows=read_jsonl(artifact)
                    current=next(r for r in rows if r['child']==child and r['source_index']==row['source_index'])
                    if current['input_revision_id']!=row['input_revision_id']:continue
                    ev=current['ocr_evidence']
                    ev['pending_roles']=sorted(set(ev.get('pending_roles',[]))|{slot['role']})
                    persist(rows)
    for source in read_jsonl(artifact):
        if source['child'] not in permitted:continue
        proof=source.get('ocr_evidence') or {}
        if local_sources is not None:
            if (before_plan and (source['child'],source['source_index'],source['source_sha256']) in local_sources
                    and not any(proof.get(k) for k in ('available','terminal','unknown_receipt'))
                    and (proof.get('job_id') or proof.get('next_read'))):
                pending.append(source)
        elif read_sources is not None:
            key=(source['child'],source['source_index'],source['source_sha256'])
            if key in read_sources and (proof.get('pending_roles') or proof.get('next_read')
                    and proof['next_read']==read_sources[key] and proof['next_read']['at']<=time.time()):
                pending.append(source)
        elif proof.get('pending_roles') or (proof.get('job_id') and not proof.get('available') and not proof.get('terminal')):
            pending.append(source)
    if not pending:return
    def dispatch(row,rows):
        evidence=row['ocr_evidence']
        pending=evidence.get('pending_roles',[])
        if pending and saved.is_file():
            from .image_task_inputs import unissued_gallery_roles
            allowed=unissued_gallery_roles(job,row['child'],pending)
            pending=[role for role in pending if role in allowed]
        for role in pending:
            queue(row['child'],role,row['source_index'],row['source_sha256'],evidence['job_id'],row['input_revision_id'])
        roles=evidence.pop('pending_roles',None)
        if roles:
            if pending:
                evidence['dispatched_roles']=sorted(set(evidence.get('dispatched_roles',[]))|set(pending))
                evidence['roles_dispatched_at']=time.time()
            persist(rows)
    # Use one shared read window before the first plan. The original receipt allows
    # a single due status GET, never a submission. Local results remain readable after it.
    planning_deadline=time.monotonic()+12 if before_plan else None
    def apply_one(old):
        child=old['child'];index=old['source_index'];sha=old['source_sha256']
        original=old['ocr_evidence']
        if not active():return
        if child not in permitted:return
        if original.get('pending_roles'):
            if before_plan or queue is None:return
            with lock():
                rows=read_jsonl(artifact)
                current=next((r for r in rows if r['child']==child and r['source_index']==index),None)
                if current==old and active():dispatch(current,rows)
            return
        path=resolve_job_owned_path(job,old['source_path'])
        if not path.is_file() or file_sha256(path)!=sha:return
        deadline=planning_deadline or time.monotonic()+12
        evidence=None
        if local_sources is not None:
            # This draft may have waited for a planning lease. Reuse only an
            # already completed read of this exact image and region, never submit.
            evidence=ocr_evidence_for_image(path,receipt_root=job/PADDLEOCR_RECEIPTS,local_only=True,
                original=original if original.get('job_id') else None,regions=original.get('next_read',{}).get('regions',[]),
                settings={'PADDLEOCR_API_URL':original['endpoint']} if original.get('endpoint') else settings)
            if not evidence.get('available'):return
        elif read_sources is None:
            evidence=ocr_evidence_for_image(path,receipt_root=job/PADDLEOCR_RECEIPTS,original=original,
                settings=settings,deadline_monotonic=deadline)
        # A sealed first pass may retrieve the original receipt, never revise its inventory.
        if queue is None and not before_plan:return
        if evidence is not None and not evidence['available'] and not evidence.get('terminal'):
            # Configuration/read failures retain their original job and receipt.
            # A foreground drain can release its worker until a later resident check.
            deferred=evidence.get('poll_deferred',False)
            if deferred and not before_plan and not old['ocr_evidence'].get('poll_deferred'):
                with job_run_lock(job):
                    if active():
                        rows=read_jsonl(artifact)
                        if old in rows:
                            rows[rows.index(old)]['ocr_evidence'].update(poll_deferred=True,error=evidence['error'])
                            persist(rows)
            return
        if evidence is None or not evidence.get('terminal'):
            downloads=[d for d in read_download_manifest(job)['rows'] if
                       (d.get('child'),_source_index(d),d.get('source_sha256'))==(child,index,sha)]
            if len(downloads)!=1:return
            family=read_product_family(job,source_snapshot=True)['family']['children']
            facts=next(c for c in family if c['asin']==child)
            review=_current_source_intent_reviews(job,downloads).get((child,index,sha))
            prepared=_prepare_source(job,plugin,downloads[0],facts,review,job/PADDLEOCR_RECEIPTS,deadline,
                                     original=original,transcription=evidence,settings=settings,allow_submit=read_sources is not None)
            updated=_build_final_row(prepared);_validate_row(updated)
        with lock():
            if not active():return
            rows=read_jsonl(artifact)
            current=next((r for r in rows if (r['child'],r['source_index'])==(child,index)),None)
            if not current or current!=old:return
            if evidence is not None and evidence.get('terminal'):
                current['ocr_evidence']={**current['ocr_evidence'],**evidence}
                from .image_role_ocr import combined_transcription
                current['ocr_evidence']['lines']=combined_transcription(job/PADDLEOCR_RECEIPTS,sha,current['ocr_evidence'],[],image=path)
                persist(rows)
                return
            source_id=f'source_{index:02d}'
            if updated['ocr_evidence'].get('available'):
                updated['ocr_evidence']['applied_at']=time.time()
            if before_plan:
                rows[rows.index(current)]=updated
                persist(rows)
                return
            kit=_read_previous(job,plugin.category_id,children={child}).get(child,{})
            release=job/'reports'/RELEASE_ARTIFACT
            slots=[s for s in read_json(release)['rows'] if s['child']==child] if release.is_file() else []
            if not slots:
                from .required_role_policy import required_role_policy
                slots=kit.get('output_inventory') or [{'role':role} for role in required_role_policy(plugin).counts]
            scope=read_run_scope(job)
            requested=set(old['ocr_evidence'].get('requested_for',[]))
            current_sources=[updated if r is current else r for r in rows if r.get('child')==child and r.get('status')=='success']
            next_inventory=current_output_inventory(job,plugin,scope,kit,current_sources)
            prior={s['role']:s['source_id'] for s in kit.get('output_inventory',[])}
            states={s['role']:s for s in slots}
            previous_source=next((s for s in kit.get('source_references',[]) if s['source_id']==source_id),None)
            current_source=_source_manifest([updated],job=job)[0]
            affected=[]
            for allocation in next_inventory:
                role=allocation['role'];anchor=allocation['source_id']
                slot=states.get(role,{})
                if (slot.get('request_outcome')=='unknown' or slot.get('final_decision')=='approved'
                        or slot.get('candidate_sha256')):continue
                rebound = role in prior and prior[role]!=anchor and source_id in (prior[role],anchor)
                # A late mixed source can own a missing role even when its primary classification differs.
                if not rebound and anchor!=source_id and role not in requested:continue
                if not rebound and previous_source==current_source and role not in requested:continue
                affected.append(role)
            if updated['ocr_evidence'].get('empty_result'):
                affected=[r for r in affected if r not in requested]
            if updated['ocr_evidence'].get('available') and affected:
                updated['ocr_evidence']['pending_roles']=affected
            rows[rows.index(current)]=updated
            persist(rows)
            if queue is not None:
                dispatch(updated,rows)

    errors=[]
    for old in pending:
        if not active():break
        try:apply_one(old)
        except (OSError,ValueError,KeyError,FinalSourceIntentError) as exc:
            errors.append(f"{old['child']}/source_{old['source_index']:02d}: {type(exc).__name__}: {exc}")
    if errors:
        if not before_plan:raise FinalSourceIntentError(' | '.join(errors))
        from .progress_trace import record_progress
        record_progress(job,'source_receipt_read',errors=errors)


def _semantic_revision(row: dict[str, Any]) -> str:
    keys = ("category_id", "child", "source_index", "source_sha256", "status", "role",
            "claims", "measurements", "classification_reason", "visual_evidence")
    payload = {**{key: row.get(key) for key in keys},
               'schema': FINAL_SOURCE_INTENT_SCHEMA_VERSION, 'policy': FINAL_SOURCE_INTENT_POLICY_VERSION}
    # Reclassify existing sources with this notation from their saved receipt.
    # Unaffected source and image identities keep their existing fingerprints.
    ocr = row.get('ocr_evidence', {})
    if any(_OCR_LAYOUT_TABLE.search(line) for line in ocr.get('lines',[])):
        payload['structured_table_evidence']=True
    if row.get('role') == 'func' and any(extract_measurements(line) for line in row.get('trusted_text', [])):
        payload['functional_source_markings'] = True
    lines=ocr.get('lines',[])
    marks=row.get('measurements',[])
    signals=row.get('signals') or {}
    if (_incidental_digits(signals,ocr) or any(re.search(r'\b(?:drawers?|doors?|cabinets?)\s+and\b',s,re.I) for s in lines)
            or any(re.search(r'\b(?:lb[s]?|kg)\s*[( /]+\d',s,re.I) for s in lines)):
        payload['source_annotation_binding']=2
    if row.get('role')=='review_required' and (signals.get('photo_detail') or signals.get('isolated_product_view')):
        payload['appearance_independent_of_purpose']=True
    if row.get('role')=='size' and any(re.fullmatch(r'\s*\d+(?:[.,]\d+)?\s*(?:lbs?|pounds?|kg|oz)\s*',s.get('text',''),re.I)
                                       for s in ocr.get('text_positions',[])):
        payload['located_weight_mark']=True
    if (row.get('role')=='func' and not marks and signals.get('white_background') and signals.get('dimension_regions')
            and any(r.split('_',1)[0]=='size' for r in ocr.get('requested_for',[]))):
        payload['original_scale_requested']=True
    axes=[m.get('axis_hint') for m in marks if m.get('axis_hint')]
    if (len(set(axes))<len(axes) or any(_clearance_heading(line) for line in lines)
            or any(re.fullmatch(r'(?:weight capacity|load capacity|load limit|max(?:imum)? weight)[: ]*',line,re.I) for line in lines)):
        payload['position_bound_measurements']=True
    if any(_CAPACITY_HEADING.fullmatch(line) and not re.fullmatch(
            r'weight capacity|load capacity|load limit|weight limit|max(?:imum)? (?:load|weight)|supports? up to',line.strip(' :-'),re.I) for line in lines):
        payload['qualified_load_headings']=True
    printed = [label for line in ocr.get('lines', [])
               if (label := _printed_ocr_line(line)) != line]
    if printed:
        payload['printed_ocr_lengths'] = printed
    if row.get('role') == 'size' and any(_source_feature_line(line) for line in row.get('trusted_text', [])):
        payload['diagram_caption_evidence'] = True
    return input_revision_id(payload)


def _failure_row(plugin: ProductPlugin, download: dict[str, Any], exc: Exception) -> dict[str, Any]:
    source_index = _source_index(download)
    row = {
        "schema_version": FINAL_SOURCE_INTENT_SCHEMA_VERSION,
        "policy_version": FINAL_SOURCE_INTENT_POLICY_VERSION,
        "category_id": plugin.category_id,
        "child": str(download.get("child") or ""),
        "source_index": source_index,
        "source_path": str(download.get("raw_path") or ""),
        "source_sha256": str(download.get("source_sha256") or ""),
        "status": "failed",
        "role": "failed",
        "classification_reason": "classification failed before a final source intent could be formed",
        "evidence_flags": {},
        "signals": {},
        "ocr_evidence": {},
        "visual_evidence": {},
        "trusted_text": [],
        "claims": [],
        "measurements": [],
        "shopping_intent": "",
        "warnings": [],
        "logical_task_id": logical_task_id(
            "classify", child=str(download.get("child") or ""), source_id=str(source_index)
        ),
        "error": f"{type(exc).__name__}: {exc}",
    }
    row["input_revision_id"] = _semantic_revision(row)
    return row
def _stage_failure(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "task": {"logical_task_id": row["logical_task_id"], "input_revision_id": row["input_revision_id"],
                 "child": row["child"], "source_index": str(row["source_index"]),
                 "reason_code": "source_review_required" if row["role"] == "review_required" else "source_classification_failed"},
        "failure_owner": "classify",
        "task_status": "blocked",
        "error": row.get("error") or row["classification_reason"],
    }


def _validate_row(row: Any) -> None:
    if not isinstance(row, dict) or row.get("schema_version") != FINAL_SOURCE_INTENT_SCHEMA_VERSION:
        raise FinalSourceIntentError("Invalid FinalSourceIntentV2 row")
    if row.get("policy_version") != FINAL_SOURCE_INTENT_POLICY_VERSION:
        raise SourceIntentPolicyStale("Final source intent policy is stale")
    expected = {"schema_version", "policy_version", "category_id", "child", "source_index", "source_path", "source_sha256", "status", "role", "classification_reason", "evidence_flags", "signals", "ocr_evidence", "visual_evidence", "trusted_text", "claims", "measurements", "shopping_intent", "warnings", "logical_task_id", "input_revision_id"}
    if row.get("status") == "failed":
        expected.add("error")
    if set(row) != expected:
        raise FinalSourceIntentError(f"FinalSourceIntentV2 has unknown or missing fields: {sorted(set(row) ^ expected)}")
    required = (
        "child",
        "source_index",
        "source_path",
        "source_sha256",
        "status",
        "role",
        "logical_task_id",
        "input_revision_id",
    )
    missing = [
        key
        for key in required
        if row.get(key) is None or (not isinstance(row.get(key), int) and not str(row.get(key) or "").strip())
    ]
    if missing:
        raise FinalSourceIntentError(f"Invalid FinalSourceIntentV2 row: missing={missing}")
    if row.get("status") not in {"success", "failed"}:
        raise FinalSourceIntentError("Invalid FinalSourceIntentV2 status")
    roles = {"main", "scene", "func", "size", "reference_only", "review_required", "excluded_wrong_variant"} if row.get("status") == "success" else {"failed"}
    if row.get("role") not in roles:
        raise FinalSourceIntentError("Invalid FinalSourceIntentV2 role")
    if row.get('role') == 'excluded_wrong_variant':
        reason = str(row.get('classification_reason') or '')
        read=row.get('ocr_evidence') or {}
        statements=_configuration_statements(read.get('lines',()),read.get('text_positions',()))
        if not reason.startswith('human_source_role_review=') and not any(
                reason.startswith(f'configuration_conflict: {line} / same-child ') for line in statements if line):
            raise FinalSourceIntentError('Source exclusion requires a bound configuration conflict or source review')
    for key in ("evidence_flags", "signals", "ocr_evidence", "visual_evidence"):
        if not isinstance(row.get(key), dict):
            raise FinalSourceIntentError(f"Invalid FinalSourceIntentV2 {key}")
    if row.get("role") in PLANNING_SOURCE_ROLES:
        visual = row["visual_evidence"]
        if visual.get("status") != "success" or visual.get("evidence_origin") != "local_gallery":
            raise FinalSourceIntentError("Plannable source requires current local gallery evidence")
    for key in ("trusted_text", "claims", "measurements", "warnings"):
        if not isinstance(row.get(key), list):
            raise FinalSourceIntentError(f"Invalid FinalSourceIntentV2 {key}")
    if row.get("role") == "func":
        source_key = f"{row.get('child')}/{row.get('source_index')}"
        ids: set[str] = set()
        for claim in row["claims"]:
            if not isinstance(claim, dict) or set(claim) != {"evidence_id", "source_sha256", "text", "type", "confidence"}:
                raise FinalSourceIntentError(f"Invalid FinalSourceIntentV2 func evidence: {source_key}")
            if claim["source_sha256"] != row["source_sha256"] or not claim["evidence_id"]:
                raise FinalSourceIntentError(f"FinalSourceIntentV2 func evidence is not source-bound: {source_key}")
            ids.add(str(claim["evidence_id"]))
        if row["claims"] and len(ids) != len(row["claims"]):
            raise FinalSourceIntentError(f"FinalSourceIntentV2 func evidence IDs are missing or duplicated: {source_key}")
def _relative_source_path(job: Path, value: Any) -> Path:
    if not str(value or "").strip():
        raise FinalSourceIntentError("Downloaded source path is empty")
    source = _job_path(job, value)
    assert source is not None
    return source.relative_to(job.resolve())
def _job_path(job: Path, value: Any) -> Path | None:
    if not str(value or "").strip():
        return None
    raw = Path(str(value))
    if raw.is_absolute() or ".." in raw.parts:
        raise FinalSourceIntentError("Downloaded source path must be job-relative")
    try:
        return resolve_job_owned_path(job, raw)
    except ValueError as exc:
        raise FinalSourceIntentError("Downloaded source path escapes the job") from exc
def _source_index(row: dict[str, Any]) -> int:
    try:
        return int(row.get("index", row.get("source_index")))
    except (TypeError, ValueError) as exc:
        raise FinalSourceIntentError(f"Invalid source index: {row.get('index', row.get('source_index'))}") from exc
