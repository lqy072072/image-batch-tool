namespace ImageBatchTool
{
    // 编译期模块标识：相册版和图片编辑版分别编译，不靠启动参数切换。
    static class AppModule
    {
#if ALBUM_BUILD
        public const string Id = "album";
        public const bool IsAlbum = true;
        public const string DisplayName = "相册";
        public const string WindowTitle = "相册";
        public const string ExeName = "相册.exe";
        public const string HtmlFile = "album.html";
        public const string IconFile = "相册.ico";
        public const string SplashSubtitle = "正在初始化相册引擎…";
        public const string AboutText = "相册\n版本 2.75\n\n制作者：純潔の工口君\n\n免责声明：\n本软件按“现状”提供，仅供个人学习、测试及日常图像处理使用。\n请在使用前自行备份原始文件；因误操作、软件缺陷、第三方组件或系统环境造成的文件损坏、数据丢失或其他损失，开发者不承担赔偿责任。\n请勿将本软件用于任何违法违规用途；使用本软件即表示你已阅读并同意本声明。\n\nGitHub：https://github.com/lqy072072/image-batch-tool";
#if QA_BUILD
        public const string ConfigFolder = "ImageBatchTool_QA";
#else
        public const string ConfigFolder = "ImageBatchTool";
#endif
#elif EDIT_BUILD
        public const string Id = "edit";
        public const bool IsAlbum = false;
        public const string DisplayName = "图片编辑";
        public const string WindowTitle = "图片编辑";
        public const string ExeName = "图片编辑.exe";
        public const string HtmlFile = "edit.html";
        public const string IconFile = "相册_编辑.ico";
        public const string SplashSubtitle = "正在初始化图像处理引擎…";
        public const string AboutText = "图片编辑\n版本 2.75\n\n制作者：純潔の工口君\n\n免责声明：\n本软件按“现状”提供，仅供个人学习、测试及日常图像处理使用。\n请在使用前自行备份原始文件；因误操作、软件缺陷、第三方组件或系统环境造成的文件损坏、数据丢失或其他损失，开发者不承担赔偿责任。\n请勿将本软件用于任何违法违规用途；使用本软件即表示你已阅读并同意本声明。\n\nGitHub：https://github.com/lqy072072/image-batch-tool";
#if QA_BUILD
        public const string ConfigFolder = "ImageBatchTool_Edit_QA";
#else
        public const string ConfigFolder = "ImageBatchTool_Edit";
#endif
#else
#error 必须指定 ALBUM_BUILD 或 EDIT_BUILD 编译符号
#endif

        public static string ConfigDir()
        {
            try
            {
                return System.IO.Path.Combine(
                    System.Environment.GetFolderPath(System.Environment.SpecialFolder.ApplicationData),
                    ConfigFolder);
            }
            catch { return ConfigFolder; }
        }

        // 相册与图片编辑是两个独立进程、独立安装目录；皮肤选择放在公共配置目录，
        // 两个窗口及去重子窗口都读同一份，切换后能相互跟随。
        public static string SharedSkinFile()
        {
            try
            {
                string dir = System.IO.Path.Combine(
                    System.Environment.GetFolderPath(System.Environment.SpecialFolder.ApplicationData),
                    "ImageBatchTool");
                if (!System.IO.Directory.Exists(dir)) System.IO.Directory.CreateDirectory(dir);
                return System.IO.Path.Combine(dir, "skin_shared.txt");
            }
            catch
            {
                return System.IO.Path.Combine(System.Windows.Forms.Application.StartupPath, "skin_shared.txt");
            }
        }

        // 共享皮肤文件是跨模块唯一事实源。旧安装包给两个模块塞了不同的本地默认 skin.txt，
        // 干净安装/卸载重装后共享文件不存在，就会出现相册 aurora、图片编辑 dark。
        // 启动时若共享文件缺失或为空，先补一个统一的 dark；已有选择保持不动。
        public static string EnsureSharedSkin()
        {
            string path = SharedSkinFile();
            try
            {
                bool missing = !System.IO.File.Exists(path);
                if (!missing)
                {
                    try { missing = System.IO.File.ReadAllText(path).Trim().Length == 0; }
                    catch { missing = false; }
                }
                if (missing)
                    System.IO.File.WriteAllText(path, "dark", new System.Text.UTF8Encoding(false));
            }
            catch { }
            return path;
        }
    }
}

