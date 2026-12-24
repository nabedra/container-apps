# Throwaway: does a lookup before the record exists hide the record afterwards, and can the zone's own servers be asked instead?
import socket,struct,random,time,re
def q(server,name,t,rd=1):
    i=random.randrange(65536); m=struct.pack('>HHHHHH',i,rd<<8,1,0,0,0)+b''.join(bytes([len(l)])+l.encode() for l in name.split('.') if l)+b'\0'+struct.pack('>HH',t,1)
    s=socket.socket(socket.AF_INET6 if ':' in server else socket.AF_INET,socket.SOCK_DGRAM); s.settimeout(3); t0=time.time(); s.sendto(m,(server,53)); r=s.recv(4096); ms=(time.time()-t0)*1000
    fl,_,an,ns,ar=struct.unpack('>HHHHH',r[2:12]); p=12
    def nm(p):
        o=[];e=None
        while 1:
            n=r[p]
            if n==0: p+=1; break
            if n>=192: e=e or p+2; p=((n&63)<<8)|r[p+1]; continue
            o.append(r[p+1:p+1+n].decode()); p+=n+1
        return '.'.join(o),(e or p)
    _,p=nm(p); p+=4; out=[]
    for k in range(an+ns+ar):
        n,p=nm(p); ty,cl,ttl,ln=struct.unpack('>HHIH',r[p:p+10]); p+=10; d=r[p:p+ln]
        v=socket.inet_ntoa(d) if ty==1 else nm(p)[0] if ty in(2,5) else (nm(nm(p)[1])[1] and struct.unpack('>5I',r[nm(nm(p)[1])[1]:][:20])) if ty==6 else ln
        out.append(('an' if k<an else 'ns' if k<an+ns else 'ar',n,ty,ttl,v)); p+=ln
    return {'rcode':fl&15,'aa':bool(fl&0x400),'ms':round(ms)},out
res=re.findall(r'^nameserver (\S+)',open('/etc/resolv.conf').read(),re.M); print('resolvers',res)
for z in('cloudflare.com','example.com'):
    n=f'nca-{random.randrange(10**9)}.{z}'
    for k in range(3): h,o=q(res[0],n,1); print(z,'absent name:',h,[x for x in o if x[2]==6]); time.sleep(2)
    h,o=q(res[0],z,2); ns=[x[4] for x in o if x[2]==2]; ip=socket.gethostbyname(ns[0]); h,o=q(ip,n,1,0); print(' asked the zone itself',ns[0],h,[x[3:] for x in o if x[2]==6]); h,o=q(ip,'www.'+z,1,0); print(' www at the zone itself',h,[x for x in o if x[0]=='an'][:2])
