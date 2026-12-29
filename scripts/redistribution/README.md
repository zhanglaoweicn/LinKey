# LinKey 0.3.105 补充版权与许可声明

本目录与安装包内 licenses 共同构成第三方声明。请在复制源代码、安装包和更新包时一并保留。项目根许可不替代第三方条款。Microsoft 及其他上游作者未为本发行版背书。

## 自有代码和上游许可

LinKey 权利人有权授权的自有代码和自有修改按 GNU AGPL 第 3 版（AGPL-3.0-only）提供。包含这些修改和 PyMuPDF 的组合程序按 AGPL 第 3 版分发。上游 HKUDS/DeepTutor 原始代码保留 Apache-2.0，其他独立组件保留各自的条款。不得将独立组件、商标和教学素材一概视为 AGPL 代码。完整许可见 AGPL-3.0.txt、Apache-2.0.txt 与各项原文。

自有知识卡、图标、插图和截图经权利人确认可公开分发。第三方品牌仅用于指明相应服务，不表示合作、赞助或背书。服务商图标来源见 web/public/provider-icons/sources.json。10 个服务图标已替换为自绘字母标签。LobeHub 和 thinking-orbs 的 MIT 许可随附。交互图改编自 [Teachable Figures by ywEdAi](https://github.com/ywEdAi/teachable-figures)，代码为 MIT，原课程内容为 CC BY 4.0，具体改编说明与许可见 knowledge/interactive_figures。

## Microsoft WebView2 Loader

[Microsoft.Web.WebView2 1.0.3800.47](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.3800.47) 的 x64 加载器与发行文件逐字节一致。保留 WebView2-LICENSE.txt 和 WebView2-NOTICE.txt。此处仅指 SDK 加载器与托管库，不授予另行分发浏览器运行时的权利。

## 作者声明与标准条文

以下两份上游发行源码在文件中声明了许可，未附独立许可全文。作者署名取自包元数据。另列的标准条文来自 [SPDX](https://github.com/spdx/license-list-data/tree/main/text)，未虚构版权年份或权利人。

- cobble 0.1.4，作者 Michael Williamson。README.rst 指定 BSD-2-Clause，见 BSD-2-Clause-terms.txt。
- wecom-aibot-sdk 1.0.8，作者 mattzwang。pyproject.toml 与 README.md 指定 MIT，见 MIT-terms.txt。

## 其他组件

- pocketbase 0.17.3 与 llama-index-workflows 2.26.1 随附对应发行标签的 MIT 原文。
- llama-index-instrumentation 0.6.0 的 17 个交付 Python 文件与上游提交 98c52d8ac8f8a89bc2d79cf1d71054b0424a9d27 相同，随附该项目的 MIT 原文。
- client-only 0.0.1 的两个交付文件与 npm 同版一致。package.json 指定 MIT，随附发布时期的 React 项目 MIT 声明。该声明取自 React 仓库，npm 归档没有独立版权文件。
- PyMuPDF 2.2 和 MuPDF 1.28.6 按 AGPL 路径核查。本版内置 FFmpeg 和 LinKey 播放器，构建说明见 MEDIA.md。相关组件的许可、构建参数和源码获取说明见安装目录 licenses。补充声明本身不能替代对应源码。

## 版本依据

- cobble [0.1.4](https://codeload.github.com/mwilliamson/python-cobble/tar.gz/a4f92a3462303c1402c8c55e3b5a45fa3bc2fa37)
- llama-index-workflows [llama-index-workflows@2.26.1](https://codeload.github.com/run-llama/workflows-py/tar.gz/6a612d9414971f579b4af7281332ef6d339080bc)
- pocketbase [v0.17.3](https://codeload.github.com/vaphes/pocketbase/tar.gz/ffb97ee4d92a174c933fc1b603476e55925f16b4)
- wecom-aibot-sdk [v1.0.8](https://codeload.github.com/xiaowangzhixiao/wecom-aibot-python-sdk/tar.gz/6c6650747bc6932cbaafc3a07817bc91a641534c)

- [Instrumentation](https://github.com/run-llama/llama_index/tree/98c52d8ac8f8a89bc2d79cf1d71054b0424a9d27/llama-index-instrumentation)
- [client-only 0.0.1](https://registry.npmjs.org/client-only/-/client-only-0.0.1.tgz)
- [React LICENSE](https://github.com/facebook/react/blob/f0efa1164b7ca8523b081223954d05c88e92053b/LICENSE)

