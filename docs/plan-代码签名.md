# 代码签名解决方案（已核实，2026-11-15）

> 结论先行：**买一张个人/单位代码签名证书 + 在构建链两处接入 signtool**。
> Azure Trusted Signing（已更名 Artifact Signing）不可用（准入地区不含中国大陆，个人仅限美/加）；
> EV 证书不要买（微软已取消 EV 免 SmartScreen 特权）。

## 一、购买路径（三选一）

| 路线 | 资质要求 | 成本 | 说明 |
|---|---|---|---|
| **Certum Open Source（主选，个人）** | 自然人 + 证件 + 项目归属材料（GitHub 仓库 URL） | €69/套（含 cryptoCertum 卡 + USB 读卡器，约 ¥600 首年；实体卡国内收货 2-3 周） | shop.certum.eu/open-source-code-signing.html；证书 CN="Open Source Developer + 真名"，Windows 原生信任其根链 |
| SSL.com IV（备选，个人） | 自然人 + 证件 + 电话回拨 | $129/年（+YubiKey $379 或自带云 HSM） | 验证 3-5 天，出证快 |
| TrustAsia ¥4,550/年 或 沃通 OV ¥3,588-4,888/年 | 营业执照（个体户亦可） | 硬件介质强制（CA/B Forum 2023-06 起） | 国内付款/开票/中文客服方便；**正式商业化阶段建议切到这条** |

- **EV 不买**：微软官方（SmartScreen reputation 文档）原文 "EV certificates no longer bypass SmartScreen"。
- **Azure Artifact Signing 不用**：个人验证仅美/加，组织验证不含中国大陆。
- **SmartScreen 信誉机制**：OV/EV 首次下载仍警告，靠"文件哈希下载量 + 证书信誉"数周内消退；
  **签名身份必须跨版本一致**（始终同一张证书）比证书档次更重要。终极方案是上架 Microsoft Store（微软重签），可作长期选项。

## 二、本仓库接入点（两处，别漏第二处）

1. **壳 exe（Tauri 自动签）**：`src-tauri/tauri.conf.json` → `bundle.windows` 加：
   ```json
   "certificateThumbprint": "<certmgr 里的 SHA1 指纹>",
   "digestAlgorithm": "sha256",
   "timestampUrl": "http://timestamp.digicert.com",
   "tsp": true
   ```
2. **LinKey-Setup.exe（必须手动签——它是 make_installer.py 自编的 NSIS 壳，Tauri 不会签）**：
   在 `scripts/make_installer.py` 的 makensis 成功之后加 signtool 调用：
   ```python
   thumb = os.environ.get("LINKEY_CERT_THUMBPRINT")
   if thumb:
       subprocess.run([signtool, "sign", "/sha1", thumb, "/fd", "sha256", "/as",
                       "/tr", "http://timestamp.digicert.com", "/td", "sha256",
                       str(setup_exe)], check=True)
   ```
   `/as` 追加签名（内嵌壳 exe 已被 tauri 签过）；时间戳必须用 RFC3161（`/tr`+`/td`），每次都带（证书过期后签名仍有效）。
3. **runtime.zip / 便携 zip 不签也不必签**：Authenticode 不支持 zip；zip 内关键 PE（node.exe 等）
   已带上游签名，分发完整性由现有 minisign 更新链（publish_release.py）覆盖。zip 内我们自己的
   exe（LinKey.exe）随第 1 步已被签。

## 三、杀软误报申诉通道（签名后仍有误报时用）

| 厂商 | 入口 |
|---|---|
| 微软（SmartScreen + Defender） | microsoft.com/en-us/wdsi/filesubmission（角色选 Software developer，产品选 SmartScreen；≤50MB 单文件，交 Setup.exe 即可） |
| 360 | open.soft.360.cn/report.php（1-2 工作日邮件答复）；白名单 opensoft@360.cn |
| 腾讯电脑管家 | guanjia.qq.com/online_server/lj/（误报申诉） |
| 火绒 | bbs.huorong.cn/forum-44-1.html |

## 四、行动清单

- [ ] 购买证书（个人先走 Certum €69；商业化后换 TrustAsia/沃通 单位证书，届时全员重签并保持发布者名变更公告）
- [ ] tauri.conf.json 加 windows 签名块
- [ ] make_installer.py 加 LINKEY_CERT_THUMBPRINT 签名步骤（未设环境变量时跳过并提示，保持无证书环境可构建）
- [ ] 签名自检：`signtool verify /pa /v out/installer/LinKey-Setup.exe`
- [ ] 首个签名版本发布后，连续数周保持同证书发版积累信誉；同步提交 360/腾讯/火绒白名单

来源：learn.microsoft.com/azure/artifact-signing（准入）、learn.microsoft.com/windows/apps/package-and-deploy/smartscreen-reputation（EV 特权取消原文）、v2.tauri.app/distribute/sign/windows、shop.certum.eu、ssl.com、wosign.com、trustasia.com。
