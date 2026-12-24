"""switch.py <nca>: ten switches between ingress processes that share their sockets, under load."""
import os, signal, socket, subprocess, sys, tempfile, time
nca, work = sys.argv[1], tempfile.mkdtemp()
subprocess.run([nca, "spike", "make", work, "127.0.0.1:19000", "0"], check=True)
pod = subprocess.Popen([nca, "spike", "pod", "19000", "2"])
raw = [socket.create_server(("127.0.0.1", p), backlog=4096) for p in (18080, 18443)]
os.dup2(raw[0].fileno(), 20); os.dup2(raw[1].fileno(), 21)
def start():
    return subprocess.Popen([nca, "spike", "ingress", "18080", "18443", work + "/one.json", "2", "multi"], pass_fds=(20, 21), env={**os.environ, "SPIKE_FDS": "20"}, stdout=open(work + "/log", "a"))
now = start(); time.sleep(.5); old = []
load = subprocess.Popen([nca, "spike", "steady", "127.0.0.1:18080", "127.0.0.1:18443", "24"])
time.sleep(2)
for _ in range(10):
    new = start(); time.sleep(1); now.send_signal(signal.SIGUSR1); old.append(now); now = new; time.sleep(1)
load.wait(); now.send_signal(signal.SIGUSR1); old.append(now); time.sleep(1)
print("old processes ended:", [p.poll() for p in old])
ended = [l for l in open(work + "/log") if l.startswith("finished")]
print("".join(ended), end="")
print("HTTP/2 requests that reached our processes:", sum(int(l.split()[-1]) for l in ended))
pod.kill()
