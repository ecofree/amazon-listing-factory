from __future__ import annotations

import unittest
from pathlib import Path

from openpyxl import Workbook

from core import listing_data, template_engine
from core.plugin import ProductPlugin
from core.template_field_plan import compile_field_coverage, compile_field_decisions
from core.template_engine import FIELD_ALIASES, IMAGE_FIELDS, compile_template_field_plan
from core.template_runtime import template_job_with_defaults


class TemplateFieldPlanContractsTests(unittest.TestCase):
    def test_unknown_template_data_start_row_fails_closed(self) -> None:
        from core.template_field_plan import _conditional_activation
        from core.template_conditions import row_applicability
        columns = {'product_type':'B', 'parentage':'D', 'fulfillment':'EJ'}
        condition = 'AND(Template!$D1="Child",COUNTIF(CONDITION_LIST_1, Template!$EJ1)>0)'
        rules = (columns, {'CONDITION_LIST_1':('fbm',)}, {'shipping':[(True, condition)],
                                                        'unknown':[(True, 'UNSUPPORTED(1)')]}, 'artificial_tree')
        for parentage, channel, needed in [('Parent','FBM',False),('Child','FBM',True),('Child','FBA',False)]:
            with self.subTest(parentage=parentage, channel=channel):
                self.assertEqual({'shipping':needed}, row_applicability(rules, {
                    'product_type':'ARTIFICIAL_TREE','parentage':parentage,'fulfillment':channel}))
        shipping = FIELD_ALIASES['shipping_template'][0]
        self.assertEqual((False,'new_sku_uses_account_shipping_default'),_conditional_activation(shipping,
            values={'::record_action':'Create or Replace (Full Update)'},fields={shipping:1},labels={},aliases=FIELD_ALIASES,
            row_context={'use_default_shipping':True, 'workbook_applies':{shipping:True}}))
        self.assertEqual((True,'template_row_condition'),_conditional_activation(shipping,
            values={'::record_action':'Edit (Partial Update)'},fields={shipping:1},labels={},aliases=FIELD_ALIASES,
            row_context={'use_default_shipping':True, 'workbook_applies':{shipping:True}}))
        args = dict(values={}, fields={}, labels={}, aliases={})
        for value, active in (("No", False), ("Yes", True), (False, False), (True, True), ("", None), (None, None)):
            with self.subTest(battery=value):
                self.assertIs(active, _conditional_activation("num_batteries#1.value", row_context={"contains_battery": value}, **args)[0])
        self.assertIsNone(_conditional_activation("dangerous_goods#1.value", row_context={}, **args)[0])
        self.assertIs(False, _conditional_activation("dangerous_goods#1.value", row_context={"dangerous_goods": "Not Applicable"}, **args)[0])
        for level, active in (('',None),('unknown',None),('unit',False),('case',True)):
            self.assertIs(active,_conditional_activation('package_contains_sku#1.value',row_context={'package_level':level},**args)[0])
        workbook = Workbook()
        sheet = workbook.active
        sheet.cell(7, 1).value = "unknown row content"
        with self.assertRaises(template_engine.TemplateEngineError):
            template_engine._detect_template_data_start_row(sheet, 1)

    def test_template_business_fields_require_explicit_values(self) -> None:
        from tests.continuity_contract_fixture import verify_sku_identifiers
        verify_sku_identifiers(self)
        resolved = template_job_with_defaults({}, env={})
        self.assertIsNone(resolved.get('gtin_exempt'))
        self.assertFalse(resolved.get('dangerous_goods'))
        self.assertFalse(resolved.get('product_id_type'))
        for field in ('brand','manufacturer','country','condition','quantity','fulfillment','inventory_available'):
            self.assertEqual('',resolved[field],field)
        confirmed=template_job_with_defaults({'brand':'safeplus','quantity':200,'gtin_exempt':True},env={})
        self.assertEqual(('safeplus','200',True),(confirmed['brand'],confirmed['quantity'],confirmed['gtin_exempt']))

        for quantity, available in ((0, False), ('0', 'false')):
            values = template_job_with_defaults({'quantity': quantity, 'inventory_available': available}, env={})
            self.assertEqual(('0', 'false'), (values['quantity'], values['inventory_available']))
        self.assertEqual('', template_job_with_defaults({'quantity': '  '}, env={})['quantity'])
        from core.template_field_plan import looks_numeric
        for value in ('NaN', 'inf', '-inf'):
            self.assertFalse(looks_numeric(value))
        quantity_field = FIELD_ALIASES['quantity'][0]
        for value, expected in (('0', 'pass'), ('2', 'pass'), ('1.5', 'invalid_numeric'), ('-1', 'invalid_numeric'), ('NaN', 'invalid_numeric')):
            decisions = compile_field_decisions(fields={quantity_field: 1}, labels={}, aliases=FIELD_ALIASES,
                allowed_values={}, values={quantity_field: value}, sources={}, requirements=[], row_context={}, invalid_candidates={})
            self.assertEqual(expected, decisions[0]['validation_status'])
        self.assertTrue(looks_numeric('1.5', field='item_dimensions.length.value'))
        for alias, invalid, valid in [('item_weight', 'NaN', '22.5'), ('number_of_doors', 'many', '2'),
                                     ('number_of_shelves', '-2.5', '0'), ('max_weight', 'inf', '300'),
                                     ('number_of_items', '0', '1')]:
            field = FIELD_ALIASES[alias][0]
            for value, expected in ((invalid, 'invalid_numeric'), (valid, 'pass')):
                decisions = compile_field_decisions(fields={field: 1}, labels={}, aliases=FIELD_ALIASES,
                    allowed_values={}, values={field: value}, sources={}, requirements=[], row_context={}, invalid_candidates={})
                self.assertEqual(expected, decisions[0]['validation_status'], (alias, value))

        from core.template_field_plan import _known_enum_value,_conditional_activation
        self.assertEqual('Fulfillment by Merchant (Default)',_known_enum_value('fulfillment','FBM',['Fulfillment by Merchant (Default)']))
        self.assertEqual('No',_known_enum_value('batteries_included',False,['Yes','No']))
        inventory=FIELD_ALIASES['inventory_available'][0]
        self.assertIs(False,_conditional_activation(inventory,values={quantity_field:'200'},
            fields={quantity_field:1,inventory:2},labels={},aliases=FIELD_ALIASES,row_context={})[0])
        contract = template_engine._assert_submit_ready_job_contract
        for exempt, count in ((True, 2), (False, 1)):
            contract({'gtin_exempt': exempt, 'product_id': '123456789012', 'product_id_type': 'UPC'}, mode='submit_ready', child_count=count)
        with self.assertRaisesRegex(template_engine.TemplateEngineError, 'multi-child'):
            contract({'gtin_exempt': False, 'product_id': '123456789012', 'product_id_type': 'UPC'}, mode='submit_ready', child_count=2)
        contract({'gtin_exempt': False}, mode='draft', child_count=2)
        from core.job import JobError, product_identifier_key
        for kind, value in [('UPC','036000291452'), ('EAN','4006381333931'), ('EAN','96385074'),
                            ('GTIN','00036000291452'), ('ISBN','080442957X'), ('ISBN','9780306406157')]:
            with self.subTest(kind=kind, value=value):
                contract({'gtin_exempt':False,'product_id_type':kind,'product_id':value},mode='submit_ready',child_count=1)
        self.assertEqual(product_identifier_key('ISBN','0306406152'),product_identifier_key('EAN','9780306406157'))
        for kind,value in [('UPC','12345678901X'),('UPC','abc'),('UPC','036000291453'),('ISBN','4006381333931')]:
            with self.subTest(kind=kind, value=value), self.assertRaises(template_engine.TemplateEngineError):
                contract({'gtin_exempt':False,'product_id_type':kind,'product_id':value},mode='submit_ready',child_count=1)
            with self.assertRaises(JobError):
                product_identifier_key(kind,value)
        fields={FIELD_ALIASES[name][0]:idx for idx,name in enumerate(('product_id_type','product_id'),1)}
        kind_field,id_field=fields
        decisions=compile_field_decisions(fields=fields,labels={},aliases=FIELD_ALIASES,allowed_values={},
            values={kind_field:'UPC',id_field:'036000291453'},sources={},requirements=[],
            row_context={'row_type':'Child','gtin_exempt':False},invalid_candidates={})
        self.assertEqual('invalid_identifier',next(d['validation_status'] for d in decisions if d['field']==id_field))
        from tempfile import TemporaryDirectory
        from core.job import create_job,update_business_inputs,load_job,JobError,business_for_sku
        from core.plugin import load_plugin
        from core.io import write_json,file_sha256
        from scripts.factory import build_parser
        with TemporaryDirectory() as tmp:
            root=Path(tmp);profile=root/'business.json'
            data={'schema':'business-input-v2','scope':{'brand':'safeplus','marketplace':'US','seller_id':'fixture',
                'category_id':'artificial_tree','seed_asin':'B000000001'},'source':'Synthetic operator evidence',
                'valid_until':'2099-01-01T00:00:00+00:00','values':{'contains_battery':False,'gtin_exempt':True},
                'sku_values':{'T-B000000001':{'quantity':0,'inventory_available':False,'is_fragile':False,
                    'fabric_type':'No Fabric','part_number':'TEST-01'}}}
            write_json(profile,data)
            job=create_job(plugin=load_plugin('artificial_tree'),seed_asin='B000000001',brand='safeplus',sku_prefix='T',
                out_root=root/'new',business_input_path=str(profile),seller_id='fixture')
            first=business_for_sku(load_job(job),'T-B000000001',submit_ready=True)
            sibling=business_for_sku(load_job(job),'T-B000000002',submit_ready=True)
            self.assertEqual((0,False,'No Fabric','TEST-01'),tuple(first[k] for k in ('quantity','is_fragile','fabric_type','part_number')))
            self.assertTrue(all(sibling[k]=='' for k in ('quantity','is_fragile','fabric_type','part_number')))
            listing=template_engine._build_listing_row_data(plugin=load_plugin('artificial_tree'),job=load_job(job),child={},
                specific={},row_type='Child',sku='T-B000000001',parent_sku='',theme='',env={},copy_v1=None,template_mode='submit_ready')
            self.assertEqual('No',listing['compliance']['is_fragile'])
            self.assertIs(False,load_job(job)['contains_battery'])
            expired=load_job(job);expired['business_input']['valid_until']='2000-01-01T00:00:00+00:00'
            with self.assertRaises(JobError):template_job_with_defaults(expired,env={})
            before=file_sha256(job/'job.json')
            update_business_inputs(job,profile,expected_job_sha256=before,decision_id='one',reason='Verified exact input')
            after=file_sha256(job/'job.json')
            self.assertEqual('already_applied',update_business_inputs(job,profile,expected_job_sha256=before,
                decision_id='one',reason='Verified exact input')['status'])
            self.assertEqual(after,file_sha256(job/'job.json'))
            with self.assertRaises(JobError):update_business_inputs(job,profile,expected_job_sha256=before,decision_id='two',reason='Stale')
            args=build_parser().parse_args(['update-business-inputs','--job',str(job),'--input',str(profile),
                '--expected-job-sha256',after,'--decision-id','two','--reason','Checked'])
            self.assertEqual('two',args.decision_id)
            data['scope'].pop('seed_asin');write_json(profile,data)
            with self.assertRaisesRegex(JobError,'Inventory evidence'):
                create_job(plugin=load_plugin('artificial_tree'),seed_asin='B000000001',brand='safeplus',sku_prefix='T',
                    out_root=root/'bad',business_input_path=str(profile),seller_id='fixture')
            self.assertFalse((root/'bad').exists())
            from core.job import read_business_input
            from core.paths import FACTORY_ROOT
            target={**load_job(job),'seller_id':'safeplus'}
            approved=read_business_input(FACTORY_ROOT/'configs/business_profiles/safeplus_us_artificial_tree.json',target)
            target['business_input']=approved
            self.assertEqual(200,business_for_sku(target,'T-B000000001',submit_ready=True)['quantity'])
            self.assertEqual('same_as_list_price',business_for_sku(target,'T-B000000002',submit_ready=True)['price_policy'])
            self.assertIs(approved['values']['batteries_required'], False)
            from core.template_field_values import sourced_template_attributes
            child = {'asin': target['seed_asin']}
            raw = Path(job)/'source/apify_raw/US'/(child['asin']+'.json')
            for values, expected in [([], {}), (['False','No'], {'batteries_required':'No'}),
                                     (['Yes','No'], {'_source_field_conflicts':{'batteries_required':['Yes','No']}})]:
                write_json(raw, {'asin':child['asin'],'attributes':[{'key':'Batteries Required','value':v} for v in values]})
                family = {'source':{'raw_sha256':{child['asin']:file_sha256(raw)}},'family':{'marketplace':'US'}}
                self.assertEqual(expected, sourced_template_attributes(job,family,child))
            for description,values in [('cornersAssembly needed',{'assembly_required':'Yes'}),
                    ('No assembly required',{'assembly_required':'No'}),
                    ('Package includes:1 x User Guide',{'included_component':'User Manual'}),
                    ('Floor cabinet with anti-toppling kit',{'mounting_type':'Floor Mount','special_feature1':'Anti-Tipping'}),
                    ('No Box Spring Needed',{'special_feature1':'No Box Spring Needed'}),
                    ('The safe painting makes it safe',{'finish_type':'Painted'}),('Without painted finish',{}),
                    ('Constructed with high-quality MDF board',{'construction_type':'MDF Board Construction'}),
                    ('Suitable for weddings',{'occasion_type':'Wedding'}),('Not suitable for weddings',{})]:
                write_json(raw,{'asin':child['asin'],'description':description})
                family['source']['raw_sha256'][child['asin']]=file_sha256(raw)
                actual=sourced_template_attributes(job,family,child)
                self.assertEqual(values,{k:v for k,v in actual.items() if not k.startswith('_')})
                if values:self.assertTrue(actual['_source_field_evidence'])
            write_json(raw,{'asin':child['asin'],'description':'Assembly needed','attributes':{'Assembly Required':'No'}})
            family['source']['raw_sha256'][child['asin']]=file_sha256(raw)
            conflict=sourced_template_attributes(job,family,child)
            self.assertNotIn('assembly_required',conflict)
            self.assertEqual(['No','Yes'],conflict['_source_field_conflicts']['assembly_required'])
            family['category_id']='medicine_cabinet'
            for description,frame_override,expected in (
                ('The tempered glass of this mirrored medicine cabinet brings HD imaging. There is an adjustable shelf behind doors.',
                 {},{'door_style':'Glass Front','included_component':'Shelves','construction_type':'Aluminum Frame'}),
                ('No glass door. A glass shelf inside the cabinet can be sold separately.',
                 {},{'door_style':'Single Door, Single Door','construction_type':'Aluminum Frame'}),
                ('Compatible hardware for glass cabinet doors.',
                 {'Frame Material':'Wood'},{'door_style':'Single Door, Single Door'}),
            ):
                write_json(raw,{'asin':child['asin'],'description':description,'attributes':{
                    'Door Style':'Single Door, Single Door','Frame Material Type':'Aluminium',**frame_override}})
                family['source']['raw_sha256'][child['asin']]=file_sha256(raw)
                actual=sourced_template_attributes(job,family,child)
                self.assertEqual(expected,{k:v for k,v in actual.items() if not k.startswith('_')})
            from core.job import default_business_input
            for category in ('bed_frame','bathroom_cabinet','medicine_cabinet','future_category_fixture'):
                scope={**target,'category_id':category}
                policy=read_business_input(default_business_input(scope),scope)
                if category=='future_category_fixture':
                    self.assertEqual({'batteries_required':False},policy['values'])
                else:
                    self.assertEqual({**approved['values'],**({'is_fragile':False} if category=='bed_frame' else {})},policy['values'])
                    self.assertEqual({'quantity':200,'price_policy':'same_as_list_price'},policy['sku_defaults'])
                self.assertEqual(category,policy['scope']['category_id'])
            with self.assertRaises(JobError):read_business_input(FACTORY_ROOT/'configs/business_profiles/safeplus_us_artificial_tree.json',{**target,'seller_id':'other'})
            approved['scope']['seed_asin']=target['seed_asin']
            approved['sku_values']={'T-B000000002':{'quantity':0}}
            self.assertEqual(0,business_for_sku(target,'T-B000000002',submit_ready=True)['quantity'])

    def test_item_highlights_require_first_class_copy_list(self) -> None:
        self.assertEqual("", template_engine.item_highlights_text({"bullets": ["Sturdy Steel Frame: Built for stable everyday use in a family bedroom"]}))
        highlights = ["Sturdy Steel Frame", "Built-In Guardrails", "Under-Bed Space"]
        self.assertEqual("Sturdy Steel Frame, Built-In Guardrails, Under-Bed Space", template_engine.item_highlights_text({"item_highlights": highlights}))
        packaged = listing_data.row(
            row_type="Child", sku="B1", asin="B1",
            copy={"title": "Twin Metal Loft Bed", "item_highlights": highlights, "bullets": ["x"] * 5, "description": "d" * 700},
        )
        self.assertEqual(highlights, packaged["copy"]["item_highlights"])
        field = FIELD_ALIASES["item_highlight"][0]
        template = template_engine.TemplateInfo(
            path=Path("template.xlsm"), sheet="Template", max_row=20, max_col=1,
            fields={field: 1}, labels={field: "Item Highlight"}, required=[], existing_rows=[],
        )
        from core.template_field_plan import compile_field_requirements
        for mode in ("draft", "submit_ready"):
            requirements = compile_field_requirements(fields=template.fields, labels=template.labels, aliases=FIELD_ALIASES,
                template_requirements=[{"field": field, "required": "Required"}], template_mode=mode)
            for row_type, expected in (("Parent", "pass"), ("Child", "missing_required")):
                decisions = compile_field_decisions(fields=template.fields, labels=template.labels, aliases=FIELD_ALIASES,
                    allowed_values={}, values={}, sources={}, requirements=requirements,
                    row_context={"row_type": row_type}, invalid_candidates={})
                self.assertEqual(expected, decisions[0]["validation_status"])
        coverage = compile_field_coverage(
            fields=template.fields,
            labels=template.labels,
            rows=[{
                "row_type": "Child",
                "sku": "B1",
                "field_values": {},
                "field_decisions": [{
                    "field": field,
                    "validation_status": "missing_required",
                    "requirement_source": "factory",
                    "requirement": "Required",
                    "active": True,
                }],
            }],
            reference={},
        )
        self.assertEqual(1, coverage["business_required_missing_count"])

        from tempfile import TemporaryDirectory
        from core.copy_polish import read_copy_artifact, CopyPolishError
        from core.io import write_json

        with TemporaryDirectory() as tmp:
            job = Path(tmp)
            reports = job / "reports"
            reports.mkdir()
            write_json(reports / "copy_v1.json", {
                "schema_version": "copy-v1", "job_id": "fixture",
                "rows": {}, "groups": [],
                "failures": [{"task": {"child": "B000000001"}, "error": "synthetic group failure"}],
            })
            self.assertEqual({}, read_copy_artifact(job, require_complete=False)["rows"])
            with self.assertRaises(CopyPolishError):
                read_copy_artifact(job, require_complete=True)

        self.assertEqual(("", [], [], ""), template_engine._copy_v1_for_row(
            {"rows": {}}, row_type="Child", sku="T-B000000001",
            asin="B000000001", allow_missing=True,
        ))
        with self.assertRaisesRegex(template_engine.TemplateEngineError, "requires CopyV1 row"):
            template_engine._copy_v1_for_row(
                {"rows": {}}, row_type="Child", sku="T-B000000001",
                asin="B000000001",
            )

        # Exercise the actual template CopyV1 loader: draft may inspect a partial
        # family artifact, while submit-ready must reject the identical artifact.
        from unittest.mock import patch
        from core.plugin import load_plugin
        from core.io import write_json
        from core.copy_polish import CopyPolishError
        with TemporaryDirectory() as tmp:
            job_path = Path(tmp)
            (job_path / "reports").mkdir()
            write_json(job_path / "reports" / "copy_v1.json", {
                "schema_version": "copy-v1", "job_id": "fixture",
                "copy_request_fingerprint": "current-fingerprint",
                "rows": {}, "groups": [],
                "failures": [{"task": {"child": "B000000001"}, "error": "copy group pending"}],
            })
            plugin = load_plugin("bed_frame")
            with (
                patch("core.copy_polish.copy_request_fingerprint", return_value="current-fingerprint"),
                patch("core.template_engine.child_sku", return_value="T-B000000001"),
                patch("core.template_engine.read_product_family",return_value={'family':{'variation_dimensions':['color']}}),
            ):
                draft_copy = template_engine._load_copy_v1(
                    job_path, env={}, mode="draft", children=[{"asin": "B000000001"}],
                    plugin=plugin, job={},
                )
                self.assertEqual({}, draft_copy["rows"])
                with self.assertRaises(CopyPolishError):
                    template_engine._load_copy_v1(
                        job_path, env={}, mode="submit_ready", children=[{"asin": "B000000001"}],
                        plugin=plugin, job={},
                    )

    def test_field_plan_splits_weight_value_and_unit(self) -> None:
        from tests.audit_delivery_fixture import verify_zero_and_template_validation
        verify_zero_and_template_validation(self)
        from core.template_field_plan import field_expects_number, compile_field_requirements
        actual_type='unit_count[marketplace_id=ATVPDKIKX0DER]#1.type[language_tag=en_US].value'
        self.assertFalse(field_expects_number(actual_type))
        self.assertTrue(field_expects_number('unit_count[marketplace_id=ATVPDKIKX0DER]#1.value'))
        decision=compile_field_decisions(fields={actual_type:1},labels={},aliases={},allowed_values={actual_type:['Count']},
            values={actual_type:'Count'},sources={},requirements=[],row_context={},invalid_candidates={})
        self.assertEqual('pass',decision[0]['validation_status'])
        price=FIELD_ALIASES['list_price'][0]
        for required in ('Required','Optional'):
            requirements=compile_field_requirements(fields={price:1},labels={},aliases=FIELD_ALIASES,
                template_requirements=[{'field':price,'required':required}],template_mode='submit_ready')
            self.assertEqual(required,requirements[0]['required'])
        value_field = FIELD_ALIASES["max_weight"][0]
        unit_field = FIELD_ALIASES["max_weight_unit"][0]
        product_id_field = FIELD_ALIASES["product_id"][0]
        unknown_conditional = "occasion_type[marketplace_id=ATVPDKIKX0DER][language_tag=en_US]#1.value"
        template = template_engine.TemplateInfo(
            path=Path("template.xlsm"),
            sheet="Template",
            max_row=20,
            max_col=6,
            fields={
                FIELD_ALIASES["sku"][0]: 1,
                value_field: 2,
                unit_field: 3,
                product_id_field: 4,
                unknown_conditional: 5,
            },
            labels={},
            required=[
                {"field": unit_field, "label": "Weight Unit", "required": "Conditionally Required"},
                {"field": product_id_field, "label": "Product ID", "required": "Conditionally Required"},
                {"field": unknown_conditional, "label": "Occasion", "required": "Conditionally Required"},
            ],
            existing_rows=[],
        )
        plugin = ProductPlugin(category_id="bed_frame", root=Path("."), manifest={})
        row = {
            "sku": "B000000001",
            "row_type": "Child",
            "parent_sku": "PARENT",
            "copy": {"title": "Metal Loft Bed", "bullets": [], "description": ""},
            "attributes": {
                "item_count": "1",
                "package_quantity": "1",
                "max_weight": "330 Pounds",
            },
            "compliance": {"gtin_exempt": True},
            "offer": {},
        }
        plan = compile_template_field_plan(template=template, plugin=plugin, row_data=row)
        values = plan["field_values"]
        self.assertEqual("330", values[value_field])
        self.assertEqual("Pounds", values[unit_field])
        decisions = {item["field"]: item for item in plan["field_decisions"]}
        self.assertTrue(decisions[unit_field]["active"])
        self.assertEqual("paired_value_present", decisions[unit_field]["activation_reason"])
        self.assertFalse(decisions[product_id_field]["active"])
        self.assertIsNone(decisions[unknown_conditional]["active"])
        self.assertEqual("conditional_risk", decisions[unknown_conditional]["validation_status"])
        coverage = compile_field_coverage(fields=template.fields, labels={}, rows=[{'sku':row['sku'],**plan}],reference={})
        self.assertEqual('warning',template_engine._template_coverage_audit(coverage,mode='draft')[0]['severity'])
        self.assertEqual('error',template_engine._template_coverage_audit(coverage,mode='submit_ready')[0]['severity'])
        missing_exemption = compile_template_field_plan(template=template,plugin=plugin,row_data={**row,'compliance':{}})
        missing_id = next(d for d in missing_exemption['field_decisions'] if d['field']==product_id_field)
        self.assertIsNone(missing_id['active']);self.assertEqual('gtin_exemption_unknown',missing_id['activation_reason'])
        import tempfile
        from core.io import file_sha256
        with tempfile.TemporaryDirectory() as tmp:
            from dataclasses import replace
            path=Path(tmp)/'template.xlsm';path.write_bytes(b'current template identity');template=replace(template,path=path)
            record={'template_sha256':file_sha256(path),'sku':row['sku'],'product_type':plugin.product_type,
                'facts_revision':decisions[unknown_conditional]['facts_revision'],'field':unknown_conditional,
                'applicable':False,'reason':'This SKU has no occasion restriction',
                'source':'merchant product specification'}
            explicit=compile_template_field_plan(template=template,plugin=plugin,row_data=row,
                conditional_dispositions=[record])
            resolved=next(d for d in explicit['field_decisions'] if d['field']==unknown_conditional)
            self.assertIs(False,resolved['active']);self.assertEqual('pass',resolved['validation_status'])
            for changed in ('facts','template'):
                if changed=='template':path.write_bytes(b'new template identity')
                changed_row = {**row, 'attributes':{**row['attributes'],'occasion_type':'Christmas'}} if changed=='facts' else row
                with self.assertRaisesRegex(ValueError,'stale'):
                    compile_template_field_plan(template=template,plugin=plugin,row_data=changed_row,
                        conditional_dispositions=[record])
            path.write_bytes(b'current template identity')
            active=compile_template_field_plan(template=template,plugin=plugin,row_data=row,
                conditional_dispositions=[{**record,'applicable':True}])
            self.assertEqual('missing_required',next(d for d in active['field_decisions'] if d['field']==unknown_conditional)['validation_status'])
            declared={k:v for k,v in record.items() if k!='applicable'};declared['value']='Christmas'
            supplied=compile_template_field_plan(template=template,plugin=plugin,row_data=row,
                conditional_dispositions=[declared])
            field=next(d for d in supplied['field_decisions'] if d['field']==unknown_conditional)
            self.assertEqual('Christmas',field['value']);self.assertEqual('pass',field['validation_status'])
            self.assertTrue(field['source'].startswith('operator:'))
            with self.assertRaisesRegex(ValueError,'contradicts'):
                compile_template_field_plan(template=template,plugin=plugin,row_data=row,
                    conditional_dispositions=[{**declared,'field':value_field,'value':'500',
                                               'facts_revision':decisions[value_field]['facts_revision']}])
            with self.assertRaisesRegex(ValueError,'either applicability or a value'):
                compile_template_field_plan(template=template,plugin=plugin,row_data=row,
                    conditional_dispositions=[{**declared,'applicable':True}])

        color_field = FIELD_ALIASES["color"][0]
        hardware_color_field = FIELD_ALIASES["hardware_color"][0]
        parent_decisions = compile_field_decisions(
            fields={color_field: 1, hardware_color_field: 2},
            labels={},
            aliases=FIELD_ALIASES,
            allowed_values={},
            values={},
            sources={},
            requirements=[
                {"field": color_field, "required": "Conditionally Required"},
                {"field": hardware_color_field, "required": "Conditionally Required"},
            ],
            row_context={"row_type": "Parent", "variation_theme": "Color"},
            invalid_candidates={},
        )
        parent_by_field = {item["field"]: item for item in parent_decisions}
        self.assertFalse(parent_by_field[color_field]["active"])
        self.assertFalse(parent_by_field[hardware_color_field]["active"])
        self.assertEqual("pass", parent_by_field[color_field]["validation_status"])
        hardware=compile_field_decisions(fields={hardware_color_field:1},labels={},aliases=FIELD_ALIASES,allowed_values={},
            values={},sources={},requirements=[{'field':hardware_color_field,'required':'Conditionally Required'}],
            row_context={'row_type':'Child'},invalid_candidates={})
        self.assertIsNone(hardware[0]['active']);self.assertEqual('conditional_risk',hardware[0]['validation_status'])
        legal_over_invalid_alias = compile_field_decisions(
            fields={color_field: 1},
            labels={},
            aliases=FIELD_ALIASES,
            allowed_values={color_field: ["White", "Black"]},
            values={color_field: "White"},
            sources={color_field: "variation"},
            requirements=[],
            row_context={"row_type": "Child"},
            invalid_candidates={color_field: "Ivory-ish"},
        )
        self.assertEqual("pass", legal_over_invalid_alias[0]["validation_status"])

        # parent offer stays empty and pounds unit is preserved
        self.assertEqual("", template_engine._inventory_available_candidate(""))
        dimensions = template_engine.template_dimensions_from_facts({"item_weight": "330 Pounds"})
        self.assertEqual("330", dimensions["item_weight"])
        self.assertEqual("Pounds", dimensions["item_weight_unit"])
        cabinet = template_engine.template_dimensions_from_facts(
            {"length": "7.5", "width": "23.5", "height": "28", "product_dimensions": "7.5 x 23.5 x 28 in"},
            category_id="medicine_cabinet",
        )
        self.assertNotIn('item_depth',cabinet,'A cabinet category cannot rename an explicit length axis to depth')
        self.assertEqual(('7.5','23.5'),(cabinet['length'],cabinet['width']))
        self.assertNotIn('length_unit',cabinet,'An unlabeled tuple cannot supply a unit for an assumed axis')
        self.assertEqual("", template_engine.color_map_value("Begonia"))
        self.assertEqual('', template_engine.color_map_value('Begonia', category_id='artificial_tree'))
        self.assertEqual('Multicolor', template_engine.color_map_value('Green and Brown', category_id='artificial_tree'))
        plugin = ProductPlugin(category_id="bed_frame", root=Path("."), manifest={})
        specific = template_engine._family_specific(
            {"normalized_facts": {"item_weight": "66", "item_weight_unit": "Pounds"}},
            plugin,
        )
        self.assertEqual("66", specific["item_weight"])
        self.assertEqual("Pounds", specific["item_weight_unit"])


    def test_tree_species_dropdown_does_not_use_artificiality_as_species(self) -> None:
        from core.template_field_values import color_map_value,light_color_value
        self.assertEqual('',color_map_value('Unknown species',category_id='artificial_tree'))
        self.assertEqual('',light_color_value('artificial_tree',{}))
        tree = ProductPlugin(category_id='artificial_tree', root=Path('.'), manifest={})
        unlit = {'title':'Unlit Christmas Tree','specs':{'light_color':'Warm white'}}
        self.assertNotIn('light_color', template_engine._family_specific(unlit,tree))
        self.assertEqual('No', template_engine._family_specific(unlit,tree)['has_lights'])
        lit = {**unlit, 'variation_values':{'style':'Pre-lit'}, 'specs':{'light_color':'Warm white','light_count':'200'}}
        self.assertEqual('Warm white', template_engine._family_specific(lit,tree)['light_color'])
        self.assertEqual('Yes',template_engine._family_specific(
            {'title':'Pre-lit tree','variation_values':{'style':'Unlit'},
             'specs':{'has_lights':'Yes','light_count':200}},tree)['has_lights'])
        plant_field = FIELD_ALIASES["plant_or_animal_product_type"][0]
        template = template_engine.TemplateInfo(
            path=Path("template.xlsm"),
            sheet="Template",
            max_row=20,
            max_col=2,
            fields={FIELD_ALIASES["sku"][0]: 1, plant_field: 2},
            labels={plant_field: "Plant or Animal Product Type"},
            required=[],
            existing_rows=[],
            allowed_values={plant_field: ["Boxwood", "Cedar", "Ficus", "Palm"]},
        )
        plugin = ProductPlugin(category_id="artificial_tree", root=Path("."), manifest={})
        row = {
            "sku": "B000000001",
            "row_type": "Child",
            "parent_sku": "PARENT",
            "copy": {"title": "Artificial Sesame Leaf Topiary", "bullets": [], "description": ""},
            "attributes": {
                "item_count": "1",
                "package_quantity": "1",
                "plant_or_animal_product_type": "synthetic",
                "tree_type": "synthetic",
                "source_title": "Artificial Sesame Leaf Topiary Tree",
            },
            "compliance": {},
            "offer": {},
        }

        plan = compile_template_field_plan(template=template, plugin=plugin, row_data=row)
        decisions = {item["field"]: item for item in plan["field_decisions"]}

        self.assertNotIn(plant_field, plan["field_values"])
        self.assertNotEqual("invalid_allowed_value", decisions.get(plant_field, {}).get("validation_status"))

        # bed size dropdown uses bed size not physical dimensions
        from unittest.mock import patch
        from core.plugin import load_plugin
        for status, corrected in [('confirmed', 'Black'), ('conflicted', None), ('unconfirmed', None)]:
            subject = {'variation_values': {'Colour': 'White', 'size_name': 'Full', 'style_name': 'Old'},
                'specs': {'color_name': 'White', 'size_class': 'Full', 'style_name': 'Old'},
                'normalized_facts': {'resolved_facts': {
                    'color': {'status': status, 'value': corrected},
                    'size': {'status': status, 'value': 'Twin'},
                    'style': {'status': status, 'value': 'Modern'}}}}
            plugin = load_plugin('bed_frame')
            facts = template_engine._family_specific(subject, plugin)
            with patch.object(template_engine, '_copy_v1_for_row', return_value=('Storage Bed', [], [], '')):
                data = template_engine._build_listing_row_data(plugin=plugin, job={}, child=subject, specific=facts,
                    row_type='Child', sku='B000000001', parent_sku='P', theme='ColorSize', env={}, copy_v1={})
            fields = {FIELD_ALIASES[name][0]: i+1 for i, name in enumerate(('color', 'size', 'style'))}
            template = template_engine.TemplateInfo(path=Path('template.xlsm'), sheet='Template', max_row=20,
                max_col=3, fields=fields, labels={}, required=[], existing_rows=[])
            values = compile_template_field_plan(template=template, plugin=plugin, row_data=data)['field_values']
            for name, value in [('color', corrected), ('size', 'Twin'), ('style', 'Modern')]:
                self.assertEqual(value if status == 'confirmed' else '', values.get(FIELD_ALIASES[name][0], ''))
        size_field = FIELD_ALIASES["size"][0]
        style_field = FIELD_ALIASES["style"][0]
        child = {
            "variation_values": {"color": "Silver"},
            "normalized_facts": {
                "variation": {"color": "Silver"},
                "size": '78"L x 41"W x 43"H',
                "style": "Platform",
            },
            "specs": {
                "size": "Twin",
                "dimensions": '78"L x 41"W x 43"H',
                "style": "Platform",
                "source_title": "Modern Twin Loft Platform Bed",
            },
        }
        variation = template_engine._normalized_variation_values_for_template(
            child,
            {"size": "Twin", "dimensions": '78"L x 41"W x 43"H', "style": "Platform", "source_title": "Modern Twin Loft Platform Bed"},
            child["variation_values"],
        )
        self.assertEqual("Twin", variation["size"])
        from core.product_family import family_variation_axes, family_variation_issues

        family = {'variation_dimensions': ['color', 'size', 'set_name'], 'variation_theme': 'COLOR/SIZE/SET_NAME', 'children': [
            {'asin': asin, 'variation_values': {'color': 'White', 'size': selector, 'set_name': 'Solid Headboard'},
             'normalized_facts': {'resolved_facts': {
                 'size': {'value': 'Twin', 'status': 'confirmed', 'evidence': [{'source': 'title', 'value': 'Twin'}]},
                 'model_number': {'value': model, 'status': 'confirmed', 'evidence': [{'source': 'attributes', 'value': model}]},
             }}} for asin, selector, model in [('B1', 'Twin', 'GT-24'), ('B2', 'Twin XL', 'GX-33')]
        ]}
        axes = family_variation_axes(family, listing_axes=True)
        self.assertEqual(('Twin', 'Solid Headboard (GX-33)'), (axes['B2']['size'], axes['B2']['set_name']))
        self.assertEqual([], family_variation_issues(family, listing_axes=True))
        family['children'][1]['normalized_facts']['resolved_facts'].pop('model_number')
        self.assertEqual(['Duplicate variation tuple: B1 and B2'], family_variation_issues(family, listing_axes=True))
        parent = template_engine._build_listing_row_data(
            plugin=load_plugin('bed_frame'), job={}, child={}, specific={"size": "Twin", "color": "White", "fabric_type": "No Fabric"},
            row_type="Parent", sku="PARENT", parent_sku="", theme="COLOR/SIZE", env={}, copy_v1=None,
        )
        self.assertEqual(("", "", "No Fabric"), tuple(parent["attributes"][key] for key in ("size", "color", "fabric_type")))

        template = template_engine.TemplateInfo(
            path=Path("template.xlsm"),
            sheet="Template",
            max_row=20,
            max_col=2,
            fields={FIELD_ALIASES["sku"][0]: 1, size_field: 2, style_field: 3},
            labels={size_field: "Size"},
            required=[],
            existing_rows=[],
            allowed_values={size_field: ["Twin", "Full", "Queen"], style_field: ["Contemporary", "Modern", "Rustic"]},
        )
        plugin = ProductPlugin(category_id="bed_frame", root=Path("."), manifest={})
        row = {
            "sku": "B000000001",
            "row_type": "Child",
            "parent_sku": "PARENT",
            "copy": {"title": "Twin Loft Bed", "bullets": [], "description": ""},
            "attributes": {
                "item_count": "1",
                "package_quantity": "1",
                **variation,
                "dimensions": '78"L x 41"W x 43"H',
                "source_title": "Modern Twin Loft Platform Bed",
            },
            "compliance": {},
            "offer": {},
        }

        values = compile_template_field_plan(template=template, plugin=plugin, row_data=row)["field_values"]

        self.assertEqual("Twin", values[size_field])
        self.assertNotIn(style_field, values, 'The title cannot select a template fact through token overlap')
        template.allowed_values[size_field].extend(["Queen (U.S. Standard)", "Queen (U.K. Standard)", "King (U.S. Standard)"])
        for source_size, expected in (
            ("Queen", "Queen"),
            ("Queen (U.K. Standard)", "Queen (U.K. Standard)"),
            ("King", "King (U.S. Standard)"),
        ):
            row["attributes"]["size"] = source_size
            compiled = compile_template_field_plan(template=template, plugin=plugin, row_data=row)
            self.assertEqual(expected, compiled["field_values"][size_field])
        template.allowed_values[size_field].remove("Queen")
        row["attributes"]["size"] = "Queen"
        compiled = compile_template_field_plan(template=template, plugin=plugin, row_data=row)
        self.assertEqual("Queen (U.S. Standard)", compiled["field_values"][size_field])
        workbook_row = {**compiled, "row_type": "Child", "sku": "B000000001"}
        source_child = {"asin": "B000000001", "variation_values": {"size": "Twin XL"}, "specs": {"size": "Queen"}}
        self.assertEqual([], template_engine._variation_cell_audit(template, [workbook_row], [source_child], "SIZE", {}))
        other = {**source_child, 'asin':'B000000002', 'variation_values':{'size':'Full'}}
        for mode, severity in [('draft','warning'),('submit_ready','error')]:
            issues = template_engine._variation_cell_audit(template, [workbook_row, {**workbook_row,'sku':other['asin']}],
                [source_child,other], 'SIZE', {}, mode=mode)
            self.assertEqual({(source_child['asin'],severity),(other['asin'],severity)}, {(i['sku'],i['severity']) for i in issues})
        row["attributes"]["style"] = "Modern"
        values = compile_template_field_plan(template=template, plugin=plugin, row_data=row)["field_values"]
        self.assertEqual("Modern", values[style_field])
        parent_facts = template_engine._common_family_values([
            {"material":"Pine Wood"}, {"material":"Engineered Wood, Pine Wood"}])
        self.assertNotIn("material", parent_facts)
        self.assertNotIn("fabric_type", parent_facts)

        # dropdown values never write invalid template values
        fields = {
            FIELD_ALIASES["sku"][0]: 1,
            FIELD_ALIASES["hardware_color"][0]: 2,
            FIELD_ALIASES["room_type"][0]: 3,
            FIELD_ALIASES["special_feature"][0]: 4,
            FIELD_ALIASES["size"][0]: 5,
            FIELD_ALIASES["country"][0]: 6,
            FIELD_ALIASES["inventory_available"][0]: 7,
        }
        allowed = {
            FIELD_ALIASES["hardware_color"][0]: ["Gold", "Silver"],
            FIELD_ALIASES["room_type"][0]: ["Bathroom"],
            FIELD_ALIASES["special_feature"][0]: ["Adjustable Shelf"],
            FIELD_ALIASES["size"][0]: ["Small", "Large"],
            FIELD_ALIASES["country"][0]: ["CN"],
            FIELD_ALIASES["inventory_available"][0]: ["Yes", "No"],
        }
        template = template_engine.TemplateInfo(
            path=Path("template.xlsm"),
            sheet="Template",
            max_row=20,
            max_col=8,
            fields=fields,
            labels={},
            required=[],
            existing_rows=[],
            allowed_values=allowed,
        )
        plugin = ProductPlugin(category_id="bathroom_cabinet", root=Path("."), manifest={})
        row = {
            "sku": "B000000001",
            "row_type": "Child",
            "parent_sku": "PARENT",
            "copy": {"title": "Bathroom Cabinet", "bullets": [], "description": ""},
            "attributes": {
                "item_count": "1",
                "package_quantity": "1",
                "hardware_color": "Brown",
                "room_type": "Powder Room",
                "special_feature": "Random marketing phrase",
                "size": "18m",
            },
            "compliance": {"country": "China"},
            "offer": {"inventory_available": True},
        }

        plan = compile_template_field_plan(template=template, plugin=plugin, row_data=row)
        values = plan["field_values"]

        for field, allowed_values in allowed.items():
            self.assertNotIn(values.get(field, ""), {"Brown", "Powder Room", "Random marketing phrase", "18m"})
            if values.get(field):
                self.assertIn(values[field], allowed_values)
        decisions = {item["field"]: item for item in plan["field_decisions"]}
        self.assertEqual("CN", values[FIELD_ALIASES["country"][0]])
        self.assertEqual("Yes", values[FIELD_ALIASES["inventory_available"][0]])
        self.assertEqual(
            "optional_invalid_allowed_value",
            decisions[FIELD_ALIASES["hardware_color"][0]]["validation_status"],
        )

        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from core.io import file_sha256
        from core.job import create_job
        from core.plugin import load_plugin
        from core.template_field_plan import group_field_blockers
        with TemporaryDirectory() as tmp:
            plugin=load_plugin('bathroom_cabinet')
            job=create_job(plugin=plugin,seed_asin='B000000001',brand='Fixture',sku_prefix='FIX',out_root=tmp)
            door=FIELD_ALIASES['door_style'][0]
            template=template_engine.TemplateInfo(path=Path(job)/'original.xlsm',sheet='Template',max_row=10,max_col=1,
                fields={door:1},labels={door:'Door Style'},required=[{'field':door,'required':'Required'}],existing_rows=[],
                allowed_values={door:['Recessed Panel','Glass Front']})
            template.path.write_bytes(b'Verified template fixture')
            row={'sku':'FIX-B000000001','row_type':'Child','attributes':{'door_style':'Fluted','item_count':'1','package_quantity':'1'}}
            def preflight(*,job_dir,plugin,phase,work_children,job_input):
                values=compile_template_field_plan(template=template,plugin=plugin,row_data=row,
                    conditional_dispositions=job_input['conditional_dispositions'])
                rows=[{**row,**values}]
                return {'rows':rows,'blocker_groups':group_field_blockers(rows)}
            original=preflight(job_dir=job,plugin=plugin,phase='source',work_children=(),job_input={'conditional_dispositions':[]})
            self.assertEqual('template_mapping',original['blocker_groups'][0]['owner'])
            field_rev=original['rows'][0]['field_decisions'][0]['facts_revision']
            record={'template_sha256':file_sha256(template.path),'sku':row['sku'],'product_type':plugin.product_type,
                'facts_revision':field_rev,'field':door,'value':'Recessed Panel','source':'bound same-SKU door image',
                'reason':'Panel visibly set into frame'}
            with patch('core.template_engine.preflight_template_inputs',side_effect=preflight):
                result=template_engine.update_template_dispositions(job,plugin,records=[record],
                    expected_job_sha256=file_sha256(Path(job)/'job.json'),decision_id='same-sku-door',reason='Verify the exact dropdown mapping')
            self.assertEqual([],result['remaining_blocker_groups'])



    def test_field_plan_owns_mode_specific_main_image_readiness(self) -> None:
        main_field = IMAGE_FIELDS["main"]
        other_field = IMAGE_FIELDS["other1"]
        template = template_engine.TemplateInfo(
            path=Path("template.xlsm"), sheet="Template", max_row=20, max_col=2,
            fields={main_field: 1}, labels={}, required=[], existing_rows=[],
        )
        plugin = ProductPlugin(category_id="bed_frame", root=Path("."), manifest={})
        row = listing_data.row(
            row_type="Child", sku="B000000001", asin="B000000001",
            images={"main": "", "other": []},
            attributes={"item_count": "1", "package_quantity": "1"},
        )
        draft = compile_template_field_plan(template=template, plugin=plugin, row_data=row)
        submit = compile_template_field_plan(
            template=template, plugin=plugin, row_data=row, template_mode="submit_ready",
        )
        self.assertEqual("pass", {item["field"]: item for item in draft["field_decisions"]}[main_field]["validation_status"])
        self.assertEqual("missing_required", {item["field"]: item for item in submit["field_decisions"]}[main_field]["validation_status"])
        preview=compile_template_field_plan(template=template,plugin=plugin,row_data=row,
            template_mode='submit_ready',preflight=True)
        self.assertEqual('awaiting_upstream',preview['field_decisions'][0]['validation_status'])
        self.assertFalse(preview['field_values'].get(main_field),'Preflight must not fabricate a published URL')
        quantity=FIELD_ALIASES['quantity'][0]
        template.fields[quantity]=2
        preview=compile_template_field_plan(template=template,plugin=plugin,row_data=row,
            template_mode='submit_ready',preflight=True)
        decisions={d['field']:d['validation_status'] for d in preview['field_decisions']}
        self.assertEqual('missing_required',decisions[quantity],'Business facts cannot be deferred to generation')

        from tempfile import TemporaryDirectory
        from core.paths import FACTORY_ROOT
        from openpyxl import load_workbook
        bed_frame = template_engine.analyze_template(FACTORY_ROOT/'templates/BED_FRAME.xlsm')
        row['attributes']['model_number'] = 'REF-001'
        row['attributes']['item_weight'] = 'unconfirmed'
        row['compliance'].update(product_type='BED_FRAME',brand='Fixture',gtin_exempt=True)
        unknown = {FIELD_ALIASES[alias][0] for alias in ('model_name','is_fragile')}
        weight = FIELD_ALIASES['item_weight'][0]
        draft_bed = compile_template_field_plan(template=bed_frame,plugin=plugin,row_data=row,template_mode='draft')
        self.assertTrue((unknown | {weight}).isdisjoint(draft_bed['field_values']))
        coverage = compile_field_coverage(fields=bed_frame.fields,labels=bed_frame.labels,rows=[draft_bed],reference={})
        self.assertLessEqual(unknown,{item['field'] for item in coverage['unfilled_required_fields']})
        self.assertIn(weight,{item['field'] for item in coverage['invalid_values']})
        for mode,severity in (('draft','warning'),('submit_ready','error')):
            audit={r['field']:r['severity'] for r in template_engine._template_coverage_audit(coverage,mode=mode)}
            self.assertEqual((severity,severity),(audit['template_required_fields'],audit['template_allowed_values']))
        from core.plugin import load_plugin
        bed_plugin=load_plugin('bed_frame')
        from core.job import read_business_input
        job={'seller_id':'safeplus','brand':'safeplus','marketplace':'US','seed_asin':'B000000001','category_id':'bed_frame'}
        job['business_input']=read_business_input(FACTORY_ROOT/'configs/business_profiles/safeplus_us_bed_frame.json',job)
        declared=template_engine._build_listing_row_data(plugin=bed_plugin,job=job,child={'asin':'B000000001'},
            specific={},row_type='Child',sku='B000000001',asin='B000000001',parent_sku='FAMILY',theme='',env={},
            copy_v1=None,template_mode='submit_ready')
        row['compliance']['is_fragile']=declared['compliance']['is_fragile']
        row['attributes']['size']='Queen'
        warning_fields=bed_plugin.merged_config()['template']['delivery_warning_fields']
        for category in ('medicine_cabinet','bathroom_cabinet','artificial_tree'):
            self.assertEqual(warning_fields,load_plugin(category).merged_config()['template']['delivery_warning_fields'])
        final=compile_template_field_plan(template=bed_frame,plugin=bed_plugin,row_data=row,template_mode='submit_ready',
                                          delivery_warning_fields=warning_fields)
        final_coverage=compile_field_coverage(fields=bed_frame.fields,labels=bed_frame.labels,rows=[final],reference={})
        blanks={r['field'] for r in final_coverage['delivery_blank_fields']}
        self.assertEqual({FIELD_ALIASES[alias][0] for alias in ('fabric_type','model_name','shape','assembly_required','finish_type')},blanks)
        self.assertTrue(blanks.isdisjoint(final['field_values']))
        self.assertEqual('No',final['field_values'][FIELD_ALIASES['is_fragile'][0]])
        self.assertEqual('Queen (U.S. Standard)',final['field_values'][FIELD_ALIASES['size'][0]])
        final_audit={r['field']:r['severity'] for r in template_engine._template_coverage_audit(final_coverage,mode='submit_ready')}
        self.assertTrue(all(final_audit[field]=='warning' for field in blanks))
        self.assertEqual('error',final_audit['template_allowed_values'],'A malformed measured value remains visible')
        with TemporaryDirectory() as tmp:
            workbook = template_engine.write_plan_workbook({'template_path':str(bed_frame.path),
                'template':{'sheet':bed_frame.sheet,'data_start_row':bed_frame.data_start_row},'rows':[draft_bed]},
                Path(tmp)/'bed-frame-draft.xlsm')
            book=load_workbook(workbook,read_only=True,keep_vba=True)
            try:
                start=bed_frame.data_start_row
                cells=next(book[bed_frame.sheet].iter_rows(min_row=start,max_row=start,values_only=True))
                for field in unknown | {weight}:
                    self.assertIsNone(cells[bed_frame.fields[field]-1])
                self.assertEqual('REF-001',cells[bed_frame.fields[FIELD_ALIASES['model_number'][0]]-1])
            finally:
                template_engine._close_workbook(book)
        copy_audit=listing_data.validate({'source_child_count':1,'children':[row]},require_main_image=False,draft=True)
        self.assertEqual({'description':'warning','title':'warning'}, {r['field']:r['severity'] for r in copy_audit})

        from core.template_field_plan import compile_field_plan
        image_plan = compile_field_plan(
            fields={main_field: 1, other_field: 2}, labels={}, aliases={},
            semantic_values={}, images={"main": "", "other": ["https://example.com/source-scene.jpg"]},
            image_fields=IMAGE_FIELDS,
        )
        self.assertNotIn(main_field, image_plan["field_values"])
        self.assertEqual("https://example.com/source-scene.jpg", image_plan["field_values"][other_field])

        from core.template_field_plan import fit_template_image_slots
        from core.publish import _required_rows_from_published
        from core.release_manifest import _assign_required_slots, approved_release_rows
        names = ['scene', 'func', 'size', *(f'size_{n:02d}' for n in range(2,10))]
        rows = [dict(child='C', role=role, role_prefix=role.split('_')[0], final_decision='approved',
                     required_slot=False) for role in names]
        counts={'scene':1,'func':1,'size':1}
        ordinary=[dict(r) for r in rows]
        _assign_required_slots(ordinary, counts)
        self.assertEqual({'scene','func','size'}, {r['role'] for r in ordinary if r['required_slot']})
        # A specifically requested late slot must survive template truncation.
        _assign_required_slots(rows, counts, selected_roles=('scene','func','size_09'))
        release=dict(rows=rows,children={'C':{}},required_role_counts=counts)
        approved=approved_release_rows(release)
        keys={('C',r['role']) for r in approved}
        _,missing=_required_rows_from_published(release,approved,keys-{('C','size_09')})
        self.assertEqual(['C/size:0/1'],missing)
        kept,omitted=fit_template_image_slots(approved)
        self.assertEqual(8,len(kept))
        self.assertTrue({'scene','func','size_09'} <= {r['role'] for r in kept})
        self.assertFalse(any(r['required_slot'] for r in omitted))
        self.assertEqual((kept,[]),fit_template_image_slots(kept))
        promoted=dict(omitted[-1],template_priority='highlight')
        ranked,_=fit_template_image_slots([*kept,promoted])
        self.assertEqual(promoted,ranked[0])
        self.assertTrue(all(r in ranked for r in approved if r['required_slot']))
        with self.assertRaisesRegex(ValueError,'capacity'):
            fit_template_image_slots([dict(r,required_slot=True) for r in rows])


if __name__ == "__main__":
    unittest.main()
