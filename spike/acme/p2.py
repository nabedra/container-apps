from acme import *
a=Acme(); THUMB[0]=a.thumb; a.account(); w=http01()
def fail(t,name,kind='http-01'):
    t0=time.time(); r=a.order(name)
    if r[0]>=300: show(t+' ORDER REFUSED',r); return
    u=r[1]['location']; z=r[2]['authorizations'][0]; zo,c=a.challenge(z,kind); a.post(c['url'],{}); st,h,o=a.poll(z)
    print(f"\n## {t} ({time.time()-t0:.1f}s) authz {o['status']}",json.dumps([x for x in o['challenges'] if x['type']==kind][0].get('error')), [(x['type'],x['status']) for x in o['challenges']])
    st,h,oo=a.post(u,None); print('order',oo['status'],json.dumps(oo.get('error')))
    other=next((x for x in o['challenges'] if x['type']!=kind and x['type'] in('http-01','tls-alpn-01')),None)
    if other: x=a.post(other['url'],{}); print('  try other challenge of same authz:',x[0],x[2])
    return u,z,h
fail('443 closed (nothing on 5001)','f1.example.com','tls-alpn-01')
dns('add-a',host='f2.example.com.',addresses=['10.97.128.77']); fail('no host there','f2.example.com')
dns('add-a',host='f3.example.com.',addresses=['10.97.128.3']); fail('port refused (another host)','f3.example.com')
dns('add-a',host='f3.example.com.',addresses=['10.97.128.3']); fail('tls refused (another host)','f3.example.com','tls-alpn-01')
dns('set-servfail',host='f4.example.com.'); fail('SERVFAIL','f4.example.com')
dns('add-a',host='f5.example.com.',addresses=[]); dns('set-default-ipv4',ip=''); fail('no record (NOERROR empty)','f5.example.com'); fail('no record tls','f5.example.com','tls-alpn-01'); dns('set-default-ipv4',ip='10.97.128.1')
dns('add-caa',host='caa.example.com.',policies=[{'tag':'issue','value':'other-ca.example'}]); fail('CAA forbids','caa.example.com')
THUMB[0]='wrong'; fail('wrong answer','f6.example.com'); THUMB[0]=a.thumb
l=alpn(); fail('TLS answers without challenge cert','f7.example.com','tls-alpn-01'); print(ASEEN)
dns('add-aaaa',host='f8.example.com.',addresses=['fd00::1']); fail('AAAA dead, A good','f8.example.com')
# crash cases
r=a.order('c1.example.com'); u=r[1]['location']; z=r[2]['authorizations'][0]; zo,c=a.challenge(z,'http-01')
if zo['status']=='pending': a.post(c['url'],{}); a.post(c['url'],{}); show('challenge posted twice',a.post(c['url'],{}))
show('deactivate authz then order',a.post(z,{'status':'deactivated'})); show('order',a.post(u,None))
# another account reads the order
b2=Acme(); b2.account(); show('foreign order',b2.post(u,None)); show('gone order',a.post(u[:-4]+'AAAA',None))
# unknown account
k=a.kid; a.kid=k[:-3]+'fff'; show('unknown kid',a.post(a.dir['newOrder'],{'identifiers':[]},retry=True)); a.kid=k
print('bad',a.bad)
