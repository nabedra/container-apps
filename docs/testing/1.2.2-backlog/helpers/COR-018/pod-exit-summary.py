import json,sys
rows=[json.loads(l) for l in open(sys.argv[1])]
rows=[r for r in rows if 'c' in r]
for hog in (False,True):
    r=[x for x in rows if x['hog']==hog]
    k=sorted(x['kill_to_die_s'] for x in r); f=sorted(x['kill_to_finished_s'] for x in r); fd=sorted(x['finished_to_die_s'] for x in r)
    print("hog",hog,"n",len(r),"kill->die min/med/max",k[0],k[len(k)//2],k[-1],"| kill->finished",f[0],f[len(f)//2],f[-1],"| finished->die",fd[0],fd[len(fd)//2],fd[-1],"exit codes",sorted({x['exit'] for x in r}))
    print("  loads",sorted({x['load_host'] for x in r}))
