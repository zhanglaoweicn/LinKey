import json,os,sqlite3,sys
from pathlib import Path
root=Path(os.environ['DEEPTUTOR_HOME'])
if os.environ.get('USERNAME') != 'WDAGUtilityAccount' or root != Path(os.environ['APPDATA'])/'app.linkey.desktop':
    raise SystemExit('Windows Sandbox only')
records={'data/user/settings/profiles.json':{'version':1,'active_id':'default','profiles':[{'id':'default','name':'QA-only','grade_band':'junior','kb_name':'QA'}]},'mistakes/mistakes.json':[{'id':'qa-1','child_id':'default','question_text':'2x=6'}],'data/knowledge_bases/QA/raw/handout.md':'QA: 2x=6','data/user/workspace/chat/video_lesson/qa/artifacts/meta.json':{'title':'QA'},'data/homework_sessions/qa.json':{'child_id':'default','name':'QA'}}
for k,v in records.items():
 p=root/k
 if len(sys.argv)==1:
  p.parent.mkdir(parents=True,exist_ok=True)
  with p.open('x',encoding='utf8') as out:json.dump(v,out)
 assert json.loads(p.read_text('utf8'))==v
for name in ('data/k12_study.sqlite3','data/user/tutor_study.sqlite3','data/user/chat_history.db'):
 p=root/name
 if len(sys.argv)==1:
  assert not p.exists()
  db=sqlite3.connect(p)
  db.executescript("create table qa(child text,score int);insert into qa values('default',73);")
  db.close()
 db=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)
 assert db.execute('pragma integrity_check').fetchone()[0]=='ok'
 assert db.execute('select * from qa').fetchone()==('default',73)
 db.close()
