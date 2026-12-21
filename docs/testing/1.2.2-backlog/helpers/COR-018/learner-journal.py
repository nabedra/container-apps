import json,datetime
D='/home/dev/nca123/t11/docs/testing/1.2.2-backlog/evidence/assets/COR-018/rerun/product/'
j={}
for l in open('/home/dev/nca123/t11/.run/out2/learner-journal.txt'):
    ts,act,mid,ok=l.split()
    t=datetime.datetime.fromisoformat(ts).timestamp()
    j.setdefault(int(mid),{}).setdefault(act,[]).append((t,ok))
first={}
for l in open(D+'samples.jsonl'):
    r=json.loads(l)
    first.setdefault(r['seed'],r['t'])
n=0
for l in open(D+'results.jsonl'):
    r=json.loads(l)
    if r['plan']['role']!='controller': continue
    mid=int(r['leaver']['id'],16)
    tc=first[r['seed']]+1.5
    a=j.get(mid,{}).get('AddLearner'); rm=j.get(mid,{}).get('RemoveLearner')
    print(r['seed'],'m',mid,'raft_role_api',r['leaver'].get('raft_role'),'add-before-cmd_s',None if not a else round(tc-a[0][0],1),'remove-after-cmd_s',None if not rm else round(rm[0][0]-tc,1), a and a[0][1], rm and rm[0][1])
