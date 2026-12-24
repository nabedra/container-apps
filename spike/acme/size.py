import sqlite3,os,time,secrets,json,subprocess
# a real chain of the kind Let's Encrypt gives: read from its own site
import ssl,socket
p=subprocess.run("echo | openssl s_client -connect letsencrypt.org:443 -servername letsencrypt.org -showcerts 2>/dev/null",shell=True,capture_output=True,text=True).stdout
chain=''.join('-----BEGIN CERTIFICATE-----'+x.split('-----END CERTIFICATE-----')[0]+'-----END CERTIFICATE-----\n' for x in p.split('-----BEGIN CERTIFICATE-----')[1:])
print('chain',len(chain),'bytes in',chain.count('BEGIN'),'certificates')
D=os.path.expanduser('~/nca128/b/.run/size'); os.makedirs(D,exist_ok=True)
def new(n):
    f=f'{D}/{n}.db'
    for s in('','-wal','-shm'):
        if os.path.exists(f+s): os.remove(f+s)
    c=sqlite3.connect(f,isolation_level=None); c.execute('PRAGMA journal_mode=WAL'); return f,c
N=10000; key=lambda: os.urandom(269)  # 241 bytes of PKCS#8 PEM + nonce and tag
meta='domain TEXT PRIMARY KEY, issuer TEXT, authority TEXT, state TEXT, reason TEXT, id TEXT, not_before INTEGER, not_after INTEGER, renew_at INTEGER, next_try INTEGER, tries INTEGER'
f1,a=new('one'); a.execute(f'CREATE TABLE ac({meta}, chain TEXT, key BLOB) WITHOUT ROWID' if 0 else f'CREATE TABLE ac({meta}, chain TEXT, key BLOB)')
f2,b=new('two'); b.execute(f'CREATE TABLE ac({meta})'); b.execute('CREATE TABLE pem(id TEXT PRIMARY KEY, chain TEXT, key BLOB)')
f3,d=new('shared'); d.execute(f'CREATE TABLE ac({meta})'); d.execute('CREATE TABLE pem(id TEXT PRIMARY KEY, leaf TEXT, issuer INTEGER, key BLOB)'); d.execute('CREATE TABLE issuer(id INTEGER PRIMARY KEY, pem TEXT)')
i=chain.index('-----BEGIN',10); leaf,rest=chain[:i],chain[i:]; d.execute('INSERT INTO issuer VALUES(1,?)',(rest,))
for c in(a,b,d): c.execute('BEGIN')
for n in range(N):
    m=(f'customer{n:05}.example.com','acme','https://acme-v02.api.letsencrypt.org/directory','ready',None,secrets.token_hex(6),1,2,3,4,0); k=key()
    a.execute('INSERT INTO ac VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',m+(chain,k)); b.execute('INSERT INTO ac VALUES(?,?,?,?,?,?,?,?,?,?,?)',m); b.execute('INSERT INTO pem VALUES(?,?,?)',(m[5],chain,k))
    d.execute('INSERT INTO ac VALUES(?,?,?,?,?,?,?,?,?,?,?)',m); d.execute('INSERT INTO pem VALUES(?,?,1,?)',(m[5],leaf,k))
for n,c in(('one table',a),('two tables',b),('two tables, issuer shared',d)):
    c.execute('COMMIT'); c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    t=time.time(); 
    for _ in range(20): r=c.execute('SELECT domain,id,not_after FROM ac ORDER BY domain').fetchall()
    s=(time.time()-t)/20; v=f'{D}/v.db'
    if os.path.exists(v): os.remove(v)
    t=time.time(); c.execute('VACUUM INTO ?',(v,)); print(f'{n}: {os.path.getsize(v)/1e6:.1f} MB, read all domains {s*1000:.1f} ms, VACUUM INTO {time.time()-t:.2f} s')
print('view section', len(json.dumps({r[0]:r[1] for r in r}))/1e6,'MB')
for x in os.listdir(D): os.remove(f'{D}/{x}')
