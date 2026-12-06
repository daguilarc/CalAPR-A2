"""Diego's annual and reported unrestricted map selections must retain their counts."""
from copy import deepcopy
import itertools
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
import sys
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the repo root, which holds `maps`
from maps import build_maps as m  # noqa: E402


def fixture(width=69, one_row=False):
    records = []
    for year, city, factor in [(2018, 'Alpha', 1), (2024, 'Beta', 3), (2024, 'Test County', 5), (2017, 'Alpha', 7)]:
        row = dict(YEAR=year, JURIS_NAME=city, CNTY_NAME='Test', UNIT_CAT='5+', TENURE='OWNER', DR_TYPE='DB',
                   DEM_DES_UNITS=2, NO_ENTITLEMENTS=30*factor, NO_BUILDING_PERMITS=20*factor, NO_OTHER_FORMS_OF_READINESS=10*factor,
                   EXTR_LOW_INCOME_UNITS=999)
        for stage in m.STAGE_METADATA:
            prefix = stage['prefix']
            tiers = [('VLOW', 1), ('LOW', 2), ('MOD', 4), ('EXTREMELY_LOW', 3), ('ACUTELY_LOW', 4)]
            for tier, number in tiers:
                for part in ('ndr', 'dr'):
                    col = f'{prefix + "_" if prefix else ""}{tier}_INCOME_{part.upper()}'
                    row[col] = (number if part == 'ndr' else 10*number)*factor
            above = f'{prefix + "_" if prefix else ""}ABOVE_MOD_INCOME'
            row[above] = 8*factor
        for index in range(width - len(row)):
            row[f'UNUSED_{index}'] = 'not loaded'
        records.append(row)
    if one_row:
        records = [records[0].copy()]
        records[0]['YEAR'] = 2025
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)/'fixture.csv'; pd.DataFrame(records).to_csv(path,index=False)
        input_width = len(pd.read_csv(path, nrows=0).columns)
        loaded_frame, _ = m.apr_data._load_and_derive_apr_dataframe(path)
        rows, stats = m.prepare_rows(path)
    features=[]
    for kind,name in [('county_whole',''),('county_residual',''),('city','Alpha'),('city','Beta')]:
        features.append(dict(type='Feature',geometry={'type':'Polygon','coordinates':[[[0,0],[1,0],[1,1],[0,0]]]},properties=dict(feature_id=str(len(features)),geo_type=kind,city_name=name,county_name='Test',county_fips='001',population=100)))
    geometry,data=m.build_cube(rows,dict(type='FeatureCollection',features=features))
    return rows,stats,geometry,data,loaded_frame.columns,input_width


def permit_units_by_year(records):
    """Run records through prepare_rows (build_maps' year bucketing) and sum building-permit units per year."""
    full = []
    for record in records:
        row = dict(JURIS_NAME='Alpha', CNTY_NAME='Test', UNIT_CAT='5+', TENURE='OWNER', DR_TYPE='DB',
                   DEM_DES_UNITS=0, NO_ENTITLEMENTS=0, NO_BUILDING_PERMITS=0, NO_OTHER_FORMS_OF_READINESS=0)
        for stage in m.STAGE_METADATA:
            prefix = stage['prefix'] + '_' if stage['prefix'] else ''
            for tier in ('VLOW', 'LOW', 'MOD', 'EXTREMELY_LOW', 'ACUTELY_LOW'):
                row[f'{prefix}{tier}_INCOME_NDR'] = row[f'{prefix}{tier}_INCOME_DR'] = 0
            row[f'{prefix}ABOVE_MOD_INCOME'] = 0
        full.append({**row, **record})
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)/'permits.csv'; pd.DataFrame(full).to_csv(path, index=False)
        rows, _ = m.prepare_rows(path)
    return {year: float(rows.loc[rows['year'].eq(i), 'BP_net'].sum()) for i, year in enumerate(m.BUCKETS['year'])}


class MapSelections(unittest.TestCase):
    def test_stage_counts_in_its_date_year_row(self):
        """Failure caught: the map counts a stage in another year than the cleaned row's YEAR. The cleaning script has
        already moved a permit dated 2025 from a 2024 filing onto a 2025 row and blanked it on the 2024 row; the map
        must count it in 2025, so Diego's annual map readers see units in the right year."""
        units = 7
        # New convention: the 2024 filing has the stage blanked; the 2025 row holds the relocated stage.
        by_year = permit_units_by_year([dict(YEAR=2024), dict(YEAR=2025, NO_BUILDING_PERMITS=units)])
        self.assertEqual(by_year[2025], units)
        self.assertEqual(by_year[2024], 0)
    def test_index_base_matches_release(self):
        """Failure caught: the published page's asset paths (Plotly script, map data, geometry base) name another
        release or a file that does not exist; Diego's map readers lose the 2018–2025 release. This checks the paths
        the page names, not a browser's fetch."""
        page = Path(__file__).resolve().parents[1] / 'docs' / 'index.html'
        html = page.read_text()
        release = 'data/releases/2018-2025/'
        script = re.search(r'<script src="([^"]*plotly\.min\.js)"', html).group(1)
        map_data = re.search(r'href="([^"]*map_data\.json)"', html).group(1)
        base = re.search(r'const base = "([^"]+)"', html).group(1)
        self.assertEqual(script, release + 'plotly.min.js')
        self.assertEqual(map_data, release + 'map_data.json')
        self.assertEqual(base, release.rstrip('/'))
        for path in (script, map_data, f'{base}/maps.geojson'):
            self.assertTrue((page.parent / path).is_file(), path)

    def test_index_ali_note_matches_the_release(self):
        """Failure caught: the page's ALI note states figures the published release does not hold (they were once
        typed by hand and went stale); Diego's map readers are told the wrong area, stage or rate."""
        root = Path(__file__).resolve().parents[1]
        summary = json.loads((root / 'docs/data/releases/2018-2025/provenance.json').read_text())['ali_summary']
        note = re.search(r'<p>From 2018–2025, (.*?)</p>', (root / 'docs/index.html').read_text()).group(1)
        expected = (f"{summary['reporting_areas']} of {summary['eligible_areas']} eligible city and unincorporated county "
                    f"areas with positive population ({summary['reporting_share_pct']:.2f}%)")
        self.assertIn(expected, note)
        self.assertIn(f"{summary['top_area'].title()} {summary['top_stage']} had the highest rate, with "
                      f"{summary['top_units']} units and a fixed 2020–2024 ACS population of {summary['top_population']:,} "
                      f"({summary['top_rate_per_1000']:.2f} per 1,000)", note)

    def test_usecols_projects_69_column_input(self):
        """Failure caught: map loading retains unused export columns; Diego runs T2.9 maps."""
        rows, stats, _, _, loaded_columns, input_width = fixture(width=69, one_row=True)
        self.assertEqual(input_width, 69)
        self.assertEqual(stats['years'], [2025])
        self.assertEqual(rows['ENT_vlow_dr'].tolist(), [80])
        self.assertFalse(any(column.startswith('UNUSED_') for column in loaded_columns))
        self.assertIn('YEAR', loaded_columns)

    def test_vli_plus_fold_reads_every_low_tier_and_rejects_a_missing_one(self):
        """Failure caught: map readers omit a low tier, or silently read a header without one; Diego cannot publish
        complete 2025 counts."""
        columns = [f'{stage["prefix"] + "_" if stage["prefix"] else ""}{tier}_INCOME_{part.upper()}'
                   for stage in m.STAGE_METADATA
                   for tier in ('VLOW', 'EXTREMELY_LOW', 'ACUTELY_LOW')
                   for part in ('dr', 'ndr')]
        self.assertEqual(m.income_col_names(columns, '', 'VLOW', 'dr'),
                         ['VLOW_INCOME_DR', 'EXTREMELY_LOW_INCOME_DR', 'ACUTELY_LOW_INCOME_DR'])
        with self.assertRaisesRegex(ValueError, 'EXTREMELY_LOW_INCOME_DR, ACUTELY_LOW_INCOME_DR'):
            m.income_col_names(['VLOW_INCOME_DR'], '', 'VLOW', 'dr')
        affordability = next(axis for axis in m.axis_manifest() if axis['key'] == 'affordability')
        labels = {choice['key']: choice['label'] for choice in affordability['choices']}
        self.assertEqual(labels['vlow'], 'VLI+')
        self.assertEqual(labels['vlow_low'], 'Low + VLI+')

    def test_reported_unrestricted_and_existing_net(self):
        """§10.1 failure caught: the asserted behavior “reported unrestricted and existing net” regresses; Diego, who publishes annual map counts, could receive an incorrect result for that case."""
        rows,stats,_,data,_,_=fixture()
        self.assertEqual(stats['rows_in_year_range'],3)
        for stage in m.STAGE_METADATA:
            key=stage['key']
            np.testing.assert_equal(rows[key+'_nonrestricted'].to_numpy(),[22,66,110])
            np.testing.assert_equal(rows[key+'_low_dr'].to_numpy(),[20,60,100])
            np.testing.assert_equal(rows[key+'_vlow_dr'].to_numpy(),[80,240,400])
        self.assertEqual(rows['ENT_net'].tolist(),[30,90,150])
        self.assertEqual(rows['BP_net'].tolist(),[18,58,98])
        self.assertEqual(rows['CO_net'].tolist(),[10,30,50])
        self.assertEqual(rows['ENT_eli_extreme_dr'].tolist(),[30,90,150])
        self.assertEqual(next(c['measures'] for c in data['axes'][5]['choices'] if c['key']=='all'), ['net'])
        eli_alpha = m.compose_counts(data, {'stage':'ENT','affordability':'eli_extreme'})[2]
        self.assertEqual(eli_alpha, 30)
        eli = next(choice for choice in next(axis for axis in data['axes'] if axis['key']=='affordability')['choices']
                   if choice['key']=='eli_extreme')
        self.assertEqual(eli['label'], 'Extremely low (Deed-restricted)')
        self.assertIn('deed-restricted columns only', eli['explanation'])
        # ALI1: acutely low has the same standing as extremely low.
        self.assertEqual(rows['ENT_ali_acute_dr'].tolist(),[40,120,200])
        ali_alpha = m.compose_counts(data, {'stage':'ENT','affordability':'ali_acute'})[2]
        self.assertEqual(ali_alpha, 40)
        ali = next(choice for choice in next(axis for axis in data['axes'] if axis['key']=='affordability')['choices']
                   if choice['key']=='ali_acute')
        self.assertEqual(ali['label'], 'Acutely low (Deed-restricted)')
        self.assertIn('deed-restricted columns only', ali['explanation'])
        self.assertEqual(next(c['label'] for c in data['axes'][5]['choices'] if c['key']=='all'), 'All Income + No Deed Restriction')
        self.assertEqual(rows['ENT_nonrestricted'].tolist(),[22,66,110])
        # An unrestricted-only group must survive the cube's activity filter.
        only=rows.iloc[:1].copy(); only[m.PRIMITIVES]=0; only['CO_nonrestricted']=11
        _,active=m.build_cube(only,{'features':fixture()[2]['features']})
        self.assertEqual(m.compose_counts(active,{'affordability':'none'})[0],11)

    def test_annual_additivity_county_identity_and_named_schema(self):
        """§10.1 failure caught: the asserted behavior “annual additivity county identity and named schema” regresses; Diego, who publishes annual map counts, could receive an incorrect result for that case."""
        _,_,_,data,_,_=fixture()
        for housing,stage,tenure,program,income in itertools.product(*[[c['key'] for c in a['choices']] for a in data['axes'] if a['key'] in ('housing','stage','tenure','program','affordability')]):
            # Axis order is housing,stage,tenure,program,affordability.
            selection=dict(zip(('housing','stage','tenure','program','affordability'),(housing,stage,tenure,program,income)))
            all_years=m.compose_counts(data,selection)
            annual=sum((m.compose_counts(data,{**selection,'year':str(y)}) for y in m.BUCKETS['year']))
            np.testing.assert_equal(all_years,annual)
        atomic=np.asarray(data['partitions']); dims=5
        for buckets in set(map(tuple,atomic[:,1:dims])):
            selected=atomic[(atomic[:,1:dims]==buckets).all(axis=1)]
            by_feature={int(row[0]):row[dims:] for row in selected}
            np.testing.assert_equal(by_feature.get(0,np.zeros(len(m.PRIMITIVES))),sum((by_feature.get(i,np.zeros(len(m.PRIMITIVES))) for i in (1,2,3))))
        reordered=deepcopy(data); order=list(reversed(range(len(data['row_schema']))))
        reordered['row_schema']=[data['row_schema'][i] for i in order]
        reordered['partitions']=[[r[i] for i in order] for r in data['partitions']]
        np.testing.assert_equal(m.compose_counts(data,{'affordability':'none','year':'2024'}),m.compose_counts(reordered,{'affordability':'none','year':'2024'}))

    def test_html_runtime_matches_python_and_rejects_old_schema(self):
        """§10.1 failure caught: the asserted behavior “html runtime matches python and rejects old schema” regresses; Diego, who publishes annual map counts, could receive an incorrect result for that case."""
        _,_,geometry,data,_,_=fixture()
        script=Path(__file__).resolve().parents[1].joinpath('docs/index.html').read_text().split('<script>')[1].split('</script>')[0]
        # Execute the shipped load handler, change listeners and composer with DOM/Plotly stand-ins.
        harness=r'''
const fs=require('fs'),vm=require('vm');const input=JSON.parse(fs.readFileSync(0,'utf8'));
const elements={};function element(){return {children:[],value:'',textContent:'',append(x){this.children.push(x)},addEventListener(k,f){this[k]=f},setAttribute(){}}}
for(const id of ['status','map-chart','map-controls'])elements[id]=element();
let loader;global.window={innerWidth:1200,addEventListener(k,f){loader=f}};global.document={getElementById:id=>elements[id],createElement:()=>element()};
global.fetch=async url=>({ok:true,json:async()=>url.endsWith('map_data.json')?input.data:input.geometry});
let captured;global.Plotly={react(chart,traces,layout){captured=traces[0];chart.layout=layout;return {then(){return {catch(){}}}}}};window.Plotly=Plotly;
vm.runInThisContext(input.script);(async()=>{await loader();if(input.data.schema_version===2){console.log(JSON.stringify({status:elements.status.textContent}));return;}
const selects=Object.fromEntries(elements['map-controls'].children.map((l,i)=>[input.data.axes[i].key,l.children[0]]));let results=[];
for(const selection of input.selections){for(const axis of input.data.axes)selects[axis.key].value=selection[axis.key]??axis.default;selects.year.change();results.push(captured.customdata.map(x=>x[0]));}console.log(JSON.stringify({results,defaults:input.data.axes.map(a=>[a.key,a.default])}));})();
'''
        selections=[dict(stage=s['key'],affordability=c['key'],year=y,geography='whole_counties') for s in m.STAGE_METADATA for c in data['axes'][5]['choices'] for y in ['all',*map(str,m.BUCKETS['year'])]]
        for reorder in (False,True):
            payload=deepcopy(data)
            if reorder:
                order=list(reversed(range(len(data['row_schema']))));payload['row_schema']=[data['row_schema'][i] for i in order];payload['partitions']=[[r[i] for i in order] for r in data['partitions']]
            result=json.loads(subprocess.check_output(['node','-e',harness],input=json.dumps(dict(data=payload,geometry=geometry,script=script,selections=selections)).encode()))
            for selection,actual in zip(selections,result['results']):self.assertEqual(actual,[m.compose_counts(payload,selection)[0]])
        data['schema_version']=2
        result=json.loads(subprocess.check_output(['node','-e',harness],input=json.dumps(dict(data=data,geometry=geometry,script=script,selections=[])).encode()))
        self.assertIn('schema do not match',result['status'])

if __name__=='__main__':unittest.main()
