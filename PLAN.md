# RustDesk：基于上游 tag 构建快照的方案

状态：方案 3 已实施并接入自动同步入口。快照生成、配置改写、子模块物化、artifact 暂存和完整性验收已完成本地验证；正式 GitHub 发布还需在 `SNAPSHOT_TOKEN` 配置后运行一次真实矩阵。原有完整构建 workflow 暂时保留作为回退基线。

## 一、目标与最终形态

本仓库 `syscc/rustdesk` 不再长期维护 RustDesk 的平台构建矩阵、编译步骤、打包脚本、workflow 副本或构建二进制文件。实际构建输入全部来自上游 `rustdesk/rustdesk` 的一个固定 tag/commit。

本仓库长期只维护：

- 上游正式版本检查和手动构建入口；
- 构建快照的创建、固定、调度和生命周期管理；
- 快照级构建兼容补丁的白名单和元数据记录，例如当前 runner 缺少 `unzip` 时只在 Windows job 前安装该工具；
- 明确白名单内的参数改写器，包括 `SERVER_DOMAIN`、`SERVER_PUBLIC_KEY`、`API_SERVER`、可选 `FIXED_PASSWORD` 和 Windows 便携服务提权默认值；固定密码优先通过 Repository Variable（兼容同名 Secret）进入最终二进制，不进入快照或 workflow；
- 本仓库 Release 的发布约束、并发控制和验收；
- 与上述逻辑对应的最小测试和说明。

每次构建的实际来源为一次不可变的上游构建快照：

```text
本仓库 main 的轻量入口
        ↓
解析上游正式 tag，并固定为 commit SHA
        ↓
下载该 commit 的完整源码和构建目录
        ↓
保留同一 commit 的 workflow、actions、patches、scripts 和构建脚本
        ↓
只执行白名单内的本地改写
        ↓
生成本仓库的临时构建 ref
        ↓
从该 ref 调度上游构建入口
        ↓
使用快照中的源码和构建文件完成构建
        ↓
把制品发布到 syscc/rustdesk Release
```

这里的“调度上游构建入口”指：在本仓库临时构建 ref 中运行随上游 tag 一起准备的 workflow。不是直接调用 `rustdesk/rustdesk` 的 reusable workflow，也不是期望 GitHub Actions 在当前运行中自动执行运行期间下载到 runner 文件系统的 YAML。

## 二、版本选择与来源固定

1. 保留每 12 小时检查上游正式版、发现新版即构建、无新版跳过，以及手动检查或指定正式 tag 的能力。
2. 自动和手动入口共用正式版校验：排除 draft、prerelease、nightly、分支名和不符合 `X.Y.Z`／`vX.Y.Z` 的 tag。
3. 只解析一次所选版本。将上游 tag 解析为完整 commit SHA 后，后续准备、改写、构建和发布都使用这个 SHA，不重新解析 `latest`，不回退到 `master`。
4. 构建元数据必须记录：上游仓库、上游 tag、上游源码 SHA、本仓构建快照 ref 和 SHA、改写器版本、子模块 SHA、GitHub Actions run ID 以及最终 Release tag。
5. 如果 tag 被移动、无法解析为预期 commit、上游文件缺失、构建入口变化或改写目标不唯一，准备阶段直接失败，不继续构建。

## 三、构建快照

### 3.1 快照内容

准备阶段从同一个上游 commit 获取：

- RustDesk 完整源码；
- `.github/workflows/` 中被构建入口引用的 workflow；
- `.github/actions/` 中被 workflow 引用的 action；
- `.github/patches/` 和 `.github/scripts/` 中被 workflow 使用的补丁及脚本；
- `build.py`、`flutter/` 下的构建脚本和其他上游构建依赖；
- 上游对应的 Cargo、Flutter、vcpkg 和子模块版本信息。

必须保留上游目录结构和相对引用。不能只下载 `flutter-build.yml`，也不能把上游构建 YAML 当成普通 shell 脚本直接执行。

### 3.2 快照 ref

每次构建创建唯一的临时构建 ref，例如：

```text
syscc-build/<upstream-version>-<github-run-id>
```

快照 ref 至少包含：

- 指定上游 tag 的完整源码；
- 对应 tag 的完整构建文件；
- 本次允许的源码改写结果；
- 一个最小的本地构建触发入口，用于把固定的 Release tag 和制品开关传给上游 `flutter-build.yml`；发布由完整性验收 job 负责。

快照中的构建入口调用快照内 `flutter-build.yml`。适配只把原 Release 上传步骤改成 Actions artifact 暂存，并在验收 job 中检查完整文件清单、生成 SHA-256 清单后发布；不重写上游平台矩阵、编译命令和打包流程。

GitHub Actions 不会因为某个步骤下载了新的 YAML 就在同一运行中重新加载它；workflow API 也可能按默认分支登记的 workflow schema 解析输入。因此，快照必须成为 GitHub 可检出的 ref，并由快照内 wrapper 的 `push` 事件启动第二阶段构建。构建先上传 artifact，验收 job 确认 27 类约定制品齐全后才发布 Release。推送包含 `.github/workflows` 的快照需要具有 workflow 文件写权限的 `SNAPSHOT_TOKEN`，不能假设默认 `GITHUB_TOKEN` 足够。

### 3.3 快照生命周期

- 快照准备、快照调度和 Release 发布使用最小必要权限。
- 使用固定的构建标识和版本并发组，避免同一版本的手动构建与定时同步互相覆盖。
- 准备阶段失败时不得触发构建。
- 构建失败的快照默认保留到完成排查，成功快照按约定的保留期清理；清理不能删除主分支或用户已有 ref。
- 日志、Step Summary 和构建产物中不得写入真实私密值。
- 不将生产私钥、签名材料或共享访问密码提交到快照 ref。

## 四、参数改写边界

本地改写器只对明确列入白名单的目标执行。改写必须：

- 只匹配预期的唯一声明；
- 预期旧值不存在、匹配多处或文件结构变化时失败；
- 保留未改写的上游内容；
- 在快照元数据中记录改写规则版本和非敏感结果；
- 不修改上游 workflow 的平台矩阵、编译命令和打包流程；仅允许经过记录的 runner 兼容补丁和生成触发入口所必需的参数适配。

### 4.1 已核实的候选字段

| 字段 | 上游目标 | 规则和验收 |
|---|---|---|
| `SERVER_DOMAIN` | `libs/hbb_common/src/config.rs` 的 `RENDEZVOUS_SERVERS` | 旧改写启用时为空则失败；关闭时保留上游。只改内置后备列表，不改用户已有的 `custom-rendezvous-server`，不另设中继地址。使用非真实测试域名比对唯一声明和优先级，不连接该域名。 |
| `SERVER_PUBLIC_KEY` | 同文件的 `RS_PUB_KEY` | 与服务器域名配套；空值时失败；只使用公钥，不使用私钥。用公开测试公钥比较改写前后的指纹，并确认显式 key 仍具有更高优先级。 |
| `API_SERVER` | `src/common.rs` 的 `get_api_server_` 后备值 | 可选；为空时保持上游默认。确认显式 API、Windows 文件名配置和自定义会合地址推导的优先级不被覆盖。不向真实 API 登录或发请求。 |
| `FIXED_PASSWORD` | 可选 Repository Variable（兼容同名 Secret） | 有值时写入最终客户端硬设置并使用固定密码验证；两者均为空时不改写。真实值不能进入公开快照、workflow、日志或测试产物，但最终二进制包含密码。 |
| `PRE_ELEVATE_SERVICE` | Windows 便携服务启动 | 可选 Secret；`true` 时覆盖旧本地关闭值，并通过 `runas` 请求 UAC 启动 portable service；不提升主界面，也不作用于安装版或其他平台。 |

### 4.2 子模块约束

`libs/hbb_common` 在上游主仓中是 gitlink。准备目录内改写子模块文件，不代表下一台 runner 递归 checkout 后仍会得到该改写。

因此，`SERVER_DOMAIN` 和 `SERVER_PUBLIC_KEY` 要进入最终构建，必须在实施前确定一种可复现的来源：

1. 将改写后的 `hbb_common` 提交到有权限的受控 fork，并在临时快照中固定该 commit；或
2. 采用不改写子模块内容的上游支持方式；或
3. 明确验证快照中的 vendored 子模块内容能够被所有平台 job 使用。

如果无法证明实际 runner 编译的是改写后的子模块内容，就阻断这两个字段，不能用父仓 diff、workflow 绿色或制品存在代替证明。

### 4.3 固定密码的安全边界

新配置的默认值将 `access-mode` 设为 `full`，启用截图中列出的控制、剪贴板、文件/音频传输、摄像头、终端、TCP 隧道、远程重启、录制、隐私模式和远程修改配置；同时启用 Direct IP Access 与 TCP/UDP/IPv6/WebRTC P2P。这些值仅作为 DEFAULT，用户保存的设置仍优先。

`FIXED_PASSWORD` 是可选构建时预配置。Repository Variable 优先；若未设置则兼容同名 Secret。有值时客户端会包含该固定密码，持有客户端的人可能提取它；配置值只在构建 runner 的临时环境中传入，不进入快照、workflow 或日志。

构建流程在各平台 runner 的 checkout 后优先读取 `FIXED_PASSWORD` Repository Variable，兼容读取同名 Secret，并注入编译输入；两者均为空则不添加固定密码。Release 客户端本身包含固定密码，操作者需限制分发范围并做好口令轮换。

隐藏连接管理窗口等旧改写行为不随其他字段自动带入；截图列出的远程修改配置权限已明确纳入默认权限白名单。

## 五、发布行为

1. 最终 Release 始终发布到 `syscc/rustdesk`，不发布到 `rustdesk/rustdesk`。
2. 上游 tag、源码 SHA、快照 SHA 和 Release tag 必须在构建摘要中对应一致。
3. `upload-artifact` 和 `publish-release` 分开控制。可以先完整打包并上传 Actions artifact，再在验证通过后开启 Release 发布。
4. 发布前检查约定平台、架构、文件名和校验和；不能用绿色 workflow、SBOM、空 Release 或单个附件代表构建完成。
5. 发布失败或只有部分制品时，不能自动标记为已交付。同步检查是否重试由“带完整约定制品的正式 Release”决定，不能仅按 Release 是否存在判断。
6. 手动构建和定时同步按最终 Release tag 使用同一并发组，避免重复上传或互相删除附件。

## 六、实施阶段

### 阶段 0：冻结当前基线

记录当前本仓构建入口、现有改写行为、上游 `1.5.5` 或指定测试 tag 的文件清单，并确认主分支没有新增用户改动。此阶段不删除现有构建 workflow。

### 阶段 1：准备快照但不发布

增加独立的手动实验入口，只处理一个固定 tag：

1. 解析并固定上游 commit；
2. 下载完整源码和构建文件；
3. 执行非敏感白名单改写；
4. 生成唯一快照 ref；
5. 从快照 ref 触发构建；
6. 只运行 Linux x86_64 DEB 或等价的单一低成本目标；
7. 只上传 Actions artifact，由独立验收 job 在制品齐套后创建正式 Release。

验收重点是：快照中的源码、workflow、action、补丁和脚本确实来自同一个上游 commit，第二阶段构建能找到所有相对路径，并且改写结果进入实际编译输入。

### 阶段 2：完整平台验证

在不发布正式 Release 的前提下启用上游完整平台矩阵，验证：

- 每个 runner 使用同一个快照 SHA；
- 上游相对 workflow/action 引用正常；
- 子模块内容可复现；
- Secrets 只传给需要的构建 job；
- 签名、公证、SBOM 和 artifact 步骤仍按上游 tag 工作；
- 失败、取消、重试和并发行为不会误删其他构建结果。

### 阶段 3：本仓 Release 验证（实现完成，待真实矩阵运行）

使用非敏感配置和单独测试版本验证：

- Release 创建和上传目标是 `syscc/rustdesk`；
- Release tag 与上游版本和快照元数据一致；
- 约定平台附件齐全且校验和正确；
- 部分失败不会被自动判断为已完成；
- 成功和失败快照的保留、清理策略符合预期。

### 阶段 4：切换正式入口（入口已切换，旧链待清理）

确认阶段 1～3 通过后，再将 `sync-latest.yml` 和手动入口切换到快照流程，最后删除本仓复制的构建链：

- 本地完整 `flutter-build.yml`；
- 本地 `bridge.yml`；
- 本地第三方构建 workflow；
- 仅服务于复制平台矩阵的 action；
- 已由上游 tag 提供的 patches、scripts 和构建文件；
- 只验证旧本地构建细节的契约测试。

保留版本比较、快照准备、参数改写、调度、发布契约和必要的回归测试。

## 七、文件维护范围

### 长期保留或重写

- `.github/workflows/flutter-tag.yml`：轻量手动入口和快照调度入口；
- `.github/workflows/sync-latest.yml`：定时版本检查和快照构建调度；
- `.github/actions/check-latest-release/`：上游与本仓正式 Release 比较；
- `.github/actions/apply-overrides/`：对快照执行白名单改写；
- 快照准备、固定 ref、元数据和清理所需的最小脚本；
- 对应的 Python、Ruby 或 workflow 契约测试；
- `README.md`：记录实际运行方式、权限和验收规则。

### 阶段 4 后删除或不再复制维护

- `.github/workflows/flutter-build.yml`；
- `.github/workflows/bridge.yml`；
- `.github/workflows/third-party-RustDeskTempTopMostWindow.yml`；
- 仅为本地复制构建矩阵服务的 actions、patches 和签名脚本。

这些文件在构建时随上游 tag 进入快照，不在本仓 `main` 长期维护。

## 八、非目标与禁止事项

- 不在本仓 `main` 保存 RustDesk 业务源码或构建二进制；
- 不直接调用上游 reusable workflow 并假设它会自动使用指定上游源码；
- 不在当前 workflow 运行期间下载 YAML 后期待 GitHub Actions 自动执行；
- 不把上游整套平台矩阵重新复制到本仓轻量入口；
- 不覆盖、回滚或清理用户已有的未提交文件和 ref；
- 不把真实密码、私钥、签名材料或其他敏感值提交到主分支、构建快照或日志；
- 不把构建绿色、空 Release、SBOM 或单个附件当作完整交付。

## 九、最终验收标准

完成方案 3 后，必须同时满足：

- `main` 不包含 RustDesk 业务源码和构建二进制；
- `main` 不包含一份需要跟随上游平台矩阵长期维护的完整构建 workflow；
- 任意一次构建都能追溯到唯一的上游 tag、源码 SHA、快照 SHA 和本仓 run ID；
- 实际构建使用快照中的上游源码、workflow、action、脚本和补丁；
- 白名单改写或兼容补丁匹配失败会阻断构建，未列入白名单的上游内容保持不变；
- 所有平台 runner 使用同一份快照来源；
- 子模块改写或不改写的行为有可复现证据；
- Release 只写入 `syscc/rustdesk`，附件齐全且校验通过；
- 自动同步、手动构建、并发、失败重试和快照清理均有实际验证；
- 固定密码等敏感需求在安全方案完成前不会进入公开构建结果。

事项 47 完成的是方案决策，不是客户端构建交付。实际推送快照、触发 Actions、写入 Release 和清理远端 ref，均须在对应实施阶段按范围执行并记录证据。
