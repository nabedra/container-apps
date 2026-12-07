import json,sys
keys=set(sys.argv[2].split(','))
for l in open(sys.argv[1]):
    r=json.loads(l)
    if r.get('step') in keys:
        print(json.dumps(r)[:int(sys.argv[3]) if len(sys.argv)>3 else 360])
