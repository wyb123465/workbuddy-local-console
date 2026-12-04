# WorkBuddy 国际站 GitHub 源码调研

调研日期：2026-10-18。仅检索、克隆及阅读源码，没有安装第三方项目、执行它们的程序或触发真实账号登录。研究副本位于 `.research/`。

## 结论

已有成熟实现可参考。当前本机网关是 v1.13.7，其自身帮助已包含 `login -intl`；国际站协议和 OAuth 不需要从头重做。本机现有两个凭据的 edition 都是 cn，尚不能进行国际账号端到端验证。

用户已确定：国内和国际账号统一按积分到期时间排序，只保留配置的 activeCount 数量，不要求两个站点同时启用。

## 核对过的仓库与源码

| 项目 | 核对的提交 | 可借鉴的内容 |
|---|---|---|
| [CangShui/workbuddy-gateway](https://github.com/CangShui/workbuddy-gateway) | `bd34ba70cd13284f1d9baaf616015c5e3e05f965`，2026-10-17 | 我们现用网关的上游；双站 profile、国际 OAuth、Token 续期和混合账号池。该提交 main.go 标记 v1.14.20。 |
| [changexbc/workbuddy-switch](https://github.com/changexbc/workbuddy-switch) | `22b318c1f44b335c2222e444abcc2d0f74e160f7`，2026-10-12 | 国际站 billing 路径候选、域名隔离、积分包明细及到期时间解析。 |
| [Zhengyuuuui/workbuddy2api](https://github.com/Zhengyuuuui/workbuddy2api) | `2510bb6a1b33dee1a839a7978e9e3f232aae8a8b`，2026-10-17 | Python 国际站客户端、余额响应嵌套格式，以及国际站请求头的回归测试。 |
| [linguo2625469/workbuddy2api-panel](https://github.com/linguo2625469/workbuddy2api-panel) | `6b31db6d045e985042620c819c3a938002e7b0b1`，2026-10-12 | 按站点区分聊天与计费路由，路径缺失时回退，不能把所有请求只替换域名。 |

### 1. 登录与凭据优先沿用当前网关

[gateway/main.go](https://github.com/CangShui/workbuddy-gateway/blob/bd34ba70cd13284f1d9baaf616015c5e3e05f965/main.go#L216-L292) 定义两个上游 profile。国际站 Base/Origin 为 `https://www.workbuddy.ai`，OAuth platform 为 `workbuddy-ai`，国内则为 `VSCode`。国际登录等待时间也单独配置。

[gateway/accountlogin.go](https://github.com/CangShui/workbuddy-gateway/blob/bd34ba70cd13284f1d9baaf616015c5e3e05f965/accountlogin.go) 保存 `edition` 和令牌域名等字段，并由网关处理后续登录和续期。我们的登录入口应调用已有 CLI，并指定独立的 `workbuddy-intl*.json` 文件，避免默认文件覆盖国内账号。

### 2. 余额与到期查询采用站点适配

[switch/variant.rs](https://github.com/changexbc/workbuddy-switch/blob/22b318c1f44b335c2222e444abcc2d0f74e160f7/crates/wb-switch-core/src/modules/variant.rs#L189-L216) 为国际站生成 `/billing/meter/...` 和 `/v2/billing/meter/...` 两个候选。

[switch/credits.rs](https://github.com/changexbc/workbuddy-switch/blob/22b318c1f44b335c2222e444abcc2d0f74e160f7/crates/wb-switch-core/src/modules/credits.rs#L478-L517) 将国际令牌固定发往国际域；只有路径不存在（404）才换下一个路径。401/403、网络错误等保留原始失败，不能伪装成空余额或无到期明细。

本机 `credit_expiry.py` 当前在凭据缺少 auth.domain 时默认国内域，也没有上述国际路径回退，需要修补。

### 3. 国际站还存在不同的余额响应结构

[api/codebuddy_proxy.py](https://github.com/Zhengyuuuui/workbuddy2api/blob/2510bb6a1b33dee1a839a7978e9e3f232aae8a8b/server/codebuddy_proxy.py#L1141-L1215) 处理 `data.Response.Data.Accounts` 嵌套结构，以及 `CapacityRemainPrecise`、`CapacitySizePrecise` 字段。这是完善余额解析的重要参考；不能仅把国内 summary 的 Packages 结构当作唯一格式。

### 4. 聊天路由优先保留网关自己的实现

[panel/client.go](https://github.com/linguo2625469/workbuddy2api-panel/blob/6b31db6d045e985042620c819c3a938002e7b0b1/internal/upstream/client.go) 的国际链路有 `/console/chat/completions` 到 `/v2/chat/completions` 的路径回退；现用网关走自己的 profile 和聊天实现。两者可作为诊断参照，不应直接把另一项目的请求头、路由混入现用 Go 二进制。

## 推荐落地顺序

1. 保留当前 Go 网关，增加调用 `login -intl` 的独立登录入口；由用户在浏览器完成登录。
2. 统一外围 Python 脚本的站点识别，补齐域名默认值与余额接口回退，并用离线测试验证不发生跨站发送。
3. 兼容国际余额字段及嵌套格式；失败保留旧数据，不把认证失败当作零余额。
4. 国际站跳过国内专属任务，在控制台标记为“不适用”，避免显示成“签到成功”或“签到失败”。
5. 保持统一积分到期调度及 activeCount 上限，不自动改变用户已选策略。
6. 有国际账号后进行一次真实登录、余额读取和模型调用验证；现有源码证据不等于本机国际链路已验收。

调研阶段未验证的试改曾恢复并保存在 `.backups/international-20261018-081355/unverified-draft/`。

## 落地记录（2026-10-18）

- `account_site.py` 统一站点识别与已知域名校验；`login_account.py` 调用已有网关登录，验证完整凭据后原子发布到排队区。
- `credit_expiry.py` 增加国际 billing 的 404 同域路径回退、嵌套响应和精确余额字段解析，以及 combined resource 接口适配；错误不写成空余额。
- 控制台、签到和旅行使用统一站点信息，国际账号的国内专属活动显示“不适用”。
- 调度继续使用一个全局到期队列，无明细兜底也遵守 activeCount 上限；没有强制同时启用国内和国际账号。
- 保留现有网关二进制和计划任务。验证使用模拟账号与隔离目录；真实国际账号登录、续期和模型调用尚待实际账号验证。
