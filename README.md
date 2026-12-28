<p align="center">
  <img src="https://raw.githubusercontent.com/rustdesk/rustdesk/master/res/logo-header.svg" alt="RustDesk - Your remote desktop">
</p>

# syscc RustDesk 构建仓库

[![本仓库最新发布](https://img.shields.io/github/release/syscc/rustdesk.svg?label=syscc%2Frustdesk)](https://github.com/syscc/rustdesk/releases) [![上游最新发布](https://img.shields.io/github/release/rustdesk/rustdesk.svg?label=rustdesk%2Frustdesk)](https://github.com/rustdesk/rustdesk/releases)

本仓库用于构建 [rustdesk/rustdesk](https://github.com/rustdesk/rustdesk)，不在 `main` 中维护独立的 RustDesk 业务源码。
正式构建先固定上游稳定 tag 和 commit，生成包含源码、workflow、actions、patches、scripts 及物化子模块的临时快照，再从快照 ref 执行上游构建。

## 分支职责

- 上游 `rustdesk/rustdesk`：提供实际构建源码。
- `main`：只保存构建工作流、构建辅助脚本、替换 action、替换脚本和本说明，不作为业务源码来源。

## 构建链路

```text
运行 Flutter Tag Build
        ↓
解析 source-ref 与 upload-tag：值为 Latest 时取上游最新正式版 tag（如 1.5.3）
        ↓
按 source-ref checkout rustdesk/rustdesk
        ↓
inspect-source 预检：读取 Cargo 版本、vcpkg baseline、源码 SHA 和构建能力，并在需要发布时预创建 Release
        ↓
所有平台按同一个源码 SHA checkout
        ↓
读取 GitHub Repository secrets
        ↓
执行 .github/actions/apply-overrides/apply.py
        ↓
只修改 src/common.rs 和 libs/hbb_common/src/config.rs
        ↓
执行上游 RustDesk Flutter 构建
```

本仓库中的 `apply.py` 不复制 `main` 的 RustDesk 源文件，也不覆盖整个 `libs/hbb_common` 目录；它只对当前 checkout 的上游文件做定向替换。

指定 tag 时，主体代码来自该 tag；服务器域名、公钥以及启用的可选配置由 `main` 中的替换脚本在构建时注入。

手动运行该 workflow 时只显示 `source-tag` 一个输入，默认 `Latest` 自动解析上游最新正式版；其余选项自动启用 syscc 与 hbb 配置覆盖、Windows portable UAC、完整平台构建、制品校验和 Release 发布。快照 ref 按解析出的版本和 GitHub run ID 自动生成。被 `sync-latest.yml` 作为 reusable workflow 调用时，仍由调用方传入固定版本和构建选项。

快照改写器位于 `.github/scripts/prepare-upstream-snapshot.py`。它会固定上游 commit、改写每个发布步骤为 Actions artifact 暂存、在所有独立 checkout 后注入白名单配置、物化 `libs/hbb_common`、生成快照元数据，并调用 `.syscc/verify-release.py` 在制品齐套且校验和生成后才发布 Release。`FIXED_PASSWORD` 的 Repository Variable 有值时优先使用，并兼容同名 Repository Secret；两者为空时不写入。值只在 runner 的实际构建 checkout 注入，不写入快照或 workflow 文件，但会嵌入最终客户端二进制。推送包含 `.github/workflows` 的快照需要配置 `SNAPSHOT_TOKEN`（具有 workflow 文件写权限的 PAT 或 GitHub App token）；默认 `GITHUB_TOKEN` 只能用于普通内容写入。
当前已记录一个 runner 兼容补丁：上游 1.5.5 的 Windows job 依赖 `unzip`，而当前 Windows runner 镜像可能未提供该命令；快照器只在两个 Windows job 开始处安装 `unzip`，不改上游编译命令。Android 依赖下载收到 HTTP 429 时应重跑构建，不把外部限流伪装成代码修复。

## 自动同步上游正式版

`.github/workflows/sync-latest.yml` 每 12 小时检查一次上游 `rustdesk/rustdesk` 的最新正式 Release，并与本仓库已发布的正式 Release 比较：上游版本更高、或本仓库还没有带构建制品的正式 Release 时，调用 `prepare-upstream-snapshot.yml` 固定上游 tag、创建唯一快照 ref，并由快照 ref 的 push 事件执行上游同 tag 构建和发布。版本相同或本地更高时跳过，不触发构建。该路径需要配置具有 workflow 文件写权限的 `SNAPSHOT_TOKEN`；没有该 Secret 时准备阶段会明确失败，不会回退到本仓复制的构建矩阵。比较逻辑位于 `.github/actions/check-latest-release/`，也可通过 **Actions → Sync Latest Upstream Stable Release → Run workflow** 手动触发一次检查。

- **快照清理与重试**：快照构建结束后（成功、失败或取消），`cleanup-upstream-snapshot.yml` 只删除仍指向本次构建提交的快照分支，不改动 Release 或标签。各平台仍先上传 Actions 制品，通过齐套和 SHA-256 校验后才发布；失败时从准备流程重新运行，生成新的快照。
- **并发排队**：定时同步与 `flutter-tag.yml` 的构建在**发布标签相同**时共用 `flutter-release-<tag>` 并发组、互不取消；用默认 `upload-tag`（`Latest`）的手动运行组名不同，不会被串行化。同步是否构建取决于检测时刻的结果，若排队期间人工构建已完成，同步仍可能对同一版本再跑一次构建。
- **版本解析假设**：上游正式 Release 的 tag 必须是 `X.Y.Z` 或 `vX.Y.Z`；其它形状（如带日期或后缀）会直接报错终止，不会误触发构建。
- **本地 Release 上限**：比较只读取本仓库前 100 个 Release，当前数量远低于该上限，不影响判定。

## 源码预检与能力边界

- `source-ref` 决定使用上游的 branch、tag 或 commit；默认值为 `refs/tags/Latest`，运行时解析为上游最新正式版 tag（如 `refs/tags/1.5.3`）。
- `upload-tag` 决定发布时的 Release 标签名；默认值为 `Latest`，运行时解析为上游最新正式版本号（如 `1.5.3`）。发布始终创建正式版，是否写入 Release 由 `publish-release` 控制。
- `inspect-source` 预检从该 checkout 的 `Cargo.toml` 读取版本，并从 `vcpkg.json` 读取 vcpkg baseline；工作流不再固定版本号。
- 预检得到的源码 SHA 会传给所有平台，确保同一次构建使用同一份源码。
- 旧 tag 如果没有 DRM 或 MSI template 能力，只跳过对应变体；普通 MSI 构建不受影响。
- 保留的本地回退入口支持 `upload-artifact=true` 与 `publish-release=false` 的完整打包验证；自动同步快照入口始终先上传 Actions artifact，再由独立验收 job 在制品齐全后发布 Release。

## 仓库构建配置

在 GitHub 仓库的 **Settings → Secrets and variables → Actions** 中配置：

| 名称 | 类型 | 必填 | 用途 |
| --- | --- | --- | --- |
| `SERVER_DOMAIN` | Secret | 是 | `hbbs`（ID 服务器）：填写域名，供客户端注册自己的 ID、查找对端并协商直连。 |
| `SERVER_PUBLIC_KEY` | Secret | 是 | `hbbs`（ID 服务器）的公钥：填写服务器上 `id_ed25519.pub` 的内容，用于验证服务器身份。 |
| `FIXED_PASSWORD` | Repository Variable（兼容同名 Secret） | 否 | 有值时写入最终客户端的启动硬设置并使用固定密码验证；两者均为空时不写入。值只在构建 runner 临时传入，不写入公开快照或 workflow 文件，但会包含在最终客户端二进制中。 |
| `API_SERVER` | Secret | 否 | API 服务器：填写含 `https://` 或 `http://` 的完整地址，供账号登录等功能使用；留空沿用上游默认地址。 |
| `PRE_ELEVATE_SERVICE` | Secret | 否 | Windows 便携服务：设为 `true` 时，便携版启动会请求管理员授权（UAC）；留空或设为 `false` 不启用此默认行为。 |
| `SNAPSHOT_TOKEN` | Secret | 条件必填 | 仅用于上游快照流程推送包含 `.github/workflows` 的快照分支。填写具有 workflow 文件写权限的 PAT 或 GitHub App Token；普通 Flutter Tag Build 不需要，且不会写入客户端。

`SNAPSHOT_TOKEN` 只服务于 `.github/workflows/prepare-upstream-snapshot.yml` 的快照推送：默认 `GITHUB_TOKEN` 可以执行普通内容写入，但不能推送包含 workflow 文件的快照。使用 Fine-grained PAT 时建议只授权 `syscc/rustdesk`，并授予 Contents 与 Workflows 的读写权限；不配置该 Secret 时，普通构建仍可运行，启用快照推送的流程会明确失败。

当前快照的首次配置默认值：权限模式为「完全访问」，截图中的键盘鼠标、剪贴板、文件/音频传输、摄像头、终端、TCP 隧道、远程重启、会话录制、隐私模式和远程修改配置均启用；安全项「Direct IP Access」以及 TCP/UDP/IPv6/WebRTC P2P 也默认启用。这些是 DEFAULT 设置。`PRE_ELEVATE_SERVICE=true` 会覆盖本地已保存的关闭值，并让 Windows 便携版启动 portable service 时通过 `runas` 请求 UAC；已安装版不适用。

`hbbr`（中继服务器）在两端无法直连时转发会话流量。这些构建变量都不单独指定 `hbbr` 地址；需要指定时，可由 `hbbs` 下发中继地址，或在客户端网络设置中填写「中继服务器」。

除 `FIXED_PASSWORD` 和 `SNAPSHOT_TOKEN` 外，客户端构建配置通过 Repository Secrets 传入构建流程；`FIXED_PASSWORD` 优先读取 Repository Variable，并兼容同名 Secret。客户端配置值有配置时会写入最终客户端二进制；`SNAPSHOT_TOKEN` 仅用于 GitHub 快照推送，不写入客户端、公开快照或日志。

签名与公证相关的 secrets（`ANDROID_SIGNING_KEY`、`MACOS_P12_BASE64`、`SIGN_BASE_URL`、`SIGN_SECRET_KEY` 等）为可选：未配置时工作流会跳过对应签名步骤，仍可完成构建；Android 的签名 APK 制品仅在配置 `ANDROID_SIGNING_KEY` 时上传。

## Windows 便携服务自动提权（可选）

`PRE_ELEVATE_SERVICE` 使用上表中的 Actions Repository Secret，不读取同名 Repository Variable。快照 workflow 通过 `secrets: inherit` 传入 Secret，仅在 Windows runner 的准备步骤中判断是否为 `true`，不打印原值；开启后会覆盖已有本地 `pre-elevate-service` 关闭值。

- **生效范围**：手动运行 `Flutter Tag Build`、推送 tag 和自动同步上游正式版触发的构建都会读取此 Secret，无需每次勾选；改动只影响后续构建的客户端，不影响已发布的客户端。
- **开启后的行为**：Windows portable 客户端普通无参数启动时会通过 `runas` 请求提升 portable service 权限，省去手动点击提权。Windows 仍会显示 UAC，用户需要确认；标准账户可能需要输入管理员凭据，取消 UAC 不会自动获得管理员权限。本开关会覆盖旧的本地 `pre-elevate-service` 值；安装版不受影响。
- **实现方式**：便携版启动时通过 `runas` 请求 UAC 来启动 portable service，不提升主界面；已安装版继续使用现有服务。所选上游版本若缺少对应入口，构建会明确报错。
- **手动启用**：运行 `Prepare upstream RustDesk build snapshot` 时可选 `pre-elevate-service: true`；正式自动同步则读取 `PRE_ELEVATE_SERVICE` Secret。两种方式都只作用于 Windows 便携版。

## 手动构建

进入 **Actions → Flutter Tag Build → Run workflow**（`Workflow branch` 选 `main`）。

`source-ref` 默认 `refs/tags/Latest`、`upload-tag` 默认 `Latest`：运行时会调用上游 `rustdesk/rustdesk` 的最新正式 Release（自动排除 prerelease 和 draft），把 `source-ref` 解析为对应 tag（如 `refs/tags/1.5.3`）、`upload-tag` 解析为同一版本号（如 `1.5.3`）。直接点 **Run workflow**、不修改任何输入，即可构建并发布上游最新正式版；解析结果会写入运行的 Summary。解析失败（上游没有正式 Release 或 API 不可用）时工作流直接报错终止，不会回退到其他分支或标签。

`source-ref` 可写 `Latest`、`latest`、`refs/tags/Latest`、`refs/tags/latest`；`upload-tag` 只接受 `Latest` 或 `latest`。任一项显式填写 branch、tag、commit 或自定义 Release 标签时，按填写内容执行（例如 `source-ref` 填 `refs/heads/master`、`upload-tag` 仍留 `Latest`，则构建 master、发布为上游最新正式版本号）。

除手动触发外，向本仓库推送符合 `v1.5.3` / `1.5.3` 模式的 tag 也会触发构建：此时 `source-ref` 取该 tag 的完整 ref、`upload-tag` 取 tag 名，并强制上传制品与发布 Release，不解析 `Latest`。

常用组合：

| 场景 | `source-ref` | `upload-artifact` | `publish-release` | `upload-tag` |
| --- | --- | --- | --- | --- |
| 构建上游最新正式版（默认） | `refs/tags/Latest` | 勾选 | 勾选 | `Latest` |
| 构建同步后的 master/nightly | `refs/heads/master` | 勾选 | 勾选 | `nightly` |
| 构建历史 tag 1.4.9 | `refs/tags/1.4.9` | 勾选 | 勾选 | `1.4.9` |
| 只打包制品、不发布 Release | `refs/heads/master` | 勾选 | 取消勾选 | `packaging-test` |

## 关键文件

- 构建工作流：`.github/workflows/flutter-build.yml`
- Tag 构建入口：`.github/workflows/flutter-tag.yml`
- 自动同步工作流：`.github/workflows/sync-latest.yml`
- 上游版本比较 action：`.github/actions/check-latest-release/action.yml`
- Bridge 工作流：`.github/workflows/bridge.yml`
- 构建时替换 action：`.github/actions/apply-overrides/action.yml`
- 构建时替换脚本：`.github/actions/apply-overrides/apply.py`
- 构建辅助补丁：`.github/patches/`

## 许可证

本仓库遵循 [AGPL-3.0](LICENCE)；上游 RustDesk 源码的许可说明见 [rustdesk/rustdesk](https://github.com/rustdesk/rustdesk)。
