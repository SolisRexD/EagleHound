import json,socket,sys,time
out=sys.argv[1]
with socket.socket() as s:
 s.bind(('127.0.0.1',18101)); s.listen(1); s.settimeout(15)
 c,_=s.accept()
 with c:
  data=b''
  while not data.endswith(b'\n'):
   chunk=c.recv(4096)
   if not chunk: break
   data+=chunk
open(out,'w',encoding='utf-8').write(json.dumps({'line':data.decode().rstrip('\n'),'received_ms':time.perf_counter()},ensure_ascii=False))
