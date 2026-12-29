// SPDX-License-Identifier: AGPL-3.0-only
// Only run from the installer after the application swap has succeeded.
using System;
using System.IO;
using System.Collections.Generic;
using System.Reflection;
using System.Security.Cryptography;

internal static class LegacyMedia {
    static int removed, retained;
    static readonly string[] Packages = { "remotion", "@remotion/player" };

    static bool Plain(string path) {
        for (string p = path; p != null; p = Path.GetDirectoryName(p))
            if ((File.GetAttributes(p) & FileAttributes.ReparsePoint) != 0) return false;
        return true;
    }

    static bool Matches(string path, string digest) {
        if (!Plain(path)) return false;
        using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read))
        using (var sha = SHA256.Create()) {
            if (stream.Length > 16 * 1024 * 1024) return false;
            return BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant() == digest;
        }
    }

    static void Prune(string modules, string package, Dictionary<string,string> files) {
        string prefix = package + "/";
        string dir = Path.Combine(modules, package.Replace('/', '\\'));
        string marker = Path.Combine(dir, "package.json");
        if (!Directory.Exists(dir)) return;
        if (!Plain(dir) || !File.Exists(marker) || !Matches(marker, files[prefix+"package.json"])) {
            retained++;
            return;
        }
        var directories = new HashSet<string>();
        bool pending = false;
        foreach (var pair in files) {
            if (!pair.Key.StartsWith(prefix, StringComparison.Ordinal)) continue;
            string file = Path.Combine(modules, pair.Key.Replace('/', '\\'));
            if (file == marker) continue;
            for (string p = Path.GetDirectoryName(file); p != dir; p = Path.GetDirectoryName(p))
                directories.Add(p);
            try {
                if (!File.Exists(file)) continue;
                if (!Matches(file, pair.Value)) { pending = true; continue; }
                File.Delete(file);
                removed++;
            } catch (IOException) { pending = true; }
              catch (UnauthorizedAccessException) { pending = true; }
        }
        var order = new List<string>(directories);
        order.Sort((a,b) => b.Length.CompareTo(a.Length));
        foreach (string p in order) {
            if (!Directory.Exists(p)) continue;
            try {
                if (Plain(p)) Directory.Delete(p, false);
            } catch (IOException) { pending = true; }
              catch (UnauthorizedAccessException) { pending = true; }
        }
        // Keep the marker for a retry if anything unknown or locked remains.
        foreach (var path in Directory.EnumerateFileSystemEntries(dir))
            if (!String.Equals(path, marker, StringComparison.OrdinalIgnoreCase)) pending = true;
        if (pending || !Matches(marker, files[prefix+"package.json"])) { retained++; return; }
        File.Delete(marker);
        removed++;
        Directory.Delete(dir, false);
    }

    static int Main(string[] args) {
        try {
            if (args.Length != 1 || !Path.IsPathRooted(args[0])) return 2;
            string root = Path.GetFullPath(args[0]);
            string modules = Path.Combine(root, @"runtime\remotion\node_modules");
            if (!File.Exists(Path.Combine(root,"LinKey.exe")) ||
                !File.Exists(Path.Combine(root,@"runtime\framehost\LinKeyFrameHost.exe")) ||
                !File.Exists(Path.Combine(modules,@"esbuild\package.json"))) return 2;
            var files = new Dictionary<string,string>();
            using (var reader = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream("legacy"))) {
                string line;
                while ((line = reader.ReadLine()) != null) {
                    string key = line.Substring(66);
                    if (key.Contains("..") || key.Contains(":") || key.Contains("\\") || key.StartsWith("/")) return 2;
                    files.Add(key, line.Substring(0,64));
                }
            }
            if (files.Count != 575) return 2;
            foreach (string package in Packages) {
                try { Prune(modules,package,files); }
                catch (IOException) { retained++; }
                catch (UnauthorizedAccessException) { retained++; }
            }
            Console.WriteLine("Legacy media files removed: {0}, packages retained: {1}",removed,retained);
            return retained == 0 ? 0 : 1;
        } catch (Exception e) {
            Console.Error.WriteLine(e.GetType().Name);
            return 2;
        }
    }
}
