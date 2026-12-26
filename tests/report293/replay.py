"""Offline regression for the actual report condition, summary and issue shell."""
import csv,json,os,shutil,subprocess,tempfile,sys
from pathlib import Path
import yaml
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/"scripts"))
from install_smoke import select

assert __debug__
os.chdir(Path(__file__).resolve().parent)
workflow='.github/workflows/install-smoke.yml'
def load(ref):
 return yaml.safe_load(subprocess.check_output(['git','show',ref+':'+workflow]))
pr=load('eb1f322f18480d85f74b64070c158f15e4b93e7f')
candidate=yaml.safe_load(Path('../../'+workflow).read_text())
assert pr['jobs']['smoke']==candidate['jobs']['smoke']
assert pr[True]==candidate[True] and pr['permissions']==candidate['permissions']
job=candidate['jobs']['report']
assert job['if']==pr['jobs']['report']['if']
assert job['permissions']=={'contents':'read'}
assert job['steps'][:-1]==pr['jobs']['report']['steps'][:-1]
assert 'env' not in job['steps'][-1]
assert 'gh ' not in job['steps'][-1]['run']
steps=candidate['jobs']['smoke']['steps']
upload=next(s for s in steps if s.get('uses','').startswith('actions/upload-artifact'))
assert upload['if']=='always()' and upload['with']==dict(name='install-report',path='install-report.json')
summary=next(s['run'] for s in steps if s.get('name')=='Summarize')
index={'packages':[dict(name=n,artifacts={arch:{'size':1}}) for n,arch in
 [(x,'windows-x64') for x in ['kubectl','edit','ouch','fd','jq','bat','glow']]+[('arm-only','windows-arm64')]]}
def chosen(mode,packages,week):
 rows,missing=select(index,mode,packages,'',week)
 return [n for n,_ in rows],missing
previous=set(chosen('core-rotation','',1)[0])-{'kubectl'}
assert previous and not previous.intersection(chosen('core-rotation','',2)[0])
print('Prior failure outside week 2:',previous,'and arm-only/windows-arm64')
cases=[]
def add(name,event='workflow_dispatch',branch='main',packages='',mode='core',week=2,has='true'):
 ctx=dict(github=dict(event_name=event,ref='refs/heads/'+branch),inputs=dict(packages=packages,mode=mode) if event=='workflow_dispatch' else {},needs=dict(smoke=dict(outputs=dict(has_report=has))))
 cases.append((name,ctx,'list' if packages else mode,packages,week))
add('single',packages='edit')
add('multiple',packages='edit,ouch')
add('explicit-branch',branch='test/check',packages='edit')
add('explicit-missing',packages='edit,arm-only')
add('only-missing',packages='arm-only')
add('branch-core',branch='test/check')
add('branch-rotation',branch='test/check',mode='core-rotation')
add('default-core')
add('default-rotation',mode='core-rotation')
add('PR',event='pull_request')
add('no-artifact',event='schedule',has='false')
for week in range(1,7):add('schedule-'+str(week),event='schedule',mode='core-rotation',week=week)
with tempfile.TemporaryDirectory() as td,open(os.environ.get('CALLS_FILE',os.devnull),'w') as output:
 root=Path(td)
 for cmd in ('python','python3','date','cat'):
  (root/cmd).symlink_to(shutil.which('python3' if cmd=='python' else cmd))
 mock=root/'gh'
 mock.write_text("""#!/bin/bash
echo "$1 $2" >>calls
if [[ "$1 $2" == "issue list" ]]; then echo "$ID"; fi
""")
 mock.chmod(0o700)
 w=csv.writer(output)
 w.writerow(['snapshot','case','tested','missing','failure','issue','enabled','gh operations'])
 for label,flow in [('main',load('86a4ae20f38180749dd652a2e3bfd86eb0d2e375')),('pr293',pr),('candidate',candidate)]:
  report=flow['jobs']['report']
  flags=json.loads(subprocess.check_output(['node','eval.mjs'],input=json.dumps([report['if'],[c[1] for c in cases]]),text=True))
  count=closed=green_calls=0
  for (name,ctx,mode,pkgs,week),flag in zip(cases,flags,strict=True):
   enabled=flag=='true'
   assert enabled==(name not in ('PR','no-artifact') and (not pkgs or label=='main'))
   selected,missing=chosen(mode,pkgs,week)
   for stage in (['pass','install'] if selected else ['pass']):
    for existing in ('','99'):
     env=dict(PATH=td,HOME=td,ID=existing,GH_TOKEN='mock',GITHUB_STEP_SUMMARY=td+'/summary')
     if label=='pr293':env['GH_REPO']='offline/fixture'
     if label=='candidate':del env['GH_TOKEN']
     calls=root/'calls';calls.write_text('')
     file=root/'install-report.json'
     results=[dict(stage=stage if i==0 else 'pass',name=n,version='1',type='zip',size=1,detail='fixture') for i,n in enumerate(selected)]
     data=dict(mode=mode,week=week,tested=len(results),missing=missing,results=results,failed=[r for r in results if r['stage']!='pass'])
     if name!='no-artifact':
      if name=='default-core':data['missing']=['unavailable']
      file.write_text(json.dumps(data))
      before=file.read_bytes()
      (root/'summary').write_text('')
      subprocess.run(['/bin/bash','-e','-c',summary],cwd=root,env=env,check=True,stdout=subprocess.DEVNULL)
      assert 'tested' in (root/'summary').read_text()
      if enabled:subprocess.run(['/bin/bash','-e','-c',report['steps'][-1]['run']],cwd=root,env=env,check=True)
      if label=='candidate':
       text=(root/'summary').read_text()
       assert ('Install smoke (windows-x64,' in text)==enabled
       if enabled:
        assert f"{len(data['failed'])} failed, {len(data['missing'])} missing." in text
        for r in data['failed']:assert f"**{r['name']}**" in text
      assert file.read_bytes()==before
      file.unlink()
     actual=calls.read_text().splitlines()
     expected=[]
     if enabled and label!='candidate':
      expected=['label create','issue list']
      if data['failed']:expected+=['issue edit','issue comment'] if existing else ['issue create']
      elif existing:expected+=['issue close']
     assert actual==expected,(label,name,actual,expected)
     w.writerow([label,name,selected,data['missing'],stage,existing,enabled,actual])
     count+=1;closed+=int('issue close' in actual);green_calls+=int(stage=='pass' and bool(actual))
  print(label,'cases',count,'mock closures',closed,'green runs calling gh',green_calls)
  if label=='candidate':assert closed==green_calls==0
print('PASS')

from red_cases import replay_red
with tempfile.TemporaryDirectory() as td:
 root=Path(td)
 for cmd in ('python','python3','date','cat'):
  (root/cmd).symlink_to(shutil.which('python3' if cmd=='python' else cmd))
 (root/'gh').touch(mode=0o700)
 replay_red(root,candidate,summary,chosen,dict(PATH=td,HOME=td,GH_TOKEN='mock',
            GH_REPO='offline/fixture',GITHUB_STEP_SUMMARY=td+'/summary'))
