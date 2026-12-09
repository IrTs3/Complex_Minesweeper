# cmsdist 设备邀请制手册

> 适用版本：2026-11-27 起的第 12 轮设备身份信任链。
> 调度入口：`https://ty0712.com:12712`。
> **强制认证口径：生产舰队以 `sigmode=required` 为唯一正常终态。** 未登记或已撤销设备不能领任务、交结果；
> `optional` / `off` 只用于应急回切，不能当作匿名接入舰队的正常方式。
> 本文只讲“设备如何加入舰队、如何验收、如何撤销和重发”；任务协议、打包签名与完整运维见 [`分布式跑分cmsdist.md`](分布式跑分cmsdist.md)。

## 一、先弄清楚：邀请制到底限制什么

舰队实行的是**每台设备首次加入要邀请，之后凭本机私钥长期参与**，不是每次启动都要邀请。
在 `required` 下，邀请登记是参加生产跑分的前置条件；能启动客户端、能改 `--name` 都不等于已加入舰队。

| 场景 | 是否需要新邀请 | 原因 |
| --- | --- | --- |
| 一台机器第一次加入 | 需要 | 服务器还不认识这台设备 |
| 已登记机器重启、更新客户端、继续跑分 | 不需要 | 本机设备私钥和服务器登记都还在 |
| 只重装客户端，不删除用户目录下的设备私钥 | 不需要 | 身份不在安装包里，而在本机用户目录 |
| 换电脑、重装系统、设备私钥丢失 | 需要 | 新机器必须拥有自己的新身份 |
| 旧设备被撤销后重新加入 | 需要 | 撤销不是暂停，旧身份和旧邀请不能复活 |
| 同一台机器上再开一个客户端进程 | 通常不需要 | 默认共用该机器的同一身份；仍受每 IP 并发限制 |
| 同一台机器上要模拟多台独立设备 | 每个新身份需要 | 必须使用不同的密钥路径并分别登记，仅改 `--name` 不算新设备 |

### 1.1 四种凭证不要混淆

1. **邀请令牌 `invite_token`**：管理员发放的一次性入场凭证，只用于 `/enroll`。
2. **设备身份 `device_id`**：设备公钥的公开标识，正常形态为 `dev_` 加 24 位十六进制。
3. **设备私钥 `seed`**：只存在客户端本机的 Ed25519 私钥，证明“我是这台已登记设备”。
4. **任务 nonce / `sig_key`**：每次 `/claim` 下发的任务级凭证，只证明持有这次领取的密钥，不能代替设备身份。

`required` 模式要求交结果时同时具备：

- 已登记且未撤销设备的有效 Ed25519 请求签名；
- 本次领取下发的 legacy HMAC 签名。

因此，**拿到别人的任务 nonce 或 `sig_key`，不等于拿到设备身份**。

## 二、管理员侧：发邀请前的准备

### 2.1 确认服务器已具备登记能力

服务器上的 `dist_server.py` 必须包含：

- `POST /enroll`；
- `device_ids` 设备台账；
- 设备请求验签；
- `admin-invite`、`admin-devices`、`admin-device-revoke`。

只读探活：

```bash
python3 tools/distctl.py sigmode status
```

能正常返回 JSON，说明管理通道和服务器状态可读。生产在 2026-11-27 切换后的现场快照曾是：

```json
{
  "sig_mode": "required",
  "done_unverified": 47,
  "inprog_total": 27,
  "inprog_with_key": 27,
  "inprog_with_device": 0,
  "active_devices": 0,
  "required_ready": false
}
```

这表示“服务正常、策略已收紧，但还没有设备完成登记”。它是历史快照，不是以后每次验收都必须复制的固定数字；
当前是否健康必须重新读取 `sigmode status` 和 `devices`，不能照抄这段数字。

### 2.2 确认客户端确实支持 `--enroll`

老客户端可能能自动更新 solver，却没有设备登记入口。**不要把“能启动”当成“支持邀请制”**。

在项目根目录重打并发布三平台客户端：

```bash
bash scripts/dist/package-dist-client.sh
```

该脚本默认会：

1. 编译或复用三平台 solver；
2. 打包 macOS、Windows、Linux 客户端；
3. 生成签名 manifest；
4. 推送自动更新文件到服务器。

只想先检查本地产物、不发布：

```bash
bash scripts/dist/package-dist-client.sh --no-push
```

验收新包时：

- macOS：`./dist-client --help` 中应出现 `--enroll`；
- Windows：`python.exe dist_client.py --help` 中应出现 `--enroll`；
- Linux：`python3 dist_client.py --help` 中应出现 `--enroll`。

> `dist-solver/` 是已 gitignore 的产物目录。判断新旧要看重新打包时间和版本，不要只看文件是否存在。

## 三、管理员侧：为每台设备生成邀请

### 3.1 标准做法：自动绑定设备 ID

在项目根目录执行：

```bash
python3 tools/distctl.py invite auto 24
```

参数含义：

- `auto`：不预先指定设备 ID，客户端首次登记时自动绑定；
- `24`：邀请有效 24 小时。

输出示例：

```json
{
  "device_id": null,
  "invite_token": "<一次性邀请令牌>",
  "expires_in_hours": 24
}
```

**每台机器使用一个独立邀请。** 不建议多台机器共用一个令牌：第一个成功登记会消费它，其他机器将无法加入。

### 3.2 有效期和固定 ID

完整语法：

```bash
python3 tools/distctl.py invite [device_id|auto] [hours]
```

也可以只给小时数：

```bash
python3 tools/distctl.py invite 2
```

表示生成 2 小时有效、自动绑定设备 ID 的邀请。

约束：

- 有效期范围：`0.01` 到 `720` 小时；
- 默认：`24` 小时；
- 邀请成功后只能成功消费一次；
- 省略设备 ID 时推荐使用 `auto`；
- 如果指定 `device_id`，客户端提交的身份必须精确匹配，否则返回 `invite device mismatch`。

普通舰队接入直接用 `auto` 即可，不需要手工编造设备 ID。

### 3.3 令牌传递规则

邀请令牌是 **bearer token**：在有效期内，谁拿到谁就能尝试登记。

必须遵守：

- 只通过可信渠道单独发给对应设备；
- 不写群聊、工单、截图、公开文档或项目仓库；
- 不贴进服务日志、客户端日志和 shell 历史；
- 不因为“还没人用”就长期保留；
- 发放后让客户端尽快登记。

服务器只保存令牌的 SHA-256，不保存明文；但管理员命令会输出一次明文，必须自行保管好。

当前 CLI **没有单张邀请撤销命令**。因此最稳妥的做法是缩短有效期、按需发放。若未过期令牌疑似泄露，应立即停用该渠道并通知服务器管理员，由服务器侧作废对应邀请记录；不要当作“一次性所以没关系”。

## 四、客户端侧：完成首次登记

登记成功后，客户端才在 `/claim` 与 `/result` 中携带设备签名。

### 4.1 macOS 单文件客户端

先完整取得新版 `dist-client`。如果是浏览器下载的 DMG 或二进制，第一次运行可能被 Gatekeeper 拦：

```bash
xattr -d com.apple.quarantine ~/Downloads/cmsdist-client-macOS.dmg
```

已解包成目录的：

```bash
xattr -cr ~/Downloads/cmsdist-client/
```

进入客户端所在目录，运行（不带任何参数；令牌要隐藏输入，客户端不接受写在命令行上的令牌）：

```bash
./dist-client --server https://ty0712.com:12712 --enroll
```

回车后出现「一次性邀请令牌：」，粘贴管理员给的令牌再回车——屏幕上不显示任何字符是正常的。

成功输出：

```text
✓ 设备已登记：dev_……（私钥 /Users/<用户>/.cmsdist/device-key.json，权限 0600）
```

正常跑分：

```bash
./dist-client
```

如果登记前已有客户端在后台运行，登记后让它优雅退出，再重新启动，使运行中的进程读取到新的登记状态：

```bash
./dist-client --stop
```

然后再执行上面的正常启动命令。

### 4.2 Windows 免安装包

必须把 zip **完整解压**，不要直接在压缩包预览里运行。

打开命令提示符，进入解压后的 `cmsdist-client` 目录：

```bat
cd /d "C:\cmsdist-client"
python.exe dist_client.py --server https://ty0712.com:12712 --enroll
```

出现「一次性邀请令牌：」后粘贴令牌回车（不回显）。

这里必须使用包内的 `python.exe`，不要假设系统安装了 Python。

成功后再双击或运行：

```bat
开始跑分.bat
```

如果之前正在后台跑，先运行：

```bat
停止跑分.bat
```

等它跑完当前任务并退出后，再重新运行 `开始跑分.bat`。

设备私钥位于：

```text
%USERPROFILE%\.cmsdist\device-key.json
```

### 4.3 Linux 免安装包

完整解压 tar.gz，进入客户端目录：

```bash
cd /path/to/cmsdist-client
python3 dist_client.py --server https://ty0712.com:12712 --enroll
```

出现「一次性邀请令牌：」后粘贴令牌回车（不回显）。

登记成功后正常启动：

```bash
./启动跑分.sh
```

如果登记前已有后台客户端，先执行：

```bash
python3 dist_client.py --stop
```

再重新启动。

### 4.4 不想把令牌写进 shell 历史的输入方式

客户端不接受把令牌写成 `--enroll` 的参数值——写在命令行上会留在 shell 历史里，运行瞬间也可能出现在
本机进程列表里，客户端遇到这种写法会直接拒绝并提示改法。所以上面几节的无参数 `--enroll` 本身就是
安全路径：令牌走隐藏输入，不进历史、不进进程列表。

运行环境没有终端时（计划任务、服务里启动的脚本），可以用管道把令牌喂给标准输入——客户端拿不到终端
就会改从标准输入读：

macOS / Linux：

```bash
printf '%s' "$INVITE" | ./dist-client --server https://ty0712.com:12712 --enroll
```

Windows 命令提示符：

```bat
echo %INVITE%| python.exe dist_client.py --server https://ty0712.com:12712 --enroll
```

令牌是一次性的，登记成功即作废；管道前面的变量用完记得清掉。不要把登记操作放在不可信机器或被监控
录屏的环境里。

## 五、客户端私钥：必须本机独有

客户端会在首次运行时生成 Ed25519 密钥，默认路径：

```text
macOS / Linux：~/.cmsdist/device-key.json
Windows：%USERPROFILE%\.cmsdist\device-key.json
```

目录权限 `0700`，文件权限 `0600`，采用原子写入。

必须遵守：

- 不复制给其他机器；
- 不发群聊、网盘或工单；
- 不提交 git；
- 不打进客户端安装包；
- 不纳入备份；
- 不为了“迁移设备”直接复制整个 `.cmsdist` 目录。

需要换机器时，正确做法是**新机器生成新密钥、重新领取邀请**，而不是复制旧私钥。

客户端代码允许用 `CMSDIST_DEVICE_KEY` 覆盖密钥路径，主要供测试或多实例隔离使用。普通舰队保持默认路径即可。

macOS / Linux 只检查权限，不输出私钥内容：

```bash
ls -ld ~/.cmsdist
ls -l ~/.cmsdist/device-key.json
```

期望目录为 `700`，文件为 `600`。

## 六、管理员侧：登记后的验收

### 6.1 查设备台账

```bash
python3 tools/distctl.py devices
```

返回示例：

```json
{
  "active": 1,
  "devices": [
    {
      "device_id": "dev_……",
      "pubkey": "……",
      "created": 1790000000,
      "last_seen": 1790000000,
      "revoked": false,
      "online": false
    }
  ]
}
```

判读：

- `active`：未撤销设备数，不等于当前在线数；
- `revoked: false`：设备身份有效；
- `online: true`：登记后或最近 10 分钟内有被服务器认可的 claim/result；
- `online: false`：可能只是登记后还没开始领任务，不一定是故障；
- `last_seen`：最近一次有效 claim/result 时间；
- `pubkey`：公开钥，可以给管理员核对，不是私钥。

同一物理设备重复运行不会自动生成新 ID；不同机器应生成不同 ID 和不同公钥。

### 6.2 查签名策略状态

```bash
python3 tools/distctl.py sigmode status
```

字段口径：

| 字段 | 含义 |
| --- | --- |
| `sig_mode` | 当前为 `off`、`optional` 或 `required` |
| `done_unverified` | 历史上未验签结果数，是累计量，不会因为后来登记而自动变可信 |
| `inprog_total` | 当前在途任务总数 |
| `inprog_with_key` | 在途任务带本次 claim 的 legacy HMAC 密钥 |
| `inprog_with_device` | 在途任务绑定设备身份 |
| `active_devices` | 未撤销的已登记设备数 |
| `required_ready` | 当前实现只检查 `active_devices > 0`，不是“整舰队已换装”的完整证明 |

**不要只看 `required_ready: true`。** 它只说明至少有一台设备登记成功，不说明所有客户端都已更新。

### 6.3 真实跑一单，确认端到端可用

让已登记客户端正常领一个任务并完成提交，再观察：

```bash
python3 tools/distctl.py devices
python3 tools/distctl.py sigmode status
python3 tools/distctl.py status
```

验收目标：

1. 设备出现在 `devices` 中，`revoked` 为 `false`；
2. 客户端正常领到任务；
3. 新领取的在途任务计入 `inprog_with_device`；
4. 客户端完成一单并显示“结果已上传”；
5. 没有持续出现 `device identity required`、`unknown or revoked device` 或 `signature required`。

不要为了“测接口”手工向生产 `/claim` 或 `/result` 灌测试包；让真实客户端走完整流程，既安全又能验证签名链路。

### 6.4 旧在途任务怎么处理

切换 `required` 前领到的旧任务可能没有 `device_id`，旧客户端也无法补交。

处理方式：

- 不手动删任务；
- 等租约到期，由服务器 sweep 自动放回队列；
- 完成登记的新客户端再重新领取；
- 当前租约可在 `distctl status` 的概览行查看；
- 如果客户端仍在运行且愿意主动放弃，可按客户端的两段式 Ctrl+C 规则处理，但不要用伪造结果尝试提交。

`inprog_with_device` 暂时小于 `inprog_total`，可能只是在等旧任务回队，不代表新设备登记失败。

## 七、required 强制认证下的舰队上线顺序

生产保持 `required` 时，`/enroll` 仍然可用，可以直接按下面顺序恢复，不必为了登记先降级。

1. 重打并发布支持设备身份的新客户端。
2. 管理员按机器数量逐个生成短时邀请。
3. 每台设备独立 enroll。
4. 管理员核对 `devices`，确认设备数、公钥和撤销状态都符合预期。
5. 每台至少真实完成一单，确认设备签名端到端可用。
6. 观察新任务都带 `device_id`，旧任务按租约自然回队。
7. `sigmode status` 读回 `required`，且没有新增未验签结果后，再继续扩充舰队。

`required` 是唯一正常终态。`optional` 只允许在故障应急或隔离测试环境短期使用，不能作为生产舰队的
“先匿名跑起来再说”模式。确需在独立测试服务器演练换装时，也必须先发邀请、登记设备、验证签名，
再在生产显式执行 `python3 tools/distctl.py sigmode required`。

## 八、撤销、重发与身份迁移

### 8.1 撤销一台设备

先查准确 ID：

```bash
python3 tools/distctl.py devices
```

然后撤销：

```bash
python3 tools/distctl.py device-revoke dev_xxxxxxxxxxxxxxxx
```

撤销后：

- 该设备不能领取新任务；
- 该设备不能提交结果；
- 已绑定的固定 ID 未使用邀请会被删除；
- 历史结果不会被删除，也不会自动变成假数据；
- 当前在途任务仍按 release 或租约到期处理。

撤销是即时身份失效，不等于马上删除正在跑的任务。需要设备立即停跑时，先在客户端执行 `--stop` 或停止脚本。

### 8.2 换电脑或重装系统

推荐顺序：

1. 旧机器停止跑分；
2. 新机器安装新版客户端；
3. 管理员给新机器发新邀请；
4. 新机器 enroll，生成新的 `device_id`；
5. 新机器真实完成一单；
6. 管理员确认新设备可用后，再撤销旧设备。

不要复制旧机器的 `device-key.json`。两台机器共用一份私钥会破坏“一设备一身份”的边界。

### 8.3 私钥损坏或丢失

客户端发现密钥文件损坏时，会明确警告并生成新身份。此时：

- 新身份尚未在服务器登记；
- 旧设备记录不会自动撤销；
- 必须重新 enroll；
- 管理员应核对后撤销旧 ID，避免遗留活跃身份。

如果只是登记响应丢失，客户端私钥没有变化，可以在邀请仍有效时**用同一设备和原令牌重试**，服务器会幂等返回原回执。

如果私钥已经丢失，设备 ID 会变化，同一令牌不能再次使用，必须申请新邀请。

### 8.4 客户端能启动，但服务器不认识设备

按顺序检查：

1. `device-key.json` 是否存在；
2. 该文件中的 `enrolled_servers` 是否包含当前服务器地址；
3. 管理员 `devices` 中是否存在对应 ID；
4. 该设备是否已被撤销；
5. 客户端是否使用了正确的 `--server`。

不要通过反复删除私钥“碰运气”。每次删除都会制造一个新身份，让问题更难对账。

## 九、常见错误与处理

| 报错或现象 | 含义 | 处理 |
| --- | --- | --- |
| `invalid or expired invite` | 令牌不存在或已过期 | 检查是否复制完整；过期后让管理员重发 |
| `invite already used` | 邀请已被其他设备或其他密钥消费 | 使用新邀请；同一设备同一密钥重试应走幂等成功分支 |
| `invite device mismatch` | 邀请绑定了指定 ID，但客户端身份不同 | 普通接入改用 `auto` 邀请；不要猜 ID |
| `device already enrolled; revoke before rotating key` | 该公钥已登记且未撤销 | 已登记设备直接运行即可；确需换钥先由管理员撤销旧身份 |
| `device identity required` | 请求没有设备认证，或当前是 `required` | 完成 enroll，并重启客户端进程 |
| `unknown or revoked device` | 服务器没有该设备或已撤销 | 查 `devices`；撤销后必须重新邀请登记 |
| `device proof expired` | 客户端时钟与服务器相差超过 300 秒 | 校准系统时钟后重试 |
| `device proof replay` | 同一设备 nonce 被重复使用 | 正常客户端每次重签会生成新 nonce；自定义客户端需修复 |
| `bad device proof` | 签名、公钥或签名域不匹配 | 更新到一致版本；核对是否拿错密钥文件 |
| `signature required` | 当前任务缺少设备签名或本次 claim 的 HMAC | 旧任务通常无法补救，等租约回队后用新客户端重领 |
| 设备已登记但 `online: false` | 登记后还没产生有效 claim/result | 启动客户端跑一单再观察 |
| `active_devices` 不增长 | enroll 没成功，或成功的是另一用户/另一路径 | 核对私钥路径、运行用户和 enroll 输出 |
| Windows 提示找不到 `python.exe` | zip 未完整解压 | 完整解压后从 `cmsdist-client` 目录运行 |
| macOS 提示“无法打开”或“已损坏” | Gatekeeper 隔离属性 | 按 §4.1 清除下载文件的 quarantine |
| 429 `too many in-progress tasks from this IP` | 同一 IP 在途任务达到上限 | 与邀请无关；等待现有任务完成或由管理员调整策略 |

## 十、安全边界与运维纪律

### 10.1 设备身份不是“自报名”

客户端的 `--name`、OS 标签、IP 都只是展示和调度信息，不能证明设备身份。可信度来自管理员邀请和 Ed25519 私钥持有证明。

设备认证只证明“请求由这台已登记设备的私钥签署”，不证明算力真实、结果正确或设备不会被滥用。
任务 nonce、legacy HMAC、schema 校验、时间差闸与复查链路仍必须同时工作；不能因为已 enroll 就跳过这些检查。

不要把 `--name` 当设备 ID，也不要仅凭名称相同就认定是同一台机器。

### 10.2 管理口令与邀请令牌是两回事

- `distctl invite` 需要管理员口令，口令由管理员交互输入，不进 argv、日志或磁盘；
- `invite_token` 是发给客户端的入场凭证，不是管理员口令；
- 客户端 enroll 只需要邀请令牌，不需要管理员口令。

管理员不得把管理口令当邀请令牌发给测试者。

### 10.3 应急回切会放弃强制认证，且不会修复历史数据

`optional` / `off` 不是正常终态。只有新版客户端发生严重故障、确需恢复旧舰队时，管理员才临时执行：

```bash
python3 tools/distctl.py sigmode optional
```

必要时再考虑：

```bash
python3 tools/distctl.py sigmode off
```

但必须知道：

- `optional` 下匿名/HMAC-only 结果会标 `unverified`，不进权威聚合；
- `off` 是应急旧协议模式，不是正常终态；
- 回切不会把历史 `unverified` 自动变成可信；
- 设备身份和邀请台账会保留，恢复 `required` 不需要重发私钥。

故障修复后应重新完成客户端验收，再用 `python3 tools/distctl.py sigmode required` 恢复强制认证。
回切期间不接受匿名数据进入权威口径，也不能把应急状态留成长期配置。

### 10.4 最终验收清单

- [ ] 新客户端确实支持 `--enroll`，不是旧包自动更新了 solver 而已。
- [ ] 每台物理机器使用独立邀请，并生成独立 `device_id`。
- [ ] 私钥只存在本机用户目录，权限为目录 0700、文件 0600。
- [ ] 私钥没有进入仓库、分发包、聊天记录或备份。
- [ ] `distctl devices` 的活跃设备数与预期一致，旧设备按计划撤销。
- [ ] `distctl sigmode status` 读回 `sig_mode: required`，没有停留在 `optional` / `off`。
- [ ] 每台新设备至少真实完成一单，结果上传成功。
- [ ] 新任务带 `device_id`，不再依赖匿名/HMAC-only 结果。
- [ ] 旧的无设备身份在途任务按租约自然回队。
- [ ] 没有持续新增 `unverified`。
- [ ] 所有已使用或过期邀请都不再被当作长期凭证传播。

## 十一、一页速查

管理员发邀请：

```bash
python3 tools/distctl.py invite auto 24
```

客户端登记：

```bash
./dist-client --server https://ty0712.com:12712 --enroll   # 回车后隐藏输入令牌
```

Windows / Linux 对应入口：

```bat
python.exe dist_client.py --server https://ty0712.com:12712 --enroll
```

```bash
python3 dist_client.py --server https://ty0712.com:12712 --enroll
```

管理员验收：

```bash
python3 tools/distctl.py devices
python3 tools/distctl.py sigmode status
python3 tools/distctl.py status
```

撤销旧设备：

```bash
python3 tools/distctl.py device-revoke <device_id>
```

记住一句话：**邀请负责入场，私钥负责证明身份，nonce/HMAC 只负责绑定单次任务。**
