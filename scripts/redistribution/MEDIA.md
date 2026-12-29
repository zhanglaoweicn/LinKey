# 内置媒体工具

完整安装包含 LinKey 课件播放器、Node 本地编译依赖、WebView2 帧采集程序、FFmpeg 和 FFprobe。正常导出不需要 npm、Chrome 或另装编码器。Windows 需要可用的 WebView2 Runtime。云端生成、语音和图片服务仍需相应服务凭据。高级浏览器检查使用 Edge 或 Chrome。

播放器按 LinKey 课件模板实现。remotion 目录名和导入别名用于兼容，未分发 Remotion 或 @remotion/player，不保证运行任意第三方项目。WebView2 SDK 条款见 WebView2-LICENSE.txt 和 WebView2-NOTICE.txt。

FFmpeg 和 FFprobe 是通过命令行调用的独立程序，按 GPL v3 或更高版本分发，不提供担保。包含 x264、LAME 和 zlib。见同目录 FFmpeg、x264、LAME、zlib 许可文件。专利许可需按实际用途及地区另行评估。

LinKey-Media-Source.zip 随安装包提供对应源码、来源、校验值与构建脚本。将其解压到空目录，使用 MSYS2 MINGW64（GCC 16.1.0、binutils、make、pkgconf、nasm、diffutils、perl、tar、gzip 和标准 Unix 工具）运行 bash build-rc6.sh。产物位于 ff6。库均从所附源码构建，不需要第三方预编译编解码包。重建可能因时间戳和工具链产生不同摘要。发行前应复核并更新媒体摘要与许可清单。

完整安装程序包含 Microsoft Edge WebView2 Evergreen x64 离线安装器。仅在系统探测未通过时安装，系统组件由微软维护，卸载 LinKey 时保留。适用微软独立许可，见 https://developer.microsoft.com/microsoft-edge/webview2/ 和 https://learn.microsoft.com/microsoft-edge/webview2/concepts/distribution 。微软签名已验证，SHA-256 为 3676000d661ef2532b384d985c4e508862f3f7c0426a9e7c66895c28d9f0c8ac。
