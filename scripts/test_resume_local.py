from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os,re,tempfile,time,threading,subprocess
from pathlib import Path
root=Path(__file__).resolve().parents[1]
ranges=[]
class QA(BaseHTTPRequestHandler):
 def log_message(self,*a):pass
 def do_GET(self):
  if not self.path.endswith('/LinKey-Update.exe'):return self.send_error(404)
  size=8*1024*1024
  match=re.fullmatch(r'bytes=(\d+)-(\d*)',self.headers.get('Range',''))
  start=int(match[1]) if match else 0
  end=int(match[2]) if match and match[2] else size-1
  if start>end or end>=size:return self.send_error(416)
  ranges.append((start,end))
  print('Serving',start,end,flush=True)
  self.send_response(206 if match else 200)
  self.send_header('Content-Type','application/octet-stream')
  self.send_header('Accept-Ranges','bytes')
  self.send_header('Content-Length',str(end-start+1))
  if match:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
  self.end_headers()
  for i in range(start,end+1,15360):
   self.wfile.write(bytes(min(15360,end+1-i)))
   time.sleep(.1)
if __name__ == "__main__":
    ci = os.environ.get("GITHUB_ACTIONS") == "true"
    manifest = ["--manifest-path", "src-tauri/Cargo.toml"] if ci else []
    with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(('127.0.0.1',8899),QA) as server:
     threading.Thread(target=server.serve_forever,daemon=True).start()
     env=dict(os.environ,TEMP=temp,TMP=temp,NO_PROXY='localhost,127.0.0.1')
     try:
      subprocess.run(['cargo','test',*manifest,'--offline','--locked','--release','--jobs','1','downloads_from_slow_mirror_and_resumes','--','--ignored','--nocapture'],cwd=root if ci else root/"src-tauri",env=env,check=True,timeout=240)
      assert (4194304,8388607) in ranges
      print('Verified actual Range resume with an offline mirror.')
     finally:server.shutdown()
