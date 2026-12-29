// SPDX-License-Identifier: AGPL-3.0-only
// The journal contains phase markers only. Never take paths from disk.
using System;
using System.IO;
using System.Collections.Generic;
using System.Security.Cryptography;
using System.Text.RegularExpressions;

internal static class InstallTransaction {
    const string Owner = "LinKey-install-v1";
    static string root, tx, stage, save;
    static readonly string[] app = {
        @"runtime\web", @"runtime\python\Lib\site-packages\deeptutor", @"runtime\base.json"
    };
    static readonly string[] shared = {
        "WebView2Loader.dll", "README.txt", "knowledge", "licenses", "Uninstall LinKey.exe", "LinKey.exe"
    };
    static string[] Items(bool full) {
        var items = new List<string>(full ? new [] { "runtime" } : app);
        items.AddRange(shared);
        return items.ToArray();
    }
    static bool Exists(string path) {
        return File.Exists(path) || Directory.Exists(path);
    }
    static void Check(string path) {
        for (string p = path; p != null; p = Path.GetDirectoryName(p))
            if (Exists(p) && (File.GetAttributes(p) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("Unexpected link");
    }
    static void Move(string from, string to) {
        Check(from); Check(to);
        Directory.CreateDirectory(Path.GetDirectoryName(to));
        if (Directory.Exists(from)) Directory.Move(from,to);
        else File.Move(from,to);
    }
    static void Mark(string name) {
        using (var f = new FileStream(Path.Combine(tx,name),FileMode.CreateNew,FileAccess.Write,FileShare.None)) {
            f.WriteByte(1);
            f.Flush(true);
        }
    }
    static bool Marked(string name) { return File.Exists(Path.Combine(tx,name)); }
    static void Owned() {
        Check(tx); Check(stage); Check(save);
        if (!Marked(Owner)) throw new IOException("Unrecognized transaction");
    }
    static void Finish() {
        // Keep phase markers until all backup removals have succeeded.
        foreach (var dir in new [] { save,stage }) {
            Check(dir);
            if (Directory.Exists(dir)) Directory.Delete(dir,true);
        }
        for (int i = 0; i < 9; i++) File.Delete(Path.Combine(tx,"absent-"+i));
        foreach (string name in new [] {"switch-base","switch-app","done",Owner})
            File.Delete(Path.Combine(tx,name));
        Directory.Delete(tx,false);
    }
    static void Recover() {
        Check(root);
        if (!Directory.Exists(tx)) return;
        if (Directory.GetFileSystemEntries(tx).Length == 0) { Check(tx); Directory.Delete(tx); return; }
        Owned();
        if (!Marked("done") && (Marked("switch-base") || Marked("switch-app"))) {
            string[] items = Items(Marked("switch-base"));
            for (int i = items.Length - 1; i >= 0; i--) {
                string name = items[i];
                string live = Path.Combine(root,name), next = Path.Combine(stage,name), old = Path.Combine(save,name);
                // Each rename is atomic. Repeating recovery after another interruption is safe.
                if (!Exists(next)) {
                    if (!Exists(live) || (!Exists(old) && !Marked("absent-"+i)))
                        throw new IOException("Missing transaction entry");
                    Move(live,next);
                }
                if (Exists(old)) Move(old,live);
            }
            // Disarm before removing staged data, even when cleanup itself is interrupted.
            Mark("done");
        }
        Finish();
    }
    static void Require(string home, string name, bool allowEmpty = false) {
        string p = Path.Combine(home,name);
        Check(p);
        if (!File.Exists(p) || (!allowEmpty && new FileInfo(p).Length == 0)) throw new IOException("Missing " + name);
    }
    static void Validate(string home,string layer) {
        foreach (string name in new [] { @"runtime\base.json", @"runtime\python\python.exe", @"runtime\node\node.exe",
            @"runtime\ffmpeg\ffmpeg.exe", @"runtime\ffmpeg\ffprobe.exe", @"runtime\framehost\LinKeyFrameHost.exe",
            @"runtime\remotion\node_modules\esbuild\package.json" }) Require(home,name);
        string json = File.ReadAllText(Path.Combine(home,@"runtime\base.json"));
        if (!Regex.IsMatch(layer,"^[a-f0-9]{12,64}$") ||
            !Regex.IsMatch(json,"^\\s*\\{\\s*\"layer\"\\s*:\\s*\""+layer+"\"\\s*\\}\\s*$"))
            throw new IOException("Layer mismatch");
    }
    static void Switch(bool full,string layer) {
        Owned();
        if (Marked("switch-base") || Marked("switch-app") || Marked("done"))
            throw new IOException("Pending transaction");
        Validate(full ? stage : root,layer);
        Require(stage,@"runtime\web\server.js");
        string init = @"runtime\python\Lib\site-packages\deeptutor\__init__.py";
        if (File.Exists(Path.Combine(stage,init))) Require(stage,init,true);
        else Require(stage,init+"c");
        Require(stage,@"knowledge\index.json");
        Require(stage,@"licenses\THIRD-PARTY-NOTICES.md");
        int index = 0;
        foreach (string name in Items(full)) {
            Check(Path.Combine(root,name));
            if (!Exists(Path.Combine(root,name))) Mark("absent-"+index);
            index++;
            if (!Exists(Path.Combine(stage,name))) throw new IOException("Incomplete staging");
        }
        Mark(full ? "switch-base" : "switch-app");
        try {
            foreach (string name in Items(full)) {
                string live = Path.Combine(root,name);
                if (Exists(live)) Move(live,Path.Combine(save,name));
                Move(Path.Combine(stage,name),live);
            }
            Validate(root,layer);
            Mark("done");
        } catch { Recover(); throw; }
        try { Finish(); } catch (IOException) { Console.WriteLine("Cleanup pending"); }
    }
    static int Main(string[] args) {
        try {
            if (args.Length < 2 || !Path.IsPathRooted(args[1])) return 2;
            root = Path.GetFullPath(args[1]).TrimEnd('\\');
            if (root.Length < 4) return 2;
            tx = Path.Combine(root,".lk-txn");
            stage = Path.Combine(tx,"new");
            save = Path.Combine(tx,"old");
            Check(root);
            switch (args[0]) {
                case "recover": Recover(); break;
                case "begin":
                    if (Exists(tx)) return 3;
                    Directory.CreateDirectory(tx);
                    Mark(Owner);
                    Directory.CreateDirectory(Path.Combine(stage,"runtime"));
                    break;
                case "verify":
                    Owned();
                    string zip = Path.Combine(stage,"linkey-runtime.tmp.zip");
                    Check(zip);
                    using (var file = File.OpenRead(zip))
                    using (var sha = SHA256.Create())
                        if (BitConverter.ToString(sha.ComputeHash(file)).Replace("-","").ToLowerInvariant()!=args[2]) return 4;
                    break;
                case "base": case "app": Switch(args[0]=="base",args[2]); break;
                default: return 2;
            }
            return 0;
        } catch (Exception e) {
            Console.Error.WriteLine("LinKey transaction: " + e.GetType().Name + " " + e.HResult);
            return 1;
        }
    }
}
