import base64,hashlib,json,ssl,threading,time,urllib.request,urllib.error,http.server,socket,sys,datetime
from cryptography import x509
from cryptography.x509.oid import NameOID, ObjectIdentifier
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives import hashes, serialization
D='https://10.97.128.2:14000/dir'; M='https://10.97.128.2:15000'; T='http://10.97.128.3:8055'
b=lambda x: base64.urlsafe_b64encode(x).rstrip(b'=').decode()
j=lambda o: json.dumps(o,separators=(',',':')).encode()
ctx=ssl._create_unverified_context()
def raw(method,url,body=None,h={}):
    r=urllib.request.Request(url,data=body,method=method,headers={'User-Agent':'nca-spike',**h})
    try: a=urllib.request.urlopen(r,context=ctx,timeout=40)
    except urllib.error.HTTPError as e: a=e
    return a.status,{k.lower():v for k,v in a.headers.items()},a.read()
def dns(op,**kw): return raw('POST',f'{T}/{op}',j(kw))
class Acme:
    def __init__(s,key=None):
        s.key=key or ec.generate_private_key(ec.SECP256R1()); n=s.key.public_key().public_numbers()
        s.jwk={'crv':'P-256','kty':'EC','x':b(n.x.to_bytes(32,'big')),'y':b(n.y.to_bytes(32,'big'))}
        s.thumb=b(hashlib.sha256(j(s.jwk)).digest()); s.kid=None; s.nonce=None; s.bad=0
        s.dir=json.loads(raw('GET',D)[2])
    def post(s,url,payload,retry=True,nonce=None):
        for i in range(10):
            if nonce: s.nonce=nonce
            if not s.nonce: s.nonce=raw('HEAD',s.dir['newNonce'])[1]['replay-nonce']
            p={'alg':'ES256','nonce':s.nonce,'url':url}
            if s.kid: p['kid']=s.kid
            else: p['jwk']=s.jwk
            p=b(j(p)); q='' if payload is None else b(j(payload))
            r_,s_=decode_dss_signature(s.key.sign(f'{p}.{q}'.encode(),ec.ECDSA(hashes.SHA256())))
            st,h,body=raw('POST',url,j({'protected':p,'payload':q,'signature':b(r_.to_bytes(32,'big')+s_.to_bytes(32,'big'))}),{'Content-Type':'application/jose+json'})
            s.nonce=h.get('replay-nonce')
            try: o=json.loads(body)
            except Exception: o=body.decode()
            if retry and isinstance(o,dict) and str(o.get('type','')).endswith('badNonce'): s.bad+=1; nonce=None; continue
            return st,h,o
    def account(s,**kw):
        st,h,o=s.post(s.dir['newAccount'],{'termsOfServiceAgreed':True,**kw}); 
        if st<300: s.kid=h['location']
        return st,h,o
    def order(s,*names,**kw): return s.post(s.dir['newOrder'],{'identifiers':[{'type':'dns','value':n} for n in names],**kw})
    def challenge(s,authz,kind):
        o=s.post(authz,None)[2]; return o,next((c for c in o['challenges'] if c['type']==kind),None)
    def poll(s,url,until=('valid','invalid'),t=30):
        end=time.time()+t
        while 1:
            st,h,o=s.post(url,None)
            if o.get('status') in until or time.time()>end: return st,h,o
            time.sleep(.3)
def csr(*names):
    k=ec.generate_private_key(ec.SECP256R1())
    c=x509.CertificateSigningRequestBuilder().subject_name(x509.Name([])).add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]),False).sign(k,hashes.SHA256())
    return k,b(c.public_bytes(serialization.Encoding.DER))
# responders
TOK={}; SEEN=[]; THUMB=[None]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(s):
        SEEN.append((s.client_address[0],s.headers.get('Host'),s.headers.get('User-Agent'),s.path))
        t=s.path.rsplit('/',1)[-1]; x=TOK.get(t, f'{t}.{THUMB[0]}').encode()
        s.send_response(200); s.send_header('Content-Length',str(len(x))); s.end_headers(); s.wfile.write(x)
    def log_message(s,*a): pass
def http01():
    v=http.server.ThreadingHTTPServer(('10.97.128.1',5002),H); threading.Thread(target=v.serve_forever,daemon=True).start(); return v
ALPN={}; ASEEN=[]
def alpn_cert(name,ka):
    k=ec.generate_private_key(ec.SECP256R1()); n=datetime.datetime.now(datetime.timezone.utc)
    c=(x509.CertificateBuilder().subject_name(x509.Name([])).issuer_name(x509.Name([])).public_key(k.public_key()).serial_number(1).not_valid_before(n).not_valid_after(n+datetime.timedelta(days=7))
      .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]),False)
      .add_extension(x509.UnrecognizedExtension(ObjectIdentifier('1.3.6.1.5.5.7.1.31'),b'\x04\x20'+hashlib.sha256(ka.encode()).digest()),True).sign(k,hashes.SHA256()))
    import tempfile; f=tempfile.NamedTemporaryFile('wb',delete=False,suffix='.pem')
    f.write(c.public_bytes(serialization.Encoding.PEM)+k.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())); f.close(); return f.name
def alpn():
    l=socket.create_server(('10.97.128.1',5001))
    def sni(so,name,c):
        ASEEN.append(name)
        if name in ALPN:
            x=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); x.load_cert_chain(ALPN[name]); x.set_alpn_protocols(['acme-tls/1']); so.context=x
    def run():
        while 1:
            c,_=l.accept()
            try:
                x=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); x.load_cert_chain(alpn_cert('none','x')); x.set_alpn_protocols(['acme-tls/1','h2','http/1.1']); x.sni_callback=sni
                t=x.wrap_socket(c,server_side=True); ASEEN.append(t.selected_alpn_protocol()); t.close()
            except Exception as e: ASEEN.append(repr(e)[:90])
    threading.Thread(target=run,daemon=True).start(); return l
def show(t,r):
    st,h,o=r; print(f'\n## {t}\n{st} '+' '.join(f'{k}={h[k]}' for k in('location','retry-after','link','content-type') if k in h)); print(json.dumps(o)[:1300] if not isinstance(o,str) else o[:200])
    return r
def certid(pem):
    c=x509.load_pem_x509_certificate(pem.encode()); a=c.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value.key_identifier
    n=c.serial_number; return f"{b(a)}.{b(n.to_bytes(n.bit_length()//8+1,'big'))}",c
def issue(a,name,kind='http-01',**kw):
    st,h,o=a.order(name,**kw)
    if st>=300: return (st,h,o),None,None
    u=h['location']
    for z in o['authorizations']:
        zo,c=a.challenge(z,kind)
        if zo['status']=='pending':
            if kind=='tls-alpn-01': ALPN[name]=alpn_cert(name,c['token']+'.'+a.thumb)
            a.post(c['url'],{}); r=a.poll(z)
            if r[2]['status']!='valid': return a.post(u,None),r,None
    a.poll(u,('ready','invalid')); k,c=csr(name); a.post(o['finalize'],{'csr':c}); r=a.poll(u)
    return r,u,a.post(r[2]['certificate'],None)[2] if r[2].get('certificate') else None
