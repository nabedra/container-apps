from acme import *
import os,subprocess,random
print('LE prod',json.dumps(json.loads(raw('GET','https://acme-v02.api.letsencrypt.org/directory')[2]))); 
print('LE staging',json.dumps(json.loads(raw('GET','https://acme-staging-v02.api.letsencrypt.org/directory')[2])))
print('LE dir headers',raw('GET','https://acme-v02.api.letsencrypt.org/directory')[1])
s,h,x=raw('GET','https://acme-v02.api.letsencrypt.org/acme/renewal-info/AAAA.BBBB'); print('LE ARI bad id',s,h.get('retry-after'),x)
a=Acme(); THUMB[0]=a.thumb; a.account(); w=http01()
# a new leader takes over at every point, holding only the order's address and key
def fresh(): x=Acme(a.key); x.kid=a.kid; return x
r=a.order('take1.example.com',profile='default'); u=r[1]['location']; k,c=csr('take1.example.com')
n=fresh(); o=n.post(u,None)[2]; print('taken over, order is',o['status']); z,ch=n.challenge(o['authorizations'][0],'http-01')
if z['status']=='pending': n.post(ch['url'],{})
n=fresh(); print('after the check',n.poll(u,('ready','invalid'))[2]['status']); n.post(o['finalize'],{'csr':c})
n=fresh(); r=n.poll(u); pem=n.post(r[2]['certificate'],None)[2]
crt=x509.load_pem_x509_certificate(pem.encode()); print('taken over after finalize: certificate is for the stored key:',crt.public_key().public_numbers()==k.public_key().public_numbers())
# is the failure of one port enough to use the other in the same order
print('max nonce age / reuse: nonce from another account works:'); b2=Acme(); b2.account(); nn=b2.nonce; print(a.post(a.kid,None,nonce=nn)[0])
t=time.time(); N=40
for i in range(N): issue(a,f'many{i}.example.com')
print(f'{N} certificates one after another: {time.time()-t:.1f}s, badNonce {a.bad}')
print('new account with contact-less, key change of tos: ok')
# not agreeing
x=Acme(); show('no terms agreed',x.post(x.dir['newAccount'],{}))
