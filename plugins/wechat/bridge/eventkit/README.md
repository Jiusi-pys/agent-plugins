# Apple 提醒事项只读联调

Mac 端使用 Swift 和 EventKit 访问提醒清单数量，并通过 HTTPS 取得 Ubuntu 的模拟到期数量。无提醒正文、标识符、联系人、聊天内容、标签或附件传输。没有真实提醒增删改操作。Apple 授权弹窗申请的是完整访问，使用范围在程序中限制。应用未写入系统信任库。

- Ubuntu 的 preview.py 从本机以只读方式访问 archive.sqlite3。服务仅绑定配对配置中的 Tailscale IPv4 地址，检查 Mac 来源地址和独立配对令牌。默认端口 18766，只提供 GET /v1/preview。tls.sh 维护专用服务证书。用户级服务约每七天重新加载，剩余不足 30 天时使用本地专属签发密钥续签。证书和令牌都排除在源码之外。
- Mac 在自己的桌面账户中运行 WeChat Reminder Bridge.app。build-mac.sh 需 macOS 14 或以上及相应的 Swift 编译器。install-mac.sh 面向首次安装，需预先在应用支持目录中放入受保护的配对文件及 build 子目录中的已签名程序。变更应用签名可能触发重新授权。专用信任锚只用于这个 HTTPS 请求，凭据经标准输入传给系统 curl。
- 配对文件必须本地生成并通过已验证的通道送达 Mac。Ubuntu 私有 JSON 包含 local、peer、token，Mac 私有 JSON 包含 endpoint、token、anchor（专属 CA 的 DER 证书经 Base64 编码）。两个文件必须仅当前用户可读，切勿复制签发私钥到 Mac。应用只连接配对地址，禁止经过代理或跟随跳转。
- 登录后 Mac 每两分钟提交清单总数、可写数、iCloud 来源估算数和授权状态。Ubuntu 的 eventkit/status.json 只保留最近一份回执。Mac 睡眠可能导致回执过期。后台服务在线不代表 Apple 设备已授权。
- Apple 设备上实际写入、完成回传、冲突处理、去重映射和手机通知都属于后续单独验证范围。不要仅凭授权状态启用外部写入。
