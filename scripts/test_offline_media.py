"""Offline release smoke. Requires only LinKey's installed runtime and WebView2."""
from pathlib import Path
import asyncio,base64,io,json,os,shutil,subprocess,sys,tempfile,threading,wave
if __name__ == "__main__":
    root=Path(sys.argv[1]).resolve()
    rt=root/'runtime'
    assert Path(sys.executable).resolve()==(rt/'python/python.exe').resolve()
    os.environ.update(PATH=os.pathsep.join(map(str,[rt/'node',rt/'ffmpeg',Path(os.environ['SystemRoot'])/'System32'])),
                      DEEPTUTOR_REMOTION_RUNTIME=str(rt/'remotion'),
                      DEEPTUTOR_CHROME_EXECUTABLE=str(rt/'no-external-browser.exe'))
    assert not shutil.which("npm")
    for name in ('remotion','@remotion/player'):
        assert not (rt/'remotion/node_modules'/name).exists()
    for name in ('node','ffmpeg','ffprobe'):
        assert Path(shutil.which(name)).is_relative_to(rt)
    with tempfile.TemporaryDirectory(prefix='LinKey RC6 ') as tmp:
        t=Path(tmp)
        os.environ['DEEPTUTOR_HOME']=str(t/'data')
        from deeptutor.agents.video_lesson import mp4_export as mp
        from deeptutor.agents.video_lesson import runtime as api
        assert mp.chrome_path() is None and mp._frame_host()
        assert asyncio.run(api.ensure_runtime())==rt/'remotion'
        print('PASS built-in tools, no npm or standalone browser',flush=True)
        buf=io.BytesIO()
        with wave.open(buf,'wb') as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(24000)
            audio.writeframes(bytes(24000))
        audio64='data:audio/wav;base64,'+base64.b64encode(buf.getvalue()).decode()
        source=t/'source'
        source.mkdir()
        spec={'scenes':[{'voice':'a','heading':'一次函数','frames':60,'blocks':[{'type':'formula','text':'y = 2x + 1'}]},{'voice':'b','heading':'代入数值','frames':60,'blocks':[{'type':'formula','text':'x = 2, y = 5'}]}]}
        voice={x['voice']:{'frames':15,'src':audio64,'text':x['heading'],'captions':[]} for x in spec['scenes']}
        (source/'lesson-spec.json').write_text(json.dumps(spec),encoding='utf-8')
        (source/'voice.ts').write_text('export const VOICE = '+json.dumps(voice)+';',encoding='utf-8')
        work=t/'lesson'
        work.mkdir()
        target=asyncio.run(mp.render(source,work,threading.Event()))
        print('PASS structured lesson, voice decoding, WebView2 capture and MP4',flush=True)
        result=json.loads(subprocess.check_output(['ffprobe','-v','error','-of','json','-show_entries','stream=codec_name,nb_frames,width,height,duration',target]))
        print(result,flush=True)
        streams={s['codec_name']:s for s in result['streams']}
        assert 'aac' in streams and streams['h264']['width']==1280
        assert int(streams['h264']['nb_frames'])>=60
        assert abs(float(streams['h264']['duration'])-float(streams['aac']['duration']))<0.15
        subprocess.run(['ffmpeg','-v','error','-xerror','-i',target,'-f','null','-'],check=True)
        png=[]
        for sec in ['0.8','2.8']:
            image=subprocess.check_output(['ffmpeg','-v','error','-ss',sec,'-i',target,'-frames:v','1','-f','image2pipe','-c:v','png','-'])
            assert image.startswith(b'\x89PNG') and len(image)>5000
            png.append(image)
        assert png[0]!=png[1]
        if len(sys.argv)>2:
            for i,b in enumerate(png): (Path(sys.argv[2])/f'frame{i}.png').write_bytes(b)
        print('PASS H264 AAC full decode, distinct frames, timeline alignment',flush=True)
        encoded=subprocess.check_output(['ffmpeg','-v','error','-i','pipe:0','-codec:a','libmp3lame','-q:a','3','-f','mp3','pipe:1'],input=buf.getvalue())
        assert len(encoded)>200
        print('PASS MP3 encoder',flush=True)
    print('MEDIA PASSED',flush=True)
