// SPDX-License-Identifier: AGPL-3.0-only
// Internal renderer for locally compiled structured lessons. Stdout carries JPEG frames.
using System;
using System.IO;
using System.Drawing;
using System.Windows.Forms;
using System.Threading.Tasks;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal static class FrameHost {
    private static int status = 1;
    private static TaskCompletionSource<bool> released;
    private static int frames;
    private const string Page = @"<!doctype html><meta charset='utf-8'>
<meta http-equiv='Content-Security-Policy' content=""default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; media-src data:"">
<style>*{box-sizing:border-box}body{margin:0;overflow:hidden;background:#fdfcf9}
#credit{position:fixed;z-index:999;right:15px;bottom:10px;color:#746d63;font:13px sans-serif}</style>
<div id='player'></div><div id='credit'>AI 生成 · LinKey</div>";

    [STAThread]
    public static int Main(string[] args) {
        if(args.Length != 1 || !int.TryParse(args[0], out frames) || frames < 1 || frames>54000) return 2;
        Application.EnableVisualStyles();
        using(var form=new Form {ShowInTaskbar=false, FormBorderStyle=FormBorderStyle.None,
            StartPosition=FormStartPosition.Manual, Location=new Point(-16000,-16000),
            AutoScaleMode=AutoScaleMode.None, ClientSize=new Size(1280,720)})
        using(var view=new WebView2 {Dock=DockStyle.Fill}) {
            form.Controls.Add(view);
            form.Shown += async delegate {
                try { await Render(view); status=0; }
                catch(Exception e) { Console.Error.WriteLine(e.GetType().Name+" "+e.Message); }
                if (released != null) await Task.WhenAny(released.Task,Task.Delay(5000));
                form.Close();
            };
            Application.Run(form);
        }
        return status;
    }

    private static async Task Render(WebView2 view) {
        var opt=new CoreWebView2EnvironmentOptions(
            "--disable-background-networking --disable-background-timer-throttling --disable-renderer-backgrounding --disable-features=CalculateNativeWinOcclusion --force-device-scale-factor=1");
        var env=await CoreWebView2Environment.CreateAsync(null,Path.GetFullPath("frame-profile"),opt);
        released = new TaskCompletionSource<bool>();
        env.BrowserProcessExited += (s,e) => released.TrySetResult(true);
        await view.EnsureCoreWebView2Async(env);
        try {
        var web=view.CoreWebView2;
        web.Settings.AreDevToolsEnabled=false;
        web.Settings.AreHostObjectsAllowed=false;
        web.Settings.IsWebMessageEnabled=false;
        web.Settings.AreDefaultScriptDialogsEnabled=false;
        web.Settings.AreDefaultContextMenusEnabled=false;
        web.IsMuted=true;
        web.NewWindowRequested+=(s,e)=>{e.Handled=true;};
        web.PermissionRequested+=(s,e)=>{e.State=CoreWebView2PermissionState.Deny;};
        web.DownloadStarting+=(s,e)=>{e.Cancel=true;};
        var ready=new TaskCompletionSource<bool>();
        web.NavigationStarting+=(s,e)=>{ if(ready.Task.IsCompleted) e.Cancel=true; };
        web.NavigationCompleted+=(s,e)=>{ready.TrySetResult(e.IsSuccess);};
        web.NavigateToString(Page);
        if(!await ready.Task) throw new Exception("Page initialization failed");
        await web.ExecuteScriptAsync("window.__lkExport=true;\n"+File.ReadAllText("player.js"));
        await Wait(web,"!!window.__lkPlayerRef");
        var output=Console.OpenStandardOutput();
        using(var buffer=new MemoryStream()) {
            for(int i=0;i<frames;i+=2) {
                await web.ExecuteScriptAsync("window.__painted=false;window.__lkPlayerRef.seekTo("+i+");requestAnimationFrame(()=>requestAnimationFrame(()=>window.__painted=true))");
                await Wait(web,"window.__painted && window.__lkPlayerRef.getCurrentFrame()==="+i);
                buffer.SetLength(0);
                buffer.Position=0;
                await web.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Jpeg,buffer);
                await output.WriteAsync(buffer.GetBuffer(),0,checked((int)buffer.Length));
            }
        }
        await output.FlushAsync();
        } finally {
            view.Dispose();

        }
    }

    private static async Task Wait(CoreWebView2 web,string expr) {
        for(int i=0;i<500;i++){
            if(await web.ExecuteScriptAsync(expr)=="true") return;
            await Task.Delay(12);
        }
        throw new TimeoutException("Frame did not become ready");
    }
}
