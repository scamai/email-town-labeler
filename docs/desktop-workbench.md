简体中文 · [English](desktop-workbench.en.md)

[返回 README](../README.md)

# 本机统一邮件工作台

[下载应用](#下载应用) · [从源码打开](#从源码打开) · [连接邮箱](#连接邮箱) · [统一处理](#统一处理) · [键盘快捷键](#键盘快捷键) · [语言与颜色](#语言与颜色) · [数据与隐私](#数据与隐私) · [恢复与验证](#恢复与验证)

工作台把已授权账户的邮件放进同一列表，支持收件箱、已发送、归档和垃圾箱视图、分类和搜索。
它也支持明确操作的读/未读、星标、归档、垃圾箱、恢复以及纯文本收发、回复、转发和附件。
手动分类保存在本机；外部邮箱变更只在用户明确操作时发生。

它可以作为 Email Town 桌面应用运行（macOS 版已签名并经 Apple 公证；Windows/Linux 版尚未签名；不在应用商店），也可以从源码在浏览器中运行。

## 下载应用

从 v0.1.1 之后的第一个版本起（v0.1.1 没有），每个 Release 页面都附带可直接运行的应用，
不需要终端、Python 或 uv。macOS 打开磁盘映像，把 Email Town 拖进“应用程序”；Windows 和 Linux 解压后双击即可。

| 文件 | 适用系统 |
|---|---|
| `Email-Town-<version>-macos-arm64.dmg` | Apple 芯片的 macOS 14 或更新版本。由 Reality Inc. 签名并经 Apple 公证，打开时不会有警告。Intel Mac 请[从源码打开](#从源码打开) |
| `Email-Town-<version>-windows-x64.zip` | Windows 10/11 x64，需要 Microsoft Edge WebView2 Runtime（Windows 11 自带） |
| `Email-Town-<version>-linux-x64.zip` | 在 Ubuntu 24.04 上构建（需 glibc 2.39 或更新）。需要发行版自带的 GTK 3 和 WebKitGTK 4.1：Debian/Ubuntu 运行 `sudo apt install gir1.2-webkit2-4.1` |

v0.1.2 没有 Windows 文件（它的 Windows 构建未通过发布检查）；v0.1.3 起提供。

**Windows 和 Linux 版目前未签名**，第一次打开需要多一步。只对从本仓库 Releases 页面下载的 zip 这样做：

- **Windows：** SmartScreen 显示“Windows 已保护你的电脑”。点击**更多信息 → 仍要运行**。
- **Linux：** 在解压出的 `email-town` 文件夹中运行 `email-town`。

窗口里显示的工作台和浏览器版相同。跳到 Gmail/Outlook 原邮件的链接、Microsoft 登录页面和 Google
登录会在默认浏览器中打开；下载附件时会询问保存位置。**在 macOS 上关闭窗口后，Email Town 留在后台**：继续同步、
分类并完成你已经开始的邮件操作，点 Dock 图标即可回到窗口。**退出**（<kbd>⌘Q</kbd>，或在 Dock 中选“退出”）会先完成已经
开始的邮件操作（几百封的批量删除也会做完），再停止工作台及其模型进程；只有 90 秒内一封都没完成（离线）时才放弃。
Windows 和 Linux 上关闭窗口即退出，同样先完成这些操作。如果 `email-town-labeler desktop` 已经在同一个数据目录运行，
应用会在它上面打开窗口，关闭窗口后它继续运行。

应用与 CLI 使用相同的配置和数据目录（`EMAIL_TOWN_LABELER_HOME` 同样可以改变位置）。模型不在应用里：
没有 `config.toml` 或其中没有 `[model] ref` 时，工作台使用已发布的本机模型 `town-modernbert-int8`，在第一次分类邮件时下载一次并校验
sha256（下载 263 MB，解压后 382 MB）；下载期间列表上方会提示，邮件照常可读。`config.toml` 中指定的模型（包括纯关键词的 `rules`）始终优先。日志是数据目录中的 `workbench/desktop.log`
（macOS `~/Library/Application Support/email-town-labeler/`，Windows `%LOCALAPPDATA%\email-town-labeler\`，
Linux `~/.local/share/email-town-labeler/`），不包含邮件内容。要检查下载的应用，用 `--self-check` 运行它；
它报告应用能加载哪些组件，不打开窗口，也不读写你的数据：

```sh
"/Applications/Email Town.app/Contents/MacOS/Email Town" --self-check
```

下载的应用取代下面的源码启动器；如果生成过 `~/Applications/Email Town.app`，请删除它，只保留一个“Email Town”。

**自己构建**（在本仓库检出中，在目标平台上运行）：

```sh
uv run --extra app --group app-build python scripts/build_app.py --zip
uv run --extra app --group app-build python scripts/smoke_app.py -- "dist/Email Town.app/Contents/MacOS/Email Town"
```

`build_app.py` 生成 `dist/Email Town.app`（macOS）、`dist/Email Town/`（Windows）或 `dist/email-town/`（Linux），
加 `--zip` 时还生成发布用的压缩包。在 Apple M4 Pro（macOS，Python 3.12）上它报告构建用时 11 秒、应用 136 MB、
zip 49 MB。`smoke_app.py` 运行自检，在新的临时数据目录上打开应用，检查服务、第二次启动和干净退出，从不接触你的邮件数据。
Linux 还需要 `pywebview[gtk]`（PyGObject）和 GTK 开发包，[Desktop app 工作流](../.github/workflows/app.yml)
列出了它们。该工作流在三个平台上构建并冒烟测试，只在手动启动或推送 `v*` 标签时运行。其中 macOS 构建在项目自己的
Mac 上运行（[app-macos.yml](../.github/workflows/app-macos.yml)），只针对 `main` 或 `v*` 标签。那台 Mac 的
runner 还没有图形登录会话，打不开窗口，所以那里的冒烟测试只做应用自检，运行结果会注明这一点。窗口在 Windows 和 Linux
上测试，macOS 上的窗口在每次发布前测试（[发布说明](releasing.md#before-announcing-test-the-installed-app)）。

## 从源码打开

已安装 CLI 的电脑：

```sh
email-town-labeler desktop --background
```

首次安装可使用 `uv tool install 'email-town-labeler[onnx,desktop]'`；使用本分支源码时运行
`uv tool install --editable '.[onnx,desktop]'`。`desktop` extra 为 IMAP 提供系统钥匙串支持。
分类使用 `config.toml` 中的模型；没有配置模型时使用 `town-modernbert-int8`（首次下载 263 MB）。分类内容不上传。桌面工作台的收发功能
与只负责标签的 CLI 服务分开。

命令会打开浏览器里的本机界面。重复执行会打开同一个运行实例；关闭浏览器不会停止后台进程。

macOS 源码检出可生成双击入口：

```sh
python3 scripts/install_macos_workbench.py
```

默认生成 `~/Applications/Email Town.app`，指向已安装的 CLI；不安装登录启动项。
更新源码后，先停止工作台再重新打开，才能加载新的 Python 后端。

```sh
email-town-labeler desktop --stop
# 需要前台运行/排查时：
email-town-labeler desktop --no-browser
```

界面只绑定 `127.0.0.1` 的随机端口。终端显示的裸地址没有登录权限，使用启动器打开。
不要把本机私密启动链接发给别人。

想从源码使用原生窗口而不是浏览器：安装 `app` extra 后运行 `email-town`
（`uv tool install --editable '.[app]'`；Linux 另需 `pywebview[gtk]` 或发行版的 PyGObject）。

## 连接邮箱

第一次打开、还没有邮箱时，列表中间的 **Add an email account** 就是入口。已有默认 Gmail 授权会自动纳入，并以邮箱地址显示。其他账户从侧栏“Accounts → + Add”（添加账户）连接；显示名称可不填，留空时以邮箱地址显示。
应用不会读取 Outlook 或 Apple Mail 保存的登录凭据。

| 邮箱 | 连接方式 | 需要准备 |
|---|---|---|
| Google / Gmail | 浏览器登录 Google，Gmail modify 读信、发信和管理权限 | 软件自带的 Google 登录客户端，或在对话框中导入自己的 Desktop OAuth 客户端文件（[Google 设置](google-cloud-setup.md)）；两者都没有时，可在“Other email”中用应用专用密码添加 Gmail |
| Microsoft / Outlook | Microsoft 设备代码登录 | 软件自带 Microsoft 应用 ID 时无需准备；否则在“Use your own Microsoft app registration”中填写自己的公共客户端应用 ID；租户可能要求管理员同意 |
| 其他邮箱（iCloud、Yahoo、QQ…） | TLS IMAP/SMTP + 应用专用密码 | 输入邮箱地址后，常见服务商会自动填好服务器设置并给出生成应用专用密码的链接；其他服务商需填写服务器 |
| 已有 Email Town 目录 | 填写该账户的 `--home` 绝对目录 | 该目录包含自己的有效 Gmail 授权 |

### 下载版现在能连哪些邮箱

从 Releases 页面下载的应用（到 v0.1.7 为止）**没有内置 Google 登录客户端，也没有内置 Microsoft 应用 ID**，
所以“Google / Gmail”和“Microsoft / Outlook”两个按钮对普通用户还用不了。能直接用的是应用专用密码这条路：

| 邮箱 | 下载版能不能直接用 | 怎么做 |
|---|---|---|
| Gmail（个人） | 能，用应用专用密码 | 先在 Google 账户开启两步验证，到 [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) 生成 16 位应用专用密码；在 Email Town 里点 **Accounts → +** → **Other email**，填 Gmail 地址和这个密码。这条路不保留 Gmail 标签 |
| Gmail（公司 Google Workspace） | 看管理员 | 同上；如果管理员关闭了 IMAP 或应用专用密码，就连不上，需要找管理员 |
| iCloud、Yahoo、AOL、Fastmail、Zoho、QQ 邮箱 | 能 | **Other email** → 填地址，应用会自动填好服务器并给出生成应用专用密码（QQ 叫“授权码”）的链接 |
| Outlook.com / Hotmail / Microsoft 365 | 暂时不能 | 需要自己在 Microsoft Entra 注册公共客户端应用，把应用 ID 填进 **Use your own Microsoft app registration**；普通用户做不了，等后续版本内置 |
| 网易 163 / 126 | 不能 | 需要 IMAP ID 握手，尚未支持 |

点“Google / Gmail”浏览器登录（不需要应用专用密码、也不用开两步验证），要等 Google 审核通过 `gmail.modify` 权限后才会进入发布版。
用 `scripts/build_app.py --google-client` 构建的版本现在就能用：从 2026-11-21 起，项目的登录客户端已发布（“In production”）但未经审核，
所以登录时 Google 会显示“Google hasn't verified this app”（点 **Advanced → Go to Email Town (unsafe)**）；审核前，这个客户端
总共最多只能让 100 个 Google 账号登录；登录也不再每 7 天过期（[原因](google-cloud-setup.md#4-audience-testing-vs-production-external-only)）。
非 Google 邮箱完全不受 Google 审核影响。

已内置 Gmail、iCloud、Yahoo、AOL、Fastmail、Zoho、QQ 邮箱的建议设置，可在“Server settings”中修改。Outlook.com、Hotmail、Live
地址会引导到 Microsoft 登录，因为 Outlook.com 已不再接受应用专用密码。网易 163/126 需要 IMAP ID 握手，目前尚未支持。

新建 Microsoft 账户需支持你的账户类型，使用 delegated `Mail.ReadWrite` / `Mail.Send` / `User.Read` 与
`offline_access`；已有只读授权需重新授权，绝不静默扩大权限。参考 [Microsoft 设备授权文档](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-device-code)。
不能把 Gmail 授权拿来读取 Microsoft 账户。每个邮箱都需要它自己的登录授权。
Exchange 本地部署不等于 Microsoft Graph 邮箱；需管理员允许的 IMAP 或其他适配。

账户旁的“⋯”提供暂停、恢复和重新授权。暂停只是停止自动同步，已载入邮件仍能查看。
重新授权保留原账户的整理状态，并检查邮箱身份；登录其他邮箱请使用侧栏“+ Add”（添加账户）。

## 统一处理

- 三栏布局，与 Outlook 相同：文件夹与筛选、邮件列表、阅读区。拖动栏间分隔线（或聚焦后按 ←/→）调整宽度，双击恢复默认；宽度保存在本机，退出再打开后保持不变。
- 文件夹栏依次是 Inbox、Drafts、Sent、Archive、Trash。处理完一封邮件就**归档**（<kbd>e</kbd> 或 <kbd>d</kbd>），和 Gmail 一样：它离开这里的收件箱，也离开邮箱本身的收件箱，所有邮件软件看到的一致。归档的邮件在 **Archive** 里，分类保留，**Restore** 放回收件箱。（0.1.7 之前另有一个只在本机生效的 **Done**；用它标过的邮件会重新出现在收件箱，归档后才离开。）
- **一键整理（Tidy up）**：顶栏按钮，把已载入的收件箱整理成两份清单。**Clear out** 按发件人和分类各列一行，并给出建议：推广进垃圾箱，订阅和更新归档，订单和旅行保留。可以逐行改，再点 **Clean up** 一次执行，同样有 5 秒撤销；垃圾箱是服务商的垃圾箱。你对某个发件人的选择下次会作为建议，只对同一分类生效。加星和可能需要你处理的邮件不会出现在这份清单里。总是归档的发件人可以勾选 **Archive new ones automatically**：此后该发件人这一分类的新邮件一到就归档（Email Town 开着并显示收件箱时）。已有的邮件不动，你移回收件箱的邮件会留下，任何邮件都不会自动进垃圾箱。这些发件人列在 **Archived automatically** 下，显示已归档封数，点 **Stop** 停止。**Look further back** 载入更早的邮件，每个账户最多 1,000 封。**May need a reply** 列出待处理、新发件人和 Other mail，最新的 20 封在前。来自真人和同事的邮件、安全提醒，以及模型不确定的邮件，也不会出现在 **Clear out** 里。
- **让 Claude 整理**：在 Tidy up 顶部把 **This computer** 换成 **Claude**（需要已登录的 Claude Code）。Claude 会看一遍收件箱，之后新邮件一到就处理，页面分两个标签页。**Needs you**：先是要回的，附草稿（**Edit and send** 在编辑器里打开，需要你决定的地方用 [方括号] 标出），再是要做的事；同一发件人三封以上同类邮件合成一条；旁边的 **Worth knowing** 看一眼后点 **Done reading**。**Sorted away**：每个发件人一行，用几个词说明内容，供你快速扫一遍；**Check these first** 放真人来信和 Claude 读过正文才决定的邮件；点一行看具体邮件，**Put back** 放回收件箱并让该发件人以后都留下；**All looks right** 清空这份清单，下次只看新增的；垃圾邮件在 **For Trash** 下等你点 **Move to Trash**。Gmail 账户里不需要你处理的邮件会直接归档，不再询问；Microsoft 和 IMAP 账户无法可靠地放回邮件，所以要等你点 **Archive**。加星的、你标为待处理的，以及你放回过的发件人始终留在收件箱。这会把邮件信息发给 Anthropic，见[隐私说明](privacy.md#sorted-by-claude)。
- **合并显示（Bundles）**：收件箱里，订阅、推广、更新、订单和旅行这五类各合并成一行，放在该类最新一封邮件的位置，显示封数、未读数和前几个发件人。待处理、新发件人和 Other mail 始终逐封显示。点合并行打开这一类；**Archive all** 一次归档整类，同样有 5 秒撤销。打开某一类后，**Show one by one** 让这一类在收件箱里恢复逐封显示（**Bundle them** 改回合并），设置保存在本机。搜索、选中某个分类或其他文件夹时总是逐封显示。<kbd>j</kbd>/<kbd>k</kbd> 只在邮件之间移动，会跳过合并行。
- 分类和账户各只显示一个数字：当前范围内的未读数。点一个分类按它筛选，再点一次（或点列表顶部它的标签）取消筛选。只有一个账户时不显示“All accounts”，每行也不显示账户名。
- 列表顶部是日期范围（All / Today / Earlier）、**Unread** 开关、每个生效筛选的可删除标签和邮件数；搜索框在顶栏，只查已载入的主题和发件人。筛选可以组合，清除搜索与筛选会回到默认视图。打开 **Unread** 只列出当前范围内的未读邮件（例如先点 Updates，再点 Unread）；在这个视图里读过的邮件会留在列表里（不再加粗），直到换文件夹、分类、账户、日期或搜索，和 Gmail、Outlook 一样，不会在你打开它时从列表里跳走。
- 每行固定两行：发件人名字和时间；主题、分类和星标。未读邮件加粗，左边缘有蓝条。总数和分类来源（自动分类、用户修正、尚待分类）显示在各项的悬停提示和无障碍名称里。只有当前文件夹有已载入的未读计数，未载入的文件夹不会被当作零未读。
- 打开邮件可预览（有 HTML 版本时按原排版，可切换纯文本），在本机更改分类（可撤销）。支持批量操作。
- 分类统计不用“0 wrong”暗示准确率；未检查的自动分类不能据此判定为正确。
- 加载失败、暂停账户和真正的空文件夹有不同提示；一个账户出错不会清掉其他账户的已载入邮件。
- Gmail 已有项目分类标签会直接显示；没有这类标签的邮件、Microsoft 和 IMAP 邮件使用共享的本机模型；自己的已发送邮件不分类，垃圾箱里还没有分类的邮件也不再分类。
- **Other mail** 收纳目前没有明确类别的邮件，例如普通来信，也包括模型把握不够的邮件。得分低于置信门槛（`[model] min_confidence`，默认 0.55；Action needed 用 `[policy] action_threshold`）的类别按“不属于任何类别”处理。还在等模型分类的邮件也暂时列在这里（阅读区显示 **Sorting…**），分类的提示里会单独算作“等待分类”。自己发出的邮件显示 **Not classified**，不计入 Other mail。
- 本机手动分类优先于自动分类，不写回服务端。
- **模型会从你选的分类里学习**：每次模型分类都把模型对七个类别的分数和八个是/否特征（邮件列表头、Gmail 标签页、日历邀请）存进 `learning.sqlite`，以邮件的不透明 ID 为键，只有数字，没有邮件内容。你在一封邮件上设的分类就是对那次判断的纠正（**Undo** 会撤回），按你选择的时间记日期；模型给的分类 7 天没被改动，算一次弱确认。越近的选择分量越重（90 天后减半），所以你对某个分类的理解变了，模型会跟着变。发件人规则不计入，免得一条规则把同一个发件人变成几十个样本。攒够 30 次纠正后，工作台最多每天一次用和 [`learn`](models.md#improving-from-use-learn) 相同的代码在模型之上拟合一个小的个人分类头，只有它用你较早的选择拟合后、预测你之后的选择比原模型更准才启用；同时重新调整 Action needed 和推广的阈值。列表里模型给的分类会立即用存好的分数重新判断（不再跑模型），新邮件到达时也用这个分类头。有学习功能之前就已在列表里的邮件会再分类一次，以便它们也能被学习。在 `config.toml` 里设 `[learn] auto = false` 可关闭；删除工作台目录里的 `personal.json` 即回到原始模型。
- **按发件人决定一次**：更改分类的对话框里有 **Always use this category for mail from …**。勾上后，这个发件人已载入的其他邮件和以后发来的邮件都用这个分类，优先于服务商标签和模型（单封邮件上手动设的分类仍以那封为准）。比如一份订阅被分进了待处理，勾一次，它和以后每一期都会进订阅的合并行。提示条里的 **Undo** 会撤掉这条规则；再打开对话框时勾选框是勾上的，取消勾选即删除规则。规则只作用于收到的邮件，只保存在本机。
- 有 HTML 版本的邮件按发件人的排版显示（和 Gmail 一样）：版式、颜色、按钮和内嵌图片。HTML 先按白名单清理（去掉脚本、表单、框架、SVG 和事件属性；链接只保留 http、https、mailto），再放进一个不能运行代码、不能提交表单、除图片外不能联网的隔离框里；链接在系统浏览器打开。点 **Plain text** 切到该邮件的纯文本版本，图片显示在正文下方。CID 内嵌的 PNG、JPEG、GIF、WebP、AVIF、BMP 自动从邮箱加载（每张最多 8 MiB，纯文本预览合计最多 32 MiB）。HTTPS 外链图片默认不加载，点击 **Show images**（排版视图）或 **Load external images**（纯文本）后仅对这封邮件启用；它可能让发件人知道你打开了邮件。不支持的来源、SVG 或过大的内嵌图片可通过原邮件或下载附件查看。Gmail/Outlook 支持跳回原邮件页面；也可直接在工作台回复、转发、添加及下载附件。

默认每账户载入最近 100 封收件箱邮件；“载入更多”每次增加 100，最高每账户 1000。
列表会明确提示截断，计数只代表已载入邮件。最多 32 个账户；每次最多处理 500 封。
Inbox、Sent、Archive、Trash 是独立视图；归档后本机整理状态仍保留。
批量选择只包括当前已载入且符合筛选的邮件，不代表邮箱里的全部邮件。

写信、回复、回复全部和转发支持 To/Cc/Bcc、纯文本正文及附件。草稿保存在本机；
发送失败、结果不确定或部分收件人失败时保留草稿，不会自动重发。转发不自动复制附件，需自行重新添加。
点 Send 后写信窗口立即关闭，邮件等 5 秒才发出：这期间点提示条里的 **Undo** 就不会发出，邮件回到写信窗口；5 秒内退出应用会立刻发出。
Gmail/SMTP 附件合计上限为 20 MiB，Graph 为 2 MiB；下载上限分别为 20 MiB 和 8 MiB。
IMAP 发信需要额外填写 SMTP 服务器，并且只走 TLS（STARTTLS 或直接 TLS）；服务器不支持 UID MOVE 时，归档、删除和恢复会被拒绝，不会删除任何邮件。

在一封邮件上停留 1.5 秒会像 Gmail 阅读窗格一样把它标为已读（用 j/k 快速经过不算）：列表中的加粗和蓝点随即消失，写回邮箱在后台完成（失败会恢复原状）。点 **Mark unread** 后，
它会保持未读，直到再次打开。没有管理邮件权限或已暂停的账户不做改动。当前文件夹的标签上显示符合当前筛选的已载入未读数。

和 Gmail 一样，鼠标悬停在某行（或用键盘移到该行）时，时间位置会换成归档、删除、标为已读/未读按钮，每行还有星标；
它们不会打开邮件。归档或删除正在查看的邮件后，宽窗口会自动打开下一封（更早的），窄窗口则回到列表。
触屏只显示星标；只读账户两者都不显示。

已读、星标、归档、删除和恢复会修改所选账户的原邮件，其他客户端同步后也能看到。
删除是移入服务商垃圾箱；恢复返回收件箱。归档和删除后 5 秒内可以点提示条里的 **Undo**：这 5 秒里改动还没发给邮箱，撤销就什么都不会发；5 秒内退出应用会立刻发出，不会丢。手动分类仍只在本机生效。

自动同步间隔 60 秒。界面保持一个最长 10 秒的等待请求，本机状态一变就更新。Gmail 冷启动时邮件按每批 25 封陆续显示；
切回已打开过的文件夹会先显示上次的列表再校验。Microsoft/IMAP 账户最新 10 封的正文会预先读取，打开时无需等待。一个账户断线不会清空其他账户；断线账户保留
最后一次列表并显示错误。手动分类重启后仍存在；撤销令牌仅在当前进程中保存。

顶部的 **Compose** 用于写信，**Drafts** 用于本机草稿。列表每封邮件依次显示发件人和时间、主题、分类与账户。
选择邮件后才显示批量操作；**More** 中区分原邮箱操作与本机分类操作。
预览顶部保留归档、垃圾箱和 More，回复/转发位于发件人信息下方。
窗口宽度不足 1200 CSS 像素时，打开邮件会替换列表，点击 **Back** 返回原位置；
不足 768 像素时，通过左上角菜单打开账户和筛选。写信字段可以滚动，**Send / Save draft** 固定在窗口底部。
见[布局决策](design-spec.md#desktop-layout-and-alignment)。

## 键盘快捷键

在应用中按 <kbd>?</kbd>（或点右下角 **Keyboard shortcuts**）查看列表。单键沿用 Gmail 的习惯，只在没有在输入框里打字、
也没有在用输入法拼写时生效；⌘ 组合键沿用 Apple Mail（Windows 和 Linux 上为 Ctrl）。

| 按键 | 操作 |
|---|---|
| <kbd>j</kbd> / <kbd>k</kbd>（或 <kbd>↓</kbd> / <kbd>↑</kbd>） | 下一封（更早）/ 上一封（更新） |
| <kbd>/</kbd> 或 <kbd>⌘F</kbd> | 搜索 |
| <kbd>⌘A</kbd> | 在列表里选中当前筛选下已加载的邮件（最多 500 封），在阅读窗格里选中正文，在输入框里选中输入内容 |
| <kbd>g</kbd> 再按 <kbd>i</kbd> / <kbd>s</kbd> / <kbd>a</kbd> / <kbd>t</kbd> | 收件箱、已发送、归档、废纸篓 |
| <kbd>x</kbd> | 选中或取消选中打开的邮件 |
| <kbd>Shift</kbd> 点击 · <kbd>⌘</kbd> 点击 | 选中一个范围（行或复选框）· 单独加选或取消一封且不打开它 |
| <kbd>Shift j</kbd> / <kbd>Shift k</kbd> | 向下 / 向上扩展选择 |
| <kbd>*</kbd> 再按 <kbd>a</kbd> / <kbd>n</kbd> / <kbd>r</kbd> / <kbd>u</kbd> / <kbd>s</kbd> / <kbd>t</kbd> | 全选、全不选、选已读、选未读、选有星标、选无星标（“Select all loaded”旁的 ▾ 菜单里也有） |
| <kbd>e</kbd> 或 <kbd>d</kbd> | 归档，即处理完了（有选中时作用于选中项，否则作用于打开的邮件） |
| <kbd>#</kbd>、<kbd>Delete</kbd> 或 <kbd>Backspace</kbd> | 移到废纸篓（和按钮一样会先确认） |
| <kbd>s</kbd> · <kbd>Shift U</kbd> · <kbd>Shift I</kbd> | 加/去星标 · 标为未读 · 标为已读 |
| <kbd>c</kbd> 或 <kbd>⌘N</kbd> | 写新邮件 |
| <kbd>r</kbd> / <kbd>a</kbd> / <kbd>f</kbd> 或 <kbd>⌘R</kbd> / <kbd>⌘⇧R</kbd> / <kbd>⌘⇧F</kbd> | 回复 / 全部回复 / 转发 |
| <kbd>⌘Enter</kbd> | 发送正在写的邮件 |
| <kbd>Esc</kbd> | 取消选择；返回列表；关闭菜单或对话框 |

macOS 应用的菜单另外提供 <kbd>⌘Z</kbd> / <kbd>⇧⌘Z</kbd>（撤销、重做）、<kbd>⌘X</kbd> <kbd>⌘C</kbd> <kbd>⌘V</kbd>、
<kbd>⌘M</kbd>（最小化）、<kbd>⌘W</kbd>（关闭窗口，应用留在后台）、<kbd>⌘H</kbd>（隐藏）和 <kbd>⌘Q</kbd>（退出）。窗口没有右键菜单，请用键盘复制粘贴。

## 语言与颜色

工作台默认使用英文，包括账户设置、同步提示和错误信息。邮件内容、用户设置的账户名称、
分类 ID 和已有服务端标签保持原样；日期使用英文格式和本机时区。

同一分类在侧栏、列表和预览中使用相同颜色：待处理为橙色、新发件人为蓝色、订阅为绿色、
订单为紫色、推广为玫红、旅行为青蓝、更新为金色、Other mail 为灰色。明暗主题分别调整亮度；
选中状态同时显示勾号和边线，文字名称始终保留。颜色修改只影响工作台显示。

封蜡信 Logo（蜡封上压着一座小房子，即“小镇”）同时用于页面、浏览器图标、Mac 启动器和[桌面应用](#下载应用)（启动器未签名；macOS 桌面应用的发布版已签名并公证）。图标由 `scripts/build_desktop_brand.py` 绘制，包括 macOS 26 及以上使用的 Icon Composer 图标（[说明](brand.md)）。可在装有 Xcode 26 或更高版本的 macOS 上重建：

```sh
uv run --with pillow python scripts/build_desktop_brand.py
python3 scripts/install_macos_workbench.py
```

浏览器测试会检查八种分类的明暗主题对比度（分类文字对比度至少 4.5:1）、列表与侧栏颜色一致性，以及更改分类后的预览颜色。这些检查不等于完整的无障碍认证。

## 数据与隐私

这是对旧 CLI“只输出 ID 和计数”的明确扩展：工作台会在**本机浏览器内存**中显示主题、
发件人和正文。正文在进程中最多缓存 300 封（含每个 Gmail 账户预读的最新 30 封、每个 Microsoft/IMAP 账户的最新 10 封），每封最多 262,144 个文本字符及 50 条图片引用；每个打开的页面在浏览器内存中缓存最多 150 封已打开或预读的邮件详情。退出后不保留正文缓存。
切换邮件或会话失效会释放图片 Blob。外链图片由浏览器直接请求，不发送 Referer 或工作台令牌；图片服务器能看到浏览器 IP 和图片 URL，并适用该服务器的 Cookie 与缓存策略。
正文从不写入磁盘。邮件列表会缓存到磁盘：`cache.sqlite` 保存每个文件夹已加载范围内的主题、发件人、日期、已读/星标、分类（及给出该分类的模型和规则版本，版本变了会重新分类）和 ID
（Gmail 另存邮件头元数据和同步位置），重启后立即显示，Gmail 只需读取变化部分；删除该文件即可清空。主动保存或发送前保存的草稿及附件会留在本机。没有遥测；除非你让 [Claude 整理收件箱](privacy.md#sorted-by-claude)，也没有远程分类。操作系统交换区、浏览器扩展及截屏仍属于本机环境。

`data_dir/workbench/` 中保存：

- `accounts.json`：账户名称、服务商、连接设置和邮箱身份哈希；IMAP 用户名属于个人数据。
- `workflow.sqlite`：账户隔离的消息哈希、手动分类及其选择时间、完成标记（Tidy up 的 **No reply needed**）、操作版本，发件人规则（只存地址的带密钥哈希，不存地址本身），Tidy up 里的选择（同样是哈希），自动归档的发件人（为了能找到并停止，保存可读的名称、地址和分类），以及哪些分类合并显示和栏宽；没有邮件内容。
- `learning.sqlite`：每次模型分类的消息哈希、模型分数、八个是/否特征和最终分类，只有数字，没有邮件内容；`personal.json`：从你的修改学到的个人分类头和阈值。两者都来自你的邮件，请勿外传。
- `sorted.sqlite`：让 Claude 整理时，每封邮件的处理结果；发件人、主题、日期和 Claude 写的几个词保留 14 天；不含正文。你放回过的发件人名称保留到你取消为止。
- `cache.sqlite`：邮件列表缓存（主题、发件人、日期、已读/星标、分类及其模型和规则版本、ID 及 Gmail 同步位置），不含正文、摘要或附件；仅当前用户可读写，未额外加密。
- `mail/mail.sqlite`：草稿正文、附件和操作回执，仅当前用户可访问，未额外加密；部分 SMTP 发送回执可能保留收件人地址。
- `accounts/`：OAuth 令牌，文件权限为仅当前用户读写；IMAP 密码存于系统凭据服务。
- `launch.json`：私密启动能力链接；`desktop.log`：不包含邮件内容的运行信息。为了能回答"这封邮件发生了什么"，它按邮件不透明 ID 的前 8 位记录：每次打开及方式（点击、`j`/`k`、Shift+J、自动跳转、箭头）、勾选变化、生效的快捷键、邮箱操作及逐封结果、每次"打开即已读"的判断，以及同步时邮箱返回的已读/星标变化。页面事件经过只保留短标记的过滤，标题、地址和正文无法写入。其他库的日志只记录 WARNING 及以上，而且只留日志器名称、级别和异常类型，不留原文，因为这类原文可能带有请求地址或凭据。

读取邮件仍需要连接原邮箱服务商；“on device”指分类与整理在本机运行，不代表断网后能下载邮件。
现有 Gmail 标签后台服务可继续独立运行。工作台不会自动使用一个账户的联系人关系来推断另一个账户。
详细威胁模型见 [隐私说明](privacy.md)。

## 恢复与验证

邮箱授权过期：账户旁“⋯”→“Reauthorize this mailbox”（重新授权）。本地应用会话过期时，从启动器重新打开 Email Town。
暂时加载失败可点 **Retry mail load**，保留当前会话、筛选、选择和草稿；预览失败可点 **Retry message**。
这些按钮只重试读取，不重试结果不确定的发送。恢复时会清除过期提示，也不会抢走你已移到输入框的焦点。
网络故障需先恢复连接，再重试或等待后台同步。
系统钥匙串不可用时 IMAP 连接会停止，不降级为明文密码文件。模型失败时仍可查看邮件并手动分类。

本机测试命令：

```sh
uv run --extra dev pytest tests/test_desktop_*.py
uv run --extra dev --with playwright playwright install chromium webkit
uv run --extra dev --with playwright python scripts/check_desktop_ui.py
uv run --extra dev --with playwright python scripts/check_mail_ui.py
uv run --extra dev --with playwright python scripts/check_layout_ui.py
uv run --extra dev --with playwright python scripts/check_recovery_ui.py
uv run --extra dev --with playwright python scripts/check_outbox_layout_ui.py
uv run --extra dev --with playwright python scripts/check_list_reconciliation_ui.py
# Also run WebKit; this does not replace native macOS acceptance:
EMAIL_TOWN_UI_ENGINE=webkit uv run --extra dev --with playwright python scripts/check_desktop_ui.py
EMAIL_TOWN_UI_ENGINE=webkit uv run --extra dev --with playwright python scripts/check_mail_ui.py
```

浏览器测试使用明确标注的合成双账户数据，检查真实本地 HTTP 操作、筛选、预览、分类撤销、
分类持久化、键盘和 390/768/1280/1440 四种宽度的明暗主题。它不能证明未授权邮箱的真实连接。

真实多服务商验收还需各自授权的账户，测试新增邮件、授权过期、重新授权和客户端标签反馈。
邮件操作测试使用模拟服务商，覆盖写信、附件、草稿、回复、批量删除与恢复，以及发送结果不确定等情况。
真实发送和移动需使用获准的测试邮件另行验证，模拟测试不能证明服务商的真实往返结果。
