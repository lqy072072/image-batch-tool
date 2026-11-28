using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

static class Uninstaller
{
    const string AppExeName = "图片批处理工具.exe";
    const string AppTitle = "图片批处理工具";
    const string SelfName = "卸载图片批处理工具.exe";
    const string AlbumConfig = "ImageBatchTool";
    const string EditConfig = "ImageBatchTool_Edit";
    const string AlbumConfigQa = "ImageBatchTool_QA";
    const string EditConfigQa = "ImageBatchTool_Edit_QA";

    [STAThread]
    static void Main(string[] args)
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);

        string cleanupRoot = null;
        bool quiet = false;
        bool testMode = false;
        bool purgeBin = false;
        int waitPid = 0;
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--cleanup" && i + 1 < args.Length) cleanupRoot = args[++i];
            else if (args[i] == "--quiet" || string.Equals(args[i], "/S", StringComparison.OrdinalIgnoreCase)) quiet = true;
            else if (args[i] == "--test") testMode = true;
            else if (args[i] == "--purge-bin") purgeBin = true;
            else if (args[i] == "--waitpid" && i + 1 < args.Length) int.TryParse(args[++i], out waitPid);
        }

        if (!string.IsNullOrEmpty(cleanupRoot))
        {
            RunCleanup(cleanupRoot, waitPid, quiet, testMode, purgeBin);
            return;
        }

        string installRoot = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        if (!LooksLikeInstallDir(installRoot))
        {
            MessageBox.Show(
                "没有在当前目录找到「相册\\相册.exe」或「图片编辑\\图片编辑.exe」。\n\n请把本卸载程序放在软件的安装目录中运行。",
                "无法卸载", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return;
        }

        DialogResult answer = DialogResult.Yes;
        if (!quiet)
        {
            answer = MessageBox.Show(
                "确定卸载「" + AppTitle + "」？\n\n" +
                "将删除当前安装目录中的程序、缓存、缩略图、配置、日志和快捷方式。\n\n" +
                "如果相册和图片编辑安装在同一目录，两者会一起卸载；\n" +
                "如果只安装了其中一个，不会碰另一个独立安装目录。\n\n" +
                "不会删除你的照片、视频、相册目录中的原文件。\n" +
                "软件回收站中的照片默认保留，下一步可选择是否清空。\n\n" +
                "卸载前请先保存正在进行的编辑。",
                "卸载 " + AppTitle,
                MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2);
        }
        if (answer != DialogResult.Yes) return;

        if (!quiet)
        {
            List<string> binDirs = FindRecycleBinDirs();
            if (binDirs.Count > 0 && HasRecycleBinContent(binDirs))
            {
                string list = string.Join("\n", binDirs.ToArray());
                DialogResult binAnswer = MessageBox.Show(
                    "是否同时永久清空「" + AppTitle + "」的软件回收站？\n\n" +
                    list + "\n\n" +
                    "其中的照片会被永久删除，无法恢复。\n" +
                    "选择“否”只卸载软件，保留回收站里的照片。",
                    "清空软件回收站",
                    MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2);
                purgeBin = binAnswer == DialogResult.Yes;
            }
        }

        try
        {
            // 卸载程序不能删除正在运行的自己：复制到临时目录后再执行清理。
            string tempDir = Path.Combine(Path.GetTempPath(), "ibt_uninstall_" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(tempDir);
            string tempExe = Path.Combine(tempDir, SelfName);
            File.Copy(Application.ExecutablePath, tempExe, true);

            int pid = Process.GetCurrentProcess().Id;
            string arguments = "--cleanup \"" + installRoot + "\" --waitpid " + pid +
                (quiet ? " --quiet" : "") + (purgeBin ? " --purge-bin" : "");
            Process.Start(new ProcessStartInfo
            {
                FileName = tempExe,
                Arguments = arguments,
                UseShellExecute = true
            });
            Environment.Exit(0);
        }
        catch (Exception ex)
        {
            MessageBox.Show("无法启动卸载程序：\n" + ex.Message, "卸载失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }

    static bool LooksLikeInstallDir(string dir)
    {
        if (string.IsNullOrEmpty(dir)) return false;
        string full = Path.GetFullPath(dir).TrimEnd('\\');
        if (full.Length <= 3) return false; // 防止误删磁盘根目录
        string root = Path.GetPathRoot(full);
        if (root != null && string.Equals(root.TrimEnd('\\'), full, StringComparison.OrdinalIgnoreCase)) return false;
        bool album = File.Exists(Path.Combine(full, "相册", "相册.exe"));
        bool edit = File.Exists(Path.Combine(full, "图片编辑", "图片编辑.exe"));
        bool legacy = File.Exists(Path.Combine(full, AppExeName)) && File.Exists(Path.Combine(full, "ui.html"));
        if (album || edit || legacy) return true;

        // 程序文件被手工删掉、只剩卸载器时，仍允许清理配置和缓存。
        if (RegisteredInstallRootMatches(full)) return true;
        try
        {
            string note = Path.Combine(full, "版本说明.txt");
            if (File.Exists(Path.Combine(full, SelfName)) && File.Exists(note) &&
                File.ReadAllText(note).IndexOf(AppTitle, StringComparison.OrdinalIgnoreCase) >= 0)
                return true;
        }
        catch { }
        return false;
    }

    static bool HasAlbum(string dir)
    {
        return File.Exists(Path.Combine(dir, "相册", "相册.exe")) ||
               (File.Exists(Path.Combine(dir, AppExeName)) && File.Exists(Path.Combine(dir, "ui.html"))) ||
               HasUninstallEntry("ImageBatchTool_Album", dir);
    }

    static bool HasEdit(string dir)
    {
        return File.Exists(Path.Combine(dir, "图片编辑", "图片编辑.exe")) ||
               (File.Exists(Path.Combine(dir, AppExeName)) && File.Exists(Path.Combine(dir, "ui.html"))) ||
               HasUninstallEntry("ImageBatchTool_Edit", dir);
    }

    static void RunCleanup(string installRoot, int waitPid, bool quiet, bool testMode, bool purgeBin)
    {
        installRoot = Path.GetFullPath(installRoot).TrimEnd('\\');
        if (!LooksLikeInstallDir(installRoot))
        {
            if (!quiet) MessageBox.Show("安装目录校验失败，为避免误删已停止。", "卸载失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return;
        }

        if (waitPid > 0)
        {
            try
            {
                Process parent = Process.GetProcessById(waitPid);
                parent.WaitForExit(5000);
            }
            catch { }
        }

        // 在删除任何配置前先把路径读出来；程序文件被删掉时也有注册表兜底。
        bool hadAlbum = HasAlbum(installRoot);
        bool hadEdit = HasEdit(installRoot);
        List<string> configDirs = CollectConfigDirs(installRoot, hadAlbum, hadEdit);
        List<string> localDirs = CollectLocalDirs(hadAlbum, hadEdit);
        List<string> cacheRoots = CollectCacheRoots(configDirs);
        List<string> binDirs = purgeBin ? FindRecycleBinDirs() : new List<string>();

        KillAppProcesses(installRoot, waitPid);
        Thread.Sleep(1200);

        List<string> failed = new List<string>();

        DeleteTree(installRoot, failed);
        if (Directory.Exists(installRoot))
        {
            // 如果目录仍被占用，再结束一次主程序并重试。
            KillAppProcesses(installRoot, waitPid);
            for (int i = 0; i < 12 && Directory.Exists(installRoot); i++)
            {
                Thread.Sleep(600);
                DeleteTree(installRoot, failed);
            }
        }

        if (!testMode)
        {
            // 自定义缓存根可能在配置目录之外，先清理再删配置。
            foreach (string root in cacheRoots) DeleteCustomCache(root, installRoot, failed);
            foreach (string dir in configDirs) DeleteTree(dir, failed);
            foreach (string dir in localDirs) DeleteTree(dir, failed);

            if (purgeBin)
            {
                foreach (string dir in binDirs) DeleteRecycleBin(dir, failed);
            }

            DeleteShortcuts(hadAlbum, hadEdit, failed);
            DeleteTempArtifacts(failed);
            DeleteRegistryEntriesForInstall(installRoot, failed);
        }

        if (!quiet)
        {
            string message;
            if (failed.Count == 0)
            {
                message = "「" + AppTitle + "」已卸载完成。\n\n" +
                    (purgeBin ? "软件回收站已按选择清空。" : "照片文件和软件回收站中的文件没有被删除。");
            }
            else
            {
                string detail = string.Join("\n", failed.ToArray());
                if (detail.Length > 2400) detail = detail.Substring(0, 2400) + "\n……（其余未列出的文件也未能删除）";
                message = "卸载已完成，但有部分文件未能删除：\n\n" + detail +
                    "\n\n请关闭正在使用这些文件的程序后手动删除。";
            }
            MessageBox.Show(message, testMode ? "卸载测试完成" : "卸载完成", MessageBoxButtons.OK,
                failed.Count == 0 ? MessageBoxIcon.Information : MessageBoxIcon.Warning);
        }

        ScheduleSelfDelete();
    }

    static List<string> CollectConfigDirs(string installRoot, bool hadAlbum, bool hadEdit)
    {
        string appData = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
        List<string> dirs = new List<string>();
        AddDir(dirs, Path.Combine(appData, "图片批处理工具")); // 旧版预设目录，任何版本都清理
        AddDir(dirs, Path.Combine(appData, AlbumConfigQa));
        AddDir(dirs, Path.Combine(appData, EditConfigQa));
        AddMatchingDirs(appData, "ImageBatchTool_QA*", dirs);
        AddMatchingDirs(appData, "ImageBatchTool_Edit_QA*", dirs);

        // 相册的配置目录；编辑只单独安装时，ImageBatchTool 里只剩共享皮肤，
        // 确认没有另一个相册安装目录后才能一起删。
        if (hadAlbum)
        {
            AddDir(dirs, Path.Combine(appData, AlbumConfig));
        }
        if (hadEdit)
        {
            AddDir(dirs, Path.Combine(appData, EditConfig));
            if (!hadAlbum && !HasOtherAlbumInstall(installRoot))
                AddDir(dirs, Path.Combine(appData, AlbumConfig));
        }
        // 两个组件都判断不到、也没有其他安装目录时，说明是残留卸载，
        // 把两个模块的配置都收掉，避免只剩配置/缓存永远清不掉。
        if (!hadAlbum && !HasOtherAlbumInstall(installRoot))
            AddDir(dirs, Path.Combine(appData, AlbumConfig));
        if (!hadEdit && !HasOtherAlbumInstall(installRoot))
            AddDir(dirs, Path.Combine(appData, EditConfig));
        return dirs;
    }

    static List<string> CollectLocalDirs(bool hadAlbum, bool hadEdit)
    {
        string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        List<string> dirs = new List<string>();
        AddDir(dirs, Path.Combine(localAppData, "ImageBatchTool_cache"));
        AddDir(dirs, Path.Combine(localAppData, "ImageBatchTool"));
        AddDir(dirs, Path.Combine(localAppData, "ImageBatchTool_QA"));
        AddDir(dirs, Path.Combine(localAppData, "ImageBatchTool_QA_cache"));
        AddDir(dirs, Path.Combine(localAppData, "ImageBatchTool_Edit"));
        AddDir(dirs, Path.Combine(localAppData, "ImageBatchTool_Edit_QA"));
        AddMatchingDirs(localAppData, "ImageBatchTool_QA*", dirs);
        AddMatchingDirs(localAppData, "ImageBatchTool_Edit_QA*", dirs);
        return dirs;
    }

    static List<string> CollectCacheRoots(List<string> configDirs)
    {
        List<string> roots = new List<string>();
        foreach (string dir in configDirs)
        {
            AddCacheRootFromFile(Path.Combine(dir, "cache_root.txt"), roots, false);
            AddCacheRootFromFile(Path.Combine(dir, "cache_move.txt"), roots, true);
        }
        return roots;
    }

    static void AddCacheRootFromFile(string file, List<string> roots, bool twoLines)
    {
        try
        {
            if (!File.Exists(file)) return;
            string[] lines = File.ReadAllLines(file);
            if (twoLines)
            {
                if (lines.Length >= 1) AddPath(roots, lines[0].Trim());
                if (lines.Length >= 2) AddPath(roots, lines[1].Trim());
            }
            else if (lines.Length >= 1)
            {
                AddPath(roots, lines[0].Trim());
            }
        }
        catch { }
    }

    static void AddPath(List<string> list, string path)
    {
        if (string.IsNullOrEmpty(path)) return;
        try
        {
            string full = Path.GetFullPath(path).TrimEnd('\\');
            if (full.Length <= 3) return;
            foreach (string old in list)
                if (SamePath(old, full)) return;
            list.Add(full);
        }
        catch { }
    }

    static void AddDir(List<string> list, string path)
    {
        try
        {
            if (!Directory.Exists(path)) return;
            string full = Path.GetFullPath(path).TrimEnd('\\');
            foreach (string old in list)
                if (SamePath(old, full)) return;
            list.Add(full);
        }
        catch { }
    }

    static void AddMatchingDirs(string parent, string pattern, List<string> list)
    {
        try
        {
            if (!Directory.Exists(parent)) return;
            foreach (string dir in Directory.GetDirectories(parent, pattern))
                AddDir(list, dir);
        }
        catch { }
    }

    static bool HasOtherAlbumInstall(string currentRoot)
    {
        try
        {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Uninstall"))
            {
                if (key == null) return false;
                foreach (string name in key.GetSubKeyNames())
                {
                    if (!name.StartsWith("ImageBatchTool", StringComparison.OrdinalIgnoreCase)) continue;
                    string loc = ReadInstallLocation(key, name);
                    if (!string.IsNullOrEmpty(loc) && !SamePath(loc, currentRoot)) return true;
                }
            }
        }
        catch { }
        return false;
    }

    static bool HasUninstallEntry(string keyName, string installRoot)
    {
        try
        {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Uninstall\" + keyName))
            {
                if (key == null) return false;
                string loc = Convert.ToString(key.GetValue("InstallLocation"));
                return string.IsNullOrEmpty(loc) || SamePath(loc, installRoot);
            }
        }
        catch { return false; }
    }

    static bool RegisteredInstallRootMatches(string installRoot)
    {
        try
        {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Uninstall"))
            {
                if (key == null) return false;
                foreach (string name in key.GetSubKeyNames())
                {
                    if (!name.StartsWith("ImageBatchTool", StringComparison.OrdinalIgnoreCase) &&
                        !string.Equals(name, AppTitle, StringComparison.OrdinalIgnoreCase)) continue;
                    string loc = ReadInstallLocation(key, name);
                    if (!string.IsNullOrEmpty(loc) && SamePath(loc, installRoot)) return true;
                }
            }
        }
        catch { }
        return false;
    }

    static string ReadInstallLocation(RegistryKey parent, string name)
    {
        try
        {
            using (RegistryKey sub = parent.OpenSubKey(name))
            {
                if (sub == null) return null;
                return Convert.ToString(sub.GetValue("InstallLocation"));
            }
        }
        catch { return null; }
    }

    static bool SamePath(string a, string b)
    {
        try
        {
            string pa = Path.GetFullPath(a).TrimEnd('\\');
            string pb = Path.GetFullPath(b).TrimEnd('\\');
            return string.Equals(pa, pb, StringComparison.OrdinalIgnoreCase);
        }
        catch { return false; }
    }

    static bool IsUnder(string child, string parent)
    {
        try
        {
            string pc = Path.GetFullPath(child).TrimEnd('\\');
            string pp = Path.GetFullPath(parent).TrimEnd('\\');
            return pc.StartsWith(pp + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase);
        }
        catch { return false; }
    }

    static List<string> FindRecycleBinDirs()
    {
        string appData = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
        string pictures = "";
        try { pictures = Environment.GetFolderPath(Environment.SpecialFolder.MyPictures); } catch { }
        List<string> dirs = new List<string>();

        AddBinCandidate(dirs, ReadBinDir(Path.Combine(appData, AlbumConfig)));
        AddBinCandidate(dirs, ReadBinDir(Path.Combine(appData, EditConfig)));
        AddBinCandidate(dirs, ReadBinDir(Path.Combine(appData, AlbumConfigQa)));
        AddBinCandidate(dirs, ReadBinDir(Path.Combine(appData, EditConfigQa)));
        try
        {
            foreach (string configDir in Directory.GetDirectories(appData, "ImageBatchTool*"))
                AddBinCandidate(dirs, ReadBinDir(configDir));
        }
        catch { }
        if (pictures.Length > 0)
            AddBinCandidate(dirs, Path.Combine(pictures, "图片批处理工具回收站"));
        AddBinCandidate(dirs, Path.Combine(appData, AlbumConfig, "图片批处理工具回收站"));
        AddBinCandidate(dirs, Path.Combine(appData, EditConfig, "图片批处理工具回收站"));
        return dirs;
    }

    static string ReadBinDir(string configDir)
    {
        try
        {
            string f = Path.Combine(configDir, "bin_dir.txt");
            if (File.Exists(f))
            {
                string s = File.ReadAllText(f).Trim();
                if (s.Length > 0) return s;
            }
        }
        catch { }
        return null;
    }

    static void AddBinCandidate(List<string> list, string path)
    {
        if (string.IsNullOrEmpty(path)) return;
        try
        {
            string full = Path.GetFullPath(path).TrimEnd('\\');
            if (full.Length <= 3 || !Directory.Exists(full)) return;
            foreach (string old in list)
                if (SamePath(old, full)) return;
            list.Add(full);
        }
        catch { }
    }

    static bool HasRecycleBinContent(List<string> dirs)
    {
        foreach (string dir in dirs)
        {
            try
            {
                string files = Path.Combine(dir, "files");
                if (Directory.Exists(files) && Directory.GetFiles(files, "*", SearchOption.AllDirectories).Length > 0) return true;
                string index = Path.Combine(dir, "index.txt");
                if (File.Exists(index) && new FileInfo(index).Length > 0) return true;
            }
            catch { }
        }
        return false;
    }

    static void DeleteRecycleBin(string dir, List<string> failed)
    {
        try
        {
            string full = Path.GetFullPath(dir).TrimEnd('\\');
            if (full.Length <= 3) return;
            bool isDefault = string.Equals(Path.GetFileName(full), "图片批处理工具回收站", StringComparison.OrdinalIgnoreCase);
            if (!isDefault && !LooksLikeBinIndex(full)) return;

            DeleteTree(Path.Combine(full, "files"), failed);
            DeleteFile(Path.Combine(full, "index.txt"), failed);
            try
            {
                if (Directory.Exists(full) && Directory.GetFileSystemEntries(full).Length == 0)
                    Directory.Delete(full);
            }
            catch (Exception ex) { failed.Add(full + "（" + ex.Message + "）"); }
        }
        catch (Exception ex) { failed.Add(dir + "（" + ex.Message + "）"); }
    }

    static bool LooksLikeBinIndex(string dir)
    {
        try
        {
            string index = Path.Combine(dir, "index.txt");
            if (!File.Exists(index)) return false;
            using (StreamReader sr = new StreamReader(index))
            {
                string line = sr.ReadLine();
                if (line == null) return false;
                string[] parts = line.Split('\t');
                if (parts.Length < 5) return false;
                return File.Exists(Path.Combine(dir, "files", parts[4]));
            }
        }
        catch { return false; }
    }

    static void KillAppProcesses(string installRoot, int waitPid)
    {
        string root = Path.GetFullPath(installRoot).TrimEnd('\\').ToLowerInvariant() + "\\";
        int currentPid = Process.GetCurrentProcess().Id;
        string[] names = { "相册", "图片编辑", "图片批处理工具" };
        foreach (string name in names)
        {
            try
            {
                foreach (Process p in Process.GetProcessesByName(name))
                {
                    try
                    {
                        if (p.Id == waitPid || p.Id == currentPid) continue;
                        string path = null;
                        try { path = p.MainModule.FileName; } catch { }
                        if (string.IsNullOrEmpty(path)) continue;
                        if (!Path.GetFullPath(path).ToLowerInvariant().StartsWith(root)) continue;
                        p.Kill();
                        p.WaitForExit(3000);
                    }
                    catch { }
                }
            }
            catch { }
        }
        // 结束安装目录下的 Python / ffmpeg / 7z 等子进程，避免它们锁住缓存。
        try
        {
            foreach (Process p in Process.GetProcesses())
            {
                try
                {
                    if (p.Id == waitPid || p.Id == currentPid) continue;
                    string path = null;
                    try { path = p.MainModule.FileName; } catch { }
                    if (string.IsNullOrEmpty(path)) continue;
                    if (!Path.GetFullPath(path).ToLowerInvariant().StartsWith(root)) continue;
                    p.Kill();
                    p.WaitForExit(2000);
                }
                catch { }
            }
        }
        catch { }
    }

    static bool LooksLikeAppCacheRoot(string root)
    {
        try
        {
            string[] signatureFiles =
            {
                Path.Combine(root, "index", "alb_index.dat"),
                Path.Combine(root, "index", "alb_dirs.dat"),
                Path.Combine(root, "index", "dup_index.dat"),
                Path.Combine(root, "index", "face_state.json"),
                Path.Combine(root, "config", "alb_paths.txt"),
                Path.Combine(root, "config", "ai_perf.txt"),
                Path.Combine(root, "logs", "app.log"),
                Path.Combine(root, "temp", "ibt_vthumb_jobs.json")
            };
            foreach (string file in signatureFiles)
            {
                if (File.Exists(file)) return true;
            }
            foreach (string dirName in new[] { "genedit", "aitools" })
            {
                string dir = Path.Combine(root, dirName);
                if (Directory.Exists(dir) &&
                    Directory.GetFileSystemEntries(dir).Length > 0) return true;
            }
        }
        catch { }
        return false;
    }

    static void DeleteCustomCache(string root, string installRoot, List<string> failed)
    {
        if (string.IsNullOrEmpty(root)) return;
        try
        {
            string r = Path.GetFullPath(root).TrimEnd('\\');
            string ir = Path.GetFullPath(installRoot).TrimEnd('\\');
            if (r.Length <= 3) return; // 不直接清理磁盘根目录
            if (SamePath(r, ir)) return;
            if (IsUnder(r, ir)) return; // 安装目录清理会处理
            if (IsUnder(ir, r)) return; // 不清理包含安装目录的父目录
            if (!Directory.Exists(r)) return;
            // 优先看缓存根标识；旧版本自定义缓存没有标识时，用程序专属文件确认，
            // 避免误删用户其他文件夹中的同名子目录。
            if (!File.Exists(Path.Combine(r, ".ibt_cache_root")) && !LooksLikeAppCacheRoot(r)) return;

            // 只处理程序生成的缓存子目录；用户在缓存目录里放的其他文件保留。
            string[] known = { "index", "thumbs", "vthumbs", "search", "media", "temp", "webview2", "logs", "config", "genedit", "aitools" };
            foreach (string n in known) DeleteTree(Path.Combine(r, n), failed);
            DeleteFile(Path.Combine(r, ".ibt_cache_root"), failed);

            // 缓存目录已经空了才删除目录本身，避免误删同目录中的用户文件。
            try
            {
                if (Directory.Exists(r) && Directory.GetFileSystemEntries(r).Length == 0)
                    Directory.Delete(r);
            }
            catch (Exception ex) { failed.Add(r + "（" + ex.Message + "）"); }
        }
        catch (Exception ex) { failed.Add(root + "（" + ex.Message + "）"); }
    }

    static void DeleteShortcuts(bool hadAlbum, bool hadEdit, List<string> failed)
    {
        List<string> desktops = new List<string>();
        AddDir(desktops, Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory));
        AddDir(desktops, Environment.GetFolderPath(Environment.SpecialFolder.CommonDesktopDirectory));
        List<string> programs = new List<string>();
        AddDir(programs, Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
            @"Microsoft\Windows\Start Menu\Programs"));
        AddDir(programs, Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.CommonStartMenu),
            @"Programs"));

        string[] common = { "图片批处理工具.lnk", "卸载图片批处理工具.lnk" };
        foreach (string desktop in desktops)
        {
            foreach (string name in common) DeleteFile(Path.Combine(desktop, name), failed);
            if (hadAlbum)
            {
                DeleteFile(Path.Combine(desktop, "相册.lnk"), failed);
                DeleteFile(Path.Combine(desktop, "相册.bat"), failed);
            }
            if (hadEdit)
            {
                DeleteFile(Path.Combine(desktop, "图片编辑.lnk"), failed);
                DeleteFile(Path.Combine(desktop, "图片编辑.bat"), failed);
            }
        }
        foreach (string menu in programs)
        {
            foreach (string name in common) DeleteFile(Path.Combine(menu, name), failed);
            if (hadAlbum) DeleteFile(Path.Combine(menu, "相册.lnk"), failed);
            if (hadEdit) DeleteFile(Path.Combine(menu, "图片编辑.lnk"), failed);
            DeleteTree(Path.Combine(menu, "图片批处理工具"), failed);
        }
    }

    static void DeleteTempArtifacts(List<string> failed)
    {
        string temp = Path.GetTempPath();
        string currentDir = "";
        try { currentDir = Path.GetFullPath(Path.GetDirectoryName(Application.ExecutablePath)).TrimEnd('\\'); } catch { }

        // 旧版/当前安装器与缩略图缓存目录。
        string[] tempDirs = { "ibt_thumbs", "ibt_vthumbs", "ibt_face_models", "ImageBatchTool_cache", "ImageBatchTool_Edit_cache", "imgbatch_setup", "imgbatch_setup_v212" };
        foreach (string name in tempDirs) DeleteTree(Path.Combine(temp, name), failed);
        try
        {
            foreach (string dir in Directory.GetDirectories(temp, "imgbatch_setup_v*")) DeleteTree(dir, failed);
            foreach (string dir in Directory.GetDirectories(temp, "ibt_genedit_*")) DeleteTree(dir, failed);
            foreach (string dir in Directory.GetDirectories(temp, "ibt_a8_diff_*")) DeleteTree(dir, failed);
            foreach (string dir in Directory.GetDirectories(temp, "ibt_uninstall_*"))
            {
                if (!string.IsNullOrEmpty(currentDir) && SamePath(dir, currentDir)) continue;
                DeleteTree(dir, failed);
            }
        }
        catch { }

        // 程序运行和 AI 管线留下的临时文件。
        string[] filePatterns = {
            "ibt_gen_*.json", "ibt_gen_*.out.json", "ibt_ai_*.json", "ibt_ai_*.out.json",
            "ai_in_*", "ai_out_*", "pipe_in_*", "pipe_out_*",
            "beauty_in_*", "beauty_out_*", "beautypro_in_*", "beautypro_out_*",
            "idprev_*", "pick_*", "aitool_*", "genedit_install_*", "genedit_in_*", "genedit_out_*", "webp_*",
            "ibt_faces_*.txt", "crop_debug.log", "ibt_vthumb_jobs.json", "imgbatch_setup_log.txt",
            "imgbatch_setup*.log"
        };
        foreach (string pattern in filePatterns) DeleteMatchingFiles(temp, pattern, failed);

        try
        {
            foreach (string dir in Directory.GetDirectories(temp, "ImageBatchTool*")) DeleteTree(dir, failed);
        }
        catch { }
    }

    static void DeleteMatchingFiles(string dir, string pattern, List<string> failed)
    {
        try
        {
            foreach (string file in Directory.GetFiles(dir, pattern))
                DeleteFile(file, failed);
        }
        catch (Exception ex) { failed.Add(dir + "\\" + pattern + "（" + ex.Message + "）"); }
    }

    static void DeleteTree(string path, List<string> failed)
    {
        if (string.IsNullOrEmpty(path)) return;
        for (int attempt = 0; attempt < 4; attempt++)
        {
            try
            {
                if (!Directory.Exists(path)) return;
                Directory.Delete(path, true);
                return;
            }
            catch (Exception ex)
            {
                if (attempt == 0) MakeWritable(path);
                if (attempt == 3) failed.Add(path + "（" + ex.Message + "）");
                Thread.Sleep(250);
            }
        }
    }

    static void MakeWritable(string path)
    {
        try
        {
            foreach (string file in Directory.GetFiles(path, "*", SearchOption.AllDirectories))
            {
                try { File.SetAttributes(file, FileAttributes.Normal); } catch { }
            }
            foreach (string dir in Directory.GetDirectories(path, "*", SearchOption.AllDirectories))
            {
                try { File.SetAttributes(dir, FileAttributes.Directory); } catch { }
            }
        }
        catch { }
    }

    static void DeleteFile(string path, List<string> failed)
    {
        try
        {
            if (!File.Exists(path)) return;
            try { File.SetAttributes(path, FileAttributes.Normal); } catch { }
            File.Delete(path);
        }
        catch (Exception ex)
        {
            failed.Add(path + "（" + ex.Message + "）");
        }
    }

    static void DeleteRegistryEntriesForInstall(string installRoot, List<string> failed)
    {
        string root = Path.GetFullPath(installRoot).TrimEnd('\\');
        try
        {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Uninstall", true))
            {
                if (key == null) return;
                foreach (string name in key.GetSubKeyNames())
                {
                    // 只处理本产品写入的卸载项，避免碰其他软件。
                    if (!name.StartsWith("ImageBatchTool", StringComparison.OrdinalIgnoreCase) &&
                        !name.Equals("图片批处理工具", StringComparison.OrdinalIgnoreCase)) continue;
                    string loc = ReadInstallLocation(key, name);
                    bool same = string.IsNullOrEmpty(loc) || SamePath(loc, root);
                    if (!same) continue;
                    try { key.DeleteSubKeyTree(name, false); }
                    catch (Exception ex) { failed.Add("注册表 " + name + "（" + ex.Message + "）"); }
                }
            }
        }
        catch (Exception ex) { failed.Add("注册表卸载项（" + ex.Message + "）"); }
    }

    static void ScheduleSelfDelete()
    {
        try
        {
            string self = Application.ExecutablePath;
            string selfDir = Path.GetDirectoryName(self);
            string cmd = "/c ping 127.0.0.1 -n 3 >nul & del /f /q \"" + self + "\" & rmdir /s /q \"" + selfDir + "\"";
            Process.Start(new ProcessStartInfo
            {
                FileName = "cmd.exe",
                Arguments = cmd,
                UseShellExecute = false,
                CreateNoWindow = true,
                WindowStyle = ProcessWindowStyle.Hidden
            });
        }
        catch { }
    }
}
